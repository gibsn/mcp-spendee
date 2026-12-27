"""Manage wallets and budgets in the current user's Spendee Firestore account."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel
from spendee import SpendeeFirestoreError
from spendee.firestore import _decode_document, _encode_value

ResourceId = int | str
BudgetPeriod = Literal["once", "day", "week", "every two weeks", "month", "year"]

_DOCUMENT_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_PAID_PLANS = {"plus", "premium", "lifetime", "lifetime_plus"}
_UPDATED_AT = {"fieldPath": "updatedAt", "setToServerValue": "REQUEST_TIME"}
_BUDGET_FIELDS = {
    "name": "name",
    "limit": "limit",
    "currency": "currency",
    "period": "period",
    "start_date": "startDate",
    "end_date": "endDate",
    "wallet_ids": "wallets",
    "category_ids": "categories",
    "label_ids": "labels",
    "notifications": "notifyOnThresholdReached",
}


class BudgetChanges(BaseModel, extra="forbid"):
    name: str | None = None
    limit: str | float | None = None
    currency: str | None = None
    start_date: dt.date | None = None
    end_date: dt.date | None = None
    period: BudgetPeriod | None = None
    wallet_ids: list[ResourceId] | None = None
    category_ids: list[ResourceId] | None = None
    label_ids: list[str] | None = None
    notifications: bool | None = None


class BudgetSettings(BudgetChanges):
    name: str
    limit: str | float
    currency: str
    start_date: dt.date
    period: BudgetPeriod = "month"


def _read(api: Any, path: str, *, missing_ok: bool = False) -> dict[str, Any] | None:
    try:
        return api._firestore_request("GET", f"{api._firestore_documents_url}/{path}").json()
    except SpendeeFirestoreError as exc:
        if getattr(exc.response, "status_code", None) == 404 or str(exc).startswith(
            "Firestore request failed with HTTP 404:"
        ):
            if missing_ok:
                return None
            raise ValueError("Spendee record no longer exists") from exc
        raise


def _name(name: str) -> str:
    name = name.strip()
    if not name:
        raise ValueError("Name must not be blank")
    return name


def _decimal(value: str | float, *, positive: bool = False) -> str:
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation as exc:
        raise ValueError("Amount must be a decimal number") from exc
    if not number.is_finite() or abs(number) > Decimal("1e30") or (positive and number <= 0):
        raise ValueError("Amount is outside the supported range")
    if not number:
        return "0"
    # Avoid rounding input via Decimal.normalize() or expanding extreme exponents.
    if number.adjusted() < -30 or number.as_tuple().exponent < -30:
        raise ValueError("Amount has too many fractional digits")
    result = format(number, "f")
    return result.rstrip("0").rstrip(".") if "." in result else result


def _currency(api: Any, currency: str) -> str:
    code = currency.strip().upper()
    if not any(
        row["code"] == code and not row["replaced_by"] for row in api.list_firestore_currencies()
    ):
        raise ValueError("Currency is not supported by Spendee")
    return code


def _rows(api: Any, collection: str) -> list[dict[str, Any]]:
    return api._firestore_collection(f"users/{api.firestore_user_id}/{collection}")


def _lookup(rows: list[dict[str, Any]], resource_id: ResourceId, kind: str) -> dict[str, Any]:
    matches = [row for row in rows if resource_id in (row["_id"], row.get("legacyId"))]
    if len(matches) != 1 or not _DOCUMENT_ID.fullmatch(matches[0]["_id"]):
        raise ValueError(f"{kind} ID must identify exactly one available {kind.lower()}")
    return matches[0]


def _owned(api: Any, collection: str, resource_id: ResourceId) -> tuple[str, dict[str, Any]]:
    kind = collection[:-1]
    if isinstance(resource_id, int):
        resource_id = _lookup(_rows(api, collection), resource_id, kind.capitalize())["_id"]
    if not _DOCUMENT_ID.fullmatch(resource_id):
        raise ValueError(f"Invalid {kind} ID")
    user_id = api.firestore_user_id
    path = f"users/{user_id}/{collection}/{resource_id}"
    raw = _read(api, path)
    assert raw is not None
    data = _decode_document(raw)
    if data.get("path") != {"user": user_id, kind: resource_id} or data.get("modelVersion") != 1:
        raise ValueError(f"Only {collection} owned by the current user are supported")
    return path, raw


def _profile(api: Any) -> dict[str, Any]:
    raw = _read(api, f"users/{api.firestore_user_id}")
    assert raw is not None
    return raw


def _check_creation_limit(profile: dict[str, Any], rows: list[dict[str, Any]], kind: str) -> None:
    plan = (_decode_document(profile).get("subscription") or {}).get("type")
    # The app allows one manual wallet and one custom budget on the free plan.
    if plan not in _PAID_PLANS and rows:
        raise ValueError(f"The Spendee subscription does not allow another {kind}")


def _token(kind: str, path: str, values: dict[str, Any], key: str) -> str:
    payload = json.dumps([kind, path, values, key], sort_keys=True, separators=(",", ":"))
    return f"{key}~{hashlib.sha256(payload.encode()).hexdigest()}"


def _matches(document: dict[str, Any], fields: dict[str, Any]) -> bool:
    return all(document.get(key) == value for key, value in fields.items())


def _new_target(
    api: Any, kind: str, fields: dict[str, Any], preview_token: str | None
) -> tuple[str, str, dict[str, Any] | None]:
    if preview_token is None:
        resource_id = str(uuid4())
    else:
        resource_id = preview_token.partition("~")[0]
        if not _UUID.fullmatch(resource_id):
            raise ValueError("Use the preview token returned for this create")
    path = f"users/{api.firestore_user_id}/{kind}s/{resource_id}"
    expected = _token("create", path, fields, resource_id)
    current = None
    if preview_token is not None:
        if preview_token != expected:
            raise ValueError("Create settings changed after the preview")
        raw = _read(api, path, missing_ok=True)
        if raw is not None:
            current = _decode_document(raw)
            if current.get("path") != {"user": api.firestore_user_id, kind: resource_id} or (
                not _matches(current, fields)
            ):
                raise ValueError("This preview already created a record which has since changed")
    return path, expected, current


def _write(name: str, fields: dict[str, Any], *, update_time: str | None = None) -> dict[str, Any]:
    write = {
        "update": {"name": name, "fields": {key: _encode_value(v) for key, v in fields.items()}},
        "updateTransforms": [_UPDATED_AT],
        "currentDocument": {"exists": False},
    }
    if update_time is not None:
        write["currentDocument"] = {"updateTime": update_time}
        write["updateMask"] = {"fieldPaths": list(fields)}
    return write


def _commit(api: Any, path: str, fields: dict[str, Any], *writes: dict) -> dict[str, Any]:
    api._firestore_request(
        "POST", f"{api._firestore_documents_url}:commit", json={"writes": writes}
    )
    raw = _read(api, path)
    assert raw is not None
    document = _decode_document(raw)
    if not _matches(document, fields):
        raise ValueError("Spendee did not return the expected values after the write")
    return document


def _edit(
    api: Any, path: str, raw: dict[str, Any], fields: dict[str, Any], preview_token: str | None
) -> tuple[str, dict[str, Any], str | None]:
    before = _decode_document(raw)
    revision = raw["updateTime"]
    if preview_token is None:
        if _matches(before, fields):
            return "unchanged", before, None
        return "preview", {**before, **fields}, _token("update", path, fields, revision)
    reviewed_revision = preview_token.partition("~")[0]
    if preview_token != _token("update", path, fields, reviewed_revision):
        raise ValueError("Edit settings changed after the preview")
    if _matches(before, fields):
        return "unchanged", before, None
    if revision != reviewed_revision:
        raise ValueError("Spendee changed this record after the preview. Request a new preview")
    write = _write(raw["name"], fields, update_time=revision)
    return "updated", _commit(api, path, fields, write), None


def _wallet_view(document: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": document.get("legacyId", document["_id"]),
        "name": document.get("name"),
        "currency": document.get("currency"),
        "starting_balance": document.get("startingBalance"),
        "color": document.get("color"),
    }


def _wallet_changes(
    name: str | None, starting_balance: str | float | None, color: str | None
) -> dict[str, Any]:
    fields = {}
    if name is not None:
        fields["name"] = _name(name)
    if starting_balance is not None:
        fields["startingBalance"] = _decimal(starting_balance)
    if color is not None:
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            raise ValueError("Color must be a #RRGGBB value")
        fields["color"] = color.lower()
    return fields


def create_wallet(
    api: Any,
    *,
    name: str,
    currency: str,
    starting_balance: str | float,
    color: str | None,
    preview_token: str | None,
) -> dict[str, Any]:
    fields = {
        **_wallet_changes(name, starting_balance, color),
        "currency": _currency(api, currency),
        "type": "cash",
        "status": "active",
        "modelVersion": 1,
    }
    path, token, current = _new_target(api, "wallet", fields, preview_token)
    wallet_id = path.rsplit("/", 1)[-1]
    if current is not None:
        return {"status": "existing", "wallet": _wallet_view(current)}
    profile = _profile(api)
    wallet_rows = _rows(api, "wallets")
    _check_creation_limit(
        profile, [row for row in wallet_rows if row.get("type") == "cash"], "wallet"
    )
    if preview_token is None:
        return {
            "status": "preview",
            "wallet": _wallet_view({**fields, "_id": wallet_id}),
            "preview_token": token,
        }
    user_id = api.firestore_user_id
    fields["path"] = {"user": user_id, "wallet": wallet_id}
    fields["visibleCategories"] = [
        row["_id"] for row in _rows(api, "categories") if row.get("state") != "merged"
    ]
    wallet = _write(f"{api._firestore_documents_name}/{path}", fields)
    profile_update = {
        "transform": {
            "document": profile["name"],
            "fieldTransforms": [
                _UPDATED_AT,
                {
                    "fieldPath": "visibleWallets",
                    "appendMissingElements": {"values": [_encode_value(wallet_id)]},
                },
            ],
        },
        "currentDocument": {"updateTime": profile["updateTime"]},
    }
    document = _commit(api, path, fields, wallet, profile_update)
    return {"status": "created", "wallet": _wallet_view(document)}


def update_wallet(
    api: Any,
    *,
    wallet_id: ResourceId,
    name: str | None,
    starting_balance: str | float | None,
    color: str | None,
    preview_token: str | None,
) -> dict[str, Any]:
    changes = _wallet_changes(name, starting_balance, color)
    if not changes:
        raise ValueError("Provide at least one wallet setting to update")
    path, raw = _owned(api, "wallets", wallet_id)
    current = _decode_document(raw)
    if current.get("type") != "cash" or current.get("status") != "active":
        raise ValueError("Only active manual wallets can be edited")
    status, after, token = _edit(api, path, raw, changes, preview_token)
    result = {"status": status, "wallet": _wallet_view(after)}
    if token:
        result.update(before=_wallet_view(current), preview_token=token)
    return result


def _ids_for_view(items: list[str] | None, ids: dict[str, ResourceId]) -> list[ResourceId] | None:
    if items is None:
        return None
    return [ids.get(item, item) for item in items]


def _budget_view(
    budget: dict[str, Any],
    wallets: dict[str, ResourceId],
    categories: dict[str, ResourceId],
) -> dict[str, Any]:
    result = {key: budget.get(field) for key, field in _BUDGET_FIELDS.items()}
    result["wallet_ids"] = _ids_for_view(result["wallet_ids"], wallets)
    result["category_ids"] = _ids_for_view(result["category_ids"], categories)
    return {"id": budget.get("legacyId", budget["_id"]), "kind": budget.get("kind"), **result}


def _public_ids(rows: list[dict[str, Any]]) -> dict[str, ResourceId]:
    return {row["_id"]: row.get("legacyId", row["_id"]) for row in rows}


def list_budgets(api: Any) -> list[dict[str, Any]]:
    rows = _rows(api, "budgets")
    if not rows:
        return []
    wallets = _public_ids(_rows(api, "wallets"))
    categories = _public_ids(_rows(api, "categories"))
    return [
        _budget_view(row, wallets, categories)
        for row in sorted(rows, key=lambda r: (r.get("position") or 0, r["_id"]))
    ]


def _select(rows: list[dict[str, Any]], ids: list[ResourceId], kind: str) -> list[str] | None:
    if not ids:
        return None
    return sorted({_lookup(rows, resource_id, kind)["_id"] for resource_id in ids})


def _budget_changes(
    api: Any,
    settings: BudgetChanges,
    current: dict[str, Any],
    wallets: list[dict[str, Any]],
    categories: list[dict[str, Any]],
) -> dict[str, Any]:
    changes = settings.model_dump(mode="json", exclude_none=True)
    if not changes:
        raise ValueError("Provide at least one budget setting to update")
    if "name" in changes:
        changes["name"] = _name(changes["name"])
    if "limit" in changes:
        changes["limit"] = _decimal(changes["limit"], positive=True)
    if "currency" in changes:
        changes["currency"] = _currency(api, changes["currency"])
    if "wallet_ids" in changes:
        active = [row for row in wallets if row.get("status") == "active"]
        changes["wallet_ids"] = _select(active, changes["wallet_ids"], "Wallet")
    if "category_ids" in changes:
        expenses = [
            row
            for row in categories
            if row.get("type") == "expense" and row.get("state") != "merged"
        ]
        changes["category_ids"] = _select(expenses, changes["category_ids"], "Expense category")
    if "label_ids" in changes:
        labels = changes["label_ids"]
        if labels and (set(labels) - {row["id"] for row in api.list_labels()}):
            raise ValueError("Label IDs must come from list_labels")
        changes["label_ids"] = sorted(set(labels)) or None

    fields = {_BUDGET_FIELDS[key]: value for key, value in changes.items()}
    if not current or fields.keys() & {"period", "startDate", "endDate"}:
        dates = {**current, **fields}
        if dates["period"] == "once":
            if not dates.get("endDate") or dates["endDate"] < dates["startDate"]:
                raise ValueError("A one-time budget requires end_date on or after start_date")
        elif "endDate" in fields:
            raise ValueError("end_date applies only to one-time budgets")
        else:
            fields["endDate"] = None
    return fields


def create_budget(
    api: Any, *, settings: BudgetSettings, preview_token: str | None
) -> dict[str, Any]:
    wallets, categories = _rows(api, "wallets"), _rows(api, "categories")
    fields = {
        "wallets": None,
        "categories": None,
        "notifyOnThresholdReached": True,
        **_budget_changes(api, settings, {}, wallets, categories),
        "modelVersion": 1,
        "kind": "custom",
        "users": [],
    }
    path, token, current = _new_target(api, "budget", fields, preview_token)
    wallet_ids, category_ids = _public_ids(wallets), _public_ids(categories)
    if current is not None:
        return {"status": "existing", "budget": _budget_view(current, wallet_ids, category_ids)}
    rows = _rows(api, "budgets")
    _check_creation_limit(_profile(api), rows, "custom budget")
    budget_id = path.rsplit("/", 1)[-1]
    if preview_token is None:
        return {
            "status": "preview",
            "budget": _budget_view({**fields, "_id": budget_id}, wallet_ids, category_ids),
            "preview_token": token,
        }
    fields["path"] = {"user": api.firestore_user_id, "budget": budget_id}
    fields["position"] = 1 + max((row.get("position") or 0 for row in rows), default=-1)
    write = _write(f"{api._firestore_documents_name}/{path}", fields)
    document = _commit(api, path, fields, write)
    return {"status": "created", "budget": _budget_view(document, wallet_ids, category_ids)}


def update_budget(
    api: Any, *, budget_id: ResourceId, changes: BudgetChanges, preview_token: str | None
) -> dict[str, Any]:
    path, raw = _owned(api, "budgets", budget_id)
    current = _decode_document(raw)
    wallets, categories = _rows(api, "wallets"), _rows(api, "categories")
    fields = _budget_changes(api, changes, current, wallets, categories)
    status, after, token = _edit(api, path, raw, fields, preview_token)
    wallet_ids, category_ids = _public_ids(wallets), _public_ids(categories)
    result = {"status": status, "budget": _budget_view(after, wallet_ids, category_ids)}
    if token:
        result.update(before=_budget_view(current, wallet_ids, category_ids), preview_token=token)
    return result

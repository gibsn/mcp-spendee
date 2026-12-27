import datetime as dt
from copy import deepcopy
from types import SimpleNamespace

import pytest
from spendee import SpendeeFirestoreError
from spendee.firestore import _decode_document, _encode_value

from mcp_spendee import management as manage


class Firestore:
    firestore_user_id = "test-user"
    _firestore_documents_url = "https://firestore.invalid/documents"
    _firestore_documents_name = "projects/test/databases/(default)/documents"

    def __init__(self):
        self.docs = {}
        self.commits = []
        self.put("users/test-user", subscription={"type": "premium"}, visibleWallets=["cash"])
        self.put(
            "users/test-user/wallets/cash",
            path={"user": "test-user", "wallet": "cash"},
            legacyId=10,
            startingBalance="15",
            name="Cash",
            type="cash",
            status="active",
            modelVersion=1,
            currency="RUB",
        )
        self.put("users/test-user/categories/food", legacyId=20, type="expense", state="active")
        self.put("users/test-user/categories/income", legacyId=21, type="income", state="active")

    def put(self, document_path, **data):
        self.docs[document_path] = {
            "name": f"{self._firestore_documents_name}/{document_path}",
            "fields": {key: _encode_value(value) for key, value in data.items()},
            "updateTime": "2026-12-01T00:00:00Z",
        }

    def _firestore_collection(self, path):
        return [
            _decode_document(doc) for key, doc in self.docs.items() if key.rsplit("/", 1)[0] == path
        ]

    def _firestore_request(self, method, url, **kwargs):
        if method == "GET":
            path = url.removeprefix(self._firestore_documents_url + "/")
            if path not in self.docs:
                raise SpendeeFirestoreError("Firestore request failed with HTTP 404: Missing")
            return SimpleNamespace(json=lambda: deepcopy(self.docs[path]))

        assert method == "POST"
        assert url == self._firestore_documents_url + ":commit"
        writes = kwargs["json"]["writes"]
        new_docs = deepcopy(self.docs)
        revision = f"2026-12-27T00:00:{len(self.commits):02d}Z"
        for write in writes:
            update = write.get("update")
            name = update["name"] if update else write["transform"]["document"]
            path = name.removeprefix(self._firestore_documents_name + "/")
            precondition = write["currentDocument"]
            if precondition == {"exists": False}:
                assert path not in new_docs
                new_docs[path] = {"name": name, "fields": {}}
            else:
                assert precondition == {"updateTime": new_docs[path]["updateTime"]}
            doc = new_docs[path]
            if update:
                assert write.get("updateMask", {"fieldPaths": list(update["fields"])}) == {
                    "fieldPaths": list(update["fields"])
                }
                doc["fields"].update(update["fields"])
            transforms = (
                write["updateTransforms"] if update else write["transform"]["fieldTransforms"]
            )
            for transform in transforms:
                field = transform["fieldPath"]
                if transform.get("setToServerValue") == "REQUEST_TIME":
                    doc["fields"][field] = {"timestampValue": revision}
                else:
                    assert field == "visibleWallets"
                    values = doc["fields"][field]["arrayValue"]["values"]
                    for value in transform["appendMissingElements"]["values"]:
                        if value not in values:
                            values.append(value)
            doc["updateTime"] = revision
        self.docs = new_docs
        self.commits.append(writes)
        return SimpleNamespace(json=dict)

    def list_firestore_currencies(self):
        return [{"code": "RUB", "replaced_by": None}]

    def list_labels(self):
        return [{"id": "label"}]


def wallet(api, token=None, **settings):
    return manage.create_wallet(
        api,
        **{
            "name": "Trip",
            "currency": "rub",
            "starting_balance": "-10.210",
            "color": None,
            **settings,
        },
        preview_token=token,
    )


def budget(api, token=None, **settings):
    return manage.create_budget(
        api,
        settings=manage.BudgetSettings(
            **{
                "name": "Food",
                "currency": "RUB",
                "limit": "100.50",
                "start_date": dt.date(2027, 1, 1),
                "wallet_ids": [10],
                "category_ids": [20],
                **settings,
            }
        ),
        preview_token=token,
    )


def edit_budget(api, budget_id, token=None, **changes):
    return manage.update_budget(
        api, budget_id=budget_id, changes=manage.BudgetChanges(**changes), preview_token=token
    )


def test_wallet_create_is_atomically_visible_and_retryable():
    api = Firestore()
    preview = wallet(api)
    assert preview["status"] == "preview"
    assert preview["wallet"]["starting_balance"] == "-10.21"
    assert not api.commits
    with pytest.raises(ValueError, match="settings changed"):
        wallet(api, preview["preview_token"], name="Different")

    created = wallet(api, preview["preview_token"])
    assert created["status"] == "created"
    assert created["wallet"] == preview["wallet"]
    wallet_id = created["wallet"]["id"]
    assert _decode_document(api.docs["users/test-user"])["visibleWallets"] == ["cash", wallet_id]
    fields = _decode_document(api.docs[f"users/test-user/wallets/{wallet_id}"])
    assert fields["visibleCategories"] == ["food", "income"]
    assert fields["path"] == {"user": "test-user", "wallet": wallet_id}
    assert wallet(api, preview["preview_token"])["status"] == "existing"
    assert len(api.commits) == 1


def test_wallet_patch_preserves_other_fields_and_rejects_stale_preview():
    api = Firestore()
    path = "users/test-user/wallets/cash"
    settings = {"wallet_id": 10, "name": "New name", "starting_balance": None, "color": None}
    preview = manage.update_wallet(api, **settings, preview_token=None)
    api.docs[path]["updateTime"] = "2026-12-02T00:00:00Z"
    with pytest.raises(ValueError, match="changed this record"):
        manage.update_wallet(api, **settings, preview_token=preview["preview_token"])
    preview = manage.update_wallet(api, **settings, preview_token=None)
    updated = manage.update_wallet(api, **settings, preview_token=preview["preview_token"])
    assert updated["status"] == "updated"
    assert updated["wallet"]["starting_balance"] == "15"
    assert api.commits[0][0]["updateMask"] == {"fieldPaths": ["name"]}
    assert (
        manage.update_wallet(api, **settings, preview_token=preview["preview_token"])["status"]
        == "unchanged"
    )
    assert len(api.commits) == 1


def test_budget_create_list_and_patch_keep_record_metadata():
    api = Firestore()
    preview = budget(api, period="once", end_date="2027-01-31", label_ids=["label"])
    assert not api.commits
    created = budget(
        api, preview["preview_token"], period="once", end_date="2027-01-31", label_ids=["label"]
    )
    saved = created["budget"]
    assert saved == preview["budget"]
    assert saved["limit"] == "100.5"
    assert saved["wallet_ids"] == [10]
    assert saved["category_ids"] == [20]
    assert manage.list_budgets(api) == [saved]
    assert (
        budget(
            api, preview["preview_token"], period="once", end_date="2027-01-31", label_ids=["label"]
        )["status"]
        == "existing"
    )

    path = f"users/test-user/budgets/{saved['id']}"
    api.docs[path]["fields"]["legacyId"] = _encode_value(123)
    api.docs[path]["fields"]["users"] = _encode_value(["existing-user"])
    changes = {"period": "week", "wallet_ids": [], "notifications": False}
    preview = edit_budget(api, 123, **changes)
    assert preview["before"]["end_date"] == "2027-01-31"
    result = edit_budget(api, 123, preview["preview_token"], **changes)
    assert result["status"] == "updated"
    assert result["budget"]["end_date"] is None
    assert result["budget"]["wallet_ids"] is None
    assert result["budget"]["category_ids"] == [20]
    assert result["budget"]["label_ids"] == ["label"]
    assert result["budget"]["notifications"] is False
    assert _decode_document(api.docs[path])["users"] == ["existing-user"]
    assert len(api.commits) == 2


def test_invalid_budget_filters_dates_and_free_creation_limits():
    api = Firestore()
    with pytest.raises(ValueError, match="Expense category ID"):
        budget(api, category_ids=[21])
    with pytest.raises(ValueError, match="requires end_date"):
        budget(api, period="once")
    with pytest.raises(ValueError, match="applies only"):
        budget(api, end_date="2027-01-30")

    preview = budget(api)
    budget(api, preview["preview_token"])
    api.put("users/test-user", subscription={"type": "free"}, visibleWallets=["cash"])
    with pytest.raises(ValueError, match="subscription"):
        wallet(api)
    with pytest.raises(ValueError, match="subscription"):
        budget(api)
    assert len(api.commits) == 1

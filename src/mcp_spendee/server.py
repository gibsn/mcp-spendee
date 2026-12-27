from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import anyio
from mcp.server.fastmcp import FastMCP

from mcp_spendee.client import (
    ResourceId,
    SpendeeGateway,
    TransactionType,
)
from mcp_spendee.config import Settings
from mcp_spendee.diagnostics import CallTrace, configure_logging, current_trace, event, span
from mcp_spendee.management import BudgetChanges, BudgetSettings

mcp = FastMCP(
    "Spendee",
    instructions=(
        "Read personal finance data from Spendee. Preview wallet and budget writes and "
        "move_transaction before passing the preview_token. Always preview create_transaction "
        "before confirming it, and use a unique request_id for each intended transaction create."
    ),
)

_settings = Settings.from_env()
_gateway = SpendeeGateway(_settings)
_MANAGEMENT_WRITES = {"create_wallet", "update_wallet", "create_budget", "update_budget"}


async def _run_tool(function: Callable[..., Any], **kwargs: Any) -> Any:
    trace = CallTrace()
    token = current_trace.set(trace)
    started = time.monotonic()
    try:
        try:
            request_id = str(mcp.get_context().request_id)
        except (LookupError, ValueError):
            request_id = None
        # MCP request IDs are protocol correlation IDs, never create request_id values.
        event(
            "tool_start",
            tool=function.__name__,
            mcp_request_id=request_id,
            confirm=kwargs.get("confirm") if function.__name__ == "create_transaction" else None,
            has_preview_token=(
                bool(kwargs.get("preview_token"))
                if function.__name__ in _MANAGEMENT_WRITES
                else None
            ),
        )

        def worker() -> Any:
            event("worker_start", queue_ms=round((time.monotonic() - started) * 1000))
            try:
                with span("worker", tool=function.__name__):
                    result = function(**kwargs)
                    if function.__name__ in _MANAGEMENT_WRITES:
                        event(
                            "management_result",
                            status=result["status"],
                            after_cancel=trace.cancelled.is_set(),
                        )
                    elif isinstance(result, dict) and result.get("status") in {
                        "preview",
                        "created",
                        "existing",
                        "moved",
                        "already_moved",
                        "created_labels_failed",
                    }:
                        event(
                            "transaction_result",
                            status=result["status"],
                            after_cancel=trace.cancelled.is_set(),
                        )
                    return result
            finally:
                event("worker_finished", after_cancel=trace.cancelled.is_set())

        try:
            result = await anyio.to_thread.run_sync(worker, abandon_on_cancel=True)
        except anyio.get_cancelled_exc_class():
            trace.cancelled.set()
            event(
                "tool_cancelled",
                elapsed_ms=round((time.monotonic() - started) * 1000),
                worker_may_be_running=True,
            )
            raise
        except Exception as exc:
            event(
                "tool_error",
                elapsed_ms=round((time.monotonic() - started) * 1000),
                error_type=type(exc).__name__,
            )
            raise
        event(
            "tool_end",
            elapsed_ms=round((time.monotonic() - started) * 1000),
            rows=len(result) if isinstance(result, list) else None,
        )
        return result
    finally:
        current_trace.reset(token)


@mcp.tool()
def spendee_status() -> dict[str, object]:
    """Check whether credentials and local Spendee settings are configured."""
    return _settings.status()


@mcp.tool()
async def list_wallets() -> list[dict[str, Any]]:
    """List Spendee wallets with Firestore-compatible IDs and currencies."""
    return await _run_tool(_gateway.list_wallets)


@mcp.tool()
async def create_wallet(
    name: str,
    currency: str,
    starting_balance: str | float = "0",
    color: str | None = None,
    preview_token: str | None = None,
) -> dict[str, Any]:
    """Preview or create a manual wallet visible in Spendee.

    Use a Spendee currency code such as RUB. Starting balance may be negative.
    Color is optional and takes #RRGGBB. First omit preview_token. Check the
    preview, then repeat the same arguments with its token. Retry an uncertain
    create with that same token.
    """
    return await _run_tool(
        _gateway.create_wallet,
        name=name,
        currency=currency,
        starting_balance=starting_balance,
        color=color,
        preview_token=preview_token,
    )


@mcp.tool()
async def update_wallet(
    wallet_id: ResourceId,
    name: str | None = None,
    starting_balance: str | float | None = None,
    color: str | None = None,
    preview_token: str | None = None,
) -> dict[str, Any]:
    """Preview or edit the name, starting balance or color of an owned manual wallet.

    Use an ID from list_wallets. Changing the starting balance shifts the wallet
    balance by the same amount. Omit fields to keep their current values. First
    omit preview_token, review before and after, then repeat with its token.
    """
    return await _run_tool(
        _gateway.update_wallet,
        wallet_id=wallet_id,
        name=name,
        starting_balance=starting_balance,
        color=color,
        preview_token=preview_token,
    )


@mcp.tool()
async def list_budgets() -> list[dict[str, Any]]:
    """List budgets with their limits, periods, and wallet, category and label filters."""
    return await _run_tool(_gateway.list_budgets)


@mcp.tool()
async def create_budget(
    settings: BudgetSettings, preview_token: str | None = None
) -> dict[str, Any]:
    """Preview or create a custom budget with a positive limit and a start date.

    Dates use YYYY-MM-DD. A one-time budget also requires end_date. Use IDs
    from list_wallets, list_categories (expense) and list_labels. An omitted or
    empty filter includes all items of that type. First omit preview_token.
    Check the preview, then repeat the same settings with its token. Retry an
    uncertain create with that same token.
    """
    return await _run_tool(_gateway.create_budget, settings=settings, preview_token=preview_token)


@mcp.tool()
async def update_budget(
    budget_id: ResourceId, changes: BudgetChanges, preview_token: str | None = None
) -> dict[str, Any]:
    """Preview or edit a budget by ID from list_budgets.

    Omitted settings are kept. Pass [] for a filter to include all items of
    that type. Switching from once to a recurring period clears end_date.
    First omit preview_token, review before and after, then repeat with its token.
    """
    return await _run_tool(
        _gateway.update_budget,
        budget_id=budget_id,
        changes=changes,
        preview_token=preview_token,
    )


@mcp.tool()
async def list_labels() -> list[dict[str, str]]:
    """List modern Spendee labels from Firestore."""
    return await _run_tool(_gateway.list_labels)


@mcp.tool()
async def list_categories(
    wallet_id: ResourceId | None = None,
    category_type: TransactionType | None = None,
) -> list[dict[str, Any]]:
    """List Spendee categories, optionally filtered by wallet and expense/income type."""
    return await _run_tool(
        _gateway.list_categories,
        wallet_id=wallet_id,
        category_type=category_type,
    )


@mcp.tool()
async def list_transactions(
    wallet_id: ResourceId | None = None,
    offset: int = 0,
    limit: int | None = 100,
    include_labels: bool = False,
    date_from: str | None = None,
    date_to: str | None = None,
) -> list[dict[str, Any]]:
    """List transactions newest first, filtered in Firestore before fetching.

    date_from/date_to accept YYYY-MM-DD (inclusive UTC calendar dates) or
    ISO timestamps with an explicit offset (inclusive start, exclusive end).
    There is no implicit Moscow timezone for these filters. For duplicate
    prechecks use source dates with a one-day margin on each side, a wallet_id,
    include_labels=false and limit=null to fetch the complete date range.
    limit=null requires both bounds. Otherwise limit (1..1000, default 100)
    and offset apply per wallet; without wallet_id each wallet is queried.
    """
    return await _run_tool(
        _gateway.list_transactions,
        wallet_id=wallet_id,
        offset=offset,
        limit=limit,
        include_labels=include_labels,
        date_from=date_from,
        date_to=date_to,
    )


@mcp.tool()
async def create_transaction(
    wallet_id: ResourceId,
    category_id: ResourceId,
    amount: float,
    transaction_type: TransactionType,
    note: str | None = None,
    labels: list[str] | None = None,
    occurred_at: str | None = None,
    currency: str | None = None,
    exchange_rate: float | None = None,
    allow_duplicate: bool = False,
    confirm: bool = False,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Preview or create a transaction.

    Amount must always be positive. transaction_type controls whether Spendee
    receives a negative expense or positive income. currency defaults to the
    selected wallet's currency. For a different currency, preview without an
    exchange_rate first, then confirm with the returned foreign_rate as
    exchange_rate. First call with confirm=false; create only after checking
    the preview, then pass confirm=true and a unique request_id. Exact content
    is deduplicated against Firestore unless allow_duplicate=true; use that
    override only after the user confirms two genuinely separate identical
    operations.
    """
    return await _run_tool(
        _gateway.create_transaction,
        wallet_id=wallet_id,
        category_id=category_id,
        amount=amount,
        transaction_type=transaction_type,
        note=note,
        labels=labels,
        occurred_at=occurred_at,
        currency=currency,
        exchange_rate=exchange_rate,
        allow_duplicate=allow_duplicate,
        confirm=confirm,
        request_id=request_id,
    )


@mcp.tool()
async def move_transaction(
    source_wallet_id: ResourceId,
    target_wallet_id: ResourceId,
    transaction_id: str,
    preview_token: str | None = None,
) -> dict[str, Any]:
    """Preview or move one existing regular transaction between manual wallets.

    Wallet currencies must match. Use IDs from list_wallets and list_transactions.
    First omit preview_token. Check the source, destination and expense details
    in the preview, then pass its preview_token with the same IDs to commit.
    The move preserves the ID, category, dates, original exchange rate and
    labels. Retry an uncertain result with the same IDs and preview_token.
    This tool does not create a transfer or convert currency.
    """
    return await _run_tool(
        _gateway.move_transaction,
        source_wallet_id=source_wallet_id,
        target_wallet_id=target_wallet_id,
        transaction_id=transaction_id,
        preview_token=preview_token,
    )


def main() -> None:
    """Run the MCP server over stdio."""
    configure_logging()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()

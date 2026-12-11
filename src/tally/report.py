"""Read-side summaries for the dashboard (pure functions, no AWS calls)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal
from typing import Any

from tally.categorize import NON_SPENDING
from tally.splits import expand_splits


def is_spend(item: dict[str, Any]) -> bool:
    """A charge that counts as spending: money out, not a transfer or income."""
    return Decimal(str(item["amount"])) < 0 and item.get("category") not in NON_SPENDING


def shown_balance(account: dict[str, Any]) -> Decimal:
    """The balance to show and plan with. For a cash account that's the available balance when the
    bank sends one (it excludes holds). For a card that carries a balance, SimpleFIN reports what you
    owe as a negative balance, and its "available" is credit left (some issuers send 0.00), so show the
    balance owed."""
    balance = Decimal(str(account["balance"]))
    available = account.get("available_balance")
    if balance < 0 or available is None:
        return balance
    return Decimal(str(available))


def account_label(account: dict[str, Any]) -> str:
    """Display name for an account: institution + account name, e.g. "Example Bank Checking (1234)"."""
    return f"{account.get('org_name') or ''} {account.get('name') or account.get('account_id', '')}".strip()


def merchant_breakdown(items: Iterable[dict[str, Any]], category: str) -> list[dict[str, Any]]:
    """Spending in one category grouped by merchant, largest total first.

    Totals are positive dollars. Ties sort by merchant name so the order is stable.
    """
    totals: dict[str, Decimal] = defaultdict(Decimal)
    counts: dict[str, int] = defaultdict(int)
    for item in expand_splits(items):
        if item.get("category") == category and is_spend(item):
            merchant = item.get("merchant") or item.get("description") or "(unknown)"
            totals[merchant] += -Decimal(str(item["amount"]))
            counts[merchant] += 1
    rows = [{"merchant": m, "transactions": counts[m], "total": totals[m]} for m in totals]
    return sorted(rows, key=lambda r: (-r["total"], r["merchant"]))

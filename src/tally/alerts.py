"""Builds the alert digest. Pure functions: no AWS calls here."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from .budgets import BudgetAlert
from .categorize import NON_SPENDING
from .models import Account, ProviderError
from .recurring import RecurringCharge
from .splits import expand_splits


@dataclass
class DigestInput:
    month_label: str
    month_spend: Decimal
    monthly_budget: Decimal | None
    large_threshold: Decimal | None
    low_balance_threshold: Decimal | None
    new_posted: list[dict] = field(default_factory=list)  # items with merchant, amount, local_date
    accounts: list[Account] = field(default_factory=list)
    new_recurring: list[RecurringCharge] = field(default_factory=list)
    errors: list[ProviderError] = field(default_factory=list)
    budget_alerts: list[BudgetAlert] = field(default_factory=list)  # only ones not yet sent this month
    # Low cash accounts to report. None = report every low account (no de-duplication).
    low_balance_accounts: list[Account] | None = None
    splits_to_review: list[dict] = field(default_factory=list)  # charge changed after it was split


def month_spend(items: list[dict]) -> Decimal:
    """Net spending for a month: charges minus refunds, excluding transfers and income.

    A refund (positive amount) in a spending category reduces the total; never below zero.
    """
    total = Decimal(0)
    for i in expand_splits(items):
        if i.get("category") in NON_SPENDING:
            continue
        total -= Decimal(str(i["amount"]))
    return max(total, Decimal(0))


# Credit cards normally carry a balance owed, which SimpleFIN reports as negative.
# Low-balance alerts only make sense for cash accounts.
_CREDIT_HINTS = ("CREDIT", "CARD", "VISA", "MASTERCARD", "AMEX", "AMERICAN EXPRESS", "DISCOVER", "LOAN", "MORTGAGE")


def is_cash_account(a: Account) -> bool:
    name = f"{a.org_name} {a.name}".upper()
    return not any(h in name for h in _CREDIT_HINTS)


def _money(value: Decimal) -> str:
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.2f}"


def low_balance_accounts(accounts: list[Account], threshold: Decimal | None) -> list[Account]:
    """Cash accounts whose spendable balance is under the threshold."""
    if threshold is None:
        return []
    return [a for a in accounts if is_cash_account(a) and _spendable(a) < threshold]


def spendable(a: Account) -> Decimal:
    return _spendable(a)


def _spendable(a: Account) -> Decimal:
    return a.available_balance if a.available_balance is not None else a.balance


def _sanitize(text: str, limit: int = 200) -> str:
    """Provider messages are untrusted: printable characters only, length-capped."""
    return "".join(ch for ch in text if ch.isprintable())[:limit]


def build_digest(d: DigestInput) -> tuple[str, str] | None:
    """Return (subject, body), or None if there's nothing worth an email."""
    sections: list[str] = []
    flags: list[str] = []

    if d.errors:
        flags.append("connection issue")
        lines = [f"  - [{e.code}] {_sanitize(e.msg)}" for e in d.errors]
        sections.append("Bank connection problems (fix in SimpleFIN Bridge):\n" + "\n".join(lines))

    if d.large_threshold is not None:
        large = [t for t in d.new_posted if -Decimal(str(t["amount"])) >= d.large_threshold]
        if large:
            flags.append("large charge")
            lines = [f"  - {t['local_date']}  {t['merchant']}  {_money(Decimal(str(t['amount'])))}" for t in large]
            sections.append(f"Charges of {_money(d.large_threshold)} or more:\n" + "\n".join(lines))

    over = [a.status for a in d.budget_alerts if a.threshold >= 100]
    near = [a.status for a in d.budget_alerts if a.threshold < 100]
    if over:
        flags.append("over budget")
        lines = [f"  - {s.label}: {_money(s.spent)} of {_money(s.limit)} ({_money(s.spent - s.limit)} over)"
                 for s in over]
        sections.append(f"Over budget for {d.month_label}:\n" + "\n".join(lines))
    if near:
        flags.append("budget at 80%")
        lines = [f"  - {s.label}: {_money(s.spent)} of {_money(s.limit)} ({s.pct}%, {_money(s.remaining)} left)"
                 for s in near]
        sections.append(f"Approaching budget for {d.month_label}:\n" + "\n".join(lines))

    if d.low_balance_threshold is not None:
        low = (d.low_balance_accounts if d.low_balance_accounts is not None
               else low_balance_accounts(d.accounts, d.low_balance_threshold))
        if low:
            flags.append("low balance")
            lines = [f"  - {a.org_name} {a.name}: {_money(_spendable(a))}" for a in low]
            sections.append(f"Balances under {_money(d.low_balance_threshold)}:\n" + "\n".join(lines))

    if d.splits_to_review:
        flags.append("split to review")
        lines = [f"  - {i['local_date']}  {i.get('merchant', '')}  now {_money(Decimal(str(i['amount'])))}"
                 for i in d.splits_to_review]
        sections.append("These charges changed after you split them; open the dashboard to fix the split:\n"
                        + "\n".join(lines))

    if d.new_recurring:
        flags.append("new recurring charge")
        lines = [
            f"  - {r.merchant}: ~{_money(r.typical_amount)} {r.cadence}, next around {r.next_expected:%b %d}"
            for r in d.new_recurring
        ]
        sections.append("New recurring charges detected:\n" + "\n".join(lines))

    if not sections:
        return None
    subject = "Tally: " + ", ".join(flags)
    footer = f"\n\nMonth to date ({d.month_label}): {_money(d.month_spend)} spent"
    if d.monthly_budget is not None:
        footer += f" of {_money(d.monthly_budget)} budget"
    return subject[:100], "\n\n".join(sections) + footer + "."

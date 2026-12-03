"""Builds the alert digest. Pure functions: no AWS calls here."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from .categorize import NON_SPENDING
from .models import Account, ProviderError
from .recurring import RecurringCharge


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


def month_spend(items: list[dict]) -> Decimal:
    """Total money out for a month, excluding transfers and income."""
    total = Decimal(0)
    for i in items:
        amount = Decimal(str(i["amount"]))
        if amount < 0 and i.get("category") not in NON_SPENDING:
            total += -amount
    return total


def _money(value: Decimal) -> str:
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.2f}"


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

    if d.monthly_budget is not None and d.month_spend > d.monthly_budget:
        flags.append("over budget")
        sections.append(
            f"Over budget for {d.month_label}: spent {_money(d.month_spend)} of "
            f"{_money(d.monthly_budget)} ({_money(d.month_spend - d.monthly_budget)} over)."
        )

    if d.low_balance_threshold is not None:
        low = [a for a in d.accounts if _spendable(a) < d.low_balance_threshold]
        if low:
            flags.append("low balance")
            lines = [f"  - {a.org_name} {a.name}: {_money(_spendable(a))}" for a in low]
            sections.append(f"Balances under {_money(d.low_balance_threshold)}:\n" + "\n".join(lines))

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

"""Debt payoff: balances, interest, payoff dates, and what extra payments save. Pure functions.

A debt's balance comes from a connected account (the card's own balance, e.g. Amex) or from a
balance you enter from a statement (e.g. a closed store card). For an entered balance, payments
Tally sees after the statement date are taken off and interest is added, so the estimate stays
close until you enter the next statement.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from .bills import add_months, compact, slug

CENT = Decimal("0.01")
MAX_MONTHS = 600  # 50 years: beyond this, call it "never"


@dataclass(frozen=True)
class Debt:
    name: str
    apr: Decimal                       # percent, e.g. 28.74
    payment: Decimal                   # what you plan to pay each month
    balance: Decimal | None = None     # entered from a statement (owed, positive)
    balance_date: date | None = None
    account_id: str | None = None      # or: a connected account whose balance is the debt
    match: str = ""                    # text of your payments, "A|B", to count them after balance_date

    @property
    def key(self) -> str:
        return slug(self.name)


@dataclass(frozen=True)
class Payoff:
    months: int | None        # None = the payment never pays it off
    interest: Decimal         # total interest from here to paid off
    paid_off: date | None


def payoff(balance: Decimal, apr: Decimal, payment: Decimal, start: date) -> Payoff:
    """Month by month: interest on the balance, then the payment."""
    rate = apr / Decimal(1200)
    bal, interest, months = balance, Decimal(0), 0
    while bal > 0:
        charge = (bal * rate).quantize(CENT, ROUND_HALF_UP)
        if payment <= charge or months >= MAX_MONTHS:
            return Payoff(None, interest, None)
        interest += charge
        bal = bal + charge - payment
        months += 1
    return Payoff(months, interest, add_months(start, months) if months else start)


@dataclass(frozen=True)
class DebtStatus:
    debt: Debt
    balance: Decimal          # owed now (estimated for entered balances)
    source: str               # "connected" or "estimated from <date>"
    monthly_interest: Decimal
    plan: Payoff
    paid_since: Decimal = Decimal(0)

    @property
    def payoff_text(self) -> str:
        if self.balance <= 0:
            return "paid off"
        if self.plan.months is None:
            return "never at this payment: it doesn't cover the interest"
        return f"{self.plan.paid_off:%b %Y} ({self.plan.months} months, ${self.plan.interest:,.2f} interest)"


def current_balance(d: Debt, accounts: list[dict[str, Any]], items: list[dict[str, Any]],
                    today: date) -> tuple[Decimal, str, Decimal]:
    """(owed now, where it came from, payments counted since the statement)."""
    if d.account_id:
        a = next((x for x in accounts if x["account_id"] == d.account_id), None)
        if a is not None:
            # SimpleFIN reports a card's balance owed as negative.
            return max(-Decimal(str(a["balance"])), Decimal(0)), "connected", Decimal(0)
    if d.balance is None:
        return Decimal(0), "no balance yet", Decimal(0)
    since = d.balance_date or today
    pats = [p for p in (compact(x) for x in d.match.split("|")) if p]
    paid = sum((-Decimal(str(i["amount"])) for i in items
                if pats and Decimal(str(i["amount"])) < 0 and date.fromisoformat(i["local_date"]) > since
                and any(p in compact(i.get("description", "")) for p in pats)), Decimal(0))
    days = max((today - since).days, 0)
    interest = (d.balance * d.apr / Decimal(36500) * days).quantize(CENT, ROUND_HALF_UP)
    return max(d.balance + interest - paid, Decimal(0)), f"estimated from {since:%b %d}", paid


def status(d: Debt, accounts: list[dict[str, Any]], items: list[dict[str, Any]], today: date) -> DebtStatus:
    bal, source, paid = current_balance(d, accounts, items, today)
    return DebtStatus(d, bal, source, (bal * d.apr / Decimal(1200)).quantize(CENT, ROUND_HALF_UP),
                      payoff(bal, d.apr, d.payment, today), paid)


def avalanche(statuses: list[DebtStatus]) -> list[DebtStatus]:
    """Highest interest rate first: where extra money saves the most."""
    return sorted((s for s in statuses if s.balance > 0), key=lambda s: (-s.debt.apr, s.debt.name))


def what_if_extra(s: DebtStatus, extra: Decimal, today: date) -> tuple[int | None, Decimal]:
    """(months sooner, interest saved) by paying `extra` more each month on this debt."""
    faster = payoff(s.balance, s.debt.apr, s.debt.payment + extra, today)
    if faster.months is None:
        return None, Decimal(0)
    if s.plan.months is None:
        return None, Decimal(0)
    return s.plan.months - faster.months, (s.plan.interest - faster.interest).quantize(CENT)


def debt_lines(statuses: list[DebtStatus]) -> list[str]:
    """Short lines for the weekly plan email."""
    out = []
    for s in avalanche(statuses):
        out.append(f"  {s.debt.name}: ${s.balance:,.2f} at {s.debt.apr}%, "
                   f"${s.debt.payment:,.2f}/mo -> {s.payoff_text}")
    return out

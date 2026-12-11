"""Monthly budgets: per category plus one overall cap. Pure functions, no AWS calls.

Budgets are set in the dashboard and stored in DynamoDB (PK "BUDGETS"). Spending uses the
same rules as the monthly total: transfers and income never count, and refunds net against
their own category (a category's spend never goes below zero).
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from .categorize import NON_SPENDING
from .splits import expand_splits

OVERALL = "__overall__"  # storage key for the all-categories budget
WARN_PCT = Decimal(80)    # first email when spending reaches 80% of a budget
OVER_PCT = Decimal(100)   # second email when spending goes over the budget

CENT = Decimal("0.01")


def label(key: str) -> str:
    return "Overall" if key == OVERALL else key


def category_spend(items: list[dict[str, Any]]) -> dict[str, Decimal]:
    """Net spending per category for a set of transactions (charges minus refunds, floor 0)."""
    totals: dict[str, Decimal] = {}
    for i in expand_splits(items):
        cat = i.get("category")
        if not cat or cat in NON_SPENDING:
            continue
        totals[cat] = totals.get(cat, Decimal(0)) - Decimal(str(i["amount"]))
    return {c: max(v, Decimal(0)) for c, v in totals.items()}


@dataclass(frozen=True)
class BudgetStatus:
    key: str
    limit: Decimal
    spent: Decimal
    expected_by_now: Decimal  # straight-line pace: limit x (days elapsed / days in month)

    @property
    def label(self) -> str:
        return label(self.key)

    @property
    def pct(self) -> Decimal:
        return (self.spent / self.limit * 100).quantize(Decimal(1), ROUND_HALF_UP) if self.limit else Decimal(0)

    @property
    def remaining(self) -> Decimal:
        return self.limit - self.spent

    @property
    def level(self) -> int:
        """Highest alert threshold reached: 0, 80 (warning) or 100 (over budget)."""
        if self.spent > self.limit:
            return int(OVER_PCT)
        if self.spent * 100 >= self.limit * WARN_PCT:
            return int(WARN_PCT)
        return 0

    @property
    def pace_note(self) -> str:
        if self.spent > self.limit:
            return f"over by ${self.spent - self.limit:,.2f}"
        diff = (self.spent - self.expected_by_now).quantize(CENT)
        if diff > 0:
            return f"${diff:,.2f} above pace"
        return "on or under pace"


def month_fraction(month: str, today: date) -> Decimal:
    """Share of `month` (YYYY-MM) elapsed as of `today`: 1 for past months, 0 for future ones."""
    year, mon = (int(x) for x in month.split("-"))
    days = calendar.monthrange(year, mon)[1]
    if (today.year, today.month) > (year, mon):
        return Decimal(1)
    if (today.year, today.month) < (year, mon):
        return Decimal(0)
    return Decimal(today.day) / Decimal(days)


def budget_statuses(budgets: dict[str, Decimal], items: list[dict[str, Any]], month: str,
                    today: date) -> list[BudgetStatus]:
    """Progress for every budget in `month`: overall first, then the fullest categories."""
    items = expand_splits(items)
    by_cat = category_spend(items)
    # Overall = net of everything, floored once (same as the dashboard's "Spent" figure).
    overall = max(sum((-Decimal(str(i["amount"])) for i in items
                       if i.get("category") and i.get("category") not in NON_SPENDING), Decimal(0)), Decimal(0))
    frac = month_fraction(month, today)
    out = []
    for key, limit in budgets.items():
        if limit <= 0:
            continue
        spent = overall if key == OVERALL else by_cat.get(key, Decimal(0))
        out.append(BudgetStatus(key, limit, spent, (limit * frac).quantize(CENT)))
    return sorted(out, key=lambda s: (s.key != OVERALL, -s.spent / s.limit, s.key))


@dataclass(frozen=True)
class BudgetAlert:
    status: BudgetStatus
    threshold: int  # 80 or 100


def thresholds_up_to(level: int) -> list[int]:
    """Thresholds to mark as sent once a `level` email goes out (100 also covers 80)."""
    return [t for t in (int(WARN_PCT), int(OVER_PCT)) if t <= level]


def due_alerts(statuses: list[BudgetStatus], already_sent: set[tuple[str, int]]) -> list[BudgetAlert]:
    """Alerts to email now: each budget's highest level reached, unless already sent this month.

    Going straight past 100% sends only the 100% email (the 80% one would be stale news).
    """
    return [
        BudgetAlert(s, s.level)
        for s in statuses
        if s.level and (s.key, s.level) not in already_sent
    ]

"""Recurring-charge (subscription/bill) detection from transaction history."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from statistics import median

# name -> (nominal days, min interval, max interval)
CADENCES = {
    "weekly": (7, 6, 8),
    "biweekly": (14, 12, 16),
    "monthly": (30, 26, 34),
    "quarterly": (91, 84, 98),
}


@dataclass(frozen=True)
class Charge:
    day: date
    merchant: str
    amount: Decimal  # negative = money out


@dataclass(frozen=True)
class RecurringCharge:
    merchant: str
    cadence: str
    typical_amount: Decimal  # positive number, the usual charge
    occurrences: int
    last_date: date
    next_expected: date


def detect_recurring(
    charges: list[Charge],
    today: date,
    min_occurrences: int = 3,
    amount_tolerance: Decimal = Decimal("0.20"),
) -> list[RecurringCharge]:
    """Find merchants charged at a regular cadence with a stable amount.

    Rules: at least `min_occurrences` debits on distinct days; >= 80% of the
    intervals fall in one cadence band; every amount within `amount_tolerance`
    of the median; the last charge is recent enough that it's still active.
    """
    by_merchant: dict[str, dict[date, Decimal]] = {}
    for c in charges:
        if c.amount >= 0 or c.merchant == "UNKNOWN":
            continue
        days = by_merchant.setdefault(c.merchant, {})
        days[c.day] = days.get(c.day, Decimal(0)) + (-c.amount)  # same-day charges combine

    found: list[RecurringCharge] = []
    for merchant, per_day in by_merchant.items():
        if len(per_day) < min_occurrences:
            continue
        days = sorted(per_day)
        amounts = [per_day[d] for d in days]
        intervals = [(b - a).days for a, b in zip(days, days[1:], strict=False)]

        cadence = _match_cadence(intervals)
        if cadence is None:
            continue
        typical = Decimal(median(amounts))
        if typical <= 0 or any(abs(a - typical) > typical * amount_tolerance for a in amounts):
            continue
        nominal = CADENCES[cadence][0]
        if (today - days[-1]).days > nominal * 1.5:
            continue  # looks cancelled
        found.append(
            RecurringCharge(
                merchant=merchant,
                cadence=cadence,
                typical_amount=typical.quantize(Decimal("0.01")),
                occurrences=len(days),
                last_date=days[-1],
                next_expected=days[-1] + timedelta(days=nominal),
            )
        )
    return sorted(found, key=lambda r: r.typical_amount, reverse=True)


def _match_cadence(intervals: list[int]) -> str | None:
    if not intervals:
        return None
    for name, (_, lo, hi) in CADENCES.items():
        hits = sum(1 for i in intervals if lo <= i <= hi)
        if hits / len(intervals) >= 0.8:
            return name
    return None

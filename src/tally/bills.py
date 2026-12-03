"""Bills and the weekly plan. Pure functions: no AWS calls here.

A bill is something you pay on a schedule (monthly, every N months) or once on a date. Each
sync matches posted charges to bills, so due dates come from what actually happened:
next due = last payment + the bill's interval, on its due day if one is set.

The weekly plan answers one question every Sunday: how much can I spend in the next 7 days
and still cover the bills of the 7 days after that?
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

CENT = Decimal("0.01")
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
GRACE_DAYS = 3  # a payment can take a few days to post before a bill counts as overdue


def compact(text: str) -> str:
    """Upper-case letters and digits only, so "Apple.com/Bill" matches "APPLE COM BILL"."""
    return re.sub(r"[^A-Z0-9]", "", text.upper())


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "bill"


def add_months(d: date, months: int, day: int | None = None) -> date:
    """`d` moved by `months`, on `day` (or d's day), clamped to the month's last day."""
    idx = d.year * 12 + d.month - 1 + months
    year, month = divmod(idx, 12)
    month += 1
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(day or d.day, last))


@dataclass(frozen=True)
class Bill:
    name: str
    amount: Decimal
    every_months: int = 1          # 0 = a one-off on `due_date`
    due_day: int | None = None     # day of the month it's due, if known
    due_date: date | None = None   # one-offs only
    match: str = ""                # "A|B": text in the bank description; blank = match the exact amount
    active: bool = True

    @property
    def key(self) -> str:
        suffix = f"-{self.due_date.isoformat()}" if self.every_months == 0 and self.due_date else ""
        return slug(self.name) + suffix

    @property
    def is_once(self) -> bool:
        return self.every_months == 0

    def patterns(self) -> list[str]:
        return [p for p in (compact(x) for x in self.match.split("|")) if p]


def match_payments(bills: list[Bill], charges: list[dict[str, Any]]) -> dict[str, tuple[date, Decimal]]:
    """Latest payment of each recurring bill: {bill key: (date, amount)}.

    A charge (money out) belongs to a bill whose pattern is in its description; when several
    bills match (Apple Music and iCloud both bill as APPLE.COM/BILL) the closest amount wins.
    A bill with no pattern matches only its exact amount, and only when no pattern matched.
    """
    recurring = [b for b in bills if b.active and not b.is_once]
    latest: dict[str, tuple[date, Decimal]] = {}
    for c in charges:
        amount = -Decimal(str(c["amount"]))
        if amount <= 0:
            continue
        text = compact(c.get("description", ""))
        hits = [b for b in recurring if any(p in text for p in b.patterns())]
        if not hits:
            hits = [b for b in recurring if not b.patterns() and abs(b.amount - amount) <= CENT]
        if not hits:
            continue
        bill = min(hits, key=lambda b: (abs(b.amount - amount), b.name))
        day = date.fromisoformat(c["local_date"])
        if bill.key not in latest or day > latest[bill.key][0]:
            latest[bill.key] = (day, amount)
    return latest


@dataclass(frozen=True)
class Due:
    bill: Bill
    when: date | None        # None = no date known yet
    last_paid: date | None = None
    last_amount: Decimal | None = None
    overdue: bool = False    # expected before today and no payment seen

    @property
    def amount(self) -> Decimal:
        return self.bill.amount


def next_due(bill: Bill, last_paid: date | None, today: date) -> Due:
    """When the bill is next due, from the last payment if there is one."""
    if bill.is_once:
        return Due(bill, bill.due_date)
    if last_paid:
        when = add_months(last_paid, bill.every_months, bill.due_day)
        if bill.due_day and when - last_paid < timedelta(days=15 * bill.every_months):
            when = add_months(when, bill.every_months, bill.due_day)  # paid early: that one's done
        return Due(bill, when, last_paid, overdue=when < today - timedelta(days=GRACE_DAYS))
    if bill.due_day:
        when = add_months(today, 0, bill.due_day)
        if when < today:
            when = add_months(today, 1, bill.due_day)
        return Due(bill, when)
    return Due(bill, None)


def schedule(bills: list[Bill], payments: dict[str, tuple[date, Decimal]], today: date) -> list[Due]:
    """Every active bill with its next due date, soonest first; one-offs already past are dropped."""
    out = []
    for b in bills:
        if not b.active:
            continue
        paid = payments.get(b.key)
        d = next_due(b, paid[0] if paid else None, today)
        if paid:
            d = Due(d.bill, d.when, paid[0], paid[1], d.overdue)
        if b.is_once and (d.when is None or d.when < today):
            continue
        out.append(d)
    return sorted(out, key=lambda d: (d.when is None, d.when or date.max, d.bill.name))


def occurrences(d: Due, start: date, end: date, today: date) -> list[date]:
    """Dates in [start, end] when this bill falls due. One expected before `today` and not seen
    paid yet is still owed, so it counts as due `today`."""
    if d.when is None:
        return []
    out, when = [], d.when
    while when <= end:
        effective = max(when, today)
        if start <= effective <= end:
            out.append(effective)
        if d.bill.is_once:
            break
        when = add_months(when, d.bill.every_months, d.bill.due_day)
    return out


@dataclass(frozen=True)
class PlanSettings:
    weekly_income: Decimal = Decimal(0)
    payday: int = 4                 # 0 = Monday ... 4 = Friday
    weekly_cap: Decimal = Decimal(0)
    buffer: Decimal = Decimal(0)    # never plan to go below this
    account_id: str | None = None   # the account bills are paid from


@dataclass
class Week:
    start: date
    end: date
    income: Decimal
    bills: list[tuple[date, Due]] = field(default_factory=list)

    @property
    def bills_total(self) -> Decimal:
        return sum((d.amount for _, d in self.bills), Decimal(0))


@dataclass
class WeekPlan:
    today: date
    cash: Decimal
    settings: PlanSettings
    this_week: Week
    next_week: Week
    undated: list[Due]
    reserve_next_week: Decimal      # held back now so next week's bills are covered
    undated_reserve: Decimal        # held back for bills with no date yet
    safe_to_spend: Decimal          # this week's spending that keeps every bill covered
    lowest: Decimal
    lowest_day: date

    @property
    def spend_limit(self) -> Decimal:
        """What to actually spend: the lower of your cap and what's safe."""
        cap = self.settings.weekly_cap
        return max(min(cap, self.safe_to_spend) if cap > 0 else self.safe_to_spend, Decimal(0))

    @property
    def warnings(self) -> list[str]:
        w = []
        if self.safe_to_spend < self.settings.weekly_cap:
            cap = _money(self.settings.weekly_cap)
            w.append(f"Safe to spend ({_money(self.safe_to_spend)}) is below your {cap} cap.")
        if self.lowest < self.settings.buffer:
            w.append(f"Projected balance dips to {_money(self.lowest)} on {self.lowest_day:%a %b %d}.")
        for _, d in self.this_week.bills:
            if d.overdue:
                w.append(f"{d.bill.name}: expected by {d.when:%b %d}, no payment seen since "
                         f"{d.last_paid:%b %d}. Check it was paid.")
        return w


def _paydays(start: date, end: date, weekday: int) -> list[date]:
    return [start + timedelta(days=i) for i in range((end - start).days + 1)
            if (start + timedelta(days=i)).weekday() == weekday]


def _week(start: date, today: date, dues: list[Due], s: PlanSettings) -> Week:
    end = start + timedelta(days=6)
    w = Week(start, end, s.weekly_income * len(_paydays(start, end, s.payday)))
    for d in dues:
        for when in occurrences(d, start, end, today):
            w.bills.append((when, d))
    w.bills.sort(key=lambda x: (x[0], x[1].bill.name))
    return w


def plan_week(today: date, cash: Decimal, dues: list[Due], s: PlanSettings) -> WeekPlan:
    """The next 7 days, and what to hold back for the 7 after.

    safe to spend = cash + this week's deposits - this week's bills - the buffer
                    - next week's shortfall (its bills + a week of spending - its deposits)
                    - bills with no known date (held back until they get one)
    """
    this_week = _week(today, today, dues, s)
    next_week = _week(today + timedelta(days=7), today, dues, s)
    undated = [d for d in dues if d.when is None]
    undated_reserve = sum((d.amount for d in undated), Decimal(0))
    reserve = max(next_week.bills_total + s.weekly_cap - next_week.income, Decimal(0))
    safe = (cash + this_week.income - this_week.bills_total - s.buffer - reserve - undated_reserve).quantize(CENT)

    plan = WeekPlan(today, cash, s, this_week, next_week, undated, reserve.quantize(CENT),
                    undated_reserve, safe, Decimal(0), today)

    # Day by day for 14 days, if you follow the plan: deposits on payday, bills on their dates,
    # this week's spend limit then next week's cap, each spread evenly over its week.
    bal, lowest, lowest_day = cash, cash, today
    for i in range(14):
        day = today + timedelta(days=i)
        if day.weekday() == s.payday:
            bal += s.weekly_income
        bal -= sum((d.amount for when, d in this_week.bills + next_week.bills if when == day), Decimal(0))
        bal -= (plan.spend_limit if i < 7 else s.weekly_cap) / 7
        if bal < lowest:
            lowest, lowest_day = bal, day
    plan.lowest, plan.lowest_day = lowest.quantize(CENT, ROUND_HALF_UP), lowest_day
    return plan


def _money(v: Decimal) -> str:
    return f"-${abs(v):,.2f}" if v < 0 else f"${v:,.2f}"


def format_plan(p: WeekPlan) -> tuple[str, str]:
    """(subject, body) for the Sunday email and `make week`. Names and amounts only."""
    w = p.this_week
    subject = f"Tally: week plan {w.start:%b %d}-{w.end:%b %d}, spend up to {_money(p.spend_limit)}"
    lines = [f"Week of {w.start:%a %b %d} - {w.end:%a %b %d}", ""]
    if p.warnings:
        lines += ["Heads up:"] + [f"  - {x}" for x in p.warnings] + [""]
    lines += [
        f"Spend up to:            {_money(p.spend_limit)}  "
        f"(cap {_money(p.settings.weekly_cap)}, safe {_money(p.safe_to_spend)})",
        "",
        f"Cash now:               {_money(p.cash)}",
        f"Deposits expected:     +{_money(w.income)}  ({WEEKDAYS[p.settings.payday]})",
        f"Bills this week:       -{_money(w.bills_total)}",
    ]
    lines += [f"    {when:%a %b %d}  {d.bill.name:<24}{_money(d.amount):>10}" for when, d in w.bills]
    lines += [
        f"Held for next week:    -{_money(p.reserve_next_week)}  "
        f"(bills {_money(p.next_week.bills_total)} + a week of spending - deposits {_money(p.next_week.income)})",
    ]
    if p.undated:
        lines.append(f"Held for undated bills:-{_money(p.undated_reserve)}  "
                     f"({', '.join(d.bill.name for d in p.undated)}: set a due day)")
    if p.settings.buffer:
        lines.append(f"Buffer kept:           -{_money(p.settings.buffer)}")
    lines += ["", f"Lowest projected balance (14 days): {_money(p.lowest)} on {p.lowest_day:%a %b %d}"]
    if p.next_week.bills:
        lines += ["", f"Next week ({p.next_week.start:%b %d}-{p.next_week.end:%b %d}):"]
        lines += [f"    {when:%a %b %d}  {d.bill.name:<24}{_money(d.amount):>10}" for when, d in p.next_week.bills]
    return subject[:100], "\n".join(lines)

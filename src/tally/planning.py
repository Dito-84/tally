"""Builds the weekly plan from what's stored. Shared by the Lambda, the dashboard and `make week`."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from .bills import WeekPlan, match_payments, plan_week, schedule
from .repository import Repository

LOOKBACK_DAYS = 100  # covers a bill paid every 2 or 3 months


def plan_account(accounts: list[dict[str, Any]], account_id: str | None) -> dict[str, Any] | None:
    """The account bills are paid from: the chosen one, else the first checking account."""
    if account_id:
        for a in accounts:
            if a["account_id"] == account_id:
                return a
    checking = [a for a in accounts if "CHECK" in f"{a.get('org_name', '')} {a.get('name', '')}".upper()]
    return (checking or accounts or [None])[0]


def last_deposit(items: list[dict[str, Any]], account_id: str | None, weekly_income: Decimal,
                 today: date) -> date | None:
    """Most recent paycheck-sized deposit into the bills account (at least half the expected
    weekly deposit, not a transfer between your own accounts)."""
    if weekly_income <= 0:
        return None
    days = [date.fromisoformat(i["local_date"]) for i in items
            if i.get("account_id") == account_id and i.get("category") != "Transfers"
            and Decimal(str(i["amount"])) >= weekly_income / 2
            and date.fromisoformat(i["local_date"]) <= today]
    return max(days, default=None)


def history(repo: Repository, today: date, days: int = LOOKBACK_DAYS) -> list[dict[str, Any]]:
    months = sorted({(today - timedelta(days=d)).strftime("%Y-%m") for d in range(0, days + 1, 10)})
    items: list[dict[str, Any]] = []
    for m in months:
        items.extend(repo.query_month(m))
    return items


def current_plan(repo: Repository, today: date, items: list[dict[str, Any]] | None = None) -> WeekPlan | None:
    """None until there's something to plan with (no bills and no weekly income set)."""
    settings = repo.get_plan_settings()
    bills = repo.list_bills()
    if not bills and settings.weekly_income == 0:
        return None
    acct = plan_account(repo.list_accounts(), settings.account_id)
    cash = Decimal(str(acct.get("available_balance", acct["balance"]))) if acct else Decimal(0)
    items = items if items is not None else history(repo, today)
    dues = schedule(bills, match_payments(bills, items), today)
    paid_in = last_deposit(items, acct["account_id"] if acct else None, settings.weekly_income, today)
    return plan_week(today, cash, dues, settings, paid_in)

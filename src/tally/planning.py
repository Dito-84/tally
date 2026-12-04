"""Builds the weekly plan from what's stored. Shared by the Lambda, the dashboard and `make week`."""

from __future__ import annotations

import os
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from .bills import WeekPlan, match_payments, plan_week, schedule
from .debts import DebtStatus, debt_lines, status
from .report import shown_balance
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


def balance_date(acct: dict[str, Any] | None) -> date | None:
    """The local day the bank last reported this account's balance (SimpleFIN `balance-date`)."""
    ts = int(acct.get("balance_date") or 0) if acct else 0
    if not ts:
        return None
    tz = ZoneInfo(os.environ.get("LOCAL_TIMEZONE", "America/New_York"))
    return datetime.fromtimestamp(ts, tz=UTC).astimezone(tz).date()


def latest_txn_date(items: list[dict[str, Any]], account_id: str | None, today: date) -> date | None:
    days = [date.fromisoformat(i["local_date"]) for i in items if i.get("account_id") == account_id]
    return max((d for d in days if d <= today), default=None)


def savings_account(accounts: list[dict[str, Any]], account_id: str | None) -> dict[str, Any] | None:
    """Where surplus goes: the chosen account, else one named like an emergency fund or savings."""
    if account_id:
        return next((a for a in accounts if a["account_id"] == account_id), None)
    for word in ("EMERGENCY", "SAVINGS"):
        for a in accounts:
            if word in f"{a.get('org_name', '')} {a.get('name', '')}".upper():
                return a
    return None


def debt_statuses(repo: Repository, today: date, items: list[dict[str, Any]] | None = None,
                  accounts: list[dict[str, Any]] | None = None) -> list[DebtStatus]:
    debts = repo.list_debts()
    if not debts:
        return []
    accounts = accounts if accounts is not None else repo.list_accounts()
    items = items if items is not None else history(repo, today)
    return [status(d, accounts, items, today) for d in debts]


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
    accounts = repo.list_accounts()
    acct = plan_account(accounts, settings.account_id)
    cash = shown_balance(acct) if acct else Decimal(0)
    items = items if items is not None else history(repo, today)
    dues = schedule(bills, match_payments(bills, items), today)
    paid_in = last_deposit(items, acct["account_id"] if acct else None, settings.weekly_income, today)
    plan = plan_week(today, cash, dues, settings, paid_in)
    if acct:
        plan.balance_as_of = balance_date(acct)
        plan.txns_through = latest_txn_date(items, acct["account_id"], today)
    plan.debt_lines = debt_lines(debt_statuses(repo, today, items, accounts))
    saving = savings_account(accounts, settings.savings_account_id)
    if saving and (not acct or saving["account_id"] != acct["account_id"]):
        plan.savings_balance = shown_balance(saving)
        plan.savings_name = saving.get("name", "Savings")
    return plan

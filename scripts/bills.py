#!/usr/bin/env python3
"""Load your bills from a CSV, set the weekly plan, and print this week's plan.

Your bill list stays on your Mac: keep it in bills.local.csv (git ignores *.local.csv).

CSV columns (header row required; blank cells are fine):
    name,amount,every_months,due_day,due_date,match
    Store Card,150,1,16,,STORECARD
    Gym membership,45,2,10,,
    Rent split,200,0,,2026-12-11,

    every_months  1 = monthly, 2 = every other month, 0 = a one-off on due_date (YYYY-MM-DD)
    due_day       day of the month it's due, if you know it
    match         text from the bank description, e.g. NETFLIX; several as A|B.
                  Blank = match the exact amount instead.

Usage:
    python scripts/bills.py import bills.local.csv
    python scripts/bills.py settings --income 800 --payday varies --cap 350 [--buffer 150] [--goal 1000]
        --payday: mon..sun, or varies (deposits come about weekly on no fixed day)
    python scripts/bills.py week
    python scripts/bills.py list
    python scripts/bills.py debt --name "Store Card" --apr 12.50 --payment 150 --balance 1500 --as-of 2026-12-03 \
        --match "STORECARD AUTO PYMT"
    python scripts/bills.py debt --name "Example Card" --apr 24.99 --payment 55 --account "Example Card"
    python scripts/bills.py debts [--extra 100]
"""

from __future__ import annotations

import argparse
import csv
import sys
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import boto3  # noqa: E402

from tally.bills import (  # noqa: E402
    VARIES,
    WEEKDAYS,
    Bill,
    PlanSettings,
    format_plan,
    match_payments,
    payday_label,
    schedule,
)
from tally.debts import Debt, avalanche, what_if_extra  # noqa: E402
from tally.planning import current_plan, debt_statuses, history  # noqa: E402
from tally.report import account_label  # noqa: E402
from tally.repository import Repository  # noqa: E402


def parse_rows(lines: list[str]) -> list[Bill]:
    """Rows -> bills. Raises ValueError naming the line on anything it can't read."""
    bills = []
    for n, row in enumerate(csv.DictReader(lines), start=2):
        try:
            name = (row.get("name") or "").strip()
            if not name:
                raise ValueError("name is empty")
            every = int(row.get("every_months") or 1)
            due_day = int(row["due_day"]) if (row.get("due_day") or "").strip() else None
            due_date = date.fromisoformat(row["due_date"].strip()) if (row.get("due_date") or "").strip() else None
            bills.append(Bill(name=name, amount=Decimal(row["amount"].strip().lstrip("$").replace(",", "")),
                              every_months=every, due_day=due_day, due_date=due_date,
                              match=(row.get("match") or "").strip()))
        except (KeyError, ValueError, InvalidOperation) as exc:
            raise ValueError(f"line {n}: {exc}") from exc
    return bills


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--profile", default=None)
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--table", default="tally")
    sub = parser.add_subparsers(dest="cmd", required=True)
    imp = sub.add_parser("import", help="add or update bills from a CSV")
    imp.add_argument("csv")
    st = sub.add_parser("settings", help="set the weekly plan's income, payday, cap and buffer")
    st.add_argument("--income", type=Decimal)
    st.add_argument("--payday", choices=[d[:3].lower() for d in WEEKDAYS] + ["varies"],
                    help="weekday of the deposit, or 'varies' if it moves around")
    st.add_argument("--cap", type=Decimal)
    st.add_argument("--buffer", type=Decimal)
    st.add_argument("--goal", type=Decimal, help="savings goal, e.g. 1000 for a starter emergency fund")
    sub.add_parser("week", help="print this week's plan")
    sub.add_parser("list", help="print your bills with last paid and next due")
    dt = sub.add_parser("debt", help="add or update a debt to track to payoff")
    dt.add_argument("--name", required=True)
    dt.add_argument("--apr", type=Decimal, required=True, help="interest rate in percent, e.g. 24.99")
    dt.add_argument("--payment", type=Decimal, required=True, help="what you pay each month")
    dt.add_argument("--balance", type=Decimal, help="statement balance (for a card that isn't connected)")
    dt.add_argument("--as-of", type=date.fromisoformat, help="statement date, YYYY-MM-DD (default today)")
    dt.add_argument("--match", default="", help="text of your payments, to count them after the statement")
    dt.add_argument("--account", help="name of a connected account whose balance is this debt")
    ds = sub.add_parser("debts", help="balances, payoff dates, and what extra payments save")
    ds.add_argument("--extra", type=Decimal, default=Decimal(100), help="extra per month to test (default 100)")
    args = parser.parse_args()

    repo = Repository(boto3.Session(profile_name=args.profile, region_name=args.region)
                      .resource("dynamodb").Table(args.table))
    today = date.today()

    if args.cmd == "import":
        try:
            bills = parse_rows(Path(args.csv).read_text().splitlines())
            for b in bills:
                repo.put_bill(b)
        except ValueError as exc:
            print(f"Not imported: {exc}", file=sys.stderr)
            return 1
        print(f"Saved {len(bills)} bill(s). Run `make week` to see the plan.")
    elif args.cmd == "settings":
        s = repo.get_plan_settings()
        days = [d[:3].lower() for d in WEEKDAYS]
        payday = s.payday if args.payday is None else (VARIES if args.payday == "varies" else days.index(args.payday))
        s = PlanSettings(weekly_income=s.weekly_income if args.income is None else args.income, payday=payday,
                         weekly_cap=s.weekly_cap if args.cap is None else args.cap,
                         buffer=s.buffer if args.buffer is None else args.buffer, account_id=s.account_id,
                         savings_goal=s.savings_goal if args.goal is None else args.goal,
                         savings_account_id=s.savings_account_id)
        repo.put_plan_settings(s)
        print(f"Weekly income ${s.weekly_income:,.2f} ({payday_label(s.payday)}), "
              f"spending cap ${s.weekly_cap:,.2f}, buffer ${s.buffer:,.2f}, savings goal ${s.savings_goal:,.2f}.")
    elif args.cmd == "list":
        bills = repo.list_bills()
        for d in schedule(bills, match_payments(bills, history(repo, today)), today):
            when = f"{d.when:%a %b %d}" if d.when else "date unknown"
            flags = ("  OVERDUE?" if d.overdue else "") + ("  AMOUNT DIFFERS: check it's the right charge"
                                                           if d.amount_off else "")
            print(f"  {when:<12} {d.bill.name:<24} ${d.amount:>8,.2f}{flags}")
            if d.last_paid:
                print(f"      last paid {d.last_paid:%b %d} ${d.last_amount:,.2f}  \"{d.last_description[:40]}\"")
            elif not d.bill.is_once:
                print("      no payment seen: set the text from your statement (match column)")
    elif args.cmd == "debt":
        account_id = None
        if args.account:
            hits = [a for a in repo.list_accounts() if args.account.lower() in account_label(a).lower()]
            if len(hits) != 1:
                names = ", ".join(account_label(a) for a in repo.list_accounts())
                print(f"Pick one account by name; '{args.account}' matched {len(hits)}. Accounts: {names}",
                      file=sys.stderr)
                return 1
            account_id = hits[0]["account_id"]
        repo.put_debt(Debt(args.name, args.apr, args.payment, args.balance,
                           (args.as_of or today) if args.balance is not None else None, account_id, args.match))
        print(f"Saved {args.name}. Run `make debts` to see the payoff plan.")
    elif args.cmd == "debts":
        statuses = avalanche(debt_statuses(repo, today))
        if not statuses:
            print("No debts yet: add one with `make debt ARGS=...`.")
            return 1
        for s in statuses:
            print(f"  {s.debt.name:<14} ${s.balance:>10,.2f} at {s.debt.apr}%  (${s.monthly_interest:,.2f} interest "
                  f"this month; {s.source})")
            print(f"      paying ${s.debt.payment:,.2f}/mo: paid off {s.payoff_text}")
        top = statuses[0]
        months, saved = what_if_extra(top, args.extra, today)
        if months is not None:
            print(f"\n  Extra ${args.extra:,.2f}/mo on {top.debt.name} (highest rate): "
                  f"{months} months sooner, ${saved:,.2f} less interest.")
    else:
        plan = current_plan(repo, today)
        if plan is None:
            print("No bills or weekly income yet: run `make bills-import` and `make plan-settings` first.")
            return 1
        print(format_plan(plan)[1])
    return 0


if __name__ == "__main__":
    sys.exit(main())

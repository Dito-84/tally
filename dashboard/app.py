"""Local Tally dashboard (Streamlit). Reads DynamoDB with your AWS profile; no public endpoint.

Run:  make dashboard   (or: TALLY_TABLE=tally streamlit run dashboard/app.py)
"""

from __future__ import annotations

import os
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import altair as alt  # noqa: E402
import boto3  # noqa: E402
import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

from tally.alerts import month_spend  # noqa: E402
from tally.bills import VARIES, WEEKDAYS, Bill, PlanSettings, match_payments, payday_label, schedule  # noqa: E402
from tally.budgets import OVERALL, budget_statuses  # noqa: E402
from tally.categorize import NON_SPENDING, Rule, all_categories, clean_category_name  # noqa: E402
from tally.debts import Debt, avalanche, what_if_extra  # noqa: E402
from tally.planning import current_plan, debt_statuses, history  # noqa: E402
from tally.receipts import DEFAULT_MODEL, ReceiptReadError, anthropic_client, prepare_image, read_receipt  # noqa: E402
from tally.report import account_label, merchant_breakdown, shown_balance  # noqa: E402
from tally.repository import Repository  # noqa: E402
from tally.splits import (  # noqa: E402
    SPLIT_CATEGORY,
    ReceiptItem,
    SplitError,
    SplitLine,
    expand_splits,
    lines_from_receipt,
    match_transactions,
    split_categories,
    validate_split,
)
from tally.splits import money as cents  # noqa: E402

TABLE = os.environ.get("TALLY_TABLE", "tally")
PROFILE = os.environ.get("AWS_PROFILE")
REGION = os.environ.get("AWS_REGION", "us-east-1")
CLAUDE_PARAM = os.environ.get("TALLY_CLAUDE_PARAM", "/tally/anthropic/api-key")
CLAUDE_MODEL = os.environ.get("TALLY_RECEIPT_MODEL", DEFAULT_MODEL)
RAW_BUCKET = os.environ.get("TALLY_RAW_BUCKET", "")  # receipt photos go under receipts/ when set


@st.cache_resource
def table():
    return boto3.Session(profile_name=PROFILE, region_name=REGION).resource("dynamodb").Table(TABLE)


repo = Repository(table())
CATEGORIES = all_categories(repo.list_custom_categories())  # built-in + the user's own (private, in DynamoDB)
LOGO = str(Path(__file__).with_name("logo.png"))
st.set_page_config(page_title="Tally", page_icon=LOGO, layout="wide")
st.logo(LOGO, size="large")
st.title("Tally")

today = date.today()
_idx = today.year * 12 + today.month - 1
months = [f"{(_idx - i) // 12:04d}-{(_idx - i) % 12 + 1:02d}" for i in range(12)]
month = st.sidebar.selectbox("Month", months)
items = repo.query_month(month)

# ---- Accounts: click one to see only its activity (click it again, or "All accounts", to clear)
accounts = repo.list_accounts()
labels = {a["account_id"]: account_label(a) for a in accounts}
selected_acct = st.session_state.get("acct")
if selected_acct not in labels:
    selected_acct = None

with st.sidebar:
    st.subheader("Accounts")
    st.caption("Click an account to see only its transactions.")
    if st.button("All accounts", key="acct_all", use_container_width=True,
                 type="primary" if selected_acct is None else "secondary"):
        st.session_state["acct"] = None
        st.rerun()
    for a in accounts:
        acct_id = a["account_id"]
        bal = shown_balance(a)
        shown = f"{'-' if bal < 0 else ''}${abs(bal):,.2f}"
        if st.button(f"{labels[acct_id]}  \n**{shown}**", key=f"acct_{acct_id}", use_container_width=True,
                     type="primary" if acct_id == selected_acct else "secondary"):
            st.session_state["acct"] = None if acct_id == selected_acct else acct_id
            st.rerun()

# ---- Budget editor (monthly limits; emails at 80% and when over, once each per month)
budgets = repo.list_budgets()
with st.sidebar.expander("Budgets"):
    st.caption("Monthly limits for all accounts together. You get one email at 80% and one if you go over.")
    choice = st.selectbox("Budget for", ["Overall"] + [c for c in CATEGORIES if c not in NON_SPENDING],
                          key="budget_for")
    budget_key = OVERALL if choice == "Overall" else choice
    current = budgets.get(budget_key)
    amount = st.number_input("Monthly limit ($)", min_value=0.0, step=10.0, format="%.2f",
                             value=float(current) if current else 0.0, key=f"budget_amt_{budget_key}")
    b1, b2 = st.columns(2)
    if b1.button("Save", key="budget_save", use_container_width=True):
        if amount > 0:
            repo.put_budget(budget_key, Decimal(str(amount)).quantize(Decimal("0.01")))
            st.rerun()
        st.warning("Enter an amount above $0.")
    if current and b2.button("Remove", key="budget_remove", use_container_width=True):
        repo.delete_budget(budget_key)
        st.rerun()

# ---- Bills editor (due dates come from matched payments; one-offs from their date)
FREQ = {"Monthly": 1, "Every 2 months": 2, "Every 3 months": 3, "One-off": 0}
bills = repo.list_bills()
with st.sidebar.expander("Bills"):
    st.caption("Bills you pay on a schedule. Tally finds each payment and works out the next due date.")
    by_key = {b.key: b for b in bills}
    pick = st.selectbox("Bill", ["New bill"] + list(by_key), key="bill_pick",
                        format_func=lambda k: k if k == "New bill" else
                        f"{by_key[k].name}" + (f" ({by_key[k].due_date:%b %d})" if by_key[k].is_once else ""))
    cur = by_key.get(pick)
    k = pick.replace(" ", "_")
    name = st.text_input("Name", value=cur.name if cur else "", key=f"bill_name_{k}")
    amount = st.number_input("Amount ($)", min_value=0.0, step=1.0, format="%.2f",
                             value=float(cur.amount) if cur else 0.0, key=f"bill_amt_{k}")
    freq = st.selectbox("How often", list(FREQ), key=f"bill_freq_{k}",
                        index=list(FREQ.values()).index(cur.every_months) if cur and cur.every_months in FREQ.values()
                        else 0)
    if FREQ[freq] == 0:
        due_date = st.date_input("Date", value=(cur.due_date if cur and cur.due_date else today), key=f"bill_date_{k}")
        due_day = None
    else:
        due_date = None
        day = st.number_input("Due day of month (0 = not sure)", min_value=0, max_value=31, step=1,
                              value=(cur.due_day or 0) if cur else 0, key=f"bill_day_{k}")
        due_day = int(day) or None
    match = st.text_input("Bank description contains (blank = match exact amount)",
                          value=cur.match if cur else "", key=f"bill_match_{k}",
                          help="e.g. NETFLIX. Several as A|B.")
    c1, c2 = st.columns(2)
    if c1.button("Save", key="bill_save", use_container_width=True):
        if not name.strip() or amount <= 0:
            st.warning("Enter a name and an amount above $0.")
        else:
            new = Bill(name.strip(), Decimal(str(amount)).quantize(Decimal("0.01")), FREQ[freq], due_day,
                       due_date, match.strip())
            if cur and cur.key != new.key:
                repo.delete_bill(cur.key)
            repo.put_bill(new)
            st.rerun()
    if cur and c2.button("Remove", key="bill_remove", use_container_width=True):
        repo.delete_bill(cur.key)
        st.rerun()

# ---- Weekly plan settings
plan_settings = repo.get_plan_settings()
with st.sidebar.expander("Weekly plan settings"):
    st.caption("Used for the This week panel and the Sunday plan email.")
    inc = st.number_input("Weekly deposit ($)", min_value=0.0, step=10.0, format="%.2f",
                          value=float(plan_settings.weekly_income), key="plan_income")
    PAYDAYS = ["Varies"] + list(WEEKDAYS)
    pday = st.selectbox("Payday", PAYDAYS, key="plan_payday",
                        index=0 if plan_settings.payday == VARIES else plan_settings.payday + 1)
    cap = st.number_input("Weekly spending cap ($)", min_value=0.0, step=10.0, format="%.2f",
                          value=float(plan_settings.weekly_cap), key="plan_cap")
    buf = st.number_input("Never plan below ($)", min_value=0.0, step=10.0, format="%.2f",
                          value=float(plan_settings.buffer), key="plan_buffer")
    acct_ids = [None] + list(labels)
    acct = st.selectbox("Bills are paid from", acct_ids, key="plan_account",
                        index=acct_ids.index(plan_settings.account_id) if plan_settings.account_id in acct_ids else 0,
                        format_func=lambda a: "First checking account" if a is None else labels[a])
    goal = st.number_input("Savings goal ($)", min_value=0.0, step=50.0, format="%.2f",
                           value=float(plan_settings.savings_goal), key="plan_goal",
                           help="e.g. your starter emergency fund. Surplus each week is 'safe to move' there.")
    sav = st.selectbox("Savings account", acct_ids, key="plan_savings_account",
                       index=acct_ids.index(plan_settings.savings_account_id)
                       if plan_settings.savings_account_id in acct_ids else 0,
                       format_func=lambda a: "Account named Emergency or Savings" if a is None else labels[a])
    if st.button("Save settings", key="plan_save", use_container_width=True):
        repo.put_plan_settings(PlanSettings(Decimal(str(inc)), VARIES if pday == "Varies" else WEEKDAYS.index(pday),
                                            Decimal(str(cap)), Decimal(str(buf)), acct, Decimal(str(goal)), sav))
        st.rerun()

# ---- Debts editor
debts = repo.list_debts()
with st.sidebar.expander("Debts"):
    st.caption("Track each debt to payoff. Use a connected card's balance, or a statement balance.")
    dkeys = {d.key: d for d in debts}
    dpick = st.selectbox("Debt", ["New debt"] + list(dkeys), key="debt_pick",
                         format_func=lambda k: k if k == "New debt" else dkeys[k].name)
    dc = dkeys.get(dpick)
    dk = dpick.replace(" ", "_")
    dname = st.text_input("Name", value=dc.name if dc else "", key=f"debt_name_{dk}")
    dapr = st.number_input("Interest rate (APR %)", min_value=0.0, step=0.01, format="%.2f",
                           value=float(dc.apr) if dc else 0.0, key=f"debt_apr_{dk}")
    dpay = st.number_input("Monthly payment ($)", min_value=0.0, step=5.0, format="%.2f",
                           value=float(dc.payment) if dc else 0.0, key=f"debt_pay_{dk}")
    acct_choices = [None] + list(labels)
    dacct = st.selectbox("Balance from", acct_choices, key=f"debt_acct_{dk}",
                         index=acct_choices.index(dc.account_id) if dc and dc.account_id in acct_choices else 0,
                         format_func=lambda a: "A statement balance I enter" if a is None else labels[a])
    dbal, ddate, dmatch = None, None, ""
    if dacct is None:
        dbal = st.number_input("Statement balance ($)", min_value=0.0, step=10.0, format="%.2f",
                               value=float(dc.balance) if dc and dc.balance is not None else 0.0, key=f"debt_bal_{dk}")
        ddate = st.date_input("Statement date", value=(dc.balance_date if dc and dc.balance_date else today),
                              key=f"debt_date_{dk}")
        dmatch = st.text_input("Your payments' bank text (to count them)", value=dc.match if dc else "",
                               key=f"debt_match_{dk}", help="e.g. STORECARD AUTO PYMT")
    d1, d2 = st.columns(2)
    if d1.button("Save", key="debt_save", use_container_width=True):
        if not dname.strip() or dpay <= 0 or (dacct is None and dbal <= 0):
            st.warning("Enter a name, a monthly payment, and a balance (or pick a connected account).")
        else:
            new = Debt(dname.strip(), Decimal(str(dapr)).quantize(Decimal("0.01")),
                       Decimal(str(dpay)).quantize(Decimal("0.01")),
                       Decimal(str(dbal)).quantize(Decimal("0.01")) if dacct is None else None,
                       ddate if dacct is None else None, dacct, dmatch.strip())
            if dc and dc.key != new.key:
                repo.delete_debt(dc.key)
            repo.put_debt(new)
            st.rerun()
    if dc and d2.button("Remove", key="debt_remove", use_container_width=True):
        repo.delete_debt(dc.key)
        st.rerun()

# ---- This week
def money(v: Decimal) -> str:
    return f"-${abs(v):,.2f}" if v < 0 else f"${v:,.2f}"


plan_items = history(repo, today)
plan = current_plan(repo, today, plan_items)
if plan is not None:
    st.subheader(f"This week · {plan.this_week.start:%a %b %d} to {plan.this_week.end:%a %b %d}")
    for w in plan.warnings:
        st.warning(w)
    m1, m5, m2, m3, m4 = st.columns(5)
    m1.metric("Spend up to", money(plan.spend_limit), help=f"Lower of your cap and what's safe "
              f"({money(plan.safe_to_spend)}) after bills, next week's shortfall and undated bills.")
    m5.metric("Move to savings", money(plan.safe_to_move),
              help="Money already in your bills account that no bill, buffer, next week or this week's "
                   "spending needs. Deposits not yet received never count.")
    m2.metric("Cash now", f"${plan.cash:,.2f}")
    m3.metric("Bills this week", f"${plan.this_week.bills_total:,.2f}")
    m4.metric("Lowest in 14 days", money(plan.lowest),
              help=f"On {plan.lowest_day:%a %b %d}, with spending spread evenly.")
    rows = [{"due": f"{when:%a %b %d}", "bill": d.bill.name, "amount": float(d.amount), "week": "this"}
            for when, d in plan.this_week.bills]
    rows += [{"due": f"{when:%a %b %d}", "bill": d.bill.name, "amount": float(d.amount), "week": "next"}
             for when, d in plan.next_week.bills]
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True,
                     column_config={"amount": st.column_config.NumberColumn("amount", format="$%.2f")})
    if plan.savings_line and plan.settings.savings_goal > 0 and plan.savings_balance is not None:
        st.progress(min(float(plan.savings_balance / plan.settings.savings_goal), 1.0), text=plan.savings_line)
    held = [f"${plan.reserve_next_week:,.2f} held for next week"]
    if plan.undated:
        held.append(f"${plan.undated_reserve:,.2f} for bills with no date yet "
                    f"({', '.join(d.bill.name for d in plan.undated)})")
    landing = [d for d in plan.deposits if d <= plan.this_week.end]
    when = (f", planned for {landing[0]:%a %b %d}" if landing and plan.settings.payday == VARIES else "")
    st.caption(f"Deposits expected ${plan.this_week.income:,.2f} ({payday_label(plan.settings.payday)}{when}). "
               + "; ".join(held) + ".")
elif not bills:
    st.caption("Add your bills and weekly plan settings in the sidebar to see a plan for the week.")

# ---- Bills: next due dates from matched payments
if bills:
    sched = schedule(bills, match_payments(bills, plan_items), today)
    late = sum(d.overdue or d.amount_off for d in sched)
    with st.expander(f"All bills ({len(sched)})" + (f" · {late} to check" if late else ""), expanded=bool(late)):
        st.dataframe(pd.DataFrame([{
        "next due": f"{d.when:%a %b %d}" if d.when else "not sure",
        "bill": d.bill.name, "amount": float(d.amount),
        "last paid": f"{d.last_paid:%b %d} (${d.last_amount:,.2f})" if d.last_paid else "not seen yet",
        "matched": d.last_description[:40],
        "check": ", ".join(x for x, on in (("overdue?", d.overdue), ("amount differs", d.amount_off)) if on),
        } for d in sched]), hide_index=True, use_container_width=True,
            column_config={"amount": st.column_config.NumberColumn("amount", format="$%.2f")})

# ---- Debt payoff
if debts:
    dstat = avalanche(debt_statuses(repo, today, plan_items))
    with st.expander(f"Debt payoff ({len(dstat)} open)", expanded=False):
        st.dataframe(pd.DataFrame([{
            "debt": s.debt.name, "owed": float(s.balance), "APR %": float(s.debt.apr),
            "interest/mo": float(s.monthly_interest), "payment/mo": float(s.debt.payment),
            "paid off": s.payoff_text, "balance": s.source,
        } for s in dstat]), hide_index=True, use_container_width=True, column_config={
            c: st.column_config.NumberColumn(c, format="$%.2f") for c in ("owed", "interest/mo", "payment/mo")})
        if dstat:
            top = dstat[0]
            extra = st.number_input(f"What if I paid extra on {top.debt.name} (highest rate) each month ($)",
                                    min_value=0.0, step=25.0, value=100.0, key="debt_extra")
            sooner, saved = what_if_extra(top, Decimal(str(extra)), today)
            if sooner is not None and extra > 0:
                st.caption(f"Paid off {sooner} months sooner, ${saved:,.2f} less interest.")

all_items = items  # budgets always cover every account
if selected_acct:
    items = [i for i in items if i.get("account_id") == selected_acct]
    st.info(f"Showing **{labels[selected_acct]}** only. Click it again in the sidebar, or *All accounts*, to clear.")

# ---- KPIs
spent = month_spend(items)
debt_paid = sum((-Decimal(str(i["amount"])) for i in items
                 if i.get("category") == "Debt payments" and Decimal(str(i["amount"])) < 0), Decimal(0))
c1, c2, c4, c3 = st.columns(4)
c1.metric("Spent", f"${spent:,.2f}")
c4.metric("Debt paid", f"${debt_paid:,.2f}", help="Card and store-card payments this month. Not counted as "
          "spending or in budgets: paying more is the goal.")
if OVERALL in budgets and not selected_acct:  # the budget covers all accounts together
    c2.metric("Budget left", f"${budgets[OVERALL] - spent:,.2f}")
c3.metric("Transactions", len(items))

# ---- Budget progress
statuses = budget_statuses(budgets, all_items, month, today)
if statuses:
    st.subheader("Budgets")
    if selected_acct:
        st.caption("Budgets cover all accounts together, so these bars ignore the account filter.")
    for s in statuses:
        state = {100: "Over", 80: "Close"}.get(s.level, "OK")
        left, right = st.columns([3, 2])
        left.progress(min(float(s.spent / s.limit), 1.0),
                      text=f"**{s.label}** · {state}: ${s.spent:,.2f} of ${s.limit:,.2f} ({s.pct}%)")
        right.caption(f"${max(s.remaining, 0):,.2f} left · {s.pace_note}")
elif not budgets:
    st.caption("No budgets yet. Add one under **Budgets** in the sidebar.")

if not items:
    st.info("No transactions for this account this month." if selected_acct else "No transactions for this month yet.")
    st.stop()

df = pd.DataFrame(items)
df["amount"] = df["amount"].astype(float)
df["split_cats"] = [split_categories(i) for i in items]
lines_df = pd.DataFrame(expand_splits(items))  # split charges count as their lines
lines_df["amount"] = lines_df["amount"].astype(float)
df["account"] = df["account_id"].map(labels).fillna(df["account_id"])
df = df.sort_values("local_date", ascending=False)

# ---- Spending by category (click a bar to drill into it)
spend = lines_df[(lines_df["amount"] < 0) & (~lines_df["category"].isin(NON_SPENDING))]
selected_cat = None
if not spend.empty:
    by_cat = (-spend.groupby("category")["amount"].sum()).sort_values(ascending=False)
    chart_df = by_cat.rename("spent").reset_index()
    pick = alt.selection_point(name="pick", fields=["category"])
    chart = (
        alt.Chart(chart_df)
        .mark_bar()
        .encode(
            x=alt.X("spent:Q", title="Spent ($)"),
            y=alt.Y("category:N", sort="-x", title=None),
            opacity=alt.condition(pick, alt.value(1.0), alt.value(0.35)),
            tooltip=["category", alt.Tooltip("spent:Q", format="$,.2f")],
        )
        .add_params(pick)
        .properties(height=alt.Step(36))  # 36 px per bar: easy to click or tap
    )
    st.subheader("Spending by category")
    st.caption("Click a bar to see its merchants and transactions. Click empty space to clear.")
    event = st.altair_chart(chart, on_select="rerun", key="by_cat", use_container_width=True)
    picked = (event.selection.get("pick") or []) if event else []
    if picked and picked[0].get("category") in set(chart_df["category"]):
        selected_cat = picked[0]["category"]

if selected_cat:
    st.subheader(f"{selected_cat}: by merchant")
    rows = merchant_breakdown(items, selected_cat)
    st.dataframe(
        pd.DataFrame(rows).astype({"total": float}),
        column_config={"total": st.column_config.NumberColumn("total", format="$%.2f")},
        hide_index=True, use_container_width=True,
    )
    df = df[(df["category"] == selected_cat) | df["split_cats"].apply(lambda cats: selected_cat in cats)]

# ---- Transactions, with editable category
st.subheader(f"Transactions: {selected_cat}" if selected_cat else "Transactions")
view = df[["local_date", "account", "merchant", "description", "amount", "category", "category_source",
           "pending", "account_id", "txn_id"]].reset_index(drop=True)
edited = st.data_editor(
    view,
    column_config={
        # Any label already on a transaction stays selectable, even a removed custom category.
        "category": st.column_config.SelectboxColumn(
            "category", options=CATEGORIES + sorted(set(view["category"].dropna()) - set(CATEGORIES)),
            required=True),
        "amount": st.column_config.NumberColumn("amount", format="$%.2f"),
        "account_id": None, "txn_id": None,
    },
    disabled=[c for c in view.columns if c != "category"],
    hide_index=True, use_container_width=True,
)
changes = edited[edited["category"] != view["category"]]
if not changes.empty and st.button(f"Save {len(changes)} category change(s)"):
    for row, old in zip(changes.itertuples(), view.loc[changes.index, "category"], strict=True):
        if row.category == SPLIT_CATEGORY:
            continue  # "Split" is set by the split editor below, not picked by hand
        if old == SPLIT_CATEGORY:
            repo.clear_split(row.account_id, row.txn_id, row.category)  # one category again
        else:
            repo.set_category(row.account_id, row.txn_id, row.category)
    st.success("Saved. Future syncs won't overwrite these.")
    st.rerun()

# ---- Split a charge into categories, by hand or from a receipt photo
by_key = {f"{i['account_id']}:{i['txn_id']}": i for i in items}
debits = [i for i in sorted(items, key=lambda i: i["local_date"], reverse=True) if Decimal(str(i["amount"])) < 0]
needs_review = [i for i in items if i.get("split_review")]
if needs_review:
    st.warning(f"{len(needs_review)} split charge(s) changed amount after you split them. Re-split them below.")


def _txn_label(i: dict) -> str:
    flag = " · split" + (" (review)" if i.get("split_review") else "") if i.get("split") else ""
    return f"{i['local_date']} · {i.get('merchant', '')} · ${-Decimal(str(i['amount'])):,.2f}{flag}"


with st.expander("Split a transaction"):
    if not debits:
        st.caption("No charges this month to split.")
    else:
        key = st.selectbox("Charge", [f"{i['account_id']}:{i['txn_id']}" for i in debits],
                           format_func=lambda k: _txn_label(by_key[k]), key="split_pick")
        txn = by_key[key]
        charge = Decimal(str(txn["amount"]))
        choices = [c for c in CATEGORIES if c != SPLIT_CATEGORY]
        if txn.get("split"):
            start = [{"category": ln["category"], "amount": float(-Decimal(str(ln["amount"]))),
                      "note": ln.get("note", "")} for ln in txn["split"]]
        else:
            first = txn.get("category") if txn.get("category") in choices else "Uncategorized"
            start = [{"category": first, "amount": float(-charge), "note": ""},
                     {"category": "Other", "amount": 0.0, "note": ""}]
        lines_in = st.data_editor(
            pd.DataFrame(start), num_rows="dynamic", hide_index=True, use_container_width=True,
            key=f"split_lines_{key}",
            column_config={
                "category": st.column_config.SelectboxColumn("category", options=choices, required=True),
                "amount": st.column_config.NumberColumn("amount ($)", min_value=0.0, step=0.01, format="%.2f"),
                "note": st.column_config.TextColumn("note", max_chars=120),
            },
        )
        entered = sum((cents(a) for a in lines_in["amount"].fillna(0)), Decimal(0))
        left = -charge - entered
        st.caption(f"Charge ${-charge:,.2f} · lines ${entered:,.2f} · "
                   + (f"${left:,.2f} left to assign" if left > 0 else
                      f"${-left:,.2f} over" if left < 0 else "adds up ✓"))
        s1, s2 = st.columns(2)
        if s1.button("Save split", key="split_save", use_container_width=True):
            try:
                lines = validate_split(charge, [
                    SplitLine(str(r.category), -cents(r.amount or 0), str(r.note or ""))
                    for r in lines_in.itertuples() if r.amount], choices)
                repo.set_split(txn["account_id"], txn["txn_id"], lines, charge)
                st.rerun()
            except SplitError as exc:
                st.warning(str(exc))
        if txn.get("split") and s2.button("Remove split", key="split_remove", use_container_width=True):
            repo.clear_split(txn["account_id"], txn["txn_id"], txn["split"][0]["category"])
            st.rerun()


@st.cache_resource
def _claude():
    key = boto3.Session(profile_name=PROFILE, region_name=REGION).client("ssm").get_parameter(
        Name=CLAUDE_PARAM, WithDecryption=True)["Parameter"]["Value"]
    return anthropic_client(key)


with st.expander("Split from a receipt photo"):
    st.caption("Upload a photo (JPG, PNG, WEBP or iPhone HEIC). Claude reads the items; you check them "
               "before anything is saved. Only the image is sent, never your account data.")
    photo = st.file_uploader("Receipt photo", type=["jpg", "jpeg", "png", "webp", "heic", "heif"],
                             key="receipt_photo")
    if photo is not None and st.button("Read receipt", key="receipt_read"):
        try:
            st.session_state["receipt"] = read_receipt(photo.getvalue(), list(CATEGORIES), _claude(),
                                                       model=CLAUDE_MODEL)
            st.session_state["receipt_photo_bytes"] = photo.getvalue()
        except ReceiptReadError as exc:
            st.warning(str(exc))
        except Exception as exc:  # noqa: BLE001 - API key missing, network, rate limit
            st.warning(f"Couldn't read the receipt ({type(exc).__name__}). Is the API key set (make claude-key)?")
    receipt = st.session_state.get("receipt")
    if receipt is not None:
        st.write(f"**{receipt.merchant or 'Receipt'}** · {receipt.when or 'date not found'} · "
                 f"total ${receipt.total:,.2f} (tax ${receipt.tax:,.2f})")
        items_in = st.data_editor(
            pd.DataFrame([{"item": i.name, "amount": float(i.amount),
                           "taxable": {True: "yes", False: "no", None: "unknown"}[i.taxable],
                           "category": i.category} for i in receipt.items]),
            num_rows="dynamic", hide_index=True, use_container_width=True, key="receipt_items",
            column_config={
                "category": st.column_config.SelectboxColumn(
                    "category", options=[c for c in CATEGORIES if c != SPLIT_CATEGORY], required=True),
                "taxable": st.column_config.SelectboxColumn("taxable", options=["yes", "no", "unknown"]),
                "amount": st.column_config.NumberColumn("amount ($)", step=0.01, format="%.2f"),
            },
        )
        parsed = [ReceiptItem(str(r.item), cents(r.amount or 0), str(r.category),
                              {"yes": True, "no": False}.get(str(r.taxable)))
                  for r in items_in.itertuples() if r.amount]
        pool = repo.query_month(month) + (repo.query_month(months[months.index(month) + 1])
                                          if months.index(month) + 1 < len(months) else [])
        candidates = match_transactions(pool, receipt.total, receipt.when, receipt.merchant)
        if not candidates:
            st.info("No charge matches this receipt's total within 3 days yet. It may not have synced; "
                    "try again after the next sync, or split the charge by hand above.")
        else:
            pick = st.selectbox("Matching charge", range(len(candidates)),
                                format_func=lambda k: _txn_label(candidates[k]), key="receipt_match")
            target = candidates[pick]
            if st.button("Save split from receipt", key="receipt_save"):
                try:
                    tcharge = Decimal(str(target["amount"]))
                    proposed = lines_from_receipt(parsed, receipt.tax, tcharge)
                    if len(proposed) == 1:  # everything in one category: no split needed
                        repo.set_category(target["account_id"], target["txn_id"], proposed[0].category)
                    else:
                        lines = validate_split(tcharge, proposed, [c for c in CATEGORIES if c != SPLIT_CATEGORY])
                        repo.set_split(target["account_id"], target["txn_id"], lines, tcharge)
                    if RAW_BUCKET and st.session_state.get("receipt_photo_bytes"):
                        jpeg, _ = prepare_image(st.session_state["receipt_photo_bytes"])  # EXIF/GPS stripped
                        boto3.Session(profile_name=PROFILE, region_name=REGION).client("s3").put_object(
                            Bucket=RAW_BUCKET, Key=f"receipts/{target['account_id']}/{target['txn_id']}.jpg",
                            Body=jpeg, ContentType="image/jpeg")
                    st.session_state.pop("receipt", None)
                    st.rerun()
                except SplitError as exc:
                    st.warning(str(exc))

# ---- Recurring
st.subheader("Recurring charges")
recurring = list(repo.list_recurring().values())
if recurring:
    st.dataframe(
        pd.DataFrame(recurring)[["merchant", "cadence", "typical_amount", "last_date", "next_expected", "occurrences"]],
        hide_index=True, use_container_width=True,
    )
else:
    st.caption("None detected yet. Needs about 3 months of history.")

# ---- Rules
with st.sidebar.expander("Add a categorization rule"):
    pattern = st.text_input("Description contains", placeholder="e.g. COSTCO")
    category = st.selectbox("Category", CATEGORIES)
    if st.button("Add rule") and pattern.strip():
        repo.put_user_rule(Rule(pattern.strip(), category, priority=50))
        st.success("Rule saved. New transactions use it from the next sync.")

with st.sidebar.expander("Categories"):
    st.caption("Add your own. They're stored privately in your AWS account and count as spending.")
    custom = repo.list_custom_categories()
    new_name = st.text_input("New category", placeholder="e.g. Pets", key="new_category")
    if st.button("Add category", key="add_category"):
        try:
            repo.put_custom_category(clean_category_name(new_name, CATEGORIES))
            st.rerun()
        except ValueError as exc:
            st.warning(str(exc))
    if custom:
        gone = st.selectbox("Your categories", custom, key="remove_category_pick")
        if st.button("Remove", key="remove_category"):
            repo.delete_custom_category(gone)
            st.caption("Removed from the list; transactions already in it keep the label.")
            st.rerun()

with st.sidebar.expander("Re-apply rules to past transactions"):
    st.caption("Re-categorizes the last 12 months with your current rules. Manual edits are kept.")
    if st.button("Re-apply rules"):
        n = repo.apply_rules_to_history(months, repo.list_user_rules())
        st.success(f"Updated {n} transaction(s).")
        st.rerun()

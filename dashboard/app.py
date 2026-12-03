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
from tally.budgets import OVERALL, budget_statuses  # noqa: E402
from tally.categorize import CATEGORIES, NON_SPENDING, Rule  # noqa: E402
from tally.report import account_label, merchant_breakdown  # noqa: E402
from tally.repository import Repository  # noqa: E402

TABLE = os.environ.get("TALLY_TABLE", "tally")
PROFILE = os.environ.get("AWS_PROFILE")
REGION = os.environ.get("AWS_REGION", "us-east-1")


@st.cache_resource
def table():
    return boto3.Session(profile_name=PROFILE, region_name=REGION).resource("dynamodb").Table(TABLE)


repo = Repository(table())
st.set_page_config(page_title="Tally", layout="wide")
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
        bal = Decimal(str(a.get("available_balance", a["balance"])))
        if st.button(f"{labels[acct_id]}  \n**${bal:,.2f}**", key=f"acct_{acct_id}", use_container_width=True,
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

all_items = items  # budgets always cover every account
if selected_acct:
    items = [i for i in items if i.get("account_id") == selected_acct]
    st.info(f"Showing **{labels[selected_acct]}** only. Click it again in the sidebar, or *All accounts*, to clear.")

# ---- KPIs
spent = month_spend(items)
c1, c2, c3 = st.columns(3)
c1.metric("Spent", f"${spent:,.2f}")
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
df["account"] = df["account_id"].map(labels).fillna(df["account_id"])
df = df.sort_values("local_date", ascending=False)

# ---- Spending by category (click a bar to drill into it)
spend = df[(df["amount"] < 0) & (~df["category"].isin(NON_SPENDING))]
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
    df = df[df["category"] == selected_cat]

# ---- Transactions, with editable category
st.subheader(f"Transactions: {selected_cat}" if selected_cat else "Transactions")
view = df[["local_date", "account", "merchant", "description", "amount", "category", "category_source",
           "pending", "account_id", "txn_id"]].reset_index(drop=True)
edited = st.data_editor(
    view,
    column_config={
        "category": st.column_config.SelectboxColumn("category", options=list(CATEGORIES), required=True),
        "amount": st.column_config.NumberColumn("amount", format="$%.2f"),
        "account_id": None, "txn_id": None,
    },
    disabled=[c for c in view.columns if c != "category"],
    hide_index=True, use_container_width=True,
)
changes = edited[edited["category"] != view["category"]]
if not changes.empty and st.button(f"Save {len(changes)} category change(s)"):
    for row in changes.itertuples():
        repo.set_category(row.account_id, row.txn_id, row.category)
    st.success("Saved. Future syncs won't overwrite these.")
    st.rerun()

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

with st.sidebar.expander("Re-apply rules to past transactions"):
    st.caption("Re-categorizes the last 12 months with your current rules. Manual edits are kept.")
    if st.button("Re-apply rules"):
        n = repo.apply_rules_to_history(months, repo.list_user_rules())
        st.success(f"Updated {n} transaction(s).")
        st.rerun()

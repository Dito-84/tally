"""Smoke test: the dashboard renders against a seeded (moto) table without errors."""

from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import boto3
import pytest
from moto import mock_aws

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest  # noqa: E402

from fixtures import account_set  # noqa: E402
from tally.repository import Repository  # noqa: E402
from test_ingest_dynamodb import _gsi, _service  # noqa: E402

APP = str(Path(__file__).resolve().parents[1] / "dashboard" / "app.py")


@pytest.fixture
def seeded(monkeypatch):
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("TALLY_TABLE", "tally")
    with mock_aws():
        table = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="tally", BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"}
                                  for a in ("PK", "SK", "GSI1PK", "GSI1SK", "GSI2PK", "GSI2SK")],
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            GlobalSecondaryIndexes=[_gsi("GSI1"), _gsi("GSI2")],
        )
        repo = Repository(table)
        # Date the data "now" so its month is always in the dashboard's 12-month picker.
        now = datetime.now(UTC)
        ts = int(now.timestamp()) - 60
        txns = [
            {"id": "A", "posted": ts, "amount": "-18.25", "description": "WAL-MART #1234"},
            {"id": "B", "posted": ts, "amount": "-6.50", "description": "STARBUCKS STORE 123"},
            {"id": "C", "posted": ts, "amount": "-3.00", "description": "POS 99 MYSTERY"},
        ]
        payload = account_set(transactions=txns)
        payload["accounts"].append({
            **payload["accounts"][0], "id": "ACT-2", "name": "Spending", "balance": "500.00",
            "transactions": [{"id": "S1", "posted": ts, "amount": "-42.00", "description": "SHELL OIL 123"}],
        })
        # A card as SimpleFIN sends it: owed as a negative balance, "available" 0.00.
        payload["accounts"].append({
            **payload["accounts"][0], "id": "ACT-3", "name": "Cash Magnet Card", "balance": "-2047.78",
            "available-balance": "0.00", "transactions": [],
        })
        svc, *_ = _service(repo, [payload])
        svc.run(now)
        yield datetime.fromtimestamp(ts, ZoneInfo("America/New_York")).strftime("%Y-%m")


def test_dashboard_renders_with_clickable_category_chart(seeded):
    at = AppTest.from_file(APP, default_timeout=30)
    at.run()
    assert not at.exception, at.exception
    at.sidebar.selectbox[0].set_value(seeded).run()
    assert not at.exception, at.exception
    assert any(h.value == "Spending by category" for h in at.subheader)
    assert any(h.value == "Transactions" for h in at.subheader)


def _metric(at, label):
    return next(m.value for m in at.metric if m.label == label)


def test_clicking_an_account_filters_to_its_transactions(seeded):
    at = AppTest.from_file(APP, default_timeout=30)
    at.run()
    at.sidebar.selectbox[0].set_value(seeded).run()
    assert _metric(at, "Transactions") == "4"

    at.button(key="acct_ACT-2").click().run()
    assert not at.exception, at.exception
    assert _metric(at, "Transactions") == "1"
    assert _metric(at, "Spent") == "$42.00"
    assert "Example Bank Spending" in at.info[0].value

    at.button(key="acct_ACT-2").click().run()  # clicking the selected account again clears the filter
    assert _metric(at, "Transactions") == "4"
    assert not at.info

    at.button(key="acct_ACT-1").click().run()
    at.button(key="acct_all").click().run()
    assert _metric(at, "Transactions") == "4"


def test_set_and_remove_a_budget_from_the_sidebar(seeded):
    at = AppTest.from_file(APP, default_timeout=30)
    at.run()
    at.sidebar.selectbox[0].set_value(seeded).run()
    assert not any(h.value == "Budgets" for h in at.subheader)

    at.selectbox(key="budget_for").set_value("Groceries").run()
    at.number_input(key="budget_amt_Groceries").set_value(20.0).run()
    at.button(key="budget_save").click().run()
    assert not at.exception, at.exception
    assert any(h.value == "Budgets" for h in at.subheader)
    bars = at.get("progress")
    assert len(bars) == 1 and "Groceries" in bars[0].proto.text and "(91%)" in bars[0].proto.text

    at.button(key="budget_remove").click().run()
    assert not at.get("progress")


def test_bills_and_plan_settings_drive_the_this_week_panel(seeded):
    at = AppTest.from_file(APP, default_timeout=30)
    at.run()
    assert not any(h.value.startswith("This week") for h in at.subheader)

    at.number_input(key="plan_income").set_value(800.0).run()
    at.number_input(key="plan_cap").set_value(350.0).run()
    at.selectbox(key="plan_payday").set_value("Varies").run()
    at.button(key="plan_save").click().run()
    at.text_input(key="bill_name_New_bill").set_value("Netflix").run()
    at.number_input(key="bill_amt_New_bill").set_value(17.99).run()
    at.text_input(key="bill_match_New_bill").set_value("NETFLIX").run()
    at.button(key="bill_save").click().run()
    assert not at.exception, at.exception

    assert any(h.value.startswith("This week") for h in at.subheader)
    assert any(e.label.startswith("All bills (1)") for e in at.expander)
    assert next(m.value for m in at.metric if m.label == "Spend up to") == "$350.00"
    assert any("Netflix" in c.value for c in at.caption)
    assert any("payday varies, planned for" in c.value for c in at.caption)



def test_reapply_rules_still_works_with_a_debt_and_its_what_if_on_screen(seeded):
    # Regression: the debt what-if once reused the name `months`, breaking "Re-apply rules".
    from decimal import Decimal

    from tally.debts import Debt
    from tally.repository import Repository
    repo = Repository(boto3.resource("dynamodb", region_name="us-east-1").Table("tally"))
    repo.put_debt(Debt("StoreCard", Decimal("12.50"), Decimal(150), Decimal("1500.00"), None,
                       match="STORECARD AUTO PYMT"))
    at = AppTest.from_file(APP, default_timeout=30)
    at.run()
    assert not at.exception, at.exception
    assert any(e.label.startswith("Debt payoff (1 open)") for e in at.expander)
    reapply = next(b for b in at.button if b.label == "Re-apply rules")
    reapply.click().run()
    assert not at.exception, at.exception


def test_card_shows_balance_owed_not_available_credit(seeded):
    at = AppTest.from_file(APP, default_timeout=30)
    at.run()
    assert not at.exception, at.exception
    assert "-$2,047.78" in at.button(key="acct_ACT-3").label


def test_logo_files_exist_and_are_valid():
    from PIL import Image
    root = Path(APP).parents[1]
    svg = (root / "docs/img/logo.svg").read_text()
    assert svg.lstrip().startswith("<svg") and svg.rstrip().endswith("</svg>")
    with Image.open(root / "dashboard/logo.png") as im:  # the browser-tab icon
        assert im.size == (64, 64)


def test_sidebar_shows_the_logo(seeded, monkeypatch):
    import streamlit

    calls = []
    monkeypatch.setattr(streamlit, "logo", lambda image, **kw: calls.append((image, kw)))
    at = AppTest.from_file(APP, default_timeout=30)
    at.run()
    assert not at.exception, at.exception
    [(image, kw)] = calls
    assert image.endswith("dashboard/logo.png") and kw.get("size") == "large"


def test_add_and_remove_a_custom_category(seeded):
    at = AppTest.from_file(APP, default_timeout=30)
    at.run()
    at.text_input(key="new_category").input("Pets").run()
    at.button(key="add_category").click().run()
    assert not at.exception, at.exception
    assert "Pets" in at.selectbox(key="remove_category_pick").options
    assert "Pets" in at.selectbox(key="budget_for").options  # usable for budgets too

    at.text_input(key="new_category").input("groceries").run()  # duplicate of a built-in
    at.button(key="add_category").click().run()
    assert any("already exists" in w.value for w in at.warning)

    at.selectbox(key="remove_category_pick").set_value("Pets").run()
    at.button(key="remove_category").click().run()
    assert not at.exception, at.exception
    assert "Pets" not in at.selectbox(key="budget_for").options


def test_split_charge_counts_as_its_lines_and_review_warning_shows(seeded):
    from decimal import Decimal

    from tally.splits import SplitLine

    repo = Repository(boto3.resource("dynamodb", region_name="us-east-1").Table("tally"))
    repo.set_split("ACT-1", "A", [SplitLine("Groceries", Decimal("-5.25")), SplitLine("Household", Decimal("-13.00"))],
                   Decimal("-18.25"))
    at = AppTest.from_file(APP, default_timeout=30)
    at.run()
    at.sidebar.selectbox[0].set_value(seeded).run()
    assert not at.exception, at.exception
    assert _metric(at, "Spent") == "$69.75"          # unchanged: lines add up to the charge
    assert any("Split a transaction" in e.label for e in at.expander)
    assert any("Split from a receipt photo" in e.label for e in at.expander)

    repo._t.update_item(Key={"PK": "ACCT#ACT-1", "SK": "TXN#A"}, UpdateExpression="SET split_review = :t",
                        ExpressionAttributeValues={":t": True})
    at.run()
    assert any("changed amount after you split" in w.value for w in at.warning)

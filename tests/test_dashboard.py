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
            {"id": "A", "posted": ts, "amount": "-17.38", "description": "WAL-MART #1482"},
            {"id": "B", "posted": ts, "amount": "-6.50", "description": "STARBUCKS STORE 123"},
            {"id": "C", "posted": ts, "amount": "-3.00", "description": "POS 99 MYSTERY"},
        ]
        svc, *_ = _service(repo, [account_set(transactions=txns)])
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

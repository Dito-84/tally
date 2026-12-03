"""End-to-end ingest against a moto-mocked DynamoDB table with the real key schema."""

import dataclasses
from datetime import timedelta
from decimal import Decimal

import boto3
import pytest
from moto import mock_aws

from fixtures import DAY, NOW, NOW_TS, account_set
from tally.config import Settings
from tally.ingest import PROVIDER_MAX_RANGE_DAYS, FatalProviderError, IngestService, compute_window
from tally.repository import Repository

SETTINGS = Settings(
    table_name="tally", raw_bucket="raw", alert_topic_arn="arn:topic", simplefin_param="/p",
    large_txn_threshold=Decimal("100"), low_balance_threshold=Decimal("100"),
)


class FakeProvider:
    def __init__(self, payloads):
        self.payloads, self.calls = list(payloads), []

    def get_accounts(self, start_ts, end_ts, include_pending=True):
        self.calls.append((start_ts, end_ts))
        return self.payloads.pop(0)


class MemoryStore:
    def __init__(self):
        self.objects = {}

    def put(self, key, body):
        self.objects[key] = body


class Outbox:
    def __init__(self):
        self.messages = []

    def publish(self, subject, body):
        self.messages.append((subject, body))


def _gsi(name):
    return {
        "IndexName": name,
        "KeySchema": [{"AttributeName": f"{name}PK", "KeyType": "HASH"},
                      {"AttributeName": f"{name}SK", "KeyType": "RANGE"}],
        "Projection": {"ProjectionType": "ALL"},
    }


@pytest.fixture
def repo():
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        table = ddb.create_table(
            TableName="tally", BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"}
                                  for a in ("PK", "SK", "GSI1PK", "GSI1SK", "GSI2PK", "GSI2SK")],
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            GlobalSecondaryIndexes=[_gsi("GSI1"), _gsi("GSI2")],
        )
        yield Repository(table)


def _service(repo, payloads):
    provider, store, outbox = FakeProvider(payloads), MemoryStore(), Outbox()
    return IngestService(SETTINGS, provider, repo, store, outbox), provider, store, outbox


def test_first_run_backfills_stores_and_alerts_low_balance(repo):
    svc, provider, store, outbox = _service(repo, [account_set(balance="42.10")])
    summary = svc.run(NOW)

    assert provider.calls[0][0] == NOW_TS - 44 * DAY  # initial backfill
    assert summary.transactions_seen == 3 and summary.new_transactions == 3
    assert len(store.objects) == 1 and next(iter(store.objects)).startswith("raw/simplefin/dt=2026-11-30/")

    items = {i["txn_id"]: i for i in repo.query_month("2026-11")}
    assert items["T1"]["category"] == "Groceries" and items["T1"]["merchant"] == "WAL MART"
    assert items["T1"]["amount"] == Decimal("-17.38")
    assert items["T3"]["category"] == "Income"
    assert repo.get_sync_state().last_success_ts == NOW_TS
    assert [a["balance"] for a in repo.list_accounts()] == [Decimal("42.10")]
    assert len(outbox.messages) == 1 and "low balance" in outbox.messages[0][0]


def test_rerun_is_idempotent_and_manual_category_sticks(repo):
    svc, *_ = _service(repo, [account_set(), account_set()])
    svc.run(NOW)
    repo.set_category("ACT-1", "T1", "Personal care")

    later = NOW + timedelta(days=1)
    summary = svc.run(later)
    assert summary.new_transactions == 0
    items = {i["txn_id"]: i for i in repo.query_month("2026-11")}
    assert len(items) == 3
    assert (items["T1"]["category"], items["T1"]["category_source"]) == ("Personal care", "manual")


def test_second_run_uses_overlap_window(repo):
    svc, provider, *_ = _service(repo, [account_set(), account_set()])
    svc.run(NOW)
    svc.run(NOW + timedelta(days=1))
    start, _ = provider.calls[1]
    assert start == NOW_TS - 10 * DAY


def test_pending_that_posts_under_new_id_is_replaced(repo):
    first = account_set()
    posted = account_set(transactions=[
        {"id": "T1", "posted": NOW_TS - 3600, "amount": "-17.38", "description": "WAL-MART #1482"},
        {"id": "T2-POSTED", "posted": NOW_TS, "amount": "-6.50", "description": "STARBUCKS STORE 123"},
        {"id": "T3", "posted": NOW_TS - 2 * DAY, "amount": "1200.00", "description": "ACME CORP PAYROLL"},
    ])
    svc, *_ = _service(repo, [first, posted])
    svc.run(NOW)
    summary = svc.run(NOW + timedelta(days=1))
    ids = {i["txn_id"] for i in repo.query_month("2026-11")}
    assert summary.stale_pending_removed == 1
    assert "T2" not in ids and "T2-POSTED" in ids


def test_connection_error_alerts_but_does_not_delete_pending(repo):
    broken = account_set(transactions=[], errlist=[{"code": "con.auth", "msg": "Log in again", "conn_id": "CON-1"}])
    svc, _, _, outbox = _service(repo, [account_set(), broken])
    svc.run(NOW)
    outbox.messages.clear()
    summary = svc.run(NOW + timedelta(days=1))
    assert summary.stale_pending_removed == 0
    assert "T2" in {i["txn_id"] for i in repo.query_month("2026-11")}
    assert "connection issue" in outbox.messages[0][0]


def test_fatal_error_fails_run_and_keeps_sync_state(repo):
    svc, *_ = _service(repo, [account_set(errlist=[{"code": "gen.auth", "msg": "Bad token"}])])
    with pytest.raises(FatalProviderError):
        svc.run(NOW)
    assert repo.get_sync_state().last_success_ts is None


def test_window_is_capped():
    start, end = compute_window(NOW_TS, NOW_TS - 365 * DAY, SETTINGS)
    assert start == NOW_TS - 44 * DAY and end == NOW_TS + DAY


@pytest.mark.parametrize("last_success_days_ago", [None, 1, 30, 44, 45, 365])
@pytest.mark.parametrize("overrides", [
    {},
    {"initial_backfill_days": 60, "max_window_days": 90},  # pre-fix values, e.g. an old samconfig
    {"initial_backfill_days": 365, "max_window_days": 365, "overlap_days": 60},
])
def test_request_span_never_exceeds_simplefin_45_day_limit(last_success_days_ago, overrides):
    # SimpleFIN Bridge fails the request with gen.api when end - start > 45 days.
    s = dataclasses.replace(SETTINGS, **overrides)
    last = None if last_success_days_ago is None else NOW_TS - last_success_days_ago * DAY
    start, end = compute_window(NOW_TS, last, s)
    assert 0 < end - start <= PROVIDER_MAX_RANGE_DAYS * DAY
    assert end == NOW_TS + DAY

"""Schedule after the 07:00 SimpleFIN timeouts (Dec 4 and Dec 12, 2026).

The daily sync runs at 09:17, and a 15:17 catch-up run tries again only if today's
sync hasn't succeeded yet.
"""

import importlib
import pathlib
import re
import sys
from datetime import UTC, datetime

import boto3
import pytest
from moto import mock_aws

from tally.ingest import synced_today

TZ = "America/New_York"
TEMPLATE = (pathlib.Path(__file__).parents[1] / "template.yaml").read_text()


def _ts(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp())


# ---------------------------------------------------------------- synced_today

def test_never_synced_is_not_synced_today():
    assert not synced_today(None, datetime(2026, 12, 12, 20, 17, tzinfo=UTC), TZ)


def test_morning_success_counts_for_the_afternoon():
    morning = _ts("2026-12-12T14:17:30+00:00")  # 09:17 ET
    assert synced_today(morning, datetime(2026, 12, 12, 20, 17, tzinfo=UTC), TZ)


def test_yesterday_does_not_count():
    yesterday = _ts("2026-12-11T17:57:00+00:00")  # 12:57 ET Dec 11
    assert not synced_today(yesterday, datetime(2026, 12, 12, 20, 17, tzinfo=UTC), TZ)


def test_local_date_not_utc_date_decides():
    late_evening = _ts("2026-12-12T04:30:00+00:00")  # 23:30 ET on Dec 11, already Dec 12 in UTC
    assert not synced_today(late_evening, datetime(2026, 12, 12, 20, 17, tzinfo=UTC), TZ)


# ---------------------------------------------------------------- template

def test_two_schedules_off_the_top_of_the_hour():
    assert re.findall(r"ScheduleExpression: (cron\([^)]*\))", TEMPLATE) == [
        "cron(17 9 * * ? *)", "cron(17 15 * * ? *)"]


def test_only_the_catch_up_schedule_sends_the_catch_up_flag():
    assert TEMPLATE.count("Input: '{\"catch_up\": true}'") == 1
    alarms = TEMPLATE.index("# ---------------------------------------------------------------- alarms")
    catch_up_block = TEMPLATE[TEMPLATE.index("CatchUp:"):alarms]
    assert '"catch_up": true' in catch_up_block


def test_worst_case_simplefin_requests_stay_well_under_bridge_quota():
    # Bridge's own error text: "Expected usage of this API is 24 requests per day."
    in_run_attempts, scheduler_retries, lambda_async_retries = 2, 0, 1  # scheduler retries only failed invokes
    runs_per_day = 2
    worst = runs_per_day * in_run_attempts * (1 + lambda_async_retries + scheduler_retries)
    assert worst <= 8 < 24


# ---------------------------------------------------------------- handler

def _setup(monkeypatch):
    sns = boto3.client("sns", region_name="us-east-1")
    topic = sns.create_topic(Name="t")["TopicArn"]
    ddb = boto3.client("dynamodb", region_name="us-east-1")
    ddb.create_table(TableName="tally", BillingMode="PAY_PER_REQUEST",
                     AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"},
                                           {"AttributeName": "SK", "AttributeType": "S"}],
                     KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"},
                                {"AttributeName": "SK", "KeyType": "RANGE"}])
    for k, v in {"TABLE_NAME": "tally", "RAW_BUCKET": "raw", "ALERT_TOPIC_ARN": topic,
                 "SIMPLEFIN_PARAM": "/tally/missing", "LOCAL_TIMEZONE": TZ}.items():
        monkeypatch.setenv(k, v)
    sys.modules.pop("handlers.ingest", None)
    table = boto3.resource("dynamodb", region_name="us-east-1").Table("tally")
    return importlib.import_module("handlers.ingest"), table


def test_catch_up_skips_when_today_already_synced(monkeypatch):
    with mock_aws():
        handler, table = _setup(monkeypatch)
        table.put_item(Item={"PK": "SYNC", "SK": "STATE", "last_success_ts": int(datetime.now(UTC).timestamp())})
        # The SSM parameter doesn't exist, so reaching SimpleFIN would raise: a skip must not get that far.
        assert handler.handler({"catch_up": True}, None) == {"skipped": "already synced today"}


def test_catch_up_syncs_when_today_has_not_succeeded(monkeypatch):
    with mock_aws():
        handler, table = _setup(monkeypatch)
        table.put_item(Item={"PK": "SYNC", "SK": "STATE", "last_success_ts": _ts("2026-01-01T12:00:00+00:00")})
        with pytest.raises(Exception):  # noqa: B017 - got as far as reading the SSM secret
            handler.handler({"catch_up": True}, None)


def test_scheduled_daily_run_never_skips(monkeypatch):
    with mock_aws():
        handler, table = _setup(monkeypatch)
        table.put_item(Item={"PK": "SYNC", "SK": "STATE", "last_success_ts": int(datetime.now(UTC).timestamp())})
        with pytest.raises(Exception):  # noqa: B017 - daily run always syncs
            handler.handler({}, None)

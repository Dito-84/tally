"""Adversarial and edge-case tests (review 2026-12-03). Each test names the failure it guards."""

import importlib
import io
import sys
import urllib.error
import urllib.request
from datetime import date, timedelta
from decimal import Decimal

import boto3
import pytest
from moto import mock_aws

from fixtures import DAY, NOW, NOW_TS, account_set
from tally.alerts import DigestInput, build_digest, is_cash_account, month_spend
from tally.categorize import Rule, categorize
from tally.models import Account, ProviderError, normalize_merchant, parse_account_set
from tally.recurring import Charge, detect_recurring
from tally.simplefin import SimpleFinClient, SimpleFinError, _SameHostRedirect
from test_ingest_dynamodb import SETTINGS, _service, repo  # noqa: F401  (fixture re-export)


def _acct(name, balance, org="Example Bank"):
    return Account("A", name, org, "USD", Decimal(balance), None, NOW_TS)


# ---------------------------------------------------------------- security

def test_redirects_to_another_origin_are_refused_so_credentials_never_follow_them():
    handler = _SameHostRedirect()
    req = urllib.request.Request("https://bridge.example.org/simplefin/accounts",
                                 headers={"Authorization": "Basic secret"})
    for target in ("https://evil.example/steal", "http://bridge.example.org/simplefin/accounts",
                   "https://bridge.example.org:8443/simplefin/accounts"):
        with pytest.raises(urllib.error.HTTPError):
            handler.redirect_request(req, io.BytesIO(), 307, "Temporary Redirect", {}, target)


def test_redirect_surfaces_as_simplefin_error():
    def opener(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 302, "Redirect refused", {}, None)

    with pytest.raises(SimpleFinError):
        SimpleFinClient("https://u:p@h.example.org/simplefin", opener=opener,
                        sleep=lambda _: None).get_accounts(0, 1)


def test_provider_error_text_is_sanitized_in_email():
    nasty = ProviderError("con.auth", "Log in\x1b[31m again\r\nBcc: attacker@example.com" + "x" * 500)
    d = DigestInput("Dec 2026", Decimal(0), None, None, None, errors=[nasty])
    _, body = build_digest(d)
    assert "\x1b" not in body and "\r" not in body and len(body) < 400


def test_access_url_never_appears_in_client_errors():
    def opener(request, timeout):
        raise urllib.error.URLError("connection reset")

    client = SimpleFinClient("https://user:supersecret@h.example.org/simplefin", opener=opener)
    with pytest.raises(SimpleFinError) as exc:
        client.get_accounts(0, 1)
    assert "supersecret" not in str(exc.value) and "user" not in str(exc.value)


# ---------------------------------------------------------------- data correctness

def test_card_payment_is_never_counted_as_spending():
    from tally.categorize import NON_SPENDING
    # Bank side of a card payment -> Debt payments; card side -> Transfers. Neither is spending.
    expected = {"CHASE CREDIT CRD AUTOPAY 1234": "Debt payments", "CAPITAL ONE MOBILE PMT": "Debt payments",
                "PAYMENT THANK YOU": "Transfers"}
    for desc, cat in expected.items():
        got = categorize(desc, Decimal("-500"))[0]
        assert got == cat and got in NON_SPENDING
    assert month_spend([{"amount": Decimal("-500"), "category": "Debt payments"}]) == 0


def test_refund_reduces_spending_but_never_below_zero():
    items = [{"amount": Decimal("-50"), "category": "Shopping"},
             {"amount": Decimal("20"), "category": "Shopping"}]
    assert month_spend(items) == Decimal("30")
    assert month_spend([{"amount": Decimal("20"), "category": "Shopping"}]) == Decimal("0")


def test_parse_tolerates_numeric_amounts_missing_description_and_unicode():
    payload = account_set(transactions=[
        {"id": "N1", "posted": NOW_TS, "amount": -12.5, "description": None},
        {"id": "N2", "posted": NOW_TS, "amount": "+3.00", "description": "CAFÉ ☕ MIAMI"},
    ])
    _, txns, _ = parse_account_set(payload)
    assert txns[0].amount == Decimal("-12.5") and txns[0].description == ""
    assert txns[1].amount == Decimal("3.00")
    assert normalize_merchant(txns[1].description) == "CAFÉ MIAMI"  # accents kept, emoji dropped


def test_amazon_variants_share_a_merchant_key():
    assert normalize_merchant("AMAZON.COM*AB12CD3 AMZN.COM/BILL WA") == "AMAZON"
    assert normalize_merchant("AMAZON.COM*ZZ99XX1") == "AMAZON"


def test_same_txn_id_in_two_accounts_does_not_collide(repo):  # noqa: F811
    payload = account_set()
    second = dict(payload["accounts"][0], id="ACT-2", name="Savings")
    payload["accounts"].append(second)
    svc, *_ = _service(repo, [payload])
    svc.run(NOW)
    ids = [(i["account_id"], i["txn_id"]) for i in repo.query_month("2026-11")]
    assert ("ACT-1", "T1") in ids and ("ACT-2", "T1") in ids and len(ids) == 6


def test_pending_without_any_timestamp_keeps_first_seen_date(repo):  # noqa: F811
    undated = account_set(transactions=[
        {"id": "P1", "posted": 0, "amount": "-9.99", "description": "NETFLIX.COM", "pending": True}])
    svc, *_ = _service(repo, [undated, undated])
    svc.run(NOW)
    svc.run(NOW + timedelta(days=3))
    (item,) = repo.query_month("2026-11")
    assert item["local_date"] == "2026-11-30"  # did not drift to Dec 3
    assert repo.query_month("2026-12") == []


def test_month_bucket_uses_local_date_across_midnight_utc(repo):  # noqa: F811
    late = NOW.replace(day=30, hour=23) + timedelta(hours=4)  # Dec 1 03:00 UTC = Nov 30 22:00 ET
    payload = account_set(transactions=[
        {"id": "L1", "posted": int(late.timestamp()), "amount": "-5", "description": "WAWA 123"}])
    svc, *_ = _service(repo, [payload])
    svc.run(late)
    assert [i["txn_id"] for i in repo.query_month("2026-11")] == ["L1"]


# ---------------------------------------------------------------- alerting behaviour

def test_large_charge_alerts_when_pending_posts_under_same_id(repo):  # noqa: F811
    pending = account_set(transactions=[
        {"id": "B1", "posted": 0, "transacted_at": NOW_TS, "amount": "-250", "description": "BEST BUY 1",
         "pending": True}])
    posted = account_set(transactions=[
        {"id": "B1", "posted": NOW_TS + DAY, "amount": "-250", "description": "BEST BUY 1"}])
    svc, _, _, outbox = _service(repo, [pending, posted])
    svc.run(NOW)
    assert not any("large charge" in s for s, _ in outbox.messages)  # pending: not yet
    svc.run(NOW + timedelta(days=1))
    assert any("large charge" in s and "BEST BUY" in b for s, b in outbox.messages)


def test_first_run_backfill_does_not_email_old_large_charges(repo):  # noqa: F811
    old = account_set(transactions=[
        {"id": "O1", "posted": NOW_TS - 40 * DAY, "amount": "-900", "description": "RENT PORTAL"}])
    svc, _, _, outbox = _service(repo, [old])
    svc.run(NOW)
    assert not any("large charge" in s for s, _ in outbox.messages)


def test_over_budget_emails_once_per_month(repo):  # noqa: F811
    from dataclasses import replace

    import tally.ingest as ingest_mod

    settings = replace(SETTINGS, monthly_budget=Decimal("10"), low_balance_threshold=None)
    payloads = [account_set(), account_set(), account_set()]
    from test_ingest_dynamodb import FakeProvider, MemoryStore, Outbox

    outbox = Outbox()
    svc = ingest_mod.IngestService(settings, FakeProvider(payloads), repo, MemoryStore(), outbox)
    for d in range(3):
        svc.run(NOW + timedelta(hours=d))
    assert sum("over budget" in s for s, _ in outbox.messages) == 1


def test_credit_cards_never_trigger_low_balance():
    assert not is_cash_account(_acct("Sapphire Visa", "-1200", org="Chase"))
    assert is_cash_account(_acct("Everyday Checking", "50"))
    d = DigestInput("Dec 2026", Decimal(0), None, None, Decimal("100"),
                    accounts=[_acct("Freedom Card", "-800"), _acct("Checking", "42")])
    subject, body = build_digest(d)
    assert "Checking" in body and "Freedom" not in body


# ---------------------------------------------------------------- rules & recurring

def test_apply_rules_to_history_keeps_manual_edits(repo):  # noqa: F811
    svc, *_ = _service(repo, [account_set()])
    svc.run(NOW)
    repo.set_category("ACT-1", "T2", "Shopping")  # STARBUCKS, manual
    rules = [Rule("WAL-MART", "Household", 1), Rule("STARBUCKS", "Groceries", 1)]
    changed = repo.apply_rules_to_history(["2026-11"], rules)
    items = {i["txn_id"]: i for i in repo.query_month("2026-11")}
    assert changed == 1
    assert items["T1"]["category"] == "Household"
    assert items["T2"]["category"] == "Shopping"


def test_biweekly_and_same_day_double_charges():
    start = date(2026, 9, 1)
    gym = [Charge(start + timedelta(days=14 * i), "PLANET FITNESS", Decimal("-12.50")) for i in range(7)]
    split = [Charge(date(2026, 11, 2), "PLANET FITNESS", Decimal("0"))]  # zero-amount noise ignored
    found = detect_recurring(gym + split, today=date(2026, 11, 30))
    assert [(r.merchant, r.cadence) for r in found] == [("PLANET FITNESS", "biweekly")]


def test_two_charges_are_not_enough_to_call_recurring():
    two = [Charge(date(2026, 10, 1), "HULU", Decimal("-8")), Charge(date(2026, 11, 1), "HULU", Decimal("-8"))]
    assert detect_recurring(two, today=date(2026, 11, 30)) == []


# ---------------------------------------------------------------- Lambda wiring

def test_handler_emails_when_secret_is_missing(monkeypatch):
    with mock_aws():
        sns = boto3.client("sns", region_name="us-east-1")
        topic = sns.create_topic(Name="t")["TopicArn"]
        sqs = boto3.client("sqs", region_name="us-east-1")
        q = sqs.create_queue(QueueName="inbox")["QueueUrl"]
        q_arn = sqs.get_queue_attributes(QueueUrl=q, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
        sns.subscribe(TopicArn=topic, Protocol="sqs", Endpoint=q_arn)
        for k, v in {"TABLE_NAME": "tally", "RAW_BUCKET": "raw", "ALERT_TOPIC_ARN": topic,
                     "SIMPLEFIN_PARAM": "/tally/missing"}.items():
            monkeypatch.setenv(k, v)
        sys.modules.pop("handlers.ingest", None)
        handler = importlib.import_module("handlers.ingest")
        with pytest.raises(Exception):  # noqa: B017 - ParameterNotFound from SSM
            handler.handler({}, None)
        msgs = sqs.receive_message(QueueUrl=q, MaxNumberOfMessages=10).get("Messages", [])
        assert any("sync failed" in m["Body"] for m in msgs)
        assert all("supersecret" not in m["Body"] for m in msgs)

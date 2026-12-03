from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from fixtures import NOW_TS, account_set
from tally.models import Transaction, normalize_merchant, parse_account_set


def test_parse_v2_account_set():
    accounts, txns, errors = parse_account_set(account_set())
    assert errors == []
    assert accounts[0].org_name == "Example Bank"
    assert accounts[0].balance == Decimal("232.62")
    assert [t.txn_id for t in txns] == ["T1", "T2", "T3"]
    assert txns[0].amount == Decimal("-17.38")  # Decimal, never float
    assert txns[1].pending is True and txns[1].posted_ts == 0


def test_parse_errors_fatal_vs_partial():
    payload = account_set(errlist=[
        {"code": "con.auth", "msg": "Reauthenticate", "conn_id": "CON-1"},
        {"code": "gen.auth", "msg": "Bad token"},
    ])
    _, _, errors = parse_account_set(payload)
    assert [e.is_fatal for e in errors] == [False, True]


def test_parse_v1_deprecated_errors_strings():
    _, _, errors = parse_account_set({"errors": ["Something broke"], "accounts": []})
    assert errors[0].code == "gen." and errors[0].is_fatal


@pytest.mark.parametrize("raw,expected", [
    ("WAL-MART #1482 TAMPA FL", "WAL MART"),
    ("NETFLIX.COM 866-579-7172 CA", "NETFLIX"),
    ("SQ *BLUE BOTTLE COFFEE", "BLUE BOTTLE"),
    ("POS PURCHASE SHELL OIL 57444", "SHELL OIL"),
    ("12345 6789", "UNKNOWN"),
])
def test_normalize_merchant(raw, expected):
    assert normalize_merchant(raw) == expected


def test_local_date_uses_new_york_not_utc():
    # 2026-12-01 03:00 UTC is still Nov 30 in New York.
    ts = int(datetime(2026, 12, 1, 3, 0, tzinfo=UTC).timestamp())
    t = Transaction("A", "T", ts, None, Decimal("-1"), "X", False)
    assert t.local_date("America/New_York", NOW_TS) == date(2026, 11, 30)


def test_pending_without_posted_falls_back_to_transacted_then_now():
    t = Transaction("A", "T", 0, None, Decimal("-1"), "X", True)
    assert t.effective_ts(fallback_ts=NOW_TS) == NOW_TS

"""Categories: four new built-ins (Dec 2026) and private custom categories."""

from decimal import Decimal

import boto3
import pytest
from moto import mock_aws

from tally.categorize import CATEGORIES, NON_SPENDING, Rule, all_categories, categorize, clean_category_name
from tally.repository import Repository


@pytest.mark.parametrize("desc,expected", [
    ("UBER *TRIP HELP.UBER.COM", "Transportation"),
    ("LYFT *RIDE SUN 8PM", "Transportation"),
    ("SUNPASS*ACC12345", "Transportation"),
    ("E-PASS TOLL ORLANDO", "Transportation"),
    ("PARKMOBILE 12345", "Parking"),
    ("SPOTHERO 98765", "Parking"),
    ("CITY PARKING GARAGE", "Parking"),
    ("AUTOZONE #1234", "Auto"),
    ("JIFFY LUBE #555", "Auto"),
    ("O'REILLY AUTO PARTS 12", "Auto"),
    ("AMC THEATRES 0123", "Entertainment/Lifestyle"),
    ("TICKETMASTER", "Entertainment/Lifestyle"),
    ("TOPGOLF TAMPA", "Entertainment/Lifestyle"),
    ("UBER EATS PENDING", "Dining"),        # still dining, not transportation
    ("SHELL OIL 57444", "Gas"),             # fuel stays Gas, not Auto
])
def test_new_builtin_rules(desc, expected):
    assert categorize(desc, Decimal("-10"))[0] == expected


def test_new_categories_count_as_spending():
    for c in ("Entertainment/Lifestyle", "Auto", "Parking", "Transportation"):
        assert c in CATEGORIES and c not in NON_SPENDING
    assert "Transport" not in CATEGORIES


def test_all_categories_puts_custom_before_other_and_skips_duplicates():
    cats = all_categories(["Pets", "gifts", "dining"])  # "dining" duplicates a built-in
    assert cats[-2:] == ["Other", "Uncategorized"]
    assert cats[-4:-2] == ["gifts", "Pets"]
    assert cats.count("Dining") == 1 and "dining" not in cats


@pytest.mark.parametrize("name,ok", [
    ("  Pets  ", "Pets"), ("Kids   activities", "Kids activities"),
])
def test_clean_category_name_accepts(name, ok):
    assert clean_category_name(name, list(CATEGORIES)) == ok


@pytest.mark.parametrize("name", ["", "   ", "Groceries", "groceries", "x" * 41, "Bad\x07name"])
def test_clean_category_name_rejects(name):
    with pytest.raises(ValueError):
        clean_category_name(name, list(CATEGORIES))


def _gsi(name):
    return {"IndexName": name,
            "KeySchema": [{"AttributeName": f"{name}PK", "KeyType": "HASH"},
                          {"AttributeName": f"{name}SK", "KeyType": "RANGE"}],
            "Projection": {"ProjectionType": "ALL"}}


@pytest.fixture
def repo():
    with mock_aws():
        table = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="tally", BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"}
                                  for a in ("PK", "SK", "GSI1PK", "GSI1SK", "GSI2PK", "GSI2SK")],
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            GlobalSecondaryIndexes=[_gsi("GSI1"), _gsi("GSI2")],
        )
        yield Repository(table)


def test_custom_category_crud(repo):
    repo.put_custom_category("Pets")
    repo.put_custom_category("Gifts")
    assert repo.list_custom_categories() == ["Gifts", "Pets"]
    repo.delete_custom_category("pets")  # case-insensitive key
    assert repo.list_custom_categories() == ["Gifts"]


def test_custom_category_works_in_rules(repo):
    repo.put_custom_category("Pets")
    rules = [Rule("PETSMART", "Pets", 50)]
    assert categorize("PETSMART #123", Decimal("-30"), rules) == ("Pets", "rule")


def test_rename_category_moves_transactions_budgets_and_rules(repo):
    from datetime import timedelta

    from fixtures import NOW, account_set
    from tally.ingest import IngestService
    from test_ingest_dynamodb import SETTINGS, FakeProvider, MemoryStore, Outbox

    # Simulate data saved before the rename: an old-style "Transport" transaction (manual),
    # a "Transport" budget and a user rule pointing at "Transport".
    svc = IngestService(SETTINGS, FakeProvider([account_set()]), repo, MemoryStore(), Outbox())
    svc.run(NOW)
    repo.set_category("ACT-1", "T1", "Transport")
    repo.put_budget("Transport", Decimal("60"))
    repo.put_user_rule(Rule("METRO", "Transport", 40))

    months = [f"{NOW:%Y-%m}", f"{NOW - timedelta(days=31):%Y-%m}"]
    assert repo.rename_category("Transport", "Transportation", months) == \
        {"transactions": 1, "budgets": 1, "rules": 1}
    items = {i["txn_id"]: i for i in repo.query_month(f"{NOW:%Y-%m}")}
    assert items["T1"]["category"] == "Transportation" and items["T1"]["category_source"] == "manual"
    assert repo.list_budgets() == {"Transportation": Decimal("60")}
    assert [(r.pattern, r.category) for r in repo.list_user_rules()] == [("METRO", "Transportation")]
    # Idempotent.
    assert repo.rename_category("Transport", "Transportation", months) == \
        {"transactions": 0, "budgets": 0, "rules": 0}

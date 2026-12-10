from decimal import Decimal

from tally.report import account_label, is_spend, merchant_breakdown

ITEMS = [
    {"merchant": "PUBLIX", "amount": Decimal("-40.00"), "category": "Groceries"},
    {"merchant": "PUBLIX", "amount": Decimal("-10.50"), "category": "Groceries"},
    {"merchant": "ALDI", "amount": Decimal("-60.00"), "category": "Groceries"},
    {"merchant": "PUBLIX", "amount": Decimal("5.00"), "category": "Groceries"},  # refund: not spend
    {"merchant": "SHELL", "amount": Decimal("-30.00"), "category": "Gas"},
    {"merchant": "CARD EPAYMENT", "amount": Decimal("-500.00"), "category": "Transfers"},
    {"merchant": "", "description": "POS 1234", "amount": Decimal("-3.00"), "category": "Uncategorized"},
]


def test_breakdown_groups_by_merchant_largest_first():
    assert merchant_breakdown(ITEMS, "Groceries") == [
        {"merchant": "ALDI", "transactions": 1, "total": Decimal("60.00")},
        {"merchant": "PUBLIX", "transactions": 2, "total": Decimal("50.50")},
    ]


def test_breakdown_excludes_other_categories_and_non_spending():
    assert merchant_breakdown(ITEMS, "Transfers") == []
    assert merchant_breakdown(ITEMS, "Dining") == []


def test_breakdown_falls_back_to_description_for_blank_merchant():
    assert merchant_breakdown(ITEMS, "Uncategorized")[0]["merchant"] == "POS 1234"


def test_breakdown_ties_sort_by_name():
    items = [{"merchant": m, "amount": "-5", "category": "Dining"} for m in ("ZAXBYS", "ARBYS")]
    assert [r["merchant"] for r in merchant_breakdown(items, "Dining")] == ["ARBYS", "ZAXBYS"]


def test_is_spend():
    assert is_spend({"amount": "-1", "category": "Dining"})
    assert not is_spend({"amount": "1", "category": "Dining"})
    assert not is_spend({"amount": "-1", "category": "Transfers"})
    assert not is_spend({"amount": "-1", "category": "Income"})


def test_account_label():
    assert account_label({"org_name": "Example Bank", "name": "Checking (1234)"}) == "Example Bank Checking (1234)"
    assert account_label({"org_name": None, "name": "Checking"}) == "Checking"
    assert account_label({"account_id": "ACT-9"}) == "ACT-9"


def test_shown_balance_uses_available_for_cash_and_owed_for_cards():
    from tally.report import shown_balance
    assert shown_balance({"balance": "500.00", "available_balance": "450.00"}) == Decimal("450.00")  # hold
    assert shown_balance({"balance": "700.00"}) == Decimal("700.00")
    assert shown_balance({"balance": "-2047.78", "available_balance": "0.00"}) == Decimal("-2047.78")
    assert shown_balance({"balance": "-25.00", "available_balance": "-25.00"}) == Decimal("-25.00")  # overdrawn

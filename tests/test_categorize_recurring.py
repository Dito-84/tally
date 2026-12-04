from datetime import date, timedelta
from decimal import Decimal

import pytest

from tally.alerts import DigestInput, build_digest, month_spend
from tally.budgets import OVERALL, BudgetAlert, BudgetStatus
from tally.categorize import CATEGORIES, Rule, categorize
from tally.recurring import Charge, detect_recurring


@pytest.mark.parametrize("desc,expected", [
    ("WAL-MART #1482 TAMPA FL", "Groceries"),
    ("UBER EATS PENDING", "Dining"),       # specific rule beats generic "UBER"
    ("UBER *TRIP HELP.UBER.COM", "Transport"),
    ("NETFLIX.COM 866-579-7172", "Subscriptions"),
    ("ZELLE TO JOHN", "Transfers"),
    ("RANDOM SHOP 99", "Uncategorized"),
])
def test_default_rules(desc, expected):
    assert categorize(desc, Decimal("-10"))[0] == expected


def test_positive_unknown_amount_is_income():
    assert categorize("ACME CORP PAYROLL", Decimal("100")) == ("Income", "default")


def test_user_rules_win_over_defaults():
    rules = [Rule("WAL-MART", "Household", 50)]
    assert categorize("WAL-MART #1482", Decimal("-5"), rules) == ("Household", "rule")


def test_categories_are_personal_only():
    # Tally tracks personal accounts only (architecture.md §1, ADR-10): no business categories.
    assert not [c for c in CATEGORIES if "business" in c.lower() or "pleat" in c.lower()]
    assert "Uncategorized" in CATEGORIES and len(CATEGORIES) == len(set(CATEGORIES))


def _monthly(merchant, amount, n, start=date(2026, 7, 15)):
    return [Charge(start + timedelta(days=30 * i), merchant, Decimal(amount)) for i in range(n)]


def test_detects_monthly_subscription():
    charges = _monthly("NETFLIX", "-15.49", 5)
    found = detect_recurring(charges, today=date(2026, 11, 30))
    assert len(found) == 1
    r = found[0]
    assert (r.merchant, r.cadence, r.typical_amount, r.occurrences) == ("NETFLIX", "monthly", Decimal("15.49"), 5)
    assert r.next_expected == r.last_date + timedelta(days=30)


def test_ignores_irregular_and_variable_and_cancelled():
    irregular = [Charge(date(2026, 11, d), "WAL MART", Decimal("-20")) for d in (1, 4, 19, 22)]
    bills = ("-40", "-90", "-55", "-120")
    variable = [Charge(c.day, "TECO", Decimal(a)) for c, a in zip(_monthly("X", "-1", 4), bills, strict=True)]
    cancelled = _monthly("HULU", "-7.99", 3, start=date(2026, 1, 1))
    found = detect_recurring(irregular + variable + cancelled, today=date(2026, 11, 30))
    assert found == []


def test_deposits_never_recurring_charges():
    assert detect_recurring(_monthly("PAYROLL", "1200", 6), today=date(2026, 11, 30)) == []


def test_month_spend_excludes_transfers_and_income():
    items = [
        {"amount": Decimal("-17.38"), "category": "Groceries"},
        {"amount": Decimal("-500"), "category": "Transfers"},
        {"amount": Decimal("1200"), "category": "Income"},
    ]
    assert month_spend(items) == Decimal("17.38")


def test_digest_none_when_quiet_and_flags_when_not():
    base = dict(month_label="November 2026", month_spend=Decimal("50"), monthly_budget=Decimal("100"),
                large_threshold=Decimal("100"), low_balance_threshold=None)
    assert build_digest(DigestInput(**base)) is None
    over = BudgetStatus(OVERALL, Decimal("100"), Decimal("150"), Decimal("100"))
    noisy = DigestInput(**{**base, "month_spend": Decimal("150")},
                        budget_alerts=[BudgetAlert(over, 100)],
                        new_posted=[{"merchant": "BEST BUY", "amount": Decimal("-250"), "local_date": "2026-11-30"}])
    subject, body = build_digest(noisy)
    assert "large charge" in subject and "over budget" in subject
    assert "$50.00 over" in body and "BEST BUY" in body


def test_atm_cash_is_spending_and_atm_fees_stay_fees():
    from tally.categorize import NON_SPENDING
    assert categorize("ATM WITHDRAWAL 0042 MAIN ST", Decimal("-100")) == ("Cash", "rule")
    assert categorize("CASH WITHDRAWAL BRANCH 12", Decimal("-60")) == ("Cash", "rule")
    assert categorize("ATM FEE NON-NETWORK", Decimal("-3.00")) == ("Fees", "rule")
    assert categorize("ATM SURCHARGE", Decimal("-2.50")) == ("Fees", "rule")
    assert "Cash" in CATEGORIES and "Cash" not in NON_SPENDING


def test_bank_specific_withdrawal_text_needs_a_user_rule():
    desc = "XX6304 WITHDRAWAL 7540 W HILLSBOROUG TAMPA FL PD3299 00000670"
    assert categorize(desc, Decimal("-80")) == ("Uncategorized", "default")  # no built-in guess
    assert categorize(desc, Decimal("-80"), [Rule("XX6304 WITHDRAWAL", "Cash", 50)]) == ("Cash", "rule")


def test_store_and_amex_payments_are_debt_payments_not_spending():
    from tally.budgets import category_spend
    from tally.categorize import NON_SPENDING
    for desc in ("MACYS AUTO PYMT 722146933001393", "AMEX EPAYMENT ACH PMT M4764"):
        assert categorize(desc, Decimal("-240")) == ("Debt payments", "rule")
    assert "Debt payments" in CATEGORIES and "Debt payments" in NON_SPENDING
    assert category_spend([{"amount": Decimal("-240"), "category": "Debt payments"}]) == {}

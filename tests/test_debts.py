from datetime import date
from decimal import Decimal

import pytest

from tally.debts import Debt, avalanche, current_balance, debt_lines, payoff, status, what_if_extra
from test_ingest_dynamodb import repo  # noqa: F401

D = Decimal
TODAY = date(2026, 12, 3)
STORE = Debt("Store Card", D("12.50"), D(150), D("1500.00"), TODAY, match="STORECARD AUTO PYMT")


def test_store_card_payoff_date_and_interest():
    p = payoff(D("1500.00"), D("12.50"), D(150), TODAY)
    assert p.months == 11 and p.paid_off == date(2027, 11, 3)
    assert D(90) < p.interest < D(95)                     # about $92 of interest left in total


def test_a_payment_below_the_interest_never_pays_off():
    p = payoff(D(5000), D("24.99"), D(100), TODAY)        # interest ~$104/mo
    assert p.months is None and p.paid_off is None
    assert payoff(D(0), D("24.99"), D(100), TODAY).months == 0


def test_connected_card_balance_is_owed_as_positive():
    card = Debt("Example Card", D("24.99"), D("55.00"), account_id="CARD")
    accounts = [{"account_id": "CARD", "balance": "-1400.00"}]
    bal, source, _ = current_balance(card, accounts, [], TODAY)
    assert (bal, source) == (D("1400.00"), "connected")
    assert current_balance(card, [{"account_id": "CARD", "balance": "25.00"}], [], TODAY)[0] == 0  # credit


def test_entered_balance_takes_off_later_payments_and_adds_interest():
    items = [
        {"local_date": "2026-12-16", "amount": "-150", "description": "STORECARD AUTO PYMT 000000000000"},
        {"local_date": "2026-12-01", "amount": "-150", "description": "STORECARD AUTO PYMT 000000000000"},  # before
        {"local_date": "2026-12-20", "amount": "-50", "description": "STORECARD STORE 123"},              # a purchase
    ]
    bal, source, paid = current_balance(STORE, [], items, date(2026, 12, 20))
    interest = (D("1500.00") * D("12.50") / D(36500) * 17).quantize(D("0.01"))
    assert paid == D(150) and source == "estimated from Dec 03"
    assert bal == D("1500.00") + interest - D(150)


def test_avalanche_and_what_if_extra():
    accounts = [{"account_id": "CARD", "balance": "-1400.00"}]
    card = Debt("Example Card", D("24.99"), D("55.00"), account_id="CARD")
    sts = avalanche([status(STORE, [], [], TODAY), status(card, accounts, [], TODAY)])
    assert [s.debt.name for s in sts] == ["Example Card", "Store Card"]      # highest rate first
    top = sts[0]
    assert top.monthly_interest == D("29.16")                    # 1,400.00 x 24.99% / 12
    months, saved = what_if_extra(top, D(100), TODAY)
    assert months > 20 and saved > D(400)                        # big win at 24.99%
    lines = debt_lines(sts)
    assert lines[0].startswith("  Example Card: $1,400.00 at 24.99%, $55.00/mo -> ")


def test_debt_crud_and_validation(repo):  # noqa: F811
    repo.put_debt(STORE)
    repo.put_debt(Debt("Example Card", D("24.99"), D("55.00"), account_id="CARD"))
    assert [d.name for d in repo.list_debts()] == ["Example Card", "Store Card"]
    assert repo.list_debts()[1] == STORE
    repo.delete_debt("example-card")
    assert [d.name for d in repo.list_debts()] == ["Store Card"]
    with pytest.raises(ValueError):
        repo.put_debt(Debt("Nothing", D(10), D(50)))               # no balance and no account
    with pytest.raises(ValueError):
        repo.put_debt(Debt("Free", D(10), D(0), D(100)))           # no payment


def test_weekly_plan_email_lists_debts_highest_rate_first():
    from tally.bills import PlanSettings, format_plan, plan_week
    p = plan_week(TODAY, D(500), [], PlanSettings(weekly_income=D(800), payday=4, weekly_cap=D(350)))
    p.debt_lines = debt_lines(avalanche([status(STORE, [], [], TODAY)]))
    body = format_plan(p)[1]
    assert "Debt payoff (highest rate first" in body and "Store Card: $1,500.00 at 12.50%" in body

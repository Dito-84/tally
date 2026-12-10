from datetime import date, timedelta
from decimal import Decimal

import pytest

from fixtures import NOW, account_set
from tally.bills import (
    Bill,
    PlanSettings,
    add_months,
    format_plan,
    match_payments,
    next_due,
    occurrences,
    plan_week,
    schedule,
)
from tally.ingest import IngestService
from tally.planning import current_plan, plan_account
from test_ingest_dynamodb import SETTINGS, FakeProvider, MemoryStore, Outbox, repo  # noqa: F401

D = Decimal
FRI = 4


def _c(day, amount, desc):
    return {"local_date": day, "amount": D(amount), "description": desc}


# ---------------------------------------------------------------- dates

def test_add_months_clamps_to_month_end():
    assert add_months(date(2027, 1, 31), 1) == date(2027, 2, 28)
    assert add_months(date(2026, 11, 16), 2) == date(2027, 1, 16)
    assert add_months(date(2026, 12, 3), 1, day=31) == date(2027, 1, 31)


def test_next_due_from_last_payment():
    macys = Bill("Store Card", D(150), due_day=16)
    d = next_due(macys, date(2026, 11, 16), date(2026, 12, 3))
    assert d.when == date(2026, 12, 16) and not d.overdue


def test_next_due_skips_a_cycle_already_paid_early():
    amex = Bill("Card minimum", D("55.00"), due_day=8)
    # Paid Nov 30 for the Dec 8 due date: next one is Jan 8.
    assert next_due(amex, date(2026, 11, 30), date(2026, 12, 3)).when == date(2027, 1, 8)


def test_next_due_every_two_months():
    support = Bill("Gym membership", D(45), every_months=2)
    assert next_due(support, date(2026, 11, 10), date(2026, 12, 3)).when == date(2027, 1, 10)


def test_overdue_only_after_a_grace_period():
    netflix = Bill("Netflix", D("17.99"))
    assert not next_due(netflix, date(2026, 11, 1), date(2026, 12, 3)).overdue   # due Dec 1, 2 days ago
    assert next_due(netflix, date(2026, 10, 28), date(2026, 12, 3)).overdue      # due Nov 28


def test_next_due_from_due_day_or_unknown():
    assert next_due(Bill("Ins", D(120), due_day=23), None, date(2026, 12, 3)).when == date(2026, 12, 23)
    assert next_due(Bill("Ins", D(120), due_day=2), None, date(2026, 12, 3)).when == date(2027, 1, 2)
    assert next_due(Bill("Prime", D("14.99")), None, date(2026, 12, 3)).when is None


# ---------------------------------------------------------------- matching charges to bills

BILLS = [
    Bill("Apple Music", D("10.99"), match="APPLE.COM/BILL"),
    Bill("iCloud", D("0.99"), match="APPLE.COM/BILL"),
    Bill("Netflix", D("17.99"), match="NETFLIX"),
    Bill("Car insurance", D("120.00")),                        # no pattern: exact amount only
    Bill("Card minimum", D("55.00"), match="EXAMPLE CARD"),
    Bill("Old gym", D(30), match="GYM", active=False),
]


def test_match_by_pattern_and_closest_amount():
    paid = match_payments(BILLS, [
        _c("2026-11-13", "-0.99", "APPLE.COM/BILL 866-712-7753"),
        _c("2026-11-14", "-10.99", "APPLE.COM/BILL 866-712-7753"),
        _c("2026-11-28", "-17.99", "NETFLIX.COM"),
        _c("2026-10-28", "-17.99", "NETFLIX.COM"),
        _c("2026-11-08", "-61.25", "EXAMPLE CARD ACH PMT"),  # minimum varies: still the card
    ])
    assert paid["icloud"][:2] == (date(2026, 11, 13), D("0.99"))
    assert paid["apple-music"] == (date(2026, 11, 14), D("10.99"), "APPLE.COM/BILL 866-712-7753")
    assert paid["netflix"].day == date(2026, 11, 28)                # latest wins
    assert paid["card-minimum"][:2] == (date(2026, 11, 8), D("61.25"))


def test_exact_amount_fallback_and_what_never_matches():
    paid = match_payments(BILLS, [
        _c("2026-11-23", "-120.00", "AUTO INSURER 0000"),
        _c("2026-11-20", "-119.99", "SOMETHING ELSE"),
        _c("2026-11-21", "120.00", "REFUND"),                       # money in: never a bill payment
        _c("2026-11-22", "-30.00", "GYM 44"),                        # inactive bill
    ])
    assert paid == {"car-insurance": (date(2026, 11, 23), D("120.00"), "AUTO INSURER 0000")}


# ---------------------------------------------------------------- schedule and weeks

def test_schedule_drops_past_one_offs_and_sorts_undated_last():
    bills = [Bill("Prime", D("14.99")), Bill("Rent split", D(200), every_months=0, due_date=date(2026, 12, 4)),
             Bill("Rent split", D(200), every_months=0, due_date=date(2026, 12, 11)), Bill("Ins", D(120), due_day=23)]
    out = schedule(bills, {}, date(2026, 12, 6))
    assert [(d.bill.name, d.when) for d in out] == [
        ("Rent split", date(2026, 12, 11)), ("Ins", date(2026, 12, 23)), ("Prime", None)]


def test_occurrences_never_double_count_and_owed_bills_count_today():
    today = date(2026, 12, 6)
    late = next_due(Bill("Netflix", D("17.99")), date(2026, 10, 28), today)  # expected Nov 28
    assert occurrences(late, today, today + timedelta(days=6), today) == [today]
    assert occurrences(late, today + timedelta(days=7), today + timedelta(days=13), today) == []
    soon = next_due(Bill("Cloud storage", D("19.99"), due_day=12), None, today)
    assert occurrences(soon, today, today + timedelta(days=6), today) == [date(2026, 12, 12)]
    assert occurrences(soon, today + timedelta(days=7), today + timedelta(days=13), today) == []


# ---------------------------------------------------------------- the plan

PLAN_BILLS = [
    Bill("Card minimum", D("55.00"), due_day=8),
    Bill("Cloud storage", D("19.99"), due_day=12),
    Bill("Store Card", D(150), due_day=16),
    Bill("Car insurance", D("120.00"), due_day=23),
    Bill("Rent split", D(200), every_months=0, due_date=date(2026, 12, 11)),
    Bill("Prime", D("14.99")),                                   # no date yet
]
SETTINGS_800 = PlanSettings(weekly_income=D(800), payday=FRI, weekly_cap=D(350))


def _plan(cash="400", settings=SETTINGS_800, bills=PLAN_BILLS, today=date(2026, 12, 6)):
    return plan_week(today, D(cash), schedule(bills, {}, today), settings)


def test_plan_numbers():
    p = _plan()
    # This week Sun Dec 6 - Sat Dec 12: one Friday deposit; the card, Rent split, Cloud storage due.
    assert p.this_week.income == D(800)
    assert [d.bill.name for _, d in p.this_week.bills] == ["Card minimum", "Rent split", "Cloud storage"]
    assert p.this_week.bills_total == D("274.99")
    # Next week: Store Card $150 + $350 of spending is covered by its $800 deposit -> nothing held back.
    assert p.next_week.bills_total == D(150) and p.reserve_next_week == 0
    assert p.undated_reserve == D("14.99")
    assert p.safe_to_spend == D("910.02")      # 400 + 800 - 274.99 - 0 - 14.99
    assert p.spend_limit == D(350)
    # Day by day ($50/day of spending): the low point is Thu Dec 10, the day before Friday's deposit.
    assert (p.lowest, p.lowest_day) == (D("95.00"), date(2026, 12, 10)) and p.warnings == []
    low = _plan(cash="100")
    assert "Projected balance dips to -$205.00 on Thu Dec 10." in low.warnings


def test_plan_holds_back_for_a_short_next_week():
    p = _plan(cash="100", settings=PlanSettings(weekly_income=D(300), payday=FRI, weekly_cap=D(350)))
    # Next week: 150 + 350 - 300 = 200 held back. Safe = 100 + 300 - 274.99 - 200 - 14.99 < 0.
    assert p.reserve_next_week == D(200)
    assert p.safe_to_spend == D("-89.98") and p.spend_limit == 0
    assert any("below your $350.00 cap" in w for w in p.warnings)


def test_format_plan_is_readable_and_has_no_account_numbers():
    subject, body = format_plan(_plan())
    assert subject == "Tally: week plan Dec 06-Dec 12, spend up to $350.00"
    assert "Sun Dec 06 - Sat Dec 12" in body and "Card minimum" in body and "Held for undated bills" in body
    assert "Prime: set a due day" in body and "Next week (Dec 13-Dec 19)" in body


def test_plan_account_prefers_the_chosen_then_checking():
    accts = [{"account_id": "S", "name": "Spending"}, {"account_id": "C", "name": "Everyday Checking"}]
    assert plan_account(accts, "S")["account_id"] == "S"
    assert plan_account(accts, None)["account_id"] == "C"
    assert plan_account([], None) is None


# ---------------------------------------------------------------- storage + Sunday email (moto)

def test_bill_and_settings_crud(repo):  # noqa: F811
    repo.put_bill(Bill("Store Card", D(150), due_day=16, match="STORECARD"))
    repo.put_bill(Bill("Rent split", D(200), every_months=0, due_date=date(2026, 12, 11)))
    repo.put_bill(Bill("Rent split", D(200), every_months=0, due_date=date(2026, 12, 18)))  # distinct key
    assert [b.key for b in repo.list_bills()] == ["rent-split-2026-12-11", "rent-split-2026-12-18", "store-card"]
    repo.delete_bill("rent-split-2026-12-11")
    assert len(repo.list_bills()) == 2
    with pytest.raises(ValueError):
        repo.put_bill(Bill("Bad", D(0)))
    with pytest.raises(ValueError):
        repo.put_bill(Bill("Once", D(5), every_months=0))
    assert repo.get_plan_settings() == PlanSettings()
    repo.put_plan_settings(SETTINGS_800)
    assert repo.get_plan_settings() == SETTINGS_800


def _svc(repo, outbox, runs=4):  # noqa: F811
    s = SETTINGS.__class__(**{**SETTINGS.__dict__, "low_balance_threshold": None, "large_txn_threshold": None})
    return IngestService(s, FakeProvider([account_set()] * runs), repo, MemoryStore(), outbox)


def _plans(outbox):
    return [m for m in outbox.messages if m[0].startswith("Tally: week plan")]


def test_week_plan_email_on_sunday_once(repo):  # noqa: F811
    sunday = NOW - timedelta(days=1)      # NOW is Mon Nov 30, 2 pm New York
    outbox = Outbox()
    svc = _svc(repo, outbox)
    svc.run(sunday)
    assert _plans(outbox) == []                       # nothing to plan with yet
    repo.put_plan_settings(SETTINGS_800)
    repo.put_bill(Bill("Groceries run", D("18.25"), match="WAL-MART"))
    svc.run(sunday + timedelta(hours=1))
    svc.run(sunday + timedelta(hours=2))
    svc.run(NOW)                                      # Monday: no plan
    [(subject, body)] = _plans(outbox)
    assert "spend up to $350.00" in subject
    assert "Cash now:               $500.00" in body  # the fixture's checking balance


def test_current_plan_uses_matched_payments(repo):  # noqa: F811
    _svc(repo, Outbox(), runs=1).run(NOW)            # stores WAL-MART $18.25 on Nov 30
    repo.put_bill(Bill("Walmart", D("18.25"), match="WAL-MART"))
    repo.put_plan_settings(SETTINGS_800)
    p = current_plan(repo, date(2026, 12, 25))
    [(when, due)] = p.this_week.bills
    assert (when, due.last_paid) == (date(2026, 12, 30), date(2026, 11, 30))


# ---------------------------------------------------------------- CSV import (scripts/bills.py)

def test_csv_import_parses_and_reports_bad_lines():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("bills_cli", Path(__file__).resolve().parents[1] / "scripts/bills.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    rows = ["name,amount,every_months,due_day,due_date,match",
            "Store Card,$150,1,16,,STORECARD", "Gym membership,45,2,10,,", "Rent split,200,0,,2026-12-11,",
            "Prime,14.99,,,,PRIME"]
    bills = cli.parse_rows(rows)
    assert [(b.name, b.amount, b.every_months, b.due_day) for b in bills] == [
        ("Store Card", D(150), 1, 16), ("Gym membership", D(45), 2, 10), ("Rent split", D(200), 0, None),
        ("Prime", D("14.99"), 1, None)]
    assert bills[2].due_date == date(2026, 12, 11)
    with pytest.raises(ValueError, match="line 2"):
        cli.parse_rows(["name,amount", "Broken,abc"])


# ---------------------------------------------------------------- when deposits are expected

def test_fixed_payday_skips_a_deposit_that_already_arrived():
    from tally.bills import deposit_dates
    s = SETTINGS_800  # Fridays
    thu = date(2026, 12, 3)
    assert deposit_dates(thu, s, None) == [date(2026, 12, 4), date(2026, 12, 11)]
    # Friday's deposit landed a day early (Thu): it's in the cash balance, so don't count Dec 4 again.
    assert deposit_dates(thu, s, date(2026, 12, 3)) == [date(2026, 12, 11)]
    # Last week's deposit doesn't cancel this week's.
    assert deposit_dates(thu, s, date(2026, 11, 27)) == [date(2026, 12, 4), date(2026, 12, 11)]


def test_varying_payday_expects_a_week_after_the_last_plus_slack():
    from tally.bills import VARIES, deposit_dates
    s = PlanSettings(weekly_income=D(800), payday=VARIES, weekly_cap=D(350))
    thu = date(2026, 12, 3)
    # Last deposit Mon Nov 30: next planned Wed Dec 9 (7 days + 2 days late), then Dec 16.
    assert deposit_dates(thu, s, date(2026, 11, 30)) == [date(2026, 12, 9), date(2026, 12, 16)]
    # Already late (last one Nov 20) or never seen: assume the last day of this week.
    assert deposit_dates(thu, s, date(2026, 11, 20)) == [date(2026, 12, 9), date(2026, 12, 16)]
    assert deposit_dates(thu, s, None) == [date(2026, 12, 9), date(2026, 12, 16)]
    # Arrived today: it's in cash; the next one is next week.
    assert deposit_dates(thu, s, thu) == [date(2026, 12, 12)]
    assert deposit_dates(thu, PlanSettings(payday=VARIES), None) == []


def test_varying_payday_plans_bills_before_the_deposit_from_cash():
    from tally.bills import VARIES
    s = PlanSettings(weekly_income=D(800), payday=VARIES, weekly_cap=D(350))
    p = plan_week(date(2026, 12, 6), D(400), schedule(PLAN_BILLS, {}, date(2026, 12, 6)), s)
    # Same totals as a Friday payday, but the deposit is assumed on Sat Dec 12, after
    # the card (8th) and the rent split (11th), so the low point comes earlier in the week.
    assert p.this_week.income == D(800) and p.safe_to_spend == D("910.02")
    assert p.deposits[0] == date(2026, 12, 12)
    _, body = format_plan(p)
    assert "payday varies; planned as if it lands Sat Dec 12" in body


def test_last_deposit_ignores_transfers_small_credits_and_other_accounts():
    from tally.planning import last_deposit
    items = [
        {"account_id": "BANK", "local_date": "2026-11-27", "amount": "700", "category": "Income"},
        {"account_id": "BANK", "local_date": "2026-12-01", "amount": "300", "category": "Transfers"},
        {"account_id": "BANK", "local_date": "2026-12-02", "amount": "12.50", "category": "Income"},
        {"account_id": "FID", "local_date": "2026-12-02", "amount": "900", "category": "Income"},
    ]
    assert last_deposit(items, "BANK", D(800), date(2026, 12, 3)) == date(2026, 11, 27)
    assert last_deposit(items, "BANK", D(0), date(2026, 12, 3)) is None


def test_varies_round_trips_through_storage(repo):  # noqa: F811
    from tally.bills import VARIES
    s = PlanSettings(weekly_income=D(800), payday=VARIES, weekly_cap=D(350))
    repo.put_plan_settings(s)
    assert repo.get_plan_settings() == s
    with pytest.raises(ValueError):
        repo.put_plan_settings(PlanSettings(payday=9))


# ---------------------------------------------------------------- spotting a wrong match

def test_amount_off_flags_a_suspicious_match():
    bills = [Bill("Apple Music", D("10.99"), match="APPLE.COM/BILL"), Bill("iCloud", D("0.99"), match="APPLE.COM/BILL")]
    # A $16.49 App Store subscription (some other app) is closest to Apple Music: flagged.
    paid = match_payments(bills, [_c("2026-11-30", "-16.49", "APPLE.COM/BILL")])
    music = schedule(bills, paid, date(2026, 12, 3))[0]
    assert music.bill.name == "Apple Music" and music.amount_off and music.last_description == "APPLE.COM/BILL"
    ok = schedule(bills, match_payments(bills, [_c("2026-11-30", "-12.50", "APPLE.COM/BILL")]), date(2026, 12, 3))
    assert not ok[0].amount_off                                     # within 20%: price change or tax
    assert not schedule([Bill("Prime", D("14.99"))], {}, date(2026, 12, 3))[0].amount_off


# ---------------------------------------------------------------- moving surplus to savings

def test_safe_to_move_uses_only_money_already_on_hand():
    assert _plan().safe_to_move == 0                     # $400 cash is all spoken for
    rich = _plan(cash="2000")
    # safe 2,510.02 - this week's $350 cap - the $800 deposit not yet received.
    assert rich.safe_to_spend == D("2510.02") and rich.safe_to_move == D("1360.02")
    assert _plan(cash="2000", settings=PlanSettings(weekly_income=D(800), payday=FRI)).safe_to_move == 0  # no cap


def test_buffer_is_kept_out_of_safe_to_move():
    s = PlanSettings(weekly_income=D(800), payday=FRI, weekly_cap=D(350), buffer=D(150))
    assert _plan(cash="2000", settings=s).safe_to_move == D("1210.02")


def test_savings_progress_line_and_subject():
    p = _plan(cash="2000", settings=PlanSettings(weekly_income=D(800), payday=FRI, weekly_cap=D(350),
                                                 savings_goal=D(1000)))
    p.savings_balance, p.savings_name = D("250.00"), "Emergency Fund"
    assert p.savings_line == "Emergency Fund: $250.00 of $1,000.00 (25%), $750.00 to go"
    subject, body = format_plan(p)
    assert subject.endswith("move $1,360.02 to savings") and "Move to savings:        $1,360.02" in body
    p.savings_balance = D(1700)
    assert "goal of $1,000.00 reached" in p.savings_line and "highest-rate debt" in p.savings_line


def test_savings_account_found_by_name():
    from tally.planning import savings_account
    accts = [{"account_id": "C", "name": "Everyday Checking"}, {"account_id": "S", "name": "Spending"},
             {"account_id": "E", "name": "Emergency Fund"}]
    assert savings_account(accts, None)["account_id"] == "E"
    assert savings_account(accts, "S")["account_id"] == "S"
    assert savings_account(accts[:2], None) is None


def test_moves_to_brokerage_are_transfers_not_spending():
    from tally.categorize import categorize
    for desc, amount in [("FID BKG SVC LLC MONEYLINE", "-200"), ("Electronic Funds Transfer Received", "200"),
                         ("TRANSFERRED FROM VS X12-345678", "200")]:
        assert categorize(desc, D(amount))[0] == "Transfers"


def test_savings_settings_round_trip(repo):  # noqa: F811
    s = PlanSettings(weekly_income=D(800), payday=FRI, weekly_cap=D(310), buffer=D(150),
                     savings_goal=D(1000), savings_account_id="E")
    repo.put_plan_settings(s)
    assert repo.get_plan_settings() == s


# ---------------------------------------------------------------- transactions lagging the balance

def _lag_plan(balance_as_of, txns_through, last_deposit, income="800"):
    from tally.bills import VARIES
    s = PlanSettings(weekly_income=D(income), payday=VARIES, weekly_cap=D(310))
    today = date(2026, 12, 4)
    p = plan_week(today, D(700), schedule([], {}, today), s, last_deposit)
    p.balance_as_of, p.txns_through = balance_as_of, txns_through
    return p


def test_warns_when_a_paycheck_may_be_in_the_balance_but_not_yet_in_transactions():
    # Dec 4 sync: balance from Dec 3 (includes the paycheck), transactions only through Dec 2.
    p = _lag_plan(date(2026, 12, 3), date(2026, 12, 2), last_deposit=date(2026, 11, 26))
    assert p.deposit_may_be_double_counted
    [w] = [w for w in p.warnings if "counted twice" in w]
    assert "through Dec 02" in w and "from Dec 03" in w and "$800.00" in w


def test_no_lag_warning_when_caught_up_too_soon_after_a_paycheck_or_no_income():
    caught_up = _lag_plan(date(2026, 12, 3), date(2026, 12, 3), date(2026, 11, 26))
    recent_pay = _lag_plan(date(2026, 12, 3), date(2026, 12, 2), date(2026, 12, 1))  # next one not due yet
    no_income = _lag_plan(date(2026, 12, 3), date(2026, 12, 2), None, income="0")
    unknown = _lag_plan(None, date(2026, 12, 2), date(2026, 11, 26))
    for p in (caught_up, recent_pay, no_income, unknown):
        assert not p.deposit_may_be_double_counted
        assert not any("counted twice" in w for w in p.warnings)


def test_current_plan_reads_balance_date_and_newest_transaction(repo):  # noqa: F811
    _svc(repo, Outbox(), runs=1).run(NOW)            # fixture balance-date = NOW (Nov 30, New York)
    repo.put_plan_settings(SETTINGS_800)
    p = current_plan(repo, date(2026, 12, 1))
    assert p.balance_as_of == date(2026, 11, 30)
    assert p.txns_through is not None and p.txns_through <= date(2026, 11, 30)

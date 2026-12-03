from datetime import date, timedelta
from decimal import Decimal

import pytest

from fixtures import NOW, account_set
from tally.alerts import month_spend
from tally.budgets import (
    OVERALL,
    BudgetStatus,
    budget_statuses,
    category_spend,
    due_alerts,
    month_fraction,
    thresholds_up_to,
)
from tally.ingest import IngestService
from test_ingest_dynamodb import SETTINGS, FakeProvider, MemoryStore, Outbox, repo  # noqa: F401

ITEMS = [
    {"amount": Decimal("-40"), "category": "Dining"},
    {"amount": Decimal("-20"), "category": "Dining"},
    {"amount": Decimal("10"), "category": "Dining"},       # refund nets against Dining
    {"amount": Decimal("-100"), "category": "Groceries"},
    {"amount": Decimal("30"), "category": "Shopping"},     # refund bigger than the charges
    {"amount": Decimal("-500"), "category": "Transfers"},  # never spending
    {"amount": Decimal("1200"), "category": "Income"},
]


def _status(limit, spent, expected="0"):
    return BudgetStatus("Dining", Decimal(limit), Decimal(spent), Decimal(expected))


# ---------------------------------------------------------------- pure logic

def test_category_spend_nets_refunds_and_skips_transfers_and_income():
    assert category_spend(ITEMS) == {"Dining": Decimal(50), "Groceries": Decimal(100), "Shopping": Decimal(0)}


def test_overall_budget_matches_the_dashboard_spent_figure():
    [overall] = budget_statuses({OVERALL: Decimal(1000)}, ITEMS, "2026-12", date(2026, 12, 15))
    assert overall.spent == month_spend(ITEMS) == Decimal(120)


@pytest.mark.parametrize("spent,level", [("79.99", 0), ("80", 80), ("100", 80), ("100.01", 100)])
def test_levels(spent, level):
    assert _status("100", spent).level == level


def test_status_numbers_and_pace():
    s = _status("300", "200", expected="150")
    assert (s.pct, s.remaining, s.pace_note) == (Decimal(67), Decimal(100), "$50.00 above pace")
    assert _status("300", "100", expected="150").pace_note == "on or under pace"
    assert _status("300", "320").pace_note == "over by $20.00"


def test_month_fraction():
    assert month_fraction("2026-12", date(2026, 12, 15)) == Decimal(15) / Decimal(31)
    assert month_fraction("2027-02", date(2027, 2, 14)) == Decimal("0.5")
    assert month_fraction("2026-11", date(2026, 12, 1)) == 1
    assert month_fraction("2027-01", date(2026, 12, 1)) == 0


def test_statuses_skip_non_positive_and_order_overall_first_then_fullest():
    budgets = {"Groceries": Decimal(400), OVERALL: Decimal(2000), "Dining": Decimal(60), "Gas": Decimal(0)}
    out = budget_statuses(budgets, ITEMS, "2026-12", date(2026, 12, 31))
    assert [s.key for s in out] == [OVERALL, "Dining", "Groceries"]
    assert out[1].expected_by_now == Decimal(60)  # full month elapsed


def test_due_alerts_skip_sent_and_100_covers_80():
    over, near, fine = _status("40", "50"), _status("60", "50"), _status("500", "50")
    over = BudgetStatus("Dining", over.limit, over.spent, over.expected_by_now)
    near = BudgetStatus("Groceries", near.limit, near.spent, near.expected_by_now)
    alerts = due_alerts([over, near, fine], already_sent={("Groceries", 80)})
    assert [(a.status.key, a.threshold) for a in alerts] == [("Dining", 100)]
    assert thresholds_up_to(100) == [80, 100] and thresholds_up_to(80) == [80]


# ---------------------------------------------------------------- storage + sync (moto)

def test_budget_crud(repo):  # noqa: F811
    repo.put_budget("Dining", Decimal("300"))
    repo.put_budget(OVERALL, Decimal("2000.50"))
    assert repo.list_budgets() == {"Dining": Decimal("300"), OVERALL: Decimal("2000.50")}
    repo.put_budget("Dining", Decimal("250"))  # update in place
    repo.delete_budget(OVERALL)
    assert repo.list_budgets() == {"Dining": Decimal("250")}
    with pytest.raises(ValueError):
        repo.put_budget("Gas", Decimal(0))


def _svc(repo, outbox, runs=6, settings=SETTINGS):  # noqa: F811
    s = settings.__class__(**{**settings.__dict__, "low_balance_threshold": None, "large_txn_threshold": None})
    return IngestService(s, FakeProvider([account_set()] * runs), repo, MemoryStore(), outbox)


def _budget_mails(outbox):
    return [(s, b) for s, b in outbox.messages if "budget" in s]


def test_category_budget_emails_once_at_80_then_once_over(repo):  # noqa: F811
    # Fixture spending this month: WAL-MART $17.38 (Groceries) and STARBUCKS $6.50 (Dining).
    outbox = Outbox()
    svc = _svc(repo, outbox)
    repo.put_budget("Groceries", Decimal("20"))           # 87%
    svc.run(NOW)
    svc.run(NOW + timedelta(hours=1))
    mails = _budget_mails(outbox)
    assert len(mails) == 1 and "budget at 80%" in mails[0][0]
    assert "Groceries: $17.38 of $20.00 (87%, $2.62 left)" in mails[0][1]

    repo.put_budget("Groceries", Decimal("15"))           # now over
    svc.run(NOW + timedelta(hours=2))
    svc.run(NOW + timedelta(hours=3))
    mails = _budget_mails(outbox)
    assert len(mails) == 2 and "over budget" in mails[1][0]
    assert "Groceries: $17.38 of $15.00 ($2.38 over)" in mails[1][1]


def test_jumping_straight_over_sends_only_the_over_email(repo):  # noqa: F811
    outbox = Outbox()
    repo.put_budget("Dining", Decimal("5"))
    svc = _svc(repo, outbox)
    for h in range(3):
        svc.run(NOW + timedelta(hours=h))
    mails = _budget_mails(outbox)
    assert len(mails) == 1 and "over budget" in mails[0][0] and "80%" not in mails[0][0]


def test_dashboard_overall_budget_overrides_deploy_parameter(repo):  # noqa: F811
    outbox = Outbox()
    settings = SETTINGS.__class__(**{**SETTINGS.__dict__, "monthly_budget": Decimal("10")})
    repo.put_budget(OVERALL, Decimal("1000"))              # $23.88 spent: nowhere near
    _svc(repo, outbox, settings=settings).run(NOW)
    assert _budget_mails(outbox) == []


def test_failed_send_is_retried_next_run(repo):  # noqa: F811
    class Flaky(Outbox):
        def publish(self, subject, body):
            if not self.messages and not getattr(self, "failed", False):
                self.failed = True
                raise RuntimeError("SNS down")
            super().publish(subject, body)

    outbox = Flaky()
    repo.put_budget("Dining", Decimal("5"))
    svc = _svc(repo, outbox)
    with pytest.raises(RuntimeError):
        svc.run(NOW)
    svc.run(NOW + timedelta(hours=1))
    assert len(_budget_mails(outbox)) == 1

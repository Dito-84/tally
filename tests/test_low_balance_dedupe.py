"""Low-balance alerts fire when an account drops under the threshold and again only when its
balance changes, not every day it stays low (Dec 2026: two near-zero cash accounts in every email)."""

from datetime import timedelta

from fixtures import NOW, account_set
from test_ingest_dynamodb import _service, repo  # noqa: F401  (fixture re-export)


def _low_emails(outbox):
    return [body for subject, body in outbox.messages if "low balance" in subject]


def test_same_low_balance_is_reported_once(repo):  # noqa: F811
    svc, _, _, outbox = _service(repo, [account_set(balance="42.10")] * 3)
    for day in range(3):
        svc.run(NOW + timedelta(days=day))
    assert len(_low_emails(outbox)) == 1


def test_changed_low_balance_is_reported_again(repo):  # noqa: F811
    svc, _, _, outbox = _service(repo, [account_set(balance="42.10"), account_set(balance="16.05")])
    svc.run(NOW)
    svc.run(NOW + timedelta(days=1))
    emails = _low_emails(outbox)
    assert len(emails) == 2 and "$16.05" in emails[1]


def test_recovery_then_new_drop_alerts_again(repo):  # noqa: F811
    payloads = [account_set(balance="42.10"), account_set(balance="900.00"), account_set(balance="42.10")]
    svc, _, _, outbox = _service(repo, payloads)
    for day in range(3):
        svc.run(NOW + timedelta(days=day))
    assert len(_low_emails(outbox)) == 2


def test_marker_written_only_after_send(repo):  # noqa: F811
    class FailingOutbox:
        messages: list = []

        def publish(self, subject, body):
            raise RuntimeError("SNS down")

    svc, *_ = _service(repo, [account_set(balance="42.10")])
    svc.notifier = FailingOutbox()
    try:
        svc.run(NOW)
    except RuntimeError:
        pass
    assert repo.alert_values("low-balance") == {}

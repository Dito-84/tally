"""The daily ingest pipeline, with dependencies injected so it can be tested without AWS."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from . import metrics
from .alerts import DigestInput, build_digest, low_balance_accounts, month_spend, spendable
from .bills import format_plan
from .budgets import OVERALL, budget_statuses, due_alerts, thresholds_up_to
from .categorize import categorize
from .config import Settings
from .models import ProviderError, normalize_merchant, parse_account_set
from .planning import current_plan
from .recurring import Charge, detect_recurring
from .repository import UPSERT_NEW, UPSERT_POSTED, Repository

log = logging.getLogger(__name__)
DAY = 86_400
ALERT_RECENCY_DAYS = 5  # large-charge alerts only for charges dated within this many days


class Provider(Protocol):
    def get_accounts(self, start_ts: int, end_ts: int, include_pending: bool = True) -> dict: ...


class RawStore(Protocol):
    def put(self, key: str, body: bytes) -> None: ...


class Notifier(Protocol):
    def publish(self, subject: str, body: str) -> None: ...


class FatalProviderError(Exception):
    """The provider reported a general (non-partial) error; the run must fail."""


@dataclass
class RunSummary:
    window_start: int
    window_end: int
    accounts: int
    transactions_seen: int
    new_transactions: int
    stale_pending_removed: int
    recurring: int
    new_recurring: int
    provider_errors: int
    alert_sent: bool
    plan_sent: bool = False

    def as_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


# SimpleFIN Bridge rejects requests whose start-date..end-date span exceeds 45 days
# ("gen.api: Requested date range exceeds recommended range of 45 days"), observed on the
# first live sync 2026-12-03. The protocol doesn't document it, so it is enforced here
# regardless of settings.
PROVIDER_MAX_RANGE_DAYS = 45


def compute_window(now_ts: int, last_success_ts: int | None, s: Settings) -> tuple[int, int]:
    """Fetch window: backfill on first run, else re-fetch an overlap, capped at max_window_days.

    The whole request span (including the +1 day of clock-skew margin on end) never exceeds
    PROVIDER_MAX_RANGE_DAYS, so at most 44 days of history can be fetched in one run.
    """
    end = now_ts + DAY  # end-date is exclusive; +1 day covers clock skew
    if last_success_ts is None:
        start = now_ts - s.initial_backfill_days * DAY
    else:
        start = max(last_success_ts - s.overlap_days * DAY, now_ts - s.max_window_days * DAY)
    return max(start, end - PROVIDER_MAX_RANGE_DAYS * DAY), end


def _months_back(today: date, n: int) -> list[str]:
    months, y, m = [], today.year, today.month
    for _ in range(n):
        months.append(f"{y:04d}-{m:02d}")
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return months


def synced_today(last_success_ts: int | None, now: datetime, timezone: str) -> bool:
    """True if the last successful sync happened on today's local date.

    The 15:17 catch-up schedule uses this to skip the SimpleFIN call when the morning run
    already worked: Bridge data refreshes about once a day, and it allows ~24 requests a day.
    """
    if last_success_ts is None:
        return False
    tz = ZoneInfo(timezone)
    return datetime.fromtimestamp(last_success_ts, tz).date() == now.astimezone(tz).date()


class IngestService:
    def __init__(self, settings: Settings, provider: Provider, repo: Repository,
                 raw_store: RawStore, notifier: Notifier):
        self.s, self.provider, self.repo, self.raw, self.notifier = settings, provider, repo, raw_store, notifier

    def run(self, now: datetime | None = None) -> RunSummary:
        now = now or datetime.now(UTC)
        now_ts = int(now.timestamp())
        today = now.astimezone(ZoneInfo(self.s.timezone)).date()

        state = self.repo.get_sync_state()
        start, end = compute_window(now_ts, state.last_success_ts, self.s)
        log.info("fetching window %s..%s", start, end)

        payload = self.provider.get_accounts(start, end, include_pending=True)

        # Bronze: land the untouched response before any parsing, so every run is replayable.
        key = f"raw/simplefin/dt={today.isoformat()}/run={now_ts}.json"
        self.raw.put(key, json.dumps(payload, separators=(",", ":")).encode())

        accounts, txns, errors = parse_account_set(payload)
        fatal = [e for e in errors if e.is_fatal]
        if fatal:
            raise FatalProviderError("; ".join(f"{e.code}: {e.msg}" for e in fatal))

        for a in accounts:
            self.repo.upsert_account(a)

        rules = self.repo.list_user_rules()
        new_posted: list[dict] = []
        new_count = 0
        fetched_ids: dict[str, set[str]] = {}
        for t in txns:
            fetched_ids.setdefault(t.account_id, set()).add(t.txn_id)
            day = t.local_date(self.s.timezone, fallback_ts=now_ts)
            merchant = normalize_merchant(t.description)
            category, source = categorize(t.description, t.amount, rules)
            status = self.repo.upsert_transaction(t, day, merchant, category, source)
            if status == UPSERT_NEW:
                new_count += 1
            # Alert on a charge once, when it first appears as posted: brand new, or a pending
            # charge that just posted under the same id. Skip backfilled history (first run).
            just_posted = (status == UPSERT_NEW and not t.pending) or status == UPSERT_POSTED
            if just_posted and (today - day).days <= ALERT_RECENCY_DAYS:
                new_posted.append({"merchant": merchant, "amount": t.amount, "local_date": day.isoformat()})

        removed = self._reconcile_pending(accounts, fetched_ids, errors)

        # Recurring detection over the lookback window (GSI1 month partitions).
        history: list[dict] = []
        for month in _months_back(today, self.s.recurring_lookback_months):
            history.extend(self.repo.query_month(month))
        charges = [
            Charge(date.fromisoformat(i["local_date"]), i["merchant"], i["amount"])
            for i in history if not i.get("pending")
        ]
        recurring = detect_recurring(charges, today)
        previously_known = set(self.repo.list_recurring())
        new_recurring = [r for r in recurring if r.merchant not in previously_known]
        self.repo.replace_recurring(recurring)

        this_month = [i for i in history if i["local_date"].startswith(f"{today:%Y-%m}")]
        spent = month_spend(this_month)

        # Budgets come from the dashboard (DynamoDB). The MonthlyBudget deploy parameter is the
        # fallback for the overall budget. Each budget emails at most once per month per
        # threshold (80%, 100%), so a bad week doesn't mean a daily nag.
        budget_period = f"{today:%Y-%m}"
        budgets = self.repo.list_budgets()
        if OVERALL not in budgets and self.s.monthly_budget is not None:
            budgets[OVERALL] = self.s.monthly_budget
        statuses = budget_statuses(budgets, this_month, budget_period, today)
        sent = {(s.key, s.level) for s in statuses
                if s.level and self.repo.alert_sent(f"budget{s.level}:{s.key}", budget_period)}
        budget_alerts = due_alerts(statuses, sent)

        # Low balance: report an account when it first drops under the threshold and again only
        # when its balance changes, not every day it stays low (a $0.04 account isn't news daily).
        low_now = {a.account_id: a for a in low_balance_accounts(accounts, self.s.low_balance_threshold)}
        low_seen = self.repo.alert_values("low-balance")
        low_to_report = [a for aid, a in low_now.items() if low_seen.get(aid) != str(spendable(a))]
        errored_accounts = {e.account_id for e in errors if e.account_id}
        for aid in low_seen.keys() - low_now.keys():
            if aid in {a.account_id for a in accounts} and aid not in errored_accounts:
                self.repo.clear_alert("low-balance", aid)  # recovered: a future drop alerts again

        review_seen = self.repo.alert_values("split-review")
        splits_to_review = [i for i in history if i.get("split_review")
                            and review_seen.get(f"{i['account_id']}:{i['txn_id']}") != str(i["amount"])]

        digest = build_digest(
            DigestInput(
                month_label=f"{today:%B %Y}",
                month_spend=spent,
                budget_alerts=budget_alerts,
                monthly_budget=budgets.get(OVERALL),
                large_threshold=self.s.large_txn_threshold,
                low_balance_threshold=self.s.low_balance_threshold,
                new_posted=new_posted,
                accounts=accounts,
                new_recurring=new_recurring,
                errors=errors,
                low_balance_accounts=low_to_report,
                splits_to_review=splits_to_review,
            )
        )
        if digest:
            self.notifier.publish(*digest)
            for a in budget_alerts:  # marked only after a successful send, so a failed send retries
                for t in thresholds_up_to(a.threshold):
                    self.repo.mark_alert_sent(f"budget{t}:{a.status.key}", budget_period)
            for a in low_to_report:
                self.repo.set_alert_value("low-balance", a.account_id, str(spendable(a)))
            for t in splits_to_review:
                self.repo.set_alert_value("split-review", f"{t['account_id']}:{t['txn_id']}", str(t["amount"]))

        # Sunday: the week plan, once per ISO week (after a successful send, so a failure retries).
        plan_sent = False
        week_key = f"{today:%G-W%V}"
        if today.weekday() == 6 and not self.repo.alert_sent("week-plan", week_key):
            plan = current_plan(self.repo, today, history)
            if plan is not None:
                self.notifier.publish(*format_plan(plan))
                self.repo.mark_alert_sent("week-plan", week_key)
                plan_sent = True

        summary = RunSummary(
            window_start=start, window_end=end, accounts=len(accounts), transactions_seen=len(txns),
            new_transactions=new_count, stale_pending_removed=removed, recurring=len(recurring),
            new_recurring=len(new_recurring), provider_errors=len(errors), alert_sent=bool(digest),
            plan_sent=plan_sent,
        )
        self.repo.put_sync_state(now_ts, summary.as_dict())
        metrics.emit({
            "SyncSucceeded": 1, "TransactionsSeen": len(txns),
            "NewTransactions": new_count, "ProviderErrors": len(errors),
        })
        log.info("run complete %s", summary.as_dict())
        return summary

    def _reconcile_pending(self, accounts, fetched_ids: dict[str, set[str]],
                           errors: list[ProviderError]) -> int:
        """Delete stored pending items the provider no longer returns.

        Skipped for any account with an error this run, so a broken connection can't wipe data.
        Assumes the fetch window covers all live pending items (true: overlap >= pending lifetime).
        """
        errored = {e.account_id for e in errors if e.account_id}
        errored_conns = {e.conn_id for e in errors if e.conn_id}
        if errored_conns:
            return 0  # can't map conn->accounts safely from errors alone; be conservative
        removed = 0
        for a in accounts:
            if a.account_id in errored:
                continue
            stale = self.repo.list_pending_ids(a.account_id) - fetched_ids.get(a.account_id, set())
            for txn_id in stale:
                self.repo.delete_transaction(a.account_id, txn_id)
                removed += 1
        return removed

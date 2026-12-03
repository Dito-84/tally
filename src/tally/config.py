"""Runtime settings, read once from environment variables set by the SAM template."""

from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import Decimal


def _optional_decimal(name: str) -> Decimal | None:
    raw = os.environ.get(name, "").strip()
    if not raw or raw == "0":
        return None
    return Decimal(raw)


@dataclass(frozen=True)
class Settings:
    table_name: str
    raw_bucket: str
    alert_topic_arn: str
    simplefin_param: str
    timezone: str = "America/New_York"
    initial_backfill_days: int = 44
    overlap_days: int = 10
    max_window_days: int = 44
    recurring_lookback_months: int = 6
    monthly_budget: Decimal | None = None
    large_txn_threshold: Decimal | None = None
    low_balance_threshold: Decimal | None = None

    @classmethod
    def from_env(cls) -> Settings:
        env = os.environ
        return cls(
            table_name=env["TABLE_NAME"],
            raw_bucket=env["RAW_BUCKET"],
            alert_topic_arn=env["ALERT_TOPIC_ARN"],
            simplefin_param=env["SIMPLEFIN_PARAM"],
            timezone=env.get("LOCAL_TIMEZONE", "America/New_York"),
            initial_backfill_days=int(env.get("INITIAL_BACKFILL_DAYS", "44")),
            overlap_days=int(env.get("OVERLAP_DAYS", "10")),
            max_window_days=int(env.get("MAX_WINDOW_DAYS", "44")),
            recurring_lookback_months=int(env.get("RECURRING_LOOKBACK_MONTHS", "6")),
            monthly_budget=_optional_decimal("MONTHLY_BUDGET"),
            large_txn_threshold=_optional_decimal("LARGE_TXN_THRESHOLD"),
            low_balance_threshold=_optional_decimal("LOW_BALANCE_THRESHOLD"),
        )

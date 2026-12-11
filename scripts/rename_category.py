#!/usr/bin/env python3
"""Rename a category everywhere it's used: transactions (last 24 months), budgets and rules.

Safe to run more than once. Default: the built-in rename Transport -> Transportation.

    make migrate-categories
    python3 scripts/rename_category.py --old "Transport" --new "Transportation"
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import boto3  # noqa: E402

from tally.repository import Repository  # noqa: E402


def last_months(today: date, n: int) -> list[str]:
    idx = today.year * 12 + today.month - 1
    return [f"{(idx - i) // 12:04d}-{(idx - i) % 12 + 1:02d}" for i in range(n)]


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--old", default="Transport")
    p.add_argument("--new", default="Transportation")
    p.add_argument("--months", type=int, default=24)
    p.add_argument("--profile", default=None)
    p.add_argument("--region", default="us-east-1")
    p.add_argument("--table", default="tally")
    a = p.parse_args()
    repo = Repository(boto3.Session(profile_name=a.profile, region_name=a.region).resource("dynamodb").Table(a.table))
    counts = repo.rename_category(a.old, a.new, last_months(date.today(), a.months))
    print(f'"{a.old}" -> "{a.new}": {counts["transactions"]} transaction(s), '
          f'{counts["budgets"]} budget(s), {counts["rules"]} rule(s) updated.')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

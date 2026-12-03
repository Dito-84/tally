#!/usr/bin/env python3
"""Claim a SimpleFIN setup token and store the access URL in SSM as a SecureString.

The setup token is read with getpass (not echoed, not saved in shell history), and the
access URL is written straight to SSM and never printed.

Usage:
    python scripts/claim_simplefin.py --profile default --region us-east-1
"""

from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import boto3  # noqa: E402

from tally.simplefin import SimpleFinClient, claim_access_url  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--param", default="/tally/simplefin/access-url")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--check", action="store_true", help="After storing, fetch balances to verify.")
    args = parser.parse_args()

    # Pre-flight: prove we can write to SSM *before* spending the one-time token.
    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    try:
        identity = session.client("sts").get_caller_identity()
        session.client("ssm").describe_parameters(MaxResults=1)
    except Exception as exc:  # noqa: BLE001 - any failure here means "don't claim yet"
        print(f"AWS check failed, token NOT used: {exc}", file=sys.stderr)
        return 1
    print(f"AWS account {identity['Account']} OK; parameter will be {args.param} in {args.region}.")

    token = getpass.getpass("Paste SimpleFIN setup token (input hidden): ").strip()
    if not token:
        print("No token entered.", file=sys.stderr)
        return 1

    access_url = claim_access_url(token)  # one-time: a token can only be claimed once

    session.client("ssm").put_parameter(
        Name=args.param,
        Value=access_url,
        Type="SecureString",
        KeyId="alias/aws/ssm",
        Overwrite=True,
        Description="SimpleFIN access URL for Tally (contains credentials)",
    )
    client = SimpleFinClient(access_url)
    print(f"Stored access URL for {client.host} in SSM parameter {args.param}.")

    if args.check:
        import time

        now = int(time.time())
        data = client.get_accounts(now - 86_400, now, include_pending=False)
        names = [a.get("name", "?") for a in data.get("accounts", [])]
        print(f"Connection OK: {len(names)} account(s): {', '.join(names) or 'none yet'}")
        for err in data.get("errlist", []):
            print(f"  provider error {err.get('code')}: {err.get('msg')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

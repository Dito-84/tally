#!/usr/bin/env python3
"""Store a secret (e.g. the Claude API key for receipt reading) in SSM as a SecureString.

Input is hidden and never printed. Usage: make claude-key
"""

from __future__ import annotations

import argparse
import getpass
import sys

import boto3


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--param", default="/tally/anthropic/api-key")
    p.add_argument("--label", default="Claude API key (from console.anthropic.com)")
    p.add_argument("--profile", default=None)
    p.add_argument("--region", default="us-east-1")
    a = p.parse_args()
    session = boto3.Session(profile_name=a.profile, region_name=a.region)
    try:
        account = session.client("sts").get_caller_identity()["Account"]
    except Exception as exc:  # noqa: BLE001
        print(f"AWS check failed, nothing stored: {exc}", file=sys.stderr)
        return 1
    value = getpass.getpass(f"Paste {a.label} (input hidden): ").strip()
    if not value:
        print("Nothing entered.", file=sys.stderr)
        return 1
    session.client("ssm").put_parameter(Name=a.param, Value=value, Type="SecureString",
                                        KeyId="alias/aws/ssm", Overwrite=True, Description=a.label)
    print(f"Stored in SSM parameter {a.param} (account {account[-4:].rjust(12, '*')}, {a.region}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

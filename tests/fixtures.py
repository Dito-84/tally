"""Shared sample data: a SimpleFIN v2 /accounts response."""

from datetime import UTC, datetime

NOW = datetime(2026, 11, 30, 19, 0, tzinfo=UTC)  # 2:00 pm New York
NOW_TS = int(NOW.timestamp())
DAY = 86_400


def account_set(transactions=None, errlist=None, balance="232.62"):
    return {
        "errlist": errlist or [],
        "connections": [{"conn_id": "CON-1", "name": "Example Bank", "org_id": "ORG-1", "sfin_url": "https://x"}],
        "accounts": [
            {
                "id": "ACT-1",
                "name": "Checking",
                "conn_id": "CON-1",
                "currency": "USD",
                "balance": balance,
                "balance-date": NOW_TS,
                "transactions": transactions if transactions is not None else [
                    {"id": "T1", "posted": NOW_TS - 3600, "amount": "-17.38",
                     "description": "WAL-MART #1482 TAMPA FL"},
                    {"id": "T2", "posted": 0, "transacted_at": NOW_TS - 600, "amount": "-6.50",
                     "description": "STARBUCKS STORE 123", "pending": True},
                    {"id": "T3", "posted": NOW_TS - 2 * DAY, "amount": "1200.00",
                     "description": "PLEAT LAUNDRY PAYROLL"},
                ],
            }
        ],
    }

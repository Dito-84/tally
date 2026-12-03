"""Provider-neutral domain models and parsing of SimpleFIN account sets."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Account:
    account_id: str
    name: str
    org_name: str
    currency: str
    balance: Decimal
    available_balance: Decimal | None
    balance_date: int


@dataclass(frozen=True)
class Transaction:
    account_id: str
    txn_id: str
    posted_ts: int  # 0 for some pending transactions
    transacted_ts: int | None
    amount: Decimal  # negative = money out
    description: str
    pending: bool

    @property
    def has_provider_date(self) -> bool:
        return bool(self.posted_ts or self.transacted_ts)

    def effective_ts(self, fallback_ts: int) -> int:
        """Best timestamp for bucketing: posted, else transacted, else the fetch time."""
        return self.posted_ts or self.transacted_ts or fallback_ts

    def local_date(self, tz_name: str, fallback_ts: int) -> date:
        ts = self.effective_ts(fallback_ts)
        return datetime.fromtimestamp(ts, tz=UTC).astimezone(ZoneInfo(tz_name)).date()


@dataclass(frozen=True)
class ProviderError:
    code: str
    msg: str
    conn_id: str | None = None
    account_id: str | None = None

    @property
    def prefix(self) -> str:
        return self.code.split(".", 1)[0]

    @property
    def is_fatal(self) -> bool:
        """General errors (auth, API) fail the run; connection/account errors are partial."""
        return self.prefix == "gen"


# --- Merchant normalization -------------------------------------------------

_NOISE_PREFIXES = (
    "POS PURCHASE", "POS DEBIT", "POS", "DEBIT CARD PURCHASE", "DEBIT PURCHASE",
    "CHECKCARD", "CHECK CARD", "PURCHASE AUTHORIZED ON", "RECURRING PAYMENT",
    "SQ *", "SQ*", "TST*", "TST *", "PAYPAL *", "PP*", "SP *",
)
_STOPWORDS = {"THE", "INC", "LLC", "CO", "COM", "WWW", "STORE", "PURCHASE"}


def normalize_merchant(description: str) -> str:
    """Collapse a raw bank description to a stable merchant key.

    "WAL-MART #1482 TAMPA FL" -> "WAL MART"; "NETFLIX.COM 866-579-7172" -> "NETFLIX".
    Heuristic by design: first two meaningful tokens with no digits.
    """
    text = description.upper().strip()
    for prefix in _NOISE_PREFIXES:
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
            break
    kept: list[str] = []
    for token in re.split(r"[^\w&']+", text):  # \w keeps accented letters (CAFÉ)
        if not token or token in _STOPWORDS:
            continue
        if any(c.isdigit() for c in token):
            if kept:
                break  # store numbers/phones mark the end of the name; city/state follow
            continue
        kept.append(token)
        if len(kept) == 2:
            break
    return " ".join(kept) or "UNKNOWN"


# --- Parsing ------------------------------------------------------------------

def _dec(value) -> Decimal:
    return Decimal(str(value))


def parse_account_set(
    payload: dict,
) -> tuple[list[Account], list[Transaction], list[ProviderError]]:
    """Parse a SimpleFIN /accounts response (protocol v2, tolerant of v1)."""
    errors: list[ProviderError] = [
        ProviderError(
            code=str(e.get("code", "gen.")),
            msg=str(e.get("msg", "")),
            conn_id=e.get("conn_id"),
            account_id=e.get("account_id"),
        )
        for e in payload.get("errlist") or []
    ]
    # v1 servers send plain strings in the deprecated `errors` field.
    if not errors:
        errors = [ProviderError(code="gen.", msg=str(m)) for m in payload.get("errors") or []]

    conn_names = {
        c.get("conn_id"): c.get("name") or c.get("org_name") or ""
        for c in payload.get("connections") or []
    }

    accounts: list[Account] = []
    transactions: list[Transaction] = []
    for a in payload.get("accounts") or []:
        account_id = str(a["id"])
        org_name = conn_names.get(a.get("conn_id")) or (a.get("org") or {}).get("name", "")
        available = a.get("available-balance")
        accounts.append(
            Account(
                account_id=account_id,
                name=str(a.get("name", "")),
                org_name=org_name,
                currency=str(a.get("currency", "USD")),
                balance=_dec(a.get("balance", "0")),
                available_balance=_dec(available) if available is not None else None,
                balance_date=int(a.get("balance-date") or 0),
            )
        )
        for t in a.get("transactions") or []:
            transacted = t.get("transacted_at")
            transactions.append(
                Transaction(
                    account_id=account_id,
                    txn_id=str(t["id"]),
                    posted_ts=int(t.get("posted") or 0),
                    transacted_ts=int(transacted) if transacted else None,
                    amount=_dec(t["amount"]),
                    description=str(t.get("description") or t.get("payee") or ""),
                    pending=bool(t.get("pending", False)),
                )
            )
    return accounts, transactions, errors

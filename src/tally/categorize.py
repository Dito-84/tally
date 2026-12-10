"""Deterministic, ordered rule-based categorization.

User rules (stored in DynamoDB) are evaluated before the built-in defaults.
Matching is a case-insensitive substring match on the description with all
non-alphanumerics removed, so "WAL-MART", "WALMART" and "Wal Mart" all match "WALMART".
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

CATEGORIES = (
    "Groceries", "Dining", "Gas", "Transport", "Personal care", "Household",
    "Shopping", "Subscriptions", "Utilities", "Cash", "Income",
    "Transfers", "Debt payments", "Fees", "Other", "Uncategorized",
)

# Categories that are not spending (excluded from budget totals).
# Debt payments are shown (with "Debt paid" in the dashboard) but aren't spending: the purchases
# were counted, or happened, when they were made, and paying extra should never trip a budget.
NON_SPENDING = frozenset({"Transfers", "Income", "Debt payments"})


@dataclass(frozen=True)
class Rule:
    pattern: str
    category: str
    priority: int = 100  # lower runs first

    @property
    def key(self) -> str:
        return _compact(self.pattern)


def _compact(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", text.upper())


def _r(priority: int, category: str, *patterns: str) -> list[Rule]:
    return [Rule(p, category, priority) for p in patterns]


DEFAULT_RULES: tuple[Rule, ...] = tuple(
    # Specific before general: "UBER EATS" must win over "UBER".
    _r(10, "Dining", "UBER EATS", "UBEREATS", "DOORDASH", "GRUBHUB")
    # Card payments appear twice (debit in checking, credit on the card). Both are transfers,
    # or every card purchase would be counted as spending a second time.
    # Payments sent from the bank to a card or store card: debt payments.
    + _r(14, "Debt payments", "AMEX EPAYMENT", "MACYS AUTO PYMT", "CREDIT CARD PAYMENT", "CAPITAL ONE MOBILE PMT",
         "APPLECARD GSBANK PAYMENT", "CHASE CREDIT CRD", "EPAYMENT")
    # The same payment as the card itself reports it (a credit on the card): a transfer.
    + _r(15, "Transfers", "PAYMENT THANK YOU", "AUTOPAY", "AUTOMATIC PAYMENT", "CARD PAYMENT",
         "ONLINE PAYMENT", "PAYMENT - THANK YOU")
    + _r(20, "Transfers", "ZELLE", "VENMO", "CASH APP", "ONLINE TRANSFER", "TRANSFER TO", "TRANSFER FROM",
         # Moves between your own bank and brokerage accounts (savings sweeps), on either side
         "FID BKG SVC", "MONEYLINE", "ELECTRONIC FUNDS TRANSFER", "TRANSFERRED FROM", "TRANSFERRED TO")
    + _r(30, "Groceries", "PUBLIX", "ALDI", "WINN-DIXIE", "WHOLE FOODS", "TRADER JOE", "SPROUTS",
         "WAL-MART", "WALMART", "WM SUPERCENTER", "TARGET", "COSTCO", "SAMS CLUB")
    + _r(40, "Gas", "SHELL OIL", "EXXON", "CHEVRON", "RACETRAC", "SUNOCO", "MARATHON", "CIRCLE K")
    + _r(45, "Dining", "WAWA", "MCDONALD", "STARBUCKS", "CHICK-FIL-A", "DUNKIN", "TACO BELL",
         "WENDY", "BURGER KING", "CHIPOTLE", "PANERA", "SUBWAY")
    + _r(50, "Transport", "UBER", "LYFT", "SUNPASS", "PARKING")
    + _r(60, "Subscriptions", "NETFLIX", "SPOTIFY", "HULU", "DISNEY PLUS", "DISNEYPLUS", "YOUTUBE",
         "APPLE.COM/BILL", "GOOGLE ONE", "AMAZON PRIME", "OPENAI", "ANTHROPIC", "CLAUDE.AI",
         "AMAZON WEB SERVICES", "AWS EMEA", "GITHUB")
    + _r(70, "Utilities", "TECO", "DUKE ENERGY", "SPECTRUM", "FRONTIER", "T-MOBILE", "VERIZON",
         "AT&T", "CITY OF TAMPA")
    + _r(80, "Personal care", "CVS", "WALGREENS", "GREAT CLIPS", "ULTA")
    + _r(90, "Shopping", "AMAZON", "AMZN", "BEST BUY", "HOME DEPOT", "LOWES")
    # Cash counts as spending when it's withdrawn: Tally can't see what it buys, and leaving it out
    # would make spending look lower than it is. Fees first, so an "ATM FEE" isn't counted as cash.
    + _r(85, "Fees", "ATM FEE", "ATM SURCHARGE")
    + _r(90, "Cash", "ATM WITHDRAWAL", "ATM W/D", "ATM CASH", "CASH WITHDRAWAL", "ATM WD")
    + _r(95, "Fees", "OVERDRAFT", "SERVICE FEE", "INTEREST CHARGE")
)


def categorize(description: str, amount: Decimal, user_rules: list[Rule] | tuple[Rule, ...] = ()) -> tuple[str, str]:
    """Return (category, source) where source is "rule" or "default"."""
    hay = _compact(description)
    ordered = sorted(user_rules, key=lambda r: r.priority) + sorted(DEFAULT_RULES, key=lambda r: r.priority)
    for rule in ordered:
        if rule.key and rule.key in hay:
            return rule.category, "rule"
    if amount > 0:
        return "Income", "default"
    return "Uncategorized", "default"

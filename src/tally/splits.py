"""Splitting one bank charge into category lines (e.g. a store run that's part groceries,
part household). Pure functions: no AWS calls here.

A split is stored on the transaction itself as `split` (a list of lines) plus `split_total`
(the charge it was made for). Everything that totals money calls `expand_splits()` first, so
the lines are counted instead of the parent charge.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from .models import normalize_merchant

CENT = Decimal("0.01")
SPLIT_CATEGORY = "Split"          # shown on the parent transaction; never counted itself
AUTO_ADJUST_LIMIT = Decimal("0.05")  # receipt vs charge differences up to this are absorbed


def money(value: Any) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class SplitLine:
    category: str
    amount: Decimal  # same sign as the charge: negative for money out
    note: str = ""

    def as_item(self) -> dict[str, Any]:
        return {"category": self.category, "amount": self.amount, "note": self.note}


class SplitError(ValueError):
    """A split that can't be saved (lines don't add up, too few lines, ...)."""


def validate_split(charge: Decimal, lines: list[SplitLine], categories: Iterable[str]) -> list[SplitLine]:
    """Return the lines rounded to cents, or raise SplitError with a message for the user."""
    charge = money(charge)
    allowed = set(categories)
    if len(lines) < 2:
        raise SplitError("A split needs at least two lines.")
    clean = []
    for ln in lines:
        amt = money(ln.amount)
        if amt == 0:
            raise SplitError("Remove lines with a $0.00 amount.")
        if (amt < 0) != (charge < 0):
            raise SplitError("Every line must have the same sign as the charge.")
        if ln.category not in allowed or ln.category == SPLIT_CATEGORY:
            raise SplitError(f'"{ln.category}" is not a category.')
        clean.append(SplitLine(ln.category, amt, (ln.note or "").strip()[:120]))
    total = sum((ln.amount for ln in clean), Decimal(0))
    if total != charge:
        raise SplitError(f"Lines add up to ${abs(total):,.2f}, but the charge is ${abs(charge):,.2f} "
                         f"(${abs(charge - total):,.2f} {'left' if abs(total) < abs(charge) else 'over'}).")
    return clean


def expand_splits(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Replace each split transaction with one pseudo-transaction per line.

    Idempotent: expanded lines carry no `split` key, so expanding twice changes nothing.
    """
    out: list[dict[str, Any]] = []
    for item in items:
        lines = item.get("split")
        if not lines:
            out.append(item)
            continue
        for n, ln in enumerate(lines):
            out.append({**{k: v for k, v in item.items() if k not in ("split", "split_total")},
                        "category": ln["category"], "amount": Decimal(str(ln["amount"])),
                        "split_note": ln.get("note", ""), "split_line": n})
    return out


def split_categories(item: dict[str, Any]) -> list[str]:
    return [ln["category"] for ln in item.get("split") or []]


# ---------------------------------------------------------------- receipts

@dataclass(frozen=True)
class ReceiptItem:
    name: str
    amount: Decimal          # positive price as printed (discounts negative)
    category: str
    taxable: bool | None = None  # None = receipt doesn't say


def allocate_tax(items: list[ReceiptItem], tax: Decimal) -> list[Decimal]:
    """Spread the tax over the items (taxable ones if the receipt marks them), to the cent.

    Largest-remainder rounding: the per-item shares always add up to exactly `tax`.
    """
    tax = money(tax)
    if not items:
        return []
    marked = any(i.taxable is not None for i in items)
    base = [i.amount if (i.taxable if marked else True) and i.amount > 0 else Decimal(0) for i in items]
    total_base = sum(base, Decimal(0))
    if tax == 0 or total_base == 0:
        return [Decimal(0)] * len(items)
    raw = [tax * b / total_base for b in base]
    shares = [r.quantize(CENT, rounding="ROUND_DOWN") for r in raw]
    left = int((tax - sum(shares, Decimal(0))) / CENT)
    order = sorted(range(len(items)), key=lambda k: raw[k] - shares[k], reverse=True)
    for k in order[:left]:
        shares[k] += CENT
    return shares


class ReceiptMismatch(SplitError):
    def __init__(self, difference: Decimal):
        super().__init__(f"The receipt total is off from the charge by ${abs(difference):,.2f}. "
                         "Check the items, or pick a different transaction.")
        self.difference = difference


def lines_from_receipt(items: list[ReceiptItem], tax: Decimal, charge: Decimal) -> list[SplitLine]:
    """Turn receipt items into one split line per category, matching the bank charge exactly.

    Tax is spread over the items first. A difference of up to 5 cents (rounding, a bag fee)
    goes to the largest line; anything bigger raises ReceiptMismatch.
    """
    charge = money(charge)
    sign = -1 if charge < 0 else 1
    shares = allocate_tax(items, tax)
    per_cat: dict[str, Decimal] = {}
    notes: dict[str, list[str]] = {}
    for item, share in zip(items, shares, strict=True):
        per_cat[item.category] = per_cat.get(item.category, Decimal(0)) + money(item.amount) + share
        notes.setdefault(item.category, []).append(item.name)
    lines = [SplitLine(c, sign * v, ", ".join(notes[c])[:120]) for c, v in per_cat.items() if v != 0]
    diff = charge - sum((ln.amount for ln in lines), Decimal(0))
    if diff and abs(diff) <= AUTO_ADJUST_LIMIT and lines:
        big = max(range(len(lines)), key=lambda k: abs(lines[k].amount))
        lines[big] = SplitLine(lines[big].category, lines[big].amount + diff, lines[big].note)
    elif diff:
        raise ReceiptMismatch(diff)
    return sorted(lines, key=lambda ln: abs(ln.amount), reverse=True)


def match_transactions(items: Iterable[dict[str, Any]], total: Decimal, when: date | None,
                       merchant: str, days: int = 3, tolerance: Decimal = AUTO_ADJUST_LIMIT) -> list[dict]:
    """Charges that could be this receipt, best first: same total (within 5 cents), within
    `days` of the receipt date, preferring a matching merchant name."""
    total = money(total)
    want = _squash(normalize_merchant(merchant)) if merchant else ""
    scored = []
    for t in items:
        amount = money(t["amount"])
        if amount >= 0 or abs(abs(amount) - total) > tolerance:
            continue
        gap = 0
        if when is not None:
            gap = abs((date.fromisoformat(t["local_date"]) - when).days)
            if gap > days:
                continue
        have = _squash(str(t.get("merchant", "")))
        same_store = bool(want and have and (want in have or have in want))  # "WALMART" ~ "WAL MART"
        scored.append((not same_store, abs(abs(amount) - total), gap, t))
    return [t for *_, t in sorted(scored, key=lambda s: s[:3])]


def _squash(text: str) -> str:
    return "".join(ch for ch in text.upper() if ch.isalnum())

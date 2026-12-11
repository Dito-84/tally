"""DynamoDB single-table access. See docs/architecture.md §4 for the data model."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from boto3.dynamodb.conditions import Attr, Key

from .bills import VARIES, Bill, PlanSettings
from .categorize import Rule
from .debts import Debt
from .models import Account, Transaction
from .recurring import RecurringCharge
from .splits import SPLIT_CATEGORY, SplitLine


@dataclass(frozen=True)
class SyncState:
    last_success_ts: int | None


UPSERT_NEW, UPSERT_POSTED, UPSERT_UPDATED = "new", "posted", "updated"


def month_key(day: date) -> str:
    return f"MONTH#{day:%Y-%m}"


class Repository:
    def __init__(self, table: Any):
        self._t = table

    # --- helpers -------------------------------------------------------------
    def _query_all(self, **kwargs) -> Iterator[dict]:
        while True:
            page = self._t.query(**kwargs)
            yield from page.get("Items", [])
            if "LastEvaluatedKey" not in page:
                return
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    # --- sync state ----------------------------------------------------------
    def get_sync_state(self) -> SyncState:
        item = self._t.get_item(Key={"PK": "SYNC", "SK": "STATE"}).get("Item")
        ts = item.get("last_success_ts") if item else None
        return SyncState(last_success_ts=int(ts) if ts is not None else None)

    def put_sync_state(self, last_success_ts: int, summary: dict) -> None:
        self._t.put_item(
            Item={"PK": "SYNC", "SK": "STATE", "last_success_ts": last_success_ts, "last_summary": summary}
        )

    # --- accounts ------------------------------------------------------------
    def upsert_account(self, a: Account) -> None:
        item = {
            "PK": "ACCOUNTS", "SK": f"ACCT#{a.account_id}", "type": "account",
            "account_id": a.account_id, "name": a.name, "org_name": a.org_name,
            "currency": a.currency, "balance": a.balance, "balance_date": a.balance_date,
        }
        if a.available_balance is not None:
            item["available_balance"] = a.available_balance
        self._t.put_item(Item=item)

    def list_accounts(self) -> list[dict]:
        return list(self._query_all(KeyConditionExpression=Key("PK").eq("ACCOUNTS")))

    # --- transactions --------------------------------------------------------
    def upsert_transaction(
        self, t: Transaction, local_day: date, merchant: str, category: str, category_source: str
    ) -> str:
        """Idempotent upsert. Returns UPSERT_NEW, UPSERT_POSTED (was pending, now posted)
        or UPSERT_UPDATED.

        Provider-owned fields are always refreshed (a pending charge can change amount or
        date when it posts). Category fields are set only if absent, so manual edits stick.
        A pending item with no provider timestamp keeps the date it was first seen, so it
        doesn't drift forward one day per sync.
        """
        dated = {
            "local_date": local_day.isoformat(),
            "GSI1PK": month_key(local_day),
            "GSI1SK": f"{local_day.isoformat()}#{t.account_id}#{t.txn_id}",
            "GSI2SK": local_day.isoformat(),
        }
        always = {
            "type": "txn", "account_id": t.account_id, "txn_id": t.txn_id,
            "posted_ts": t.posted_ts, "amount": t.amount,
            "description": t.description, "merchant": merchant, "pending": t.pending,
            "GSI2PK": f"MERCH#{merchant}",
        }
        only_if_absent = {"category": category, "category_source": category_source}
        if t.has_provider_date:
            always.update(dated)
        else:
            only_if_absent.update(dated)
        # Placeholders for every attribute name, so DynamoDB reserved words never bite.
        names: dict[str, str] = {}
        values: dict[str, Any] = {}
        clauses: list[str] = []
        for i, (attr, val) in enumerate({**always, **only_if_absent}.items()):
            names[f"#a{i}"], values[f":v{i}"] = attr, val
            if attr in only_if_absent:
                clauses.append(f"#a{i} = if_not_exists(#a{i}, :v{i})")
            else:
                clauses.append(f"#a{i} = :v{i}")
        resp = self._t.update_item(
            Key={"PK": f"ACCT#{t.account_id}", "SK": f"TXN#{t.txn_id}"},
            UpdateExpression="SET " + ", ".join(clauses),
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
            ReturnValues="ALL_OLD",  # empty when the item is new
        )
        old = resp.get("Attributes")
        if not old:
            return UPSERT_NEW
        if old.get("split") and Decimal(str(old.get("split_total", old.get("amount")))) != t.amount:
            # The charge changed after it was split (a tip, a gas hold settling): keep the lines
            # but flag them, so totals don't silently use numbers that no longer add up.
            self._t.update_item(
                Key={"PK": f"ACCT#{t.account_id}", "SK": f"TXN#{t.txn_id}"},
                UpdateExpression="SET #r = :t", ExpressionAttributeNames={"#r": "split_review"},
                ExpressionAttributeValues={":t": True},
            )
        if old.get("pending") and not t.pending:
            return UPSERT_POSTED
        return UPSERT_UPDATED

    def list_pending_ids(self, account_id: str) -> set[str]:
        items = self._query_all(
            KeyConditionExpression=Key("PK").eq(f"ACCT#{account_id}") & Key("SK").begins_with("TXN#"),
            FilterExpression=Attr("pending").eq(True),
            ProjectionExpression="#id",
            ExpressionAttributeNames={"#id": "txn_id"},
        )
        return {i["txn_id"] for i in items}

    def delete_transaction(self, account_id: str, txn_id: str) -> None:
        self._t.delete_item(Key={"PK": f"ACCT#{account_id}", "SK": f"TXN#{txn_id}"})

    def query_month(self, month: str) -> list[dict]:
        """month is 'YYYY-MM'."""
        return list(
            self._query_all(IndexName="GSI1", KeyConditionExpression=Key("GSI1PK").eq(f"MONTH#{month}"))
        )

    def set_split(self, account_id: str, txn_id: str, lines: list[SplitLine], charge: Decimal) -> None:
        """Save a validated split. The parent shows as "Split"; totals use the lines."""
        self._t.update_item(
            Key={"PK": f"ACCT#{account_id}", "SK": f"TXN#{txn_id}"},
            UpdateExpression="SET #s = :lines, #st = :charge, #c = :cat, #cs = :src REMOVE #r",
            ConditionExpression="attribute_exists(PK) AND #a = :charge",
            ExpressionAttributeNames={"#s": "split", "#st": "split_total", "#c": "category",
                                      "#cs": "category_source", "#r": "split_review", "#a": "amount"},
            ExpressionAttributeValues={":lines": [ln.as_item() for ln in lines], ":charge": charge,
                                       ":cat": SPLIT_CATEGORY, ":src": "manual"},
        )

    def clear_split(self, account_id: str, txn_id: str, category: str) -> None:
        """Undo a split and give the whole charge one category again (a manual edit)."""
        self._t.update_item(
            Key={"PK": f"ACCT#{account_id}", "SK": f"TXN#{txn_id}"},
            UpdateExpression="SET #c = :cat, #cs = :src REMOVE #s, #st, #r",
            ConditionExpression=Attr("PK").exists(),
            ExpressionAttributeNames={"#c": "category", "#cs": "category_source", "#s": "split",
                                      "#st": "split_total", "#r": "split_review"},
            ExpressionAttributeValues={":cat": category, ":src": "manual"},
        )

    def set_category(self, account_id: str, txn_id: str, category: str) -> None:
        self._t.update_item(
            Key={"PK": f"ACCT#{account_id}", "SK": f"TXN#{txn_id}"},
            UpdateExpression="SET #c = :c, #s = :s",
            ConditionExpression=Attr("PK").exists(),
            ExpressionAttributeNames={"#c": "category", "#s": "category_source"},
            ExpressionAttributeValues={":c": category, ":s": "manual"},
        )

    def apply_rules_to_history(self, months: list[str], rules: list[Rule]) -> int:
        """Re-categorize past transactions with the current rules (user + defaults).

        Never touches manual edits. Returns how many transactions changed category.
        """
        from .categorize import categorize  # local import: avoids a cycle at module load

        changed = 0
        for month in months:
            for item in self.query_month(month):
                if item.get("category_source") == "manual":
                    continue
                category, source = categorize(item.get("description", ""), to_decimal(item["amount"]), rules)
                if category != item.get("category"):
                    self._t.update_item(
                        Key={"PK": f"ACCT#{item['account_id']}", "SK": f"TXN#{item['txn_id']}"},
                        UpdateExpression="SET #c = :c, #s = :s",
                        ConditionExpression="attribute_exists(PK) AND #s <> :manual",
                        ExpressionAttributeNames={"#c": "category", "#s": "category_source"},
                        ExpressionAttributeValues={":c": category, ":s": source, ":manual": "manual"},
                    )
                    changed += 1
        return changed

    # --- alert de-duplication -------------------------------------------------
    def alert_sent(self, kind: str, period: str) -> bool:
        return "Item" in self._t.get_item(Key={"PK": "ALERT", "SK": f"{kind}#{period}"})

    def mark_alert_sent(self, kind: str, period: str) -> None:
        """Called only after the email is published, so a failed send is retried next run."""
        self._t.put_item(Item={"PK": "ALERT", "SK": f"{kind}#{period}"})

    def alert_values(self, kind: str) -> dict[str, str]:
        """{key: value} for every marker of one kind, e.g. low-balance#<account_id> -> "16.05"."""
        items = self._query_all(KeyConditionExpression=Key("PK").eq("ALERT") & Key("SK").begins_with(f"{kind}#"))
        return {i["SK"].split("#", 1)[1]: i.get("value", "") for i in items}

    def set_alert_value(self, kind: str, key: str, value: str) -> None:
        self._t.put_item(Item={"PK": "ALERT", "SK": f"{kind}#{key}", "value": value})

    def clear_alert(self, kind: str, key: str) -> None:
        self._t.delete_item(Key={"PK": "ALERT", "SK": f"{kind}#{key}"})

    # --- budgets -------------------------------------------------------------
    def list_budgets(self) -> dict[str, Decimal]:
        """{category or budgets.OVERALL: monthly limit in dollars}."""
        items = self._query_all(KeyConditionExpression=Key("PK").eq("BUDGETS"))
        return {i["key"]: to_decimal(i["amount"]) for i in items}

    def put_budget(self, key: str, amount: Decimal) -> None:
        if amount <= 0:
            raise ValueError("budget must be greater than zero")
        self._t.put_item(Item={"PK": "BUDGETS", "SK": f"BUDGET#{key}", "key": key, "amount": amount})

    def delete_budget(self, key: str) -> None:
        self._t.delete_item(Key={"PK": "BUDGETS", "SK": f"BUDGET#{key}"})

    # --- bills and the weekly plan ---------------------------------------------
    def list_bills(self) -> list[Bill]:
        out = []
        for i in self._query_all(KeyConditionExpression=Key("PK").eq("BILLS")):
            out.append(Bill(
                name=i["name"], amount=to_decimal(i["amount"]), every_months=int(i.get("every_months", 1)),
                due_day=int(i["due_day"]) if i.get("due_day") is not None else None,
                due_date=date.fromisoformat(i["due_date"]) if i.get("due_date") else None,
                match=i.get("match", ""), active=bool(i.get("active", True)),
            ))
        return sorted(out, key=lambda b: b.name.lower())

    def put_bill(self, bill: Bill) -> None:
        if bill.amount <= 0:
            raise ValueError("a bill's amount must be greater than zero")
        if bill.is_once and bill.due_date is None:
            raise ValueError("a one-off bill needs a date")
        if bill.due_day is not None and not 1 <= bill.due_day <= 31:
            raise ValueError("due day must be 1-31")
        item = {"PK": "BILLS", "SK": f"BILL#{bill.key}", "name": bill.name, "amount": bill.amount,
                "every_months": bill.every_months, "match": bill.match, "active": bill.active}
        if bill.due_day is not None:
            item["due_day"] = bill.due_day
        if bill.due_date is not None:
            item["due_date"] = bill.due_date.isoformat()
        self._t.put_item(Item=item)

    def delete_bill(self, key: str) -> None:
        self._t.delete_item(Key={"PK": "BILLS", "SK": f"BILL#{key}"})

    def get_plan_settings(self) -> PlanSettings:
        i = self._t.get_item(Key={"PK": "PLAN", "SK": "SETTINGS"}).get("Item") or {}
        return PlanSettings(
            weekly_income=to_decimal(i.get("weekly_income", 0)), payday=int(i.get("payday", 4)),
            weekly_cap=to_decimal(i.get("weekly_cap", 0)), buffer=to_decimal(i.get("buffer", 0)),
            account_id=i.get("account_id"), savings_goal=to_decimal(i.get("savings_goal", 0)),
            savings_account_id=i.get("savings_account_id"),
        )

    def put_plan_settings(self, s: PlanSettings) -> None:
        if not (0 <= s.payday <= 6 or s.payday == VARIES):
            raise ValueError("payday must be 0 (Monday) to 6 (Sunday), or VARIES")
        item = {"PK": "PLAN", "SK": "SETTINGS", "weekly_income": s.weekly_income, "payday": s.payday,
                "weekly_cap": s.weekly_cap, "buffer": s.buffer, "savings_goal": s.savings_goal}
        if s.account_id:
            item["account_id"] = s.account_id
        if s.savings_account_id:
            item["savings_account_id"] = s.savings_account_id
        self._t.put_item(Item=item)

    # --- debts -----------------------------------------------------------------
    def list_debts(self) -> list[Debt]:
        out = []
        for i in self._query_all(KeyConditionExpression=Key("PK").eq("DEBTS")):
            out.append(Debt(
                name=i["name"], apr=to_decimal(i["apr"]), payment=to_decimal(i["payment"]),
                balance=to_decimal(i["balance"]) if i.get("balance") is not None else None,
                balance_date=date.fromisoformat(i["balance_date"]) if i.get("balance_date") else None,
                account_id=i.get("account_id"), match=i.get("match", ""),
            ))
        return sorted(out, key=lambda d: d.name.lower())

    def put_debt(self, d: Debt) -> None:
        if d.apr < 0 or d.payment <= 0:
            raise ValueError("APR can't be negative and the monthly payment must be above $0")
        if d.balance is None and not d.account_id:
            raise ValueError("a debt needs a statement balance or a connected account")
        item = {"PK": "DEBTS", "SK": f"DEBT#{d.key}", "name": d.name, "apr": d.apr, "payment": d.payment,
                "match": d.match}
        if d.balance is not None:
            item["balance"] = d.balance
        if d.balance_date:
            item["balance_date"] = d.balance_date.isoformat()
        if d.account_id:
            item["account_id"] = d.account_id
        self._t.put_item(Item=item)

    def delete_debt(self, key: str) -> None:
        self._t.delete_item(Key={"PK": "DEBTS", "SK": f"DEBT#{key}"})

    # --- custom categories ----------------------------------------------------
    def list_custom_categories(self) -> list[str]:
        """The user's own categories (private: stored in DynamoDB, never in the public code)."""
        items = self._query_all(KeyConditionExpression=Key("PK").eq("CATEGORIES"))
        return sorted((i["name"] for i in items), key=str.casefold)

    def put_custom_category(self, name: str) -> None:
        self._t.put_item(Item={"PK": "CATEGORIES", "SK": f"CAT#{name.casefold()}", "name": name})

    def delete_custom_category(self, name: str) -> None:
        """Removes the option only; transactions already in it keep their label."""
        self._t.delete_item(Key={"PK": "CATEGORIES", "SK": f"CAT#{name.casefold()}"})

    def rename_category(self, old: str, new: str, months: list[str]) -> dict[str, int]:
        """Move every use of a category name to a new one: transactions (manual edits too, the
        label is all that changes), budgets and user rules. Safe to run more than once."""
        counts = {"transactions": 0, "budgets": 0, "rules": 0}
        for month in months:
            for item in self.query_month(month):
                lines = item.get("split") or []
                if any(ln.get("category") == old for ln in lines):
                    moved = [{**ln, "category": new if ln.get("category") == old else ln["category"]}
                             for ln in lines]
                    self._t.update_item(
                        Key={"PK": f"ACCT#{item['account_id']}", "SK": f"TXN#{item['txn_id']}"},
                        UpdateExpression="SET #s = :lines", ExpressionAttributeNames={"#s": "split"},
                        ExpressionAttributeValues={":lines": moved},
                    )
                    counts["transactions"] += 1
                if item.get("category") == old:
                    self._t.update_item(
                        Key={"PK": f"ACCT#{item['account_id']}", "SK": f"TXN#{item['txn_id']}"},
                        UpdateExpression="SET #c = :new",
                        ConditionExpression="#c = :old",
                        ExpressionAttributeNames={"#c": "category"},
                        ExpressionAttributeValues={":new": new, ":old": old},
                    )
                    counts["transactions"] += 1
        budgets = self.list_budgets()
        if old in budgets:
            if new not in budgets:
                self.put_budget(new, budgets[old])
            self.delete_budget(old)
            counts["budgets"] += 1
        for rule in self.list_user_rules():
            if rule.category == old:
                self.put_user_rule(Rule(rule.pattern, new, rule.priority))
                counts["rules"] += 1
        return counts

    # --- rules ---------------------------------------------------------------
    def list_user_rules(self) -> list[Rule]:
        items = self._query_all(KeyConditionExpression=Key("PK").eq("RULES"))
        return [Rule(i["pattern"], i["category"], int(i.get("priority", 100))) for i in items]

    def put_user_rule(self, rule: Rule) -> None:
        self._t.put_item(
            Item={
                "PK": "RULES", "SK": f"RULE#{rule.priority:04d}#{rule.key}",
                "pattern": rule.pattern, "category": rule.category, "priority": rule.priority,
            }
        )

    # --- recurring -----------------------------------------------------------
    def list_recurring(self) -> dict[str, dict]:
        items = self._query_all(KeyConditionExpression=Key("PK").eq("RECUR"))
        return {i["merchant"]: i for i in items}

    def replace_recurring(self, charges: list[RecurringCharge]) -> None:
        existing = self.list_recurring()
        keep = {c.merchant for c in charges}
        with self._t.batch_writer() as batch:
            for merchant in existing.keys() - keep:
                batch.delete_item(Key={"PK": "RECUR", "SK": f"MERCH#{merchant}"})
            for c in charges:
                batch.put_item(
                    Item={
                        "PK": "RECUR", "SK": f"MERCH#{c.merchant}", "merchant": c.merchant,
                        "cadence": c.cadence, "typical_amount": c.typical_amount,
                        "occurrences": c.occurrences, "last_date": c.last_date.isoformat(),
                        "next_expected": c.next_expected.isoformat(),
                        "first_detected": existing.get(c.merchant, {}).get(
                            "first_detected", date.today().isoformat()
                        ),
                    }
                )


def to_decimal(value: Any) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))

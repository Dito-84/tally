# Tally — Architecture Review & Decision Record

**Status:** Accepted for v1 · **Date:** 2026-11-30 · **Owner:** Rolando Rodriguez

Tally is a personal, single-user replacement for the tracking side of Rocket Money: it pulls
bank transactions daily, categorizes them, detects recurring charges, and sends alerts. This
document is the architecture review the scaffold is built from. Each decision lists the
options considered and why the chosen one wins for *this* workload.

---

## 1. Requirements

### Functional (v1)
| # | Requirement |
|---|---|
| F1 | Sync transactions and balances from all linked bank/card accounts once a day, unattended |
| F2 | Store every transaction exactly once, even across re-runs and pending → posted transitions |
| F3 | Auto-categorize with rules; manual corrections are never overwritten by later syncs |
| F4 | Detect recurring charges (subscriptions, bills) and flag *new* ones |
| F5 | Alert on: sync failure, large transactions, budgets at 80% and over (overall and per category), low balance (when a cash account drops under the threshold, then only when its balance changes), new recurring charges |
| F6 | Show month-to-date spend by category, transactions, balances, and recurring charges |
| F7 | Track bills and their due dates, and plan each week: what's safe to spend while every bill stays covered (Sunday email, dashboard, `make week`) |

### Out of scope (v1)
Bill negotiation and subscription cancellation (Rocket Money does these with people and partner
deals, not code), multi-user, moving money, investment tracking, and business accounts or
business expenses. Tally covers personal accounts only (decided 2026-12-03; see ADR-10).

### Non-functional
| Attribute | Target |
|---|---|
| Cost | < $5/month all-in, including the bank-data provider |
| Security | Read-only bank access; no internet-facing endpoint exposing financial data; least-privilege IAM; encryption at rest and in transit |
| Reliability | A missed sync is detected within ~25 hours; any run can be replayed from raw data |
| Data freshness | Daily (bank-data provider refreshes once every 24 h) |
| Operability | Zero servers to patch; one-command deploy; alarms go to email |
| Data scale | ~100–300 transactions/month, a handful of accounts — tiny |

---

## 2. Architecture

```mermaid
flowchart LR
    subgraph AWS["AWS account (us-east-1)"]
        SCH["EventBridge Scheduler<br/>09:17 + 15:17 catch-up, America/New_York"] -->|async invoke| ING["Lambda: ingest<br/>Python 3.12 · arm64"]
        SSM[("SSM Parameter Store<br/>SecureString: SimpleFIN access URL")] -.read.-> ING
        ING -->|1 raw JSON per run| S3[("S3 raw bucket<br/>bronze, versioned")]
        ING -->|idempotent upserts| DDB[("DynamoDB single table<br/>on-demand · PITR")]
        ING -->|digest| SNS["SNS topic"] --> EMAIL["Email"]
        ING -->|EMF metrics| CW["CloudWatch<br/>alarms: errors, heartbeat"]
        CW --> SNS
        ING -.on failure.-> DLQ[("SQS failure queue")]
    end
    SF["SimpleFIN Bridge<br/>(read-only, HTTPS Basic auth)"] <-->|GET /accounts| ING
    DASH["Streamlit dashboard<br/>runs locally on the Mac"] -->|IAM user, scoped| DDB
```

**Flow, per run:** read the window start from the sync state → fetch accounts and transactions
from SimpleFIN → land the untouched response in S3 → parse → upsert accounts and transactions
→ reconcile stale pending transactions → recompute recurring charges → publish an alert
digest only if there is something to say → advance the sync state → emit metrics.

---

## 3. Decisions

### ADR-01 · Bank data provider: SimpleFIN Bridge
| Option | Verdict |
|---|---|
| **SimpleFIN Bridge** ($15/yr, ≤25 institutions) | ✅ **Chosen.** Built for personal use; read-only by design; the "API" is one authenticated GET; no business onboarding |
| Plaid Trial (free, 10 Items) | Better résumé keyword, but the 10-Item cap never resets (removing Items doesn't free slots), so re-linking during development burns capacity permanently. Requires accepting Plaid's MSA |
| Email alerts via Gmail | Free but brittle (HTML parsing per bank) and lossy (alerts often skip small or pending charges) |
| Screen scraping | Breaks on MFA, violates most bank ToS |

**Consequence:** data refreshes once per 24 h, so a daily schedule is the natural cadence.
The client sits behind a narrow interface (`get_accounts(start, end)`), so a Plaid adapter can
be added later without touching storage or categorization.

### ADR-02 · Compute: AWS Lambda (Python 3.12, arm64)
| Option | Verdict |
|---|---|
| **Lambda** | ✅ One ~10 s run per day fits in the always-free tier; no patching; arm64 is ~20% cheaper per GB-second |
| ECS Fargate scheduled task | Works, but adds a container image, VPC/networking, and ~$0 → cents with no benefit at this scale |
| EC2 / Lightsail cron | A server to patch and pay for 24/7 to do 10 seconds of work |

No VPC: the function only calls public HTTPS endpoints and AWS APIs. A VPC would force a NAT
gateway (~$32/month) just to reach SimpleFIN, which is the single most common cost mistake in
designs like this.

### ADR-03 · Storage: DynamoDB single table + S3 raw landing zone
| Option | Verdict |
|---|---|
| **DynamoDB (on-demand)** for serving data | ✅ Access patterns are few and known; pennies per month; conditional and atomic updates give idempotency for free |
| Aurora Serverless v2 / RDS | Relational queries are nice, but a minimum capacity costs ~$40+/month — 10× the budget |
| S3 + Athena only | Great for analytics, poor for small transactional updates such as manual category edits |
| **S3 raw zone** (bronze) | ✅ Every provider response is stored untouched. If parsing or categorization logic changes, history can be rebuilt (replayed) from raw, and you never need to re-fetch from the bank |

This is a small medallion layout: **bronze** = raw JSON in S3, **silver** = normalized,
deduplicated items in DynamoDB. A **gold** layer (Athena over S3 exports for year-over-year
analysis) is a roadmap item, not v1.

### ADR-04 · Scheduling: EventBridge Scheduler
Chosen over EventBridge rules because Scheduler supports **time zones natively**
(`America/New_York`, so the run time stays put across DST) and built-in retry policies. Lambda's
async retry is capped at 1, and failed events go to an SQS failure queue so a bad day is
visible and replayable.

**Amended 2026-12-12: run at 09:17, with a 15:17 catch-up.** The original 07:00 run timed
out reading from SimpleFIN Bridge on Dec 4 and Dec 12, on every attempt, while runs later in
the day finished in seconds. So:
- The daily run moved to **09:17**: later in the morning and off the top of the hour, when
  scheduled jobs everywhere pile up.
- A **15:17 catch-up** schedule sends `{"catch_up": true}`. The handler checks the last
  successful sync and does nothing if it was today (local date), so a good morning costs no
  extra SimpleFIN request and no duplicate emails.
- Per-attempt timeout raised from 45 s to **120 s**, Lambda timeout from 120 s to **300 s**
  (worst case 2 × 120 s + 5 s = 245 s). Cost stays negligible at 256 MB.
- Worst case is 8 SimpleFIN requests a day (2 runs × 2 attempts × 2 with the async retry),
  well under the roughly 24 a day Bridge says it expects.
The heartbeat alarm (no success in 24 h) is unchanged and still covers both schedules.

### ADR-05 · Secrets: SSM Parameter Store SecureString
| Option | Verdict |
|---|---|
| **SSM SecureString** (AWS-managed `aws/ssm` key) | ✅ Free (standard tier); KMS-encrypted; IAM-scoped to one parameter |
| Secrets Manager | $0.40/month per secret; its main feature, automatic rotation, doesn't apply — SimpleFIN credentials are rotated by issuing a new token |
| Lambda environment variable | Visible to anyone with `lambda:GetFunctionConfiguration`; never acceptable for bank credentials |

The access URL *is* the credential (Basic auth is embedded in it). The claim script writes it
straight into SSM without ever printing it, and the setup token is read with `getpass` so it
never lands in shell history.

### ADR-06 · No internet-facing API in v1
The dashboard is a **local Streamlit app** that talks to DynamoDB with a scoped IAM user. That
removes the largest attack surface — a public endpoint serving bank data — until there is a
real need for remote access.

**Phase 2** (remote/mobile access): S3 + CloudFront static site, Cognito user pool with MFA,
API Gateway HTTP API with a JWT authorizer, read-mostly Lambda. That design is deferred,
not rejected.

### ADR-07 · Infrastructure as code: AWS SAM
| Option | Verdict |
|---|---|
| **SAM** | ✅ Declarative, Lambda-first, `sam local invoke` for testing, `ScheduleV2` and policy templates cut boilerplate. Template stays readable on one screen |
| CDK (Python) | Stronger for large multi-stack systems; adds a Node.js toolchain and a synthesis step without paying off at one stack |
| Terraform | Excellent multi-cloud; unnecessary here, and SAM maps more directly to SAA exam material |

### ADR-08 · Encryption
- **DynamoDB:** SSE with the AWS-managed KMS key (`aws/dynamodb`), so every key use is
  logged in CloudTrail. PITR on, deletion protection on.
- **S3:** SSE-KMS with the AWS-managed key (`aws/s3`) and S3 Bucket Keys (negligible KMS
  cost); public access fully blocked; bucket policy **denies non-TLS requests**; versioning
  on; `DeletionPolicy: Retain`.
- **In transit:** HTTPS only; the SimpleFIN client refuses non-HTTPS access URLs.
- **Why not a customer-managed KMS key (CMK)?** $1/month plus key-policy management, for one
  user who is also the only administrator. Upgrade if the app ever holds anyone else's data.
- **SNS is not encrypted at rest (accepted risk).** CloudWatch alarms can't publish to a topic
  encrypted with the AWS-managed SNS key; that would need a CMK. Alert emails leave AWS in
  plaintext over SMTP anyway, so they carry only merchant names and amounts, never account
  numbers.

### ADR-09 · Data correctness
| Concern | Decision |
|---|---|
| Duplicates on re-runs | Primary key = `ACCT#<account_id>` / `TXN#<txn_id>`. SimpleFIN guarantees IDs are unique per account (not globally), so the account is part of the key |
| Money precision | `Decimal` end to end; amounts arrive as numeric strings and are never converted to float |
| Pending → posted | Pending transactions are stored with `pending=true`. Each run deletes stored pending items in the fetched window that the provider no longer returns. This handles banks that issue a new ID when a charge posts |
| Late-arriving data | Each run re-fetches a **10-day overlap** before the last successful sync |
| Provider date range | SimpleFIN Bridge rejects a `start-date`..`end-date` span over 45 days (`gen.api`). Every request is clamped to ≤45 days (first-run backfill 44 days). An outage longer than ~44 days leaves a gap; deeper history would need several chunked requests (not built) |
| Month boundaries | Dates are bucketed in `America/New_York`, not UTC — a 9 pm purchase on the 31st belongs to that month |
| Manual edits | Category writes use `if_not_exists`, so a sync never overwrites a category once it's set; manual edits set `category_source=manual` |
| Partial failures | Connection- or account-level errors (`con.*`, `act.*`) are alerted on but don't abort the run; general and auth errors (`gen.*`) fail the run |

### ADR-10 · Categorization: rules first, LLM later
Ordered substring rules (built-in defaults plus user rules stored in DynamoDB) handle the
large majority of transactions deterministically, for free. A Claude API fallback for
transactions that stay "Uncategorized" is on the roadmap. It would run only on unknown
merchants, cache its answer as a new rule, and send only the merchant description (never
account data) to the API.

**Personal-only categories (2026-12-03).** The early "Business (Pleat)" category was removed:
Tally tracks personal accounts only, so every category is personal and business spending never
mixes into personal budget totals. Business tracking, if ever needed, belongs in a separate
system rather than a category here. A test guards the category list against this regressing.

**Cash (2026-12-03).** ATM withdrawals are a spending category, **Cash**, counted when the cash
is withdrawn: Tally can't see what cash buys, and treating it as a transfer would make spending
look lower than it is. Built-in rules cover common ATM wording; bank-specific wording (e.g. a
bare "WITHDRAWAL") is left to a user rule, because it's too broad to guess. ATM fees stay Fees.

**Debt payments (2026-12-03).** Payments sent from the bank to a credit card or store card
are **Debt payments**: shown as "Debt paid" in the dashboard but not spending, so they never
count in Spent, budgets or the weekly cap. A budget is a limit, and paying extra on debt is the
goal, not an overrun; the minimums are planned through Bills. The card's own record of the same
payment stays a Transfer, so nothing is counted twice when a card is connected.

### ADR-11 · Observability
- **Embedded Metric Format (EMF)** log lines publish `SyncSucceeded`, `TransactionsSeen`,
  `NewTransactions` and `ProviderErrors` with no extra API calls.
- **Alarm 1 — Errors:** Lambda `Errors ≥ 1` → email.
- **Alarm 2 — Heartbeat:** no `SyncSucceeded` in any of the last 24 one-hour periods,
  **missing data treated as breaching**. This catches the failure the errors alarm can't: a
  schedule that silently stops firing. (24 × 1 h, because CloudWatch limits this alarm type
  to a one-day window.)
- Logs retained 30 days.

### ADR-12 · Budgets: per category + overall, set in the dashboard (2026-12-03)
| Option | Verdict |
|---|---|
| **DynamoDB items edited in the dashboard** | ✅ **Chosen.** Change a limit in seconds, no redeploy; the Lambda reads them each run (one Query on the `BUDGETS` partition, already allowed by its policy) |
| Deploy parameters (like the original `MonthlyBudget`) | Needs `sam deploy` for every change; one parameter per category doesn't scale |
| AWS Budgets | Tracks AWS spend, not bank spending |

- **Monthly** limits for **Overall** and any spending category; they cover all accounts together.
  Spend uses the same rules as the "Spent" figure: transfers and income never count; refunds net
  against their own category.
- **Alerts:** one email when a budget reaches **80%**, one when it goes **over** (each at most
  once per budget per month; going straight past 100% sends only the "over" email). Markers are
  written only after the email is sent, so a failed send retries on the next run.
- **Pace:** the dashboard compares spend with a straight-line share of the limit for the days
  elapsed ("$X above pace").
- `MonthlyBudget` (deploy parameter) remains as a fallback overall budget for alerts only when no
  Overall budget is set in the dashboard. This supersedes the original once-a-month over-budget
  alert (review F-09); its marker key changed, so an existing stack may send one extra over-budget
  email in the month it upgrades.

### ADR-13 · Bills and the weekly plan (2026-12-03)
| Option | Verdict |
|---|---|
| **Bills list + due dates learned from matched payments** | ✅ **Chosen.** The user lists bills once (dashboard or a git-ignored CSV); each sync matches charges to them, so "next due" comes from the last real payment |
| Recurring-charge detection only | Needs 3 occurrences (~3 months) and can't know one-offs, bills every 2 months, or bills not yet paid |
| A calendar of typed-in due dates | Drifts from reality; no way to notice a missed payment |

- **Matching:** a charge belongs to a bill whose text pattern is in its description (`A\|B` for
  several); when several match (Apple Music and iCloud both bill as `APPLE.COM/BILL`) the
  closest amount wins. A bill with no pattern matches its exact amount only, so a varying bill
  (a card minimum) needs a pattern. One-offs (a planned one-time transfer) use their date.
- **Next due** = last payment + the bill's interval, on its due day if set; a payment made early
  counts for that cycle. A bill more than 3 days past due with no payment seen is flagged, and so
  is a match more than 20% off the bill's amount (likely the wrong charge). `make bills` and the
  dashboard show the statement text each bill matched, so a wrong pattern is easy to spot.
- **Plan:** *safe to spend this week* = cash in the bills account + this week's deposits −
  this week's bills − next week's shortfall (its bills + a week of spending − its deposits) −
  bills with no known date − a buffer. *Spend up to* = the lower of that and the weekly cap.
  A 14-day day-by-day projection shows the lowest balance if the plan is followed.
- **Delivery:** the Sunday sync emails the plan once per ISO week (marker after a successful
  send); the dashboard shows a *This week* panel; `make week` prints it.
- **Deposits:** one expected amount a week, on a fixed weekday or "varies". Tally finds the last
  paycheck-sized deposit into the bills account (at least half the expected amount, not a
  transfer) so a deposit already received is never counted twice. With "varies", the next one
  is planned a week after the last plus 2 days, or on the last day of this week if it's late or
  none has been seen: bills due before it must be covered by cash on hand.
- **Transactions lag the balance (2026-12-04):** banks report a new balance before the day's
  transactions post (seen live: balance from Dec 3 including the paycheck, transactions only
  through Dec 2, because some banks send no pending items). For about a day a paycheck can be
  in Cash now and still planned as coming. Tally can't tell for sure, so it warns instead of
  guessing: when the balance date is newer than the newest transaction in the bills account and
  a paycheck was due by then (at least 4 days after the last one seen), the plan says Spend up to
  may be too high by up to one week's deposit.
- **Which balance (2026-12-04):** cash accounts use the available balance when the bank sends one
  (it excludes holds); a card that carries a balance uses its balance owed, because SimpleFIN's
  "available" for a card is credit left (some issuers send 0.00, which first showed a card at $0.00).
- **Savings sweep (2026-12-03):** *safe to move* = safe to spend − this week's cap − deposits
  not yet received, so only money already in the bills account that no bill, buffer, next week
  or this week's spending needs. The plan shows it with progress toward a savings goal (the
  starter emergency fund, in an account named Emergency/Savings or one chosen in settings);
  once the goal is reached it points the surplus at the highest-rate debt. Tally only reports the amount: the
  user makes the transfer (moving money stays out of scope). Bank↔brokerage transfer wording
  is categorized as Transfers so a sweep never counts as spending.
- **Debt payoff (2026-12-03):** each debt has an APR and a planned monthly payment. Its balance
  comes from a connected card (SimpleFIN reports owed as negative) or from a statement balance;
  for the latter, payments matching its text after the statement date are subtracted and daily
  interest added, as an estimate until the next statement is entered. Payoff is simulated month
  by month (interest, then payment); a payment that doesn't cover the interest is reported as
  never paying off. Debts are listed highest rate first (avalanche), with what an extra monthly
  amount on the top one saves. Shown in the weekly plan email, `make debts` and the dashboard.
- **Assumptions to know:** one expected deposit amount; bills paid from one account. Uneven
  income means updating the weekly deposit in the dashboard.

---

### ADR-14 · Transaction splits and receipt reading (2026-12-11)
**Problem.** A bank only sends one total per charge, so a mixed store run lands in a single
category, which makes category totals and budgets wrong.

**Decision.**
- **Store a split on the transaction itself** (`split`: list of {category, amount, note};
  `split_total`: the charge it was made for), not as separate items. One read gets the whole
  picture, the sync's upsert never touches those attributes, and the parent keeps its
  identity for de-duplication. The parent's category shows as "Split" (source `manual`, so
  rules and syncs leave it alone).
- **One expansion point.** Every function that totals money (`month_spend`,
  `category_spend`, budgets, the merchant breakdown, dashboard charts) calls
  `expand_splits()` first, which is idempotent.
- **Integrity.** Lines must add up to the charge to the cent, all with the charge's sign, in
  known categories (validated in code, and the save is conditional on the stored amount
  still matching). If the bank later changes the amount, the split is kept, flagged
  `split_review`, and emailed once per new amount.
- **Receipts are read from the local dashboard, not Lambda.** The dashboard already runs
  with the owner's AWS identity, so no new public endpoint, no new Lambda permissions, and
  the Anthropic SDK stays out of the Lambda bundle. The API key is an SSM SecureString.
  The image is converted (HEIC→JPEG), resized to a 1,568 px long edge, and stripped of
  EXIF/GPS before being sent. The model must answer through a forced tool schema; amounts are
  re-parsed as Decimals; unknown categories fall back to Uncategorized; printed text is
  treated as data. Nothing is saved until the user confirms.
- **Tax.** It's allocated over the items the receipt marks taxable (all items if it doesn't
  say), with largest-remainder rounding so the shares add to the cent. Differences of up to
  $0.05 between a receipt and the charge go to the largest line; bigger ones are refused.

**Trade-offs.** Uploading from the phone needs AirDrop or iCloud Photos until the remote
dashboard (roadmap) exists. Emailed receipts (stage 3) can reuse the same parser later.

## 4. Data model (single table `tally`)

| Entity | PK | SK | GSI1 (PK / SK) | GSI2 (PK / SK) |
|---|---|---|---|---|
| Transaction | `ACCT#<acct>` | `TXN#<id>` | `MONTH#2026-11` / `2026-11-30#<acct>#<id>` | `MERCH#WAL MART` / `2026-11-30` |
| Account | `ACCOUNTS` | `ACCT#<acct>` | — | — |
| User rule | `RULES` | `RULE#0100#<pattern>` | — | — |
| Custom category | `CATEGORIES` | `CAT#<name, lowercased>` | — | — |
| Split (on a transaction) | attributes `split`, `split_total`, `split_review` | — | — | — |
| Recurring charge | `RECUR` | `MERCH#<merchant>` | — | — |
| Sync state | `SYNC` | `STATE` | — | — |
| Budget | `BUDGETS` | `BUDGET#<category or __overall__>` | — | — |
| Bill | `BILLS` | `BILL#<slug>` (one-offs add `-YYYY-MM-DD`) | — | — |
| Weekly plan settings | `PLAN` | `SETTINGS` | — | — |
| Debt | `DEBTS` | `DEBT#<slug>` | — | — |
| Alert sent marker | `ALERT` | `<kind>#YYYY-MM` | — | — |

| Access pattern | How |
|---|---|
| All transactions in a month (dashboard, budget) | Query GSI1 `MONTH#YYYY-MM` |
| Transaction history for a merchant (recurring detection, drill-down) | Query GSI2 `MERCH#…` |
| Upsert or delete one transaction | GetItem/UpdateItem on the primary key |
| Pending transactions for an account | Query PK `ACCT#…`, `begins_with(SK,"TXN#")`, filter `pending=true` |
| All accounts and balances | Query PK `ACCOUNTS` |
| User rules, custom categories, recurring list, sync state | Query on the fixed partition |

At this volume, hot partitions are a non-issue. Each GSI projects `ALL` because items are tiny
and that avoids fetch-backs.

---

## 5. Well-Architected review

| Pillar | Assessment |
|---|---|
| **Operational excellence** | IaC for everything; CI runs lint, tests and `cfn-lint`; alarms are routed to email; runs can be replayed from S3 |
| **Security** | No public endpoints; one parameter readable per function; read-only bank access; TLS enforced; PITR and deletion protection on; no secrets in code, env vars or logs |
| **Reliability** | Idempotent writes; overlap window; async retry + failure queue; heartbeat alarm; raw data retained for rebuilds |
| **Performance efficiency** | arm64 Lambda; on-demand DynamoDB; all access is key-based, no scans |
| **Cost optimization** | No VPC/NAT, no always-on compute, no CMK, SSM instead of Secrets Manager. Estimate below |
| **Sustainability** | Compute runs ~10 s per day; arm64 |

---

## 6. Cost estimate (monthly)

| Item | Est. |
|---|---|
| SimpleFIN Bridge ($15/yr) | $1.25 |
| Lambda (30 invocations) | $0.00 |
| DynamoDB on-demand + PITR (< 10 MB) | ≤ $0.05 |
| S3 raw zone (< 50 MB/yr) | ≤ $0.01 |
| CloudWatch: 2 alarms + logs | ~$0.20 |
| SNS email, SSM standard parameter | $0.00 |
| **Total** | **≈ $1.50/month** |

Set an **AWS Budget alert at $5** as a guardrail; it isn't in the template because budgets are
account-level.

---

## 7. Risks & mitigations

| Risk | Likelihood | Mitigation |
|---|---|---|
| A bank connection breaks (MFA change, institution update) | Medium | `con.*` errors trigger an alert with the provider's message; fix it in the SimpleFIN UI |
| SimpleFIN service limits on request rate or date range (not documented in the protocol) | Low–Med | One request per day. **Date range: the Bridge rejects spans over 45 days** (seen on the first live sync, 2026-12-03), so every request is clamped to ≤45 days in code: first-run backfill 44 days, catch-up after an outage at most 44 days |
| Pending charges change ID when they post | Medium | Stale-pending reconciliation (ADR-09) |
| Access URL leaks | Low | SSM SecureString, never logged; revoke the token in SimpleFIN and re-claim |
| Merchant normalization groups unrelated charges | Low | Heuristic is unit-tested and replaceable; recurring detection also requires stable amounts |
| Single-provider dependency | Low | Provider adapter interface; raw data in S3 is independent of the provider |

---

## 8. Roadmap

1. **v1 (this scaffold):** ingest, categorize, recurring detection, alerts, local dashboard.
2. **v1.1 (done):** ~~budget by category~~ (ADR-12); ~~bills, weekly plan, savings sweep / emergency-fund goal,
   debt-payoff tracking~~ (ADR-13).
3. **v1.2 — January 2027:**
   - **Spending-account setting:** let the weekly plan read "cash now" from a chosen account (e.g. a brokerage
     cash management account) while bills still come out of checking. Needed before spending money moves there.
   - **Month-in-review email** on the 1st: spending by category vs. last month, budgets hit, debt paid, emergency-fund
     progress. Reuses the once-per-period marker pattern from the Sunday plan email.
4. **v1.3 — February 2027:**
   - **Claude API fallback categorizer** for merchants no rule matches (send only merchant text and amount; cache the
     answer as a rule so each merchant is asked once; manual edits still win).
   - **"Ask Tally":** read-only questions over your own data ("dining since the trip?"); send only the rows a question needs.
5. **v2:** remote dashboard (CloudFront + Cognito + HTTP API), push notifications.
6. **v2.1:**
   - **Net worth history:** daily balance snapshot per account (assets minus card and loan balances), charted over time.
   - **60-day cash-flow calendar:** extend the 14-day projection; show every bill, paycheck and the low point.
   - **Gold layer:** scheduled DynamoDB-to-S3 export, Glue catalog, Athena queries (net worth history is its first table).
7. **Later / small:** price-increase alerts (turn the bills "AMOUNT DIFFERS" check into an email); rollover budgets;
   category groups (Essentials / Lifestyle / Debt / Savings); expected-refund tracking with a 14-day alert;
   more manual accounts (cash, anything SimpleFIN can't connect); year-end personal spending summary.

**Deliberately not building** (compared with Rocket Money / Monarch):

| Feature | Why not |
|---|---|
| Bill negotiation, cancelling subscriptions for you | Needs people and company partnerships, not code |
| Automatic transfers to savings | Would need permission to move money; Tally stays read-only (ADR-13 "safe to move" is advice, you do the transfer) |
| Credit score | Needs credit-bureau data and agreements |
| Shared / couples accounts | Multi-user auth and data separation for a single-user tool |
| Detailed investment tracking | Investment accounts deliberately not connected; the brokerage already does this |

# <img src="docs/img/logo.svg" width="36" height="36" alt=""> Tally

[![ci](https://github.com/Dito-84/tally/actions/workflows/ci.yml/badge.svg)](https://github.com/Dito-84/tally/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
![AWS SAM](https://img.shields.io/badge/IaC-AWS%20SAM-orange)

**A serverless personal-finance tracker on AWS that replaces Rocket Money's tracking features
for about $1.50 a month.** Once a day it pulls my bank and card transactions, categorizes them,
tracks bills and budgets, plans each week, detects subscriptions and emails me only when something needs attention.

It runs in production on my own accounts. The interesting part isn't the features; it's the
decisions: every major one is written up as an ADR with the options considered, and the
security, data-correctness and cost choices are reviewed against the AWS Well-Architected
Framework.

![Tally dashboard (sample data)](docs/img/dashboard.png)
<sub>Dashboard with sample data: budgets with pace, click-to-drill category chart, per-account filter.</sub>

## Architecture

```mermaid
flowchart LR
    subgraph AWS["AWS account (us-east-1)"]
        SCH["EventBridge Scheduler<br/>daily 09:17 ET + 15:17 catch-up"] -->|async invoke| ING["Lambda: ingest<br/>Python 3.12 · arm64"]
        SSM[("SSM SecureString<br/>bank-feed credential")] -.read.-> ING
        ING -->|raw JSON, every run| S3[("S3 raw zone<br/>versioned · SSE-KMS")]
        ING -->|idempotent upserts| DDB[("DynamoDB single table<br/>on-demand · PITR · KMS")]
        ING -->|digest only when needed| SNS["SNS"] --> EMAIL["Email"]
        ING -->|EMF metrics| CW["CloudWatch alarms<br/>errors · 24h heartbeat"] --> SNS
        ING -.on failure.-> DLQ[("SQS failure queue")]
    end
    SF["SimpleFIN Bridge<br/>read-only bank data"] <-->|HTTPS GET| ING
    DASH["Streamlit dashboard<br/>localhost only"] -->|scoped IAM| DDB
```

## Key decisions

| Decision | Why (and what it cost) | ADR |
|---|---|---|
| **No VPC** for the Lambda | It only calls public HTTPS endpoints; a VPC would need a NAT gateway (~$32/mo, 20× the whole app) | [ADR-02](docs/architecture.md#adr-02--compute-aws-lambda-python-312-arm64) |
| **DynamoDB single table + S3 raw zone** | Few, known access patterns → pennies/month and idempotency via keys and conditional writes. Every provider response lands untouched in S3 so history can be replayed after a logic change | [ADR-03](docs/architecture.md#adr-03--storage-dynamodb-single-table--s3-raw-landing-zone) |
| **SSM SecureString, not Secrets Manager** | Free, KMS-encrypted, IAM-scoped to one parameter; rotation (Secrets Manager's main feature) doesn't apply to this credential | [ADR-05](docs/architecture.md#adr-05--secrets-ssm-parameter-store-securestring) |
| **No internet-facing API (v1)** | Removes the biggest attack surface (a public endpoint serving bank data). Remote access is designed (CloudFront + Cognito + HTTP API) and deferred, not rejected | [ADR-06](docs/architecture.md#adr-06--no-internet-facing-api-in-v1) |
| **AWS-managed KMS keys, not a CMK** | CloudTrail visibility of key use at ~$0; a CMK adds $1/mo and key-policy upkeep for a single admin | [ADR-08](docs/architecture.md#adr-08--encryption) |
| **Exactly-once data** | Keys include the account (IDs are unique per account only), `Decimal` end to end, 10-day overlap re-fetch, pending→posted reconciliation, manual categories never overwritten | [ADR-09](docs/architecture.md#adr-09--data-correctness) |
| **Heartbeat alarm with missing data = breaching** | Catches the failure an errors alarm can't: a schedule that silently stops firing | [ADR-11](docs/architecture.md#adr-11--observability) |
| **Budgets stored in DynamoDB, edited in the dashboard** | Change a limit without a redeploy; emails at 80% and over, once each per month | [ADR-12](docs/architecture.md#adr-12--budgets-per-category--overall-set-in-the-dashboard-2026-12-03) |
| **Bill due dates learned from real payments** | Recurring detection needs ~3 months and can't see one-offs; matching charges to a bill list gives due dates from week one, flags missed payments, and drives a weekly safe-to-spend plan | [ADR-13](docs/architecture.md#adr-13--bills-and-the-weekly-plan-2026-12-03) |

All thirteen ADRs, the data model, the Well-Architected review, costs and risks:
[`docs/architecture.md`](docs/architecture.md).

## Security

- **Least-privilege IAM, written by hand:** SAM's built-in policy templates were replaced because
  they granted `Scan`, `PutObjectAcl` and `PutLifecycleConfiguration` (which would let the
  function expire its own raw history). The function can write only `raw/*` in S3 and read one
  SSM parameter.
- **Encryption** at rest (KMS) and in transit; the S3 bucket policy denies non-TLS requests.
- **The bank credential is never printed, logged or committed:** read with hidden input, written
  straight to SSM; the HTTP client follows redirects only on the same HTTPS host (max 3 hops), so the auth header can't leak to another host.
- **Secret scanning:** pre-commit hooks (detect-secrets), gitleaks in CI on every push plus a
  weekly full-history scan, GitHub push protection, and a [secrets audit](docs/security-audit-2026-12-03.md).
- **Account guardrails:** root MFA with no access keys, multi-region CloudTrail, $5 AWS Budget.

## Cost (monthly)

| Item | Est. |
|---|---|
| SimpleFIN Bridge ($15/yr) | $1.25 |
| Lambda, DynamoDB on-demand + PITR, S3, SNS, SSM | ≤ $0.06 |
| CloudWatch: 2 alarms + logs | ~$0.20 |
| **Total** | **≈ $1.50** |

## Quality

- **167 tests**: unit, edge-case (pending→posted, refunds, unicode merchants, same-origin redirects,
  midnight boundaries), end-to-end ingest against moto DynamoDB, and dashboard tests with
  Streamlit's AppTest.
- **CI:** ruff, cfn-lint, tests and gitleaks on every push; Dependabot weekly.
- **[Pre-launch review](docs/review-2026-12-03.md):** 18 issues found and fixed before launch,
  including one that would have failed the first deploy.
- **[Incident write-up](docs/incident-2026-12-03-simplefin-date-range.md):** the first live
  sync hit an undocumented 45-day provider limit; the run failed safely, and the fix shipped with
  tests in about 10 minutes.

## How it was built

Built with Claude Code as an AI pair-programmer for design, implementation and review. I set
the requirements, made the final calls on each trade-off and run it in production; the
reasoning behind every decision is in the ADRs.

## Repository layout

```
src/tally/        domain code: SimpleFIN client, parsing, rules, recurring detection, budgets, alerts, repository
src/handlers/     Lambda entry point (thin AWS wiring)
template.yaml     all infrastructure (AWS SAM)
scripts/          claim_simplefin.py (token claim into SSM), bills.py (bill import, weekly plan)
dashboard/        local Streamlit dashboard (no public endpoint)
tests/            149 tests: unit, edge-case, end-to-end ingest (moto) and dashboard (AppTest)
docs/             architecture & ADRs, pre-launch review, secrets audit, incident write-up
```

## Setup (macOS)

**1. Tools**
```bash
brew install awscli aws-sam-cli    # or the official AWS .pkg installers / pip install aws-sam-cli
aws configure                     # or: aws configure sso
make install && source .venv/bin/activate
make validate                     # lint + tests + template validation
```
Python 3.12+ is required. macOS's built-in `python3` is older, so with Anaconda create an env first:
`conda create -n tally python=3.12 -y && conda activate tally`, then `make install`.

**2. Bank connection.** Sign up at <https://bridge.simplefin.org> ($15/yr), connect your
bank(s), then create a **setup token** for a new app.

**3. Store the credential.** It's read with hidden input and written straight to SSM; it's
never printed.
```bash
make claim PROFILE=default        # a setup token can only be claimed once
```

**4. Deploy**
```bash
make deploy-guided                # prompts for AlertEmail, budget and thresholds; saves them to samconfig.local.toml (git-ignored)
```
Confirm the SNS subscription email AWS sends you. The heartbeat alarm starts in ALARM until
the first sync succeeds; this is expected.

**5. First sync and dashboard**
```bash
make invoke                       # sync now instead of waiting for 09:17 ET
make dashboard                    # http://127.0.0.1:8501
```

## Day to day

- **Alerts** arrive by email for sync failures, bank-connection problems, charges at or above
  `LargeTxnThreshold`, budgets reaching 80% or going over (once each per month), balances under `LowBalanceThreshold`, and
  newly detected recurring charges. Quiet days send nothing.
- **Bills and the weekly plan:** list your bills once, then Tally learns each due date from
  the payments it sees and plans each week: cash, deposits, bills due, what to hold for next
  week, and how much is **safe to spend**. It arrives by email every Sunday, shows in the
  dashboard's *This week* panel, and `make week` prints it any time.
  ```bash
  make bills-import                 # loads bills.local.csv (git-ignored; format in scripts/bills.py)
  make plan-settings ARGS="--income 800 --payday varies --cap 350"   # or --payday fri
  make week                         # this week's plan
  make bills                        # every bill: next due, last paid
  ```
  Bills and settings can also be added or edited in the dashboard sidebar.
  The plan also says how much is **safe to move to savings** (money on hand beyond bills, a
  buffer, next week and this week's spending) and tracks a savings goal:
  `make plan-settings ARGS="--buffer 150 --goal 1000"`. Tally never moves money; you do.
- **Debt payoff:** track each debt from a connected card's balance or a statement balance, with
  its APR and monthly payment. `make debts` shows payoff dates, interest left, and what extra
  payments on the highest-rate debt save; the weekly email includes it. Add one with
  `make debt ARGS='--name "Example Card" --apr 24.99 --payment 55 --account "Example Card"'`.
- **Budgets:** in the dashboard sidebar open **Budgets**, pick *Overall* or a category, enter a
  monthly limit and **Save** (or **Remove**). Progress bars show spent vs limit and whether you're
  above the straight-line pace for the month. Budgets cover all accounts together.
- **See one account:** click it under *Accounts* in the sidebar; the totals, chart and
  transactions then cover only that account. Click it again (or *All accounts*) to clear. The
  transactions table also has an *account* column.
- **Drill into a category:** click its bar in *Spending by category* to see that category's
  merchants and transactions; click empty space to clear.
- **Fix a category** in the dashboard's transaction table (tip: click the *Uncategorized* bar
  first to list only those). Manual edits are never overwritten by later syncs.
- **Add your own categories** in the dashboard sidebar (**Categories**). They're stored in
  your DynamoDB table, not in this public repo, and count as spending. Built-ins include
  Transportation (rides, tolls), Parking, Auto (parts, oil changes) and Entertainment/Lifestyle.
  After upgrading from a version that had "Transport", run `make migrate-categories` once.
- **Split a charge** (e.g. a store run that was part groceries, part household) under
  **Split a transaction**: add lines until they add up to the charge. Totals, budgets and
  charts then count the lines. If the bank later changes the amount (a tip, a gas hold),
  Tally keeps the split, flags it, and emails you once.
- **Split from a receipt photo**: upload a photo (AirDrop or iCloud Photos from your phone;
  iPhone HEIC works). Claude reads the items, Tally spreads the tax over the taxed items,
  finds the matching charge, and shows the split for you to check before saving. One-time
  setup: create an API key at console.anthropic.com, then `make claude-key` (hidden input,
  stored in SSM). Only the image goes to Anthropic, resized and with location/EXIF data
  removed; the photo is kept in your private bucket under `receipts/`. Cost is roughly a
  cent per receipt.
- **Add a rule** in the dashboard sidebar (e.g. "COSTCO" → Groceries). New
  transactions use it automatically; click **Re-apply rules** to update past ones (manual
  edits are kept).
- **The dashboard is private to your Mac.** It listens only on `127.0.0.1`, so other devices
  on your Wi-Fi can't open it.
- **Change thresholds** with `make deploy` after editing `parameter_overrides` in `samconfig.local.toml`.

## Dashboard IAM permissions

For a least-privilege IAM user or role on your Mac (replace the account ID):
```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": ["dynamodb:Query", "dynamodb:GetItem", "dynamodb:UpdateItem", "dynamodb:PutItem", "dynamodb:DeleteItem"],
    "Resource": [
      "arn:aws:dynamodb:us-east-1:123456789012:table/tally",
      "arn:aws:dynamodb:us-east-1:123456789012:table/tally/index/*"
    ]
  }, {
    "Sid": "ReceiptPhotos",
    "Effect": "Allow",
    "Action": ["ssm:GetParameter", "s3:PutObject", "cloudformation:DescribeStacks"],
    "Resource": [
      "arn:aws:ssm:us-east-1:123456789012:parameter/tally/anthropic/api-key",
      "arn:aws:s3:::<raw-bucket-name>/receipts/*",
      "arn:aws:cloudformation:us-east-1:123456789012:stack/tally/*"
    ]
  }]
}
```

## Troubleshooting

| Symptom | Fix |
|---|---|
| "connection issue" email | Re-authenticate that bank in SimpleFIN Bridge |
| `SimpleFinAuthError` | Token revoked or disabled: create a new setup token, then `make claim` |
| `SimpleFinPaymentRequired` | Renew your SimpleFIN subscription |
| Heartbeat alarm | `make logs`; check the SQS failure queue (stack output `FailureQueueUrl`) |
| Need to rebuild history | Raw responses are in the S3 bucket under `raw/simplefin/dt=…/` |

## Roadmap

- **Remote dashboard:** S3 + CloudFront, Cognito with MFA, API Gateway HTTP API with a JWT
  authorizer (ADR-06 phase 2)
- **CI/CD:** GitHub OIDC role for `sam deploy` (no long-lived AWS keys in GitHub)
- Claude API fallback for uncategorized merchants · savings / emergency-fund and debt-payoff
  tracking · year-end spending summary · Athena "gold" layer

See [`docs/architecture.md`](docs/architecture.md) §8.

# Tally

A personal, serverless take on Rocket Money's tracking features. Once a day it syncs bank
transactions, categorizes them, detects subscriptions and bills, and emails you when something
needs attention. It runs on AWS for about **$1.50/month**, SimpleFIN included.

- **Pre-launch review:** [`docs/review-2026-12-03.md`](docs/review-2026-12-03.md): bug checks, security and compliance audit.
- **Secrets audit:** [`docs/security-audit-2026-12-03.md`](docs/security-audit-2026-12-03.md): codebase and full-history scan, prevention controls.
- **Design and decisions:** [`docs/architecture.md`](docs/architecture.md): ADRs, data
  model, Well-Architected review, costs, risks.
- **Stack:** EventBridge Scheduler → Lambda (Python 3.12, arm64) → DynamoDB + S3, with SNS
  alerts. Bank data comes from SimpleFIN Bridge. Infrastructure is defined in AWS SAM.

```
src/tally/        domain code: SimpleFIN client, parsing, rules, recurring detection, alerts, repository
src/handlers/     Lambda entry point (thin AWS wiring)
template.yaml     all infrastructure
scripts/          claim_simplefin.py: one-time token claim into SSM
dashboard/        local Streamlit dashboard (no public endpoint)
tests/            57 tests: unit, edge-case and end-to-end ingest against moto DynamoDB
```

## Setup (macOS)

**1. Tools**
```bash
brew install awscli aws-sam-cli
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
make invoke                       # sync now instead of waiting for 07:00 ET
make dashboard                    # http://localhost:8501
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
  make plan-settings ARGS="--income 800 --payday fri --cap 350"
  make week                         # this week's plan
  make bills                        # every bill: next due, last paid
  ```
  Bills and settings can also be added or edited in the dashboard sidebar.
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
Claude API fallback for uncategorized merchants · savings / emergency-fund
and debt-payoff tracking · year-end spending summary · remote dashboard (CloudFront + Cognito +
HTTP API) · Athena "gold" layer. See `docs/architecture.md` §8.

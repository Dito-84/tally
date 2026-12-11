PROFILE ?= default
REGION  ?= us-east-1
STACK   ?= tally

.PHONY: claude-key migrate-categories install hooks secrets-scan test lint validate build deploy deploy-guided claim invoke logs dashboard week bills bills-import plan-settings debts debt

install:            ## create .venv with dev + dashboard deps (needs Python 3.12+)
	@python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else "Python 3.12+ required, found " + sys.version.split()[0] + ". Run: conda create -n tally python=3.12 -y && conda activate tally")'
	python3 -m venv .venv
	.venv/bin/pip install -q --upgrade pip
	# cryptography (a moto test dependency) stopped publishing Intel-Mac wheels after 48.0.1;
	# --only-binary makes pip pick the newest prebuilt version instead of compiling Rust/OpenSSL.
	.venv/bin/pip install --only-binary=cryptography -e ".[dev,dashboard]"

hooks:              ## install git pre-commit hooks that block secrets
	pre-commit install

secrets-scan:       ## scan the working tree against the baseline (CI also runs gitleaks on full history)
	git ls-files -z | xargs -0 detect-secrets-hook --baseline .secrets.baseline --exclude-files '^tests/'

test:
	pytest

lint:
	ruff check src tests scripts dashboard
	cfn-lint template.yaml

validate: lint secrets-scan test
	sam validate --lint

build:
	sam build

# Personal deploy settings (your email, budget) live in samconfig.local.toml, which git ignores.
LOCAL_CFG = --config-file samconfig.local.toml

deploy-guided: build   ## first deploy: prompts for AlertEmail etc. and saves answers to samconfig.local.toml
	@# SAM rejects a --config-file that doesn't exist, even with --guided; start with a minimal one.
	@test -f samconfig.local.toml || printf 'version = 0.1\n' > samconfig.local.toml
	sam deploy --guided $(LOCAL_CFG) --profile $(PROFILE) --region $(REGION)

deploy: build
	sam deploy $(LOCAL_CFG) --profile $(PROFILE) --region $(REGION)

claim:              ## exchange a SimpleFIN setup token and store it in SSM
	python3 scripts/claim_simplefin.py --profile $(PROFILE) --region $(REGION) --check

invoke:             ## run a sync now, without waiting for the schedule
	aws lambda invoke --function-name $(STACK)-ingest --profile $(PROFILE) --region $(REGION) /dev/stdout

logs:
	sam logs -n IngestFunction --stack-name $(STACK) --tail --profile $(PROFILE) --region $(REGION)

# Receipt photos go to the stack's raw bucket (receipts/ prefix); looked up once per launch.
RAW_BUCKET_CMD = aws cloudformation describe-stacks --stack-name $(STACK) --profile $(PROFILE) --region $(REGION) \
	--query "Stacks[0].Outputs[?OutputKey=='RawBucketName'].OutputValue" --output text 2>/dev/null

dashboard:
	AWS_PROFILE=$(PROFILE) AWS_REGION=$(REGION) TALLY_TABLE=$(STACK) TALLY_RAW_BUCKET="$$($(RAW_BUCKET_CMD))" \
		streamlit run dashboard/app.py --server.address 127.0.0.1 --browser.gatherUsageStats false

claude-key:         ## store your Claude API key (for reading receipt photos) in SSM, input hidden
	python3 scripts/store_secret.py --profile $(PROFILE) --region $(REGION)

BILLS = python3 scripts/bills.py --profile $(PROFILE) --region $(REGION) --table $(STACK)
CSV  ?= bills.local.csv

week:               ## print this week's plan: cash, deposits, bills due, safe to spend
	$(BILLS) week

migrate-categories: ## one-time: move "Transport" to "Transportation" (transactions, budgets, rules)
	python3 scripts/rename_category.py --profile $(PROFILE) --region $(REGION) --table $(STACK)

bills:              ## list bills with last paid and next due
	$(BILLS) list

bills-import:       ## add/update bills from a CSV (default bills.local.csv, git-ignored)
	$(BILLS) import $(CSV)

plan-settings:      ## e.g. make plan-settings ARGS="--income 800 --payday varies --cap 350"
	$(BILLS) settings $(ARGS)

debts:              ## debt balances, payoff dates, and what extra payments save (ARGS="--extra 150")
	$(BILLS) debts $(ARGS)

debt:               ## add/update a debt, e.g. make debt ARGS='--name \"Example Card\" --apr 24.99 --payment 55 --account \"Example Card\"'
	$(BILLS) debt $(ARGS)

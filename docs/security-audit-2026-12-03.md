# Tally — Secrets Exposure Audit (2026-12-03)

**Scope:** every tracked file at `main` and **every commit on every branch**: 17 commits on
`main` plus all Dependabot branches, including files that were added and later deleted.
**Result: ✅ No secrets exposed.** No Critical, High or Medium findings. Nothing needs to be
rotated or purged.

All values below are masked (`abcd...wxyz`).

## 1. Method

| Layer | Tool | Coverage | Result |
|---|---|---|---|
| Current files | `detect-secrets` 1.5 (Yelp), all plugins | 33 tracked files | 0 findings |
| Current files | Custom regex + Shannon-entropy scanner (AWS keys and secrets, private keys, JWTs, GitHub/OpenAI/Anthropic/Slack/Stripe/Google tokens, credential URLs, DB connection strings, password assignments, 12-digit account IDs, emails, base64 > 4.3 bits/char) | 33 tracked files | 17 hits, all placeholders (§3) |
| History | `gitleaks` 8.24.3, default ruleset, **full history** (GitHub Actions, `workflow_dispatch`) | 17 commits, 131 KB | **No leaks found** |
| History | `trufflehog3` 3.0.10 (regex + entropy) | All refs | 12 hits: test fixtures and tool cache tags (§3) |
| History | Custom scanner on **every added line of every commit** and on every commit message | 15 commits across all refs, as fetched | Only placeholders and attribution lines (§3) |
| History | `detect-secrets` on the **full snapshot of every commit** (`git archive` per commit) | All refs | 0 findings |
| History | Deleted-file and sensitive-filename audit (`--diff-filter=D`, name patterns) | All refs | One deletion: `src/tally.egg-info/*` (build metadata, reviewed, benign) |
| Identity | Author and committer emails in every commit | All refs | Only GitHub noreply addresses |
| Platform | GitHub secret scanning + push protection | Repo settings | **Both enabled** |

The standalone gitleaks/trufflehog binaries couldn't be downloaded inside the audit
workspace, so the gitleaks run executed in this repo's GitHub Actions instead. The commands
in §5 let you reproduce every scan on your Mac.

## 2. Configuration files checked
| File | Check | Result |
|---|---|---|
| `.github/workflows/ci.yml` | Hardcoded secrets, plaintext env vars or build args, `secrets.*` misuse | Only `secrets.GITHUB_TOKEN` (GitHub-issued, scoped, auto-expiring), passed via `env` to the gitleaks action; `permissions: contents: read` |
| `template.yaml` | Secret parameter defaults, secrets in Lambda environment variables | Environment variables hold only resource names and thresholds. The credential lives in SSM SecureString and is fetched at runtime; only the parameter **name** is in the template |
| `samconfig.toml` | Personal values | No `parameter_overrides`; personal settings go to the git-ignored `samconfig.local.toml` |
| `Makefile`, `scripts/claim_simplefin.py` | Credentials in commands or args | Token read via `getpass`; access URL written to SSM, never printed or written to disk |
| `.streamlit/config.toml`, `pyproject.toml`, `dependabot.yml` | Any credential | None |
| Terraform, `docker-compose.yml`, `Dockerfile`, frontend `.env` configs | — | **Not present** in this repo |
| `.env`, `*.pem`, `*.key`, credential files | Tracked now or ever | **Never committed** (checked across all history) |

## 3. Findings

### Critical / High / Medium
**None.**

### Informational (no action required)
| # | Location | Rule | Masked value | Assessment |
|---|---|---|---|---|
| I-1 | `tests/test_simplefin.py:39, 52, 63, 67, 69` · `tests/test_edge_cases.py:43, 57` | URL with embedded credentials | `http...efin` | **Intentional test fixtures.** Hosts are `*.example.org` (reserved by RFC 2606; can't resolve to a real service); usernames and passwords are dummies (`u`/`p`). Excluded from the hook via `--exclude-files '^tests/'` |
| I-2 | `README.md:80–81` | 12-digit AWS account ID | `1234...9012` | AWS's official documentation placeholder (`123456789012`). **Your real account ID appears nowhere in the repo or its history** (verified) |
| I-3 | Commit `6a6737b`, `samconfig.toml` (old revision) | Email address | `you@....com` | Placeholder `you@example.com` in a comment; removed in `75c0a7d` |
| I-4 | Commit messages (Tally commits) | Email + high-entropy string | `nore....com`, `ai/c...gPXs` | `Co-Authored-By` trailer (`noreply@anthropic.com`) and a `Claude-Session` link. The link points to your private claude.ai session, which requires your login, so it is not a credential |
| I-5 | Dependabot commit messages | Email + high-entropy URL | `supp....com`, `com/...ELOG` | GitHub support address and changelog links written by Dependabot |
| I-6 | `.pytest_cache/CACHEDIR.TAG`, `.ruff_cache/CACHEDIR.TAG` | High entropy | `8a47...bc55` | A standard fixed signature in cache folders; **untracked and git-ignored** |

## 4. Prevention hardening (added in `51ee8a0` and the next commit)
| Control | What it does |
|---|---|
| `.gitignore` expanded | `.env*` (keeps `.env.example`), `*.pem/*.key/*.p12/*.pfx/*.jks/*.crt`, SSH keys, `.aws/`, `credentials*`, `service-account*.json`, `.netrc/.pypirc/.npmrc`, `*secret*.json`, `access-url*`, `*.tfvars`, `*.tfstate*`, `.terraform/`, `cdk.out/`, `.aws-sam/`, **financial exports** (`*.csv/*.xlsx/*.ofx/*.qfx/*.qif`), editor and OS files. Verified with `git check-ignore` |
| Cached-but-ignored check | `git ls-files -ci --exclude-standard` returns nothing, so **no `git rm --cached` needed** |
| `.secrets.baseline` | detect-secrets baseline (empty); any new secret fails the scan |
| `.pre-commit-config.yaml` | Blocks a commit locally if it adds a secret, a private key, AWS credentials or a large file. Tested: a planted AWS example key was **blocked** |
| `make secrets-scan` | Part of `make validate`, so every local check includes a secret scan |
| CI `secret-scan` job | gitleaks on every push and PR, plus **full-history** scans weekly (Mon) and on demand |
| GitHub push protection | Already enabled: GitHub rejects pushes that contain known provider tokens |

## 5. Reproduce on your Mac (no Homebrew)
Run from `~/tally`, one command at a time:

```bash
# gitleaks: full history, values redacted
curl -sSL https://github.com/gitleaks/gitleaks/releases/download/v8.24.3/gitleaks_8.24.3_darwin_x64.tar.gz | tar xz -C /tmp gitleaks
/tmp/gitleaks git . --redact -v

# trufflehog: full history, verifies live credentials against their providers
curl -sSfL https://raw.githubusercontent.com/trufflesecurity/trufflehog/main/scripts/install.sh | sh -s -- -b /tmp
/tmp/trufflehog git file://. --results=verified,unknown

# plain git: search every commit on every branch for AWS key IDs and private keys
git log --all -p -G'(AKIA|ASIA)[0-9A-Z]{16}|BEGIN [A-Z ]*PRIVATE KEY'

# plain git: every file ever deleted (secrets are often "removed" this way)
git log --all --diff-filter=D --name-only --format='%h %s'

# plain git: sensitive filenames ever committed
git log --all --name-only --format= | sort -u | grep -iE '\.env|\.pem$|\.key$|credentials|tfstate'

# tracked files that should be ignored (should print nothing)
git ls-files -ci --exclude-standard

# turn on the commit hook (once)
make hooks
```

If `git ls-files -ci --exclude-standard` ever lists a file, untrack it **without deleting your
copy**: `git rm --cached <path>` (or `git rm -r --cached <dir>`), then commit.

## 6. If a secret is ever committed (playbook)
1. **Revoke or rotate first**, before cleaning history. Assume anything pushed to a public repo is compromised within minutes.
   - SimpleFIN access URL → disable the token in SimpleFIN Bridge, create a new setup token, `make claim`.
   - AWS access key → IAM console → user → Security credentials → **Deactivate, then Delete**; create a new key; check CloudTrail for use of the old key.
2. **Purge from history:** `pip install git-filter-repo`, then on a fresh mirror clone:
   `git filter-repo --replace-text <(echo 'LEAKED_VALUE==>***REMOVED***')` (or `--invert-paths --path <file>` to drop a file), then `git push --force --all && git push --force --tags`.
3. Ask GitHub Support to purge cached views and PR refs. Every collaborator re-clones.
4. Re-run §5 to confirm the value is gone.

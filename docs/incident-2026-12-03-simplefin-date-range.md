# Incident: first live sync rejected by SimpleFIN (2026-12-03)

**Impact:** the first production sync failed. No data was written, no sync state advanced, no
bad data to clean up. Time from failure to a fixed, redeployed sync: about 10 minutes.

## What happened
1. `make invoke` ran the first sync, which backfills history. The window was 61 days: a
   60-day backfill plus a 1-day end margin for clock skew.
2. SimpleFIN Bridge answered with an error in its `errlist`:
   `gen.api: Requested date range exceeds recommended range of 45 days.`
3. Tally treats `gen.*` errors as fatal (ADR-09), so the run raised `FatalProviderError` before
   advancing the sync state. The Lambda reported `FunctionError: Unhandled`, the errors alarm
   fired and the failure email went out: the alerting path worked as designed.

## Why it happened
The SimpleFIN protocol documents `start-date` and `end-date` but no maximum range. The
pre-launch review had flagged this as an open risk (R-02: "rate and date-range limits aren't
documented; watch the first `make invoke`"). The default backfill (60 days) and catch-up cap
(90 days) were guesses.

## Fix ([PR #11](https://github.com/Dito-84/tally/pull/11))
- `compute_window` clamps **every** request span to 45 days, whatever the settings say, so an
  old `samconfig` or a long outage can't reproduce it.
- Defaults: first-run backfill 44 days (44 + 1-day margin = 45); catch-up cap 44 days.
- The template's `InitialBackfillDays` now has `MaxValue: 44`, so a bad value fails at deploy
  time instead of at 07:00.
- 18 parametrized tests prove the span never exceeds 45 days, including with the old 60/90
  values.
- Docs: ADR-09 row, risk table, review R-02.

`gen.*` stays fatal: this error was exactly the kind of misuse that should stop a run.

## Trade-offs accepted
- 44 days of starting history instead of 60.
- An outage longer than ~44 days leaves a gap. Chunked backfill (several ≤45-day requests)
  would close it; not built, because the heartbeat alarm catches an outage within ~25 hours.

## Lessons
- Undocumented provider limits belong in the risk register *and* in a guard in code, not just
  a note to "watch".
- Fail-closed error handling plus "advance state only on success" made the failure harmless.

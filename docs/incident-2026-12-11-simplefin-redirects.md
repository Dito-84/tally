# Incident: daily sync failing on SimpleFIN redirects (2026-12-04 → 12-11)

**Impact:** on 7 of 8 days the 07:00 sync failed at least once; on 3 days (Dec 6, 7, 9) the
automatic retry failed too, so nothing synced that day. **No data was lost:** every successful
run re-fetches a 10-day overlap, so transactions from failed days arrived on the next success.
Alerting worked throughout: failure emails, the errors alarm and the heartbeat alarm all fired,
and the heartbeat cleared itself.

## Timeline (07:00 ET runs)
| Day | First attempt | Lambda retry (~2 min later) |
|---|---|---|
| Dec 4 | `TimeoutError: The read operation timed out` | ✅ |
| Dec 5 | `HTTP 307` | ✅ |
| Dec 6 | `HTTP 307` | ❌ heartbeat alarm |
| Dec 7 | `HTTP 307` | ❌ |
| Dec 8 | ✅ | — |
| Dec 9 | `HTTP 307` | ❌ heartbeat alarm |
| Dec 10 | ✅ | — |
| Dec 11 | `HTTP 307` | ✅ |

## Root cause
SimpleFIN Bridge intermittently answers `GET /accounts` with **307 Temporary Redirect**. The
pre-launch review (F-02) made the client **refuse every redirect**, because Python's `urllib`
would otherwise follow a redirect to any host and replay the `Authorization` header with the
bank-data credentials. Correct threat, over-broad fix: a same-origin redirect is safe.

A separate defect: a socket read timeout surfaces as a raw `TimeoutError`, which the client
didn't wrap or retry.

## Fix
- **Same-origin redirects only.** A redirect is followed only if it stays on `https`, the
  same host and the same port; anything else is refused. At most 3 hops, at most 2 visits
  to the same URL. Credentials are kept only on the same origin. Each hop is logged (host
  and path only, never the query string or credentials), so the next incident shows where
  SimpleFIN pointed.
- **One in-run retry** with a 5 s pause for transient failures: timeouts, network errors,
  3xx left after the redirect policy, 408, 429 and 5xx. 400/402/403 are not retried.
  Per-attempt timeout 45 s, so the worst case (2 × 45 s + 5 s) fits inside the 120 s Lambda
  timeout.
- `TimeoutError` is now reported as a `SimpleFinError` ("Timed out reading from …").

## Also fixed in the same change: low-balance noise
Two near-zero cash accounts appeared in every alert email. Low-balance alerts now fire when
an account first drops under the threshold and again only when its balance changes. The
marker is written only after the email is sent, and it is cleared when the account
recovers, so a later drop alerts again.

## Tests
18 new tests. They cover same-origin redirects keeping credentials; cross-origin,
downgrade and port-change redirects refused; redirect logs free of secrets; retry on
307/503/429/network/timeout; no retry on 400/403; the time budget; low-balance de-duplication,
change and recovery; and a **real TLS round trip** in which a local HTTPS server answers 307
and the client follows it with credentials intact.

## Lessons
- A security control needs a test against the provider's real behaviour, not only against
  the attack. The F-02 test proved "cross-host redirect refused" but nothing proved "the
  provider never redirects".
- The heartbeat alarm and the overlap window did their jobs: a week of flaky syncs cost no data.

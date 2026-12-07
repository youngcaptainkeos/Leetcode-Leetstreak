# Database egress reduction — November 19, 2026

## Implemented: dashboard reads and leaderboard aggregation

- `platforms.verified_daily_counts` groups eligible first solves in the database
  by account identity, platform and IST date. Results contain counts and identity
  fields rather than full Solve and User records repeated for every question.
- Account generation and exact Python casefold matching remain in place. Future
  dates, missing source handles and ineligible first-solve evidence remain excluded.
- Dashboards reuse those totals for period counts, streak input and activity chart.
  The incomplete-history flag uses a limited ID lookup instead of loading all solves.
- Legacy calendar queries for the dashboard activity chart are limited to seven days.
- Leaderboards automatically use the same grouped daily totals.
- No schema migration, score recalculation, balance write, provider request change,
  cache, or sync-schedule change is introduced by this patch.

## Validation and limits

Python compilation and `git diff --check` passed. No automated test suite or live
database comparison was run for this change. Correctness review covered IST date
conversion, account replacement, casefold matching, first-solve eligibility, and
the existing max-per-platform/day activity merge. Runtime parity and actual
egress savings are not yet measured.

The screenshot showed organization-wide usage across all projects; it cannot
attribute traffic to LeetStreak. Filter the Supabase usage report to this database
and inspect Shared Pooler Egress. Compare complete days after deployment, allowing
for the report's refresh delay. Do not infer a percentage reduction from code alone.

## Remaining work

- Measure which queries dominate traffic before selecting further changes.
- Consider short, correctly scoped server caches with mutation invalidation.
- Reduce routine sync reads of unchanged calendars, scoring snapshots and ledgers.
  Preserve immutable awards and recovery evidence; do not reprice historical scores.
- Firefox packaging work is separate and does not need to be released for these
  backend changes to benefit installed extensions.

## December 7 checkpoint — second reduction pass

Implemented:

1. Routine provider sync checks an existing scoring snapshot by ID only. Its
   recovery JSON is still fetched when actual reconciliation needs it. Missing
   snapshots are captured once under the existing account lock.
2. LeetCode persistence and shared acceptance ingestion read only incoming question
   identities (and supplied metadata identities). Incremental Codeforces proof
   checks read only incoming questions. Its persistence also includes the recent
   absence-check window when required, preserving missing-history/rejudgement
   handling. Full proof scans and real reconciliation retain their full-history
   reads. Metadata/evidence changes still trigger reconciliation.
3. Dashboard/leaderboard Codeforces balances are summed and rounded inside SQL.
   Only account IDs, generations and numeric totals are returned. Historical
   estimate reads select the numeric points column. The Python scoring writer
   and immutable recovery snapshots remain unchanged.
4. Dashboard and leaderboard responses have a bounded 15-second in-process cache.
   Authorization/profile visibility and membership discovery execute first.
   Keys separate databases, viewers, member sets, sort order, limits and IST dates.
   ORM flushes, bulk writes and commits invalidate cached results; dirty sessions
   bypass the cache. Responses are copied, and overlapping writes cannot repopulate
   an old cache generation. Authentication and scoring never use this cache.

Validation:

- 10 new focused read/cache tests passed, including query shapes, snapshot
  preservation, SQL/Python total parity, viewer/member isolation, TTL, bulk writes,
  rollback, unchanged incremental sync, and retaining older questions.
- 27 focused tests passed together: access controls, the new egress tests, and
  durable sync jobs.
- A broader scoring/ingestion suite reported 10 failures and 4 errors. Running
  those same suites from an isolated copy of the unchanged HEAD reproduced the
  same 14 failing/error test names. They are pre-existing and remain unresolved;
  this is not a clean full-suite result.
- A production READ ONLY transaction compared the available Codeforces locked
  balance (one row) with the existing Python arithmetic: exact match, no writes.

Operational limits:

- No schema migration, scheduled interval change, forced sync or historical
  repricing is part of this pass. No extension update is needed.
- Invalidation is immediate within one API process. Other processes and direct
  SQL edits expire within the 15-second TTL; there is no distributed invalidation
  service. Group authorization still runs on every request.
- Deployed commit and real daily Supabase egress must be verified independently.
  These query-shape checks demonstrate smaller reads, not a measured monthly bill
  reduction. Compare complete days for the specific project's Shared Pooler Egress.

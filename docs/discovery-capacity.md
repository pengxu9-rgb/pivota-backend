# External catalog retrieval budget

This is an opt-in guard on the external listing portion of agent v1 and v2 search. It grants no search or purchase rights. It adds no pools, schema changes, merchant traffic, durable copies of listings or background workers.

## Controls

| Backend setting | Default | Behavior |
|---|---:|---|
| `AGENT_DISCOVERY_BUDGET_ENABLED` | unset | Only `1` enables the guard. Independent of title, plain listing and gateway routing settings. |
| `AGENT_DISCOVERY_SEED_TOTAL_MS` | 1500 | 25–10000 ms from entry to the shared backend search handler. Earlier work consumes this time too. |
| `AGENT_DISCOVERY_SEED_MAX_INFLIGHT` | 4 | 1–64 admitted loads per process, subject to available pool capacity. No waiting queue. |
| `AGENT_DISCOVERY_DB_RESERVE` | 2 | 1–100 slots deducted from PostgreSQL's configured per-process pool maximum. Zero remaining slots denies new external loads. |
| `AGENT_DISCOVERY_SEED_PER_AGENT` | 2 | 1–64 per directly authenticated agent. Shared traffic uses the global cap described below. |
| `AGENT_DISCOVERY_SEED_REFRESH_MAX_INFLIGHT` | 1 | 0–32 refreshes within applicable caps. A refresh cannot take the last global foreground permit. |

Invalid numeric settings use the default. Out-of-range values are clamped. For a 20-slot pool and a two-slot reserve, four concurrent searches can each run at most four card builders. A two-slot pool with the default reserve admits no external work. Budget all instances, workers and overlapping revisions before sizing these limits. This is local admission control. It does not reserve server connections from other SQL, put a deadline on all search stages, limit every direct catalog reader or enforce buyer-level fairness.

A backend service identity can represent many buyers. Unidentified traffic, trusted internal identities and the gateway service IDs recognized by the backend voucher list (including its built-in service ID) all consume global slots without per-agent duplicate shedding. The gateway must rate-limit individual buyers using authenticated identity. Request headers, agent names in the payload and caller-provided buyer IDs have no say in backend admission. For direct agents, concurrent misses for the same scoped key are shed. Cache hits remain available at capacity.

## Failure and rollback contract

The title probe, ordinary SQL page, optional count, expansion and broadening share a monotonic deadline. Resolve-by-search and SDK delegation shorten this window to finish 100 ms before their caller timeout. Each admitted refresh gets the configured duration from scheduling. The guarded path omits unused counts and stops optional work after a timeout. The agent response uses its existing merged product count. Direct SQL callers can still request an exact count within the deadline. PostgreSQL bounds executing statements. Checkout of a connection has its own remaining-time cap. Transport and transaction cleanup can outlive those deadlines, and permits are held through cleanup.

Guarded incomplete pages can retain already checked products. Metadata and `route_health` expose `external_seed_incomplete=true` and `external_seed_budget_reason`. These are terminal signals for the current request. Never retry or infer an empty catalog from an incomplete page.

| Reason | `external_seed_skip_reason` | `external_seed_query_timeout` |
|---|---|---|
| `capacity`, `agent_capacity`, `duplicate`, `refresh_capacity` | `overloaded` | false |
| `pool`, `sql_timeout`, `deadline` | `query_timeout` | true |
| `build_incomplete` | `build_incomplete` | false |
| `unavailable` | `source_unavailable` | false |

Refresh denials only affect background metrics. A malformed surplus row can be dropped when the requested window is full and every build has finished. Its diagnostic counts survive cache hits. Short pages with build exceptions, transient failures, deadlines and other incomplete loads never warm the protected cache. Protected misses do not trigger an immediate repeat load. A title probe that spends its time acquiring a connection, starting its transaction or setting up SQL skips ordinary recall even with the budget off.

For protected multi-term queries containing at least three literal ASCII alphanumeric tokens and no backslash, ordinary recall omits redundant phrase and compact matches. Each match already contains a searched token. Existing JSON recall fields, ranking and serving checks are unchanged. The fixed active status predicate allows a generic plan to consider active-only indexes. Check actual plans and latency in staging.

Budget activation starts a cold cache. Keys separate protected pages by agent, origin and requested window. Factor higher cold-miss rates and the refresh cap into initial load tests. Compare both cold and steady-state cache hits, duplicate shedding, partial results and latency with the same traffic mix. Disable only the budget setting and drain old revisions to roll back. The original unguarded path can spend time on retries again.

## Guarded latency diagnostics

A guarded ordinary read can also drop longer literal terms when the same OR already searches every field for one of their substrings. Only a completed, empty, offset-zero read without a count can skip an equivalent expansion. The generated predicates and all their values must be identical within one admitted load. Query rank and positive page size cannot change that empty result. Different JSON scope, filters, markets or seller gates still require a separate read. The comparison state is never logged or shared across requests.

A malformed database page or a failed title build cannot trigger another SQL pass. Already verified cards may be returned. A capped title prefix that loses a card to a build error and cannot prove a next page remains incomplete. A valid title miss can still run ordinary recall. Turning on the title probe alone retains the unguarded fallback behavior on a slow statement.

Guarded searches can report the following optional fields under `metadata.route_health`.

- `external_seed_timing_ms` records integer milliseconds for `pool`, `setup`, `title_sql`, `page_sql`, `count_sql`, `title_match`, `expansion`, `broadening`, `build` and `filter`. Expansion and broadening include their SQL and setup time. Do not sum these fields. Standard search filters the combined candidate set. Fast search times its external supplement separately. A zero can also mean under one millisecond.
- `external_seed_timeout_phase` identifies `pool`, `setup`, `title_sql`, `page_sql`, `count_sql`, `title_match`, `build` or `deadline`. An in-flight statement timeout reports `sql_timeout` even if it spent the remaining budget. Permission and programming errors containing the word “timeout” still surface as errors.
- `external_seed_expansion_skipped_equivalent=true` records an avoided duplicate read.

## Evidence required before activation

1. Controller confirms serving revision, normalized pool limits, peak revision counts and source permissions. Use [the metadata queries](discovery-capacity-evidence.sql) in a fresh read-only session if separately authorized. A missing relation, invalid index or stale statistics requires investigation. Row counts are estimates. Application queue latency must be measured in the application.
2. On isolated staging, compare off and on at equal load. Trace pool wait, statement time, expansion, builder failures and end-to-end latency separately. Inspect `external_seed_pool_wait_ms` and `catalog_upstream_fallback_total` with reasons prefixed by `seed_load_` or `seed_refresh_`. Check the rate of shed work even when the primary source produced usable products.
3. Include rare, common and absent terms, exact variants, blocked sellers, slow SQL, cold caches, cancellation, background refresh and concurrent synthetic identity and checkout transactions. Check p95 and p99 and verify no policy or correctness regression. A synthetic pool test cannot establish the production checkout latency budget.
4. Review with the controller before any rollout. This change depends on the shared search code in #3236. No activation is bundled. Only merge-triggered main deployments are eligible. Search controls must pass on the actual signed-in host before running any larger live benchmark.

## Collecting controller evidence

For an approved runner that expects one SELECT and one text column, use [the controller query](discovery-capacity-controller.sql) with the output prefix `DISCOVERY_CAPACITY`. Review the exact file digest before execution. It reads system catalogs and aggregate connection statistics. It excludes customer rows, query strings and index expressions. Verify the snapshot reports read-only mode, the expected server and timeouts, and a complete set of rows. Expect one snapshot plus the stated counts for relations, seed indexes and visible client groups. An absent table, stale statistics or a truncated result cannot support a capacity decision. Check partition children separately if any relation is partitioned.

The runner owns the read-only transaction, limits and rollback. The current controller launcher uses a 20-second statement timeout and a 2-second lock timeout. The separate manual psql script uses 2 seconds and 250 milliseconds. Review the applicable limits with the database owner before running either. This file grants no production access.

When planning pool capacity, multiply each serving revision's instance cap by its process count and independently initialized pools on the same primary. Check service caps, tagged revisions, rolling overlap, synchronous connections held after startup, direct clients, jobs, maintenance and reserved connections. A separate secret name does not imply a separate database server. Collect pool wait and holder duration for individual workloads even when database-wide CPU and connection metrics are low.

Use the [offline fleet budget](discovery-fleet-budget.md) to compare service caps, tagged revisions, overlapping jobs and reserved slots across a single physical PostgreSQL server.

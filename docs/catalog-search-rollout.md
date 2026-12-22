# Catalog discovery rollout

The initial release leaves all backend settings unset. Deployed defaults preserve the existing retrieval, count and response fields. The settings are independent. They grant no agent access and do not enable purchasing.

| Backend web setting | Default | Change with value `1` | Verification |
| --- | --- | --- | --- |
| `AGENT_EXTERNAL_SEED_TITLE_PROBE_ENABLED` | Off | Try a small active-title page before broad external retrieval. A high-confidence page can reduce alternative results. | Compare exact listing matches, broad recall, database wait and cancellation rates by query type. |
| `AGENT_EXTERNAL_SEED_WORD_RANK_ENABLED` | Off | Sort external listings by how many of the shopper's words they name, then by recency, before the row limit cuts them. Filters do not change. A search without a recognised brand reads titles and addresses first, and makes the full read only when that cannot fill the page. | Time whole searches off and on at production size, under both a fresh and a reusable (generic) query plan. No search may lose its answer to a timeout. Then compare results on the same searches. |
| `AGENT_V2_PUBLIC_SEED_LOOKUP_ENABLED` | Off | Allow a clean listing URL and matching domain in eligible v2 search results. | Confirm absence on inactive, excluded, stale, ambiguous, private or attributed links. Test the gateway setting separately. |
| `SEARCH_LIVE_LOOKUP_ENABLED` | Off | Send a listing's store page and the store's number of every option (`live_lookup`) to a v2 search that sets `include_live_lookup`, so the caller can check an overdue listing with the store. No stored price or stock is sent. The v1 search response carries the numbers without the page. | Confirm nothing changes for a search that does not ask, and absence for an excluded seller, a listing blocked for any reason but age, more than ten options, or an option without one number of its own. |

## Behavior

An eligible title lookup uses the requested page window, checks variant and brand evidence after product construction, and keeps a separate cache key. Large windows, explicit category, price, stock and beauty constraints retain normal retrieval. A title miss may fall through to ordinary retrieval. The title query receives at most 350 ms and a third of the initial SQL allowance, with the elapsed time charged to that stage. This is a per-stage budget. It does not bound the whole request.

PostgreSQL reads use an isolated task with independent pool checkout. After checkout, the server enforces the SQL deadline and the transaction rolls back on exit. Pool exhaustion on the optional lookup stops expansion and immediate retry. On the opted-in path, incomplete pages are kept out of the search cache. Unavailable or stale exclusion evidence suppresses the optional listing fields even when the broader seller rollout is disabled. A plain URL is only for listing lookup. It never replaces an attributed destination, a live stock or price check, or a purchase grant.

A transient credential failure retries once. A second busy lookup retains HTTP 503, `TEMPORARY_UNAVAILABLE` and `Retry-After`, with `detail.code=CATALOG_BUSY` to identify that access was never established. Other database contention does not carry this marker. An unclassified credential lookup failure stays closed.

## Release and rollback

1. Review against current main, then use the approved merge-triggered backend deployment first. Keep every setting off. Confirm the gateway can distinguish the credential marker before opting into any new sources. Compare a signed-in baseline with the deployment.
2. Before any title trial, verify the serving database's actual active-title trigram index and fallback expressions, validity and query plans. Migration 270 records historical definitions and is disabled. This change runs no DDL. Observe broad, high-cardinality and empty searches separately from exact-title hits.
3. Test one setting at a time under the controller's approved plan. Publication of the plain URL is a separate product decision and affects direct v2 responses as well as eligible gateways. Old gateway revisions must be drained before it is enabled.
4. To withdraw listing fields, disable the corresponding gateway setting first to move readers off the enabled cache. Disable backend listing fields next. Withdraw title probing independently. Observe old revisions and cached answers through removal. Roll back code only through a reviewed pull request and the workflow triggered by its merge to main.

See [default response and rollout tests](../tests/test_external_seed_title_page.py), [PostgreSQL probes](../tests/test_external_seed_serving_currency_postgres.py), [exclusion tests](../tests/test_agent_v2_seed_lookup.py) and [authentication diagnostics](../tests/test_catalog_auth_diagnostics.py).

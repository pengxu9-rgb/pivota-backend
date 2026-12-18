# SHOPLINE UCP Bulk Feed lane

This job reads the snapshots a source grants Pivota under the UCP Bulk Feed (common.feed and catalog.feed) and keeps a copy of them in tables of their own in the backend database. It enrolls no merchant, writes no seed, offer, catalog product or public row, claims no live stock and invokes no checkout. Nothing that serves buyers reads the copy (ADR-031 Amendment 3 item 7; `tests/test_shopline_feed.py` fails when another module names the tables). A product found in the copy still needs seller admission and the seller's live answer before any buyer sees it.

## Modes

`SHOPLINE_FEED_LANE` on the job decides what every command may do:

| Value | Effect |
|---|---|
| `off` (default; also any value other than the two below) | every command (`discover`, `sync`, `watch`) refuses with `lane_off` |
| `shadow` | fetches, verifies and counts; writes poll state and counts only (`public.ucp_feed_polls`), no record or merchant row |
| `on` | writes the copy (`public.ucp_feed_snapshots`, `ucp_feed_records`, `ucp_feed_merchants`) |

Moving from `shadow` to `on` ignores what shadow saw and fetches every snapshot again. Stop the job (or set `off`) to suspend ingestion; withdraw the gateway's feed profile with its own flag.

## The terms block

A source config without a `terms` block refuses to run, in every mode and for `discover` too:

```json
"terms": {"grant": "terms-record:<id>", "keep": true, "keep_prices": true, "scope_markets": ["US", "CA"]}
```

- `grant`: the reference of the written terms record (ADR-031 Amendment 3 item 4). The record itself is not in this public repository.
- `keep`: the copy may be kept. `on` refuses with `terms_forbid_keep` when it is false; `shadow` still counts.
- `keep_prices`: false unless a source's terms allow it (the default for every source). When false, `price_range`, `list_price_range` and each variant's `price`, `list_price`, `unit_price` and `availability` are removed after validation and before anything is written. The SHOPLINE example sets it true (owner decision of 2026-12-18: allowed unless SHOPLINE's terms forbid it). **A kept price is never purchase truth**: the feed is point-in-time, and the seller's live answer decides price and stock; checkout totals come from the merchant.
- `scope_markets`: the countries the grant covers. A catalog feed whose `context.address_country` is outside them is not kept (`out_of_scope`), and a copy already held of it is retired.

## Common Feed configuration (default)

Start from `docs/shopline-feed.example.json` and replace the example hosts, ids and fields. The configuration comes from a trusted operator. Each partner, entitlement and configuration uses its own `source` id: a changed configuration is refused (`source_configuration_changed`) so old data cannot be reassigned.

To change a source's configuration on purpose: set the lane `off`; either give the new configuration a new `source` id (the old source's rows stay until deleted), or delete the old source's rows (`ucp_feed_records`, `ucp_feed_merchants`, `ucp_feed_snapshots`, then `ucp_feed_polls`, each `WHERE source = '<source>'`, as a gated one-off with its own go) and run with the new configuration; then turn the lane back on. Editing the stored `contract` hash by hand is not a reset: it would reassign the old rows to the new configuration.

- `ucp_version`: the one UCP version literal (`draft` by default, or a released `YYYY-MM-DD`). Documents of any other version are refused. Keep it equal to the gateway's `UCP_FEED_PROFILE_VERSION`; the job refuses (`profile_version_mismatch`) when that variable is set on the job and differs. The draft is used because the partner requires it.
- `UCP_FEED_PROFILE_URL` must equal the config's `agent_profile` on the job, and the gateway serves that profile (`UCP_FEED_PROFILE_ENABLED=1`).
- Signing: the backend signs the one feed-list GET with the existing UCP signer (`services/ucp_request_signing.py`, PR #3174) and its env names `UCP_AGENT_SIGNING_PRIVATE_KEY`, `UCP_AGENT_SIGNING_PUBLIC_JWK`, `UCP_AGENT_SIGNING_KEY_ID`, from the runtime secret store. The job refuses to sign unless its key matches the profile it serves. Recommended before production: a separate key for the feed profile (see Not yet).
- `file_hosts`: the exact approved manifest and file hosts. `require_digest` (default true) refuses a manifest whose files lack a `digest`; a digest is an RFC 9530 dictionary and its `sha-256` member must match.
- `max_skipped_ratio` (default 0.01): malformed records are skipped and counted by reason; a snapshot with more than this share skipped is refused.
- `limits` (optional): per-poll caps on `files`, `records`, `compressed_bytes`, `decompressed_bytes`. A feed that meets a cap fails (`poll_cap_*`); later feeds wait for the next poll.
- `merchant` and `catalogs`: a Merchant Feed extension (synthetic in the example; its name, fields and serialization need SHOPLINE's confirmation) and, per catalog feed, a fixed `merchant_id` or a `merchant_field` path. A product whose merchant the merchant feed does not list is skipped (`unknown_merchant`); a merchant the merchant feed drops has its products deleted from every active snapshot. Without the configured merchant feed in the list, every feed of the source is retired.
- Database: `DATABASE_URL` (the backend database), a direct connection or a session-mode pool. The per-source advisory lock is held by the session for the whole poll; a transaction-mode pooler (PgBouncer `pool_mode=transaction`) would release it on another server connection and let polls overlap. Parquet needs `pyarrow` in the job image; it is not in `requirements.txt`, and a Parquet feed without it fails with `parquet_requires_pyarrow`.

## Direct SHOPLINE US adapter

Set the config field `adapter: "shopline_direct"`. The example in `docs/shopline-direct.example.json` intentionally has a blank grant and cannot run. Keep the lane off pending registration, written terms and sandbox confirmation. The fixtures are synthetic rows shaped like SHOPLINE's sample, on reserved `.example` hosts. The API host is the config field `api_host` (a lowercase DNS name, not an IP, not one of `file_hosts`; HTTPS on 443). No live response format or response headers have been verified.

1. Check our published feed profile and signing key. Sign a fresh GET to `https://{api_host}/v1/merchants`. `discover` checks the roster and returns only a count and the market.
2. Read the entire Merchant Feed before staging or retiring anything. Each row supplies `merchant_id`, `name`, `domains[]`, `ucp_profile` and `product_feed_url`. Require the HTTPS profile host to belong to the domains. Keep that host as the merchant seller domain. Never fetch merchant profiles. Duplicate merchants or ambiguous feed paths refuse the roster.
3. Fetch the supplied URL for each merchant, one at a time. Only the exact `https://{api_host}/v1/markets/US/stores/{store_id}/products` path receives a fresh signature. The store ID comes from the URL. An explicit store ID must agree. Other download hosts require exact approval in `file_hosts` and receive no agent headers. Redirects are refused. Never put signed object URLs into config or logs.
4. Bind products to the parent merchant and validate US/USD prices. Product page hosts must belong to that merchant. The feed key hashes the merchant, domain set, profile and API store URL or CDN host. Rotating CDN object paths and query tokens preserve the binding. Separate stores may reuse product IDs. The copy retains native product and variant bodies subject to the price terms.
5. Configure each encoding as `jsonl` or `jsonl.gz`. Both responses are assumed to be complete files. The copy requires a matching SHA-256 `Content-Digest` of the raw bytes and a timezone-aware `Last-Modified` for ordering. These are local safeguards pending confirmation. Shadow and discovery can inspect files without a digest with `require_digest: false`. A supplied digest is always verified. Shadow counts alone do not establish freshness.
6. Reject malformed, duplicate, corrupt or stale snapshots. Empty files require explicit `allow_empty: true` and a verified digest. A valid full roster retires absent bindings. A failed product file retains that store's last copy while other stores update. Every poll rereads the roster and product files, even when the roster is unchanged. Default `interval` is `P1D` pending agreement. The existing limits, retry backoff, source lock, staging and cleanup apply. Budget at least one file per merchant plus one for the roster.

Confirm the actual response envelopes, URLs and permitted hosts, auth, market, stable merchant and store identifiers, digest and generation metadata, full snapshot and withdrawal semantics, limits and timing with SHOPLINE before activation. A manifest, redirect or paginated response needs separate validation. No adapter selection, registration, schema application, scheduled sync, seller admission or payment change occurs on deployment.

## Migration 335 (apply before leaving `off`)

`db/migrations/335_ucp_feed_copy.sql.disabled` creates `public.ucp_feed_polls`, `ucp_feed_snapshots`, `ucp_feed_records` and `ucp_feed_merchants`. It is hand-applied, as a gated one-off with its own go, with `scripts/ops/apply_parted_migration.py` (dry run by default; `--apply`), after the PR is deployed. Until it is applied the job refuses with `feed_tables_missing`. The job runs no DDL. The reverse is `db/migrations/down/335_ucp_feed_copy_down.sql` (drops the copy; set the lane `off` first).

## How a Common Feed poll works

1. Read our feed profile and the Business Profile; the feed-list endpoint must equal the approved `list_endpoint`. Only the feed-list GET is signed; manifests and files carry no credential. Every connection is HTTPS, pinned to a checked public address, with no redirects, and the TLS context of `services/pinned_fetch` (certifi, TLS 1.2 minimum).
2. Each configured feed stands alone. One that fails (bad entry, digest, Retry-After, stale `generated_at`, duplicate id, too many malformed records, a cap, a connection or TLS error (`transport_*`), a corrupt or unreadable file, a value the database refuses) keeps its last copy and is reported with a code, while the other feeds, retirements and merchant withdrawals still apply.
3. In `on`, a new snapshot is written in batches under a new snapshot id; the active pointer flips in one short transaction (an older snapshot never replaces a newer one); the replaced snapshot's rows are deleted in batches. Each batch is its own transaction with a 30 s `statement_timeout` and 3 s `lock_timeout`. Ids a dead poll left behind, and a replaced snapshot whose delete failed after the flip (logged `old_snapshot_cleanup_deferred`), are deleted at the start of the next `on` poll; a `shadow` poll leaves them, since nothing reads rows outside an active pointer. A per-source advisory lock prevents overlapping polls. Merchant withdrawals are re-applied against the active merchant snapshot on every `on` poll, a `304` one included, so a withdrawal a failed poll did not finish is finished by the next.
4. The next poll is scheduled from the advertised `interval` only after a poll in which every feed succeeded; otherwise after 300 s, or a longer `Retry-After` (capped at 24 h, logged as `retry_after_capped`). The list's `ETag`/`Last-Modified` are kept only after a full success and only as visible ASCII; a `304` with `Retry-After` is `unchanged` and waits at least that long. `generated_at` is stored as the parsed instant (microsecond precision), so a value with more fractional digits compares the same on every poll.

Kept per product: source, feed, snapshot, market and currency (from the snapshot `context`), merchant id, seller domain (NULL until SHOPLINE provides a join), product id, variant ids, GTINs where given, title, plain-text description (`description.plain`, else stripped `html`, else `markdown`), and the record body (without prices when `keep_prices` is false). Supplemental overlays, delta streams and calendar-month intervals are refused. Limits: 8 MiB per control document, 128 MiB per file, 1 GiB expanded per file, 4 MiB per JSON line, 10,000 blank lines per JSONL file, 128 MiB declared per Parquet row group, plus the per-poll caps. A non-finite number (`1e400`) skips its record (`bad_number`).

## Job commands

From the backend root, with the partner configuration in `$FEED_CONFIG`:

```sh
SHOPLINE_FEED_LANE=shadow python -m jobs.shopline_feed discover "$FEED_CONFIG"
SHOPLINE_FEED_LANE=shadow python -m jobs.shopline_feed sync "$FEED_CONFIG"
SHOPLINE_FEED_LANE=on python -m jobs.shopline_feed watch "$FEED_CONFIG"
```

`discover` makes one signed inventory read and prints feed metadata without manifest or file URLs. A failed command exits nonzero with a short code; no URL, record, credential or database detail is printed.

## What SHOPLINE must provide for Common Feed discovery

The sandbox Business Profile and exact HTTPS feed-list URL; CDN hostnames; market feeds (country, language, currency each); file formats and sizes; the written terms (fetch, keep, keep prices, scope, withdrawal, retention) for the terms record; polling policy; registration of our feed profile URL; one Merchant Feed and one Product Feed sample, including the stable merchant join field, how a merchant withdrawal appears, and each merchant's selling domain (the seller-domain join); the live lookup endpoint for the same product and variant ids; confirmation of the draft version.

## Not yet

- Search or serving: no reader of the copy exists, and none may be added without an owner decision (ADR-031 Amendment 3 item 11).
- A separate signing key for the feed profile (recommended, so the buyer-facing MCP key is not reused).
- Parquet is an enable-blocker for production: a row group's declared size is checked before it is read, but the declaration comes from the file, and pyarrow decodes a whole row group or page at once. Before a Parquet feed is turned `on`, read Parquet in a separate process with a memory limit (or confirm with SHOPLINE that only JSONL is served).
- A Cloud Run job and scheduler; the seller-domain join; ADR-031's feed-profile read, suppression records and age limits.

## Offline verification

```sh
python -m pytest -q tests/test_shopline_feed.py tests/test_shopline_feed_direct.py tests/test_ucp_request_signing.py tests/test_pinned_fetch.py
DATABASE_URL=postgresql://postgres@127.0.0.1:5432/shopline_feed_test python -m pytest -q tests/test_shopline_feed.py tests/test_shopline_feed_direct.py tests/test_shopline_feed_postgres.py
```

The database cases apply migration 335 to a throwaway database whose name carries `_test` or `dialect_check`, and skip without one; the Postgres dialect gate runs them through `tests/test_shopline_feed_postgres.py`. The fixtures generate temporary keys and intercept all partner requests locally. No live credentials are needed.

References: [Common Feed](https://ucp.dev/draft/specification/common/feed/), [Catalog Feed](https://ucp.dev/draft/specification/shopping/catalog/feed/), [UCP signatures](https://ucp.dev/2026-04-08/specification/signatures/).

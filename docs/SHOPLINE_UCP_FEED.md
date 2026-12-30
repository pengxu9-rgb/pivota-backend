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

Set the config field `adapter: "shopline_direct"`. The example in `docs/shopline-direct.example.json` intentionally has a blank grant and cannot run. Keep the lane off pending registration, written terms and sandbox confirmation. The fixtures are synthetic rows shaped like SHOPLINE's sample, on reserved `.example` hosts. No live response format or response headers have been verified.

Configuration (besides `source`, `ucp_version`, `agent_profile`, `terms`, `limits`):

- `api_host`: the partner API host. A lowercase DNS name, not an IP literal, not one of `file_hosts`; HTTPS on 443 is implied. It is configuration, never code.
- `file_hosts`: the exact approved download (CDN) hosts, lowercase DNS names with no trailing dot. They never receive agent headers.
- `merchant_encoding`, `product_encoding`: `jsonl` or `jsonl.gz`. A UTF-8 byte order mark at the start of a file is accepted.
- `interval` (default `P1D`); `max_hold` (default `P7D`, must exceed `interval`).
- `max_merchants` (default 10000): the roster's own row cap, independent of the per-poll file budget.
- `max_bad_roster_ratio` (default 0.05): the share of refused roster rows above which the whole roster is refused.
- `require_digest` (default true; false only for `shadow` and `discover`); `allow_empty_roster`, `allow_empty_products` (default false; the old `allow_empty` key is refused).
- Each file (roster or one store's products) is read up to 128 MiB, and never past the poll's remaining `compressed_bytes`.

How a poll works:

1. Check our published feed profile and signing key. Sign a fresh GET to `https://{api_host}/v1/merchants`. `discover` reads the roster and returns only the count of valid merchants, the market and refused-row counts by code.
2. Read the entire roster before staging or retiring anything. Each row supplies `merchant_id`, `name`, `domains[]`, `ucp_profile` and `product_feed_url` (and may supply `store_id`). The HTTPS profile host must be one of the domains; it is kept as the seller domain. Merchant profiles are never fetched.
3. A malformed or conflicting row is refused alone and counted by code: bad JSON (`row_bad_json`, `row_duplicate_json_key`), a bad field, or a merchant id, product file path (without its query) or domain (lowercase, no trailing dot, one `www.` dropped; the profile host is one of the domains) that another row also claims (`conflicting_merchant_id`, `conflicting_path`, `conflicting_domain`: every row of the clash is refused, none wins by order). One exception, the incumbent: when exactly one row of a domain clash has a binding (merchant id, domains, profile, product file path, store id) unchanged from a held store copy, the other rows are refused alone (`conflicting_held_domain`) and the incumbent is processed as usual; two new rows sharing a domain are both refused. This applies to domain clashes only: a newcomer row that shares the incumbent's merchant id or product file path still refuses both rows (counted under the first clashing key: `conflicting_domain`, `conflicting_merchant_id` or `conflicting_path`), and the incumbent's copy is then held until `max_hold`. The refused row's merchant is not withdrawn: its held store copy stays as it was (neither retired nor refreshed, so `max_hold` still retires it). Its held roster row is carried into the new roster copy with the time it was last seen as a valid row (never refreshed by being carried), and while carried it claims every one of its domains: a valid row that claims one is refused too (`conflicting_held_domain`). Once the row was last seen valid more than `max_hold` ago it is no longer carried and its claim lapses. A refused row whose merchant id cannot be read protects no one: a held merchant that no row names is dropped as usual (the whole roster is still refused above `max_bad_roster_ratio`). `shadow` applies the same rules against the held copy (read only), so it reports the refusal codes `on` would. When each row was last seen valid, and its domains, are kept in poll state as one-way 64-bit keys (no ids or domains). Only an `on` poll that accepts a roster writes this memory; it is kept across mode changes (`shadow` reads it and passes it on unchanged), so toggling `on`/`shadow` neither re-dates nor drops a carried row. A held row with no saved memory (a poll that died before saving it, or a roster copy written before this rule) is not carried: fail closed, its merchant's row is dropped and its store copy follows the usual rules.
4. The whole roster is refused (and nothing is retired by it) for file-level problems: digest, size, encoding, more rows than `max_merchants`, empty without `allow_empty_roster`, more than `max_bad_roster_ratio` of rows refused, an older `Last-Modified` than the held copy, or the same `Last-Modified` with different bytes.
5. An accepted roster retires every held store it does not keep. A store's binding is the merchant id, domain set, profile, product file URL without its query, and store id: a rotated query ticket keeps the copy; a new path is a new binding, and the old copy is retired, never moved to another merchant.
6. Fetch each store's file, one at a time. Only the exact `https://{api_host}/v1/markets/US/stores/{store_id}/products` path receives a fresh signature; the store id comes from that path, and an explicit `store_id` must agree. Other hosts need exact approval in `file_hosts`. Redirects are refused. Signed object URLs never go into config or logs.
7. Every product must carry `url` on one of its merchant's domains; an explicit `merchant_id` or `store_id` in the product (or its `metadata`) must match the binding. Prices must be USD. A file that fails any check, or has any unreadable line, is refused whole and the store keeps its last copy while other stores update. Empty product files need `allow_empty_products` and a verified digest.
8. The copy requires a matching SHA-256 `Content-Digest` of the raw bytes and a timezone-aware `Last-Modified` for ordering (local safeguards pending confirmation). A file with the held `Last-Modified` and digest is unchanged: not rewritten, but counted as refreshed.
9. Stores are tried least recently attempted first: never attempted first, then the oldest attempt. Every try is recorded (in poll state, in both modes), success or failure alike, so a store that failed goes behind every store not yet tried. When the poll's file budget runs out mid-roster, the stores not reached are counted as `deferred`. With B stores fitting one poll's budget, every store is reached within ceil(stores / B) polls, however many others fail.
10. A store whose processing raises an error the lane does not expect (a bug on that store's data) fails that store only (`unexpected:<class>`, logged as `store_unexpected_error` with no URL or data); its never-active staged snapshot is discarded as on any other failure, and the poll goes on, so its rotation record is saved. An unexpected error reading the roster still ends the poll (expiry runs; see 12).
11. Backoff: only a refused roster, an error that ends the poll, or a deferral schedules the next poll after the short backoff (300 s, or a longer `Retry-After`). Stores that fail alone are reported (`partial`, `failed` count, a code per store) and keep their copies; the next poll comes at the normal `interval` (or a longer `Retry-After`).
12. On every `on` poll, whatever the roster did, any held copy (store or roster) not published or re-verified within `max_hold` is retired (`expired`), so a stuck roster or store cannot keep old content or prices. This runs in its own transactions after the poll's work, and also when the poll raises (our own profile unreachable, a database error, `source_configuration_changed`); a failure of the expiry itself is logged (`max_hold_expiry_failed`) and raised after the poll state is written (or, when the poll had already raised, the poll's own error is raised). It applies to the direct adapter only; the Common Feed lane is unchanged. A cancelled poll (the task cancelled, or the process killed) skips expiry until the next poll.
13. Poll state grows with the roster: about 1.3 KB per merchant at the 64-domain cap (rotation record plus roster memory), rewritten on every poll. Keep `max_merchants` at or below 100000.

No adapter selection, registration, schema application, scheduled sync, seller admission or payment change occurs on deployment.

## Agent-scoped `download_url` delivery (Chance AI pilot)

For per-Agent SHOPLINE authorization (one isolated authorized copy per Agent, grant, and market), configure `adapter: "shopline_direct"` with `delivery: "download_url"`. Start from `docs/shopline-chanceai.example.json` — all settings ship disabled by default (`grant: ""`, `keep: false`, `keep_prices: false`, `latest_full_guaranteed: false`, `SHOPLINE_FEED_LANE=off`).

Additional configuration and invariants:

- **Agent identity and namespace isolation**:
  - `agent_slug`: lowercase identifier (`^[a-z][a-z0-9_-]{0,39}$`, e.g. `chanceai`).
  - `source`: must match `shopline-us:<agent_slug>:<env>` (e.g. `shopline-us:chanceai:sandbox`). The `shopline-us:` namespace is reserved exclusively for `download_url` configs and refused by legacy `direct`, Common Feed, and the gateway's legacy global `RECALL_SHOPLINE_SOURCE` setting.
  - `agent_profile`: must match `https://<host>/.well-known/ucp-agent-feed/<agent_slug>` (no query or fragment) and must match the CLI pin `UCP_FEED_PROFILE_URL` and `UCP_FEED_PROFILE_VERSION`.
  - The verified `agent_profile` is recorded in `public.ucp_feed_polls.validators.agent_profile` so the gateway can verify exact Profile-to-source binding on every search read.
  - Each accepted roster snapshot atomically commits its exact `authorized_feeds` list in `ucp_feed_snapshots.context` inside `Store.flip()`, so concurrent readers can never join a new roster to a superseded store feed before retirement or after an interrupted poll.
  - Store-level failures in `on` mode atomically persist `last_attempt_failed: true` on the store's `ucp_feed_snapshots.context` (`Store.mark_feed_failed`), which survives budget deferrals until a later successful `Store.flip()` or verified unchanged `Store.touch()` clears it.
- **Two-hop signed API -> unsigned file download**:
  - Hop 1 (Merchant Feed API): signed RFC 9421 ES256 `GET` to `https://{api_host}/v1/merchants` carrying `UCP-Agent: profile="<agent_profile>"`. Parses one download URL from a bounded (16 KiB) control response (plain text, JSON string, or explicitly configured top-level `download_url_field`; duplicate JSON keys, multi-URL or paginated envelopes are refused).
  - Hop 2 (Merchant File): unsigned `GET` to the returned HTTPS URL on an approved `file_hosts` entry (never `api_host`, no redirects, pinned public IP, no `UCP-Agent`/`Signature` headers).
  - Hop 3 (Product Feed API): each merchant row's `product_feed_url` must be on `api_host` with exact path `/v1/markets/US/stores/{store_id}/products` (optional query tickets are supported in `download_url` mode, covered by `@query` in the RFC 9421 signature, excluded from logs and poll state, and excluded from `Merchant.binding` so rotating tickets keep store identity).
  - Hop 4 (Product File): unsigned `GET` to the returned HTTPS URL on `file_hosts`.
- **Transfer integrity, ordering, and replay protection**:
  - API control headers are kept strictly separate from file headers. Any supplied `Content-Digest` is verified; without one, `jsonl` requires a verified `Content-Length` (`length_verified`), and `jsonl.gz` verifies end-to-end gzip integrity and record parsing.
  - `max_bad_roster_ratio` must be `0` in `download_url` mode (no partial roster acceptance).
  - `snapshot_order`: `"last_modified"` requires a valid `Last-Modified` on every file and enforces monotonic order. `"latest_full"` requires explicit `terms.latest_full_guaranteed: true` before writing, uses serialized DB observation time under the source advisory lock, and STILL enforces monotonic `Last-Modified` order whenever a file supplies `Last-Modified`: both `origin_modified` and `origin_digest` are persisted atomically on the snapshot row's `context` inside `Store.flip()` and `Store.touch()`, so the high-water mark survives a crash before `Store.finish()`, advances on unchanged bytes with a newer date, persists across retirement and reappearance of the same binding, and refuses changed bytes that omit `Last-Modified` after a dated snapshot was recorded. For genuinely undated files (never supplying `Last-Modified`), byte-level CDN replay cannot be distinguished from a legitimate catalog revert — confirm monotonic `Last-Modified` or snapshot versioning (or written latest-full semantics) with SHOPLINE before activation.
  - **Conservative empty-file rule**: `allow_empty_roster` and `allow_empty_products` default to `false` and STILL require a verified `Content-Digest` on empty files so a truncated or unintended 0-byte CDN response cannot trigger mass withdrawal.
- **Optional descriptions and validated PDP/variant links**:
  - Product and variant `description` may be omitted, `null`, `""`, or `{}` in `download_url` mode; malformed nonempty values (e.g. integers, bare strings, unknown keys) are refused.
  - Original product `url` and any variant `url` must be HTTPS on one of the merchant's `domains[]`, preserving valid query parameters and `#fragment`.
  - **Seller-bound PDP host aliases (future)**: SHOPLINE has not confirmed whether every PDP host appears in `domains[]`. Arbitrary domains are never accepted. If SHOPLINE later uses distinct PDP host aliases, they must be bound explicitly per seller (either listed in the merchant's signed `domains[]` roster entry or in an operator-verified per-merchant alias allowlist keyed by `(source, merchant_id)`), never via global wildcard or unverified redirects.

### Confirm with SHOPLINE before shadow

- One bad product refuses that store's whole file and keeps its prior copy (as the spec says to keep the prior copy). Kept as is; confirm that SHOPLINE expects this rather than per-product skips.
- `Content-Digest` and `Last-Modified` on every response, roster and product files alike. CDNs often send `x-goog-hash` or `x-amz-checksum-*` instead of `Content-Digest`; the copy refuses a file without one.
- The roster response shape: one JSONL file (as assumed), or a JSON envelope, pagination or a manifest (each needs separate validation).
- Whether every variant carries `description` (the sample's do; the draft schema check refuses a variant without a valid one).
- Whether product `url`s can be on store subdomains or hosts not listed in `domains` (refused today).
- Whether a US store file can mix currencies (refused today: USD only).
- Incumbent exception: a new row that repeats a held store's merchant id or product file path refuses both rows (only a shared domain lets the incumbent stay). Confirm that SHOPLINE never reuses a merchant id or file path for another store, so this only follows a roster error.
- Multi-store merchants: two rows with the same `merchant_id` are both refused today (`conflicting_merchant_id`). Confirm that one merchant id means one US store, or how several stores of one merchant are listed.
- CDN path stability: the binding is the product file path without its query. If the path rotates (a dated or hashed file name), every poll is a new binding: the old copy is retired and the new one fetched whole. Confirm that only the query (a signed ticket) rotates.
- Export staleness: `Last-Modified` orders snapshots but nothing caps its age today; a store whose export stopped updating keeps being re-verified as unchanged. Confirm how often each file is regenerated (an optional cap on `Last-Modified` age is possible).
- `www.` product hosts: a product `url` must be on one of the row's `domains` exactly; `www.shop.example` is accepted only when it is listed (domain clashes fold `www.`, the product check does not). Confirm whether `domains` lists both forms.
- Also: permitted hosts, auth, stable merchant and store identifiers, full-snapshot and withdrawal semantics, limits and polling interval.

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

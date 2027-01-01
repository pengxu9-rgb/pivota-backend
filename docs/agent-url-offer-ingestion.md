# Agent-Observed URL Offer Ledger

`db/agent_observed_url_offers.py` and `services/agent_url_offer_ingestion.py` capture verified live
`read_storefront_product` observations into the dedicated `public.agent_observed_url_offers` table
(migration `346_agent_observed_url_offers.sql.disabled`) and serve fresh (`<= 7d`) offers from
`offers.resolve` when partners query by `product_url` or `gtin`.

## Why a Dedicated Table

1. `services/storefront_read_price_writeback.py` only refreshes offers already indexed in
   `catalog_offers` and never inserts unindexed URLs.
2. `services/payment_orchestration/shopify_link_evidence.py:_known` treats rows in
   `catalog_products` and `external_product_seeds` as already indexed, which would disqualify
   dynamic Shopify URLs from the live product-link checkout path.
3. Writing live URL observations exclusively to `public.agent_observed_url_offers` leaves
   `catalog_products`, `catalog_skus`, `catalog_offers`, `external_product_seeds`, and
   `shopify_link_evidence._known` completely untouched.

## Migration (Hand-Applied Only)

- Up: `db/migrations/346_agent_observed_url_offers.sql.disabled`
- Down: `db/migrations/down/346_agent_observed_url_offers_down.sql`

The `.sql.disabled` suffix keeps startup boot runners from mutating production schema without
controller approval. Apply manually with `scripts/ops/apply_parted_migration.py` (dry run first)
before enabling either switch below. Runtime reads and writes fail soft (warning logged, skip /
empty list) if the table does not yet exist.

## Switches (Default Off)

Both switches are read per call (case-insensitive):

| Env Var | Default | Behavior when `on` |
| --- | --- | --- |
| `STOREFRONT_READ_OFFER_INGESTION` | `off` | Best-effort `150ms`-bounded monotonic upsert on non-cached live `read_storefront_product` reads. |
| `OFFERS_RESOLVE_AGENT_URL_OFFERS` | `off` | When `OFFERS_RESOLVE_PARTNER_INPUT=on` and the query is by `product_url` or `gtin`, reads fresh (`<= 7d`) non-excluded offers under a `150ms` `statement_timeout`. |

## Privacy & Data Model

Zero PII is stored: never persists `agent_id`, buyer references, JWTs, IP addresses, or request
headers.

Primary key: `(store_host, canonical_url, market_country, variant_id)`

Indexes:
- `idx_agent_observed_url_offers_canonical_market` on `(canonical_url, market_country)`
- `idx_agent_observed_url_offers_gtin14_market` on `(gtin14, market_country) WHERE gtin14 IS NOT NULL`

`canonical_url` is normalized with `services.offers_partner_input.product_url_listing` so write and
read keys match 1:1. `gtin14` accepts only validated non-restricted GS1 barcodes (restricted
circulation prefixes `02`, `04`, `20-29`, and GTIN-8 starting `0`/`2` are stored as `NULL`).

## Safety Firewalls

Writer (`observe_live_product_read`):
- Skips when `is_sandbox()` or `is_synthetic_call()` is true.
- Skips cached reads (`cached_at` / `observation_age_seconds`) and multi-option payloads.
- Requires valid public HTTPS `store_host` (`agenpaz_eligibility.safe_host`), agreed served
  `market_country` + `currency` (`market_registry`), and integer `unit_minor > 0`.
- Skips active/connected merchants matching `merchant_stores` (`status IN ('active', 'connected')`).
- Skips stores with an unexpired negative verdict in `agenpaz_store_verdicts`.
- Skips sellers excluded by `services.seller_admission` (live check).
- Monotonic upsert: updates only when `EXCLUDED.observed_at >= agent_observed_url_offers.observed_at`.
- Fails closed on firewall read errors and fails soft (never raises) so `read_storefront_product` is
  never delayed past `150ms` or broken.

Reader (`merge_observed_offers` in `offers.resolve`):
- Requires `OFFERS_RESOLVE_PARTNER_INPUT=on` and `OFFERS_RESOLVE_AGENT_URL_OFFERS=on`.
- Runs only for `product_url` or `gtin` (non-restricted) queries with no `merchant_scope` and an
  explicit served market.
- Enforces `now - observed_at <= 7 * 86400` and rechecks `seller_admission` exclusions live at serve
  time (fail-closed per row).
- Formats rows honestly with `source_type: "agent_url_observed"`, `merchant_price_verified: false`,
  `stock_verified: false`, `price_stale: false`, and ISO `price_as_of`.
- If legacy catalog was `unresolved` and fresh observed offers exist, returns a resolved
  `offers.resolve` envelope (`subject_resolution: {"by": partner.by, "status": "resolved"}`).
- If legacy catalog was `resolved`, appends and deduplicates additional observed offers not already
  present by `(merchant_domain, variant_id)` or `(canonical_url, variant_id)`.

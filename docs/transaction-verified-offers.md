# Transaction-Verified Offers (`OFFERS_RESOLVE_TRANSACTION_OUTCOMES`)

Read-only MerchPaz loop connecting completed dynamic AgenPaz orders (migration 332,
`public.agenpaz_order_outcomes`) back to `offers.resolve` without writing into `catalog_products`,
`catalog_offers`, or `external_product_seeds`.

## Invariants

1. **Zero catalog pollution**: `shopify_link_evidence._known` and dynamic AgenPaz URL checkout stay
   unchanged because completed order outcomes are never mirrored into legacy catalog tables.
2. **Single audited reader**: `services/transaction_verified_offers.py` is the only MerchPaz module
   permitted to `SELECT` from `agenpaz_order_outcomes` (ratcheted by
   `tests/test_agenpaz_order_outcomes.py`). Purchase, checkout, and eligibility modules remain
   blocked from reading it.
3. **Default off and disabled in sandbox**: Controlled per call by
   `OFFERS_RESOLVE_TRANSACTION_OUTCOMES=off|on` (default `off`). Always off when
   `config.platform.is_sandbox()` is true.
4. **Strict outcome filter & bounded read**:
   - Reads only `outcome = 'completed' AND skip_reason IS NULL` within the trailing 30 days
     (`ended_at >= cutoff`), matching the normalized target `market_country` and registry currency.
   - Runs under `SET LOCAL statement_timeout = '150ms'` inside a short Postgres read transaction and
     fails soft to `[]` if migration 332 is absent, times out, or errors.
   - Optionally reads `public.agenpaz_store_verdicts` (migration 331) in a separate short read
     transaction. Unexpired `negative` verdicts withhold the store's offers; unexpired `positive`
     verdicts expose `store_standing_verdict: "positive"`; absent, expired, or unreadable verdicts
     expose `"unverified"`.
   - Withholds sellers excluded by `services.seller_admission.exclusion_check` or
     `excluded_merchants`.
5. **No buyer/purchase/agent identifiers**: The SQL never selects `purchase_id`, `agent_id`,
   `ordered_at`, `written_at`, `read_at`, or `outcome_code`, and exact `ended_at` is converted inside
   the service to UTC ISO day `YYYY-MM-DD` (`last_paid_day`) and aggregate `completed_orders_30d`.
6. **Honest pricing contract**:
   - Standalone offers always set `transaction_verified: true` and
     `merchant_price_verified: false` (historical paid price is transaction proof, not a live
     storefront quote; AgenPaz `prepare_purchase` always verifies live price before purchase).
   - Most recent paid order `<= 7` days old: populates `price`, `unit_minor`, `price_stale: false`,
     `price_as_of: <YYYY-MM-DD>`, `last_paid_day: <YYYY-MM-DD>`, and `last_paid_price`.
   - Most recent paid order `> 7` and `<= 30` days old: marks `price_stale: true` and
     `live_quote_required: true`. When `BACKEND_OFFERS_OLD_PRICE_WITHHOLD=on`, top-level `price` is
     withheld (`None`) and top-level `unit_minor` is omitted while `last_paid_price` remains visible.

## Wiring in `offers.resolve` (`routes/agent_shop_gateway.py`)

1. **Partner `product_url` fallback (`_handle_offers_resolve_entry`)**: When
   `OFFERS_RESOLVE_PARTNER_INPUT=on` and `OFFERS_RESOLVE_TRANSACTION_OUTCOMES=on`, if a
   `product_url` lookup returns `unresolved` from legacy catalog tables, `offers.resolve` checks
   `transaction_verified_offers.resolve_for_product_url(...)` for exact `(store_host, product_path)`
   (plus query param `variant` when present). If matches exist, it returns a standard
   `offers.resolve` envelope with `resolution_mode: "external_only"` and
   `subject_resolution: {"by": "product_url", "status": "resolved"}`.
2. **Resolved product enrichment (`_handle_offers_resolve`)**: When
   `OFFERS_RESOLVE_TRANSACTION_OUTCOMES=on` and offers carry canonical product URL(s), matching
   `(store_host, product_path, variant_id)` offers are enriched in place with
   `transaction_verified: true`, `last_paid_price`, and `store_standing_verdict` without altering
   their own price or live-verification fields; unseen variant/store offers are appended up to
   `limit`.

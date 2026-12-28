# Storefront Live-Read Price & Freshness Write-Back

`services/storefront_read_price_writeback.py` closes the loop between verified live
`read_storefront_product` calls (`services/payment_orchestration/product_read.py`) and
stored `catalog_offers` rows behind the default-off tri-state switch
`STOREFRONT_READ_PRICE_WRITEBACK`.

## Configuration

`STOREFRONT_READ_PRICE_WRITEBACK` is read per call (case-insensitive):

| Value | Behavior |
| --- | --- |
| `off` (default, empty, or unknown) | Returns immediately with no DB access and no log lines. |
| `shadow` | Validates, matches, checks eligibility and freshness, emits one structured JSON log (counts only, no PII/URLs/prices), writes nothing. |
| `on` | Updates eligible matching `catalog_offers` rows inside a transaction using compare-and-set predicates, and emits one structured JSON log. |

No database migrations are required.

## Safety Invariants

1. **Fresh single-variant observations only**:
   - Hook runs only when `facts.cached_at is None` and only on single-variant `product_read`
     payloads (never `product_options` multi-option listings).
   - `observe_live_product_read(...)` additionally rejects any payload with `cached_at`,
     `observation_age_seconds`, `product_options`, or `variants`.
2. **Strict input validation (fail closed)**:
   - `observed_price_minor`: positive `int` (not `bool`), bounded by `MAX_AMOUNT_MINOR`.
   - `available`: `bool` (mapped to `'in_stock'` / `'out_of_stock'`).
   - `market` / `currency`: market must be in `services.market_registry.served_markets()`
     (`US` -> `USD`, `SG` -> `SGD`) and currency must match.
   - `merchant_domain`: valid ASCII hostname (single leading `www.` folded).
   - `product_url`: `https://` on default HTTPS port (no port or `:443`), no credentials,
     no query string or fragment, host matches `merchant_domain`, non-root clean path.
   - `variant_id`: exact non-empty printable string (`<= 128` chars, no whitespace).
3. **Matching & never-insert guarantee**:
   - Matches existing unsuppressed `catalog_products`, `catalog_skus`, and `catalog_offers`
     by normalized `(host, canonical_path)` on `catalog_products.canonical_url` (folding
     leading `www.`) AND exact `catalog_skus.source_variant_id = variant_id` AND matching
     `UPPER(TRIM(o.currency))`.
   - Never inserts new `catalog_products`, `catalog_skus`, or `catalog_offers` rows.
   - If multiple distinct `product_key`s or conflicting `sku_key`s match (or the match cap
     is hit), skips and logs `outcome: "ambiguous_target"`.
4. **Connected-merchant firewall**:
   - Enforced in both Python and SQL `WHERE`: an offer is eligible only when
     `NOT COALESCE(is_first_party, FALSE) OR LOWER(TRIM(COALESCE(catalog_track, ''))) = 'external_referral'`.
   - Connected `internal_merchant` rows (`is_first_party = TRUE`, `catalog_track = 'internal_merchant'`)
     are never mutated.
   - `external_referral` / `external_product_seeds_mirror_v1` rows (including `seed_kind='self'`
     rows stored with `is_first_party = TRUE` and `catalog_track = 'external_referral'`) are eligible.
5. **Compare-and-set & freshness monotonicity**:
   - Converts `observed_price_minor` to major `Decimal` via `minor_to_major(minor, currency)`.
   - Updates `list_price`, `merchant_effective_price`, `estimated_best_price`, `availability`
     (`'in_stock'` / `'out_of_stock'`), `price_checked_at = :observed_at`, and
     `updated_at = CURRENT_TIMESTAMP`.
   - Compares-and-sets `list_price`, `merchant_effective_price`, `estimated_best_price`,
     `availability`, and `price_checked_at`, and requires
     `price_checked_at IS NULL OR price_checked_at < :observed_at` so an equal-or-newer check is
     never overwritten. Concurrent edits roll back the transaction with `outcome: "raced"`.
   - On PostgreSQL, `trg_catalog_offers_forget_unread_price_check` preserves `price_checked_at`
     because `NEW.price_checked_at` is strictly distinct from `OLD.price_checked_at` on every
     executed write.
6. **Fail-open hook**:
   - `services/payment_orchestration/product_read.py` wraps the hook under
     `asyncio.wait_for(..., timeout=0.05)` and `try ... except Exception: pass` so a DB issue
     or timeout cannot fail or delay live storefront reads.

## Telemetry

Structured JSON logged at `INFO` with `event: "storefront_read_price_writeback"` (never logged
when `off`). Fields are strictly counts, booleans, and fixed enum strings (`mode`, `outcome`,
`matched_offers`, `eligible_offers`, `updated_offers`, `skipped_offers`, `price_changed`, and
`error_type` on failure).

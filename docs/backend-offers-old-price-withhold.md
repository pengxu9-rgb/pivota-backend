# Backend `offers.resolve` Old-Price Withhold (`BACKEND_OFFERS_OLD_PRICE_WITHHOLD`)

Closes the remaining backend offer-serving half of the 7-day stored-price rule in `routes/agent_shop_gateway.py` (`_handle_offers_resolve` / `get_offers`), complementing `BACKEND_PDP_OLD_PRICE_WITHHOLD` (`services/agent_pdp_view_assembler.py`) so `external-referral-refresh-cron` can be safely paused without serving >7-day-old or undated external prices on `get_offers`.

Shared freshness logic lives in `services/stored_price_freshness.py`.

## Switch

`BACKEND_OFFERS_OLD_PRICE_WITHHOLD` (read per call, case-insensitive, empty or unknown values fall back to `off`):

| Value | Behavior |
|---|---|
| `off` (default) | 100% unchanged SQL queries, returned offers, `resolution_mode`, metadata, and logs. No internal helper keys attached. |
| `shadow` | Selects `o.price_checked_at` and `o.catalog_track` on the `catalog_offers` arm (with missing-column fallback), reads seed timestamps from the existing `SELECT * FROM external_product_seeds` rows, classifies every candidate offer, emits one structured JSON log (`backend_offers_old_price_withhold`), strips internal-only helper keys (`_old_price_checked_at`, `_old_price_catalog_track`, `_old_price_skip`), and returns all offers unchanged. |
| `on` | Same selection, classification, logging, and helper-key stripping as `shadow`, but drops `stale` and `undated` non-exempt offers before click issuance (`_issue_served_clicks`), best-price selection, and final `offers` / `resolution_mode` reconciliation. Never mutates database rows. |

When `live_offer_verification.is_enabled()` is `False` (default), classification/withholding runs right after `_offers_in_buyer_currency` and before `_host_diverse_head` so stale/undated offers never displace fresh offers at `limit`; in `on` mode, the seed lane's early-exit cap also excludes offers that will be withheld (while still recording them for the single structured log). When live verification is enabled, unverified stale or undated rows cannot fill the seed cap or displace an eligible row at the head cut. They can still use spare slots within the same verification budget. Final withholding runs once right after `live_offer_verification.apply_verdicts` so offers verified live in-request (`merchant_price_verified is True`) are exempt and kept.

## Freshness & Exemption Rule

- Window: `7 * 86400` seconds (matching `EXTERNAL_REFERRAL_STALE_DAYS = 7` and `CRAWL_FRESH_DEFAULT_DAYS = 7`).
- Exempt offers:
  - Any offer whose price was verified live in-request (`merchant_price_verified is True`).
  - Connected first-party merchant offers:
    - `internal_checkout` / `source.type == "internal_product"` offers from `products_cache`.
    - Connected Magento catalog referrals verified via `magento_serving_offer.serving_scope` (tagged `_old_price_catalog_track = "internal_merchant"`).
    - `catalog_offers` rows with truthy `is_first_party` and (when `catalog_track` is present and non-empty) `catalog_track == "internal_merchant"`.
- Non-exempt offers:
  - External seed offers (`source.type == "external_seed"`, even if `is_first_party` is truthy).
  - External seed mirrors with `seed_kind='self'` carrying `catalog_track == "external_referral"` alongside `is_first_party=True`.
  - Outbound `catalog_offers` retailer rows (`is_first_party=False`).
- Timestamp precedence (never falls back to `updated_at`, `created_at`, `destination_checked_at`, or `snapshot.extracted_at`):
  - `catalog_offers` rows: `price_checked_at` only (migration 246).
  - `external_product_seeds` rows:
    1. `row["price_checked_at"]`
    2. `row["last_crawled_at"]` (migration 202)
    3. `seed_data["snapshot"]["price_checked_at"]`
  - The first present (non-`None`, non-blank) candidate is authoritative; if it fails ISO-8601/datetime parsing, the offer is classified `undated`.
- Classification:
  - `fresh`: valid UTC-normalized timestamp with age `<= 7 * 86400` seconds.
  - `stale`: valid UTC-normalized timestamp with age `> 7 * 86400` seconds.
  - `undated`: missing, null, blank, boolean, or unparseable timestamp.

> Note: `snapshot.extracted_at` is intentionally excluded from fallback precedence. In `shadow` mode, seeds that only carry `snapshot.extracted_at` (with null `price_checked_at`, `last_crawled_at`, and `snapshot.price_checked_at`) appear under `withheld_undated`.

## Missing-Column Fallback

On the `catalog_offers` arm in `shadow`/`on` mode:
- If the database raises a missing-column error (Postgres `42703` / `does not exist` or SQLite `no such column`) for `catalog_track`, the query retries selecting `o.price_checked_at` only.
- If `price_checked_at` is missing, a JSON warning (`backend_offers_old_price_withhold_column_missing`) is logged, the query falls back to the base `_price_select`, and those catalog rows carry `_old_price_skip = True` (stripped before return) so an unmigrated schema or minimal SQLite fixture does not drop every catalog offer.
- Note that a present column with a `NULL` value is **not** a missing column; it is classified `undated` and withheld in `on` mode.
- Any unrelated database error propagates normally.

## Structured Log

Emitted once per `_handle_offers_resolve` invocation in `shadow` and `on` modes (counts only — zero PII, zero query text):

```json
{
  "event": "backend_offers_old_price_withhold",
  "mode": "shadow",
  "total_offers": 4,
  "kept_offers": 2,
  "withheld_stale": 1,
  "withheld_undated": 1
}
```

## Resolution Reconciliation

When `on` mode withholds all candidate offers so `offers` is empty, the existing post-offer reconciliation sets:
- `offers_count == 0`
- `resolution_mode == "not_servable"` (closed `ResolutionMode` vocabulary unchanged)
- `resolved_target == None`
- `metadata.has_external == False`
- `metadata.has_internal == False`

## Rollout Notes

1. Keep default `off` at merge.
2. Enable `BACKEND_OFFERS_OLD_PRICE_WITHHOLD=shadow` and inspect `backend_offers_old_price_withhold` counts (`withheld_stale`, `withheld_undated`) before pausing `external-referral-refresh-cron`.
3. Enable `BACKEND_OFFERS_OLD_PRICE_WITHHOLD=on` once live-read/freshness coverage is confirmed.
4. Roll back instantly by setting `BACKEND_OFFERS_OLD_PRICE_WITHHOLD=off`.

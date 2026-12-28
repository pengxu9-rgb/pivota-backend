# Backend PDP Old-Price Withhold (`BACKEND_PDP_OLD_PRICE_WITHHOLD`)

Closes the backend half of the 7-day stored-price rule in `services/agent_pdp_view_assembler.py` (`fetch_offers_for_keys`), complementing the gateway overlay switch (`PDP_OLD_PRICE_WITHHOLD`).

## Switch

`BACKEND_PDP_OLD_PRICE_WITHHOLD` (read per call, case-insensitive, unknown values fall back to `off`):

| Value | Behavior |
|---|---|
| `off` (default) | `fetch_offers_for_keys` executes the exact original SQL query and returns rows unchanged. No new logs. |
| `shadow` | Selects `o.catalog_track` and `o.price_checked_at`, classifies every offer against the 7-day freshness rule, emits one structured JSON log (`backend_pdp_old_price_withhold`), strips internal keys (`price_checked_at`, `catalog_track`), and returns all offers unchanged. |
| `on` | Same query, classification, logging, and internal-key stripping as `shadow`, but drops overdue (`stale` or `undated`) non-exempt offers before assembly. Never mutates database rows. |

## Freshness & Exemption Rule

- Window: `7 * 86400` seconds (matching `EXTERNAL_REFERRAL_STALE_DAYS = 7` and `CRAWL_FRESH_DEFAULT_DAYS = 7`).
- Exempt offers: connected first-party merchant offers (`bool(row.get("is_first_party"))` and, when `catalog_track` is present and non-empty, `catalog_track == "internal_merchant"`).
  - External seed mirrors with `seed_kind='self'` carry `catalog_track='external_referral'` alongside `is_first_party=True` (`services/external_offer_dual_write.py`), so checking `catalog_track` keeps them subject to the 7-day rule once `external-referral-refresh-cron` is paused.
- Non-exempt offers:
  - `fresh`: `price_checked_at` parses cleanly (tz-aware datetime, naive UTC datetime, or ISO string) and age `<= 7 * 86400` seconds.
  - `stale`: `price_checked_at` parses cleanly and age `> 7 * 86400` seconds.
  - `undated`: `price_checked_at` is `None`, empty, or unparseable.
- Missing-column fallback: if a minimal SQLite test table or unmigrated schema raises a missing-column error on `catalog_track`, retries with `o.price_checked_at` only; if `price_checked_at` is missing, logs a warning and falls back to the base query without withholding. Any other error propagates.

## Structured Log

Emitted once per non-empty `fetch_offers_for_keys` call in `shadow` and `on` modes as JSON (no buyer or PII fields):

```json
{
  "event": "backend_pdp_old_price_withhold",
  "mode": "shadow",
  "total_offers": 4,
  "kept_offers": 2,
  "withheld_stale": 1,
  "withheld_undated": 1
}
```

When all offers for a listing are withheld in `on` mode, `assemble_row` emits `currency=None`, `price_min=None`, `price_max=None`, `offer_count=0`, `seller_count=0`, `offers=None`, and `routes/agent_pdp_v1.py` omits `price`.

## Rollout Notes

1. Keep default `off` at merge.
2. Enable `BACKEND_PDP_OLD_PRICE_WITHHOLD=shadow` and observe `backend_pdp_old_price_withhold` counts (especially `withheld_stale` and `withheld_undated`) before pausing `external-referral-refresh-cron`.
3. Enable `BACKEND_PDP_OLD_PRICE_WITHHOLD=on` once live PDP read coverage is confirmed.
4. Roll back instantly by setting `BACKEND_PDP_OLD_PRICE_WITHHOLD=off`.

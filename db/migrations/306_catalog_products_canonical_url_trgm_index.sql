-- 306: a trigram GIN on LOWER(catalog_products.canonical_url), for offers.resolve's partner-input URL
-- lookup (P5, services/offers_partner_input.catalog_url_prefilter_sql).
--
-- A partner may name a product to get_offers by its page URL (OFFERS_RESOLVE_PARTNER_INPUT, default
-- off). The lookup's prefilter is `LOWER(cp.canonical_url) LIKE '%<host/path>%'`: an unanchored LIKE,
-- which no btree serves, and catalog_products has no index on canonical_url at all, so without this
-- every such call is a sequential scan of the catalog. The seed side already has prod's
-- idx_eps_active_any_canonical_url_trgm (recorded in 270). Not partial: the statement's other
-- predicates (suppression, sync_status, merchant) are checked on the bitmap's rows.
--
-- THE BACKEND SWITCH MAY GO ON ONLY AFTER THIS INDEX IS BUILT AND VALID (pg_index.indisvalid).
--
-- A FAILED BUILD IS NOT ROLLED BACK. A CONCURRENTLY build that fails (cancelled, deadlocked, connection
-- lost) leaves the index in place with pg_index.indisvalid = false: the planner never uses it. A rerun
-- of this file then SKIPS it (IF NOT EXISTS checks the name only) and the runner records 306 as
-- applied. So the prod one-off must, after the build, check the index:
--     python scripts/ops/check_catalog_url_trgm_index.py      (read-only; exit 0 = valid and ready)
-- or the same read by hand:
--     SELECT indisvalid AND indisready FROM pg_index
--      WHERE indexrelid = to_regclass('idx_catalog_products_canonical_url_trgm');
-- and when it is false (or NULL): DROP INDEX CONCURRENTLY idx_catalog_products_canonical_url_trgm;
-- then build it again and check again. OFFERS_RESOLVE_PARTNER_INPUT stays off until the check passes.
--
-- CONCURRENTLY, like 243/262: the runner sends it on an AUTOCOMMIT connection (db/sql_migrations
-- detects CONCURRENTLY), statement by statement, and it does not block the catalog writers. Prod does
-- not run numbered migrations on deploy: apply it from a one-off, with the primary under 35 percent
-- CPU.
-- schema-guard-exempt: index only, no column added.

CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_catalog_products_canonical_url_trgm
  ON catalog_products USING GIN (LOWER(canonical_url) gin_trgm_ops);

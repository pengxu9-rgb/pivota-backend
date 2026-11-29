-- Reverses 307 (ADR-033 phase 1 P3, the exclusion mark). Run it BEFORE 303's down file: the marks and the
-- checkpoint table reference seller_admissions. In PARTS, through scripts/ops/apply_parted_migration.py like 307
-- itself: each part one transaction under SET LOCAL lock_timeout (a part that times out rolls back alone and is
-- retried from that part). DESTROYS every mark, the re-mark queue and the back-mark checkpoints; no row is otherwise
-- changed. Nothing serves from the mark in phase 1 (P4 reads it), so serving is unchanged. Dropping a column drops
-- its partial index and its foreign key with it. It leaves part 5's grants (SELECT on two tables 303 owns, SELECT on
-- the settings to PUBLIC, and SELECT on catalog_products) and the length guards on seller_registrable_domain_step in place: they refuse only inputs no
-- seller has, and 303's own down file removes the function.

-- @part 1-triggers-and-functions transaction
SET LOCAL lock_timeout = '3s';

-- A table that is not there has no trigger to drop (DROP TRIGGER IF EXISTS still needs the table).
DO $down$
BEGIN
    IF to_regclass('external_product_seeds') IS NOT NULL THEN
        DROP TRIGGER IF EXISTS zz_seller_exclusion_mark ON external_product_seeds;
    END IF;
    IF to_regclass('catalog_offers') IS NOT NULL THEN
        DROP TRIGGER IF EXISTS zz_seller_exclusion_mark ON catalog_offers;
    END IF;
    IF to_regclass('catalog_products') IS NOT NULL THEN
        DROP TRIGGER IF EXISTS zz_seller_exclusion_mark ON catalog_products;
        DROP TRIGGER IF EXISTS zz_seller_exclusion_remark_enqueue ON catalog_products;
        DROP TRIGGER IF EXISTS zz_seller_exclusion_remark_enqueue_insert ON catalog_products;
    END IF;
    IF to_regclass('seller_admissions') IS NOT NULL THEN
        DROP TRIGGER IF EXISTS seller_admissions_update_rules ON seller_admissions;
    END IF;
END
$down$;

DROP FUNCTION IF EXISTS seller_exclusion_mark_seed();
DROP FUNCTION IF EXISTS seller_exclusion_mark_offer();
DROP FUNCTION IF EXISTS seller_exclusion_mark_product();
DROP FUNCTION IF EXISTS seller_exclusion_enqueue_remark();
DROP FUNCTION IF EXISTS seller_admissions_update_rules();
DROP FUNCTION IF EXISTS seller_exclusion_for_seed(text, text, text, jsonb, text, text);
DROP FUNCTION IF EXISTS seller_exclusion_for_offer(text, jsonb, text, text, text);
DROP FUNCTION IF EXISTS seller_exclusion_for_product(text, text, text);
DROP FUNCTION IF EXISTS seller_exclusion_offer_payload_url(jsonb);
DROP FUNCTION IF EXISTS seller_exclusion_offer_market(text);
DROP FUNCTION IF EXISTS seller_exclusion_seed_market(text, jsonb);
DROP FUNCTION IF EXISTS seller_exclusion_seed_brand(jsonb);
DROP FUNCTION IF EXISTS seller_exclusion_domain_key(text[]);
DROP FUNCTION IF EXISTS seller_exclusion_grants_missing();
DROP FUNCTION IF EXISTS seller_exclusion_public_holds(text, text[]);

DROP TABLE IF EXISTS seller_exclusion_backmark_runs;
DROP TABLE IF EXISTS seller_exclusion_remark_queue;

-- @part 2a-seeds-column transaction
SET LOCAL lock_timeout = '3s';

ALTER TABLE IF EXISTS external_product_seeds DROP COLUMN IF EXISTS excluded_by_admission_id;

-- @part 2b-offers-column transaction
SET LOCAL lock_timeout = '3s';

ALTER TABLE IF EXISTS catalog_offers DROP COLUMN IF EXISTS excluded_by_admission_id;

-- @part 2c-products-column transaction
SET LOCAL lock_timeout = '3s';

ALTER TABLE IF EXISTS catalog_products DROP COLUMN IF EXISTS excluded_by_admission_id;

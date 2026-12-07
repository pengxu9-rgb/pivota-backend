-- Reverses 307 (ADR-033 phase 1 P3, the exclusion mark). Run it BEFORE 304's and 303's down files: the marks and the
-- checkpoint table reference seller_admissions. In PARTS, through scripts/ops/apply_parted_migration.py like 307
-- itself: each part one transaction under SET LOCAL lock_timeout (a part that times out rolls back alone and is
-- retried from that part). It DESTROYS every mark, the re-mark queue and the back-mark checkpoints; no row is
-- otherwise changed. Dropping a column drops its partial index and its foreign key with it. It leaves part 5's grants
-- (SELECT on two tables 303 owns, SELECT on the settings to PUBLIC, and SELECT on catalog_products) in place.
--
-- IT REFUSES while marking is on or any row is marked, unless the session says so, for that session only:
--         PGOPTIONS='-c pivota.destroy_seller_exclusion_marks=yes' scripts/ops/apply_parted_migration.py <this file> --apply
-- (or SET pivota.destroy_seller_exclusion_marks = 'yes' in the psql session that runs it). NEVER ALTER ROLE or ALTER
-- DATABASE ... SET it: every later session of that role or database would then drop marks without being asked.
--
-- A mark is a stop P4 serves from: dropping it would show a seller the owner hid. EVERY PART asks again, in the
-- same statement as its drops (one DO block each), so a caller that goes on past a refusal (plain psql -f without
-- ON_ERROR_STOP) drops nothing in the parts after it either. A marked row is found through the partial index.
--
-- ORDER: 307's down, then 304's, then 303's. 304's down file does not refuse while 307 is applied, so this order is
-- the runbook's to keep: never run 304's down with 307's marks or triggers in place.

-- @part 1-triggers-and-functions transaction
SET LOCAL lock_timeout = '3s';
SET LOCAL search_path = pg_catalog, public, pg_temp;

DO $down$
DECLARE
    v_on pg_catalog.bool;
    t pg_catalog.text;
BEGIN
    -- The block's own lock timeout (SET LOCAL does nothing outside a transaction, as under plain psql -f), READ
    -- COMMITTED only (as 304's and 303's down files), and every table it drops from locked BEFORE the check: a mark
    -- committed between the check and the drop is then impossible.
    PERFORM pg_catalog.set_config('lock_timeout', '3s', true);
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '307 down refused: run it at READ COMMITTED';
    END IF;
    FOREACH t IN ARRAY ARRAY['external_product_seeds', 'catalog_offers', 'catalog_products'] LOOP
        IF pg_catalog.to_regclass('public.' || t) IS NOT NULL THEN
            EXECUTE pg_catalog.format('LOCK TABLE public.%I IN ACCESS EXCLUSIVE MODE', t);
        END IF;
    END LOOP;
    IF coalesce(pg_catalog.current_setting('pivota.destroy_seller_exclusion_marks', true), '') <> 'yes' THEN
        IF pg_catalog.to_regclass('public.seller_admission_settings') IS NOT NULL THEN
            EXECUTE 'SELECT EXISTS (SELECT 1 FROM public.seller_admission_settings WHERE marking)' INTO v_on;
            IF v_on THEN
                RAISE EXCEPTION '307 down refused: marking is on; set it off and clear the marks first, or SET pivota.destroy_seller_exclusion_marks = ''yes''';
            END IF;
        END IF;
        FOREACH t IN ARRAY ARRAY['external_product_seeds', 'catalog_offers', 'catalog_products'] LOOP
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_attribute a
                       WHERE a.attrelid = pg_catalog.to_regclass('public.' || t)
                         AND a.attname = 'excluded_by_admission_id' AND NOT a.attisdropped) THEN
                EXECUTE pg_catalog.format('SELECT EXISTS (SELECT 1 FROM public.%I WHERE excluded_by_admission_id IS NOT NULL)', t)
                    INTO v_on;
                IF v_on THEN
                    RAISE EXCEPTION '307 down refused: rows of % are marked, which this would drop; lift the exclusions and clear their marks first, or SET pivota.destroy_seller_exclusion_marks = ''yes''', t;
                END IF;
            END IF;
        END LOOP;
    END IF;
    -- A table that is not there has no trigger to drop (DROP TRIGGER IF EXISTS still needs the table).
    IF pg_catalog.to_regclass('public.external_product_seeds') IS NOT NULL THEN
        EXECUTE 'DROP TRIGGER IF EXISTS zz_seller_exclusion_mark ON public.external_product_seeds';
    END IF;
    IF pg_catalog.to_regclass('public.catalog_offers') IS NOT NULL THEN
        EXECUTE 'DROP TRIGGER IF EXISTS zz_seller_exclusion_mark ON public.catalog_offers';
    END IF;
    IF pg_catalog.to_regclass('public.catalog_products') IS NOT NULL THEN
        EXECUTE 'DROP TRIGGER IF EXISTS zz_seller_exclusion_mark ON public.catalog_products';
        EXECUTE 'DROP TRIGGER IF EXISTS zz_seller_exclusion_remark_enqueue ON public.catalog_products';
        EXECUTE 'DROP TRIGGER IF EXISTS zz_seller_exclusion_remark_enqueue_insert ON public.catalog_products';
    END IF;
    EXECUTE 'DROP FUNCTION IF EXISTS public.seller_exclusion_mark_seed(), public.seller_exclusion_mark_offer(), '
        'public.seller_exclusion_mark_product(), public.seller_exclusion_enqueue_remark(), '
        'public.seller_exclusion_for_seed(pg_catalog.text, pg_catalog.text, pg_catalog.text, pg_catalog.jsonb, '
        'pg_catalog.text, pg_catalog.text), '
        'public.seller_exclusion_for_offer(pg_catalog.text, pg_catalog.jsonb, pg_catalog.text, pg_catalog.text, '
        'pg_catalog.text), public.seller_exclusion_for_product(pg_catalog.text, pg_catalog.text, pg_catalog.text), '
        'public.seller_exclusion_offer_payload_url(pg_catalog.jsonb), '
        'public.seller_exclusion_offer_market(pg_catalog.text), '
        'public.seller_exclusion_seed_market(pg_catalog.text, pg_catalog.jsonb), '
        'public.seller_exclusion_seed_brand(pg_catalog.jsonb), public.seller_exclusion_domain_key(pg_catalog.text[]), '
        'public.seller_exclusion_grants_missing(), public.seller_exclusion_record_rules_in_force(), '
        'public.seller_exclusion_public_holds(pg_catalog.text, pg_catalog.text, pg_catalog.text)';
    EXECUTE 'DROP TABLE IF EXISTS public.seller_exclusion_backmark_runs, public.seller_exclusion_remark_queue';
END
$down$;

-- @part 2a-seeds-column transaction
SET LOCAL lock_timeout = '3s';
SET LOCAL search_path = pg_catalog, public, pg_temp;

DO $down$
DECLARE
    v_on pg_catalog.bool;
    t pg_catalog.text;
BEGIN
    -- The block's own lock timeout (SET LOCAL does nothing outside a transaction, as under plain psql -f), READ
    -- COMMITTED only (as 304's and 303's down files), and every table it drops from locked BEFORE the check: a mark
    -- committed between the check and the drop is then impossible.
    PERFORM pg_catalog.set_config('lock_timeout', '3s', true);
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '307 down refused: run it at READ COMMITTED';
    END IF;
    FOREACH t IN ARRAY ARRAY['external_product_seeds'] LOOP
        IF pg_catalog.to_regclass('public.' || t) IS NOT NULL THEN
            EXECUTE pg_catalog.format('LOCK TABLE public.%I IN ACCESS EXCLUSIVE MODE', t);
        END IF;
    END LOOP;
    IF coalesce(pg_catalog.current_setting('pivota.destroy_seller_exclusion_marks', true), '') <> 'yes' THEN
        IF pg_catalog.to_regclass('public.seller_admission_settings') IS NOT NULL THEN
            EXECUTE 'SELECT EXISTS (SELECT 1 FROM public.seller_admission_settings WHERE marking)' INTO v_on;
            IF v_on THEN
                RAISE EXCEPTION '307 down refused: marking is on; set it off and clear the marks first, or SET pivota.destroy_seller_exclusion_marks = ''yes''';
            END IF;
        END IF;
        FOREACH t IN ARRAY ARRAY['external_product_seeds', 'catalog_offers', 'catalog_products'] LOOP
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_attribute a
                       WHERE a.attrelid = pg_catalog.to_regclass('public.' || t)
                         AND a.attname = 'excluded_by_admission_id' AND NOT a.attisdropped) THEN
                EXECUTE pg_catalog.format('SELECT EXISTS (SELECT 1 FROM public.%I WHERE excluded_by_admission_id IS NOT NULL)', t)
                    INTO v_on;
                IF v_on THEN
                    RAISE EXCEPTION '307 down refused: rows of % are marked, which this would drop; lift the exclusions and clear their marks first, or SET pivota.destroy_seller_exclusion_marks = ''yes''', t;
                END IF;
            END IF;
        END LOOP;
    END IF;
    IF pg_catalog.to_regclass('public.external_product_seeds') IS NOT NULL THEN
        EXECUTE 'ALTER TABLE public.external_product_seeds DROP COLUMN IF EXISTS excluded_by_admission_id';
    END IF;
END
$down$;

-- @part 2b-offers-column transaction
SET LOCAL lock_timeout = '3s';
SET LOCAL search_path = pg_catalog, public, pg_temp;

DO $down$
DECLARE
    v_on pg_catalog.bool;
    t pg_catalog.text;
BEGIN
    -- The block's own lock timeout (SET LOCAL does nothing outside a transaction, as under plain psql -f), READ
    -- COMMITTED only (as 304's and 303's down files), and every table it drops from locked BEFORE the check: a mark
    -- committed between the check and the drop is then impossible.
    PERFORM pg_catalog.set_config('lock_timeout', '3s', true);
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '307 down refused: run it at READ COMMITTED';
    END IF;
    FOREACH t IN ARRAY ARRAY['catalog_offers'] LOOP
        IF pg_catalog.to_regclass('public.' || t) IS NOT NULL THEN
            EXECUTE pg_catalog.format('LOCK TABLE public.%I IN ACCESS EXCLUSIVE MODE', t);
        END IF;
    END LOOP;
    IF coalesce(pg_catalog.current_setting('pivota.destroy_seller_exclusion_marks', true), '') <> 'yes' THEN
        IF pg_catalog.to_regclass('public.seller_admission_settings') IS NOT NULL THEN
            EXECUTE 'SELECT EXISTS (SELECT 1 FROM public.seller_admission_settings WHERE marking)' INTO v_on;
            IF v_on THEN
                RAISE EXCEPTION '307 down refused: marking is on; set it off and clear the marks first, or SET pivota.destroy_seller_exclusion_marks = ''yes''';
            END IF;
        END IF;
        FOREACH t IN ARRAY ARRAY['external_product_seeds', 'catalog_offers', 'catalog_products'] LOOP
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_attribute a
                       WHERE a.attrelid = pg_catalog.to_regclass('public.' || t)
                         AND a.attname = 'excluded_by_admission_id' AND NOT a.attisdropped) THEN
                EXECUTE pg_catalog.format('SELECT EXISTS (SELECT 1 FROM public.%I WHERE excluded_by_admission_id IS NOT NULL)', t)
                    INTO v_on;
                IF v_on THEN
                    RAISE EXCEPTION '307 down refused: rows of % are marked, which this would drop; lift the exclusions and clear their marks first, or SET pivota.destroy_seller_exclusion_marks = ''yes''', t;
                END IF;
            END IF;
        END LOOP;
    END IF;
    IF pg_catalog.to_regclass('public.catalog_offers') IS NOT NULL THEN
        EXECUTE 'ALTER TABLE public.catalog_offers DROP COLUMN IF EXISTS excluded_by_admission_id';
    END IF;
END
$down$;

-- @part 2c-products-column transaction
SET LOCAL lock_timeout = '3s';
SET LOCAL search_path = pg_catalog, public, pg_temp;

DO $down$
DECLARE
    v_on pg_catalog.bool;
    t pg_catalog.text;
BEGIN
    -- The block's own lock timeout (SET LOCAL does nothing outside a transaction, as under plain psql -f), READ
    -- COMMITTED only (as 304's and 303's down files), and every table it drops from locked BEFORE the check: a mark
    -- committed between the check and the drop is then impossible.
    PERFORM pg_catalog.set_config('lock_timeout', '3s', true);
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '307 down refused: run it at READ COMMITTED';
    END IF;
    FOREACH t IN ARRAY ARRAY['catalog_products'] LOOP
        IF pg_catalog.to_regclass('public.' || t) IS NOT NULL THEN
            EXECUTE pg_catalog.format('LOCK TABLE public.%I IN ACCESS EXCLUSIVE MODE', t);
        END IF;
    END LOOP;
    IF coalesce(pg_catalog.current_setting('pivota.destroy_seller_exclusion_marks', true), '') <> 'yes' THEN
        IF pg_catalog.to_regclass('public.seller_admission_settings') IS NOT NULL THEN
            EXECUTE 'SELECT EXISTS (SELECT 1 FROM public.seller_admission_settings WHERE marking)' INTO v_on;
            IF v_on THEN
                RAISE EXCEPTION '307 down refused: marking is on; set it off and clear the marks first, or SET pivota.destroy_seller_exclusion_marks = ''yes''';
            END IF;
        END IF;
        FOREACH t IN ARRAY ARRAY['external_product_seeds', 'catalog_offers', 'catalog_products'] LOOP
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_attribute a
                       WHERE a.attrelid = pg_catalog.to_regclass('public.' || t)
                         AND a.attname = 'excluded_by_admission_id' AND NOT a.attisdropped) THEN
                EXECUTE pg_catalog.format('SELECT EXISTS (SELECT 1 FROM public.%I WHERE excluded_by_admission_id IS NOT NULL)', t)
                    INTO v_on;
                IF v_on THEN
                    RAISE EXCEPTION '307 down refused: rows of % are marked, which this would drop; lift the exclusions and clear their marks first, or SET pivota.destroy_seller_exclusion_marks = ''yes''', t;
                END IF;
            END IF;
        END LOOP;
    END IF;
    IF pg_catalog.to_regclass('public.catalog_products') IS NOT NULL THEN
        EXECUTE 'ALTER TABLE public.catalog_products DROP COLUMN IF EXISTS excluded_by_admission_id';
    END IF;
END
$down$;

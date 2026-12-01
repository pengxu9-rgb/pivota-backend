-- Reverses 303. DESTROYS every seller admission record, live and withdrawn, and the SELLER_ADMISSION
-- setting. Nothing recreates them at the next start (no startup heal): after this the admin exclusion route
-- cannot write until 303 is applied again.
--
-- IT REFUSES, and then changes nothing (one statement, under the tables' exclusive lock):
--   * while a later migration is still applied, whatever the operator says: a column 303 did not create on either
--     table (304, 307), 304's own table seller_admission_seller_clears (its CHECK calls a function dropped here), or
--     P3's exclusion mark on any table. Run those down files first: P3's triggers call these
--     functions, and 304's columns hold agents' live holds;
--   * while any record exists, or the settings are not the ones 303 made (marking on, a mode, a cutoff, someone's
--     name on them), unless the operator has said so in this session or transaction:
--         SET pivota.destroy_seller_admissions = 'yes';
-- DROP TABLE is not refused by the never-deleted trigger (it guards DELETE and TRUNCATE only), so this is what
-- stands between a down file and a live exclusion.
-- ONE STATEMENT, so a caller that goes on past an error (plain psql -f) has nothing to go on to; the drops are EXECUTE
-- strings, so a driver that splits on ';' holds no drop in any piece. It waits 5 s for the locks, then gives up.
-- psql prints a refusal and EXITS 0 unless ON_ERROR_STOP is set: afterwards look at the tables, not the exit code.
-- to_regclass('public.seller_admissions') is null only if it ran.
--
-- Every name, type and operator is written out, so the answer does not follow this session's search_path or its
-- temporary tables. The tables go before the key functions: their CHECKs depend on them.
DO $down$
DECLARE
    session_timeout CONSTANT pg_catalog.text := pg_catalog.current_setting('lock_timeout');
    session_row_security CONSTANT pg_catalog.text := pg_catalog.current_setting('row_security');
BEGIN
    -- Off: a look that row security would filter is an error, not an empty answer.
    PERFORM pg_catalog.set_config('row_security', 'off', true);
    PERFORM pg_catalog.set_config('lock_timeout', '5s', true);
    -- The checks below must see what a writer committed while this waited for the lock; an older snapshot would not.
    IF pg_catalog.current_setting('transaction_isolation') OPERATOR(pg_catalog.<>) 'read committed' THEN
        RAISE EXCEPTION '303 down refused: run it at READ COMMITTED';
    END IF;
    IF pg_catalog.to_regclass('public.seller_admissions') IS NOT NULL THEN
        EXECUTE 'LOCK TABLE public.seller_admissions IN ACCESS EXCLUSIVE MODE';
    END IF;
    IF pg_catalog.to_regclass('public.seller_admission_settings') IS NOT NULL THEN
        EXECUTE 'LOCK TABLE public.seller_admission_settings IN ACCESS EXCLUSIVE MODE';
    END IF;

    IF pg_catalog.to_regclass('public.seller_admission_seller_clears') IS NOT NULL THEN
        RAISE EXCEPTION '303 down refused: a later migration (304) still has its table here; run its down file first';
    END IF;

    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_attribute a
        WHERE a.attnum OPERATOR(pg_catalog.>) 0 AND NOT a.attisdropped AND (
            (a.attrelid OPERATOR(pg_catalog.=) pg_catalog.to_regclass('public.seller_admissions')::pg_catalog.oid
             AND a.attname OPERATOR(pg_catalog.<>) ALL (ARRAY[
                'id', 'selling_domain', 'brand_key', 'market', 'tier', 'covered_merchant_ids', 'evidence', 'reviewer',
                'owner_go_ref', 'decided_at', 'expires_at', 'withdrawn_at', 'withdrawn_by', 'withdraw_reason',
                'withdraw_owner_go_ref', 'created_at', 'updated_at']::pg_catalog.name[]))
            OR (a.attrelid OPERATOR(pg_catalog.=) pg_catalog.to_regclass('public.seller_admission_settings')::pg_catalog.oid
             AND a.attname OPERATOR(pg_catalog.<>) ALL (ARRAY[
                'id', 'admission_mode', 'cutoff_at', 'marking', 'updated_by', 'updated_at']::pg_catalog.name[]))
            OR a.attname OPERATOR(pg_catalog.=) 'excluded_by_admission_id'::pg_catalog.name)
    ) THEN
        RAISE EXCEPTION '303 down refused: a later migration still has a column here; run its down file first';
    END IF;

    IF coalesce(pg_catalog.current_setting('pivota.destroy_seller_admissions', true), '') OPERATOR(pg_catalog.<>) 'yes' THEN
        IF pg_catalog.to_regclass('public.seller_admissions') IS NOT NULL THEN
            IF EXISTS (SELECT 1 FROM public.seller_admissions) THEN
                RAISE EXCEPTION '303 down refused: seller_admissions holds records, which this would destroy; SET pivota.destroy_seller_admissions = ''yes'' to destroy them';
            END IF;
        END IF;
        IF pg_catalog.to_regclass('public.seller_admission_settings') IS NOT NULL THEN
            IF (SELECT pg_catalog.count(*) FROM public.seller_admission_settings) OPERATOR(pg_catalog.<>) 1 OR NOT EXISTS (
                SELECT 1 FROM public.seller_admission_settings s
                WHERE s.id AND NOT s.marking AND s.admission_mode OPERATOR(pg_catalog.=) 'off' AND s.cutoff_at IS NULL
                  AND s.updated_by IS NULL) THEN
                RAISE EXCEPTION '303 down refused: the settings are not the ones 303 made, and this would lose them; SET pivota.destroy_seller_admissions = ''yes'' to do it anyway';
            END IF;
        END IF;
    END IF;

    EXECUTE 'DROP FUNCTION IF EXISTS public.seller_exclusion_for_row(pg_catalog.text, pg_catalog.text, pg_catalog.text, pg_catalog.text)';
    EXECUTE 'DROP TABLE IF EXISTS public.seller_admission_settings';
    EXECUTE 'DROP TABLE IF EXISTS public.seller_admissions';
    EXECUTE 'DROP FUNCTION IF EXISTS public.refuse_seller_admission_delete()';
    EXECUTE 'DROP FUNCTION IF EXISTS public.seller_brand_key(pg_catalog.text)';
    EXECUTE 'DROP FUNCTION IF EXISTS public.seller_brand_key_step(pg_catalog.text)';
    EXECUTE 'DROP FUNCTION IF EXISTS public.seller_registrable_domain(pg_catalog.text)';
    EXECUTE 'DROP FUNCTION IF EXISTS public.seller_registrable_domain_step(pg_catalog.text)';
    PERFORM pg_catalog.set_config('row_security', session_row_security, true);
    PERFORM pg_catalog.set_config('lock_timeout', session_timeout, true);
END
$down$;

-- Reverses 304. Migration 303's table stays, with every row. ONCE ANY AGENT ROW (or a held row) EXISTS, 304 IS
-- EFFECTIVELY IRREVERSIBLE: the down would destroy each row's origin, checks stage, hold and decision token, and an
-- agent's admission or a hold would silently read as a person's record, so this file refuses (the DO block below) while
-- any such row exists. Rows are never deleted, so there is no way to empty them first; a person may withdraw them, but
-- a withdrawn agent row is still an agent row. In practice: run this only before SELLER_ADMISSION_AGENT has written.
-- The guard reads the columns only when 304's columns are there, so a second run, or one on a database without 303,
-- is a no-op. ONE STATEMENT: the refusal and the drops are one DO block, so no way of running the file (psql -f without
-- -1 or ON_ERROR_STOP included) goes on past the refusal, and the table's lock is taken before the rows are looked at, so
-- no row can arrive between the look and the drops. The lock_timeout bounds the wait for that lock, as in 304 itself.

DO $down$
DECLARE
    guard_rows integer := 0;
BEGIN
    PERFORM pg_catalog.set_config('search_path', 'pg_catalog, public, pg_temp', true);
    PERFORM pg_catalog.set_config('lock_timeout', '5s', true);
    IF to_regclass('public.seller_admissions') IS NOT NULL THEN
        LOCK TABLE public.seller_admissions IN ACCESS EXCLUSIVE MODE;
    END IF;
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'seller_admissions' AND column_name = 'held_at'
    ) AND EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'seller_admissions' AND column_name = 'origin'
    ) THEN
        EXECUTE 'SELECT 1 FROM public.seller_admissions WHERE origin <> ''person'' OR held_at IS NOT NULL LIMIT 1';
        GET DIAGNOSTICS guard_rows = ROW_COUNT;
        IF guard_rows > 0 THEN
            RAISE EXCEPTION 'migration 304 down refused: agent rows or held rows exist (they would read as a person''s)';
        END IF;
    END IF;

    DROP FUNCTION IF EXISTS public.seller_may_show(text, text, text, text);
    DROP FUNCTION IF EXISTS public.seller_may_show_detail(text, text, text, text);
    DROP TRIGGER IF EXISTS seller_admissions_guard_insert ON public.seller_admissions;
    DROP TRIGGER IF EXISTS seller_admissions_guard_update ON public.seller_admissions;
    DROP FUNCTION IF EXISTS public.seller_admissions_guard_insert();
    DROP FUNCTION IF EXISTS public.seller_admissions_guard_update();
    DROP INDEX IF EXISTS public.ix_seller_admissions_key;
    ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_held_complete;
    ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_evidence;
    ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_decision_token;
    ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_checks_stage;
    ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_live_expiry;
    ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_expiry;
    ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_decided_at_creation;
    ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_decided;
    ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_no_person;
    ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_one_market;
    ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_one_brand;
    ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_tier;
    ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin;
    DROP FUNCTION IF EXISTS public.seller_admission_agent_evidence_ok(jsonb);
    DROP FUNCTION IF EXISTS public.seller_admission_withdrawal_stays_down(text, text);
    ALTER TABLE IF EXISTS public.seller_admissions DROP COLUMN IF EXISTS decision_token_sha256;
    ALTER TABLE IF EXISTS public.seller_admissions DROP COLUMN IF EXISTS held_reason;
    ALTER TABLE IF EXISTS public.seller_admissions DROP COLUMN IF EXISTS held_by;
    ALTER TABLE IF EXISTS public.seller_admissions DROP COLUMN IF EXISTS held_at;
    ALTER TABLE IF EXISTS public.seller_admissions DROP COLUMN IF EXISTS checks_stage;
    ALTER TABLE IF EXISTS public.seller_admissions DROP COLUMN IF EXISTS origin;
END;
$down$;

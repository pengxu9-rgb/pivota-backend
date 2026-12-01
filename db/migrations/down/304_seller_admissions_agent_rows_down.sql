-- Reverses 304. Migration 303's table stays, with every row. ONCE ANY AGENT ROW (or a held row) EXISTS, 304 IS
-- EFFECTIVELY IRREVERSIBLE: the down would destroy each row's origin, checks stage, hold and decision token, and an
-- agent's admission or a hold would silently read as a person's record, so this file refuses (the DO block below) while
-- any such row exists. Rows are never deleted, so there is no way to empty them first; a person may withdraw them, but
-- a withdrawn agent row is still an agent row. In practice: run this only before SELLER_ADMISSION_AGENT has written.
-- The guard reads the columns only when 304's columns are there, so a second run, or one on a database without 303,
-- is a no-op. WHAT IS NOT 304'S IS LEFT: the clears' table only when 304's guard is a trigger on it (a table, view or index
-- that only has its name is neither locked nor dropped), the columns and CHECKs of seller_admissions only when 304's guards or its
-- origin CHECK are on it, an index only when it is on 304's table. ONE STATEMENT: the refusal and the drops are one DO block, so psql -f without
-- -1 or ON_ERROR_STOP does not go on past the refusal, and the table's lock is taken before the rows are looked at, so
-- no row can arrive between the look and the drops. The lock_timeout bounds the wait for that lock, as in 304 itself.
-- Each drop is an EXECUTE, so a driver that splits on ';' cannot run one by itself. It refuses outside READ COMMITTED: there
-- the look would use a snapshot taken before the lock. psql prints the refusal but exits 0 unless ON_ERROR_STOP is set:
-- AFTER RUNNING IT, look at the object, not the exit code: to_regprocedure('public.seller_may_show(text,text,text,text)')
-- is null only if it ran.
-- ORDER: 307's down file first, then this one, then 303's, which refuses while 304's columns or its table are there.
DO $down$
DECLARE
    guard_rows integer := 0;
    ours pg_catalog.bool;
    ours_clears pg_catalog.bool;
    session_path CONSTANT pg_catalog.text := pg_catalog.current_setting('search_path');
    session_timeout CONSTANT pg_catalog.text := pg_catalog.current_setting('lock_timeout');
    session_row_security CONSTANT pg_catalog.text := pg_catalog.current_setting('row_security');
BEGIN
    PERFORM pg_catalog.set_config('search_path', 'pg_catalog, public, pg_temp', true);
    PERFORM pg_catalog.set_config('lock_timeout', '5s', true);
    PERFORM pg_catalog.set_config('row_security', 'off', true);
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'migration 304 down refused: run it at READ COMMITTED';
    END IF;
    IF to_regclass('public.seller_admissions') IS NOT NULL THEN
        EXECUTE 'LOCK TABLE public.seller_admissions IN ACCESS EXCLUSIVE MODE';
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_attribute WHERE attrelid = to_regclass('public.seller_admissions')
                AND attname = 'origin' AND NOT attisdropped) THEN
            EXECUTE 'SELECT 1 FROM public.seller_admissions WHERE origin <> ''person'' LIMIT 1';
            GET DIAGNOSTICS guard_rows = ROW_COUNT;
            IF guard_rows > 0 THEN
                RAISE EXCEPTION 'migration 304 down refused: agent rows or held rows exist (they would read as a person''s)';
            END IF;
        END IF;
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_attribute WHERE attrelid = to_regclass('public.seller_admissions')
                AND attname = 'held_at' AND NOT attisdropped) THEN
            EXECUTE 'SELECT 1 FROM public.seller_admissions WHERE held_at IS NOT NULL LIMIT 1';
            GET DIAGNOSTICS guard_rows = ROW_COUNT;
            IF guard_rows > 0 THEN
                RAISE EXCEPTION 'migration 304 down refused: agent rows or held rows exist (they would read as a person''s)';
            END IF;
        END IF;
    END IF;

    ours := EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t
                    WHERE t.tgrelid = to_regclass('public.seller_admissions')
                      AND t.tgfoid IN (to_regprocedure('public.seller_admissions_guard_insert()'),
                                       to_regprocedure('public.seller_admissions_guard_update()')))
        OR EXISTS (SELECT 1 FROM pg_catalog.pg_constraint k
                   WHERE k.conrelid = to_regclass('public.seller_admissions') AND k.conname = 'ck_seller_admissions_origin');
    ours_clears := EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t
                           WHERE t.tgrelid = to_regclass('public.seller_admission_seller_clears')
                             AND t.tgfoid = to_regprocedure('public.seller_admission_clears_guard()'));
    IF ours_clears THEN
        EXECUTE 'LOCK TABLE public.seller_admission_seller_clears IN ACCESS EXCLUSIVE MODE';
        EXECUTE 'SELECT 1 FROM public.seller_admission_seller_clears LIMIT 1';
        GET DIAGNOSTICS guard_rows = ROW_COUNT;
        IF guard_rows > 0 THEN
            RAISE EXCEPTION 'migration 304 down refused: a person has cleared a seller (the record would be lost)';
        END IF;
    END IF;

    EXECUTE 'DROP FUNCTION IF EXISTS public.seller_may_show(text, text, text, text)';
    EXECUTE 'DROP FUNCTION IF EXISTS public.seller_may_show_detail(text, text, text, text)';
    IF ours THEN
        EXECUTE 'DROP TRIGGER IF EXISTS seller_admissions_guard_insert ON public.seller_admissions';
        EXECUTE 'DROP TRIGGER IF EXISTS seller_admissions_guard_update ON public.seller_admissions';
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_index i WHERE i.indexrelid = to_regclass('public.ix_seller_admissions_key')
                   AND i.indrelid = to_regclass('public.seller_admissions')) THEN
            EXECUTE 'DROP INDEX IF EXISTS public.ix_seller_admissions_key';
        END IF;
        EXECUTE 'ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_held_complete';
        EXECUTE 'ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_evidence';
        EXECUTE 'ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_decision_token';
        EXECUTE 'ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_checks_stage';
        EXECUTE 'ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_live_expiry';
        EXECUTE 'ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_expiry';
        EXECUTE 'ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_decided_at_creation';
        EXECUTE 'ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_decided';
        EXECUTE 'ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_no_person';
        EXECUTE 'ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_one_market';
        EXECUTE 'ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_one_brand';
        EXECUTE 'ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_tier';
        EXECUTE 'ALTER TABLE IF EXISTS public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin';
        EXECUTE 'ALTER TABLE IF EXISTS public.seller_admissions DROP COLUMN IF EXISTS decision_token_sha256';
        EXECUTE 'ALTER TABLE IF EXISTS public.seller_admissions DROP COLUMN IF EXISTS held_reason';
        EXECUTE 'ALTER TABLE IF EXISTS public.seller_admissions DROP COLUMN IF EXISTS held_by';
        EXECUTE 'ALTER TABLE IF EXISTS public.seller_admissions DROP COLUMN IF EXISTS held_at';
        EXECUTE 'ALTER TABLE IF EXISTS public.seller_admissions DROP COLUMN IF EXISTS checks_stage';
        EXECUTE 'ALTER TABLE IF EXISTS public.seller_admissions DROP COLUMN IF EXISTS origin';
    END IF;
    IF ours_clears THEN
        EXECUTE 'DROP TABLE IF EXISTS public.seller_admission_seller_clears';
    END IF;
    EXECUTE 'DROP FUNCTION IF EXISTS public.seller_admissions_guard_insert()';
    EXECUTE 'DROP FUNCTION IF EXISTS public.seller_admissions_guard_update()';
    EXECUTE 'DROP FUNCTION IF EXISTS public.seller_admission_agent_evidence_ok(jsonb)';
    EXECUTE 'DROP FUNCTION IF EXISTS public.seller_admission_refuse_agent(text, text, text)';
    EXECUTE 'DROP FUNCTION IF EXISTS public.seller_admission_standing_ids(text)';
    EXECUTE 'DROP FUNCTION IF EXISTS public.seller_admission_clock(text)';
    EXECUTE 'DROP FUNCTION IF EXISTS public.seller_admission_clears_guard()';
    EXECUTE 'DROP FUNCTION IF EXISTS public.seller_admission_blocked_at(text, text, timestamptz, timestamptz)';
    EXECUTE 'DROP FUNCTION IF EXISTS public.seller_admission_withdrawal_stays_down(text, text)';
    PERFORM pg_catalog.set_config('row_security', session_row_security, true);
    PERFORM pg_catalog.set_config('lock_timeout', session_timeout, true);
    PERFORM pg_catalog.set_config('search_path', session_path, true);
END;
$down$;

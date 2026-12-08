-- Reverses 310 (ADR-033 phase 1 P6, the exclusion guard on the trust record). Run it BEFORE 307's down file: 310's rule
-- reads 307's mark column and 303's settings table, and Postgres refuses to drop either while the rule exists.
-- It removes the trigger zz_catalog_row_trust_exclusion_guard, the functions catalog_row_trust_exclusion_guard(),
-- seller_exclusion_trust_preview(text[]), seller_exclusion_trust_blocks(text) and seller_exclusion_trust_guard_missing(),
-- and the switch column
-- seller_admission_settings.trust_exclusion_on_since. No row of catalog_row_trust is changed: a row the guard blocked
-- keeps SELLER_EXCLUDED until its next write, which the policy then decides alone.
--
-- IT REFUSES, and then changes nothing, while the guard is IN FORCE: the settings row missing, or its
-- trust_exclusion_on_since set. Turn the guard off first with the switch one-off of the follow-up PR (it also recomputes
-- the rows it blocked).
-- A dropped guard would let the next write of an excluded seller's product publish it.
--
-- ONE STATEMENT (one DO block), so a caller that goes on past an error (plain psql -f without ON_ERROR_STOP) has
-- nothing to go on to, and the drops are EXECUTE strings, so a driver that splits on ';' holds no drop in any piece.
-- psql prints the refusal but exits 0 unless ON_ERROR_STOP is set: AFTER RUNNING IT, look at the objects, not the exit
-- code. READ COMMITTED only (as 303's, 304's and 307's down files). It holds both locks from the look to the drops, so
-- the guard cannot be turned on in between.
-- LOCK ORDER. It locks catalog_row_trust (waiting up to 5 s), then the settings table (waiting up to half of
-- deadlock_timeout, at least 1 ms: 0.5 s at the default 1 s). A guarded
-- write takes them in that order inside one statement (the trigger reads settings while the write holds the table), so
-- this order cannot deadlock with one. It can with a transaction that read settings EARLIER (307's triggers do, on
-- any catalog write) and then writes catalog_row_trust: the two wait on each other. Waiting half of deadlock_timeout
-- makes this file the one that gives up, before the deadlock check can cancel the writer, whatever deadlock_timeout
-- is set to: the down run is refused and changes nothing; run it again.
-- A second run, or one on a database without 310, is a no-op.
DO $down$
DECLARE
    session_path CONSTANT pg_catalog.text := pg_catalog.current_setting('search_path');
    session_timeout CONSTANT pg_catalog.text := pg_catalog.current_setting('lock_timeout');
    session_row_security CONSTANT pg_catalog.text := pg_catalog.current_setting('row_security');
    has_column pg_catalog.bool;
    off pg_catalog.bool;
BEGIN
    PERFORM pg_catalog.set_config('search_path', 'pg_catalog, public, pg_temp', true);
    PERFORM pg_catalog.set_config('lock_timeout', '5s', true);
    PERFORM pg_catalog.set_config('row_security', 'off', true);
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'migration 310 down refused: run it at READ COMMITTED';
    END IF;
    IF pg_catalog.to_regclass('public.catalog_row_trust') IS NOT NULL THEN
        EXECUTE 'LOCK TABLE public.catalog_row_trust IN SHARE ROW EXCLUSIVE MODE';
    END IF;
    IF pg_catalog.to_regclass('public.seller_admission_settings') IS NOT NULL THEN
        -- Give up before a writer's deadlock check: half of deadlock_timeout (pg_settings reports it in ms). GREATEST
        -- is SQL syntax, not a function, so it takes no schema.
        PERFORM pg_catalog.set_config('lock_timeout', pg_catalog.format('%sms', GREATEST(CAST(1 AS pg_catalog.int8),
            (SELECT CAST(s.setting AS pg_catalog.int8) / 2 FROM pg_catalog.pg_settings s
             WHERE s.name = 'deadlock_timeout'))), true);
        EXECUTE 'LOCK TABLE public.seller_admission_settings IN ACCESS EXCLUSIVE MODE';
        has_column := EXISTS (
            SELECT 1 FROM pg_catalog.pg_attribute
            WHERE attrelid = pg_catalog.to_regclass('public.seller_admission_settings')
              AND attname = 'trust_exclusion_on_since' AND NOT attisdropped);
        IF has_column THEN
            -- Off only when the one row is there and says so (the rule's own reading of the switch).
            EXECUTE 'SELECT EXISTS (SELECT 1 FROM public.seller_admission_settings WHERE id AND trust_exclusion_on_since IS NULL)'
                INTO off;
            IF NOT off THEN
                RAISE EXCEPTION 'migration 310 down refused: the trust guard is in force (seller_admission_settings has no row, or its trust_exclusion_on_since is set); turn it off first (the follow-up PR''s switch one-off)';
            END IF;
        END IF;
    END IF;
    IF pg_catalog.to_regclass('public.catalog_row_trust') IS NOT NULL THEN
        EXECUTE 'DROP TRIGGER IF EXISTS zz_catalog_row_trust_exclusion_guard ON public.catalog_row_trust';
    END IF;
    EXECUTE 'DROP FUNCTION IF EXISTS public.catalog_row_trust_exclusion_guard()';
    EXECUTE 'DROP FUNCTION IF EXISTS public.seller_exclusion_trust_preview(pg_catalog.text[])';
    EXECUTE 'DROP FUNCTION IF EXISTS public.seller_exclusion_trust_guard_missing()';
    EXECUTE 'DROP FUNCTION IF EXISTS public.seller_exclusion_trust_blocks(pg_catalog.text)';
    IF pg_catalog.to_regclass('public.seller_admission_settings') IS NOT NULL THEN
        EXECUTE 'ALTER TABLE public.seller_admission_settings DROP COLUMN IF EXISTS trust_exclusion_on_since';
    END IF;
    PERFORM pg_catalog.set_config('row_security', session_row_security, true);
    PERFORM pg_catalog.set_config('lock_timeout', session_timeout, true);
    PERFORM pg_catalog.set_config('search_path', session_path, true);
END;
$down$;

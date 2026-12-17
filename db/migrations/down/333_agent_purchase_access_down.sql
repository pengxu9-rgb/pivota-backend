-- Reverses 333, ONE statement: refused while either append-only table holds any row: the history
-- (agent_purchase_access_events) or a partner-terms acceptance (agent_terms_acceptances). Which agents were approved and
-- suspended, by whom and why, and who accepted which terms when, cannot be read again from anywhere once dropped. The
-- statuses and checks themselves are recomputed by the job's next run, so with no history they do not block. Every
-- table is locked first (ACCESS EXCLUSIVE), so no row is committed between the check and the drop, and the check
-- refuses outside READ COMMITTED (a snapshot older than the lock could miss a row).
-- Turn AGENT_PURCHASE_ACCESS_READ_ENABLED, AGENT_PURCHASE_ACCESS_JOB_ENABLED and AGENT_GO_LIVE_ROUTES_ENABLED off
-- first. Applied like 333, as a gated one-off under its own go, by scripts/ops/apply_parted_migration.py (dry run first).

-- @part 1-down transaction
DO $down$
BEGIN
    PERFORM pg_catalog.set_config('search_path', 'pg_catalog, pg_temp', true);
    PERFORM pg_catalog.set_config('lock_timeout', '5s', true);
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '333 down refused: run it in READ COMMITTED';
    END IF;
    IF pg_catalog.to_regclass('public.agent_purchase_access') IS NOT NULL THEN
        LOCK TABLE public.agent_purchase_access IN ACCESS EXCLUSIVE MODE;
    END IF;
    IF pg_catalog.to_regclass('public.agent_purchase_access_checks') IS NOT NULL THEN
        LOCK TABLE public.agent_purchase_access_checks IN ACCESS EXCLUSIVE MODE;
    END IF;
    IF pg_catalog.to_regclass('public.agent_purchase_access_events') IS NOT NULL THEN
        LOCK TABLE public.agent_purchase_access_events IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.agent_purchase_access_events) THEN
            RAISE EXCEPTION '333 down refused: public.agent_purchase_access_events holds history';
        END IF;
    END IF;
    IF pg_catalog.to_regclass('public.agent_terms_acceptances') IS NOT NULL THEN
        LOCK TABLE public.agent_terms_acceptances IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.agent_terms_acceptances) THEN
            RAISE EXCEPTION '333 down refused: public.agent_terms_acceptances holds acceptances';
        END IF;
    END IF;
    DROP TABLE IF EXISTS public.agent_terms_acceptances;
    DROP TABLE IF EXISTS public.agent_purchase_access_events;
    DROP FUNCTION IF EXISTS public.agent_purchase_access_append_only();
    DROP TABLE IF EXISTS public.agent_purchase_access_checks;
    DROP TABLE IF EXISTS public.agent_purchase_access;
END
$down$;

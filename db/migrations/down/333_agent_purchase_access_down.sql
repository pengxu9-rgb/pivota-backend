-- Reverses 333, ONE statement: refused while any row records a staff decision (an approval or suspension whose
-- approver is not `auto:`). Who approved an agent for production purchases, and when, cannot be read again from
-- anywhere once dropped. The job's own rows (statuses, checks, sandbox auto-approvals) are recomputed by its next run,
-- so they do not block. Both tables are locked first (ACCESS EXCLUSIVE), so no row is committed between the check and
-- the drop, and the check refuses outside READ COMMITTED (a snapshot older than the lock could miss a row).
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
        IF pg_catalog.to_regclass('public.agent_purchase_access_checks') IS NOT NULL THEN
            LOCK TABLE public.agent_purchase_access_checks IN ACCESS EXCLUSIVE MODE;
        END IF;
        IF EXISTS (SELECT 1 FROM public.agent_purchase_access
                    WHERE (approved_by IS NOT NULL AND approved_by::text NOT LIKE 'auto:%')
                       OR (suspended_by IS NOT NULL AND suspended_by::text NOT LIKE 'auto:%')) THEN
            RAISE EXCEPTION '333 down refused: public.agent_purchase_access holds staff decisions';
        END IF;
    END IF;
    DROP TABLE IF EXISTS public.agent_purchase_access_checks;
    DROP TABLE IF EXISTS public.agent_purchase_access;
END
$down$;

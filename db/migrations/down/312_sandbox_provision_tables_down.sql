-- Reverses 312, ONE statement (a refusal in its own statement is printed and then passed by a plain `psql -f`).
-- Refused while any sandbox agent has an owner row: those rows are the only record of which developer made which
-- sandbox agent, and without them every portal op on those agents is refused (not_owner). provision_requests and
-- provision_idempotency are short-lived bookkeeping and go with the tables. Run in READ COMMITTED; the lock is taken
-- before the look, so a row written while this runs is seen, not dropped.
DO $down$
BEGIN
    PERFORM pg_catalog.set_config('search_path', 'pg_catalog, pg_temp', true);
    PERFORM pg_catalog.set_config('lock_timeout', '5s', true);
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '312 down refused: run it in READ COMMITTED';
    END IF;
    IF pg_catalog.to_regclass('public.sandbox_agent_owners') IS NOT NULL THEN
        EXECUTE 'LOCK TABLE public.sandbox_agent_owners IN ACCESS EXCLUSIVE MODE';
        IF EXISTS (SELECT 1 FROM public.sandbox_agent_owners) THEN
            RAISE EXCEPTION '312 down refused: public.sandbox_agent_owners holds owner rows';
        END IF;
        EXECUTE 'DROP TABLE public.sandbox_agent_owners';
    END IF;
    EXECUTE 'DROP FUNCTION IF EXISTS public.prevent_sandbox_agent_owner_update()';
    EXECUTE 'DROP TABLE IF EXISTS public.provision_requests';
    EXECUTE 'DROP TABLE IF EXISTS public.provision_idempotency';
END
$down$;

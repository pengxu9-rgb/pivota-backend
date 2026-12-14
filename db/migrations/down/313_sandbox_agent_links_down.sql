-- Reverses 313, ONE statement (a refusal in its own statement is printed and then passed by a plain `psql -f`).
-- Refused while any link exists, active or unlinked: the links are the only record of which sandbox agent each
-- portal developer was given, and production keeps no other copy. Empty: the table, its trigger and its function go,
-- and a second run is a no-op. Run in READ COMMITTED; the lock is taken before the look.
DO $down$
BEGIN
    PERFORM pg_catalog.set_config('search_path', 'pg_catalog, pg_temp', true);
    PERFORM pg_catalog.set_config('lock_timeout', '5s', true);
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '313 down refused: run it in READ COMMITTED';
    END IF;
    IF pg_catalog.to_regclass('public.sandbox_agent_links') IS NOT NULL THEN
        EXECUTE 'LOCK TABLE public.sandbox_agent_links IN ACCESS EXCLUSIVE MODE';
        IF EXISTS (SELECT 1 FROM public.sandbox_agent_links) THEN
            RAISE EXCEPTION '313 down refused: public.sandbox_agent_links holds links';
        END IF;
        EXECUTE 'DROP TABLE public.sandbox_agent_links';
    END IF;
    EXECUTE 'DROP FUNCTION IF EXISTS public.guard_sandbox_agent_link_change()';
END
$down$;

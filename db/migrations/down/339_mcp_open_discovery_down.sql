-- @part 1-down transaction
DO $down$
BEGIN
    PERFORM pg_catalog.set_config('search_path', 'pg_catalog, pg_temp', true);
    PERFORM pg_catalog.set_config('lock_timeout', '3s', true);
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '339 down requires READ COMMITTED';
    END IF;
    LOCK TABLE public.mcp_open_discovery_grants, public.mcp_open_discovery_clients, public.mcp_open_discovery_quotas IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT FROM public.mcp_open_discovery_clients) THEN
        RAISE EXCEPTION '339 down refused while registrations exist';
    END IF;
    DROP TABLE public.mcp_open_discovery_grants, public.mcp_open_discovery_clients, public.mcp_open_discovery_quotas;
END
$down$;

-- Run with psql -X -v ON_ERROR_STOP=1 as the web service identity after
-- separately approved DDL and before activation. Do not print client IDs.
BEGIN READ ONLY;
SET LOCAL statement_timeout = '3s';
SET LOCAL search_path = pg_catalog, pg_temp;
DO $preflight$
DECLARE item record;
BEGIN
    IF EXISTS (SELECT FROM public.mcp_oauth_clients WHERE left(client_id, 5) = 'mcpd_') THEN
        RAISE EXCEPTION 'Reserved discovery prefix in commerce registry';
    END IF;
    FOR item IN SELECT * FROM (VALUES
        ('public.mcp_open_discovery_clients', ARRAY['SELECT','INSERT']),
        ('public.mcp_open_discovery_quotas', ARRAY['SELECT','INSERT','UPDATE','DELETE']),
        ('public.mcp_open_discovery_grants', ARRAY['SELECT','INSERT','UPDATE','DELETE']),
        ('public.shop_users', ARRAY['SELECT']),
        ('public.mcp_oauth_codes', ARRAY['SELECT','INSERT','UPDATE']),
        ('public.mcp_oauth_refresh', ARRAY['SELECT','INSERT','UPDATE'])
    ) AS t(relation, required)
    LOOP
        IF EXISTS (SELECT FROM unnest(item.required) AS p
                   WHERE has_table_privilege(current_user, item.relation, p) IS NOT TRUE) THEN
            RAISE EXCEPTION 'Insufficient discovery privileges on %', item.relation;
        END IF;
    END LOOP;
END
$preflight$;
ROLLBACK;

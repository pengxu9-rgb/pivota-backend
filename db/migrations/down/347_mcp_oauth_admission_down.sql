-- Disable on every replica first. Retain the table until the last budget and consent expire.
-- @part 1-down transaction
SET LOCAL lock_timeout = '3s';
SET LOCAL search_path = pg_catalog, pg_temp;
DO $down$
BEGIN
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '347 down requires READ COMMITTED';
    END IF;
    LOCK TABLE public.mcp_oauth_admission IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT FROM public.mcp_oauth_admission WHERE expires_at > EXTRACT(epoch FROM clock_timestamp())) THEN
        RAISE EXCEPTION '347 down refused while OAuth admission records remain active';
    END IF;
    DROP TABLE public.mcp_oauth_admission;
END
$down$;

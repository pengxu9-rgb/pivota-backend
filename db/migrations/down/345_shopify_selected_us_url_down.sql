-- Disable AGENPAZ_SHOPIFY_SELECTED_US_URL_ENABLED first. No evidence may be discarded.
-- @part 1-down transaction
DO $down$
BEGIN
    PERFORM set_config('search_path', 'pg_catalog, pg_temp', true);
    PERFORM set_config('lock_timeout', '3s', true);
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '345 down refused: run it in READ COMMITTED';
    END IF;
    IF to_regclass('public.a2a_shopify_link_evidence') IS NULL THEN
        RETURN;
    END IF;
    LOCK TABLE public.a2a_shopify_link_evidence IN ACCESS EXCLUSIVE MODE;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_attribute
         WHERE attrelid = to_regclass('public.a2a_shopify_link_evidence')
           AND attname = 'us_url_proof' AND NOT attisdropped) THEN
        RETURN;
    END IF;
    IF EXISTS (SELECT 1 FROM public.a2a_shopify_link_evidence WHERE us_url_proof IS NOT NULL) THEN
        RAISE EXCEPTION '345 down refused: purchases keep US URL evidence';
    END IF;
    ALTER TABLE public.a2a_shopify_link_evidence DROP COLUMN us_url_proof;
END
$down$;

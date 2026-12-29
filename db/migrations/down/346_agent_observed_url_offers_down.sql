-- Reverses 346, ONE statement: refused while any row exists so observed offer rows are never dropped accidentally.
-- Disable STOREFRONT_READ_OFFER_INGESTION and OFFERS_RESOLVE_AGENT_URL_OFFERS first, delete the rows on purpose,
-- then run this. The table is locked first (ACCESS EXCLUSIVE), and the check refuses outside READ COMMITTED.
-- Applied like 346, as a gated one-off under its own go, by scripts/ops/apply_parted_migration.py (dry run first).

-- @part 1-down transaction
DO $down$
BEGIN
    PERFORM pg_catalog.set_config('search_path', 'pg_catalog, pg_temp', true);
    PERFORM pg_catalog.set_config('lock_timeout', '5s', true);
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '346 down refused: run it in READ COMMITTED';
    END IF;
    IF pg_catalog.to_regclass('public.agent_observed_url_offers') IS NOT NULL THEN
        LOCK TABLE public.agent_observed_url_offers IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.agent_observed_url_offers) THEN
            RAISE EXCEPTION '346 down refused: public.agent_observed_url_offers holds rows';
        END IF;
    END IF;
    DROP TABLE IF EXISTS public.agent_observed_url_offers;
END
$down$;

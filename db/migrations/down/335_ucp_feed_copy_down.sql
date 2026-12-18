-- Reverses 335 (the granted-feed copy), ONE statement. The copy is rebuilt by the source's next full snapshot, so the
-- down drops it with its rows; nothing in it is the only record of anything. Every table is locked first (ACCESS
-- EXCLUSIVE), so no poll commits between the locks and the drop, and it refuses outside READ COMMITTED like the other
-- downs. Set SHOPLINE_FEED_LANE=off and stop the feed job first.
-- Applied like 335, as a gated one-off under its own go, by scripts/ops/apply_parted_migration.py (dry run first).

-- @part 1-down transaction
DO $down$
BEGIN
    PERFORM pg_catalog.set_config('search_path', 'pg_catalog, pg_temp', true);
    PERFORM pg_catalog.set_config('lock_timeout', '5s', true);
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '335 down refused: run it in READ COMMITTED';
    END IF;
    IF pg_catalog.to_regclass('public.ucp_feed_polls') IS NOT NULL THEN
        LOCK TABLE public.ucp_feed_polls IN ACCESS EXCLUSIVE MODE;
    END IF;
    IF pg_catalog.to_regclass('public.ucp_feed_snapshots') IS NOT NULL THEN
        LOCK TABLE public.ucp_feed_snapshots IN ACCESS EXCLUSIVE MODE;
    END IF;
    IF pg_catalog.to_regclass('public.ucp_feed_records') IS NOT NULL THEN
        LOCK TABLE public.ucp_feed_records IN ACCESS EXCLUSIVE MODE;
    END IF;
    IF pg_catalog.to_regclass('public.ucp_feed_merchants') IS NOT NULL THEN
        LOCK TABLE public.ucp_feed_merchants IN ACCESS EXCLUSIVE MODE;
    END IF;
    DROP TABLE IF EXISTS public.ucp_feed_merchants;
    DROP TABLE IF EXISTS public.ucp_feed_records;
    DROP TABLE IF EXISTS public.ucp_feed_snapshots;
    DROP TABLE IF EXISTS public.ucp_feed_polls;
END
$down$;

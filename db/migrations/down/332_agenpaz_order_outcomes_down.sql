-- Reverses 332 (the table, its index and the sweep's index on the purchases), ONE statement: refused while any
-- outcome row exists (each row is what one finished order proved; it cannot be read again from anywhere once
-- dropped), so nothing is dropped. The table is locked first (ACCESS
-- EXCLUSIVE), so no row is committed between the check and the drop, and the check refuses outside READ COMMITTED
-- (a snapshot older than the lock could miss a row). Empty: the table goes.
-- Turn AGENPAZ_ORDER_WRITEBACK_ENABLED off first, then delete the rows on purpose, then run this.
-- Applied like 332, as a gated one-off under its own go, by scripts/ops/apply_parted_migration.py (dry run first).

-- @part 1-down transaction
DO $down$
BEGIN
    PERFORM pg_catalog.set_config('search_path', 'pg_catalog, pg_temp', true);
    PERFORM pg_catalog.set_config('lock_timeout', '5s', true);
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '332 down refused: run it in READ COMMITTED';
    END IF;
    IF pg_catalog.to_regclass('public.agenpaz_order_outcomes') IS NOT NULL THEN
        LOCK TABLE public.agenpaz_order_outcomes IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.agenpaz_order_outcomes) THEN
            RAISE EXCEPTION '332 down refused: public.agenpaz_order_outcomes holds outcome rows';
        END IF;
    END IF;
    -- The sweep's index on the purchases (part 2 of 332): ACCESS EXCLUSIVE on public.a2a_rail_purchases for an
    -- instant, under the 5 s lock_timeout above (a timeout rolls everything back; rerun).
    DROP INDEX IF EXISTS public.ix_a2a_rail_purchases_agenpaz_ended;
    DROP TABLE IF EXISTS public.agenpaz_order_outcomes;
END
$down$;

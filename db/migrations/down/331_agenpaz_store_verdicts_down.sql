-- Reverses 331, ONE statement: refused while any verdict row exists (a negative keeps buyers away from a store whose
-- checkout refused us; dropping it would send them back before it expires), so nothing is dropped. The table is
-- locked first (ACCESS EXCLUSIVE), so no row is committed between the check and the drop, and the check refuses
-- outside READ COMMITTED (a snapshot older than the lock could miss a row). Empty: the table goes.
-- Clear AGENPAZ_DYNAMIC_PURCHASE_AGENT_IDS first, then delete the rows on purpose, then run this.
-- Applied like 331, as a gated one-off under its own go, by scripts/ops/apply_parted_migration.py (dry run first).

-- @part 1-down transaction
DO $down$
BEGIN
    PERFORM pg_catalog.set_config('search_path', 'pg_catalog, pg_temp', true);
    PERFORM pg_catalog.set_config('lock_timeout', '5s', true);
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '331 down refused: run it in READ COMMITTED';
    END IF;
    IF pg_catalog.to_regclass('public.agenpaz_store_verdicts') IS NOT NULL THEN
        LOCK TABLE public.agenpaz_store_verdicts IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.agenpaz_store_verdicts) THEN
            RAISE EXCEPTION '331 down refused: public.agenpaz_store_verdicts holds verdict rows';
        END IF;
    END IF;
    DROP TABLE IF EXISTS public.agenpaz_store_verdicts;
END
$down$;

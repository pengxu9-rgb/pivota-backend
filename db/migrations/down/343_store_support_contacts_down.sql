-- Reverses 343, ONE statement: refused while any row exists (withheld_at is a person's decision that no job can find
-- out again), so nothing is dropped. The table is locked first (ACCESS EXCLUSIVE), so no row is committed between the
-- check and the drop, and the check refuses outside READ COMMITTED (a snapshot older than the lock could miss a row).
-- Empty: the table goes. Turn STORE_SUPPORT_CONTACT_SAVE_ENABLED and STORE_SUPPORT_CONTACT_READ_ENABLED off first, then
-- delete the rows on purpose, then run this.
-- Applied like 343, as a gated one-off under its own go, by scripts/ops/apply_parted_migration.py (dry run first).

-- @part 1-down transaction
DO $down$
BEGIN
    PERFORM pg_catalog.set_config('search_path', 'pg_catalog, pg_temp', true);
    PERFORM pg_catalog.set_config('lock_timeout', '5s', true);
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '343 down refused: run it in READ COMMITTED';
    END IF;
    IF pg_catalog.to_regclass('public.store_support_contacts') IS NOT NULL THEN
        LOCK TABLE public.store_support_contacts IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.store_support_contacts) THEN
            RAISE EXCEPTION '343 down refused: public.store_support_contacts holds rows';
        END IF;
    END IF;
    DROP TABLE IF EXISTS public.store_support_contacts;
END
$down$;

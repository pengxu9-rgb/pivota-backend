-- Reverses 323, ONE statement: refused while any stop row exists (each is the record of who stopped the rail's
-- completes, and why, and who cleared it), so nothing is dropped. The table is locked first (ACCESS EXCLUSIVE), so no
-- row is committed between the check and the drop. Empty: the table and its index go. Without the table every Shop
-- Pay complete is refused (fail closed), so turn SHOP_PAY_COMPLETE_ENABLED off first.
-- Applied like 323, as a gated one-off under its own go, by scripts/ops/apply_parted_migration.py (dry run first):
--     scripts/ops/run_oneoff_job.sh scripts/ops/apply_parted_migration.py db/migrations/down/323_shop_pay_rail_stops_down.sql
--     scripts/ops/run_oneoff_job.sh scripts/ops/apply_parted_migration.py db/migrations/down/323_shop_pay_rail_stops_down.sql --apply
-- One part, one transaction: a refusal or a lock timeout rolls all of it back. It runs only in READ COMMITTED (under
-- REPEATABLE READ or SERIALIZABLE the row check reads the snapshot taken before the LOCK, and could miss a stop row
-- committed just before it) and pins its own search_path.

-- @part 1-down transaction
DO $down$
BEGIN
    PERFORM pg_catalog.set_config('search_path', 'pg_catalog, pg_temp', true);
    PERFORM pg_catalog.set_config('lock_timeout', '5s', true);
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '323 down refused: run it in READ COMMITTED';
    END IF;
    IF pg_catalog.to_regclass('public.shop_pay_rail_stops') IS NOT NULL THEN
        LOCK TABLE public.shop_pay_rail_stops IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.shop_pay_rail_stops) THEN
            RAISE EXCEPTION '323 down refused: public.shop_pay_rail_stops holds stop rows';
        END IF;
    END IF;
    DROP TABLE IF EXISTS public.shop_pay_rail_stops;
END
$down$;

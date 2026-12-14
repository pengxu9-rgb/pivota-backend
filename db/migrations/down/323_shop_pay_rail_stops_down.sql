-- Reverses 323, ONE statement: refused while any stop row exists (each is the record of who stopped the rail's
-- completes, and why, and who cleared it), so nothing is dropped. The table is locked first (ACCESS EXCLUSIVE), so no
-- row is committed between the check and the drop. Empty: the table and its index go. Without the table every Shop
-- Pay complete is refused (fail closed), so turn SHOP_PAY_COMPLETE_ENABLED off first.
-- Applied like 323, as a gated one-off under its own go, by scripts/ops/apply_parted_migration.py (dry run first):
--     scripts/ops/run_oneoff_job.sh scripts/ops/apply_parted_migration.py db/migrations/down/323_shop_pay_rail_stops_down.sql
--     scripts/ops/run_oneoff_job.sh scripts/ops/apply_parted_migration.py db/migrations/down/323_shop_pay_rail_stops_down.sql --apply
-- One part, one transaction: a refusal or a lock timeout rolls all of it back.

-- @part 1-down transaction
DO $down$
BEGIN
    SET LOCAL lock_timeout = '5s';
    IF to_regclass('public.shop_pay_rail_stops') IS NOT NULL THEN
        LOCK TABLE public.shop_pay_rail_stops IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.shop_pay_rail_stops) THEN
            RAISE EXCEPTION '323 down refused: public.shop_pay_rail_stops holds stop rows';
        END IF;
    END IF;
    DROP TABLE IF EXISTS public.shop_pay_rail_stops;
END
$down$;

-- Hand-applied rollback of 328, after AGENPAS_VIC_CHECKOUT_ENABLED is off and every limit purchase has ended and been
-- read. ONE statement: it locks, looks, refuses or drops, so a plain `psql -f` cannot print a refusal and drop anyway.
-- Refused while any row (terminal ones included: the receipt reads them) is marked as paid from a limit, and outside
-- READ COMMITTED (the row check would read a snapshot from before the lock). Applied with
-- scripts/ops/apply_parted_migration.py, like 328.

-- @part 1-down transaction
DO $down$
BEGIN
    PERFORM set_config('search_path', 'pg_catalog, pg_temp', true);
    PERFORM set_config('lock_timeout', '3s', true);
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '328 down refused: run it in READ COMMITTED';
    END IF;
    IF to_regclass('public.a2a_rail_purchases') IS NULL THEN
        RETURN;
    END IF;
    LOCK TABLE public.a2a_rail_purchases IN ACCESS EXCLUSIVE MODE;
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute
                    WHERE attrelid = 'public.a2a_rail_purchases'::pg_catalog.regclass
                      AND attname = 'payment_mode' AND NOT attisdropped) THEN
        RETURN;
    END IF;
    IF EXISTS (SELECT 1 FROM public.a2a_rail_purchases WHERE payment_mode IS NOT NULL) THEN
        RAISE EXCEPTION '328 down refused: purchases paid from a limit exist';
    END IF;
    EXECUTE 'ALTER TABLE public.a2a_rail_purchases DROP COLUMN payment_mode';
END
$down$;

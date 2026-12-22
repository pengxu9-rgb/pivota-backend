-- Hand-applied rollback of 342, after PAYMENT_METHOD_CHOICE_ENABLED is off. ONE statement: it locks, looks, refuses or
-- drops, so a plain `psql -f` cannot print a refusal and drop anyway. Refused while any purchase on either rail states a
-- payment method (the wrong-card rule reads it on one still open), and outside READ COMMITTED (the row check would read
-- a snapshot from before the lock). Applied with scripts/ops/apply_parted_migration.py, like 342.

-- @part 1-down transaction
DO $down$
DECLARE
    rail_table text;
    used boolean;
BEGIN
    PERFORM set_config('search_path', 'pg_catalog, pg_temp', true);
    PERFORM set_config('lock_timeout', '3s', true);
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '342 down refused: run it in READ COMMITTED';
    END IF;
    FOREACH rail_table IN ARRAY ARRAY['a2a_rail_purchases', 'reap_agentic_purchases'] LOOP
        CONTINUE WHEN to_regclass('public.' || rail_table) IS NULL;
        EXECUTE format('LOCK TABLE public.%I IN ACCESS EXCLUSIVE MODE', rail_table);
        CONTINUE WHEN NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_attribute
             WHERE attrelid = to_regclass('public.' || rail_table)
               AND attname = 'stated_payment_method' AND NOT attisdropped);
        EXECUTE format('SELECT EXISTS (SELECT 1 FROM public.%I WHERE stated_payment_method IS NOT NULL)', rail_table)
           INTO used;
        IF used THEN
            RAISE EXCEPTION '342 down refused: % holds stated payment methods', rail_table;
        END IF;
        EXECUTE format('ALTER TABLE public.%I DROP COLUMN stated_payment_method', rail_table);
    END LOOP;
END
$down$;

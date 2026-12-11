-- Reverses 317, ONE statement: refused while any Shop Pay consent exists (rail 'shop_pay' or step 'wallet_sign_in':
-- the record of what a buyer accepted), so nothing is narrowed under a row. The table is locked first (ACCESS
-- EXCLUSIVE), so no consent is committed between the check and the narrowing, and the block refuses outside READ
-- COMMITTED (a REPEATABLE READ snapshot could predate a row committed before the lock). Empty of them: both CHECKs go
-- back to 293's lists, in 293's spelling.
-- First switch SHOP_PAY_RAIL_SCHEMA_ENABLED off: with it on, the boot heal (db/agent_purchase_consents) widens both
-- CHECKs again at the next start. (AGENPAS_SHOP_PAY_ENABLED off too: with no sign-in step no Shop Pay page works.)
-- Applied like 317, as a gated one-off under its own go, by scripts/ops/apply_parted_migration.py (dry run first):
--     scripts/ops/run_oneoff_job.sh scripts/ops/apply_parted_migration.py db/migrations/down/317_agent_purchase_consents_shop_pay_down.sql
--     scripts/ops/run_oneoff_job.sh scripts/ops/apply_parted_migration.py db/migrations/down/317_agent_purchase_consents_shop_pay_down.sql --apply
-- One part, one transaction, one statement: a refusal or a lock timeout rolls all of it back, and a plain `psql -f`
-- with no flags cannot run the narrowing after a refusal (there is no later statement to run).

-- @part 1-down transaction
DO $down$
BEGIN
    PERFORM pg_catalog.set_config('search_path', 'pg_catalog, pg_temp', true);
    PERFORM pg_catalog.set_config('lock_timeout', '5s', true);
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '317 down refused: run it under READ COMMITTED';
    END IF;
    LOCK TABLE public.agent_purchase_consents IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM public.agent_purchase_consents WHERE rail = 'shop_pay') THEN
        RAISE EXCEPTION '317 down refused: public.agent_purchase_consents holds Shop Pay consents';
    END IF;
    IF EXISTS (SELECT 1 FROM public.agent_purchase_consents WHERE step = 'wallet_sign_in') THEN
        RAISE EXCEPTION '317 down refused: public.agent_purchase_consents holds wallet_sign_in consents';
    END IF;
    EXECUTE 'ALTER TABLE public.agent_purchase_consents DROP CONSTRAINT IF EXISTS ck_agent_purchase_consents_rail';
    EXECUTE 'ALTER TABLE public.agent_purchase_consents ADD CONSTRAINT ck_agent_purchase_consents_rail CHECK (rail IN (''reap'', ''a2a''))';
    EXECUTE 'ALTER TABLE public.agent_purchase_consents DROP CONSTRAINT IF EXISTS ck_agent_purchase_consents_step';
    EXECUTE 'ALTER TABLE public.agent_purchase_consents ADD CONSTRAINT ck_agent_purchase_consents_step CHECK (step IN (''card_binding'', ''approval'', ''shipping_address''))';
END
$down$;

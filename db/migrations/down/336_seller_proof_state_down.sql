-- Reverses 336 in one statement, even under plain psql. Set SELLER_PROOF_STATE=off first.
-- Refuse while any proof, purchase or audit row exists. The locks protect each read through the drop.
-- READ COMMITTED gives the checks fresh snapshots after waiting for concurrent writers.
-- Applied like 336, as a gated one-off under its own go, by scripts/ops/apply_parted_migration.py (dry run first).

-- @part 1-down transaction
DO $down$
DECLARE
    has_state boolean;
    has_orders boolean;
    has_lifts boolean;
BEGIN
    PERFORM pg_catalog.set_config('search_path', 'pg_catalog, pg_temp', true);
    PERFORM pg_catalog.set_config('lock_timeout', '5s', true);
    PERFORM pg_catalog.set_config('row_security', 'off', true);
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '336 down refused: run it in READ COMMITTED';
    END IF;
    has_state := pg_catalog.to_regclass('public.seller_proof_state') IS NOT NULL;
    has_orders := pg_catalog.to_regclass('public.seller_proof_orders') IS NOT NULL;
    has_lifts := pg_catalog.to_regclass('public.seller_proof_lifts') IS NOT NULL;
    IF has_state THEN
        LOCK TABLE public.seller_proof_state IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.seller_proof_state) THEN
            RAISE EXCEPTION '336 down refused: public.seller_proof_state holds rows';
        END IF;
    END IF;
    IF has_orders THEN
        LOCK TABLE public.seller_proof_orders IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.seller_proof_orders) THEN
            RAISE EXCEPTION '336 down refused: public.seller_proof_orders holds rows';
        END IF;
    END IF;
    IF has_lifts THEN
        LOCK TABLE public.seller_proof_lifts IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.seller_proof_lifts) THEN
            RAISE EXCEPTION '336 down refused: public.seller_proof_lifts holds rows';
        END IF;
    END IF;
    -- Drop only relations we locked, including when resuming from a partially absent schema.
    IF has_lifts THEN DROP TABLE public.seller_proof_lifts; END IF;
    IF has_orders THEN DROP TABLE public.seller_proof_orders; END IF;
    IF has_state THEN DROP TABLE public.seller_proof_state; END IF;
END
$down$;

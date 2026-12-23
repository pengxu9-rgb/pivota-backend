-- Hand-applied rollback of 344, after AGENPAZ_PROMOTION_CART_DISCOUNT_ENABLED is off. ONE statement: it locks, looks,
-- refuses or drops, so a plain `psql -f` cannot print a refusal and drop anyway. Refused while any purchase keeps a
-- store discount (a finished order's price is judged with it), and outside READ COMMITTED (the row check would read a
-- snapshot from before the lock). Applied with scripts/ops/apply_parted_migration.py, like 344.

-- @part 1-down transaction
DO $down$
BEGIN
    PERFORM set_config('search_path', 'pg_catalog, pg_temp', true);
    PERFORM set_config('lock_timeout', '3s', true);
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '344 down refused: run it in READ COMMITTED';
    END IF;
    IF to_regclass('public.a2a_shopify_link_evidence') IS NULL THEN
        RETURN;
    END IF;
    LOCK TABLE public.a2a_shopify_link_evidence IN ACCESS EXCLUSIVE MODE;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_attribute
         WHERE attrelid = to_regclass('public.a2a_shopify_link_evidence')
           AND attname = 'store_discount_minor' AND NOT attisdropped) THEN
        RETURN;
    END IF;
    IF EXISTS (SELECT 1 FROM public.a2a_shopify_link_evidence WHERE store_discount_minor IS NOT NULL) THEN
        RAISE EXCEPTION '344 down refused: purchases keep a store discount';
    END IF;
    ALTER TABLE public.a2a_shopify_link_evidence DROP COLUMN store_discount_minor;
END
$down$;

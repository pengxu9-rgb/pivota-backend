-- Hand-applied reversal after the basket writers are disabled. A store row may
-- name a purchase the buyer approved, and a proof records the buyer's presence; refuse to drop nonempty tables.
-- Before a down, BOTH cron off switches must be set (AGENT_PRODUCT_BASKET_PLACE_DISABLED and _PURGE_DISABLED).
-- @part 1-down transaction
DO $down$
BEGIN
    SET LOCAL lock_timeout = '3s';
    IF to_regclass('public.agent_product_baskets') IS NOT NULL THEN
        LOCK TABLE public.agent_product_baskets IN ACCESS EXCLUSIVE MODE;
        IF to_regclass('public.agent_product_basket_stores') IS NOT NULL THEN
            LOCK TABLE public.agent_product_basket_stores IN ACCESS EXCLUSIVE MODE;
            IF EXISTS (SELECT 1 FROM public.agent_product_basket_stores) THEN
                RAISE EXCEPTION '327 down refused: agent_product_basket_stores is not empty';
            END IF;
            DROP TABLE public.agent_product_basket_stores;
        END IF;
        IF to_regclass('public.agent_product_basket_proofs') IS NOT NULL THEN
            LOCK TABLE public.agent_product_basket_proofs IN ACCESS EXCLUSIVE MODE;
            IF EXISTS (SELECT 1 FROM public.agent_product_basket_proofs) THEN
                RAISE EXCEPTION '327 down refused: agent_product_basket_proofs is not empty';
            END IF;
            DROP TABLE public.agent_product_basket_proofs;
        END IF;
        IF EXISTS (SELECT 1 FROM public.agent_product_baskets) THEN
            RAISE EXCEPTION '327 down refused: agent_product_baskets is not empty';
        END IF;
        DROP TABLE public.agent_product_baskets;
    END IF;
END
$down$;

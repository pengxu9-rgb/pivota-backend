-- Reverses 316, ONE statement: refused while any Shop Pay purchase exists, in its own table or as a parent row (they
-- are the record of what Pivota sent to a store on the buyer's behalf), so nothing is dropped. Both tables are locked
-- first (ACCESS EXCLUSIVE), so no purchase is committed between the check and the drop. Empty: the parent's CHECKs go
-- back to 268's lists, both tables go (the guard trigger with its table), and the guard function.
-- Applied the same way as 316: by hand, as a gated one-off.
DO $down$
BEGIN
    SET LOCAL lock_timeout = '5s';
    LOCK TABLE public.agent_purchases IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM public.agent_purchases WHERE rail = 'shop_pay' OR executor = 'ucp_complete') THEN
        RAISE EXCEPTION '316 down refused: public.agent_purchases holds Shop Pay purchases';
    END IF;
    IF to_regclass('public.shop_pay_purchases') IS NOT NULL THEN
        LOCK TABLE public.shop_pay_purchases IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.shop_pay_purchases) THEN
            RAISE EXCEPTION '316 down refused: public.shop_pay_purchases holds purchases';
        END IF;
    END IF;
    ALTER TABLE public.agent_purchases DROP CONSTRAINT IF EXISTS ck_agent_purchases_rail;
    ALTER TABLE public.agent_purchases ADD CONSTRAINT ck_agent_purchases_rail CHECK (rail IN ('reap', 'a2a'));
    ALTER TABLE public.agent_purchases DROP CONSTRAINT IF EXISTS ck_agent_purchases_executor;
    ALTER TABLE public.agent_purchases ADD CONSTRAINT ck_agent_purchases_executor CHECK (executor IN ('rail_managed'));
    DROP TABLE IF EXISTS public.shop_pay_purchases;
    DROP TABLE IF EXISTS public.shop_pay_rail_worker_heartbeat;
    DROP FUNCTION IF EXISTS public.shop_pay_purchases_guard();
END
$down$;

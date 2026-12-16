-- Hand-applied reversal after the selection writers are disabled. A row may
-- name a purchase the buyer opened; refuse to drop a nonempty table.
-- @part 1-down transaction
DO $down$
BEGIN
    SET LOCAL lock_timeout = '3s';
    IF to_regclass('public.agent_product_selections') IS NOT NULL THEN
        LOCK TABLE public.agent_product_selections IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.agent_product_selections) THEN
            RAISE EXCEPTION '325 down refused: agent_product_selections is not empty';
        END IF;
        DROP TABLE public.agent_product_selections;
    END IF;
END
$down$;

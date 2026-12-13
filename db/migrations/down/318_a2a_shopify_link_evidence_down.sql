-- Reverses 318, ONE statement: refused while any evidence row exists (each is the record of what a live Storefront
-- read showed for a purchase, and the worker reads it again before paying), so nothing is dropped. The table is
-- locked first (ACCESS EXCLUSIVE), so no row is committed between the check and the drop. Empty: the table goes.
-- Turn AGENT_PURCHASE_LINK_LIVE_SHOPIFY_ENABLED off and let its purchases end first.
-- Applied like 318, as a gated one-off under its own go, by scripts/ops/apply_parted_migration.py (dry run first):
--     scripts/ops/run_oneoff_job.sh scripts/ops/apply_parted_migration.py db/migrations/down/318_a2a_shopify_link_evidence_down.sql
--     scripts/ops/run_oneoff_job.sh scripts/ops/apply_parted_migration.py db/migrations/down/318_a2a_shopify_link_evidence_down.sql --apply
-- One part, one transaction: a refusal or a lock timeout rolls all of it back.

-- @part 1-down transaction
DO $down$
BEGIN
    SET LOCAL lock_timeout = '5s';
    IF to_regclass('public.a2a_shopify_link_evidence') IS NOT NULL THEN
        LOCK TABLE public.a2a_shopify_link_evidence IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.a2a_shopify_link_evidence) THEN
            RAISE EXCEPTION '318 down refused: public.a2a_shopify_link_evidence holds evidence rows';
        END IF;
    END IF;
    DROP TABLE IF EXISTS public.a2a_shopify_link_evidence;
END
$down$;

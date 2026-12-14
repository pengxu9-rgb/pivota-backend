-- Reverses 311, ONE statement: refused while any deal exists (deals, their terms and their history are the only
-- record of what each merchant agreed to pay, and who approved it), so nothing is dropped. The deals table is locked
-- first (ACCESS EXCLUSIVE), so no deal is committed between the check and the drops. Empty: the five tables (with
-- their triggers) and the six functions go. Every /employee/cps route answers 503 while they are missing
-- (services/cps_deals.deals_ready).
DO $down$
BEGIN
    IF to_regclass('public.cps_deals') IS NOT NULL THEN
        LOCK TABLE public.cps_deals IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.cps_deals) THEN
            RAISE EXCEPTION '311 down refused: public.cps_deals holds deals';
        END IF;
    END IF;
    DROP TABLE IF EXISTS public.cps_deal_events;
    DROP TABLE IF EXISTS public.cps_deal_terms_decisions;
    DROP TABLE IF EXISTS public.cps_deal_terms;
    DROP TABLE IF EXISTS public.cps_deal_domains;
    DROP TABLE IF EXISTS public.cps_deals;
    DROP FUNCTION IF EXISTS public.cps_refuse_mutation();
    DROP FUNCTION IF EXISTS public.cps_deals_guard();
    DROP FUNCTION IF EXISTS public.cps_deal_domains_guard();
    DROP FUNCTION IF EXISTS public.cps_deal_terms_insert_guard();
    DROP FUNCTION IF EXISTS public.cps_deal_events_insert_guard();
    DROP FUNCTION IF EXISTS public.cps_deals_status_matches_history();
END
$down$;

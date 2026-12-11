-- Reverses 314, ONE statement: refused while any commission entry exists (they are the record of what each sale
-- earned, under which terms), so nothing is dropped. The table is locked first (ACCESS EXCLUSIVE), so no entry is committed
-- between the check and the drop. Empty: the table (with its triggers) and its two functions go.
-- The accrual job does nothing and the ledger routes answer 503 while it is missing
-- (services/cps_commission_accrual.ledger_ready). Runs before 311's down.
DO $down$
BEGIN
    IF to_regclass('public.cps_commission_entries') IS NOT NULL THEN
        LOCK TABLE public.cps_commission_entries IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.cps_commission_entries) THEN
            RAISE EXCEPTION '314 down refused: public.cps_commission_entries holds commission entries';
        END IF;
        DROP TABLE public.cps_commission_entries;
    END IF;
    DROP FUNCTION IF EXISTS public.cps_commission_entries_guard();
    DROP FUNCTION IF EXISTS public.cps_commission_entries_insert_guard();
END
$down$;

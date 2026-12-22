-- Reverses 340, ONE statement: refused while any record exists (they are the only lasting record of who finished which held
-- order, on what evidence, and of a refunded order's number and total), so nothing is dropped. Empty: the table (with its
-- trigger and index) and its function go. finish-paid and finish-refunded refuse while the table or its trigger is missing
-- (a2a_rail_ledger.held_order_finish_audit_ready); held orders stay held.
-- @part 1-down transaction
DO $down$
BEGIN
    PERFORM pg_catalog.set_config('search_path', 'pg_catalog, pg_temp', true);
    PERFORM pg_catalog.set_config('lock_timeout', '3s', true);
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '340 down requires READ COMMITTED';
    END IF;
    IF pg_catalog.to_regclass('public.a2a_rail_held_order_finish_audit') IS NOT NULL THEN
        LOCK TABLE public.a2a_rail_held_order_finish_audit IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.a2a_rail_held_order_finish_audit) THEN
            RAISE EXCEPTION '340 down refused: public.a2a_rail_held_order_finish_audit holds records';
        END IF;
        DROP TABLE public.a2a_rail_held_order_finish_audit;
    END IF;
    DROP FUNCTION IF EXISTS public.prevent_a2a_rail_held_order_finish_audit_mutation();
END
$down$;

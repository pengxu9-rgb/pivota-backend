-- Reverses 308, ONE statement: refused while any close record exists (they are the only lasting record of who closed
-- which held wait, and on what evidence), so nothing is dropped. Empty: the table (with its trigger) and its function
-- go. The close-held-wait command refuses while the table or its trigger is missing
-- (a2a_rail_ledger.held_wait_close_audit_ready); held rows stay held.
DO $down$
BEGIN
    IF to_regclass('public.a2a_rail_held_wait_close_audit') IS NOT NULL THEN
        IF EXISTS (SELECT 1 FROM public.a2a_rail_held_wait_close_audit) THEN
            RAISE EXCEPTION '308 down refused: public.a2a_rail_held_wait_close_audit holds close records';
        END IF;
        DROP TABLE public.a2a_rail_held_wait_close_audit;
    END IF;
    DROP FUNCTION IF EXISTS public.prevent_a2a_rail_held_wait_close_audit_mutation();
END
$down$;

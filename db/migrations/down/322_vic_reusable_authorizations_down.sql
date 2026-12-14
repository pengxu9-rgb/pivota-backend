-- Hand-applied rollback only after all writers are stopped.
-- @part 1-drop transaction
DO $down$
BEGIN
    SET LOCAL lock_timeout = '3s';
    IF to_regclass('public.vic_authorizations') IS NOT NULL THEN
        LOCK TABLE public.vic_authorizations IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.vic_authorizations) THEN
            RAISE EXCEPTION '322 refused: authorization history exists';
        END IF;
    END IF;
    IF to_regclass('public.vic_operations') IS NOT NULL THEN
        LOCK TABLE public.vic_operations IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.vic_operations) THEN
            RAISE EXCEPTION '322 refused: operation history exists';
        END IF;
        DROP TABLE public.vic_operations;
    END IF;
    DROP TABLE IF EXISTS public.vic_authorizations;
END
$down$;

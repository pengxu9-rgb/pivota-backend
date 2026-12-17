-- Hand-applied rollback only after all writers are stopped.
-- @part 1-drop transaction
DO $down$
BEGIN
    SET LOCAL lock_timeout = '3s';
    IF to_regclass('public.vic_provider_journal') IS NOT NULL THEN
        LOCK TABLE public.vic_provider_journal IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.vic_provider_journal) THEN
            RAISE EXCEPTION '324 refused: journal history exists';
        END IF;
        DROP TABLE public.vic_provider_journal;
    END IF;
    DROP FUNCTION IF EXISTS public.vic_provider_journal_pin();
END
$down$;

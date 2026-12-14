-- Hand-applied reversal after review writers are disabled. Keep all buyer
-- decisions, including pending reviews. Refuse to drop a nonempty table.
-- @part 1-down transaction
DO $down$
BEGIN
    SET LOCAL lock_timeout = '3s';
    IF to_regclass('public.saved_card_reviews') IS NOT NULL THEN
        LOCK TABLE public.saved_card_reviews IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.saved_card_reviews) THEN
            RAISE EXCEPTION '321 down refused: saved_card_reviews contains evidence';
        END IF;
        DROP TABLE public.saved_card_reviews;
    END IF;
END
$down$;

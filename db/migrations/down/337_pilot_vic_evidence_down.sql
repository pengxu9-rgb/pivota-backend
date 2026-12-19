-- Never remove a marker used by a purchase.
-- @part 1-down transaction
DO $down$
BEGIN
    PERFORM set_config('search_path', 'pg_catalog, pg_temp', true);
    PERFORM set_config('lock_timeout', '3s', true);
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '337 down refused: run it in READ COMMITTED';
    END IF;
    IF to_regclass('public.a2a_rail_purchases') IS NULL THEN
        RETURN;
    END IF;
    LOCK TABLE public.a2a_rail_purchases IN ACCESS EXCLUSIVE MODE;
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute
                    WHERE attrelid = 'public.a2a_rail_purchases'::pg_catalog.regclass
                      AND attname = 'vic_evidence_required' AND NOT attisdropped) THEN
        RETURN;
    END IF;
    IF EXISTS (SELECT 1 FROM public.a2a_rail_purchases WHERE vic_evidence_required IS NOT NULL) THEN
        RAISE EXCEPTION '337 down refused: pilot evidence markers exist';
    END IF;
    EXECUTE 'ALTER TABLE public.a2a_rail_purchases DROP COLUMN vic_evidence_required';
END
$down$;

DO $down$
BEGIN
    SET LOCAL lock_timeout = '3s';
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_attribute
                WHERE attrelid = pg_catalog.to_regclass('public.a2a_rail_purchases')
                  AND attname = 'agenpaz_seller_id' AND NOT attisdropped) THEN
        LOCK TABLE public.a2a_rail_purchases IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.a2a_rail_purchases WHERE agenpaz_seller_id IS NOT NULL) THEN
            RAISE EXCEPTION '330 down refused: a2a_rail_purchases holds dynamic seller evidence';
        END IF;
        ALTER TABLE public.a2a_rail_purchases DROP COLUMN agenpaz_seller_id;
    END IF;
END
$down$;

-- Reverse of 329_a2a_hosted_terms_version. Refuses while any purchase carries an offered terms version (that row is a
-- hosted-consent purchase, and its offer is evidence); drops the column only when every value is NULL. One statement.
DO $down$
BEGIN
    SET LOCAL lock_timeout = '3s';
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_attribute
                WHERE attrelid = pg_catalog.to_regclass('public.a2a_rail_purchases')
                  AND attname = 'hosted_terms_version' AND NOT attisdropped) THEN
        LOCK TABLE public.a2a_rail_purchases IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.a2a_rail_purchases WHERE hosted_terms_version IS NOT NULL) THEN
            RAISE EXCEPTION '329 down refused: a2a_rail_purchases holds hosted-consent offers';
        END IF;
        ALTER TABLE public.a2a_rail_purchases DROP COLUMN hosted_terms_version;
    END IF;
END
$down$;

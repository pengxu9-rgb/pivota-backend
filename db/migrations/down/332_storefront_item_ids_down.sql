-- Do not narrow columns while any retained evidence needs the wider shape.
-- @part 1-width transaction
SET LOCAL lock_timeout = '3s';
SET LOCAL search_path = pg_catalog, pg_temp;
LOCK TABLE public.a2a_shopify_link_evidence IN ACCESS EXCLUSIVE MODE;
DO $width$
DECLARE
    widths integer[];
BEGIN
    SELECT array_agg(c.character_maximum_length::integer ORDER BY c.column_name)
      INTO widths
      FROM information_schema.columns c
     WHERE c.table_schema = 'public' AND c.table_name = 'a2a_shopify_link_evidence'
       AND c.column_name IN ('product_id', 'variant_id')
       AND c.data_type = 'character varying' AND c.is_nullable = 'NO';
    IF widths = ARRAY[64,64] THEN
        IF EXISTS (SELECT 1 FROM public.a2a_shopify_link_evidence
                    WHERE length(product_id) > 20 OR length(variant_id) > 20) THEN
            RAISE EXCEPTION '332 down refused: retained storefront evidence has long IDs';
        END IF;
        ALTER TABLE public.a2a_shopify_link_evidence
            ALTER COLUMN product_id TYPE varchar(20),
            ALTER COLUMN variant_id TYPE varchar(20);
    ELSIF widths IS DISTINCT FROM ARRAY[20,20] THEN
        RAISE EXCEPTION '332 down refused: unexpected storefront evidence columns';
    END IF;
END
$width$;

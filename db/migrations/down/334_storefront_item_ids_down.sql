-- Refuse narrowing if either the evidence or an independently retained outcome has a long ID.
-- @part 1-width transaction
SET LOCAL lock_timeout = '3s';
SET LOCAL search_path = pg_catalog, pg_temp;
LOCK TABLE public.a2a_shopify_link_evidence, public.agenpaz_order_outcomes IN ACCESS EXCLUSIVE MODE;
DO $width$
DECLARE
    widths integer[];
    outcome_widths integer[];
BEGIN
    SELECT array_agg(c.character_maximum_length::integer ORDER BY c.column_name)
      INTO widths
      FROM information_schema.columns c
     WHERE c.table_schema = 'public' AND c.table_name = 'a2a_shopify_link_evidence'
       AND c.column_name IN ('product_id', 'variant_id')
       AND c.data_type = 'character varying' AND c.is_nullable = 'NO';
    SELECT array_agg(c.character_maximum_length::integer ORDER BY c.column_name)
      INTO outcome_widths
      FROM information_schema.columns c
     WHERE c.table_schema = 'public' AND c.table_name = 'agenpaz_order_outcomes'
       AND c.column_name IN ('product_id', 'variant_id')
       AND c.data_type = 'character varying' AND c.is_nullable = 'YES';
    IF widths IS DISTINCT FROM ARRAY[20,20] AND widths IS DISTINCT FROM ARRAY[64,64] THEN
        RAISE EXCEPTION '334 down refused: unexpected storefront evidence columns';
    END IF;
    IF outcome_widths IS DISTINCT FROM ARRAY[20,20] AND outcome_widths IS DISTINCT FROM ARRAY[64,64] THEN
        RAISE EXCEPTION '334 down refused: unexpected order outcome columns';
    END IF;
    IF widths = ARRAY[64,64] AND EXISTS (SELECT 1 FROM public.a2a_shopify_link_evidence
                WHERE length(product_id) > 20 OR length(variant_id) > 20) THEN
        RAISE EXCEPTION '334 down refused: retained storefront evidence has long IDs';
    END IF;
    IF outcome_widths = ARRAY[64,64] AND EXISTS (SELECT 1 FROM public.agenpaz_order_outcomes
                WHERE length(product_id) > 20 OR length(variant_id) > 20) THEN
        RAISE EXCEPTION '334 down refused: retained order outcomes have long IDs';
    END IF;
    IF widths = ARRAY[64,64] THEN
        ALTER TABLE public.a2a_shopify_link_evidence
            ALTER COLUMN product_id TYPE varchar(20),
            ALTER COLUMN variant_id TYPE varchar(20);
    END IF;
    IF outcome_widths = ARRAY[64,64] THEN
        ALTER TABLE public.agenpaz_order_outcomes
            ALTER COLUMN product_id TYPE varchar(20),
            ALTER COLUMN variant_id TYPE varchar(20);
    END IF;
END
$width$;

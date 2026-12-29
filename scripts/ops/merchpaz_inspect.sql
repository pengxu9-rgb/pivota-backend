-- One aggregate result, no row values. Use the caller's transaction and pg_catalog search path.
WITH relation AS (
    SELECT 'public.a2a_shopify_link_evidence'::regclass AS evidence,
           'public.a2a_rail_purchases'::regclass AS purchases,
           'public.reap_agentic_purchases'::regclass AS reap
), attributes AS (
    SELECT a.attname AS name, format_type(a.atttypid, a.atttypmod) AS typ,
           a.attnotnull AS required, a.atthasdef OR a.atthasmissing AS has_default,
           a.attnum AS num
    FROM pg_attribute a JOIN relation r ON a.attrelid = r.evidence
    WHERE a.attnum > 0 AND NOT a.attisdropped
), expected(name, typ) AS (VALUES
    ('purchase_id','character varying(40)'), ('product_key','character varying(255)'),
    ('store_id','character varying(96)'), ('merchant_id','character varying(50)'),
    ('merchant_domain','character varying(253)'), ('shop_domain','character varying(253)'),
    ('click_id','character varying(64)'), ('handle','character varying(200)'),
    ('vendor','character varying(255)'), ('quantity','integer'), ('unit_minor','bigint'),
    ('available','integer'), ('observed_at','bigint')
), checks AS (
    SELECT NOT EXISTS (
        SELECT 1 FROM expected x LEFT JOIN attributes a ON a.name = x.name
        WHERE a.typ IS DISTINCT FROM x.typ OR a.required IS NOT TRUE OR a.has_default
    ) AND (SELECT count(*) = 2 AND count(DISTINCT typ) = 1 FROM attributes
           WHERE name IN ('product_id','variant_id') AND required AND NOT has_default
             AND typ IN ('character varying(20)','character varying(64)'))
      AND (SELECT count(DISTINCT pg_get_constraintdef(c.oid)) = 7
           FROM pg_constraint c WHERE c.conrelid = r.evidence AND c.convalidated
             AND pg_get_constraintdef(c.oid) IN (
                 'PRIMARY KEY (purchase_id)', 'UNIQUE (click_id)',
                 'FOREIGN KEY (purchase_id) REFERENCES public.a2a_rail_purchases(id) ON DELETE CASCADE',
                 'CHECK (((quantity >= 1) AND (quantity <= 10)))', 'CHECK ((available >= quantity))',
                 'CHECK ((unit_minor > 0))', 'CHECK ((observed_at > 0))'))
        AS base_318,
      (SELECT count(*) = 3 FROM pg_class c WHERE c.oid IN (r.evidence, r.purchases, r.reap)
         AND c.relkind = 'r' AND c.relpersistence = 'p' AND NOT c.relhassubclass
         AND NOT c.relispartition AND NOT c.relrowsecurity AND NOT row_security_active(c.oid))
        AS unfiltered,
      CASE WHEN a.num IS NULL THEN 'absent'
           WHEN a.typ = 'text' AND NOT a.required AND NOT a.has_default
             AND (SELECT count(*) = 1 AND bool_and(c.convalidated AND c.contype = 'c'
                      AND c.conname = 'ck_a2a_shopify_us_url_proof'
                      AND pg_get_constraintdef(c.oid) = 'CHECK ((us_url_proof = ''explicit_variant_v1''::text))')
                  FROM pg_constraint c WHERE c.conrelid = r.evidence AND a.num = ANY(c.conkey))
             THEN 'expected'
           ELSE 'unexpected' END AS column_345
    FROM relation r LEFT JOIN attributes a ON a.name = 'us_url_proof'
), rail AS (
    -- Mirror db.a2a_rail_ledger.count_orphan_tokens. Refuse unknown terminal times as well.
    SELECT NOT EXISTS (
        SELECT 1 FROM public.a2a_rail_purchases
        WHERE state IS NULL OR state NOT IN ('completed','failed','expired','refused')
           OR (state IN ('failed','expired','refused') AND payment_token_id IS NOT NULL
               AND coalesce(last_error_code, '') <> 'operator_confirmed_refunded'
               AND (terminal_at IS NULL OR terminal_at > clock_timestamp() - interval '31 days'))
    ) AND NOT EXISTS (
        SELECT 1 FROM public.reap_agentic_purchases
        WHERE state IS NULL OR state NOT IN ('completed','failed','expired','refused')
    ) AS drained
), evidence AS (
    SELECT count(*) AS total, count(*) FILTER (WHERE to_jsonb(e)->>'us_url_proof' IS NOT NULL) AS proofs
    FROM public.a2a_shopify_link_evidence e
)
SELECT base_318, unfiltered, column_345, drained, total, proofs
FROM checks CROSS JOIN rail CROSS JOIN evidence;

-- Manual, metadata-only evidence for the controller. Run in a fresh read-only
-- psql session. No customer data, statement text, credential or broad table scan.
BEGIN READ ONLY;
SET LOCAL lock_timeout = '250ms';
SET LOCAL statement_timeout = '2s';

SELECT current_setting('server_version_num') AS pg_version,
       current_setting('max_connections') AS instance_max_connections,
       current_setting('superuser_reserved_connections') AS reserved_by_server,
       current_setting('statement_timeout') AS evidence_statement_timeout;

WITH expected(relname) AS (
  VALUES ('external_product_seeds'), ('catalog_products'), ('catalog_offers'),
         ('catalog_row_trust'), ('commerce_index_publication_jobs'),
         ('commerce_index_search_memberships')
)
SELECT e.relname, c.oid IS NOT NULL AS present, c.reltuples::bigint AS estimated_rows,
       pg_total_relation_size(c.oid) AS total_bytes,
       st.last_analyze, st.last_autoanalyze, st.n_mod_since_analyze
FROM expected e
LEFT JOIN pg_class c ON c.oid = to_regclass('public.' || e.relname)
LEFT JOIN pg_stat_user_tables st ON st.relid = c.oid
ORDER BY e.relname;

SELECT i.indexrelid::regclass AS index_name, i.indisready, i.indisvalid,
       pg_relation_size(i.indexrelid) AS index_bytes, st.idx_scan,
       pg_get_indexdef(i.indexrelid) AS definition
FROM pg_index i
LEFT JOIN pg_stat_user_indexes st ON st.indexrelid = i.indexrelid
WHERE i.indrelid = to_regclass('public.external_product_seeds')
ORDER BY i.indexrelid::regclass::text;

SELECT state, wait_event_type, count(*) AS client_backends
FROM pg_stat_activity
WHERE datname = current_database() AND backend_type = 'client backend'
GROUP BY state, wait_event_type ORDER BY state, wait_event_type;
ROLLBACK;

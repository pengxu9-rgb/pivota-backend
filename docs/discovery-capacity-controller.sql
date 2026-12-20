-- Controller prefix DISCOVERY_CAPACITY. One read-only statement, one text
-- column. The launcher owns the transaction, timeouts and rollback.
-- Estimates can be stale. NULL means unknown, never zero. Partition children
-- are outside this snapshot. Neither query text nor index expressions appear.
SELECT 'DISCOVERY_CAPACITY ' || record::text AS evidence
FROM (
    WITH expected(relname) AS (
        VALUES ('external_product_seeds'), ('catalog_products'),
               ('catalog_offers'), ('catalog_row_trust'),
               ('commerce_index_publication_jobs'),
               ('commerce_index_search_memberships')
    ), relations AS (
        SELECT e.relname, c.oid, c.relkind, c.reltuples
        FROM expected e
        LEFT JOIN pg_catalog.pg_class c
          ON c.relnamespace = pg_catalog.to_regnamespace('public')
         AND c.relname = e.relname
    ), indexes AS (
        SELECT i.indrelid, i.indexrelid, i.indisready, i.indisvalid,
               i.indislive, i.indisunique, i.indpred IS NOT NULL AS partial,
               i.indexprs IS NOT NULL AS expression,
               c.relname AS index_name, c.relkind, am.amname
        FROM relations r
        JOIN pg_catalog.pg_index i ON i.indrelid = r.oid
        JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid
        LEFT JOIN pg_catalog.pg_am am ON am.oid = c.relam
    ), clients AS (
        SELECT state, wait_event_type, count(*) AS sessions
        FROM pg_catalog.pg_stat_activity
        WHERE datname = current_database()
          AND backend_type = 'client backend'
          AND pid <> pg_backend_pid()
        GROUP BY state, wait_event_type
    )
    SELECT 1 AS section, jsonb_build_object(
        'kind', 'snapshot',
        'captured_at', statement_timestamp(),
        'read_only', current_setting('transaction_read_only'),
        'statement_timeout', current_setting('statement_timeout'),
        'lock_timeout', current_setting('lock_timeout'),
        'pg_version', current_setting('server_version_num')::integer,
        'max_connections', current_setting('max_connections')::integer,
        'superuser_reserved_connections',
            current_setting('superuser_reserved_connections')::integer,
        'reserved_connections', current_setting('reserved_connections', true)::integer,
        'instance_db_backends_including_probe',
            (SELECT sum(numbackends) FROM pg_catalog.pg_stat_database),
        'current_db_stats_reset',
            (SELECT stats_reset FROM pg_catalog.pg_stat_database WHERE datname = current_database()),
        'expected_relation_rows', (SELECT count(*) FROM relations),
        'expected_seed_index_rows',
            (SELECT count(*) FROM indexes i JOIN relations r ON r.oid = i.indrelid
             WHERE r.relname = 'external_product_seeds'),
        'expected_client_group_rows', (SELECT count(*) FROM clients)
    ) AS record
    UNION ALL
    SELECT 2, jsonb_build_object(
        'kind', 'relation', 'name', r.relname, 'present', r.oid IS NOT NULL,
        'relkind', r.relkind,
        'estimated_rows', CASE WHEN r.reltuples >= 0 THEN r.reltuples::bigint END,
        'total_bytes', CASE WHEN r.relkind = 'r' THEN pg_total_relation_size(r.oid) END,
        'last_analyze', s.last_analyze, 'last_autoanalyze', s.last_autoanalyze,
        'n_mod_since_analyze', s.n_mod_since_analyze,
        'seq_scan', s.seq_scan, 'idx_scan', s.idx_scan,
        'index_count', CASE WHEN r.oid IS NOT NULL THEN
            (SELECT count(*) FROM indexes i WHERE i.indrelid = r.oid) END,
        'invalid_or_unready_count', CASE WHEN r.oid IS NOT NULL THEN
            (SELECT count(*) FROM indexes i WHERE i.indrelid = r.oid
             AND NOT (i.indisready AND i.indisvalid AND i.indislive)) END
    )
    FROM relations r
    LEFT JOIN pg_catalog.pg_stat_user_tables s ON s.relid = r.oid
    UNION ALL
    SELECT 3, jsonb_build_object(
        'kind', 'seed_index', 'name', i.index_name, 'method', i.amname,
        'ready', i.indisready, 'valid', i.indisvalid, 'live', i.indislive,
        'unique', i.indisunique, 'partial', i.partial, 'expression', i.expression,
        'index_bytes', CASE WHEN i.relkind = 'i' THEN pg_relation_size(i.indexrelid) END,
        'idx_scan', s.idx_scan
    )
    FROM indexes i
    JOIN relations r ON r.oid = i.indrelid
    LEFT JOIN pg_catalog.pg_stat_user_indexes s ON s.indexrelid = i.indexrelid
    WHERE r.relname = 'external_product_seeds'
    UNION ALL
    SELECT 4, jsonb_build_object(
        'kind', 'current_db_visible_clients_excluding_probe',
        'state', state, 'wait_event_type', wait_event_type, 'sessions', sessions
    )
    FROM clients
) AS evidence_rows
ORDER BY section, record::text;

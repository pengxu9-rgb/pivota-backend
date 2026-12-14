-- RUNBOOK 10a-role and the catalog export's R1: create ONE of the two prod roles of the sandbox, ONCE, as a gated prod
-- one-off (the PR controller's OK on this file's sha, the owner's go), by the owner in an admin psql:
--
--   psql -X -v role=sandbox_schema_dump    -v expect=<database:owner> -f infra/gcp/sandbox/sql/create_prod_role.sql
--   psql -X -v role=sandbox_catalog_export -v expect=<database:owner> -f infra/gcp/sandbox/sql/create_prod_role.sql
--
-- <database:owner> is the live database's name and the app's login, as `python -m jobs.sandbox_source_identity read` prints it on the APP'S OWN connection
-- and the controller gives it when the step is armed. It is in no runbook. The instance holds other databases and PUBLIC
-- has CONNECT on all of them, so this in the wrong one would look done. It stops, changing nothing, unless the server
-- says this database is that one AND it has the floor (the same tables as jobs/sandbox_source_identity, owned by that
-- login), which nobody types. CONNECT is granted on current_database(), never on a name; afterwards the role must hold CONNECT
-- here and USAGE on public here and nothing else in ANY database, privilege by privilege, or everything rolls back (a
-- GRANT by a role that may not grant is only a WARNING, which is not printed: it names the database).
-- What says that it worked is the line "NOTICE:  CREATED <role> ...", and nothing else: psql's exit code is 3 on a stop
-- only when the file is run as above (through \i, or with ON_ERROR_STOP taken back, it is 0 and nothing was changed).
-- Created in SQL, NOT with `gcloud sql users create`, which would make it a member of cloudsqlsuperuser.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL search_path = pg_catalog, pg_temp;
SELECT set_config('sandbox.role', :'role', true) AS role, set_config('sandbox.expect', :'expect', true) <> '' AS expect_given;
DO $role$
DECLARE
    v_role CONSTANT text := current_setting('sandbox.role');
    v_expect CONSTANT text := current_setting('sandbox.expect');
    v_floor CONSTANT text[] := ARRAY['a2a_rail_manual_resolution_audit', 'merchant_agent_checkout_facts', 'partner_agent_merchant_blocks'];
    v_missing text;
    v_found text;
BEGIN
    IF v_role !~ '^sandbox_(schema_dump|catalog_export)$' THEN
        RAISE EXCEPTION 'STOP: role must be sandbox_schema_dump or sandbox_catalog_export';
    END IF;
    IF v_expect !~ '^[A-Za-z0-9_-]{1,63}:[A-Za-z0-9_.@-]{1,63}$' OR current_database()::text IS DISTINCT FROM split_part(v_expect, ':', 1) THEN
        RAISE EXCEPTION 'STOP: this connection is not in the expected database; nothing was changed';
    END IF;
    SELECT string_agg(t, ', ' ORDER BY t) INTO v_missing FROM unnest(v_floor) AS t
     WHERE NOT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_roles r ON r.oid = c.relowner
                        WHERE n.nspname = 'public' AND c.relname = t AND c.relkind = 'r' AND r.rolname = split_part(v_expect, ':', 2));
    IF v_missing IS NOT NULL THEN
        RAISE EXCEPTION 'STOP: this database lacks what the live one has, owned by the app''s login (%); nothing was changed', v_missing;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_role) THEN
        RAISE EXCEPTION 'STOP: role % already exists (it is created once); nothing was changed', v_role;
    END IF;
    SET LOCAL client_min_messages = error;
    EXECUTE format('CREATE ROLE %I NOLOGIN NOINHERIT', v_role);
    EXECUTE format('ALTER ROLE %I SET default_transaction_read_only = on', v_role);
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), v_role);
    EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', v_role);
    SET LOCAL client_min_messages = notice;
    -- every grant of the role, in every database of the instance
    SELECT string_agg(CASE WHEN s.dbid <> 0 AND s.dbid <> d.oid THEN 'another database'
                           WHEN s.classid = 'pg_database'::regclass AND s.objid <> d.oid THEN 'CONNECT on another database'
                           ELSE s.classid::regclass::text || ' ' || s.deptype::text END, ', ' ORDER BY s.classid, s.deptype)
      INTO v_found
      FROM pg_shdepend s, pg_database d
     WHERE d.datname = current_database() AND s.refclassid = 'pg_authid'::regclass
       AND s.refobjid = (SELECT r.oid FROM pg_roles r WHERE r.rolname = v_role);
    IF v_found IS DISTINCT FROM 'pg_database a, pg_namespace a' THEN
        RAISE EXCEPTION 'STOP: the role holds [%], not CONNECT here and USAGE on one schema here; rolled back', coalesce(v_found, 'nothing');
    END IF;
    -- what they are: pg_shdepend says where a grant is, not which privilege
    SELECT string_agg(p, ', ' ORDER BY p) INTO v_found FROM (
        SELECT a.privilege_type || ' on the database' || CASE WHEN a.is_grantable THEN ' (grantable)' ELSE '' END
          FROM pg_database d, aclexplode(d.datacl) a WHERE d.datname = current_database() AND a.grantee = v_role::regrole
        UNION ALL
        SELECT a.privilege_type || ' on ' || n.nspname || CASE WHEN a.is_grantable THEN ' (grantable)' ELSE '' END
          FROM pg_namespace n, aclexplode(n.nspacl) a WHERE a.grantee = v_role::regrole) x (p);
    IF v_found IS DISTINCT FROM 'CONNECT on the database, USAGE on public' THEN
        RAISE EXCEPTION 'STOP: the role holds [%], not CONNECT here and USAGE on public; rolled back', coalesce(v_found, 'nothing');
    END IF;
    IF EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member = v_role::regrole) THEN
        RAISE EXCEPTION 'STOP: the role is a member of another role; rolled back';
    END IF;
    RAISE NOTICE 'CREATED % (NOLOGIN, CONNECT and USAGE on public in this database only)', v_role;
END
$role$;
COMMIT;

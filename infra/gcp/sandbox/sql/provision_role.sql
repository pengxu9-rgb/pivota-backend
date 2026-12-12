-- The sandbox `provision` service's database role (portal -> sandbox provisioning, rollout step 4).
--
-- Run by the provision ops kit's one-off job in pivota-sandbox (as sa-sandbox-ops, with the sandbox's ADMIN
-- DATABASE_URL mounted, PIVOTA_ENV=sandbox), with psql 15 or later:
--
--   SBX_PROVISION_ROLE_VERIFIER=<SCRAM verifier> psql "$DATABASE_URL" -X -v part=all    -f provision_role.sql
--   psql "$DATABASE_URL" -X -v part=grants -f provision_role.sql     # the grants alone, re-runnable any time
--
--   part=all     creates the role if it is absent, (re)asserts its attributes, sets its password, then the grants.
--                The password reaches this file ONLY at run time, through the environment (\getenv), never an
--                argv and never this file, and ONLY as a SCRAM-SHA-256 verifier: Postgres stores a verifier as is,
--                and a failing statement is written to the server log, so a plaintext password must never be in
--                one. The job makes the password itself, sends the verifier here, and adds the DSN holding the
--                password as a version of SANDBOX_PROVISION_DATABASE_URL; no value leaves the job.
--   part=grants  the grants and the checks only; the role must exist; its password is not touched.
--
-- Each run is ONE transaction: any check that fails rolls everything back (psql exits 3). Safe to rerun: the role
-- is created only when absent, and its privileges on the objects below are revoked and granted again, so a rerun
-- converges on exactly the set below whatever a hand edit left.
--
-- The role may, and may only (the closing check enumerates every relation, schema and the database, so a grant
-- through PUBLIC or a column grant fails it too):
--   CONNECT on this database; USAGE on schema public;
--   SELECT, INSERT, UPDATE on public.agents, public.api_keys, public.agent_identity_issuers, and USAGE on their id
--     sequences (public.agents_id_seq, public.api_keys_id_seq, public.agent_identity_issuers_id_seq: each checked to
--     be its column's own sequence before anything is granted);
--   SELECT, INSERT on public.sandbox_agent_owners (no UPDATE: its trigger refuses every UPDATE anyway);
--   SELECT, INSERT, DELETE on public.provision_requests and public.provision_idempotency (DELETE = the bounded prune);
--   SELECT on public.reap_agentic_purchases (readiness.get).
-- Nothing else: no CREATE anywhere, no TEMP, no membership of any role, no default privileges, no per-role setting,
-- no ownership. It is created in SQL, never with `gcloud sql users create` (that makes it a cloudsqlsuperuser member).
\set ON_ERROR_STOP on
\if :{?part}
\else
  \set part none
\endif
SELECT :'part' = 'all' AS part_all, :'part' = 'grants' AS part_grants \gset
\if :part_all
  \getenv role_verifier SBX_PROVISION_ROLE_VERIFIER
  \if :{?role_verifier}
  \else
    \set role_verifier ''
  \endif
\elif :part_grants
\else
  DO $usage$ BEGIN RAISE EXCEPTION 'STOP: run with -v part=all or -v part=grants; nothing was changed'; END $usage$;
\endif

BEGIN;
SET LOCAL search_path = pg_catalog, pg_temp;
SET LOCAL lock_timeout = '5s';

-- 0. this is the sandbox's database (config.sh DB_NAME; production's live database has another name), migration 312
--    is in it, and each id sequence named below is its column's own.
DO $pre$
DECLARE
    v_missing text;
BEGIN
    IF current_database() <> 'pivota' THEN
        RAISE EXCEPTION 'STOP: this is not the sandbox database (pivota); nothing was changed';
    END IF;
    SELECT string_agg(t, ', ' ORDER BY t) INTO v_missing
      FROM unnest(ARRAY['public.agents', 'public.api_keys', 'public.agent_identity_issuers', 'public.sandbox_agent_owners',
                        'public.provision_requests', 'public.provision_idempotency', 'public.reap_agentic_purchases',
                        'public.agents_id_seq', 'public.api_keys_id_seq', 'public.agent_identity_issuers_id_seq']) AS t
     WHERE to_regclass(t) IS NULL;
    IF v_missing IS NOT NULL THEN
        RAISE EXCEPTION 'STOP: missing % (is migration 312 applied here?); nothing was changed', v_missing;
    END IF;
    IF pg_get_serial_sequence('public.agents', 'id') IS DISTINCT FROM 'public.agents_id_seq'
       OR pg_get_serial_sequence('public.api_keys', 'id') IS DISTINCT FROM 'public.api_keys_id_seq'
       OR pg_get_serial_sequence('public.agent_identity_issuers', 'id') IS DISTINCT FROM 'public.agent_identity_issuers_id_seq' THEN
        RAISE EXCEPTION 'STOP: an id column''s sequence is not the one this file grants; nothing was changed';
    END IF;
END $pre$;

-- 1. the role (part=all only): created when absent, its attributes asserted every time, its password set.
\if :part_all
DO $role$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sandbox_provision') THEN
        CREATE ROLE sandbox_provision LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    END IF;
END $role$;
-- max-instances 2 x DB_POOL_MAX_SIZE 2 = 4. SUPERUSER, REPLICATION and BYPASSRLS are not named here: only a superuser
-- may name them in an ALTER (Cloud SQL's admin is not one); the closing check refuses the role if any is set.
ALTER ROLE sandbox_provision LOGIN NOINHERIT NOCREATEDB NOCREATEROLE CONNECTION LIMIT 4;
-- RFC 7677 shape with real lengths (as sql/schema_apply_role.sh): salt >= 16 bytes, 32-byte StoredKey and ServerKey.
SELECT :'role_verifier' ~ '^SCRAM-SHA-256\$4096:((([A-Za-z0-9+/]{4}){5,}([A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=))|([A-Za-z0-9+/]{4}){6,})\$[A-Za-z0-9+/]{43}=:[A-Za-z0-9+/]{43}=$' AS verifier_ok \gset
\if :verifier_ok
ALTER ROLE sandbox_provision PASSWORD :'role_verifier';
\else
DO $pw$ BEGIN RAISE EXCEPTION 'STOP: SBX_PROVISION_ROLE_VERIFIER is not a SCRAM-SHA-256 verifier (a plaintext password is never sent); nothing was changed'; END $pw$;
\endif
\endif

-- 2. the grants: from nothing, on every object the role touches, then exactly the set above.
DO $exists$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sandbox_provision') THEN
        RAISE EXCEPTION 'STOP: role sandbox_provision does not exist (run with -v part=all first); nothing was changed';
    END IF;
END $exists$;
REVOKE ALL ON TABLE public.agents, public.api_keys, public.agent_identity_issuers, public.sandbox_agent_owners,
    public.provision_requests, public.provision_idempotency, public.reap_agentic_purchases FROM sandbox_provision;
REVOKE ALL ON SEQUENCE public.agents_id_seq, public.api_keys_id_seq, public.agent_identity_issuers_id_seq FROM sandbox_provision;
REVOKE ALL ON SCHEMA public FROM sandbox_provision;
-- the database by current_database() (checked above to be the sandbox's), never by a typed name
DO $db$
BEGIN
    EXECUTE format('REVOKE ALL ON DATABASE %I FROM sandbox_provision', current_database());
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO sandbox_provision', current_database());
END $db$;

GRANT USAGE ON SCHEMA public TO sandbox_provision;
GRANT SELECT, INSERT, UPDATE ON TABLE public.agents, public.api_keys, public.agent_identity_issuers TO sandbox_provision;
GRANT USAGE ON SEQUENCE public.agents_id_seq, public.api_keys_id_seq, public.agent_identity_issuers_id_seq TO sandbox_provision;
GRANT SELECT, INSERT ON TABLE public.sandbox_agent_owners TO sandbox_provision;
GRANT SELECT, INSERT, DELETE ON TABLE public.provision_requests, public.provision_idempotency TO sandbox_provision;
GRANT SELECT ON TABLE public.reap_agentic_purchases TO sandbox_provision;

-- 3. the role is exactly as specified, counting what PUBLIC gives it: every relation in every non-system schema,
--    privilege by privilege (column grants included), every schema, this database, memberships, attributes,
--    settings, default privileges and ownership. Anything else rolls the whole run back.
DO $post$
DECLARE
    v_role CONSTANT oid := 'sandbox_provision'::regrole;
    v_want CONSTANT text[] := ARRAY[
        'public.agents:SELECT', 'public.agents:INSERT', 'public.agents:UPDATE',
        'public.api_keys:SELECT', 'public.api_keys:INSERT', 'public.api_keys:UPDATE',
        'public.agent_identity_issuers:SELECT', 'public.agent_identity_issuers:INSERT', 'public.agent_identity_issuers:UPDATE',
        'public.agents_id_seq:USAGE', 'public.api_keys_id_seq:USAGE', 'public.agent_identity_issuers_id_seq:USAGE',
        'public.sandbox_agent_owners:SELECT', 'public.sandbox_agent_owners:INSERT',
        'public.provision_requests:SELECT', 'public.provision_requests:INSERT', 'public.provision_requests:DELETE',
        'public.provision_idempotency:SELECT', 'public.provision_idempotency:INSERT', 'public.provision_idempotency:DELETE',
        'public.reap_agentic_purchases:SELECT'];
    v_have text[];
    v_diff text;
BEGIN
    SELECT coalesce(array_agg(x ORDER BY x), '{}') INTO v_have FROM (
        SELECT format('%I.%I:%s', n.nspname, c.relname, p.priv) AS x
          FROM pg_class c
          JOIN pg_namespace n ON n.oid = c.relnamespace
          CROSS JOIN unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER']) AS p(priv)
         WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
           AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\_toast%'
           AND n.nspname NOT LIKE 'pg\_temp%'
           AND (has_table_privilege(v_role, c.oid, p.priv)
                OR (p.priv IN ('SELECT', 'INSERT', 'UPDATE', 'REFERENCES') AND has_any_column_privilege(v_role, c.oid, p.priv)))
        UNION ALL
        SELECT format('%I.%I:%s', n.nspname, c.relname, p.priv)
          FROM pg_class c
          JOIN pg_namespace n ON n.oid = c.relnamespace
          CROSS JOIN unnest(ARRAY['USAGE', 'SELECT', 'UPDATE']) AS p(priv)
         WHERE c.relkind = 'S'
           AND n.nspname NOT IN ('pg_catalog', 'information_schema')
           AND has_sequence_privilege(v_role, c.oid, p.priv)
    ) AS got;
    SELECT string_agg(d, ', ') INTO v_diff FROM (
        SELECT '+' || x AS d FROM unnest(v_have) AS x WHERE x <> ALL (v_want)
        UNION ALL
        SELECT '-' || x FROM unnest(v_want) AS x WHERE x <> ALL (v_have)) AS diff;
    IF v_diff IS NOT NULL THEN
        RAISE EXCEPTION 'STOP: sandbox_provision''s privileges differ from the specified set (+ extra, - missing; a + may come from PUBLIC): %', v_diff;
    END IF;
    SELECT string_agg(format('%I:%s', n.nspname, p.priv), ', ') INTO v_diff
      FROM pg_namespace n CROSS JOIN unnest(ARRAY['USAGE', 'CREATE']) AS p(priv)
     WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\_toast%'
       AND n.nspname NOT LIKE 'pg\_temp%'
       AND has_schema_privilege(v_role, n.oid, p.priv)
       AND NOT (n.nspname = 'public' AND p.priv = 'USAGE');
    IF v_diff IS NOT NULL THEN
        RAISE EXCEPTION 'STOP: sandbox_provision has schema privileges beyond USAGE on public: %', v_diff;
    END IF;
    IF NOT has_schema_privilege(v_role, 'public', 'USAGE') OR NOT has_database_privilege(v_role, current_database(), 'CONNECT') THEN
        RAISE EXCEPTION 'STOP: sandbox_provision lacks USAGE on public or CONNECT';
    END IF;
    IF has_database_privilege(v_role, current_database(), 'CREATE') OR has_database_privilege(v_role, current_database(), 'TEMP') THEN
        RAISE EXCEPTION 'STOP: sandbox_provision may CREATE or TEMP in this database (does PUBLIC still hold TEMPORARY?)';
    END IF;
    -- (The admin that created it is a member OF it, with ADMIN OPTION, by Postgres 16+'s rule for CREATEROLE: that
    --  gives the role nothing.)
    IF EXISTS (SELECT 1 FROM pg_auth_members WHERE member = v_role) THEN
        RAISE EXCEPTION 'STOP: sandbox_provision is a member of a role';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE oid = v_role AND rolcanlogin AND NOT rolinherit AND NOT rolsuper
                   AND NOT rolcreatedb AND NOT rolcreaterole AND NOT rolreplication AND NOT rolbypassrls
                   AND rolconnlimit = 4) THEN
        RAISE EXCEPTION 'STOP: sandbox_provision''s attributes are not LOGIN NOINHERIT, no other, CONNECTION LIMIT 4';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_db_role_setting WHERE setrole = v_role) THEN
        RAISE EXCEPTION 'STOP: sandbox_provision has a per-role setting';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_default_acl d, aclexplode(d.defaclacl) a WHERE a.grantee = v_role OR d.defaclrole = v_role) THEN
        RAISE EXCEPTION 'STOP: a default privilege names sandbox_provision';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_class WHERE relowner = v_role) OR EXISTS (SELECT 1 FROM pg_namespace WHERE nspowner = v_role)
       OR EXISTS (SELECT 1 FROM pg_proc WHERE proowner = v_role) THEN
        RAISE EXCEPTION 'STOP: sandbox_provision owns an object';
    END IF;
END $post$;

COMMIT;
\echo 'DONE sandbox_provision: exactly the specified privileges (part ':part')'

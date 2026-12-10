-- 312: THE SANDBOX PROVISION SERVICE'S OWN TABLES (portal -> sandbox provisioning design, 2026-12-10).
--
-- The production portal signs short-lived requests to a small public sandbox service (`provision`), which makes
-- sandbox agents, `ak_test_` keys and buyer-token issuers for portal developers. These three tables are that
-- service's bookkeeping. They live in the ONE migration chain, so they exist in every database; outside the
-- sandbox they stay empty (nothing outside `provision` reads or writes them).
--
--   sandbox_agent_owners   which portal developer (owner_ref = HMAC of the portal user id, never the id itself)
--                          made which sandbox agent. EVERY agent op but agent.create needs a matching row, so an
--                          agent made any other way (scripts/sandbox/register_partner_agent.py: the partners'
--                          keys) has none and can never be changed through the portal. Ownership never moves: the
--                          trigger refuses UPDATE. A row may be deleted (removing a test agent).
--   provision_requests     every signed request's jti, until its exp is an hour gone (replay refusal; the per-owner
--                          rate counts these rows). Pruned by the service itself, a bounded DELETE per insert.
--   provision_idempotency  which agent or key an idempotency_key already made, so a retry answers already_done
--                          WITHOUT the key (a key is shown once, in the first answer only). request_sha256 is the
--                          sha256 of the op and its arguments (for key.create, the agent_id): a repeated key whose
--                          request differs is refused as idempotency_key_reused, so a key used for agent A never
--                          answers for agent B. Pruned by the service, a bounded DELETE of rows over a day old.
--
-- No PII: owner_ref is a keyed hash, and no key, key hash, key prefix or token is stored here (api_keys holds the
-- key's sha256, as for every key).
--
-- schema-guard-exempt: no startup heal; production applies this file by hand as a gated one-off after its PR has
-- merged; the sandbox gets it from its own gated apply kit (the schema bootstrap refuses a non-empty database).
--
-- The op CHECKs are written `op::text IN (...)`, the one spelling PostgreSQL deparses the same after a dump and
-- restore, so a restored copy reads exactly as the reviewed shape.
--
-- Every name is schema-qualified, and the function pins its search_path: pg_restore runs with an empty search_path,
-- and a writer's temporary table of the same name must not shadow these.

CREATE TABLE IF NOT EXISTS public.sandbox_agent_owners (
    agent_id VARCHAR(50) PRIMARY KEY CHECK (agent_id ~ '^agent_[0-9a-f]{16}$'),
    owner_ref VARCHAR(64) NOT NULL CHECK (owner_ref ~ '^[0-9a-f]{64}$'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_sandbox_agent_owners_owner_ref ON public.sandbox_agent_owners (owner_ref);

CREATE OR REPLACE FUNCTION public.prevent_sandbox_agent_owner_update() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
    RAISE EXCEPTION 'sandbox_agent_owners: ownership never moves';
END;
$fn$;

-- CREATE OR REPLACE (Postgres 14+): a re-apply never leaves the table without its guard, not even for a moment.
CREATE OR REPLACE TRIGGER sandbox_agent_owners_no_update
    BEFORE UPDATE ON public.sandbox_agent_owners
    FOR EACH STATEMENT EXECUTE FUNCTION public.prevent_sandbox_agent_owner_update();

CREATE TABLE IF NOT EXISTS public.provision_requests (
    jti VARCHAR(64) PRIMARY KEY CHECK (jti ~ '^[A-Za-z0-9_-]{16,64}$'),
    owner_ref VARCHAR(64) NOT NULL CHECK (owner_ref ~ '^[0-9a-f]{64}$'),
    op VARCHAR(32) NOT NULL CHECK (op::text IN (
        'agent.create', 'key.list', 'key.create', 'key.revoke', 'issuer.put', 'issuer.delete', 'readiness.get')),
    exp TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_provision_requests_exp ON public.provision_requests (exp);
CREATE INDEX IF NOT EXISTS idx_provision_requests_owner_created ON public.provision_requests (owner_ref, created_at);

CREATE TABLE IF NOT EXISTS public.provision_idempotency (
    owner_ref VARCHAR(64) NOT NULL CHECK (owner_ref ~ '^[0-9a-f]{64}$'),
    op VARCHAR(32) NOT NULL CHECK (op::text IN ('agent.create', 'key.create')),
    idempotency_key VARCHAR(64) NOT NULL CHECK (idempotency_key ~ '^[A-Za-z0-9._:-]{8,64}$'),
    agent_id VARCHAR(50) NOT NULL CHECK (agent_id ~ '^agent_[0-9a-f]{16}$'),
    key_id INTEGER CHECK (key_id IS NULL OR key_id > 0),
    request_sha256 VARCHAR(64) NOT NULL CHECK (request_sha256 ~ '^[0-9a-f]{64}$'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (owner_ref, op, idempotency_key),
    CONSTRAINT ck_provision_idempotency_key_id CHECK ((op = 'key.create') = (key_id IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS idx_provision_idempotency_created ON public.provision_idempotency (created_at);

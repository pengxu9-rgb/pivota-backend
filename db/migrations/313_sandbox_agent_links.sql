-- 313: WHICH SANDBOX AGENT A PORTAL APP USES (portal -> sandbox provisioning, design rev 2.1, 2026-12-10, ACKed;
-- reports/sandbox_portal_provisioning_design_2026_12_10.md in the quality-gate worktree).
--
-- Production's side of the link. When a developer first opens Get started, the portal asks the sandbox's
-- `provision` service for an agent; the sandbox mints the id (decision 9.1) and the portal records it here, next to
-- the portal app (`agents.agent_id`) and the portal user who made it. Production stores NO sandbox key, key hash or
-- key prefix: the key is passed through to the developer once and never kept.
--
--   prod_agent_id      the portal app (agents.agent_id, VARCHAR(50)); at most ONE active link per app
--   user_id            the portal user (users.id) who made the link; the per-user limit counts active links
--   sandbox_agent_id   the sandbox's agent id; unique across every link, active or not (never reused)
--   status             'active' or 'unlinked' (a link is never deleted by the portal; unlinking keeps the record)
--
-- No foreign keys, on purpose: a link outlives an app or a user it names, as a record of which sandbox agent that
-- developer was given. No PII: ids only.
--
-- schema-guard-exempt: no startup heal; production applies this file by hand as a gated one-off after its PR has
-- merged (Peng's go, 12-10, in the controller session). The sandbox gets the empty table from the schema dump.
--
-- Every name is schema-qualified, and the function pins its search_path: pg_restore runs with an empty search_path,
-- and a writer's temporary table of the same name must not shadow this one.

CREATE TABLE IF NOT EXISTS public.sandbox_agent_links (
    id BIGSERIAL PRIMARY KEY,
    prod_agent_id VARCHAR(50) NOT NULL CHECK (length(prod_agent_id) BETWEEN 1 AND 50),
    user_id INTEGER NOT NULL CHECK (user_id > 0),
    sandbox_agent_id VARCHAR(50) NOT NULL CHECK (sandbox_agent_id ~ '^agent_[0-9a-f]{16}$'),
    status VARCHAR(16) NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'unlinked')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    unlinked_at TIMESTAMPTZ,
    CONSTRAINT ck_sandbox_agent_links_unlinked_at CHECK ((status = 'unlinked') = (unlinked_at IS NOT NULL)),
    CONSTRAINT uq_sandbox_agent_links_sandbox_agent UNIQUE (sandbox_agent_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_sandbox_agent_links_active_app
    ON public.sandbox_agent_links (prod_agent_id) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_sandbox_agent_links_user_active
    ON public.sandbox_agent_links (user_id) WHERE status = 'active';

-- A link's identity never changes, and an unlinked link stays unlinked: the only UPDATE allowed is active -> unlinked.
CREATE OR REPLACE FUNCTION public.guard_sandbox_agent_link_update() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
    IF NEW.id IS DISTINCT FROM OLD.id OR NEW.prod_agent_id IS DISTINCT FROM OLD.prod_agent_id
       OR NEW.user_id IS DISTINCT FROM OLD.user_id OR NEW.sandbox_agent_id IS DISTINCT FROM OLD.sandbox_agent_id
       OR NEW.created_at IS DISTINCT FROM OLD.created_at
       OR NOT (OLD.status = 'active' AND NEW.status = 'unlinked') THEN
        RAISE EXCEPTION 'sandbox_agent_links: only active -> unlinked may change';
    END IF;
    RETURN NEW;
END;
$fn$;

CREATE OR REPLACE TRIGGER sandbox_agent_links_guard_update
    BEFORE UPDATE ON public.sandbox_agent_links
    FOR EACH ROW EXECUTE FUNCTION public.guard_sandbox_agent_link_update();

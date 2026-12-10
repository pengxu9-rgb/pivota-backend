-- 313: WHICH SANDBOX AGENT A PORTAL APP USES (portal -> sandbox provisioning design, 2026-12-10).
--
-- Production's side of the link. When a developer first opens Get started, the portal asks the sandbox's
-- `provision` service for an agent; the sandbox mints the id (decision 9.1) and the portal records it here, next to
-- the portal app (`agents.agent_id`) and the portal user who made it. Production stores NO sandbox key, key hash or
-- key prefix: the key is passed through to the developer once and never kept.
--
--   prod_agent_id      the portal app (agents.agent_id, VARCHAR(50)); at most ONE active link per app
--   user_id            the portal user (users.id) who made the link; the per-user limit counts active links
--   sandbox_agent_id   the sandbox's agent id; unique across every link, active or not, and a link is never
--                      deleted, so a sandbox agent is never handed to a second app or user
--   status             a link starts 'active'; the one change allowed is to 'unlinked' (the record is kept)
--
-- The guard trigger enforces all of it: an INSERT must be active, an UPDATE may only unlink (identity columns never
-- change), DELETE is refused row by row and TRUNCATE by a statement trigger. Erasing a user's links, if that is ever
-- needed, is an operator's gated one-off, not something the portal can do.
--
-- No foreign keys, on purpose: a link outlives an app or a user it names, as a record of which sandbox agent that
-- developer was given. No PII: ids only.
--
-- schema-guard-exempt: no startup heal; production applies this file by hand as a gated one-off after its PR has
-- merged. The sandbox does not need this table (it is production's record).
--
-- The status CHECK is written `status::text IN (...)`, the one spelling PostgreSQL deparses the same after a dump and
-- restore, so a restored copy reads exactly as the reviewed shape.
--
-- Every name is schema-qualified, and the function pins its search_path: pg_restore runs with an empty search_path,
-- and a writer's temporary table of the same name must not shadow this one.

CREATE TABLE IF NOT EXISTS public.sandbox_agent_links (
    id BIGSERIAL PRIMARY KEY,
    prod_agent_id VARCHAR(50) NOT NULL CHECK (length(prod_agent_id) BETWEEN 1 AND 50),
    user_id INTEGER NOT NULL CHECK (user_id > 0),
    sandbox_agent_id VARCHAR(50) NOT NULL CHECK (sandbox_agent_id ~ '^agent_[0-9a-f]{16}$'),
    status VARCHAR(16) NOT NULL DEFAULT 'active' CHECK (status::text IN ('active', 'unlinked')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    unlinked_at TIMESTAMPTZ,
    CONSTRAINT ck_sandbox_agent_links_unlinked_at CHECK ((status = 'unlinked') = (unlinked_at IS NOT NULL)),
    CONSTRAINT ck_sandbox_agent_links_unlinked_after_created CHECK (unlinked_at IS NULL OR unlinked_at >= created_at),
    CONSTRAINT uq_sandbox_agent_links_sandbox_agent UNIQUE (sandbox_agent_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_sandbox_agent_links_active_app
    ON public.sandbox_agent_links (prod_agent_id) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_sandbox_agent_links_user_active
    ON public.sandbox_agent_links (user_id) WHERE status = 'active';

-- A link starts active; its identity never changes; the only UPDATE allowed is active -> unlinked; it is never
-- deleted. One function for the row trigger (INSERT, UPDATE, DELETE) and the statement trigger (TRUNCATE).
CREATE OR REPLACE FUNCTION public.guard_sandbox_agent_link_change() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.status IS DISTINCT FROM 'active' OR NEW.unlinked_at IS NOT NULL THEN
            RAISE EXCEPTION 'sandbox_agent_links: a link starts active';
        END IF;
        RETURN NEW;
    ELSIF TG_OP = 'UPDATE' THEN
        IF NEW.id IS DISTINCT FROM OLD.id OR NEW.prod_agent_id IS DISTINCT FROM OLD.prod_agent_id
           OR NEW.user_id IS DISTINCT FROM OLD.user_id OR NEW.sandbox_agent_id IS DISTINCT FROM OLD.sandbox_agent_id
           OR NEW.created_at IS DISTINCT FROM OLD.created_at
           OR NOT (OLD.status = 'active' AND NEW.status = 'unlinked') THEN
            RAISE EXCEPTION 'sandbox_agent_links: only active -> unlinked may change';
        END IF;
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'sandbox_agent_links: links are never deleted';
END;
$fn$;

CREATE OR REPLACE TRIGGER sandbox_agent_links_guard
    BEFORE INSERT OR UPDATE OR DELETE ON public.sandbox_agent_links
    FOR EACH ROW EXECUTE FUNCTION public.guard_sandbox_agent_link_change();

CREATE OR REPLACE TRIGGER sandbox_agent_links_no_truncate
    BEFORE TRUNCATE ON public.sandbox_agent_links
    FOR EACH STATEMENT EXECUTE FUNCTION public.guard_sandbox_agent_link_change();

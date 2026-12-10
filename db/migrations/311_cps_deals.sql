-- 311: DIRECT CPS DEALS, their store domains and their terms (employee portal Phase 4a,
-- reports/employee_portal_phase4_plan_2026_12_10.md).
--
-- A deal is a merchant's agreement to pay us a share of each sale we send to its stores. It is keyed by STORE
-- DOMAINS (plan decision 5), the one thing every protocol rail records about a store; a deal may name a merchant
-- account (merchant_onboarding.merchant_id) but needs none.
--
--   cps_deals                  one row per deal. Only status and updated_at ever change; an ended deal never changes
--                              again, and no deal is ever deleted (row trigger).
--   cps_deal_domains           which deal holds a domain, and from when until when. A domain is held by at most ONE
--                              deal at a time (partial unique index), whatever that deal's status, until it is
--                              released. A row changes once: released_at is set. Never deleted.
--   cps_deal_terms             proposed terms, append-only: a change of terms is a new row, never an edit.
--   cps_deal_terms_decisions   one decision per proposal, append-only. Terms take effect when APPROVED (decided_at):
--                              a sale uses the terms in force when it was sent, so older sales keep theirs.
--                              Approval needs a SECOND person (plan decision 4): the proposer is copied here through
--                              a composite foreign key, and a CHECK refuses approved_by = proposed_by. Only the
--                              proposer may withdraw.
--   cps_deal_events            the deal's history, append-only: who did what, when.
--
-- No buyer data: deals name stores, rates and staff user ids (never an email: the CHECKs below).
--
-- THESE TABLES HAVE NO STARTUP HEAL, ON PURPOSE (schema-guard-exempt: no startup heal; a gated one-off builds them).
-- Production does not run db/migrations/ at boot: this file is applied there once, by hand, as a gated one-off after
-- its PR has merged. Until then services/cps_deals.deals_ready answers False and every /employee/cps route answers
-- 503. New, empty tables.
--
-- Every name is schema-qualified and every function pins its search_path: pg_restore runs with an empty
-- search_path, and a writer's temporary table of the same name must not shadow these.

CREATE TABLE IF NOT EXISTS public.cps_deals (
    deal_id VARCHAR(40) PRIMARY KEY CHECK (deal_id ~ '^cpsd_[0-9a-f]{24}$'),
    display_name VARCHAR(120) NOT NULL CHECK (length(btrim(display_name)) > 0),
    merchant_id VARCHAR(64) NULL CHECK (merchant_id IS NULL OR merchant_id ~ '^[A-Za-z0-9_-]{1,64}$'),
    status VARCHAR(16) NOT NULL CHECK (status IN ('draft', 'live', 'paused', 'ended')),
    contract_signed_on DATE NULL,
    created_by VARCHAR(128) NOT NULL CHECK (position('@' in created_by) = 0 AND length(created_by) > 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS public.cps_deal_domains (
    deal_id VARCHAR(40) NOT NULL REFERENCES public.cps_deals (deal_id),
    -- Lower case, no scheme, no path, no port, no leading "www." (a store is matched with and without it).
    domain VARCHAR(253) NOT NULL CHECK (
        domain ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$'
        AND left(domain, 4) <> 'www.'),
    held_from TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    released_at TIMESTAMPTZ NULL CHECK (released_at IS NULL OR released_at >= held_from),
    PRIMARY KEY (deal_id, domain, held_from)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_cps_deal_domains_held
    ON public.cps_deal_domains (domain) WHERE released_at IS NULL;

CREATE TABLE IF NOT EXISTS public.cps_deal_terms (
    terms_id VARCHAR(40) PRIMARY KEY CHECK (terms_id ~ '^cpst_[0-9a-f]{24}$'),
    deal_id VARCHAR(40) NOT NULL REFERENCES public.cps_deals (deal_id),
    base_rate_bp INTEGER NOT NULL CHECK (base_rate_bp BETWEEN 0 AND 10000),
    -- {"category key": basis points}; its keys and values are checked by services/cps_deals.validate_terms.
    category_rates JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(category_rates) = 'object'),
    basis VARCHAR(48) NOT NULL CHECK (basis = 'item_price_before_tax_and_shipping'),
    return_window_days INTEGER NOT NULL CHECK (return_window_days BETWEEN 0 AND 365),
    invoice_currency VARCHAR(3) NOT NULL CHECK (invoice_currency ~ '^[A-Z]{3}$'),
    payment_due_days INTEGER NOT NULL CHECK (payment_due_days BETWEEN 0 AND 180),
    agent_share_bp INTEGER NOT NULL CHECK (agent_share_bp BETWEEN 0 AND 10000),
    proposed_by VARCHAR(128) NOT NULL CHECK (position('@' in proposed_by) = 0 AND length(proposed_by) > 0),
    proposed_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_cps_deal_terms_proposer UNIQUE (terms_id, proposed_by)
);

CREATE INDEX IF NOT EXISTS ix_cps_deal_terms_deal ON public.cps_deal_terms (deal_id, proposed_at);

CREATE TABLE IF NOT EXISTS public.cps_deal_terms_decisions (
    terms_id VARCHAR(40) PRIMARY KEY,
    proposed_by VARCHAR(128) NOT NULL,
    decision VARCHAR(16) NOT NULL CHECK (decision IN ('approved', 'rejected', 'withdrawn')),
    decided_by VARCHAR(128) NOT NULL CHECK (position('@' in decided_by) = 0 AND length(decided_by) > 0),
    decided_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT fk_cps_deal_terms_decisions_terms FOREIGN KEY (terms_id, proposed_by)
        REFERENCES public.cps_deal_terms (terms_id, proposed_by),
    CONSTRAINT ck_cps_deal_terms_second_person CHECK (decision <> 'approved' OR decided_by <> proposed_by),
    CONSTRAINT ck_cps_deal_terms_withdrawn_by_proposer CHECK (decision <> 'withdrawn' OR decided_by = proposed_by)
);

CREATE TABLE IF NOT EXISTS public.cps_deal_events (
    event_id BIGSERIAL PRIMARY KEY,
    deal_id VARCHAR(40) NOT NULL REFERENCES public.cps_deals (deal_id),
    kind VARCHAR(24) NOT NULL CHECK (kind IN (
        'created', 'domain_added', 'domain_released', 'terms_proposed', 'terms_approved', 'terms_rejected',
        'terms_withdrawn', 'went_live', 'paused', 'resumed', 'ended')),
    actor VARCHAR(128) NOT NULL CHECK (position('@' in actor) = 0 AND length(actor) > 0),
    at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    terms_id VARCHAR(40) NULL REFERENCES public.cps_deal_terms (terms_id),
    domain VARCHAR(253) NULL
);

CREATE INDEX IF NOT EXISTS ix_cps_deal_events_deal ON public.cps_deal_events (deal_id, event_id);

-- Append-only tables: no UPDATE, DELETE or TRUNCATE.
CREATE OR REPLACE FUNCTION public.cps_refuse_mutation() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
END;
$fn$;

CREATE OR REPLACE TRIGGER cps_deal_terms_immutable
    BEFORE UPDATE OR DELETE OR TRUNCATE ON public.cps_deal_terms
    FOR EACH STATEMENT EXECUTE FUNCTION public.cps_refuse_mutation();
CREATE OR REPLACE TRIGGER cps_deal_terms_decisions_immutable
    BEFORE UPDATE OR DELETE OR TRUNCATE ON public.cps_deal_terms_decisions
    FOR EACH STATEMENT EXECUTE FUNCTION public.cps_refuse_mutation();
CREATE OR REPLACE TRIGGER cps_deal_events_immutable
    BEFORE UPDATE OR DELETE OR TRUNCATE ON public.cps_deal_events
    FOR EACH STATEMENT EXECUTE FUNCTION public.cps_refuse_mutation();
CREATE OR REPLACE TRIGGER cps_deals_no_truncate
    BEFORE TRUNCATE ON public.cps_deals
    FOR EACH STATEMENT EXECUTE FUNCTION public.cps_refuse_mutation();
CREATE OR REPLACE TRIGGER cps_deal_domains_no_truncate
    BEFORE TRUNCATE ON public.cps_deal_domains
    FOR EACH STATEMENT EXECUTE FUNCTION public.cps_refuse_mutation();

-- A deal: never deleted; only status and updated_at change; an ended deal never changes again.
CREATE OR REPLACE FUNCTION public.cps_deals_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'cps_deals rows are never deleted';
    END IF;
    IF OLD.status = 'ended' THEN
        RAISE EXCEPTION 'cps_deals: an ended deal never changes';
    END IF;
    IF NEW.deal_id IS DISTINCT FROM OLD.deal_id OR NEW.display_name IS DISTINCT FROM OLD.display_name
       OR NEW.merchant_id IS DISTINCT FROM OLD.merchant_id
       OR NEW.contract_signed_on IS DISTINCT FROM OLD.contract_signed_on
       OR NEW.created_by IS DISTINCT FROM OLD.created_by OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'cps_deals: only status and updated_at change';
    END IF;
    RETURN NEW;
END;
$fn$;

CREATE OR REPLACE TRIGGER cps_deals_guarded
    BEFORE UPDATE OR DELETE ON public.cps_deals
    FOR EACH ROW EXECUTE FUNCTION public.cps_deals_guard();

-- A held domain: never deleted; changes once, when released_at is set.
CREATE OR REPLACE FUNCTION public.cps_deal_domains_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'cps_deal_domains rows are never deleted';
    END IF;
    IF OLD.released_at IS NOT NULL OR NEW.released_at IS NULL
       OR NEW.deal_id IS DISTINCT FROM OLD.deal_id OR NEW.domain IS DISTINCT FROM OLD.domain
       OR NEW.held_from IS DISTINCT FROM OLD.held_from THEN
        RAISE EXCEPTION 'cps_deal_domains: a row changes once, when it is released';
    END IF;
    RETURN NEW;
END;
$fn$;

CREATE OR REPLACE TRIGGER cps_deal_domains_guarded
    BEFORE UPDATE OR DELETE ON public.cps_deal_domains
    FOR EACH ROW EXECUTE FUNCTION public.cps_deal_domains_guard();

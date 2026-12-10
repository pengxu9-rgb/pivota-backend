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
-- THE DATABASE KEEPS THE RULES WITHOUT THE SERVICE, on INSERT as well as UPDATE (the commission ledger, migration 314,
-- reads these rows to decide which sales a deal earns on, so a row written past the service must not move money):
--   * every time is the database's clock (CURRENT_TIMESTAMP, set by a BEFORE INSERT trigger), never the writer's: no
--     hold, approval or history entry can be backdated or dated ahead;
--   * a deal is created draft; its status moves only draft -> live, live <-> paused, and draft/live/paused -> ended;
--     going live needs approved terms and a held domain; a live deal keeps a domain;
--   * a domain is held from the moment it is added, and released at the moment it is released; an ended deal takes
--     no domain and no terms;
--   * the history's status entries follow the same lines, and at commit a deal's status is the one its history says
--     (a deferred constraint trigger), so the ledger's reading of when a deal was live is the deal's own.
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

-- A deal: created draft, never deleted; only status (along its lines) and updated_at change; an ended deal never
-- changes again.
CREATE OR REPLACE FUNCTION public.cps_deals_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'cps_deals rows are never deleted';
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF NEW.status IS DISTINCT FROM 'draft' THEN
            RAISE EXCEPTION 'cps_deals: a deal is created draft';
        END IF;
        NEW.created_at := CURRENT_TIMESTAMP;
        NEW.updated_at := CURRENT_TIMESTAMP;
        RETURN NEW;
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
    IF NEW.status IS DISTINCT FROM OLD.status THEN
        IF NOT ((OLD.status = 'draft' AND NEW.status = 'live') OR (OLD.status = 'live' AND NEW.status = 'paused')
                OR (OLD.status = 'paused' AND NEW.status = 'live') OR NEW.status = 'ended') THEN
            RAISE EXCEPTION 'cps_deals: status % cannot become %', OLD.status, NEW.status;
        END IF;
        IF NEW.status = 'live' AND NOT EXISTS (
                SELECT 1 FROM public.cps_deal_terms t JOIN public.cps_deal_terms_decisions x ON x.terms_id = t.terms_id
                 WHERE t.deal_id = NEW.deal_id AND x.decision = 'approved') THEN
            RAISE EXCEPTION 'cps_deals: a deal goes live only with approved terms';
        END IF;
        IF NEW.status = 'live' AND NOT EXISTS (
                SELECT 1 FROM public.cps_deal_domains d WHERE d.deal_id = NEW.deal_id AND d.released_at IS NULL) THEN
            RAISE EXCEPTION 'cps_deals: a deal goes live only with a held domain';
        END IF;
    END IF;
    NEW.updated_at := CURRENT_TIMESTAMP;
    RETURN NEW;
END;
$fn$;

CREATE OR REPLACE TRIGGER cps_deals_guarded
    BEFORE INSERT OR UPDATE OR DELETE ON public.cps_deals
    FOR EACH ROW EXECUTE FUNCTION public.cps_deals_guard();

-- A held domain: held from the moment it is added (never by an ended deal); never deleted; changes once, when it is
-- released, at that moment; a live deal keeps at least one.
CREATE OR REPLACE FUNCTION public.cps_deal_domains_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
    deal_status TEXT;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'cps_deal_domains rows are never deleted';
    END IF;
    SELECT d.status INTO deal_status FROM public.cps_deals d WHERE d.deal_id = NEW.deal_id;
    IF TG_OP = 'INSERT' THEN
        IF NEW.released_at IS NOT NULL THEN
            RAISE EXCEPTION 'cps_deal_domains: a domain is added held, and released later';
        END IF;
        IF deal_status = 'ended' THEN
            RAISE EXCEPTION 'cps_deal_domains: an ended deal takes no domain';
        END IF;
        NEW.held_from := CURRENT_TIMESTAMP;
        RETURN NEW;
    END IF;
    IF OLD.released_at IS NOT NULL OR NEW.released_at IS NULL
       OR NEW.deal_id IS DISTINCT FROM OLD.deal_id OR NEW.domain IS DISTINCT FROM OLD.domain
       OR NEW.held_from IS DISTINCT FROM OLD.held_from THEN
        RAISE EXCEPTION 'cps_deal_domains: a row changes once, when it is released';
    END IF;
    IF deal_status = 'live' AND NOT EXISTS (
            SELECT 1 FROM public.cps_deal_domains o
             WHERE o.deal_id = NEW.deal_id AND o.released_at IS NULL
               AND (o.domain, o.held_from) IS DISTINCT FROM (NEW.domain, NEW.held_from)) THEN
        RAISE EXCEPTION 'cps_deal_domains: a live deal keeps a domain';
    END IF;
    NEW.released_at := CURRENT_TIMESTAMP;
    RETURN NEW;
END;
$fn$;

CREATE OR REPLACE TRIGGER cps_deal_domains_guarded
    BEFORE INSERT OR UPDATE OR DELETE ON public.cps_deal_domains
    FOR EACH ROW EXECUTE FUNCTION public.cps_deal_domains_guard();

-- Terms are proposed now, never for an ended deal; a decision is made now.
CREATE OR REPLACE FUNCTION public.cps_deal_terms_insert_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
    IF TG_TABLE_NAME = 'cps_deal_terms' THEN
        IF EXISTS (SELECT 1 FROM public.cps_deals d WHERE d.deal_id = NEW.deal_id AND d.status = 'ended') THEN
            RAISE EXCEPTION 'cps_deal_terms: an ended deal takes no terms';
        END IF;
        NEW.proposed_at := CURRENT_TIMESTAMP;
    ELSE
        NEW.decided_at := CURRENT_TIMESTAMP;
    END IF;
    RETURN NEW;
END;
$fn$;

CREATE OR REPLACE TRIGGER cps_deal_terms_insert_checked
    BEFORE INSERT ON public.cps_deal_terms
    FOR EACH ROW EXECUTE FUNCTION public.cps_deal_terms_insert_guard();
CREATE OR REPLACE TRIGGER cps_deal_terms_decisions_insert_checked
    BEFORE INSERT ON public.cps_deal_terms_decisions
    FOR EACH ROW EXECUTE FUNCTION public.cps_deal_terms_insert_guard();

-- A history entry is dated now. A status entry follows the status lines from the entry before it, and names the
-- status the deal has at that moment (the service changes the status, then writes its entry).
CREATE OR REPLACE FUNCTION public.cps_deal_events_insert_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
    deal_status TEXT;
    last_kind TEXT;
BEGIN
    NEW.at := CURRENT_TIMESTAMP;
    IF NEW.kind IN ('went_live', 'paused', 'resumed', 'ended') THEN
        SELECT d.status INTO deal_status FROM public.cps_deals d WHERE d.deal_id = NEW.deal_id;
        SELECT e.kind INTO last_kind FROM public.cps_deal_events e
         WHERE e.deal_id = NEW.deal_id AND e.kind IN ('went_live', 'paused', 'resumed', 'ended')
         ORDER BY e.event_id DESC LIMIT 1;
        IF NOT ((NEW.kind = 'went_live' AND deal_status = 'live' AND last_kind IS NULL)
                OR (NEW.kind = 'paused' AND deal_status = 'paused' AND last_kind IN ('went_live', 'resumed'))
                OR (NEW.kind = 'resumed' AND deal_status = 'live' AND last_kind = 'paused')
                OR (NEW.kind = 'ended' AND deal_status = 'ended' AND last_kind IS DISTINCT FROM 'ended')) THEN
            RAISE EXCEPTION 'cps_deal_events: % does not follow the deal''s history', NEW.kind;
        END IF;
    END IF;
    RETURN NEW;
END;
$fn$;

CREATE OR REPLACE TRIGGER cps_deal_events_insert_checked
    BEFORE INSERT ON public.cps_deal_events
    FOR EACH ROW EXECUTE FUNCTION public.cps_deal_events_insert_guard();

-- At commit, a deal's status is the one its history says: draft with no status entry, live after went_live or
-- resumed, paused after paused, ended after ended. A status changed with no entry, or an entry with no change, is
-- refused when the transaction commits.
CREATE OR REPLACE FUNCTION public.cps_deals_status_matches_history() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
    deal_status TEXT;
    last_kind TEXT;
    history_says TEXT;
BEGIN
    SELECT d.status INTO deal_status FROM public.cps_deals d WHERE d.deal_id = NEW.deal_id;
    SELECT e.kind INTO last_kind FROM public.cps_deal_events e
     WHERE e.deal_id = NEW.deal_id AND e.kind IN ('went_live', 'paused', 'resumed', 'ended')
     ORDER BY e.event_id DESC LIMIT 1;
    history_says := CASE WHEN last_kind IS NULL THEN 'draft'
                         WHEN last_kind IN ('went_live', 'resumed') THEN 'live'
                         ELSE last_kind END;
    IF deal_status IS DISTINCT FROM history_says THEN
        RAISE EXCEPTION 'cps_deals: status % is not what the deal''s history says', deal_status;
    END IF;
    RETURN NULL;
END;
$fn$;

-- A constraint trigger has no OR REPLACE: dropped and made again, so the file can be re-run.
DROP TRIGGER IF EXISTS cps_deals_status_checked ON public.cps_deals;
CREATE CONSTRAINT TRIGGER cps_deals_status_checked
    AFTER INSERT OR UPDATE ON public.cps_deals
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION public.cps_deals_status_matches_history();

-- THE CLOCK. Every date above is CURRENT_TIMESTAMP, the writing transaction's START, so one action's rows share one
-- instant (a status entry and the releases of an end; an approval and its entry). A date takes effect only when its
-- transaction commits, so a transaction held open would date a hold, a release, an approval or a status entry before
-- other sessions could see it. This deferred check bounds that gap: the transaction that writes one of the dates the
-- commission ledger (314) reads must commit within 60 seconds of its start (the service's take milliseconds). The
-- accrual reads only sales older than its settle margin (services/cps_commission_accrual.SETTLE_SECONDS, longer than
-- 60 seconds), so every date at or before such a sale was committed before the run began.
CREATE OR REPLACE FUNCTION public.cps_deal_dates_committed_promptly() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
    dated TIMESTAMPTZ;
BEGIN
    -- IF, not CASE: PL/pgSQL resolves every field a CASE names, and each table has only its own.
    IF TG_TABLE_NAME = 'cps_deal_domains' THEN
        dated := COALESCE(NEW.released_at, NEW.held_from);
    ELSIF TG_TABLE_NAME = 'cps_deal_terms_decisions' THEN
        dated := NEW.decided_at;
    ELSE
        dated := NEW.at;
    END IF;
    IF dated < clock_timestamp() - interval '60 seconds' THEN
        RAISE EXCEPTION '%: a dated row must commit within 60 seconds of its transaction''s start', TG_TABLE_NAME;
    END IF;
    RETURN NULL;
END;
$fn$;

DROP TRIGGER IF EXISTS cps_deal_domains_dated ON public.cps_deal_domains;
CREATE CONSTRAINT TRIGGER cps_deal_domains_dated
    AFTER INSERT OR UPDATE ON public.cps_deal_domains
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION public.cps_deal_dates_committed_promptly();
DROP TRIGGER IF EXISTS cps_deal_terms_decisions_dated ON public.cps_deal_terms_decisions;
CREATE CONSTRAINT TRIGGER cps_deal_terms_decisions_dated
    AFTER INSERT ON public.cps_deal_terms_decisions
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION public.cps_deal_dates_committed_promptly();
DROP TRIGGER IF EXISTS cps_deal_events_dated ON public.cps_deal_events;
CREATE CONSTRAINT TRIGGER cps_deal_events_dated
    AFTER INSERT ON public.cps_deal_events
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION public.cps_deal_dates_committed_promptly();

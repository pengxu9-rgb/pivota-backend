-- 311: DIRECT CPS DEALS, their store domains and their terms (employee portal Phase 4a).
--
-- A deal is a merchant's agreement to pay us a share of each sale we send to its stores. It is keyed by STORE
-- DOMAINS, the one thing every protocol rail records about a store; a deal may name a merchant account
-- (merchant_onboarding.merchant_id) but needs none.
--
--   cps_deals                  one row per deal. Only status and updated_at ever change; an ended deal never changes
--                              again, and no deal is ever deleted (row trigger).
--   cps_deal_domains           which deal holds a domain, and from when until when. A domain is held by at most ONE
--                              deal at any moment, whatever that deal's status, until it is released. A row changes
--                              once: released_at is set. Never deleted.
--   cps_deal_terms             proposed terms, append-only: a change of terms is a new row, never an edit.
--   cps_deal_terms_decisions   one decision per proposal, append-only. Terms take effect when APPROVED (decided_at):
--                              a sale uses the terms in force when it was sent, so older sales keep theirs.
--                              Approval needs a SECOND person: the proposer is copied here through a composite
--                              foreign key, and a CHECK refuses approved_by = proposed_by. Only the proposer may
--                              withdraw.
--   cps_deal_events            the deal's history, append-only: who did what, when.
--
-- WHO. Every staff column (created_by, proposed_by, decided_by, actor) is an employees.employee_id (foreign key), of an
-- employee who is active when the row is written (the BEFORE INSERT triggers): one id per person, so no one approves
-- their own terms under a second id. The service writes the id it proved from the caller's employee membership.
-- No buyer data: deals name stores, rates and staff ids (never an email).
--
-- THE DATABASE KEEPS THE RULES WITHOUT THE SERVICE, on INSERT as well as UPDATE (the commission ledger, migration 314,
-- reads these rows to decide which sales a deal earns on, so a row written past the service must not move money):
--   * a deal is created draft; its status moves only draft -> live, live <-> paused, and draft/live/paused -> ended;
--     going live needs approved terms and a held domain, and a transaction other than the one that created the deal;
--     a live deal keeps a domain;
--   * a domain is held from the moment it is added, and released at the moment it is released; an ended deal takes
--     no domain and no terms;
--   * the history's status entries follow the same lines, and at commit a deal's status is the one its history says
--     (a deferred constraint trigger), so the ledger's reading of when a deal was live is the deal's own.
--
-- LOCKS AND THE CLOCK. Every write to a deal's rows first locks the deal's row (an UPDATE of cps_deals locks it
-- itself; the other tables' BEFORE triggers take FOR NO KEY UPDATE on it), so two writers on one deal take turns and
-- each guard reads the other's committed rows (no write skew: two releases cannot leave a live deal with no domain).
-- A hold or a release also takes a transaction lock on its domain, so the writers of one domain take turns across
-- deals. Then every date is clock_timestamp(), read AFTER those locks, never the writer's and never the transaction's
-- start: a hold always starts after the release before it committed, and no deal row is ever dated before its writer
-- held the deal's lock. The ledger's run takes FOR SHARE on every deal row before it reads them (314's service), so
-- every deal date up to the moment its run began is committed and seen.
--
-- THESE TABLES HAVE NO STARTUP HEAL, ON PURPOSE (schema-guard-exempt: no startup heal; a gated one-off builds them).
-- Production does not run db/migrations/ at boot: this file is applied there once, by hand, as a gated one-off after
-- its PR has merged. Until then services/cps_deals.deals_ready answers False and every /employee/cps route answers
-- 503. New, empty tables; public.employees (migration 031) must exist.
--
-- Each `col IN (...)` CHECK is written `col::text IN (...)`, as in 313: the one spelling PostgreSQL prints the same
-- after a dump and restore, so a restored copy reads exactly as the reviewed shape.
--
-- Every name is schema-qualified and every function pins its search_path: pg_restore runs with an empty
-- search_path, and a writer's temporary table of the same name must not shadow these. Every constraint is named:
-- services/cps_deals.deals_ready checks each one is there.

CREATE TABLE IF NOT EXISTS public.cps_deals (
    deal_id VARCHAR(40) NOT NULL,
    display_name VARCHAR(120) NOT NULL,
    merchant_id VARCHAR(64) NULL,
    status VARCHAR(16) NOT NULL,
    contract_signed_on DATE NULL,
    created_by VARCHAR(50) NOT NULL,
    created_xid xid8 NOT NULL DEFAULT pg_current_xact_id(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT pk_cps_deals PRIMARY KEY (deal_id),
    CONSTRAINT ck_cps_deals_id CHECK (deal_id ~ '^cpsd_[0-9a-f]{24}$'),
    CONSTRAINT ck_cps_deals_display_name CHECK (length(btrim(display_name)) > 0),
    CONSTRAINT ck_cps_deals_merchant_id CHECK (merchant_id IS NULL OR merchant_id ~ '^[A-Za-z0-9_-]{1,64}$'),
    CONSTRAINT ck_cps_deals_status CHECK (status::text IN ('draft', 'live', 'paused', 'ended')),
    CONSTRAINT ck_cps_deals_created_by CHECK (
        created_by = btrim(created_by) AND length(created_by) > 0 AND position('@' in created_by) = 0),
    CONSTRAINT fk_cps_deals_created_by FOREIGN KEY (created_by) REFERENCES public.employees (employee_id)
);

CREATE TABLE IF NOT EXISTS public.cps_deal_domains (
    deal_id VARCHAR(40) NOT NULL,
    -- Lower case, no scheme, no path, no port, no leading "www." (a store is matched with and without it), and not
    -- an IP address (no all-digit last label).
    domain VARCHAR(253) NOT NULL,
    held_from TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    released_at TIMESTAMPTZ NULL,
    CONSTRAINT pk_cps_deal_domains PRIMARY KEY (deal_id, domain, held_from),
    CONSTRAINT fk_cps_deal_domains_deal FOREIGN KEY (deal_id) REFERENCES public.cps_deals (deal_id),
    CONSTRAINT ck_cps_deal_domains_domain CHECK (
        domain ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$'
        AND left(domain, 4) <> 'www.' AND domain !~ '\.[0-9]+$'),
    CONSTRAINT ck_cps_deal_domains_released CHECK (released_at IS NULL OR released_at >= held_from)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_cps_deal_domains_held
    ON public.cps_deal_domains (domain) WHERE released_at IS NULL;

CREATE TABLE IF NOT EXISTS public.cps_deal_terms (
    terms_id VARCHAR(40) NOT NULL,
    deal_id VARCHAR(40) NOT NULL,
    base_rate_bp INTEGER NOT NULL,
    -- {"category key": basis points}: keys and values are checked by the BEFORE INSERT trigger below.
    category_rates JSONB NOT NULL DEFAULT '{}'::jsonb,
    basis VARCHAR(48) NOT NULL,
    return_window_days INTEGER NOT NULL,
    invoice_currency VARCHAR(3) NOT NULL,
    payment_due_days INTEGER NOT NULL,
    agent_share_bp INTEGER NOT NULL,
    proposed_by VARCHAR(50) NOT NULL,
    proposed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT pk_cps_deal_terms PRIMARY KEY (terms_id),
    CONSTRAINT ck_cps_deal_terms_id CHECK (terms_id ~ '^cpst_[0-9a-f]{24}$'),
    CONSTRAINT fk_cps_deal_terms_deal FOREIGN KEY (deal_id) REFERENCES public.cps_deals (deal_id),
    CONSTRAINT ck_cps_deal_terms_base_rate CHECK (base_rate_bp BETWEEN 0 AND 10000),
    CONSTRAINT ck_cps_deal_terms_category_rates CHECK (jsonb_typeof(category_rates) = 'object'),
    CONSTRAINT ck_cps_deal_terms_basis CHECK (basis = 'item_price_before_tax_and_shipping'),
    CONSTRAINT ck_cps_deal_terms_return_window CHECK (return_window_days BETWEEN 0 AND 365),
    CONSTRAINT ck_cps_deal_terms_currency CHECK (invoice_currency ~ '^[A-Z]{3}$'),
    CONSTRAINT ck_cps_deal_terms_payment_due CHECK (payment_due_days BETWEEN 0 AND 180),
    CONSTRAINT ck_cps_deal_terms_agent_share CHECK (agent_share_bp BETWEEN 0 AND 10000),
    CONSTRAINT ck_cps_deal_terms_proposed_by CHECK (
        proposed_by = btrim(proposed_by) AND length(proposed_by) > 0 AND position('@' in proposed_by) = 0),
    CONSTRAINT fk_cps_deal_terms_proposed_by FOREIGN KEY (proposed_by) REFERENCES public.employees (employee_id),
    CONSTRAINT uq_cps_deal_terms_proposer UNIQUE (terms_id, proposed_by),
    -- For the history's and the ledger's (314) composite foreign keys: terms belong to one deal.
    CONSTRAINT uq_cps_deal_terms_terms_deal UNIQUE (terms_id, deal_id)
);

CREATE INDEX IF NOT EXISTS ix_cps_deal_terms_deal ON public.cps_deal_terms (deal_id, proposed_at);

CREATE TABLE IF NOT EXISTS public.cps_deal_terms_decisions (
    terms_id VARCHAR(40) NOT NULL,
    proposed_by VARCHAR(50) NOT NULL,
    decision VARCHAR(16) NOT NULL,
    decided_by VARCHAR(50) NOT NULL,
    decided_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT pk_cps_deal_terms_decisions PRIMARY KEY (terms_id),
    CONSTRAINT ck_cps_deal_terms_decisions_decision CHECK (decision::text IN ('approved', 'rejected', 'withdrawn')),
    CONSTRAINT ck_cps_deal_terms_decisions_decided_by CHECK (
        decided_by = btrim(decided_by) AND length(decided_by) > 0 AND position('@' in decided_by) = 0),
    CONSTRAINT fk_cps_deal_terms_decisions_decided_by FOREIGN KEY (decided_by)
        REFERENCES public.employees (employee_id),
    CONSTRAINT fk_cps_deal_terms_decisions_terms FOREIGN KEY (terms_id, proposed_by)
        REFERENCES public.cps_deal_terms (terms_id, proposed_by),
    CONSTRAINT ck_cps_deal_terms_second_person CHECK (
        decision <> 'approved' OR lower(decided_by) <> lower(proposed_by)),
    CONSTRAINT ck_cps_deal_terms_withdrawn_by_proposer CHECK (decision <> 'withdrawn' OR decided_by = proposed_by)
);

CREATE TABLE IF NOT EXISTS public.cps_deal_events (
    event_id BIGSERIAL NOT NULL,
    deal_id VARCHAR(40) NOT NULL,
    kind VARCHAR(24) NOT NULL,
    actor VARCHAR(50) NOT NULL,
    at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    terms_id VARCHAR(40) NULL,
    domain VARCHAR(253) NULL,
    CONSTRAINT pk_cps_deal_events PRIMARY KEY (event_id),
    CONSTRAINT fk_cps_deal_events_deal FOREIGN KEY (deal_id) REFERENCES public.cps_deals (deal_id),
    CONSTRAINT ck_cps_deal_events_kind CHECK (kind::text IN (
        'created', 'domain_added', 'domain_released', 'terms_proposed', 'terms_approved', 'terms_rejected',
        'terms_withdrawn', 'went_live', 'paused', 'resumed', 'ended')),
    CONSTRAINT ck_cps_deal_events_actor CHECK (actor = btrim(actor) AND length(actor) > 0 AND position('@' in actor) = 0),
    CONSTRAINT fk_cps_deal_events_actor FOREIGN KEY (actor) REFERENCES public.employees (employee_id),
    -- An entry names only its own deal's terms.
    CONSTRAINT fk_cps_deal_events_terms FOREIGN KEY (terms_id, deal_id)
        REFERENCES public.cps_deal_terms (terms_id, deal_id)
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

-- A deal: created draft by an active employee, never deleted; only status (along its lines) and updated_at change;
-- it goes live only in a transaction after the one that created it (so its row was there for the ledger's run to
-- lock); an ended deal never changes again. An UPDATE has locked the row before this runs.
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
        IF NOT EXISTS (SELECT 1 FROM public.employees e
                        WHERE e.employee_id = NEW.created_by AND COALESCE(e.status, 'active') = 'active') THEN
            RAISE EXCEPTION 'cps_deals: written by an active employee only';
        END IF;
        NEW.created_xid := pg_current_xact_id();
        NEW.created_at := clock_timestamp();
        NEW.updated_at := NEW.created_at;
        RETURN NEW;
    END IF;
    IF OLD.status = 'ended' THEN
        RAISE EXCEPTION 'cps_deals: an ended deal never changes';
    END IF;
    IF NEW.deal_id IS DISTINCT FROM OLD.deal_id OR NEW.display_name IS DISTINCT FROM OLD.display_name
       OR NEW.merchant_id IS DISTINCT FROM OLD.merchant_id
       OR NEW.contract_signed_on IS DISTINCT FROM OLD.contract_signed_on
       OR NEW.created_by IS DISTINCT FROM OLD.created_by OR NEW.created_xid IS DISTINCT FROM OLD.created_xid
       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'cps_deals: only status and updated_at change';
    END IF;
    IF NEW.status IS DISTINCT FROM OLD.status THEN
        IF NOT ((OLD.status = 'draft' AND NEW.status = 'live') OR (OLD.status = 'live' AND NEW.status = 'paused')
                OR (OLD.status = 'paused' AND NEW.status = 'live') OR NEW.status = 'ended') THEN
            RAISE EXCEPTION 'cps_deals: status % cannot become %', OLD.status, NEW.status;
        END IF;
        IF NEW.status = 'live' AND OLD.created_xid = pg_current_xact_id() THEN
            RAISE EXCEPTION 'cps_deals: a deal goes live after the transaction that created it';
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
    NEW.updated_at := clock_timestamp();
    RETURN NEW;
END;
$fn$;

CREATE OR REPLACE TRIGGER cps_deals_guarded
    BEFORE INSERT OR UPDATE OR DELETE ON public.cps_deals
    FOR EACH ROW EXECUTE FUNCTION public.cps_deals_guard();

-- A held domain: held from the moment it is added (never by an ended deal, never while another deal holds it);
-- never deleted; changes once, when it is released, at that moment; a live deal keeps at least one. The deal's row
-- is locked first, then the domain: the dates are read after both locks.
CREATE OR REPLACE FUNCTION public.cps_deal_domains_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
    deal_status TEXT;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'cps_deal_domains rows are never deleted';
    END IF;
    SELECT d.status INTO deal_status FROM public.cps_deals d WHERE d.deal_id = NEW.deal_id FOR NO KEY UPDATE;
    PERFORM pg_advisory_xact_lock(hashtextextended('public.cps_deal_domains:' || NEW.domain, 0));
    IF TG_OP = 'INSERT' THEN
        IF NEW.released_at IS NOT NULL THEN
            RAISE EXCEPTION 'cps_deal_domains: a domain is added held, and released later';
        END IF;
        IF deal_status = 'ended' THEN
            RAISE EXCEPTION 'cps_deal_domains: an ended deal takes no domain';
        END IF;
        IF EXISTS (SELECT 1 FROM public.cps_deal_domains o
                    WHERE o.domain = NEW.domain AND (o.released_at IS NULL OR o.released_at > clock_timestamp())) THEN
            RAISE EXCEPTION USING ERRCODE = 'unique_violation',
                MESSAGE = 'cps_deal_domains: the domain is held by a deal';
        END IF;
        NEW.held_from := clock_timestamp();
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
    NEW.released_at := clock_timestamp();
    RETURN NEW;
END;
$fn$;

CREATE OR REPLACE TRIGGER cps_deal_domains_guarded
    BEFORE INSERT OR UPDATE OR DELETE ON public.cps_deal_domains
    FOR EACH ROW EXECUTE FUNCTION public.cps_deal_domains_guard();

-- Terms are proposed now by an active employee, never for an ended deal, with category rates of the right shape; a
-- decision is made now by an active employee. The deal's row is locked first.
CREATE OR REPLACE FUNCTION public.cps_deal_terms_insert_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
    deal_status TEXT;
    staff TEXT;
BEGIN
    IF TG_TABLE_NAME = 'cps_deal_terms' THEN
        SELECT d.status INTO deal_status FROM public.cps_deals d WHERE d.deal_id = NEW.deal_id FOR NO KEY UPDATE;
        IF deal_status = 'ended' THEN
            RAISE EXCEPTION 'cps_deal_terms: an ended deal takes no terms';
        END IF;
        IF (SELECT COUNT(*) FROM jsonb_object_keys(NEW.category_rates)) > 50 OR EXISTS (
                SELECT 1 FROM jsonb_each(NEW.category_rates) r
                 WHERE r.key !~ '^[a-z0-9][a-z0-9_-]{0,63}$' OR jsonb_typeof(r.value) <> 'number'
                    OR r.value::text !~ '^[0-9]{1,5}$' OR r.value::text::integer > 10000) THEN
            RAISE EXCEPTION 'cps_deal_terms: a category rate is a category key and whole basis points, 0 to 10000';
        END IF;
        staff := NEW.proposed_by;
        NEW.proposed_at := clock_timestamp();
    ELSE
        PERFORM 1 FROM public.cps_deals d JOIN public.cps_deal_terms t ON t.deal_id = d.deal_id
          WHERE t.terms_id = NEW.terms_id FOR NO KEY UPDATE OF d;
        staff := NEW.decided_by;
        NEW.decided_at := clock_timestamp();
    END IF;
    IF NOT EXISTS (SELECT 1 FROM public.employees e
                    WHERE e.employee_id = staff AND COALESCE(e.status, 'active') = 'active') THEN
        RAISE EXCEPTION '%: written by an active employee only', TG_TABLE_NAME;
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

-- A history entry is written by an active employee and dated now, after the deal's row is locked. A status entry
-- follows the status lines from the entry before it, and names the status the deal has at that moment (the service
-- changes the status, then writes its entry).
CREATE OR REPLACE FUNCTION public.cps_deal_events_insert_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
    deal_status TEXT;
    last_kind TEXT;
BEGIN
    SELECT d.status INTO deal_status FROM public.cps_deals d WHERE d.deal_id = NEW.deal_id FOR NO KEY UPDATE;
    IF NOT EXISTS (SELECT 1 FROM public.employees e
                    WHERE e.employee_id = NEW.actor AND COALESCE(e.status, 'active') = 'active') THEN
        RAISE EXCEPTION 'cps_deal_events: written by an active employee only';
    END IF;
    NEW.at := clock_timestamp();
    IF NEW.kind IN ('went_live', 'paused', 'resumed', 'ended') THEN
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
-- refused when the transaction commits (or at once, under SET CONSTRAINTS ... IMMEDIATE).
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

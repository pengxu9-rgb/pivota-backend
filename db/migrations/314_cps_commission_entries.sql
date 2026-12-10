-- 314: THE CPS COMMISSION LEDGER: one row per sale we sent to a store under a direct CPS deal (employee portal
-- Phase 4b). Written only by
-- services/cps_commission_accrual (the cps_commission_accrual_daily job, registered paused, flag
-- CPS_COMMISSION_ACCRUAL_ENABLED). Depends on 311 (cps_deals, cps_deal_terms).
--
-- ONE ROW PER SALE: (source_kind, source_ref) is unique, so a re-run never counts a sale twice.
-- PRICED ONCE: the deal, the terms row, the rate, the basis, the commission and the agent's share are fixed when
-- the row is written (the terms in force when the sale was sent; plan: older sales keep their terms) and never
-- change after: the row trigger below lets only the stage move, along its lines:
--     pending  -> approved   (its return window passed with no refund reported)
--     pending  -> reversed   (a refund was reported, or the sale is a test order)
--     approved -> reversed
--     approved -> invoiced -> paid      (Phase 4c writes these; nothing here does)
-- A reversal after invoicing is 4c's credit line, not a change of stage here. No row is ever deleted.
--
-- MONEY IS PER CURRENCY, in that currency's minor units; nothing here adds across currencies. When the item price
-- before tax and shipping cannot be told (plan decision 3), basis_status is 'unknown', and basis, commission and
-- share are NULL: such a row is shown, and never invoiced.
--
-- No buyer data: a sale is named by its rail's own id, its store's domain and its agent's id. Never an email,
-- an address, a name or a card.
--
-- NO STARTUP HEAL, ON PURPOSE (schema-guard-exempt: no startup heal; a gated one-off builds it), after 311, once
-- its PR has merged. Until then services/cps_commission_accrual.ledger_ready answers False: the job does nothing
-- and the ledger routes answer 503. A new, empty table. Every name is schema-qualified; every function pins its
-- search_path.
--
-- Each `col IN (...)` in a CHECK is written `col::text IN (...)`, as in 311 and 313: the one spelling PostgreSQL prints
-- the same after a dump and restore, so a restored copy reads exactly as the reviewed shape.

-- An entry's terms are its own deal's terms: the key below rests on 311's uq_cps_deal_terms_terms_deal.

CREATE TABLE IF NOT EXISTS public.cps_commission_entries (
    entry_id VARCHAR(40) NOT NULL,
    source_kind VARCHAR(16) NOT NULL,
    source_ref VARCHAR(128) NOT NULL,
    confirmed_by VARCHAR(16) NOT NULL,
    deal_id VARCHAR(40) NOT NULL,
    terms_id VARCHAR(40) NOT NULL,
    store_domain VARCHAR(253) NOT NULL,
    agent_id VARCHAR(128) NULL,
    sold_at TIMESTAMPTZ NOT NULL,
    currency VARCHAR(3) NOT NULL,
    basis_status VARCHAR(8) NOT NULL,
    -- At most 10^12 minor units (services/cps_commission_accrual.MAX_BASIS_MINOR), so basis x rate cannot overflow
    -- the arithmetic check below.
    basis_minor BIGINT NULL,
    rate_bp INTEGER NOT NULL,
    commission_minor BIGINT NULL,
    agent_share_bp INTEGER NOT NULL,
    agent_share_minor BIGINT NULL,
    window_ends_at TIMESTAMPTZ NOT NULL,
    stage VARCHAR(16) NOT NULL DEFAULT 'pending',
    approved_at TIMESTAMPTZ NULL,
    reversed_at TIMESTAMPTZ NULL,
    reversed_reason VARCHAR(24) NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT pk_cps_commission_entries PRIMARY KEY (entry_id),
    CONSTRAINT ck_cps_commission_entries_id CHECK (entry_id ~ '^cpse_[0-9a-f]{24}$'),
    CONSTRAINT ck_cps_commission_entries_source_kind CHECK (source_kind::text IN ('a2a', 'reap', 'ucp_handoff')),
    CONSTRAINT ck_cps_commission_entries_source_ref CHECK (
        length(source_ref) > 0 AND position('@' in source_ref) = 0),
    CONSTRAINT ck_cps_commission_entries_confirmed_by CHECK (confirmed_by::text IN ('our_rail', 'store_report')),
    CONSTRAINT fk_cps_commission_entries_deal FOREIGN KEY (deal_id) REFERENCES public.cps_deals (deal_id),
    CONSTRAINT ck_cps_commission_entries_agent_id CHECK (agent_id IS NULL OR position('@' in agent_id) = 0),
    CONSTRAINT ck_cps_commission_entries_currency CHECK (currency ~ '^[A-Z]{3}$'),
    CONSTRAINT ck_cps_commission_entries_basis_status CHECK (basis_status::text IN ('known', 'unknown')),
    CONSTRAINT ck_cps_commission_entries_basis_bounds CHECK (
        basis_minor IS NULL OR (basis_minor >= 0 AND basis_minor <= 1000000000000)),
    CONSTRAINT ck_cps_commission_entries_rate CHECK (rate_bp BETWEEN 0 AND 10000),
    CONSTRAINT ck_cps_commission_entries_commission CHECK (commission_minor IS NULL OR commission_minor >= 0),
    CONSTRAINT ck_cps_commission_entries_agent_share_bp CHECK (agent_share_bp BETWEEN 0 AND 10000),
    CONSTRAINT ck_cps_commission_entries_agent_share CHECK (agent_share_minor IS NULL OR agent_share_minor >= 0),
    CONSTRAINT ck_cps_commission_entries_stage CHECK (stage::text IN ('pending', 'approved', 'reversed', 'invoiced', 'paid')),
    CONSTRAINT ck_cps_commission_entries_reversed_reason CHECK (
        reversed_reason IS NULL OR reversed_reason::text IN ('refund_reported', 'test_order')),
    CONSTRAINT uq_cps_commission_entries_sale UNIQUE (source_kind, source_ref),
    CONSTRAINT fk_cps_commission_entries_terms FOREIGN KEY (terms_id, deal_id)
        REFERENCES public.cps_deal_terms (terms_id, deal_id),
    -- A known basis carries its money; an unknown one carries none.
    CONSTRAINT ck_cps_commission_entries_basis CHECK (
        (basis_status = 'known' AND basis_minor IS NOT NULL AND commission_minor IS NOT NULL
         AND agent_share_minor IS NOT NULL)
        OR (basis_status = 'unknown' AND basis_minor IS NULL AND commission_minor IS NULL
            AND agent_share_minor IS NULL)),
    -- The arithmetic, as services/cps_commission_accrual.price does it: floor of basis x rate, then floor of
    -- commission x share (fractions of a minor unit are left with the merchant, and with us).
    CONSTRAINT ck_cps_commission_entries_arithmetic CHECK (
        basis_status = 'unknown'
        OR (commission_minor = (basis_minor * rate_bp) / 10000
            AND agent_share_minor = (commission_minor * agent_share_bp) / 10000)),
    CONSTRAINT ck_cps_commission_entries_stage_times CHECK (
        (stage = 'pending' AND approved_at IS NULL AND reversed_at IS NULL AND reversed_reason IS NULL)
        OR (stage::text IN ('approved', 'invoiced', 'paid') AND approved_at IS NOT NULL AND reversed_at IS NULL
            AND reversed_reason IS NULL)
        OR (stage = 'reversed' AND reversed_at IS NOT NULL AND reversed_reason IS NOT NULL)),
    CONSTRAINT ck_cps_commission_entries_unknown_never_billed CHECK (
        basis_status = 'known' OR stage::text NOT IN ('invoiced', 'paid')),
    CONSTRAINT ck_cps_commission_entries_window CHECK (window_ends_at >= sold_at)
);

CREATE INDEX IF NOT EXISTS ix_cps_commission_entries_deal ON public.cps_commission_entries (deal_id, sold_at);
CREATE INDEX IF NOT EXISTS ix_cps_commission_entries_open
    ON public.cps_commission_entries (window_ends_at) WHERE stage = 'pending';

CREATE OR REPLACE FUNCTION public.cps_commission_entries_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
    IF TG_OP = 'TRUNCATE' THEN
        RAISE EXCEPTION 'cps_commission_entries is never truncated';
    END IF;
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'cps_commission_entries rows are never deleted';
    END IF;
    IF NEW.entry_id IS DISTINCT FROM OLD.entry_id OR NEW.source_kind IS DISTINCT FROM OLD.source_kind
       OR NEW.source_ref IS DISTINCT FROM OLD.source_ref OR NEW.confirmed_by IS DISTINCT FROM OLD.confirmed_by
       OR NEW.deal_id IS DISTINCT FROM OLD.deal_id OR NEW.terms_id IS DISTINCT FROM OLD.terms_id
       OR NEW.store_domain IS DISTINCT FROM OLD.store_domain OR NEW.agent_id IS DISTINCT FROM OLD.agent_id
       OR NEW.sold_at IS DISTINCT FROM OLD.sold_at OR NEW.currency IS DISTINCT FROM OLD.currency
       OR NEW.basis_status IS DISTINCT FROM OLD.basis_status OR NEW.basis_minor IS DISTINCT FROM OLD.basis_minor
       OR NEW.rate_bp IS DISTINCT FROM OLD.rate_bp OR NEW.commission_minor IS DISTINCT FROM OLD.commission_minor
       OR NEW.agent_share_bp IS DISTINCT FROM OLD.agent_share_bp
       OR NEW.agent_share_minor IS DISTINCT FROM OLD.agent_share_minor
       OR NEW.window_ends_at IS DISTINCT FROM OLD.window_ends_at OR NEW.created_at IS DISTINCT FROM OLD.created_at
       OR (OLD.approved_at IS NOT NULL AND NEW.approved_at IS DISTINCT FROM OLD.approved_at) THEN
        RAISE EXCEPTION 'cps_commission_entries: a priced sale never changes, only its stage';
    END IF;
    IF NEW.stage IS DISTINCT FROM OLD.stage AND NOT (
           (OLD.stage = 'pending' AND NEW.stage IN ('approved', 'reversed'))
        OR (OLD.stage = 'approved' AND NEW.stage IN ('reversed', 'invoiced'))
        OR (OLD.stage = 'invoiced' AND NEW.stage = 'paid')) THEN
        RAISE EXCEPTION 'cps_commission_entries: stage % cannot become %', OLD.stage, NEW.stage;
    END IF;
    IF NEW.stage = OLD.stage AND (NEW.reversed_at IS DISTINCT FROM OLD.reversed_at
                                  OR NEW.reversed_reason IS DISTINCT FROM OLD.reversed_reason) THEN
        RAISE EXCEPTION 'cps_commission_entries: a priced sale never changes, only its stage';
    END IF;
    RETURN NEW;
END;
$fn$;

-- A new entry is what the accrual writes, whoever writes it: pending, dated now, priced under its deal's terms in
-- force when the sale was made (the newest approved at or before sold_at: their rate, share and window), for a
-- store domain the deal held while it was live at that moment, and never a sale from the future. Only the basis
-- and the sale it names come from the writer.
CREATE OR REPLACE FUNCTION public.cps_commission_entries_insert_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
    t RECORD;
    last_kind TEXT;
BEGIN
    IF NEW.stage IS DISTINCT FROM 'pending' OR NEW.approved_at IS NOT NULL OR NEW.reversed_at IS NOT NULL
       OR NEW.reversed_reason IS NOT NULL THEN
        RAISE EXCEPTION 'cps_commission_entries: an entry is written pending';
    END IF;
    -- The deal's row is held while this reads its history, terms and domains: a deal writer (which locks it
    -- first, 311) cannot change them underneath (the accrual's run already holds every deal).
    PERFORM 1 FROM public.cps_deals d WHERE d.deal_id = NEW.deal_id FOR SHARE;
    NEW.created_at := clock_timestamp();
    IF NEW.sold_at > clock_timestamp() THEN
        RAISE EXCEPTION 'cps_commission_entries: a sale from the future';
    END IF;
    SELECT tt.base_rate_bp, tt.category_rates, tt.return_window_days, tt.agent_share_bp, x.decided_at INTO t
      FROM public.cps_deal_terms tt
      JOIN public.cps_deal_terms_decisions x ON x.terms_id = tt.terms_id AND x.decision = 'approved'
     WHERE tt.terms_id = NEW.terms_id AND tt.deal_id = NEW.deal_id;
    IF NOT FOUND OR t.decided_at > NEW.sold_at THEN
        RAISE EXCEPTION 'cps_commission_entries: its terms were not this deal''s approved terms when it sold';
    END IF;
    IF EXISTS (SELECT 1 FROM public.cps_deal_terms o
                 JOIN public.cps_deal_terms_decisions ox ON ox.terms_id = o.terms_id AND ox.decision = 'approved'
                WHERE o.deal_id = NEW.deal_id AND o.terms_id <> NEW.terms_id
                  AND ox.decided_at > t.decided_at AND ox.decided_at <= NEW.sold_at) THEN
        RAISE EXCEPTION 'cps_commission_entries: newer terms were in force when it sold';
    END IF;
    IF NEW.agent_share_bp IS DISTINCT FROM t.agent_share_bp
       -- n x 24 hours, as Python's timedelta(days=n): independent of the session's TimeZone (a "day" interval
       -- added in a zone with daylight saving is 23 or 25 hours across the change).
       OR NEW.window_ends_at IS DISTINCT FROM NEW.sold_at + t.return_window_days * interval '24 hours'
       OR NOT (NEW.rate_bp = t.base_rate_bp OR EXISTS (
                   SELECT 1 FROM jsonb_each_text(t.category_rates) AS c(k, v) WHERE c.v = NEW.rate_bp::text)) THEN
        RAISE EXCEPTION 'cps_commission_entries: its rate, share or window do not match its terms';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM public.cps_deal_domains d
                    WHERE d.deal_id = NEW.deal_id AND d.domain = NEW.store_domain AND d.held_from <= NEW.sold_at
                      AND (d.released_at IS NULL OR NEW.sold_at < d.released_at)) THEN
        RAISE EXCEPTION 'cps_commission_entries: the deal did not hold that store when it sold';
    END IF;
    SELECT e.kind INTO last_kind FROM public.cps_deal_events e
     WHERE e.deal_id = NEW.deal_id AND e.kind IN ('went_live', 'paused', 'resumed', 'ended') AND e.at <= NEW.sold_at
     ORDER BY e.event_id DESC LIMIT 1;
    IF last_kind IS NULL OR last_kind NOT IN ('went_live', 'resumed') THEN
        RAISE EXCEPTION 'cps_commission_entries: the deal was not live when it sold';
    END IF;
    RETURN NEW;
END;
$fn$;

CREATE OR REPLACE TRIGGER cps_commission_entries_insert_checked
    BEFORE INSERT ON public.cps_commission_entries
    FOR EACH ROW EXECUTE FUNCTION public.cps_commission_entries_insert_guard();

CREATE OR REPLACE TRIGGER cps_commission_entries_guarded
    BEFORE UPDATE OR DELETE ON public.cps_commission_entries
    FOR EACH ROW EXECUTE FUNCTION public.cps_commission_entries_guard();
CREATE OR REPLACE TRIGGER cps_commission_entries_no_truncate
    BEFORE TRUNCATE ON public.cps_commission_entries
    FOR EACH STATEMENT EXECUTE FUNCTION public.cps_commission_entries_guard();

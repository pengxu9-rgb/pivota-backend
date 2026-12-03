-- 304: AN AGENT'S ADMISSION, AND THE ONE "MAY THIS SELLER BE SHOWN" FUNCTION (ADR-033 Amendment 1 and 2; P3 of
-- live get_offers). Alters `seller_admissions` (migration 303) only. Nothing is dropped.
--
-- WHO WROTE A ROW: `origin`.
--   person              a person wrote it (the admin exclusion route, S8's record-writing, a person's review)
--   lane_request        an agent, on the live checks of one request (Amendment 1 item 2)
--   coverage_gap_check  an agent, on the same checks, run for a coverage gap rather than a buyer's request
-- Every row 303 already holds was a person's, so the column is added with DEFAULT 'person' to fill them and the
-- default is dropped in the same file: from here on a writer names its origin or the insert is refused.
-- `origin` never changes (trigger below): an agent cannot turn a person's row into its own, or the reverse.
--
-- WHAT BINDS AN AGENT ROW: THE CHECKS AND THE TRIGGERS BELOW (each names the rule a refused row broke):
--   * the tier `verified_retailer`, and nothing else (Amendment 1 item 1);
--   * one brand and one market: never the wildcard brand, never the wildcard market;
--   * no reviewer and no owner's go: an agent is neither;
--   * decided_at and created_at are the database's WALL clock (clock_timestamp(), not the transaction's start) at the
--     insert, read after the advisory lock below is held (the insert trigger sets both; a value the writer sends is
--     replaced, and the expiry is moved with them so its TTL is kept), and neither ever changes afterwards;
--     decided_at <= created_at + 1 minute. A PERSON row's created_at, and its decided_at when left NULL or the
--     transaction's start, are the seller's ordering clock instead (seller_admission_clock: the wall clock, and later than
--     everything of the seller already there), as are every held_at, withdrawn_at and cleared_at. (A person row inserted
--     above READ COMMITTED is ordered by what its snapshot saw: it can stand at the same moment as a withdrawal committed
--     before it, and then does not serve.) id, created_at and selling_domain never change on any row;
--   * an agent row whose decided_at is more than 5 minutes ahead of the wall clock (the server's clock was set back since)
--     is not shown, is not moved to `full`, and may be lapsed: the next live call for its key lapses it and admits the
--     seller on new checks. Until one does it is only not shown: when the clock comes within 5 minutes of its decided_at it
--     is shown again, for the life it was written with. The triggers read clock_timestamp(), so a long transaction never
--     lapses a healthy row; the gate, which is STABLE, reads the statement's time;
--   * no covered merchant ids (an agent row names a selling domain only);
--   * an expiry after decided_at and no later than decided_at + 24 hours while checks_stage = 'live', and no later
--     than decided_at + 720 hours (30 days) once 'full'. The 720 hours is services.seller_admission.agent_admission
--     .AGENT_ADMISSION_MAX_TTL and the 24 hours its LIVE_STAGE_TTL, held equal to the intervals below by
--     tests/test_seller_live_admission.py;
--   * `checks_stage`: 'live' (admitted on the live checks, in the request) or 'full' (S3's full checks passed after
--     the answer). NOT NULL on an agent row, NULL on a person's row. An agent row is INSERTED 'live' only (the insert
--     trigger refuses anything else). It moves only from 'live' to 'full', and with
--     it the expiry, only before that expiry has passed, and only in the writer's full-checks statement, which marks its
--     own transaction with set_config('pivota.seller_admission_stage_write', 'full', true);
--   * the decision token's sha256 (decision_token_sha256): the full checks of a row are accepted only with the
--     token its admission answered. Never on a person's row; never changed;
--   * evidence: at most 16 items and 4 KB as JSON text, each item exactly {check, source, read_at, result},
--     short tokens and a link with no '%', '?', '#', user info or port. No page body and no personal data fits.
--
-- HELD FOR A PERSON (Amendment 1 item 2): `held_at`, `held_by`, `held_reason`, all three or none, named after
-- 303's withdrawn_* columns. A hold is never cleared (trigger below): a person resolves it by withdrawing the row
-- and writing a new person row, so the history stays. A WITHDRAWAL IS FINAL TOO: once withdrawn_at is set, none of
-- the withdrawn_* columns changes again, and neither does the row's key (selling_domain, brand_key, market), tier or
-- covered merchant ids (the key of a seller with no domain),
-- so moving a withdrawn row's key cannot let a refused agent insert through. A WITHDRAWN ROW IS NEVER HELD: a hold on it
-- would stop nothing, so it is refused. A hold's held_at is the wall clock under the
-- lock too, so a hold that began before a person's clear and commits after it still stops the seller. A HELD ROW KEEPS ITS
-- KEY AND TIER, and an exclusion is never held (lifting it would lift the hold). withdrawn_by, withdraw_reason and
-- withdraw_owner_go_ref are written with withdrawn_at or not at all.
--
-- A PERSON'S LIVE RECORD KEEPS ITS KEY, TIER AND MERCHANT IDS TOO (as 307 will hold for every live record): an exclusion
-- edited into another tier, brand or market, or a record moved to another merchant, would be a lift or an admission with
-- no record of it. Withdraw it and write a new one. NOT EVEN A STALE KEY MOVES (307 holds the same): a record whose
-- brand_key the key function now spells otherwise cannot be held, withdrawn or lifted either (the CHECK refuses every update
-- of it), and no question finds it: its stop is a new record under the key the brand has now (docs/runbooks/seller_hold_clear.md).
-- Such a record that was already held still stops the seller's agents (found by its domain), but no longer stops a person's
-- record of that brand. 303 says the key function never changes; this is what happens if it does.
--
-- WITHDRAWN OR HELD STAYS DOWN, FOR THE WHOLE SELLER (Amendment 2 item 1; owner, 2026-12-01: "Hold whole seller"): an
-- agent row is refused, and an agent's row is not shown, while ANY row of the same selling domain, whatever its brand
-- and market, is held, or withdrawn in a way that stays down
-- (seller_admission_withdrawal_stays_down: not a lifted exclusion, and not an agent row that only lapsed,
-- withdrawn_by 'agent:expired'), or while a live exclusion covers it (303's seller_exclusion_for_row). A person can
-- still insert. The insert takes a transaction advisory lock on the selling domain, and so does an update that sets
-- withdrawn_at or held_at, so a withdrawal and an agent insert for the same seller are never decided on each other's
-- stale view. The lock key is namespaced: hashtextextended('seller_admission:' || selling_domain, 0). An agent row is
-- written, a record held or withdrawn, and a seller cleared, at READ COMMITTED only. The three times are each later than every one already there
-- (seller_admission_clock).
--
-- AN AGENT WRITER NEVER TOUCHES A PERSON'S ROW: every statement the writer sends says origin <> 'person'. As
-- DEFENCE IN DEPTH ONLY, the writer also marks its transaction with set_config('pivota.seller_admission_actor',
-- 'agent', true), and while that mark stands the triggers refuse an insert or an update of a person's row. ANY
-- session can set or leave out that mark (and the stage mark above), so neither is a fence: a real fence would be a
-- separate database role for the agent writer, which is out of scope here. What binds an agent row is the CHECKs
-- and the triggers' unconditional rules.
--
-- seller_may_show(selling_domain, brand_key, market, merchant_id) -> (show, tier, reason): the ONE decision of
-- whether a stored admission lets a seller be shown. The live lane, and later ADR-033 S6's emit checks, call it.
-- It calls 303's seller_exclusion_for_row for the exclusion and restates none of it. It holds nothing specific to
-- a live request: a request's own live-check result is combined with its answer by the writer
-- (services/seller_admission/agent_admission.py), never passed in. seller_may_show_detail is the same decision
-- with the deciding record's id and origin beside it (the writer needs the origin); seller_may_show is a projection
-- of it, so the rules have one copy.
--
-- EVERY NAME SAYS ITS SCHEMA AND EVERY FUNCTION PINS ITS PATH. A session's pg_temp is searched first for tables AND
-- types, so an unqualified seller_admissions in a body would read a TEMP TABLE of that name: the gate would find no
-- exclusion, hold or withdrawal, and "no_served_tier" is not a stop for the live lane. pg_dump's restore loads rows with
-- an empty search_path, where an unqualified function in a CHECK is not found. Operators follow the path too, which
-- only the pin covers (and the pin carries into 303's functions when 304's call them). Held by
-- tests/test_seller_live_admission_names.py and tests/test_seller_live_admission_search_path_postgres.py.
-- RESTORE WITH A FULL pg_restore, as 303 says. A data-only load is not supported: the triggers below would run on it.
--
-- THE SELLER'S KEY is seller_registrable_domain(host): every subdomain of one store is one key. A store's myshopify name
-- and its public domain are TWO keys, and nothing stored pairs them: a hold on one does not stop an agent row on the
-- other. The caller must ask with both (ADR-031 live get_offers part 2, the two-key gate); until then no such seller is
-- served, because LIVE_LANE_SERVE=on is refused.
--
-- NO STARTUP HEAL (schema-guard-exempt: alters migration 303's table, which has no startup heal; a gated one-off
-- applies both after merge). Nothing serves from these tables until the live lane's later PR calls the route.
--
-- APPLY NOTES. In ONE transaction (the runner, or psql -1). Run without one, the columns, the CHECKs, the indexes, the
-- clears' table and the four triggers are still all there or none of them (one DO block, the last statement); the functions
-- before it are not, and the writer's attestation counts them. SELLER_EXCLUSION_WRITE (P1's admin exclusion route) STAYS OFF across the whole deploy + 304 apply
-- window: the exclusion INSERT breaks in either order. Code first, the INSERT names `origin`, which does not exist
-- until 304 is applied; 304 first, the code still running names no origin, which 304 refuses (no default). Turn it
-- on only once both the deploy and 304 are done. SELLER_ADMISSION_AGENT stays off until then too. Once any agent row
-- exists, 304 is effectively irreversible (its down file refuses).

-- LOCKS. The ALTERs and the triggers below take ACCESS EXCLUSIVE on seller_admissions (the index takes SHARE). Once ADR-033 P3's 307 is applied, every catalog INSERT takes ROW SHARE on seller_admissions through
-- its foreign key, so a DDL here queued behind a long writer would stall catalog writes behind it. The DO block's own
-- lock_timeout bounds that wait: the migration fails fast and is retried, instead of queueing writers. Apply
-- order: 303, then 304, then 307. Reverted in the opposite order: 303's down file refuses while 304's columns are
-- there. After applying or reverting, check that the objects are there or gone, not the exit code.

-- ── the evidence shape of an agent row ─────────────────────────────────────────────────────────────────
-- An array of at most 16 objects, each with exactly the keys check, source, read_at and result:
--   check    a token, e.g. 'brand_in_stock'
--   source   a token ('ucp_door.search_catalog') or an http(s) link with no user info, port, '%', query or
--            fragment: percent-encoded text could otherwise carry an email address or a query
--   read_at  an ISO 8601 date or UTC time
--   result   'pass', 'fail' or 'unreadable'
-- and 4096 bytes at most as JSON text. The writer builds the items itself and checks the same shape first.
CREATE OR REPLACE FUNCTION public.seller_admission_agent_evidence_ok(p_evidence pg_catalog.jsonb) RETURNS pg_catalog.bool
LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE
SET search_path = pg_catalog, public, pg_temp SET standard_conforming_strings = on SET row_security = off AS $fn$
DECLARE
    item jsonb;
BEGIN
    IF p_evidence IS NULL OR jsonb_typeof(p_evidence) <> 'array' THEN
        RETURN false;
    END IF;
    IF jsonb_array_length(p_evidence) > 16 OR octet_length(p_evidence::text) > 4096 THEN
        RETURN false;
    END IF;
    FOR item IN SELECT value FROM jsonb_array_elements(p_evidence) LOOP
        IF jsonb_typeof(item) <> 'object' THEN
            RETURN false;
        END IF;
        IF (SELECT array_agg(k ORDER BY k) FROM jsonb_object_keys(item) AS k)
                IS DISTINCT FROM ARRAY['check', 'read_at', 'result', 'source'] THEN
            RETURN false;
        END IF;
        IF jsonb_typeof(item -> 'check') <> 'string' OR jsonb_typeof(item -> 'source') <> 'string'
                OR jsonb_typeof(item -> 'read_at') <> 'string' OR jsonb_typeof(item -> 'result') <> 'string' THEN
            RETURN false;
        END IF;
        IF (item ->> 'check') !~ '^[a-z][a-z0-9_]{0,47}$' THEN
            RETURN false;
        END IF;
        IF NOT ((item ->> 'source') ~ '^[a-z][a-z0-9_.-]{0,63}$'
                OR ((item ->> 'source') ~ '^https?://[a-z0-9.-]+(/[A-Za-z0-9._~/-]*)?$'
                    AND length(item ->> 'source') <= 512)) THEN
            RETURN false;
        END IF;
        IF (item ->> 'read_at') !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}(T[0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]{1,6})?Z)?$' THEN
            RETURN false;
        END IF;
        IF (item ->> 'result') NOT IN ('pass', 'fail', 'unreadable') THEN
            RETURN false;
        END IF;
    END LOOP;
    RETURN true;
END;
$fn$;

-- ── which withdrawals stay down ────────────────────────────────────────────────────────────────────────
-- A withdrawn record keeps its seller down (Amendment 2 item 1) unless it is a lifted exclusion (a person allowing
-- the seller again) or an agent row that only lapsed (withdrawn_by 'agent:expired', which the update trigger allows
-- only on an expired, unheld agent row). One copy, used by the insert trigger and by seller_may_show_detail.
CREATE OR REPLACE FUNCTION public.seller_admission_withdrawal_stays_down(p_tier pg_catalog.text, p_withdrawn_by pg_catalog.text) RETURNS pg_catalog.bool
LANGUAGE sql IMMUTABLE PARALLEL SAFE
SET search_path = pg_catalog, public, pg_temp SET standard_conforming_strings = on SET row_security = off AS $fn$
    SELECT p_tier IS DISTINCT FROM 'excluded' AND p_withdrawn_by IS DISTINCT FROM 'agent:expired'
$fn$;

-- ── when a record blocks, and the one way to clear a whole seller ─────────────────────────────────────────
-- The moment since which a record blocks, or NULL when it does not: held, or withdrawn in a way that stays down. One copy.
CREATE OR REPLACE FUNCTION public.seller_admission_blocked_at(
    p_tier pg_catalog.text, p_withdrawn_by pg_catalog.text, p_withdrawn_at pg_catalog.timestamptz, p_held_at pg_catalog.timestamptz
) RETURNS pg_catalog.timestamptz
LANGUAGE sql IMMUTABLE PARALLEL SAFE
SET search_path = pg_catalog, public, pg_temp SET standard_conforming_strings = on SET row_security = off AS $fn$
    SELECT CASE WHEN p_withdrawn_at IS NULL THEN p_held_at
                WHEN public.seller_admission_withdrawal_stays_down(p_tier, p_withdrawn_by) THEN p_withdrawn_at END
$fn$;

-- A PERSON CLEARS A WHOLE SELLER in one action (POST /admin/seller-holds/clear, an admin sign-in, SELLER_HOLD_CLEAR_WRITE):
-- holds and withdrawals that stand BEFORE it no longer stop the seller's OTHER brand keys. The brand key that was held or
-- withdrawn stays down for agents in EVERY market, for good: only a person's record serves it, market by market (owner,
-- 2026-12-01: "brand-wide"). A record of every brand ('*') stays down in its own market only, or no clear could free
-- anything. Another spelling that gives another key is another key and comes back. A hold or withdrawal AFTER the clear stops the whole seller
-- again, and replacing a person's record is a withdrawal too. Append only: a clear is never edited or deleted. cleared_at is the seller's clock under its lock, as
-- held_at and withdrawn_at are, so the three are ordered.
-- The table, its CHECKs and every trigger are made at the end of this file, in ONE statement.

-- The time of a seller's next hold, withdrawal, person's record or clear, asked under the seller's lock: the wall clock, and
-- always later than every record, hold, withdrawal and clear of the seller already there, so two of them are never at one
-- moment and a server clock that steps back (a failover) cannot put a new hold behind an old clear, or a withdrawal before
-- the decision it undoes. It ORDERS a seller's events and is never a life: an agent row's times and expiry are the wall clock
-- itself, or one time in the future would make a 24 hour row live until then. (At the last moments a timestamp can hold, one
-- microsecond is not added: a tie still stops.) VOLATILE: it must see what was
-- committed while the lock was waited for.
CREATE OR REPLACE FUNCTION public.seller_admission_clock(p_selling_domain pg_catalog.text) RETURNS pg_catalog.timestamptz
LANGUAGE plpgsql VOLATILE
SET search_path = pg_catalog, public, pg_temp SET standard_conforming_strings = on SET row_security = off AS $fn$
BEGIN
    RETURN (
    SELECT greatest(clock_timestamp(),
                    CASE WHEN l.latest < '294276-01-01 00:00:00+00' THEN l.latest + interval '1 microsecond' ELSE l.latest END)
    FROM (SELECT greatest(
        (SELECT max(greatest(a.held_at, a.withdrawn_at, a.created_at)) FROM public.seller_admissions a
         WHERE a.selling_domain = p_selling_domain),
        (SELECT max(c.cleared_at) FROM public.seller_admission_seller_clears c
         WHERE c.selling_domain = p_selling_domain)) AS latest) l
    );
END;
$fn$;

-- The records of a seller that block it now and that no clear has cleared, lowest id first ('{}' when there is none).
CREATE OR REPLACE FUNCTION public.seller_admission_standing_ids(p_selling_domain pg_catalog.text) RETURNS pg_catalog.int8[]
LANGUAGE plpgsql VOLATILE
SET search_path = pg_catalog, public, pg_temp SET standard_conforming_strings = on SET row_security = off AS $fn$
BEGIN
    RETURN (
    SELECT coalesce(array_agg(a.id ORDER BY a.id), '{}'::bigint[]) FROM public.seller_admissions a
    WHERE a.selling_domain = p_selling_domain
      AND public.seller_admission_blocked_at(a.tier, a.withdrawn_by, a.withdrawn_at, a.held_at) >= coalesce(
          (SELECT max(c.cleared_at) FROM public.seller_admission_seller_clears c
           WHERE c.selling_domain = p_selling_domain), '-infinity'::timestamptz)
    );
END;
$fn$;

CREATE OR REPLACE FUNCTION public.seller_admission_clears_guard() RETURNS pg_catalog.trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp SET standard_conforming_strings = on SET row_security = off AS $fn$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'a seller clear is never edited or deleted'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admission_clears_append_only';
    END IF;
    IF current_setting('pivota.seller_admission_actor', true) = 'agent' THEN
        RAISE EXCEPTION 'an agent writer never clears a seller'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admission_clears_person_only';
    END IF;
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'a seller is cleared at READ COMMITTED only: another level reads a snapshot older than the lock'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admission_clears_read_committed';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('seller_admission:' || NEW.selling_domain, 0));
    IF NEW.record_ids IS DISTINCT FROM public.seller_admission_standing_ids(NEW.selling_domain) THEN
        RAISE EXCEPTION 'a clear names exactly the records that stand now'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admission_clears_what_stands';
    END IF;
    NEW.cleared_at := public.seller_admission_clock(NEW.selling_domain);
    RETURN NEW;
END;
$fn$;

-- ── may an agent admit this seller now ─────────────────────────────────────────────────────────────────
-- Raises when it may not: a live exclusion, a withdrawn or held record of the same brand key in ANY market, or of every
-- brand ('*') in this one (no clear undoes either: a person decides it), or any record of the seller that stops it since its latest clear. One copy, for an agent row's insert and for its
-- move to `full`. Takes the seller's lock first; READ COMMITTED only, because any other level reads a snapshot taken
-- before the lock and would not see what was committed while it waited. VOLATILE for the same reason.
CREATE OR REPLACE FUNCTION public.seller_admission_refuse_agent(
    p_selling_domain pg_catalog.text, p_brand_key pg_catalog.text, p_market pg_catalog.text
) RETURNS pg_catalog.void
LANGUAGE plpgsql VOLATILE
SET search_path = pg_catalog, public, pg_temp SET standard_conforming_strings = on SET row_security = off AS $fn$
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'an agent row is written at READ COMMITTED only: another level reads a snapshot older than the lock'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_agent_read_committed';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('seller_admission:' || p_selling_domain, 0));
    IF public.seller_exclusion_for_row(p_selling_domain, p_brand_key, p_market, NULL) IS NOT NULL THEN
        RAISE EXCEPTION 'an agent may not admit a seller a live exclusion covers (ADR-033 S4)'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_agent_while_excluded';
    END IF;
    IF EXISTS (
        SELECT 1 FROM public.seller_admissions a
        WHERE a.selling_domain = p_selling_domain
          AND (a.brand_key = p_brand_key OR (a.brand_key = '*' AND a.market IN (p_market, '*')))
          AND public.seller_admission_blocked_at(a.tier, a.withdrawn_by, a.withdrawn_at, a.held_at) IS NOT NULL
    ) OR cardinality(public.seller_admission_standing_ids(p_selling_domain)) > 0 THEN
        RAISE EXCEPTION 'an agent may not admit a seller whose admission was withdrawn or is held (ADR-033 Amendment 2)'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_agent_after_withdrawn_or_held';
    END IF;
END;
$fn$;

-- ── the triggers ───────────────────────────────────────────────────────────────────────────────────────
-- BEFORE UPDATE.
CREATE OR REPLACE FUNCTION public.seller_admissions_guard_update() RETURNS pg_catalog.trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp SET standard_conforming_strings = on SET row_security = off AS $fn$
BEGIN
    IF NEW.origin IS DISTINCT FROM OLD.origin THEN
        RAISE EXCEPTION 'seller_admissions.origin never changes (ADR-033 Amendment 1)'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_origin_immutable';
    END IF;
    IF NEW.id IS DISTINCT FROM OLD.id THEN
        RAISE EXCEPTION 'a seller admission''s id never changes: a clear names the records it cleared by it'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_id_kept';
    END IF;
    IF OLD.held_at IS NOT NULL AND (NEW.held_at IS DISTINCT FROM OLD.held_at
            OR NEW.held_by IS DISTINCT FROM OLD.held_by OR NEW.held_reason IS DISTINCT FROM OLD.held_reason) THEN
        RAISE EXCEPTION 'a held seller admission is never released: withdraw it and write a new person row'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_hold_kept';
    END IF;
    IF OLD.held_at IS NULL AND NEW.held_at IS NOT NULL AND NEW.withdrawn_at IS NOT NULL THEN
        RAISE EXCEPTION 'a withdrawn seller admission cannot be held (it would stop nothing): withdraw a live record, or write a new held one'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_no_hold_once_withdrawn';
    END IF;
    IF OLD.withdrawn_at IS NOT NULL AND (NEW.withdrawn_at IS DISTINCT FROM OLD.withdrawn_at
            OR NEW.withdrawn_by IS DISTINCT FROM OLD.withdrawn_by
            OR NEW.withdraw_reason IS DISTINCT FROM OLD.withdraw_reason
            OR NEW.withdraw_owner_go_ref IS DISTINCT FROM OLD.withdraw_owner_go_ref
            OR NEW.selling_domain IS DISTINCT FROM OLD.selling_domain OR NEW.brand_key IS DISTINCT FROM OLD.brand_key
            OR NEW.market IS DISTINCT FROM OLD.market OR NEW.tier IS DISTINCT FROM OLD.tier
            OR NEW.covered_merchant_ids IS DISTINCT FROM OLD.covered_merchant_ids) THEN
        RAISE EXCEPTION 'a withdrawal is final: write a new record instead'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_withdrawal_final';
    END IF;
    IF NEW.withdrawn_at IS NULL AND (
            (NEW.withdrawn_by IS NOT NULL AND NEW.withdrawn_by IS DISTINCT FROM OLD.withdrawn_by)
            OR (NEW.withdraw_reason IS NOT NULL AND NEW.withdraw_reason IS DISTINCT FROM OLD.withdraw_reason)
            OR (NEW.withdraw_owner_go_ref IS NOT NULL AND NEW.withdraw_owner_go_ref IS DISTINCT FROM OLD.withdraw_owner_go_ref)) THEN
        RAISE EXCEPTION 'a withdrawal''s words are written with its time or not at all'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_withdrawal_whole';
    END IF;
    -- A record that is held or withdrawn, or becomes so in this update, is the stop of the seller it names: moved to another
    -- key, or turned into an exclusion (whose withdrawal is a lift), it would stop nothing.
    IF (OLD.held_at IS NOT NULL OR NEW.held_at IS NOT NULL OR NEW.withdrawn_at IS NOT NULL)
            AND (NEW.selling_domain IS DISTINCT FROM OLD.selling_domain OR NEW.brand_key IS DISTINCT FROM OLD.brand_key
                 OR NEW.market IS DISTINCT FROM OLD.market OR NEW.tier IS DISTINCT FROM OLD.tier
                 OR NEW.covered_merchant_ids IS DISTINCT FROM OLD.covered_merchant_ids) THEN
        RAISE EXCEPTION 'a held or withdrawn seller admission keeps its key and tier: write a new record instead'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_stopped_key_kept';
    END IF;
    IF OLD.origin = 'person' AND NEW.selling_domain IS DISTINCT FROM OLD.selling_domain THEN  -- an agent row's: below
        RAISE EXCEPTION 'a seller admission never moves to another seller: write a new record instead'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_domain_kept';
    END IF;
    IF NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'a seller admission''s creation time never changes: the order of a seller''s records rests on it'
            USING ERRCODE = 'check_violation', CONSTRAINT = CASE WHEN OLD.origin = 'person'
                THEN 'seller_admissions_created_at_kept' ELSE 'seller_admissions_agent_row_fixed' END;
    END IF;
    IF OLD.held_at IS NULL AND NEW.held_at IS NOT NULL AND NEW.tier = 'excluded' THEN
        RAISE EXCEPTION 'an exclusion is never held: it already stops the seller, and lifting it would lift the hold'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_no_hold_on_excluded';
    END IF;
    IF OLD.origin = 'person' AND current_setting('pivota.seller_admission_actor', true) = 'agent' THEN
        RAISE EXCEPTION 'an agent writer never updates a person''s seller admission'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_agent_never_updates_person';
    END IF;
    IF OLD.origin = 'person' AND (NEW.tier IS DISTINCT FROM OLD.tier OR NEW.market IS DISTINCT FROM OLD.market
            OR NEW.covered_merchant_ids IS DISTINCT FROM OLD.covered_merchant_ids OR NEW.brand_key IS DISTINCT FROM OLD.brand_key) THEN
        RAISE EXCEPTION 'a person''s seller admission keeps its key, tier and merchant ids: withdraw it and write a new one'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_live_record_kept';
    END IF;
    IF OLD.origin <> 'person' THEN
        IF NEW.decided_at IS DISTINCT FROM OLD.decided_at OR NEW.created_at IS DISTINCT FROM OLD.created_at
                OR NEW.decision_token_sha256 IS DISTINCT FROM OLD.decision_token_sha256
                OR NEW.selling_domain IS DISTINCT FROM OLD.selling_domain OR NEW.brand_key IS DISTINCT FROM OLD.brand_key
                OR NEW.market IS DISTINCT FROM OLD.market OR NEW.tier IS DISTINCT FROM OLD.tier THEN
            RAISE EXCEPTION 'an agent row''s key, tier, decision time, creation time and token never change'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_agent_row_fixed';
        END IF;
        IF NEW.checks_stage IS DISTINCT FROM OLD.checks_stage OR NEW.expires_at IS DISTINCT FROM OLD.expires_at THEN
            -- IS NOT DISTINCT FROM, not '=': an unset setting reads as NULL, and NOT (... AND NULL) is NULL, which
            -- IF reads as false: the refusal must not depend on the mark being set to something else.
            IF NOT (OLD.checks_stage IS NOT DISTINCT FROM 'live' AND NEW.checks_stage IS NOT DISTINCT FROM 'full'
                    AND current_setting('pivota.seller_admission_stage_write', true) IS NOT DISTINCT FROM 'full') THEN
                RAISE EXCEPTION 'an agent row''s stage and expiry move only from live to full, in the full checks'
                    USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_agent_stage_once';
            END IF;
            IF OLD.decided_at > clock_timestamp() + interval '5 minutes' THEN
                RAISE EXCEPTION 'an agent row decided ahead of the server''s clock gets no longer life: it lapses'
                    USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_agent_decided_ahead';
            END IF;
            IF OLD.expires_at <= clock_timestamp() THEN
                RAISE EXCEPTION 'an expired agent row gets no longer life: it lapses'
                    USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_agent_expired_stays';
            END IF;
            -- The longer life is given only while the seller is not stopped, as the admission itself was.
            PERFORM public.seller_admission_refuse_agent(NEW.selling_domain, NEW.brand_key, NEW.market);
        END IF;
        IF NEW.withdrawn_by = 'agent:expired' AND OLD.withdrawn_at IS NULL AND NEW.withdrawn_at IS NOT NULL
                AND (OLD.held_at IS NOT NULL OR (OLD.expires_at > clock_timestamp()
                     AND OLD.decided_at <= clock_timestamp() + interval '5 minutes')) THEN
            RAISE EXCEPTION 'only an expired, unheld agent row lapses'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_lapse_only_expired';
        END IF;
    ELSIF NEW.withdrawn_by = 'agent:expired' AND OLD.withdrawn_at IS NULL AND NEW.withdrawn_at IS NOT NULL THEN
        RAISE EXCEPTION 'only an expired, unheld agent row lapses'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_lapse_only_expired';
    END IF;
    IF (OLD.withdrawn_at IS NULL AND NEW.withdrawn_at IS NOT NULL) OR (OLD.held_at IS NULL AND NEW.held_at IS NOT NULL) THEN
        IF current_setting('transaction_isolation') <> 'read committed' THEN
            RAISE EXCEPTION 'a seller admission is held or withdrawn at READ COMMITTED only: another level reads a snapshot older than the lock'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_stop_read_committed';
        END IF;
        PERFORM pg_advisory_xact_lock(hashtextextended('seller_admission:' || NEW.selling_domain, 0));
        -- The wall clock under the lock, not the transaction's start: an agent row committed before this withdrawal
        -- took the lock must read as decided before it.
        IF OLD.withdrawn_at IS NULL AND NEW.withdrawn_at IS NOT NULL THEN
            NEW.withdrawn_at := public.seller_admission_clock(NEW.selling_domain);
        END IF;
        IF OLD.held_at IS NULL AND NEW.held_at IS NOT NULL THEN
            NEW.held_at := public.seller_admission_clock(NEW.selling_domain);
        END IF;
    END IF;
    RETURN NEW;
END;
$fn$;


-- BEFORE INSERT.
CREATE OR REPLACE FUNCTION public.seller_admissions_guard_insert() RETURNS pg_catalog.trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp SET standard_conforming_strings = on SET row_security = off AS $fn$
DECLARE
    v_now timestamptz;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('seller_admission:' || NEW.selling_domain, 0));
    v_now := public.seller_admission_clock(NEW.selling_domain);
    IF (NEW.held_at IS NOT NULL OR NEW.withdrawn_at IS NOT NULL)
            AND current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'a seller admission is held or withdrawn at READ COMMITTED only: another level reads a snapshot older than the lock'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_stop_read_committed';
    END IF;
    IF NEW.held_at IS NOT NULL AND NEW.tier = 'excluded' THEN
        RAISE EXCEPTION 'an exclusion is never held: it already stops the seller, and lifting it would lift the hold'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_no_hold_on_excluded';
    END IF;
    IF NEW.withdrawn_at IS NULL
            AND coalesce(NEW.withdrawn_by, NEW.withdraw_reason, NEW.withdraw_owner_go_ref) IS NOT NULL THEN
        RAISE EXCEPTION 'a withdrawal''s words are written with its time or not at all'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_withdrawal_whole';
    END IF;
    IF NEW.withdrawn_at IS NOT NULL AND NEW.withdrawn_by = 'agent:expired' THEN
        RAISE EXCEPTION 'only an expired, unheld agent row lapses'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_lapse_only_expired';
    END IF;
    IF NEW.held_at IS NOT NULL AND NEW.withdrawn_at IS NOT NULL THEN
        RAISE EXCEPTION 'a seller admission is written held or withdrawn, not both'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_no_hold_once_withdrawn';
    END IF;
    IF NEW.withdrawn_at IS NOT NULL THEN
        NEW.withdrawn_at := v_now;
    END IF;
    IF NEW.held_at IS NOT NULL THEN
        NEW.held_at := v_now;
    END IF;
    -- A person row's creation time, and its decision time when left to the database (NULL, or the transaction's start), is
    -- the seller's clock under the lock: a person who resolves a hold in ONE transaction (withdraw the
    -- held row, then write a person row) writes a row decided after that withdrawal, not before it.
    NEW.created_at := v_now;
    IF NEW.decided_at IS NULL OR NEW.decided_at = CURRENT_TIMESTAMP THEN
        NEW.decided_at := v_now;
    END IF;
    IF NEW.origin = 'person' AND current_setting('pivota.seller_admission_actor', true) = 'agent' THEN
        RAISE EXCEPTION 'an agent writer never writes a person''s seller admission'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_agent_never_writes_person';
    END IF;
    IF NEW.origin <> 'person' THEN
        IF NEW.checks_stage IS DISTINCT FROM 'live' THEN
            RAISE EXCEPTION 'an agent row is inserted at checks_stage live only'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'seller_admissions_agent_inserted_live';
        END IF;
        -- The wall clock itself, never the seller's ordering clock, which may be ahead of it: these are a life. The expiry
        -- keeps the TTL the writer asked for (relative to its transaction's start), counted in UTC: in the session's zone
        -- "1 day" is 23 or 25 hours across a clock change.
        v_now := clock_timestamp();
        IF NOT isfinite(NEW.expires_at) THEN
            RAISE EXCEPTION 'an agent row''s expiry is a moment'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'ck_seller_admissions_origin_agent_expiry';
        END IF;
        NEW.expires_at := (v_now AT TIME ZONE 'UTC' + (NEW.expires_at AT TIME ZONE 'UTC' - CURRENT_TIMESTAMP AT TIME ZONE 'UTC'))
            AT TIME ZONE 'UTC';
        NEW.decided_at := v_now;
        NEW.created_at := v_now;
        PERFORM public.seller_admission_refuse_agent(NEW.selling_domain, NEW.brand_key, NEW.market);
    END IF;
    RETURN NEW;
END;
$fn$;


-- ── seller_may_show_detail / seller_may_show ─────────────────────────────────────────────────────────────
-- May a stored admission let this seller be shown for this brand in this market? One row: (show, tier, reason),
-- and in the detail the deciding record's id and origin (NULL when no record decided). The arguments are read as
-- 303's lookup reads them: the domain and the brand through the key functions (both give a key back unchanged), the
-- market trimmed and upper-cased, NULL read as the wildcard, the merchant id trimmed (and handed to 303's lookup
-- trimmed). A seller with no registrable domain is looked up by its merchant id among the ids a record covers (S6).
--
-- In this order, the first that applies decides:
--   1 excluded        seller_exclusion_for_row (303) finds a live exclusion          (false, 'excluded', 'excluded')
--   2 no seller key   no registrable domain and no merchant id                      (false, 'unverified', 'no_seller_key')
--   3 no brand key    the brand has no key (S1: nothing is read for it)             (false, 'unverified', 'empty_brand_key')
--   4 bad market      not two capitals and not the wildcard                         (false, 'unverified', 'invalid_market')
--   5 held            a live record covering the key is held for a person           (false, its tier, 'held')
--   6 served          a live, unexpired, unheld record covering the key has a served tier, and, when a covering
--                     record was withdrawn in a way that stays down, it is a PERSON's and was decided, and written, AFTER the latest such withdrawal
--                     (only a served-tier decision undoes a withdrawal; a later non-served row does not, and an
--                     older served row does not). Looked up by merchant id, a withdrawal of ANOTHER selling domain is
--                     undone by no record: their times are not ordered. It only ever loses shows, and for good: two
--                     sellers both withdrawn and written again (and cleared); a wrong merchant id corrected (ids are
--                     frozen, so the wrong record is withdrawn and a right one written, and the withdrawn one blocks it);
--                     a withdrawn record of any tier of another domain, unverified included. No lookup by merchant id is
--                     wired yet; a person's recorded clear of such a block is its own change, before one is                                     (true,  its tier, 'served_tier')
--   7 withdrawn       such a withdrawal exists and no served record decided after it covers the key
--                                                                                     (false, the withdrawn record's tier, 'withdrawn')
--   8 whole seller    a record of another brand or market of the same domain is held, or withdrawn in a way that
--                     stays down, later than the seller's latest clear (seller_admission_seller_clears), or, cleared or
--                     not, is of this same brand key in another market: no agent may admit the seller, and an AGENT's served row (6) does not count while it
--                     stands. A PERSON's served row still does: a person lifts it brand by brand
--                                                                                     (false, that record's tier, 'held' or 'withdrawn')
--   9 otherwise                                                                       (false, 'unverified', 'no_served_tier')
-- "Covering": the same seller (domain, else merchant id), the brand key or the wildcard, the market or the
-- wildcard. Several records: the lowest id, so the answer never depends on a plan. The S5 marketplace rule is
-- not here: S5 keeps an established marketplace seller served from stored rows, and only the live lane refuses a
-- marketplace host whatever its tier (Amendment 2 item 1), so the live lane's writer applies it.
CREATE OR REPLACE FUNCTION public.seller_may_show_detail(
    p_selling_domain pg_catalog.text, p_brand_key pg_catalog.text, p_market pg_catalog.text, p_merchant_id pg_catalog.text
) RETURNS TABLE (show pg_catalog.bool, tier pg_catalog.text, reason pg_catalog.text, record_id pg_catalog.int8, origin pg_catalog.text)
LANGUAGE plpgsql STABLE PARALLEL SAFE
SET search_path = pg_catalog, public, pg_temp SET standard_conforming_strings = on SET row_security = off AS $fn$
DECLARE
    v_domain text := public.seller_registrable_domain(p_selling_domain);
    v_brand text := public.seller_brand_key(p_brand_key);
    v_market text := coalesce(upper(btrim(p_market)), '*');
    v_merchant text := nullif(btrim(p_merchant_id), '');
    v_id bigint;
    v_tier text;
    v_origin text;
    v_wid bigint;
    v_wtier text;
    v_worigin text;
    v_withdrawn timestamptz;
    v_block_id bigint;
    v_block_tier text;
    v_block_reason text;
    v_block_origin text;
BEGIN
    v_id := public.seller_exclusion_for_row(p_selling_domain, p_brand_key, p_market, v_merchant);
    IF v_id IS NOT NULL THEN
        RETURN QUERY SELECT false, 'excluded'::text, 'excluded'::text, v_id, 'person'::text;
        RETURN;
    END IF;
    IF v_domain IS NULL AND v_merchant IS NULL THEN
        RETURN QUERY SELECT false, 'unverified'::text, 'no_seller_key'::text, NULL::bigint, NULL::text;
        RETURN;
    END IF;
    IF v_brand IS NULL THEN
        RETURN QUERY SELECT false, 'unverified'::text, 'empty_brand_key'::text, NULL::bigint, NULL::text;
        RETURN;
    END IF;
    IF v_market <> '*' AND v_market !~ '^[A-Z]{2}$' THEN
        RETURN QUERY SELECT false, 'unverified'::text, 'invalid_market'::text, NULL::bigint, NULL::text;
        RETURN;
    END IF;

    SELECT a.id, a.tier, a.origin INTO v_id, v_tier, v_origin
    FROM public.seller_admissions a
    WHERE a.withdrawn_at IS NULL AND a.held_at IS NOT NULL
      AND CASE WHEN v_domain IS NOT NULL THEN a.selling_domain = v_domain
               ELSE v_merchant = ANY (a.covered_merchant_ids) END
      AND a.brand_key IN (v_brand, '*') AND a.market IN (v_market, '*')
    ORDER BY a.id LIMIT 1;
    IF FOUND THEN
        RETURN QUERY SELECT false, v_tier, 'held'::text, v_id, v_origin;
        RETURN;
    END IF;

    -- The latest covering withdrawal that stays down: after it, only a served-tier record decided LATER may serve.
    SELECT a.id, a.tier, a.origin, a.withdrawn_at INTO v_wid, v_wtier, v_worigin, v_withdrawn
    FROM public.seller_admissions a
    WHERE a.withdrawn_at IS NOT NULL AND public.seller_admission_withdrawal_stays_down(a.tier, a.withdrawn_by)
      AND CASE WHEN v_domain IS NOT NULL THEN a.selling_domain = v_domain
               ELSE v_merchant = ANY (a.covered_merchant_ids) END
      AND a.brand_key IN (v_brand, '*') AND a.market IN (v_market, '*')
    ORDER BY a.withdrawn_at DESC, a.id DESC LIMIT 1;

    -- The whole seller: a hold or a withdrawal that stays down, of any brand and market of this domain, held first.
    SELECT a.id, a.tier, CASE WHEN a.withdrawn_at IS NULL THEN 'held' ELSE 'withdrawn' END, a.origin
    INTO v_block_id, v_block_tier, v_block_reason, v_block_origin
    FROM public.seller_admissions a
    WHERE a.selling_domain = v_domain
      AND (public.seller_admission_blocked_at(a.tier, a.withdrawn_by, a.withdrawn_at, a.held_at) >= coalesce(
              (SELECT max(c.cleared_at) FROM public.seller_admission_seller_clears c WHERE c.selling_domain = v_domain),
              '-infinity'::timestamptz)
           -- The same brand stays down in every market, cleared or not.
           OR (a.brand_key = v_brand AND public.seller_admission_blocked_at(
                   a.tier, a.withdrawn_by, a.withdrawn_at, a.held_at) IS NOT NULL))
    ORDER BY a.withdrawn_at IS NOT NULL, a.id LIMIT 1;

    SELECT a.id, a.tier, a.origin INTO v_id, v_tier, v_origin
    FROM public.seller_admissions a
    WHERE a.withdrawn_at IS NULL AND a.held_at IS NULL
      AND (a.origin = 'person' OR (v_block_id IS NULL AND v_withdrawn IS NULL
           -- Decided ahead of the server's clock: its life is not real. The statement's time (this function is STABLE).
           AND a.decided_at <= statement_timestamp() + interval '5 minutes'))
      AND a.tier IN ('brand_own', 'authorised', 'verified_retailer', 'established')
      AND (a.expires_at IS NULL OR a.expires_at > statement_timestamp())
      AND (v_withdrawn IS NULL OR least(a.decided_at, a.created_at) > v_withdrawn)
      -- By merchant id, records of several sellers answer, and two sellers' clocks are not ordered: another seller's
      -- covering withdrawal that stays down is never undone by this record, whatever the times.
      AND (v_domain IS NOT NULL OR NOT EXISTS (
          SELECT 1 FROM public.seller_admissions w
          WHERE w.withdrawn_at IS NOT NULL AND public.seller_admission_withdrawal_stays_down(w.tier, w.withdrawn_by)
            AND w.selling_domain <> a.selling_domain AND v_merchant = ANY (w.covered_merchant_ids)
            AND w.brand_key IN (v_brand, '*') AND w.market IN (v_market, '*')))
      AND CASE WHEN v_domain IS NOT NULL THEN a.selling_domain = v_domain
               ELSE v_merchant = ANY (a.covered_merchant_ids) END
      AND a.brand_key IN (v_brand, '*') AND a.market IN (v_market, '*')
    ORDER BY a.id LIMIT 1;
    IF FOUND THEN
        RETURN QUERY SELECT true, v_tier, 'served_tier'::text, v_id, v_origin;
        RETURN;
    END IF;
    IF v_withdrawn IS NOT NULL THEN
        RETURN QUERY SELECT false, v_wtier, 'withdrawn'::text, v_wid, v_worigin;
        RETURN;
    END IF;
    IF v_block_id IS NOT NULL THEN
        RETURN QUERY SELECT false, v_block_tier, v_block_reason, v_block_id, v_block_origin;
        RETURN;
    END IF;

    RETURN QUERY SELECT false, 'unverified'::text, 'no_served_tier'::text, NULL::bigint, NULL::text;
END;
$fn$;

CREATE OR REPLACE FUNCTION public.seller_may_show(
    p_selling_domain pg_catalog.text, p_brand_key pg_catalog.text, p_market pg_catalog.text, p_merchant_id pg_catalog.text
) RETURNS TABLE (show pg_catalog.bool, tier pg_catalog.text, reason pg_catalog.text)
LANGUAGE sql STABLE PARALLEL SAFE
SET search_path = pg_catalog, public, pg_temp SET standard_conforming_strings = on SET row_security = off AS $fn$
    SELECT d.show, d.tier, d.reason FROM public.seller_may_show_detail(p_selling_domain, p_brand_key, p_market, p_merchant_id) d
$fn$;

-- ── the columns, the CHECKs, the indexes, the clears' table and every trigger, in one statement ─────────────
-- All of it is there or none of it is, under the runner, a gated one-off and plain psql -f without -1 or ON_ERROR_STOP
-- alike: a caller that goes on past a refusal has nothing of 304's but functions, and the writer's attestation asks for the
-- triggers. What was there already under a name of ours is compared with what is made here and refused when it is another:
-- the clears' table (kind, persistence, row security, rules, parents and children, owner, columns with their types, defaults
-- and collation, key, constraints, indexes, triggers), 304's six columns and the two indexes. Its CHECKs are dropped and made
-- again, not compared: they print with other parentheses after a restore.
-- NOT compared: replica identity, the sequence's settings, policies (they do nothing without row security), grants,
-- storage, statistics and comments; and of seller_admissions itself, which is 303's: its other triggers, rules, row
-- security and persistence (the attestation asks for row security and for no child table).
-- KNOWN LIMITS. The down file decides what is 304's by a trigger's function or the origin CHECK's name: a hand-made object
-- with those names can make it drop a look-alike (it still refuses while rows are there), and a half state leaves the six
-- columns, so that 303's down file then refuses. Over an earlier draft of 304, a function lost on the way keeps the draft's
-- body, and the attestation (names and pins) passes. A lapsed agent row can still be moved to `full`: a record only, it never
-- serves.
DO $clears$
DECLARE
    session_path CONSTANT pg_catalog.text := pg_catalog.current_setting('search_path');
    session_timeout CONSTANT pg_catalog.text := pg_catalog.current_setting('lock_timeout');
    session_quoting CONSTANT pg_catalog.text := pg_catalog.current_setting('quote_all_identifiers');
    was_there pg_catalog.bool;
    key_index CONSTANT pg_catalog.text := 'CREATE INDEX ix_seller_admissions_key ON public.seller_admissions USING btree (selling_domain, brand_key, market)';
    clears_index CONSTANT pg_catalog.text := 'CREATE INDEX ix_seller_admission_clears_domain ON public.seller_admission_seller_clears USING btree (selling_domain, cleared_at)';
BEGIN
    PERFORM pg_catalog.set_config('search_path', 'pg_catalog, public, pg_temp', true);
    PERFORM pg_catalog.set_config('lock_timeout', '5s', true);
    PERFORM pg_catalog.set_config('quote_all_identifiers', 'off', true);  -- the types below are read as printed
    PERFORM pg_advisory_xact_lock(304, 1);  -- two first runs at once
    was_there := to_regclass('public.seller_admission_seller_clears') IS NOT NULL;  -- what is there now, at any isolation
    IF was_there AND NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_class c
        WHERE c.oid = to_regclass('public.seller_admission_seller_clears') AND c.relkind = 'r' AND c.relpersistence = 'p'
          AND NOT c.relrowsecurity AND NOT c.relforcerowsecurity AND NOT c.relispartition
          AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_rewrite w WHERE w.ev_class = c.oid)
          AND c.relowner IN ((SELECT o.oid FROM pg_catalog.pg_roles o WHERE o.rolname = current_user),
                             (SELECT a.relowner FROM pg_catalog.pg_class a WHERE a.oid = to_regclass('public.seller_admissions')))
          AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute a  -- 100: the default collation, the same oid in every release
                          WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped AND a.attcollation NOT IN (0, 100))
          AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_inherits h WHERE c.oid IN (h.inhrelid, h.inhparent))
          AND (SELECT string_agg(concat_ws(' ', a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull::text,
                                           coalesce(pg_get_expr(d.adbin, d.adrelid), '-'), a.attidentity::text,
                                           a.attgenerated::text), ', ' ORDER BY a.attnum)
               FROM pg_catalog.pg_attribute a
               LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
               WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped)
            = 'id bigint true nextval(''seller_admission_seller_clears_id_seq''::regclass)  , selling_domain text true -  , cleared_by text true -  , cleared_by_email text true -  , reason text true -  , owner_go_ref text true -  , record_ids bigint[] true -  , cleared_at timestamp with time zone true CURRENT_TIMESTAMP  '
          AND EXISTS (SELECT 1 FROM pg_catalog.pg_constraint k WHERE k.conrelid = c.oid AND k.contype = 'p'
                      AND k.conname = 'seller_admission_seller_clears_pkey' AND k.conkey = ARRAY[1::int2]
                      AND NOT k.condeferrable)
          AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_index i WHERE i.indrelid = c.oid
                          AND (NOT i.indisvalid OR i.indnatts <> i.indnkeyatts OR NOT (i.indisprimary
                               OR pg_get_indexdef(i.indexrelid) = clears_index)))
          AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_constraint k WHERE k.conrelid = c.oid AND k.contype NOT IN ('p', 'n')
                          AND NOT (k.contype = 'c' AND k.conname IN (
                              'ck_seller_admission_clears_by', 'ck_seller_admission_clears_email',
                              'ck_seller_admission_clears_reason', 'ck_seller_admission_clears_go',
                              'ck_seller_admission_clears_records', 'ck_seller_admission_clears_domain')))
          AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t WHERE t.tgrelid = c.oid AND NOT t.tgisinternal
                          AND t.tgname NOT IN ('seller_admission_clears_guard_row', 'seller_admission_clears_guard_truncate'))
    ) THEN
        RAISE EXCEPTION 'migration 304: a table public.seller_admission_seller_clears that is not this one is already there';
    END IF;

    ALTER TABLE public.seller_admissions ADD COLUMN IF NOT EXISTS origin pg_catalog.text NOT NULL DEFAULT 'person';
    ALTER TABLE public.seller_admissions ALTER COLUMN origin DROP DEFAULT;
    ALTER TABLE public.seller_admissions ADD COLUMN IF NOT EXISTS checks_stage pg_catalog.text;
    ALTER TABLE public.seller_admissions ADD COLUMN IF NOT EXISTS held_at pg_catalog.timestamptz;
    ALTER TABLE public.seller_admissions ADD COLUMN IF NOT EXISTS held_by pg_catalog.text;
    ALTER TABLE public.seller_admissions ADD COLUMN IF NOT EXISTS held_reason pg_catalog.text;
    ALTER TABLE public.seller_admissions ADD COLUMN IF NOT EXISTS decision_token_sha256 pg_catalog.text;
    IF (SELECT string_agg(concat_ws(' ', a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull::text,
                                    coalesce(pg_get_expr(d.adbin, d.adrelid), '-'), a.attidentity::text, a.attgenerated::text,
                                    a.attcollation::pg_catalog.text), ', ' ORDER BY a.attname)
        FROM pg_catalog.pg_attribute a
        LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        WHERE a.attrelid = to_regclass('public.seller_admissions') AND a.attnum > 0 AND NOT a.attisdropped
          AND a.attname IN ('origin', 'checks_stage', 'held_at', 'held_by', 'held_reason', 'decision_token_sha256'))
        IS DISTINCT FROM 'checks_stage text false -   100, decision_token_sha256 text false -   100, held_at timestamp with time zone false -   0, held_by text false -   100, held_reason text false -   100, origin text true -   100' THEN
        RAISE EXCEPTION 'migration 304: a column of seller_admissions that is not this one is already there';
    END IF;
    -- A child table's rows are read by every question of the parent and pass none of 304's triggers.
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_inherits h WHERE h.inhparent = to_regclass('public.seller_admissions')) THEN
        RAISE EXCEPTION 'migration 304: a table inherits seller_admissions; its rows would pass none of these triggers';
    END IF;

    -- Dropped and added again, so a second apply is a no-op (PG15 has no ADD CONSTRAINT IF NOT EXISTS).
    ALTER TABLE public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin;
    ALTER TABLE public.seller_admissions ADD CONSTRAINT ck_seller_admissions_origin
        CHECK (origin IN ('person', 'lane_request', 'coverage_gap_check'));

    ALTER TABLE public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_tier;
    ALTER TABLE public.seller_admissions ADD CONSTRAINT ck_seller_admissions_origin_agent_tier
        CHECK (origin = 'person' OR tier = 'verified_retailer');

    ALTER TABLE public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_one_brand;
    ALTER TABLE public.seller_admissions ADD CONSTRAINT ck_seller_admissions_origin_agent_one_brand
        CHECK (origin = 'person' OR brand_key <> '*');

    ALTER TABLE public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_one_market;
    ALTER TABLE public.seller_admissions ADD CONSTRAINT ck_seller_admissions_origin_agent_one_market
        CHECK (origin = 'person' OR market ~ '^[A-Z]{2}$');

    ALTER TABLE public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_no_person;
    ALTER TABLE public.seller_admissions ADD CONSTRAINT ck_seller_admissions_origin_agent_no_person
        CHECK (origin = 'person' OR (owner_go_ref IS NULL AND reviewer IS NULL));

    ALTER TABLE public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_no_merchant_ids;
    ALTER TABLE public.seller_admissions ADD CONSTRAINT ck_seller_admissions_origin_agent_no_merchant_ids
        CHECK (origin = 'person' OR covered_merchant_ids = '{}');

    ALTER TABLE public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_decided;
    ALTER TABLE public.seller_admissions ADD CONSTRAINT ck_seller_admissions_origin_agent_decided
        CHECK (origin = 'person' OR decided_at IS NOT NULL);

    ALTER TABLE public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_decided_at_creation;
    ALTER TABLE public.seller_admissions ADD CONSTRAINT ck_seller_admissions_origin_agent_decided_at_creation
        CHECK (origin = 'person' OR decided_at <= created_at + interval '1 minute');

    -- AGENT_ADMISSION_MAX_TTL: interval '720 hours' (30 days), in HOURS: a timestamptz plus '30 days' is calendar days in
    -- the session's time zone, which across a spring-forward is 719 hours and would refuse the writer's 2592000 seconds.
    ALTER TABLE public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_expiry;
    ALTER TABLE public.seller_admissions ADD CONSTRAINT ck_seller_admissions_origin_agent_expiry
        CHECK (origin = 'person' OR (
            expires_at IS NOT NULL AND expires_at > decided_at AND expires_at <= decided_at + interval '720 hours'));

    -- LIVE_STAGE_TTL: interval '24 hours' (hours, not '1 day', for the same reason).
    ALTER TABLE public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_live_expiry;
    ALTER TABLE public.seller_admissions ADD CONSTRAINT ck_seller_admissions_origin_agent_live_expiry
        CHECK (origin = 'person' OR checks_stage IS DISTINCT FROM 'live'
            OR expires_at <= decided_at + interval '24 hours');

    ALTER TABLE public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_checks_stage;
    ALTER TABLE public.seller_admissions ADD CONSTRAINT ck_seller_admissions_origin_checks_stage
        CHECK ((origin = 'person' AND checks_stage IS NULL)
            OR (origin <> 'person' AND checks_stage IS NOT NULL AND checks_stage IN ('live', 'full')));

    ALTER TABLE public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_decision_token;
    ALTER TABLE public.seller_admissions ADD CONSTRAINT ck_seller_admissions_origin_decision_token
        CHECK (decision_token_sha256 IS NULL
            OR (origin <> 'person' AND decision_token_sha256 ~ '^[0-9a-f]{64}$'));

    ALTER TABLE public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_evidence;
    ALTER TABLE public.seller_admissions ADD CONSTRAINT ck_seller_admissions_origin_agent_evidence
        CHECK (origin = 'person' OR public.seller_admission_agent_evidence_ok(evidence)) NOT VALID;
    -- NOT VALID because it calls a function: every write is still checked, and a restore loads the rows first and adds it
    -- after, so one row a later function change would refuse never costs the whole table.

    ALTER TABLE public.seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_held_complete;
    ALTER TABLE public.seller_admissions ADD CONSTRAINT ck_seller_admissions_held_complete
        CHECK ((held_at IS NULL AND held_by IS NULL AND held_reason IS NULL)
            OR (held_at IS NOT NULL AND held_by IS NOT NULL AND held_reason IS NOT NULL));

    -- The key lookups below: every row of one selling domain, live or not.
    CREATE INDEX IF NOT EXISTS ix_seller_admissions_key
        ON public.seller_admissions (selling_domain, brand_key, market);

    CREATE TABLE IF NOT EXISTS public.seller_admission_seller_clears (
        id BIGSERIAL PRIMARY KEY,
        selling_domain TEXT NOT NULL,
        -- WHO: the sign-in token's subject (and the email it carries, for a reader).
        cleared_by TEXT NOT NULL,
        cleared_by_email TEXT NOT NULL,
        reason TEXT NOT NULL,
        -- WHOSE GO: a message a person can look up, an https link to it or its UTC minute and where it is.
        owner_go_ref TEXT NOT NULL,
        -- WHAT: the ids of every record that stood when it was cleared, in order. The trigger refuses any other list, so
        -- a person clears the holds they read and never one that arrived since.
        record_ids BIGINT[] NOT NULL,
        cleared_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    ALTER TABLE public.seller_admission_seller_clears
        DROP CONSTRAINT IF EXISTS ck_seller_admission_clears_by,
        DROP CONSTRAINT IF EXISTS ck_seller_admission_clears_email,
        DROP CONSTRAINT IF EXISTS ck_seller_admission_clears_reason,
        DROP CONSTRAINT IF EXISTS ck_seller_admission_clears_go,
        DROP CONSTRAINT IF EXISTS ck_seller_admission_clears_records,
        DROP CONSTRAINT IF EXISTS ck_seller_admission_clears_domain;
    ALTER TABLE public.seller_admission_seller_clears
        ADD CONSTRAINT ck_seller_admission_clears_by CHECK (cleared_by ~ '^[!-~]{1,200}$'),
        ADD CONSTRAINT ck_seller_admission_clears_email CHECK (cleared_by_email ~ '^[!-~]+@[!-~]+$'),
        ADD CONSTRAINT ck_seller_admission_clears_reason CHECK (length(btrim(reason)) BETWEEN 20 AND 2000),
        -- Printable ASCII only: what is a space or a control character otherwise depends on the server's locale.
        ADD CONSTRAINT ck_seller_admission_clears_go CHECK (
            length(owner_go_ref) BETWEEN 18 AND 480 AND (
                owner_go_ref ~ '^https://[!-~]+$'
                OR owner_go_ref ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}Z [!-~]{2}[ -~]*$')),
        ADD CONSTRAINT ck_seller_admission_clears_records CHECK (cardinality(record_ids) > 0),
        -- NOT VALID because it calls a function (see the evidence CHECK).
        ADD CONSTRAINT ck_seller_admission_clears_domain
            CHECK (selling_domain IS NOT DISTINCT FROM public.seller_registrable_domain(selling_domain)) NOT VALID;
    CREATE INDEX IF NOT EXISTS ix_seller_admission_clears_domain
        ON public.seller_admission_seller_clears (selling_domain, cleared_at);
    IF (SELECT string_agg(pg_get_indexdef(i.indexrelid), ' ' ORDER BY pg_get_indexdef(i.indexrelid)) FROM pg_catalog.pg_index i
        WHERE i.indexrelid IN (to_regclass('public.ix_seller_admissions_key'),
                               to_regclass('public.ix_seller_admission_clears_domain')) AND i.indisvalid)
        IS DISTINCT FROM concat_ws(' ', clears_index, key_index) THEN
        RAISE EXCEPTION 'migration 304: an index of ours that is not this one is already there';
    END IF;

    DROP TRIGGER IF EXISTS seller_admission_clears_guard_row ON public.seller_admission_seller_clears;
    CREATE TRIGGER seller_admission_clears_guard_row
        BEFORE INSERT OR UPDATE OR DELETE ON public.seller_admission_seller_clears
        FOR EACH ROW EXECUTE FUNCTION public.seller_admission_clears_guard();
    DROP TRIGGER IF EXISTS seller_admission_clears_guard_truncate ON public.seller_admission_seller_clears;
    CREATE TRIGGER seller_admission_clears_guard_truncate
        BEFORE TRUNCATE ON public.seller_admission_seller_clears
        FOR EACH STATEMENT EXECUTE FUNCTION public.seller_admission_clears_guard();
    DROP TRIGGER IF EXISTS seller_admissions_guard_update ON public.seller_admissions;
    CREATE TRIGGER seller_admissions_guard_update
        BEFORE UPDATE ON public.seller_admissions
        FOR EACH ROW EXECUTE FUNCTION public.seller_admissions_guard_update();
    DROP TRIGGER IF EXISTS seller_admissions_guard_insert ON public.seller_admissions;
    CREATE TRIGGER seller_admissions_guard_insert
        BEFORE INSERT ON public.seller_admissions
        FOR EACH ROW EXECUTE FUNCTION public.seller_admissions_guard_insert();

    PERFORM pg_catalog.set_config('quote_all_identifiers', session_quoting, true);
    PERFORM pg_catalog.set_config('lock_timeout', session_timeout, true);
    PERFORM pg_catalog.set_config('search_path', session_path, true);
END
$clears$;

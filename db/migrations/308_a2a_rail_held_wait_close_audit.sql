-- 308: A HUMAN'S CLOSE OF A HELD CARD REQUEST, recorded append-only (payment orchestration, A2A rail).
--
-- One row per purchase that jobs/a2a_rail_operator.py `close-held-wait` ended as `failed` /
-- `operator_confirmed_not_charged` (services/payment_orchestration/a2a_rail_held_wait_close.py): the purchase was
-- held in `needs_payment_method` because its one card request (`payment.method-add#submit`) left no recorded answer,
-- and the provider confirmed in writing that nothing was authorized, nothing was charged and no order was placed. The
-- transition and this row are written in ONE statement (db/a2a_rail_ledger._CLOSE_HELD_WAIT_AUDITED_SQL: UPDATE ...
-- RETURNING feeding the INSERT), so a lost commit answer leaves both or neither.
--
-- ONE STATEMENT CLOSES ONE WAIT: the statement's file hash and its reference are each UNIQUE here, so the same
-- evidence cannot close a second purchase (the statement rolls back, and neither row changes).
--
-- No PII, no card data, no statement text, no provider reference (it is inside the evidence digest), no member id:
-- an opaque reference to the statement, the hash of its file, the server-computed evidence digest, the operator's
-- HANDLE (never an email: the CHECK below), the fence, the times and the three attestations. Append-only: the trigger
-- refuses UPDATE, DELETE and TRUNCATE. No foreign key to the purchase, as 296: the record never goes with the row.
--
-- THIS TABLE HAS NO STARTUP HEAL, ON PURPOSE (schema-guard-exempt: no startup heal; a gated one-off builds it).
-- Production does not run db/migrations/ at boot, and this file is applied there once, by hand, as a gated one-off
-- after its PR has merged. Nothing in db/schema_guard or db/a2a_rail_ledger creates the table, its function or its
-- trigger. Until it has run, db/a2a_rail_ledger.held_wait_close_audit_ready answers False and the close refuses
-- (`held_wait_close_audit_not_ready`). A new, empty table.
--
-- Every name is schema-qualified, and the function pins its search_path: pg_restore runs with an empty search_path,
-- and a writer's temporary table of the same name must not shadow this one.

CREATE TABLE IF NOT EXISTS public.a2a_rail_held_wait_close_audit (
    purchase_id VARCHAR(64) PRIMARY KEY,
    from_state VARCHAR(32) NOT NULL CHECK (from_state = 'needs_payment_method'),
    from_code VARCHAR(64) NOT NULL CHECK (from_code IN (
        'outcome_unknown:worker_error',
        'card_consent_required:outcome_unknown:worker_error',
        'card_consent_required:1:outcome_unknown:worker_error',
        'card_consent_required:2:outcome_unknown:worker_error',
        'card_consent_required:3:outcome_unknown:worker_error',
        'card_consent_required:4:outcome_unknown:worker_error',
        'card_consent_required:5:outcome_unknown:worker_error',
        'card_consent_required:6:outcome_unknown:worker_error',
        'card_consent_required:7:outcome_unknown:worker_error',
        'card_consent_required:8:outcome_unknown:worker_error',
        'card_consent_required:9:outcome_unknown:worker_error')),
    from_state_entered_at TIMESTAMPTZ NOT NULL,
    from_pending_write VARCHAR(64) NOT NULL CHECK (from_pending_write = 'payment.method-add#submit'),
    from_pending_write_at TIMESTAMPTZ NOT NULL,
    resolved_state VARCHAR(32) NOT NULL CHECK (resolved_state = 'failed'),
    resolution_code VARCHAR(64) NOT NULL CHECK (resolution_code = 'operator_confirmed_not_charged'),
    provider_status VARCHAR(16) NOT NULL CHECK (provider_status = 'NOTHING_FOUND'),
    operator_ref VARCHAR(64) NOT NULL CHECK (operator_ref ~ '^[a-z0-9][a-z0-9._-]{1,62}$'),
    evidence_source VARCHAR(64) NOT NULL CHECK (evidence_source = 'provider_written_statement'),
    -- An opaque handle for the statement: no conversation id (pvt-...) and no member id (pvm_...) anywhere in it, in any case.
    evidence_reference VARCHAR(128) NOT NULL
        CHECK (position('pvt-' in lower(evidence_reference)) = 0 AND position('pvm_' in lower(evidence_reference)) = 0),
    evidence_file_sha256 VARCHAR(64) NOT NULL CHECK (evidence_file_sha256 ~ '^[0-9a-f]{64}$'),
    evidence_observed_at TIMESTAMPTZ NOT NULL,
    provider_reference_kind VARCHAR(32) NOT NULL CHECK (provider_reference_kind = 'conversation_id'),
    attests_no_authorization BOOLEAN NOT NULL CHECK (attests_no_authorization = TRUE),
    attests_no_charge BOOLEAN NOT NULL CHECK (attests_no_charge = TRUE),
    attests_no_merchant_order BOOLEAN NOT NULL CHECK (attests_no_merchant_order = TRUE),
    provider_origin VARCHAR(255) NOT NULL CHECK (provider_origin ~ '^https://[a-z0-9][a-z0-9.-]{0,244}[a-z0-9]$'),
    evidence_sha256 VARCHAR(64) NOT NULL CHECK (evidence_sha256 ~ '^[0-9a-f]{64}$'),
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_a2a_rail_held_wait_close_audit_evidence_file UNIQUE (evidence_file_sha256),
    CONSTRAINT uq_a2a_rail_held_wait_close_audit_evidence_reference UNIQUE (evidence_reference)
);

CREATE OR REPLACE FUNCTION public.prevent_a2a_rail_held_wait_close_audit_mutation() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
    RAISE EXCEPTION 'a2a_rail_held_wait_close_audit is append-only';
END;
$fn$;

-- CREATE OR REPLACE (Postgres 14+): a re-apply never leaves the table without its guard, not even for a moment.
CREATE OR REPLACE TRIGGER a2a_rail_held_wait_close_audit_immutable
    BEFORE UPDATE OR DELETE OR TRUNCATE ON public.a2a_rail_held_wait_close_audit
    FOR EACH STATEMENT EXECUTE FUNCTION public.prevent_a2a_rail_held_wait_close_audit_mutation();

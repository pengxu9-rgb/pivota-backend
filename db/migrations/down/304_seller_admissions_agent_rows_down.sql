-- Reverses 304. Migration 303's table stays, with every row. It DESTROYS each row's origin, checks stage, hold and
-- decision token, so it REFUSES to run while any agent row or any held row exists: after it, such a row would read
-- as an ordinary row of its tier, and an agent's admission or a hold would silently become a person's record. A
-- person withdraws or resolves those rows first (they are never deleted), or the down is not run. The guard reads
-- the columns only when 304's columns are there, so a second run, or a run on a database without 303, is a no-op.
DO $guard$
DECLARE
    guard_rows integer := 0;
BEGIN
    IF to_regclass('seller_admissions') IS NOT NULL AND EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema() AND table_name = 'seller_admissions' AND column_name = 'held_at'
    ) AND EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema() AND table_name = 'seller_admissions' AND column_name = 'origin'
    ) THEN
        EXECUTE 'SELECT 1 FROM seller_admissions WHERE origin <> ''person'' OR held_at IS NOT NULL LIMIT 1';
        GET DIAGNOSTICS guard_rows = ROW_COUNT;
        IF guard_rows > 0 THEN
            RAISE EXCEPTION 'migration 304 down refused: agent rows or held rows exist (they would read as a person''s)';
        END IF;
    END IF;
END;
$guard$;

DROP FUNCTION IF EXISTS seller_may_show(text, text, text, text);
DROP FUNCTION IF EXISTS seller_may_show_detail(text, text, text, text);
DROP TRIGGER IF EXISTS seller_admissions_guard_insert ON seller_admissions;
DROP TRIGGER IF EXISTS seller_admissions_guard_update ON seller_admissions;
DROP FUNCTION IF EXISTS seller_admissions_guard_insert();
DROP FUNCTION IF EXISTS seller_admissions_guard_update();
DROP INDEX IF EXISTS ix_seller_admissions_key;
ALTER TABLE IF EXISTS seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_held_complete;
ALTER TABLE IF EXISTS seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_evidence;
ALTER TABLE IF EXISTS seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_decision_token;
ALTER TABLE IF EXISTS seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_checks_stage;
ALTER TABLE IF EXISTS seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_live_expiry;
ALTER TABLE IF EXISTS seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_expiry;
ALTER TABLE IF EXISTS seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_decided_at_creation;
ALTER TABLE IF EXISTS seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_decided;
ALTER TABLE IF EXISTS seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_no_person;
ALTER TABLE IF EXISTS seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_one_market;
ALTER TABLE IF EXISTS seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_one_brand;
ALTER TABLE IF EXISTS seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_tier;
ALTER TABLE IF EXISTS seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin;
DROP FUNCTION IF EXISTS seller_admission_agent_evidence_ok(jsonb);
DROP FUNCTION IF EXISTS seller_admission_withdrawal_stays_down(text, text);
ALTER TABLE IF EXISTS seller_admissions DROP COLUMN IF EXISTS decision_token_sha256;
ALTER TABLE IF EXISTS seller_admissions DROP COLUMN IF EXISTS held_reason;
ALTER TABLE IF EXISTS seller_admissions DROP COLUMN IF EXISTS held_by;
ALTER TABLE IF EXISTS seller_admissions DROP COLUMN IF EXISTS held_at;
ALTER TABLE IF EXISTS seller_admissions DROP COLUMN IF EXISTS checks_stage;
ALTER TABLE IF EXISTS seller_admissions DROP COLUMN IF EXISTS origin;

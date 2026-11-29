-- Reverses 304. Migration 303's table stays, with every row. DESTROYS each row's origin, checks stage and hold:
-- after this an agent row and a held row read as an ordinary row of their tier, so run it only while no agent row
-- exists (the agent switch, SELLER_ADMISSION_AGENT, has been off since 304 was applied), or withdraw those rows
-- first. The CHECKs go before the evidence function they call.
DROP FUNCTION IF EXISTS seller_may_show(text, text, text, text);
DROP TRIGGER IF EXISTS seller_admissions_guard_insert ON seller_admissions;
DROP TRIGGER IF EXISTS seller_admissions_guard_update ON seller_admissions;
DROP FUNCTION IF EXISTS seller_admissions_guard_insert();
DROP FUNCTION IF EXISTS seller_admissions_guard_update();
DROP INDEX IF EXISTS ix_seller_admissions_key;
ALTER TABLE IF EXISTS seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_held_complete;
ALTER TABLE IF EXISTS seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_evidence;
ALTER TABLE IF EXISTS seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_checks_stage;
ALTER TABLE IF EXISTS seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_expiry;
ALTER TABLE IF EXISTS seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_decided;
ALTER TABLE IF EXISTS seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_no_person;
ALTER TABLE IF EXISTS seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_one_market;
ALTER TABLE IF EXISTS seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_one_brand;
ALTER TABLE IF EXISTS seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin_agent_tier;
ALTER TABLE IF EXISTS seller_admissions DROP CONSTRAINT IF EXISTS ck_seller_admissions_origin;
DROP FUNCTION IF EXISTS seller_admission_agent_evidence_ok(jsonb);
ALTER TABLE IF EXISTS seller_admissions DROP COLUMN IF EXISTS held_reason;
ALTER TABLE IF EXISTS seller_admissions DROP COLUMN IF EXISTS held_by;
ALTER TABLE IF EXISTS seller_admissions DROP COLUMN IF EXISTS held_at;
ALTER TABLE IF EXISTS seller_admissions DROP COLUMN IF EXISTS checks_stage;
ALTER TABLE IF EXISTS seller_admissions DROP COLUMN IF EXISTS origin;

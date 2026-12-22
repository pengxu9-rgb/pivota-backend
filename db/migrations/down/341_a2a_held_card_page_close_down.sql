-- Reverse of 341_a2a_held_card_page_close: 308's own CHECK on from_code again, under the name Postgres gave it. Refuses while a
-- held card page's close is on record (the record is evidence, and append-only). A no-op when 308's table is not there. One
-- statement. Applied like 341, as a gated one-off under its own go, by scripts/ops/apply_parted_migration.py (dry run first).

-- @part 1-down transaction
DO $down$
BEGIN
    SET LOCAL lock_timeout = '3s';
    IF pg_catalog.to_regclass('public.a2a_rail_held_wait_close_audit') IS NULL THEN
        RETURN;
    END IF;
    LOCK TABLE public.a2a_rail_held_wait_close_audit IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM public.a2a_rail_held_wait_close_audit WHERE from_code LIKE 'bound\_sent:%') THEN
        RAISE EXCEPTION '341 down refused: public.a2a_rail_held_wait_close_audit holds closes of held card pages';
    END IF;
    ALTER TABLE public.a2a_rail_held_wait_close_audit
        DROP CONSTRAINT IF EXISTS ck_a2a_rail_held_wait_close_audit_from_code,
        DROP CONSTRAINT IF EXISTS a2a_rail_held_wait_close_audit_from_code_check,
        ADD CONSTRAINT a2a_rail_held_wait_close_audit_from_code_check CHECK (from_code IN (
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
            'card_consent_required:9:outcome_unknown:worker_error'));
END
$down$;

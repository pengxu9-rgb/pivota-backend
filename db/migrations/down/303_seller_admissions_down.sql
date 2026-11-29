-- Reverses 303. DESTROYS every seller admission record, live and withdrawn, and the SELLER_ADMISSION
-- setting. Nothing recreates them at the next start (no startup heal): after this the admin exclusion route
-- cannot write until 303 is applied again. Nothing serves from these tables in phase 1, so serving is
-- unchanged. DROP TABLE is not refused by the never-deleted trigger (it guards DELETE and TRUNCATE only).
-- The tables go first: their CHECKs depend on the key functions.
DROP FUNCTION IF EXISTS seller_exclusion_for_row(text, text, text, text);
DROP TABLE IF EXISTS seller_admission_settings;
DROP TABLE IF EXISTS seller_admissions;
DROP FUNCTION IF EXISTS refuse_seller_admission_delete();
DROP FUNCTION IF EXISTS seller_brand_key(text);
DROP FUNCTION IF EXISTS seller_registrable_domain(text);

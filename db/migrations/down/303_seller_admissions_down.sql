-- Reverses 303. DESTROYS every seller admission record, live and withdrawn, and the SELLER_ADMISSION
-- setting. Nothing recreates them at the next start (no startup heal): after this the admin exclusion route
-- cannot write until 303 is applied again. Nothing serves from these tables in phase 1, so serving is
-- unchanged. DROP TABLE is not refused by the never-deleted trigger (it guards DELETE and TRUNCATE only).
-- The tables go first: their CHECKs depend on the key functions. Run it AFTER phase 1 P3's down file: P3's
-- triggers call these functions and read these tables.
DROP FUNCTION IF EXISTS public.seller_exclusion_for_row(text, text, text, text);
DROP TABLE IF EXISTS public.seller_admission_settings;
DROP TABLE IF EXISTS public.seller_admissions;
DROP FUNCTION IF EXISTS public.refuse_seller_admission_delete();
DROP FUNCTION IF EXISTS public.seller_brand_key(text);
DROP FUNCTION IF EXISTS public.seller_brand_key_step(text);
DROP FUNCTION IF EXISTS public.seller_registrable_domain(text);
DROP FUNCTION IF EXISTS public.seller_registrable_domain_step(text);

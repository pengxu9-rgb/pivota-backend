-- 303: THE SELLER ADMISSION RECORD AND ITS KEYS (ADR-033 phase 1, S1, S2, S4, S12; Amendment 3).
--
-- ONE RECORD PER (SELLING DOMAIN, BRAND KEY, MARKET), and at most one LIVE record per key: a record is
-- live until `withdrawn_at` is set. The record holds the tier (S2), the evidence with its source and the
-- date it was read, the reviewer, the owner's go and an expiry. It also carries the merchant ids it covers,
-- because a seed or offer row with no domain is looked up by its merchant id (S6).
--
--   selling_domain  the storefront's registrable domain, in exactly the form `seller_registrable_domain`
--                   below gives (a CHECK holds it, with IS NOT DISTINCT FROM so a value with no
--                   registrable domain fails it rather than passing as NULL). The code copy is
--                   services/seller_admission/domain.seller_registrable_domain.
--   brand_key       `seller_brand_key` below, or '*' for every brand. Only `excluded` and `established` may
--                   carry '*' (S1). The code copy is services/seller_admission/brand_key.seller_brand_key.
--   market          '*' or a two-letter market code, upper case. An `excluded` record carries '*' in
--                   phase 1 (Amendment 3 item 1): the stored product view, row trust, public pages and the
--                   product feed hold one row per product for all markets, so they cannot hide a seller
--                   in one market only.
--
-- RECORDS ARE NEVER DELETED. A record is withdrawn (`withdrawn_at`, `withdrawn_by`, `withdraw_reason`, and
-- the owner's go for the lift in `withdraw_owner_go_ref`); the trigger refuses DELETE and TRUNCATE. UPDATE
-- is not guarded here: phase 1's P3 adds the update rules with the exclusion mark.
--
-- THE KEYS HAVE DATABASE COPIES, because phase 3's entry rule and the exclusion mark are database rules
-- (S6) and a trigger cannot call Python. The SQL functions below are copies of the Python ones, held
-- together by tests/fixtures/seller_admission_key_cases_v1.json: the SQLite suite runs every case through
-- the Python copy (tests/test_seller_admission_keys.py), the Postgres dialect gate through these
-- (tests/test_seller_admission_m1_postgres.py), on a database of the usual locale and on a C-locale one.
-- The public-suffix set, the shared-host set, the generic second-level labels and the brand suffix tokens
-- are spelled once each below, between `set:begin` and `set:end` markers, and the SQLite suite compares
-- them with the Python sets and pinned digests.
--
-- EACH KEY IS ITS OWN KEY. `seller_registrable_domain` and `seller_brand_key` return a value only when it
-- maps to itself (each wraps a `_step` function and checks step(step(x)) = step(x)), so the CHECKs below
-- accept every key the functions return.
--
-- LOWER CASE, NOT CASE FOLDING (Amendment 3 item 7), WITH ICU. `seller_brand_key` is NFKC, then lower case
-- with the ICU root collation ("und-x-icu"), then NFKC again. Postgres before 18 has no case folding. The
-- ICU collation is named explicitly because the database's own LC_CTYPE decides lower() otherwise: under a
-- C or POSIX ctype lower() leaves every non-ASCII letter as it is, and a key stored there would differ from
-- the code's. ICU lowers in context the way Python's str.lower does (a capital sigma ending a word becomes
-- the final sigma; U+0130 becomes 'i' + U+0307). This file REQUIRES the ICU collation and refuses to apply
-- without it: see WHAT A REFUSAL LEAVES. Production (Cloud SQL, Postgres 17) must have
-- ICU; the apply kit probes `lower('Б' COLLATE "und-x-icu") = 'б'` before it runs this file. An ICU library
-- upgrade can change a lower-case mapping, as any collation upgrade can; the admin write refuses a key on
-- which the code and the database disagree.
--
-- `seller_admission_settings` is the SELLER_ADMISSION switch of S12, held in the database because a trigger
-- cannot read a service's environment. Exactly one row. Its mode is 'off' or 'report' here; phase 3 widens
-- the CHECK, so `enforce_new` cannot be set by a data edit. Nothing reads it yet: Amendment 3 item 4 says
-- the entry rule's report trigger is created when the mode goes to 'report', after phase 2.
--
-- `seller_exclusion_for_row` is the lookup phase 3's exclusion mark will call: the id of the live
-- `excluded` record that covers a row, or NULL. Nothing calls it in this migration.
--
-- NOTHING HERE CHANGES SERVING. No trigger is put on external_product_seeds, catalog_offers or
-- catalog_products (that is phase 1's P3), and no reader consults these tables yet.
--
-- HOW IT IS APPLIED, as migrations 296 to 301 are (schema-guard-exempt: no startup heal; a gated one-off
-- builds them in production). Off production, db/sql_migrations applies it at startup like every file here
-- (unless SKIP_HEAVY_STARTUP_INIT is set).
-- Production does not run db/migrations/ at boot: this file is applied there once, by hand, as a gated
-- one-off after its PR has merged. Nothing in db/schema_guard creates these tables or functions, so a deploy
-- never builds them ahead of that run. Until it has run, the admin exclusion route
-- (routes/admin_seller_exclusions.py, dark behind SELLER_EXCLUSION_WRITE) cannot write. New, empty tables.
-- The down file (db/migrations/down/303_seller_admissions_down.sql) refuses while a later migration's columns
-- are there, and while any record exists unless the operator says so.
--
-- EVERY NAME IN A FUNCTION BODY IS QUALIFIED, because a body is resolved by the CALLER's search_path each time
-- it runs, and two callers break an unqualified one:
--   * pg_restore loads data with an EMPTY search_path. The CHECKs below call the key functions, so an
--     unqualified call inside them fails the COPY and the restore loses every record.
--   * A session's TEMPORARY tables come before every schema. A writer holding a temp table named
--     seller_admissions would have its rows judged against that one.
-- So: user functions and tables are written `public.name`, and every function also has
-- SET search_path = pg_catalog, public, pg_temp, for what cannot be written qualified (operators, types). pg_temp
-- is named LAST because unnamed it comes first. Two more settings are pinned on each: standard_conforming_strings
-- (plpgsql reads its literals under the session's: with it off, a pattern's backslash is gone and the keys come out
-- wrong, and stay wrong on that connection; no pattern here has one, either) and row_security = off (a lookup under
-- row security would see no record and answer "not excluded"; this way it is an error). A SET stops Postgres inlining an SQL function; none of these was
-- inlined without it (EXPLAIN shows the call), because each body has a FROM.
-- tests/test_seller_admission_sql_names.py holds this file to it.
-- THE FILE READS THE SAME IN EVERY SESSION, whatever its search_path, temporary tables (a temp table named "text"
-- is also a type of that name) or operators: the functions' argument types are written pg_catalog.*, and everything
-- else is one DO block that sets the same path for itself, puts the session's back, and names public.* throughout.
-- WHAT A REFUSAL LEAVES. The tables, their indexes, the settings row and the triggers are ONE statement, so they are
-- all there or none is, under the startup runner (one transaction a file), a gated one-off, and plain `psql -f`
-- without -1 or ON_ERROR_STOP alike. Where the ICU collation is missing that statement refuses, and a caller that goes
-- on past an error is left with the key functions alone, which nothing calls and no row can be stored through.
-- RESTORE THESE TABLES WITH A FULL pg_restore, never with --data-only. A data-only load fires the triggers a later
-- migration puts here, which rewrite the record's own times, and the order of those times decides what is blocked. And
-- the settings row 303 seeds is in its way, so the load fails on it or, going on past the error, loses the switch.
-- THESE FUNCTIONS ARE NEVER REPLACED by a later migration. A re-run of this file would put the old ones back without
-- an error, and an old key means "not excluded". A change to a key is a new function name and a new CHECK.
-- WHAT THE KEYS DO NOT DO. They do not read through text a person can see: 'Alpha Inc .', 'I.N.C.', a suffix beside any
-- other punctuation, an accent, another spelling. A seller who changes the visible text has another key.
-- A BRAND KEY DEPENDS ON THE UNICODE VERSION of the ICU collation and of NFKC: for letters added or cased between two
-- versions (55 differ today between Postgres 15 here and the backend's Python) the copies can give two keys. The admin
-- write refuses a key on which they disagree; a record restored into a newer version keeps its key, and a row whose
-- brand uses such a letter may not match it until the record is withdrawn and written again.
-- WHERE EACH FUNCTION IS STORED BY NAME (a change to one can leave stored rows its new form would refuse, so
-- it needs a check of the stored rows and a plan for them; no index uses any of them, so no REINDEX):
--   seller_registrable_domain, seller_registrable_domain_step : CHECK ck_seller_admissions_domain_is_registrable
--   seller_brand_key, seller_brand_key_step                   : CHECK ck_seller_admissions_brand_key_normal_form
--   refuse_seller_admission_delete                            : the two never-deleted triggers
--   seller_exclusion_for_row                                  : nothing here (P3's triggers call it)
-- The four key functions are IMMUTABLE: their answer depends on the ICU collation's version. Every setting
-- they read through is pinned (above).

-- ── seller_registrable_domain(text) ────────────────────────────────────────────────────────────────────
-- services.seller_admission.domain.seller_registrable_domain. The step, as the Python does it:
--   trimmed of Python's whitespace set and the other ASCII control characters, trailing dots off, trimmed, lower case
--   every '\' becomes '/'
--   the host: in a URL (a scheme of letters, digits, '+', '-', '.', starting with a letter, then '//') or after a leading
--                   '//', the text up to the first '/', '?' or '#'; otherwise the same cut of the whole text. A value that
--                   holds '://' without such a scheme has none, and nor has a URL whose host holds '[' or ']'
--   longer than 1024 here: none. Then the text after the last '@', before the first ':', trailing dots off, one leading
--                   'www.' off; longer than 253: none
--   etld1's rule:   no '.' -> none; three or more labels whose last two are a suffix -> the last three
--                   labels; else the last two. The suffixes are the public suffixes AND the shared hosting
--                   platforms, so a platform's tenant is its own registrable domain
--   plausible:      the first label of the result is not a generic second-level label
--   not a suffix:   the result is not itself a suffix, and its last label is not a number, decimal or 0x hexadecimal
--                   (so an IPv4 address is refused, also as a browser's 1.2.3.0x4; an IPv6 address never reaches here)
--   plain:          the result holds only a-z, 0-9, '-', '_' and '.', and no empty label
CREATE OR REPLACE FUNCTION public.seller_registrable_domain_step(p_value pg_catalog.text) RETURNS pg_catalog.text
LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE
SET search_path = pg_catalog, public, pg_temp SET standard_conforming_strings = on SET row_security = off
AS $fn$
DECLARE
    ws CONSTANT text := chr(9) || chr(10) || chr(11) || chr(12) || chr(13) || chr(28) || chr(29) || chr(30)
        || chr(31) || chr(32) || chr(133) || chr(160) || chr(5760) || chr(8192) || chr(8193) || chr(8194)
        || chr(8195) || chr(8196) || chr(8197) || chr(8198) || chr(8199) || chr(8200) || chr(8201) || chr(8202)
        || chr(8232) || chr(8233) || chr(8239) || chr(8287) || chr(12288);
    -- the other ASCII control characters, trimmed from the ends (a browser drops them there too)
    -- c0 set:begin (services.seller_admission.domain.C0)
    c0 CONSTANT text :=
        chr(1) || chr(2) || chr(3) || chr(4) || chr(5) || chr(6) || chr(7) || chr(8) || chr(14) || chr(15) ||
        chr(16) || chr(17) || chr(18) || chr(19) || chr(20) || chr(21) || chr(22) || chr(23) || chr(24) ||
        chr(25) || chr(26) || chr(27);
    -- c0 set:end
    suffixes CONSTANT text[] :=
        -- public-suffix set:begin (services.brand_claim_service._PUBLIC_SUFFIXES)
        ARRAY[
            'myshopify.com', 'shopify.com', 'wixsite.com', 'bigcartel.com', 'squarespace.com',
            'co.uk', 'org.uk', 'me.uk', 'ac.uk', 'gov.uk',
            'co.kr', 'or.kr', 'ne.kr', 'go.kr',
            'co.jp', 'or.jp', 'ne.jp', 'ac.jp', 'go.jp',
            'com.au', 'net.au', 'org.au',
            'com.br', 'com.cn', 'com.hk', 'com.mx', 'com.my', 'com.ph', 'com.sg', 'com.tr', 'com.tw',
            'co.id', 'co.il', 'co.in', 'co.nz', 'co.th', 'co.za'
        ]
        -- public-suffix set:end
        ||
        -- shared-host set:begin (services.deal_code_capture_writer.EXTRA_SHARED_HOSTS)
        ARRAY[
            'shop.app', 'square.site', 'mybigcommerce.com', 'shopifypreview.com', 'company.site',
            'github.io', 'vercel.app', 'herokuapp.com', 'netlify.app',
            'com.vn', 'com.ar'
        ]
        -- shared-host set:end
    ;
    v text;
    colon int;
    rest text;
    labels int;
    reg text;
BEGIN
    v := rtrim(btrim(p_value, ws || c0), '.');
    v := lower(btrim(v, ws || c0) COLLATE pg_catalog."und-x-icu");
    -- A backslash is a slash, as a browser reads it, before anything else is cut.
    v := replace(v, chr(92), '/');
    IF strpos(v, '://') > 0 THEN
        -- urllib.parse.urlsplit removes tab, CR and LF anywhere before it parses.
        v := replace(replace(replace(v, chr(9), ''), chr(10), ''), chr(13), '');
        colon := strpos(v, ':');
        rest := v;
        IF colon > 1 AND substr(v, 1, colon - 1) ~ '^[a-z][a-z0-9+.-]*$' THEN
            rest := substr(v, colon + 1);
        END IF;
        IF left(rest, 2) = '//' THEN
            v := substring(substr(rest, 3) from '^[^/?#]*');
        ELSE
            v := '';
        END IF;
        IF strpos(v, '[') > 0 OR strpos(v, ']') > 0 THEN
            RETURN NULL;
        END IF;
    ELSIF left(v, 2) = '//' THEN
        v := substring(substr(v, 3) from '^[^/?#]*');
    ELSE
        v := substring(v from '^[^/?#]*');
    END IF;
    -- The host as first cut, longer than 1024 characters: no key. The steps below are quadratic in its length.
    IF length(v) > 1024 THEN
        RETURN NULL;
    END IF;
    v := regexp_replace(v, '^.*@', '');
    v := rtrim(split_part(v, ':', 1), '.');
    IF left(v, 4) = 'www.' THEN
        v := substr(v, 5);
    END IF;
    -- Longer than a DNS name can be.
    IF length(v) > 253 THEN
        RETURN NULL;
    END IF;
    IF v = '' OR strpos(v, '.') = 0 THEN
        RETURN NULL;
    END IF;
    labels := length(v) - length(replace(v, '.', '')) + 1;
    IF labels >= 3 AND substring(v from '[^.]*[.][^.]*$') = ANY (suffixes) THEN
        reg := substring(v from '[^.]*[.][^.]*[.][^.]*$');
    ELSE
        reg := substring(v from '[^.]*[.][^.]*$');
    END IF;
    IF split_part(reg, '.', 1) = ANY (
        -- generic second-level labels set:begin (services.seller_identity._GENERIC_SECOND_LEVEL_LABELS)
        ARRAY['com', 'co', 'net', 'org', 'edu', 'gov', 'ac', 'or', 'ne', 'mil', 'int', 'gob']
        -- generic second-level labels set:end
    ) THEN
        RETURN NULL;
    END IF;
    -- A suffix given alone is no seller (myshopify.com, co.uk, mybigcommerce.com), and a host whose last
    -- label is all digits, or hexadecimal (0x..), is an IPv4 address or no domain at all: no top-level domain is a number.
    IF reg = ANY (suffixes) OR reg ~ '[.](0x[0-9a-f]*|[0-9]+)$' THEN
        RETURN NULL;
    END IF;
    -- Anything but plain host characters: no key, so the row falls to its next address and then its merchant id. A
    -- wrong key would stop there. This includes every non-ASCII letter: an exclusion cannot be stored for one (Amendment
    -- 3 item 8), and which of them fold to ASCII depends on a Unicode version that the three copies do not share.
    IF translate(reg, 'abcdefghijklmnopqrstuvwxyz0123456789-_.', '') <> '' THEN
        RETURN NULL;
    END IF;
    -- An empty label: every "x..com" would have the one key ".com". It can only be the first one: an empty label further
    -- in would be one of the last two, and those are never empty (trailing dots are off) or never a suffix.
    IF left(reg, 1) = '.' THEN
        RETURN NULL;
    END IF;
    RETURN reg;
END;
$fn$;

CREATE OR REPLACE FUNCTION public.seller_registrable_domain(p_value pg_catalog.text) RETURNS pg_catalog.text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
SET search_path = pg_catalog, public, pg_temp SET standard_conforming_strings = on SET row_security = off
AS $fn$
    SELECT CASE WHEN public.seller_registrable_domain_step(s.reg) IS NOT DISTINCT FROM s.reg THEN s.reg END
    FROM (SELECT public.seller_registrable_domain_step(p_value) AS reg OFFSET 0) s  -- OFFSET 0: one call, not one for each time it is named
$fn$;

-- ── seller_brand_key(text) ─────────────────────────────────────────────────────────────────────────────
-- services.seller_admission.brand_key.seller_brand_key. The step: ™, ® and the invisible characters below removed and the
-- blank ones read as spaces, NFKC, then
-- services.catalog_identity.normalize_brand (strip, lower with ICU, ® and ™ removed, '(r)' and '(tm)'
-- removed, trailing company-suffix tokens popped, whitespace collapsed), then the commas and suffixes
-- still at the end taken off, then NFKC again; '' -> NULL.
CREATE OR REPLACE FUNCTION public.seller_brand_key_step(p_raw pg_catalog.text) RETURNS pg_catalog.text
LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE
SET search_path = pg_catalog, public, pg_temp SET standard_conforming_strings = on SET row_security = off
AS $fn$
DECLARE
    ws CONSTANT text := chr(9) || chr(10) || chr(11) || chr(12) || chr(13) || chr(28) || chr(29) || chr(30)
        || chr(31) || chr(32) || chr(133) || chr(160) || chr(5760) || chr(8192) || chr(8193) || chr(8194)
        || chr(8195) || chr(8196) || chr(8197) || chr(8198) || chr(8199) || chr(8200) || chr(8201) || chr(8202)
        || chr(8232) || chr(8233) || chr(8239) || chr(8287) || chr(12288);
    t text;
    -- invisible set:begin (services.seller_admission.brand_key.INVISIBLE_CODE_POINTS)
    invisible CONSTANT text :=
        chr(1) || chr(2) || chr(3) || chr(4) || chr(5) || chr(6) || chr(7) || chr(8) || chr(14) || chr(15) ||
        chr(16) || chr(17) || chr(18) || chr(19) || chr(20) || chr(21) || chr(22) || chr(23) || chr(24) ||
        chr(25) || chr(26) || chr(27) || chr(127) || chr(128) || chr(129) || chr(130) || chr(131) || chr(132) ||
        chr(134) || chr(135) || chr(136) || chr(137) || chr(138) || chr(139) || chr(140) || chr(141) || chr(142) ||
        chr(143) || chr(144) || chr(145) || chr(146) || chr(147) || chr(148) || chr(149) || chr(150) || chr(151) ||
        chr(152) || chr(153) || chr(154) || chr(155) || chr(156) || chr(157) || chr(158) || chr(159) || chr(173) ||
        chr(847) || chr(1564) || chr(4447) || chr(4448) || chr(6068) || chr(6069) || chr(6155) || chr(6156) ||
        chr(6157) || chr(6158) || chr(6159) || chr(8203) || chr(8204) || chr(8205) || chr(8206) || chr(8207) ||
        chr(8234) || chr(8235) || chr(8236) || chr(8237) || chr(8238) || chr(8288) || chr(8289) || chr(8290) ||
        chr(8291) || chr(8292) || chr(8293) || chr(8294) || chr(8295) || chr(8296) || chr(8297) || chr(8298) ||
        chr(8299) || chr(8300) || chr(8301) || chr(8302) || chr(8303) || chr(65024) ||
        chr(65025) || chr(65026) || chr(65027) || chr(65028) || chr(65029) || chr(65030) || chr(65031) ||
        chr(65032) || chr(65033) || chr(65034) || chr(65035) || chr(65036) || chr(65037) || chr(65038) ||
        chr(65039) || chr(65279) || chr(65520) || chr(65521) || chr(65522) || chr(65523) ||
        chr(65524) || chr(65525) || chr(65526) || chr(65527) || chr(65528) || chr(65529) || chr(65530) ||
        chr(65531) || chr(65532);
    -- invisible set:end
    -- blank set:begin (services.seller_admission.brand_key.BLANK_CODE_POINTS; a browser draws a gap for each)
    blank CONSTANT text := chr(10240) || chr(12644) || chr(65440);
    -- blank set:end
    -- invisible ranges:begin (the same, outside the BMP)
    invisible_class CONSTANT text := '[' || chr(113824) || '-' || chr(113827) || chr(119155) || '-' || chr(119162) || chr(917504) || '-' || chr(921599) || ']';
    -- invisible ranges:end
    tokens text[];
    n int;
    kept text;
BEGIN
    -- The three blank ones become spaces; everything after them in the list is removed.
    t := translate(p_raw, blank || invisible || chr(8482) || chr(174), '   ');
    t := normalize(regexp_replace(t, invisible_class, '', 'g'), NFKC);
    t := btrim(t, ws);
    IF t = '' THEN
        RETURN NULL;
    END IF;
    t := lower(t COLLATE pg_catalog."und-x-icu");
    t := replace(replace(t, chr(174), ''), chr(8482), '');
    t := regexp_replace(t, '[' || ws || ']*[(](r|tm)[)][' || ws || ']*', ' ', 'g');
    t := btrim(t, ws);
    IF t = '' THEN
        RETURN NULL;
    END IF;
    tokens := regexp_split_to_array(t, '[' || ws || ']+');
    n := coalesce(array_length(tokens, 1), 0);
    WHILE n > 0 AND rtrim(tokens[n], '.,') = ANY (
        -- brand suffix tokens set:begin (services.catalog_identity._BRAND_SUFFIX_TOKENS, each rstrip('.,'))
        ARRAY['inc', 'llc', 'ltd', 'corp', 'co', 'company', chr(174), chr(8482), '(r)', '(tm)']
        -- brand suffix tokens set:end
    ) LOOP
        n := n - 1;
    END LOOP;
    IF n = 0 THEN
        RETURN NULL;
    END IF;
    t := btrim(regexp_replace(array_to_string(tokens[1:n], ' '), '[' || ws || ']+', ' ', 'g'), ws);
    -- Commas and company suffixes left at the end: "Brand Alpha, Inc." leaves "brand alpha,", and "Brand Alpha,Inc" is
    -- one word until here. Read backwards, so one pass from the end takes them all, however many. Where that would leave
    -- nothing (",,,"), nothing is taken; a brand of company words only ("Inc Ltd", "Co,Inc") has no key. The pattern is services.seller_admission.brand_key.TAIL_REVERSED.
    kept := reverse(regexp_replace(reverse(t), '^[ ,]*([.,]*(cni|cll|dtl|proc|oc|ynapmoc)[ ,]+)*', ''));
    IF kept <> '' THEN
        t := kept;
    END IF;
    -- Lower case can leave text that is not NFKC ('Ϊ́' lower-cases to a decomposed 'ΐ').
    t := normalize(t, NFKC);
    RETURN nullif(t, '');
END;
$fn$;

CREATE OR REPLACE FUNCTION public.seller_brand_key(p_raw pg_catalog.text) RETURNS pg_catalog.text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
SET search_path = pg_catalog, public, pg_temp SET standard_conforming_strings = on SET row_security = off
AS $fn$
    SELECT CASE WHEN public.seller_brand_key_step(s.k) IS NOT DISTINCT FROM s.k THEN s.k END
    FROM (SELECT public.seller_brand_key_step(p_raw) AS k OFFSET 0) s  -- OFFSET 0: one call, not one for each time it is named
$fn$;

-- ── never deleted ──────────────────────────────────────────────────────────────────────────────────────
CREATE OR REPLACE FUNCTION public.refuse_seller_admission_delete() RETURNS pg_catalog.trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp SET standard_conforming_strings = on SET row_security = off
AS $fn$
BEGIN
    RAISE EXCEPTION '% rows are never deleted (ADR-033): withdraw a record instead', TG_TABLE_NAME;
END;
$fn$;

-- ── everything else, in one statement ───────────────────────────────────────────────────────────────────
DO $tables$
DECLARE
    session_path CONSTANT pg_catalog.text := pg_catalog.current_setting('search_path');
    session_timeout CONSTANT pg_catalog.text := pg_catalog.current_setting('lock_timeout');
    session_quoting CONSTANT pg_catalog.text := pg_catalog.current_setting('quote_all_identifiers');
    records_there pg_catalog.bool;
    settings_there pg_catalog.bool;
BEGIN
    PERFORM pg_catalog.set_config('search_path', 'pg_catalog, public, pg_temp', true);
    PERFORM pg_catalog.set_config('lock_timeout', '5s', true);
    PERFORM pg_catalog.set_config('quote_all_identifiers', 'off', true);  -- the definitions below are read as printed
    -- Two first runs at once: the second waits here and then finds the first one's tables.
    PERFORM pg_advisory_xact_lock(303, 1);
    records_there := to_regclass('public.seller_admissions') IS NOT NULL;
    settings_there := to_regclass('public.seller_admission_settings') IS NOT NULL;
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_collation WHERE collname = 'und-x-icu') THEN
        RAISE EXCEPTION 'migration 303 needs the ICU collation "und-x-icu" (seller_brand_key lower-cases with it); this server has none';
    END IF;

    -- ── the record ─────────────────────────────────────────────────────────────────────────────────────────
    -- Postgres tests CHECKs in name order, so each name says which rule a refused row broke first.
    CREATE TABLE IF NOT EXISTS public.seller_admissions (
        id BIGSERIAL PRIMARY KEY,
        selling_domain TEXT NOT NULL,
        brand_key TEXT NOT NULL
            CONSTRAINT ck_seller_admissions_brand_key_nonempty CHECK (brand_key <> ''),
        market TEXT NOT NULL
            CONSTRAINT ck_seller_admissions_market CHECK (market = '*' OR market ~ '^[A-Z]{2}$'),
        tier TEXT NOT NULL
            CONSTRAINT ck_seller_admissions_tier CHECK (tier IN (
                'brand_own', 'authorised', 'verified_retailer', 'established', 'unverified', 'excluded')),
        covered_merchant_ids TEXT[] NOT NULL DEFAULT '{}',
        -- Each item: {"source": ..., "read_at": "YYYY-MM-DD", ...}. The writer checks the items.
        evidence JSONB NOT NULL DEFAULT '[]'::jsonb
            CONSTRAINT ck_seller_admissions_evidence_is_array CHECK (jsonb_typeof(evidence) = 'array'),
        reviewer TEXT,
        owner_go_ref TEXT,
        decided_at TIMESTAMPTZ,
        expires_at TIMESTAMPTZ,
        withdrawn_at TIMESTAMPTZ,
        withdrawn_by TEXT,
        withdraw_reason TEXT,
        withdraw_owner_go_ref TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        -- S1: only `excluded` and `established` may carry the wildcard brand.
        CONSTRAINT ck_seller_admissions_wildcard_brand_tier
            CHECK (brand_key <> '*' OR tier IN ('excluded', 'established')),
        -- Amendment 3 item 1: an exclusion covers every market in phase 1.
        CONSTRAINT ck_seller_admissions_excluded_every_market
            CHECK (tier <> 'excluded' OR market = '*'),
        -- A withdrawal says who withdrew it and why.
        CONSTRAINT ck_seller_admissions_withdrawal_complete
            CHECK (withdrawn_at IS NULL OR (withdrawn_by IS NOT NULL AND withdraw_reason IS NOT NULL))
    );

    -- THE TWO CHECKS THAT CALL A FUNCTION ARE `NOT VALID`, on purpose. Every insert and update is checked just the
    -- same; what NOT VALID changes is a restore: pg_dump writes such a CHECK after the rows, so a record that a later
    -- function or ICU version would refuse is restored with the others instead of failing the whole COPY. Never VALIDATE them.
    --
    -- The domain and the brand key are the database copy's own form, so a key the two copies spell differently cannot
    -- be stored (Amendment 3 item 7). IS NOT DISTINCT FROM, not '=': a value the function maps to NULL ('inc', '')
    -- must fail the CHECK, and '=' would pass it.
    IF NOT records_there THEN
        ALTER TABLE public.seller_admissions ADD CONSTRAINT ck_seller_admissions_domain_is_registrable
            CHECK (selling_domain IS NOT DISTINCT FROM public.seller_registrable_domain(selling_domain)) NOT VALID;
    END IF;
    IF NOT records_there THEN
        ALTER TABLE public.seller_admissions ADD CONSTRAINT ck_seller_admissions_brand_key_normal_form
            CHECK (brand_key = '*' OR brand_key IS NOT DISTINCT FROM public.seller_brand_key(brand_key)) NOT VALID;
    END IF;

    -- One live record per key.
    CREATE UNIQUE INDEX IF NOT EXISTS ux_seller_admissions_live_key
        ON public.seller_admissions (selling_domain, brand_key, market)
        WHERE withdrawn_at IS NULL;

    -- The live exclusions: a handful of rows, so an EXISTS over them stays cheap on every write it guards.
    CREATE INDEX IF NOT EXISTS ix_seller_admissions_live_exclusions
        ON public.seller_admissions (selling_domain, brand_key)
        WHERE tier = 'excluded' AND withdrawn_at IS NULL;

    -- ── the switch (S12 SELLER_ADMISSION) ───────────────────────────────────────────────────────────────────
    CREATE TABLE IF NOT EXISTS public.seller_admission_settings (
        id BOOLEAN PRIMARY KEY DEFAULT TRUE
            CONSTRAINT ck_seller_admission_settings_one_row CHECK (id),
        -- Phase 3 widens this CHECK to admit 'enforce_new' and 'enforce'; until then a data edit cannot set them.
        admission_mode TEXT NOT NULL DEFAULT 'off'
            CONSTRAINT ck_seller_admission_settings_mode CHECK (admission_mode IN ('off', 'report')),
        cutoff_at TIMESTAMPTZ,
        marking BOOLEAN NOT NULL DEFAULT FALSE,
        updated_by TEXT,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    -- A TABLE OF EITHER NAME THAT WAS ALREADY THERE must be the one this file makes, read back the way Postgres prints
    -- it: every column, default, constraint and index of 303's, an ordinary logged table with no row security. A later
    -- migration's additions are fine. Nothing but the tables is judged: the functions above have been replaced by now.
    -- (Not asked of tables this run made, so a Postgres that prints an expression differently cannot refuse itself.)
    IF (records_there OR settings_there) AND EXISTS (
        SELECT 1 FROM (VALUES
            ('seller_admissions', 'id', 'bigint', true, 'nextval(''seller_admissions_id_seq''::regclass)'),
            ('seller_admissions', 'selling_domain', 'text', true, ''), ('seller_admissions', 'brand_key', 'text', true, ''),
            ('seller_admissions', 'market', 'text', true, ''), ('seller_admissions', 'tier', 'text', true, ''),
            ('seller_admissions', 'covered_merchant_ids', 'text[]', true, '''{}''::text[]'),
            ('seller_admissions', 'evidence', 'jsonb', true, '''[]''::jsonb'), ('seller_admissions', 'reviewer', 'text', false, ''),
            ('seller_admissions', 'owner_go_ref', 'text', false, ''),
            ('seller_admissions', 'decided_at', 'timestamp with time zone', false, ''),
            ('seller_admissions', 'expires_at', 'timestamp with time zone', false, ''),
            ('seller_admissions', 'withdrawn_at', 'timestamp with time zone', false, ''),
            ('seller_admissions', 'withdrawn_by', 'text', false, ''), ('seller_admissions', 'withdraw_reason', 'text', false, ''),
            ('seller_admissions', 'withdraw_owner_go_ref', 'text', false, ''),
            ('seller_admissions', 'created_at', 'timestamp with time zone', true, 'CURRENT_TIMESTAMP'),
            ('seller_admissions', 'updated_at', 'timestamp with time zone', true, 'CURRENT_TIMESTAMP'),
            ('seller_admission_settings', 'id', 'boolean', true, 'true'),
            ('seller_admission_settings', 'admission_mode', 'text', true, '''off''::text'),
            ('seller_admission_settings', 'cutoff_at', 'timestamp with time zone', false, ''),
            ('seller_admission_settings', 'marking', 'boolean', true, 'false'),
            ('seller_admission_settings', 'updated_by', 'text', false, ''),
            ('seller_admission_settings', 'updated_at', 'timestamp with time zone', true, 'CURRENT_TIMESTAMP')
        ) AS want (rel, col, typ, required, deflt)
        WHERE NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_attribute a
            LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
            WHERE a.attrelid = to_regclass('public.' || want.rel) AND a.attname = want.col AND NOT a.attisdropped
              AND format_type(a.atttypid, a.atttypmod) = want.typ AND a.attnotnull = want.required
              AND coalesce(pg_get_expr(d.adbin, d.adrelid), '') = want.deflt AND a.attgenerated = '' AND a.attidentity = '')
    ) OR (records_there OR settings_there) AND EXISTS (
        SELECT 1 FROM (VALUES
            ('seller_admissions', 'seller_admissions_pkey', 'PRIMARY KEY (id)'),
            ('seller_admissions', 'ck_seller_admissions_brand_key_nonempty', 'CHECK ((brand_key <> ''''::text))'),
            ('seller_admissions', 'ck_seller_admissions_brand_key_normal_form', 'CHECK (((brand_key = ''*''::text) OR (NOT (brand_key IS DISTINCT FROM seller_brand_key(brand_key))))) NOT VALID'),
            ('seller_admissions', 'ck_seller_admissions_domain_is_registrable', 'CHECK ((NOT (selling_domain IS DISTINCT FROM seller_registrable_domain(selling_domain)))) NOT VALID'),
            ('seller_admissions', 'ck_seller_admissions_evidence_is_array', 'CHECK ((jsonb_typeof(evidence) = ''array''::text))'),
            ('seller_admissions', 'ck_seller_admissions_excluded_every_market', 'CHECK (((tier <> ''excluded''::text) OR (market = ''*''::text)))'),
            ('seller_admissions', 'ck_seller_admissions_market', 'CHECK (((market = ''*''::text) OR (market ~ ''^[A-Z]{2}$''::text)))'),
            ('seller_admissions', 'ck_seller_admissions_tier', 'CHECK ((tier = ANY (ARRAY[''brand_own''::text, ''authorised''::text, ''verified_retailer''::text, ''established''::text, ''unverified''::text, ''excluded''::text])))'),
            ('seller_admissions', 'ck_seller_admissions_wildcard_brand_tier', 'CHECK (((brand_key <> ''*''::text) OR (tier = ANY (ARRAY[''excluded''::text, ''established''::text]))))'),
            ('seller_admissions', 'ck_seller_admissions_withdrawal_complete', 'CHECK (((withdrawn_at IS NULL) OR ((withdrawn_by IS NOT NULL) AND (withdraw_reason IS NOT NULL))))'),
            ('seller_admission_settings', 'seller_admission_settings_pkey', 'PRIMARY KEY (id)'),
            ('seller_admission_settings', 'ck_seller_admission_settings_one_row', 'CHECK (id)'),
            ('seller_admission_settings', 'ck_seller_admission_settings_mode', 'CHECK ((admission_mode = ANY (ARRAY[''off''::text, ''report''::text])))')
        ) AS want (rel, con, def)
        WHERE NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_constraint c
            WHERE c.conrelid = to_regclass('public.' || want.rel) AND c.conname = want.con AND pg_get_constraintdef(c.oid) = want.def)
    ) OR EXISTS (
        SELECT 1 FROM pg_catalog.pg_class c WHERE c.oid IN (to_regclass('public.seller_admissions'), to_regclass('public.seller_admission_settings'))
          AND (c.relkind <> 'r' OR c.relpersistence <> 'p' OR c.relrowsecurity OR c.relforcerowsecurity)
    ) OR EXISTS (
        -- Always asked: an index of either name on another table would have kept 303's from being made.
        SELECT 1 FROM (VALUES
            ('ux_seller_admissions_live_key', true, 'CREATE UNIQUE INDEX ux_seller_admissions_live_key ON public.seller_admissions USING btree (selling_domain, brand_key, market) WHERE (withdrawn_at IS NULL)'),
            ('ix_seller_admissions_live_exclusions', false, 'CREATE INDEX ix_seller_admissions_live_exclusions ON public.seller_admissions USING btree (selling_domain, brand_key) WHERE ((tier = ''excluded''::text) AND (withdrawn_at IS NULL))')
        ) AS want (idx, uniq, def)
        WHERE NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_index x
            WHERE x.indexrelid = to_regclass('public.' || want.idx) AND x.indrelid = to_regclass('public.seller_admissions')
              AND x.indisunique = want.uniq AND x.indisvalid AND x.indisready
              AND (NOT records_there OR pg_get_indexdef(x.indexrelid) = want.def))
    ) THEN
        RAISE EXCEPTION 'migration 303 found a seller_admissions, seller_admission_settings or one of their indexes that is not the one it makes; the tables were not changed';
    END IF;

    INSERT INTO public.seller_admission_settings (id) VALUES (TRUE) ON CONFLICT (id) DO NOTHING;

    DROP TRIGGER IF EXISTS seller_admissions_never_deleted ON public.seller_admissions;
    CREATE TRIGGER seller_admissions_never_deleted
        BEFORE DELETE OR TRUNCATE ON public.seller_admissions
        FOR EACH STATEMENT EXECUTE FUNCTION public.refuse_seller_admission_delete();

    DROP TRIGGER IF EXISTS seller_admission_settings_never_deleted ON public.seller_admission_settings;
    CREATE TRIGGER seller_admission_settings_never_deleted
        BEFORE DELETE OR TRUNCATE ON public.seller_admission_settings
        FOR EACH STATEMENT EXECUTE FUNCTION public.refuse_seller_admission_delete();

    PERFORM pg_catalog.set_config('quote_all_identifiers', session_quoting, true);
    PERFORM pg_catalog.set_config('lock_timeout', session_timeout, true);
    PERFORM pg_catalog.set_config('search_path', session_path, true);
END
$tables$;

-- ── seller_exclusion_for_row(domain, brand, market, merchant_id) ─────────────────────────────────────────
-- The id of the live `excluded` record covering a stored row, or NULL. The row's domain decides when it
-- has a registrable domain; a row whose domain is missing or yields none is looked up by its merchant id
-- among the ids a record covers (S6). Brand: the row's key or the wildcard. Market: the row's market or
-- the wildcard. Several matches: the lowest id, so the answer never depends on a plan.
CREATE OR REPLACE FUNCTION public.seller_exclusion_for_row(
    p_domain pg_catalog.text, p_brand pg_catalog.text, p_market pg_catalog.text, p_merchant_id pg_catalog.text
) RETURNS pg_catalog.int8
LANGUAGE sql STABLE PARALLEL SAFE
SET search_path = pg_catalog, public, pg_temp SET standard_conforming_strings = on SET row_security = off
AS $fn$
    SELECT a.id
    FROM (SELECT public.seller_registrable_domain(p_domain) AS domain_key,
                 coalesce(public.seller_brand_key(p_brand), '*') AS brand_key,
                 coalesce(upper(btrim(p_market)), '*') AS market
          OFFSET 0) k  -- OFFSET 0: the keys are worked out once, not again for every record
    CROSS JOIN public.seller_admissions a
    WHERE a.tier = 'excluded'
      AND a.withdrawn_at IS NULL
      AND CASE
            WHEN k.domain_key IS NOT NULL THEN a.selling_domain = k.domain_key
            ELSE p_merchant_id IS NOT NULL AND p_merchant_id = ANY (a.covered_merchant_ids)
          END
      AND a.brand_key IN (k.brand_key, '*')
      AND a.market IN (k.market, '*')
    ORDER BY a.id
    LIMIT 1
$fn$;

"""Migration 303 (ADR-033 phase 1: the seller admission record and its keys) on the PRODUCTION dialect.

Picked up by .github/workflows/postgres-dialect-gate.yml through the `tests/test_*_postgres.py` glob. What only
Postgres can show:

  * MIGRATION 303 IS THE ONLY BUILDER. The tables have no startup heal; the schema production gets is exactly
    this file, applied the way the migration runner splits it. It applies twice, and its down file reverts it.
  * EVERY CHECK, one bad field at a time, including "an exclusion carries the wildcard market" (Amendment 3
    item 1) and the setting refusing 'enforce_new'. One live record per key. DELETE and TRUNCATE refused.
  * THE SQL KEY FUNCTIONS agree with every case in tests/fixtures/seller_admission_key_cases_v1.json, the file
    the Python copies are held to by tests/test_seller_admission_keys.py.
  * seller_exclusion_for_row: domain, merchant-id fallback, brand wildcard, market wildcard, withdrawn records
    ignored, lowest id first.
  * A writer's search_path and temp tables do not change the answers, and a real pg_dump and pg_restore bring
    every record, constraint and trigger back.
  * The exclusion write's own statements, and its key check against the SQL copies (Amendment 3 item 7).

WHAT CI RUNS, AND WHAT IT DOES NOT. CI runs this module on ONE database, with the job's own locale: the dialect gate
on Postgres 15 and the restore check (.github/workflows/postgres-17-restore-check.yml) on 17, both en_US. Neither makes
a C-locale database. The C-locale run is by hand (create the database with LC_COLLATE and LC_CTYPE 'C' and point
DATABASE_URL at it); the C-collated-input test below covers the part of it a single en_US database can.

This suite drops and rebuilds migration 303's objects, so it runs only against a throwaway database:

    DATABASE_URL=postgresql://postgres@localhost:5432/pivota_seller_admission_m1_test \\
        .venv/bin/python -m pytest tests/test_seller_admission_m1_postgres.py

THIS MODULE MUST NOT IMPORT `main` (the gate runs every `*_postgres.py` in one process).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")

pytestmark = pytest.mark.skipif(
    not _IS_PG,
    reason="needs a Postgres DATABASE_URL: this is the production-dialect gate; see the module docstring",
)

_REPO = Path(__file__).resolve().parents[1]
_MIGRATION = _REPO / "db/migrations/303_seller_admissions.sql"
_DOWN = _REPO / "db/migrations/down/303_seller_admissions_down.sql"
# Migration 304 alters this table and drops the default of its `origin` column. The exclusion write's statements name
# origin, so they run against 303 then 304 (fixture m304), the schema production gets; everything else here is 303's
# own. 304's own rules are tests/test_seller_live_admission_postgres.py's.
_M304 = _REPO / "db/migrations/304_seller_admissions_agent_rows.sql"
_M304_DOWN = _REPO / "db/migrations/down/304_seller_admissions_agent_rows_down.sql"
_M307_DOWN = _REPO / "db/migrations/down/307_seller_exclusion_mark_down.sql"
_CASES = json.loads((_REPO / "tests/fixtures/seller_admission_key_cases_v1.json").read_text(encoding="utf-8"))
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_")
_FUNCTIONS = ("seller_registrable_domain", "seller_registrable_domain_step", "seller_brand_key",
              "seller_brand_key_step", "seller_exclusion_for_row", "refuse_seller_admission_delete")


def _assert_throwaway_database() -> None:
    dbname = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not any(marker in dbname for marker in _SAFE_DB_MARKERS):
        pytest.skip(f"refusing to drop migration 303's tables in database {dbname!r}: throwaway databases only")


async def _apply(path: Path) -> None:
    from db.database import database
    from db.sql_migrations import split_statements

    for statement in split_statements(path.read_text("utf-8")):
        await database.execute(statement)


#: What the down file needs to be told before it destroys records.
_DESTROY = "SET LOCAL pivota.destroy_seller_admissions = 'yes'"


async def _revert(db) -> None:
    """The down file, told to destroy the records. One transaction, so both statements share a connection."""
    async with db.transaction():
        await db.execute(_DESTROY)
        await db.execute(_DOWN.read_text("utf-8"))


async def _drop_all(db) -> None:
    """303's and 304's objects, whatever rows they hold (the down files refuse to lose records; this is a throwaway
    database), then both down files, 304's first."""
    await db.execute("DROP TABLE IF EXISTS public.seller_admission_seller_clears, public.seller_admissions, "
                     "public.seller_admission_settings CASCADE")
    await db.execute(_M304_DOWN.read_text("utf-8"))
    await _revert(db)


@pytest.fixture
async def m303():
    """Migration 303, freshly applied on a database that holds neither it nor 304 (the never-deleted trigger refuses
    the DELETE a fixture would otherwise use), and dropped again afterwards."""
    from db.database import database

    _assert_throwaway_database()
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    await _apply(_M307_DOWN)  # phase 1 P3's marks reference these tables, so its down file runs first
    await _drop_all(database)
    await _apply(_MIGRATION)
    yield database
    await _drop_all(database)
    if not was_connected and database.is_connected:
        await database.disconnect()


@pytest.fixture
async def m304(m303):
    """Migration 304 on top, as production will have it."""
    await _apply(_M304)
    yield m303


async def _insert(db, *, domain="examplestore.test", brand="brand alpha", market="*", tier="excluded",
                  merchants=None, evidence="[]", **extra) -> int:
    columns = {
        "selling_domain": domain, "brand_key": brand, "market": market, "tier": tier,
        "covered_merchant_ids": merchants or [], "evidence": evidence, **extra,
    }
    names = ", ".join(columns)
    params = ", ".join(
        "CAST(:evidence AS JSONB)" if k == "evidence" else
        "CAST(:covered_merchant_ids AS TEXT[])" if k == "covered_merchant_ids" else
        f":{k}"
        for k in columns
    )
    return int(await db.fetch_val(f"INSERT INTO seller_admissions ({names}) VALUES ({params}) RETURNING id", columns))


async def _refused_by(db, constraint: str, **fields) -> None:
    with pytest.raises(Exception) as caught:
        await _insert(db, **fields)
    assert constraint in str(caught.value), str(caught.value)


# ── the migration ────────────────────────────────────────────────────────────────────────────────────────


async def test_the_migration_builds_the_declared_columns_and_applies_twice(m303):
    await _apply(_MIGRATION)  # a second apply is a no-op, not an error
    rows = await m303.fetch_all(
        "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'seller_admissions' ORDER BY ordinal_position")
    assert [(r["column_name"], r["data_type"], r["is_nullable"]) for r in rows] == [
        ("id", "bigint", "NO"),
        ("selling_domain", "text", "NO"),
        ("brand_key", "text", "NO"),
        ("market", "text", "NO"),
        ("tier", "text", "NO"),
        ("covered_merchant_ids", "ARRAY", "NO"),
        ("evidence", "jsonb", "NO"),
        ("reviewer", "text", "YES"),
        ("owner_go_ref", "text", "YES"),
        ("decided_at", "timestamp with time zone", "YES"),
        ("expires_at", "timestamp with time zone", "YES"),
        ("withdrawn_at", "timestamp with time zone", "YES"),
        ("withdrawn_by", "text", "YES"),
        ("withdraw_reason", "text", "YES"),
        ("withdraw_owner_go_ref", "text", "YES"),
        ("created_at", "timestamp with time zone", "NO"),
        ("updated_at", "timestamp with time zone", "NO"),
    ]
    settings = await m303.fetch_all("SELECT id, admission_mode, cutoff_at, marking FROM seller_admission_settings")
    assert [dict(r) for r in settings] == [{"id": True, "admission_mode": "off", "cutoff_at": None, "marking": False}]


async def test_the_key_functions_are_immutable_and_the_lookup_stable(m303):
    rows = await m303.fetch_all(
        "SELECT proname, CAST(provolatile AS TEXT) AS provolatile FROM pg_proc WHERE proname IN "
        "('seller_registrable_domain', 'seller_registrable_domain_step', 'seller_brand_key', "
        "'seller_brand_key_step', 'seller_exclusion_for_row')")
    assert {r["proname"]: r["provolatile"] for r in rows} == {
        "seller_registrable_domain": "i", "seller_registrable_domain_step": "i", "seller_brand_key": "i",
        "seller_brand_key_step": "i", "seller_exclusion_for_row": "s"}


async def test_the_key_functions_lower_case_with_icu_whatever_the_database_locale(m303):
    """Amendment 3 item 7 with ICU: the key does not follow this database's LC_CTYPE. On a C-locale database lower()
    alone leaves every non-ASCII letter as it is; CI's database is en_US, so that case is a run by hand (see the
    module docstring) and the next test covers it with C-collated input."""
    row = await m303.fetch_one(
        "SELECT seller_brand_key('\u0411\u0440\u0435\u043d\u0434') AS cyrillic, "
        "seller_brand_key('\u0391\u039b\u03a6\u0391\u03a3') AS greek, "
        "lower('\u0411' COLLATE \"und-x-icu\") AS probe")
    assert dict(row) == {"cyrillic": "\u0431\u0440\u0435\u043d\u0434", "greek": "\u03b1\u03bb\u03c6\u03b1\u03c2",
                         "probe": "\u0431"}


async def test_the_icu_collation_inside_does_the_lower_casing_even_on_c_collated_input(m303):
    """CI's gate database is en_US, where lower() would lower these letters without ICU too. An input collated "C"
    makes lower() leave them unless the function's own COLLATE "und-x-icu" decides, so a regression that drops it
    fails here on any database, not only on a C-locale one. Expected values are the Python copy's."""
    from services.seller_admission.brand_key import seller_brand_key as py_brand_key
    from services.seller_admission.domain import seller_registrable_domain as py_domain

    brand, host = "\u0391\u039b\u03a6\u0391\u03a3 \u0411\u0440\u0435\u043d\u0434", "EXAMPLE\u212aIT.example"  # the Kelvin sign lowers to k
    row = await m303.fetch_one(
        'SELECT seller_brand_key(CAST(:b AS TEXT) COLLATE "C") AS brand_key, '
        'seller_registrable_domain(CAST(:h AS TEXT) COLLATE "C") AS domain_key, '
        'lower(CAST(:b AS TEXT) COLLATE "C") = CAST(:b AS TEXT) AS c_leaves_it', {"b": brand, "h": host})
    assert row["c_leaves_it"] is True, "precondition: a C-collated lower() leaves these letters"
    assert row["brand_key"] == py_brand_key(brand) == "\u03b1\u03bb\u03c6\u03b1\u03c2 \u0431\u0440\u0435\u043d\u0434"
    assert row["domain_key"] == py_domain(host) == "examplekit.example"


async def test_without_icu_no_table_is_made_even_by_a_caller_that_goes_on_past_the_error(m303):
    """Every statement is sent by itself and errors are passed over, as plain psql does. The collation's name stands in
    for a server without ICU. What is left is the key functions, and a second, proper apply then builds everything."""
    from db.sql_migrations import split_statements

    import asyncpg

    await _revert(m303)
    conn = await asyncpg.connect(DATABASE_URL)
    errors = []
    try:
        for statement in split_statements(_MIGRATION.read_text("utf-8").replace("'und-x-icu'", "'not-on-this-server'")):
            try:
                await conn.execute(statement)
            except asyncpg.PostgresError as exc:
                errors.append(str(exc))
    finally:
        await conn.close()
    assert len(errors) == 2 and "needs the ICU collation" in errors[0]
    assert "seller_admissions" in errors[1]  # the lookup reads the table that is not there
    assert await m303.fetch_val("SELECT count(*) FROM pg_class WHERE relname LIKE 'seller_admission%'") == 0
    await _apply(_MIGRATION)
    assert await m303.fetch_val("SELECT count(*) FROM seller_admission_settings") == 1


async def test_the_down_file_reverts_it(m303):
    await _insert(m303)
    await _revert(m303)
    tables = await m303.fetch_all(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema() "
        "AND table_name IN ('seller_admissions', 'seller_admission_settings')")
    assert tables == []
    functions = await m303.fetch_all(
        "SELECT proname FROM pg_proc WHERE proname = ANY(CAST(:names AS TEXT[]))", {"names": list(_FUNCTIONS)})
    assert functions == []
    await _apply(_MIGRATION)  # and it builds again from nothing
    assert int(await m303.fetch_val("SELECT COUNT(*) FROM seller_admissions")) == 0


# ── the stored functions, as the database holds them ─────────────────────────────────────────────────────


_PINS = ["search_path=pg_catalog, public, pg_temp", "standard_conforming_strings=on", "row_security=off"]


@pytest.mark.parametrize("name", _FUNCTIONS)
async def test_the_function_the_database_holds(m303, name):
    """From the catalogue, whatever wrote it: one function of the name, in public, the file's body, pinned, invoker's
    rights, the volatility the file says, the table's owner."""
    from test_seller_admission_sql_names import body_problems

    rows = await m303.fetch_all(
        "SELECT p.proconfig, p.prosrc, p.prosecdef, CAST(p.provolatile AS TEXT) AS volatile, p.proisstrict AS strict, "
        "CAST(p.proparallel AS TEXT) AS parallel, CAST(l.lanname AS TEXT) AS lang, p.proowner, CAST(n.nspname AS TEXT) AS schema, "
        "(SELECT relowner FROM pg_class WHERE oid = CAST('public.seller_admissions' AS regclass)) AS table_owner "
        "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace JOIN pg_language l ON l.oid = p.prolang "
        "WHERE p.proname = :name", {"name": name})
    assert [r["schema"] for r in rows] == ["public"]
    row = rows[0]
    assert list(row["proconfig"] or []) == _PINS
    assert (row["prosecdef"], row["proowner"]) == (False, row["table_owner"])
    assert (row["lang"], row["volatile"], row["strict"], row["parallel"]) == {
        "seller_registrable_domain_step": ("plpgsql", "i", True, "s"), "seller_registrable_domain": ("sql", "i", True, "s"),
        "seller_brand_key_step": ("plpgsql", "i", True, "s"), "seller_brand_key": ("sql", "i", True, "s"),
        "seller_exclusion_for_row": ("sql", "s", False, "s"), "refuse_seller_admission_delete": ("plpgsql", "v", False, "u"),
    }[name]
    written = re.search(r"CREATE OR REPLACE FUNCTION public\.%s\(.*?AS \$fn\$(.*?)\$fn\$;" % name,
                        _MIGRATION.read_text("utf-8"), re.S).group(1)
    assert row["prosrc"] == written
    assert body_problems(name, row["prosrc"]) == []


async def test_nothing_is_granted_and_nothing_is_switched_off(m303):
    """Tables: only the owner, and nothing to PUBLIC. Functions: Postgres's default (a trigger runs as the writing role,
    so that role must be able to call them). Triggers enabled, plain logged tables, no row security."""
    tables = await m303.fetch_all(
        "SELECT CAST(relname AS TEXT) AS relname, CAST(relkind AS TEXT) AS kind, CAST(relpersistence AS TEXT) AS persistence, "
        "relrowsecurity, relforcerowsecurity, CAST(relacl AS TEXT) AS acl FROM pg_class WHERE relnamespace = "
        "CAST('public' AS regnamespace) AND relname LIKE 'seller_admission%' AND relkind IN ('r', 'S') ORDER BY 1")
    assert [tuple(r.values()) if hasattr(r, "values") else tuple(r) for r in map(dict, tables)] == [
        ("seller_admission_settings", "r", "p", False, False, None), ("seller_admissions", "r", "p", False, False, None),
        ("seller_admissions_id_seq", "S", "p", False, False, None)]
    functions = await m303.fetch_all("SELECT CAST(proacl AS TEXT) AS acl FROM pg_proc WHERE proname = ANY(CAST(:n AS TEXT[]))",
                                     {"n": list(_FUNCTIONS)})
    assert [r["acl"] for r in functions] == [None] * len(_FUNCTIONS)
    columns = await m303.fetch_all("SELECT attname FROM pg_attribute WHERE attacl IS NOT NULL AND attrelid IN "
                                   "(CAST('public.seller_admissions' AS regclass), CAST('public.seller_admission_settings' AS regclass))")
    assert columns == []
    enabled = await m303.fetch_all("SELECT CAST(tgenabled AS TEXT) AS e FROM pg_trigger WHERE tgname LIKE 'seller_admission%'")
    assert [r["e"] for r in enabled] == ["O", "O"]
    others = await m303.fetch_all("SELECT 1 FROM pg_default_acl")
    assert others == []


async def test_every_expression_the_tables_store_is_written_out_under_an_empty_path(m303):
    """Constraints, defaults, index keys and predicates, triggers: what Postgres prints when nothing is on the path is
    what it resolved. Only the two CHECKs that call a function are NOT VALID."""
    import asyncpg

    conn = await asyncpg.connect(DATABASE_URL)
    tables = "('public.seller_admissions'::pg_catalog.regclass, 'public.seller_admission_settings'::pg_catalog.regclass)"
    try:
        await conn.execute("SET search_path = ''")
        constraints = {r[0]: (r[1], r[2]) for r in await conn.fetch(
            f"SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conrelid IN {tables}")}
        defaults = {r[0]: r[1] for r in await conn.fetch(
            "SELECT c.relname || '.' || a.attname, pg_get_expr(d.adbin, d.adrelid) FROM pg_attrdef d JOIN pg_attribute a "
            f"ON a.attrelid = d.adrelid AND a.attnum = d.adnum JOIN pg_class c ON c.oid = d.adrelid WHERE c.oid IN {tables}")}
        indexes = {r[0] for r in await conn.fetch(f"SELECT pg_get_indexdef(indexrelid) FROM pg_index WHERE indrelid IN {tables}")}
        triggers = {r[0] for r in await conn.fetch(
            f"SELECT pg_get_triggerdef(oid) FROM pg_trigger WHERE NOT tgisinternal AND tgrelid IN {tables}")}
        strangers = await conn.fetch(f"""
            SELECT DISTINCT d.refclassid::regclass::text, d.refobjid FROM pg_depend d
            WHERE (d.classid, d.objid) IN (
                SELECT 'pg_constraint'::regclass, oid FROM pg_constraint WHERE conrelid IN {tables}
                UNION ALL SELECT 'pg_attrdef'::regclass, oid FROM pg_attrdef WHERE adrelid IN {tables}
                UNION ALL SELECT 'pg_class'::regclass, indexrelid FROM pg_index WHERE indrelid IN {tables}
                UNION ALL SELECT 'pg_class'::regclass, c.oid FROM pg_class c WHERE c.oid IN {tables})
              AND (   (d.refclassid = 'pg_operator'::regclass)
                   OR (d.refclassid = 'pg_type'::regclass)
                   OR (d.refclassid = 'pg_collation'::regclass AND d.refobjid <> 100)
                   OR (d.refclassid = 'pg_proc'::regclass AND d.refobjid NOT IN (
                        SELECT p.oid FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace
                          AND p.proname IN ('seller_registrable_domain', 'seller_brand_key'))))""")
    finally:
        await conn.close()
    assert constraints == {
        "seller_admissions_pkey": ("PRIMARY KEY (id)", True),
        "seller_admission_settings_pkey": ("PRIMARY KEY (id)", True),
        "ck_seller_admission_settings_mode": ("CHECK ((admission_mode = ANY (ARRAY['off'::text, 'report'::text])))", True),
        "ck_seller_admission_settings_one_row": ("CHECK (id)", True),
        "ck_seller_admissions_brand_key_nonempty": ("CHECK ((brand_key <> ''::text))", True),
        "ck_seller_admissions_brand_key_normal_form": (
            "CHECK (((brand_key = '*'::text) OR (NOT (brand_key IS DISTINCT FROM public.seller_brand_key(brand_key))))) NOT VALID", False),
        "ck_seller_admissions_domain_is_registrable": (
            "CHECK ((NOT (selling_domain IS DISTINCT FROM public.seller_registrable_domain(selling_domain)))) NOT VALID", False),
        "ck_seller_admissions_evidence_is_array": ("CHECK ((jsonb_typeof(evidence) = 'array'::text))", True),
        "ck_seller_admissions_excluded_every_market": ("CHECK (((tier <> 'excluded'::text) OR (market = '*'::text)))", True),
        "ck_seller_admissions_market": ("CHECK (((market = '*'::text) OR (market ~ '^[A-Z]{2}$'::text)))", True),
        "ck_seller_admissions_tier": (
            "CHECK ((tier = ANY (ARRAY['brand_own'::text, 'authorised'::text, 'verified_retailer'::text, "
            "'established'::text, 'unverified'::text, 'excluded'::text])))", True),
        "ck_seller_admissions_wildcard_brand_tier": (
            "CHECK (((brand_key <> '*'::text) OR (tier = ANY (ARRAY['excluded'::text, 'established'::text]))))", True),
        "ck_seller_admissions_withdrawal_complete": (
            "CHECK (((withdrawn_at IS NULL) OR ((withdrawn_by IS NOT NULL) AND (withdraw_reason IS NOT NULL))))", True),
    }
    assert defaults == {
        "seller_admissions.id": "nextval('public.seller_admissions_id_seq'::regclass)",
        "seller_admissions.covered_merchant_ids": "'{}'::text[]", "seller_admissions.evidence": "'[]'::jsonb",
        "seller_admissions.created_at": "CURRENT_TIMESTAMP", "seller_admissions.updated_at": "CURRENT_TIMESTAMP",
        "seller_admission_settings.id": "true", "seller_admission_settings.admission_mode": "'off'::text",
        "seller_admission_settings.marking": "false", "seller_admission_settings.updated_at": "CURRENT_TIMESTAMP"}
    assert indexes == {
        "CREATE UNIQUE INDEX seller_admissions_pkey ON public.seller_admissions USING btree (id)",
        "CREATE UNIQUE INDEX seller_admission_settings_pkey ON public.seller_admission_settings USING btree (id)",
        "CREATE UNIQUE INDEX ux_seller_admissions_live_key ON public.seller_admissions USING btree "
        "(selling_domain, brand_key, market) WHERE (withdrawn_at IS NULL)",
        "CREATE INDEX ix_seller_admissions_live_exclusions ON public.seller_admissions USING btree "
        "(selling_domain, brand_key) WHERE ((tier = 'excluded'::text) AND (withdrawn_at IS NULL))"}
    assert triggers == {
        f"CREATE TRIGGER {t}_never_deleted BEFORE DELETE OR TRUNCATE ON public.{t} FOR EACH STATEMENT "
        "EXECUTE FUNCTION public.refuse_seller_admission_delete()" for t in ("seller_admissions", "seller_admission_settings")}
    # Dependencies on pg_catalog's own objects are not recorded, so any of these is somebody else's object.
    assert strangers == []


# ── settings that would change an answer ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("where", ["session", "database"])
async def test_the_keys_do_not_follow_standard_conforming_strings(m303, where):
    """plpgsql reads a body's literals under the session's setting, once per connection: off used to strip every 'r'
    and 'tm', and to go on doing so on that connection after the setting was put back."""
    import asyncpg

    record = await _insert(m303, merchants=["m-1"])
    admin, conn = await asyncpg.connect(DATABASE_URL), None
    name = await admin.fetchval("SELECT current_database()")
    try:
        if where == "database":
            await admin.execute(f'ALTER DATABASE "{name}" SET standard_conforming_strings = off')
        conn = await asyncpg.connect(DATABASE_URL)
        if where == "session":
            await conn.execute("SET standard_conforming_strings = off")
        assert await conn.fetchval("SHOW standard_conforming_strings") == "off", "precondition"
        for _ in range(2):
            answer = dict(await conn.fetchrow(_ANSWERS))
            assert answer == {"domain_key": "examplestore.test", "brand_key": "brand alpha", "by_domain": record,
                              "by_merchant": record, "none": None}
            assert await conn.fetchval("SELECT public.seller_brand_key('Rtm (R) Tart (TM)')") == "rtm tart"
            assert await conn.fetchval("SELECT public.seller_registrable_domain('a.b.co.uk')") == "b.co.uk"
            await conn.execute("SET standard_conforming_strings = on")
    finally:
        await admin.execute(f'ALTER DATABASE "{name}" RESET standard_conforming_strings')
        await admin.close()
        if conn is not None:
            await conn.close()


async def test_the_migration_builds_the_same_thing_with_standard_conforming_strings_off(m303):
    import asyncpg

    conn = await asyncpg.connect(DATABASE_URL)
    try:
        before = await _contents(conn)
        await _revert(m303)
        await conn.execute("SET standard_conforming_strings = off")
        await conn.execute("SET escape_string_warning = off")
        await conn.execute(_MIGRATION.read_text("utf-8"))
        await conn.execute("SET standard_conforming_strings = on")
        after = await _contents(conn)
        before.pop("settings"), after.pop("settings")
        assert after == before
    finally:
        await conn.close()


async def test_row_security_is_an_error_and_never_an_empty_answer(m303):
    """FORCE ROW LEVEL SECURITY, no policy, and an owner who is not a superuser: every row is invisible to them. The
    lookup would answer "not excluded" and the down file would see nothing to lose."""
    import asyncpg

    role = f"m303_owner_{os.getpid()}"
    await _insert(m303, merchants=["m-1"])
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        await conn.execute(f"DROP ROLE IF EXISTS {role}")
        await conn.execute(f"CREATE ROLE {role}; GRANT USAGE, CREATE ON SCHEMA public TO {role}")
        for table in ("seller_admissions", "seller_admission_settings"):
            await conn.execute(f"ALTER TABLE public.{table} OWNER TO {role}; ALTER TABLE public.{table} ENABLE ROW LEVEL "
                               f"SECURITY; ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
        await conn.execute(f"SET ROLE {role}")
        assert await conn.fetchval("SELECT count(*) FROM public.seller_admissions") == 0, "precondition"
        with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
            await conn.fetchval("SELECT public.seller_exclusion_for_row('examplestore.test', 'Brand Alpha', 'US', NULL)")
        with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
            await conn.execute(_DOWN.read_text("utf-8"))
        await conn.execute("RESET ROLE")
        assert await conn.fetchval("SELECT count(*) FROM public.seller_admissions") == 1
        assert await conn.fetchval("SHOW row_security") == "on"
    finally:
        await conn.execute("RESET ROLE")
        for table in ("seller_admissions", "seller_admission_settings"):
            await conn.execute(f"ALTER TABLE IF EXISTS public.{table} OWNER TO CURRENT_USER")
        await conn.execute(f"DROP OWNED BY {role}; DROP ROLE {role}")
        await conn.close()


# ── the length guards (both copies) ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("value", [
    "x" * 249 + ".com", "x" * 250 + ".com", "https://www." + "x" * 249 + ".com/", "https://www." + "x" * 250 + ".com/",
    "https://www.examplestore.test/products/" + "p" * 500_000 + "?q=" + "@" * 1000,
    "https://" + "u" * 1100 + "@examplestore.test:443/", "https://" + "u" * 900 + "@examplestore.test:443/",
    "u" * 1006 + "@examplestore.test", "u" * 1005 + "@examplestore.test", "u" * 1007 + "@examplestore.test",
    "a" * 64_000 + ".com", "https://" + "a." * 32_000 + "com/", "@" * 64_000 + "examplestore.test",
], ids=lambda v: f"{v[:12]}.. {len(v)}")
async def test_the_length_guards_agree_with_the_python_copy_and_bound_the_work(m303, value):
    import time

    from services.seller_admission.domain import seller_registrable_domain as py_domain

    start = time.perf_counter()
    assert await m303.fetch_val("SELECT seller_registrable_domain(:v)", {"v": value}) == py_domain(value)
    assert time.perf_counter() - start < 2.0


# ── a table that is already there ────────────────────────────────────────────────────────────────────────


_LIVE_KEY = "ux_seller_admissions_live_key"
_NOT_THE_ONE = {
    "a column gone": "ALTER TABLE public.seller_admissions DROP COLUMN reviewer",
    "a column nullable": "ALTER TABLE public.seller_admissions ALTER COLUMN market DROP NOT NULL",
    "a column of another type": "ALTER TABLE public.seller_admissions ALTER COLUMN reviewer TYPE varchar(9)",
    "id with no default": "ALTER TABLE public.seller_admissions ALTER COLUMN id DROP DEFAULT",
    "evidence with another default": "ALTER TABLE public.seller_admissions ALTER COLUMN evidence SET DEFAULT '{}'",
    "a CHECK gone": "ALTER TABLE public.seller_admissions DROP CONSTRAINT ck_seller_admissions_tier",
    "a CHECK that checks nothing": "ALTER TABLE public.seller_admissions DROP CONSTRAINT ck_seller_admissions_tier, "
                                   "ADD CONSTRAINT ck_seller_admissions_tier CHECK (true)",
    "the domain CHECK (true)": "ALTER TABLE public.seller_admissions DROP CONSTRAINT ck_seller_admissions_domain_is_registrable, "
                               "ADD CONSTRAINT ck_seller_admissions_domain_is_registrable CHECK (true) NOT VALID",
    "the brand CHECK gone": "ALTER TABLE public.seller_admissions DROP CONSTRAINT ck_seller_admissions_brand_key_normal_form",
    "the CHECKs validated": "ALTER TABLE public.seller_admissions VALIDATE CONSTRAINT ck_seller_admissions_domain_is_registrable",
    "no primary key": "ALTER TABLE public.seller_admissions DROP CONSTRAINT seller_admissions_pkey",
    "another primary key": "ALTER TABLE public.seller_admissions DROP CONSTRAINT seller_admissions_pkey, "
                           "ADD CONSTRAINT seller_admissions_pkey PRIMARY KEY (id, tier)",
    "unlogged": "ALTER TABLE public.seller_admissions SET UNLOGGED",
    "row security": "ALTER TABLE public.seller_admissions ENABLE ROW LEVEL SECURITY",
    "forced row security": "ALTER TABLE public.seller_admission_settings FORCE ROW LEVEL SECURITY",
    "a live key that is not unique": f"DROP INDEX public.{_LIVE_KEY}; CREATE INDEX {_LIVE_KEY} ON public.seller_admissions "
                                     "(selling_domain, brand_key, market) WHERE withdrawn_at IS NULL",
    "a live key on fewer columns": f"DROP INDEX public.{_LIVE_KEY}; CREATE UNIQUE INDEX {_LIVE_KEY} ON public.seller_admissions "
                                   "(id) WHERE withdrawn_at IS NULL",
    "a live key on another table": f"DROP INDEX public.{_LIVE_KEY}; CREATE TABLE public.m303_marked (a text, b text, c text); "
                                   f"CREATE UNIQUE INDEX {_LIVE_KEY} ON public.m303_marked (a, b, c)",
    "no live key": f"DROP INDEX public.{_LIVE_KEY}; CREATE TABLE public.m303_marked (a text); "
                   f"CREATE INDEX {_LIVE_KEY} ON public.m303_marked (a)",
    "the exclusions index without its predicate": "DROP INDEX public.ix_seller_admissions_live_exclusions; CREATE INDEX "
                   "ix_seller_admissions_live_exclusions ON public.seller_admissions (selling_domain, brand_key)",
    "settings: a column gone": "ALTER TABLE public.seller_admission_settings DROP COLUMN cutoff_at",
    "settings: marking defaults on": "ALTER TABLE public.seller_admission_settings ALTER COLUMN marking SET DEFAULT true",
    "settings: the mode CHECK gone": "ALTER TABLE public.seller_admission_settings DROP CONSTRAINT ck_seller_admission_settings_mode",
    "only the records there, and wrong": "DROP TABLE public.seller_admission_settings; ALTER TABLE public.seller_admissions "
                                        "DROP CONSTRAINT ck_seller_admissions_tier",
    "only the records there, a column of another type": "DROP TABLE public.seller_admission_settings; ALTER TABLE "
                                                        "public.seller_admissions ALTER COLUMN reviewer TYPE varchar(9)",
    "only the records there, id with no default": "DROP TABLE public.seller_admission_settings; ALTER TABLE "
                                                  "public.seller_admissions ALTER COLUMN id DROP DEFAULT",
    "only the settings there, a column of another type": "DROP TABLE public.seller_admissions; ALTER TABLE "
                                                         "public.seller_admission_settings ALTER COLUMN updated_by TYPE varchar(9)",
    "only the settings there, the mode CHECK gone": "DROP TABLE public.seller_admissions; ALTER TABLE "
                                                    "public.seller_admission_settings DROP CONSTRAINT ck_seller_admission_settings_mode",
    "only the records there, the live key not unique": "DROP TABLE public.seller_admission_settings; "
                                                       f"DROP INDEX public.{_LIVE_KEY}; CREATE INDEX {_LIVE_KEY} ON public.seller_admissions "
                                                       "(selling_domain, brand_key, market) WHERE withdrawn_at IS NULL",
    "settings: more than one row allowed": "ALTER TABLE public.seller_admission_settings DROP CONSTRAINT ck_seller_admission_settings_one_row, "
                                           "ADD CONSTRAINT ck_seller_admission_settings_one_row CHECK (true)",
}


@pytest.mark.parametrize("change", list(_NOT_THE_ONE))
async def test_303_refuses_a_table_of_its_name_that_is_not_the_one_it_makes(m303, change):
    """And changes nothing in the tables. (The functions have been replaced by then: each is its own statement.)"""
    import asyncpg

    record = await _insert(m303)
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        await conn.execute("DROP TABLE IF EXISTS public.m303_marked")
        await conn.execute(_NOT_THE_ONE[change])
        before = await _contents(conn) if not change.startswith("only the ") else None
        with pytest.raises(asyncpg.RaiseError, match="is not the one it makes; the tables were not changed"):
            await conn.execute(_MIGRATION.read_text("utf-8"))
        if before is not None:
            assert await _contents(conn) == before
        else:
            gone = "seller_admission_settings" if change.startswith("only the records") else "seller_admissions"
            assert await conn.fetchval("SELECT to_regclass('public.' || $1::text) IS NULL", gone), "nor was the missing one made"
        if not change.startswith("only the settings"):
            assert await conn.fetchval("SELECT id FROM public.seller_admissions") == record
    finally:
        await conn.execute("DROP TABLE IF EXISTS public.m303_marked")
        await conn.execute("ALTER TABLE IF EXISTS public.seller_admission_settings NO FORCE ROW LEVEL SECURITY; "
                           "ALTER TABLE IF EXISTS public.seller_admissions DISABLE ROW LEVEL SECURITY")
        await conn.close()


async def test_303_applies_again_in_a_session_that_quotes_every_identifier(m303):
    """quote_all_identifiers changes how Postgres prints a definition, which is what the re-run compares."""
    import asyncpg

    record = await _insert(m303)
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        await conn.execute("SET quote_all_identifiers = on")
        async with conn.transaction():
            await conn.execute(_MIGRATION.read_text("utf-8"))
            assert await conn.fetchval("SHOW quote_all_identifiers") == "on"
        assert await conn.fetchval("SELECT id FROM public.seller_admissions") == record
    finally:
        await conn.close()


async def test_303_refuses_a_first_run_when_an_index_of_its_name_is_on_another_table(m303):
    await _revert(m303)
    await m303.execute("CREATE TABLE public.m303_marked (a text)")
    await m303.execute(f"CREATE UNIQUE INDEX {_LIVE_KEY} ON public.m303_marked (a)")
    try:
        with pytest.raises(Exception, match="is not the one it makes"):
            await _apply(_MIGRATION)
        assert await m303.fetch_val("SELECT to_regclass('public.seller_admissions') IS NULL") is True
    finally:
        await m303.execute("DROP TABLE public.m303_marked")
    await _apply(_MIGRATION)


async def test_303_refuses_an_earlier_drafts_tables(m303):
    """Neither draft was applied anywhere shared. Their CHECKs were validated, which is what this stands in for."""
    await m303.execute("ALTER TABLE public.seller_admissions VALIDATE CONSTRAINT ck_seller_admissions_domain_is_registrable")
    await m303.execute("ALTER TABLE public.seller_admissions VALIDATE CONSTRAINT ck_seller_admissions_brand_key_normal_form")
    with pytest.raises(Exception, match="is not the one it makes"):
        await _apply(_MIGRATION)


async def test_six_first_runs_at_once_leave_one_of_everything(m303):
    import asyncio

    import asyncpg

    expected = await asyncpg.connect(DATABASE_URL)
    before = await _contents(expected)
    await _revert(m303)
    conns = [await asyncpg.connect(DATABASE_URL) for _ in range(6)]
    try:
        from db.sql_migrations import split_statements

        block = split_statements(_MIGRATION.read_text("utf-8"))[-2]
        assert "DO $tables$" in block
        for statement in split_statements(_MIGRATION.read_text("utf-8"))[:-2]:
            await expected.execute(statement)
        await asyncio.gather(*(c.execute(block) for c in conns))
        await expected.execute(split_statements(_MIGRATION.read_text("utf-8"))[-1])
        after = await _contents(expected)
        before.pop("settings"), after.pop("settings")
        assert after == before
        assert await expected.fetchval("SELECT count(*) FROM public.seller_admission_settings") == 1
    finally:
        for c in [*conns, expected]:
            await c.close()


async def test_303_applies_again_over_its_own_table_records_and_a_later_column(m303):
    record = await _insert(m303)
    await m303.execute("ALTER TABLE public.seller_admissions ADD COLUMN later TEXT")
    await m303.execute("UPDATE public.seller_admission_settings SET marking = TRUE")
    try:
        await _apply(_MIGRATION)
        assert await m303.fetch_val("SELECT id FROM public.seller_admissions") == record
        assert await m303.fetch_val("SELECT marking FROM public.seller_admission_settings") is True
    finally:
        await m303.execute("ALTER TABLE public.seller_admissions DROP COLUMN later")


# ── the down file refuses ────────────────────────────────────────────────────────────────────────────────

#: Sessions in which a name written short would mean something else. {t}: every table and type the file names.
_SESSIONS = {
    "plain": [],
    "another schema first": ["SET search_path = m303_shadow, public"],
    "another schema ahead of pg_catalog": ["SET search_path = m303_shadow, pg_catalog, public"],
    "empty path": ["SET search_path = ''"],
    "a temp domain": ["CREATE DOMAIN pg_temp.text AS pg_catalog.int4", "CREATE DOMAIN pg_temp.jsonb AS pg_catalog.int4"],
    "temp tables": [f'CREATE TEMP TABLE "{t}" (a pg_catalog.int8)' for t in (
        "seller_admissions", "seller_admission_settings", "text", "name", "oid", "regclass", "bool", "pg_class",
        "pg_attribute", "jsonb", "timestamptz", "int8", "trigger", "_text", "pg_collation", "bigserial")],
}


async def _hostile_schema(conn) -> None:
    """Tables, key functions, catalogue functions and operators of the same names, all answering wrongly."""
    await conn.execute("""
        DROP SCHEMA IF EXISTS m303_shadow CASCADE;
        CREATE SCHEMA m303_shadow;
        CREATE TABLE m303_shadow.seller_admissions (LIKE public.seller_admissions);
        CREATE TABLE m303_shadow.seller_admission_settings (LIKE public.seller_admission_settings);
        CREATE FUNCTION m303_shadow.no(text, text) RETURNS boolean LANGUAGE sql AS $$SELECT false$$;
        CREATE FUNCTION m303_shadow.no(name, name) RETURNS boolean LANGUAGE sql AS $$SELECT false$$;
        CREATE FUNCTION m303_shadow.no(oid, oid) RETURNS boolean LANGUAGE sql AS $$SELECT false$$;
        CREATE OPERATOR m303_shadow.= (LEFTARG = text, RIGHTARG = text, FUNCTION = m303_shadow.no);
        CREATE OPERATOR m303_shadow.= (LEFTARG = name, RIGHTARG = name, FUNCTION = m303_shadow.no);
        CREATE OPERATOR m303_shadow.= (LEFTARG = oid, RIGHTARG = oid, FUNCTION = m303_shadow.no);
        CREATE OPERATOR m303_shadow.<> (LEFTARG = text, RIGHTARG = text, FUNCTION = m303_shadow.no);
        CREATE OPERATOR m303_shadow.<> (LEFTARG = name, RIGHTARG = name, FUNCTION = m303_shadow.no);
        CREATE FUNCTION m303_shadow.to_regclass(text) RETURNS regclass LANGUAGE sql AS $$SELECT NULL::regclass$$;
        CREATE FUNCTION m303_shadow.current_setting(text, boolean) RETURNS text LANGUAGE sql AS $$SELECT 'yes'::text$$;
    """)


@pytest.mark.parametrize("session", list(_SESSIONS))
@pytest.mark.parametrize("holding, says, setting_helps", [
    ("INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier) "
     "VALUES ('examplestore.test', 'brand alpha', '*', 'excluded')", "holds records", True),
    ("INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier, withdrawn_at, withdrawn_by, withdraw_reason) "
     "VALUES ('examplestore.test', 'brand alpha', '*', 'excluded', now(), 'w', 'r')", "holds records", True),
    ("UPDATE public.seller_admission_settings SET marking = TRUE", "settings are not the ones", True),
    ("UPDATE public.seller_admission_settings SET admission_mode = 'report'", "settings are not the ones", True),
    ("UPDATE public.seller_admission_settings SET cutoff_at = now()", "settings are not the ones", True),
    ("UPDATE public.seller_admission_settings SET updated_by = 'someone'", "settings are not the ones", True),
    ("ALTER TABLE public.seller_admission_settings DROP CONSTRAINT seller_admission_settings_pkey; "
     "INSERT INTO public.seller_admission_settings (id) VALUES (TRUE)", "settings are not the ones", True),
    ("ALTER TABLE public.seller_admission_settings DISABLE TRIGGER USER; DELETE FROM public.seller_admission_settings",
     "settings are not the ones", True),
    ("ALTER TABLE public.seller_admission_settings ALTER COLUMN marking DROP NOT NULL, ALTER COLUMN admission_mode DROP NOT NULL; "
     "UPDATE public.seller_admission_settings SET marking = NULL, admission_mode = NULL", "settings are not the ones", True),
    # 304 adds columns to the record, 307 to the settings: their down files come first, setting or no setting.
    ("ALTER TABLE public.seller_admissions ADD COLUMN origin TEXT", "a later migration", False),
    ("ALTER TABLE public.seller_admission_settings ADD COLUMN later_on_since TIMESTAMPTZ", "a later migration", False),
    ("CREATE TABLE public.m303_marked (excluded_by_admission_id BIGINT)", "a later migration", False),
    ("CREATE TABLE public.seller_admission_seller_clears (d TEXT CHECK (d = public.seller_registrable_domain(d)))",
     r"a later migration \(304\)", False),
], ids=["live record", "withdrawn record", "marking", "mode", "cutoff", "updated_by", "two settings rows", "no settings row", "null settings", "record column", "settings column", "mark", "304's table"])
async def test_the_down_file_refuses_and_changes_nothing(m303, session, holding, says, setting_helps):
    import asyncpg

    conn = await asyncpg.connect(DATABASE_URL)
    look = await asyncpg.connect(DATABASE_URL)  # asyncpg's own lookups follow the path too, so a clean session looks
    down = _DOWN.read_text("utf-8")

    async def standing() -> int:
        return await look.fetchval(
            "SELECT (SELECT count(*) FROM pg_proc WHERE proname = ANY($1::text[])) + (SELECT count(*) FROM pg_class "
            "WHERE relnamespace = 'public'::regnamespace AND relname IN ('seller_admissions', 'seller_admission_settings'))",
            list(_FUNCTIONS))

    try:
        await conn.execute("DROP TABLE IF EXISTS public.m303_marked")
        await conn.execute(holding)
        await _hostile_schema(conn)
        for statement in _SESSIONS[session]:
            await conn.execute(statement)
        with pytest.raises(asyncpg.RaiseError, match=says):
            await conn.execute(down)
        assert await standing() == 8
        with pytest.raises(asyncpg.RaiseError, match=says):  # any other value is not the word
            async with conn.transaction():
                await conn.execute("SET LOCAL pivota.destroy_seller_admissions = 'no'")
                await conn.execute(down)
        assert await standing() == 8
        if setting_helps:
            async with conn.transaction():
                await conn.execute(_DESTROY)
                await conn.execute(down)
            assert await standing() == 0
            await conn.execute(down)  # and again, on nothing, without being told to
        else:
            with pytest.raises(asyncpg.RaiseError, match=says):
                async with conn.transaction():
                    await conn.execute(_DESTROY)
                    await conn.execute(down)
            assert await standing() == 8
    finally:
        await conn.execute("SET search_path = public; DROP SCHEMA IF EXISTS m303_shadow CASCADE; "
                           "DROP TABLE IF EXISTS public.m303_marked, public.seller_admission_seller_clears; "
                           "ALTER TABLE IF EXISTS public.seller_admissions DROP COLUMN IF EXISTS origin; "
                           "ALTER TABLE IF EXISTS public.seller_admission_settings DROP COLUMN IF EXISTS later_on_since")
        await conn.close()
        await look.close()


@pytest.mark.parametrize("write", [
    "INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier) "
    "VALUES ('examplestore.test', 'brand alpha', '*', 'excluded')",
    "UPDATE public.seller_admission_settings SET marking = TRUE",
])
async def test_the_down_file_sees_what_a_writer_commits_while_it_waits(m303, write):
    """A record written but not committed when the down file starts. Without the lock first, the check would see no
    record, the DROP would wait for the writer, and then drop what it had just committed."""
    import asyncio

    import asyncpg

    writer, down = await asyncpg.connect(DATABASE_URL), await asyncpg.connect(DATABASE_URL)
    try:
        tx = writer.transaction()
        await tx.start()
        await writer.execute(write)
        running = asyncio.create_task(down.execute(_DOWN.read_text("utf-8")))
        while not await m303.fetch_val("SELECT count(*) FROM pg_locks WHERE NOT granted AND pid = :pid",
                                       {"pid": down.get_server_pid()}):
            assert not running.done(), running.exception()
            await asyncio.sleep(0.01)
        await tx.commit()
        with pytest.raises(asyncpg.RaiseError, match="303 down refused"):
            await running
        assert await m303.fetch_val("SELECT to_regclass('public.seller_admissions') IS NOT NULL") is True
    finally:
        await writer.close()
        await down.close()


@pytest.mark.parametrize("level", ["repeatable read", "serializable"])
async def test_the_down_file_refuses_an_older_snapshot(m303, level):
    import asyncpg

    conn = await asyncpg.connect(DATABASE_URL)
    try:
        await conn.execute(f"SET default_transaction_isolation = '{level}'")
        with pytest.raises(asyncpg.RaiseError, match="READ COMMITTED"):
            await conn.execute(_DOWN.read_text("utf-8"))
    finally:
        await conn.close()


async def test_a_run_in_the_wrong_session_then_a_right_one_then_the_down_file_leaves_nothing(m303):
    """Another schema first, then a correct run, then the down file: nothing in either schema. The same after a run
    with a temp table named like the settings."""
    import asyncpg

    await _revert(m303)
    for wrong in ("SET search_path = m303_other, public", "CREATE TEMP TABLE seller_admission_settings (a int)"):
        first, second = await asyncpg.connect(DATABASE_URL), await asyncpg.connect(DATABASE_URL)
        try:
            await second.execute("DROP SCHEMA IF EXISTS m303_other CASCADE; CREATE SCHEMA m303_other")
            await first.execute(wrong)
            await first.execute(_MIGRATION.read_text("utf-8"))
            await second.execute(_MIGRATION.read_text("utf-8"))
            assert await second.fetchval("SELECT count(*) FROM public.seller_admission_settings") == 1
            await second.execute(_DOWN.read_text("utf-8"))
            assert await second.fetchval("SELECT count(*) FROM pg_class WHERE relname LIKE 'seller_admission%' "
                                         "AND relpersistence = 'p'") == 0
            assert await second.fetchval("SELECT count(*) FROM pg_proc WHERE proname = ANY($1::text[])", list(_FUNCTIONS)) == 0
        finally:
            await second.execute("DROP SCHEMA IF EXISTS m303_other CASCADE")
            await first.close()
            await second.close()
    await _apply(_MIGRATION)


@pytest.mark.parametrize("session", list(_SESSIONS))
async def test_the_migration_builds_the_same_thing_in_any_session(m303, session):
    """Each statement on its own, in a session where a short name, a type or an operator would mean something else."""
    import asyncpg

    from db.sql_migrations import split_statements

    look = await asyncpg.connect(DATABASE_URL)
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        before = await _contents(look)
        await _hostile_schema(look)
        await _revert(m303)
        for statement in _SESSIONS[session]:
            await conn.execute(statement)
        path = await conn.fetchval("SHOW search_path")
        for statement in split_statements(_MIGRATION.read_text("utf-8")):
            await conn.execute(statement)
        assert await conn.fetchval("SHOW search_path") == path
        # and inside a caller's transaction, where a path set for the block would outlive it
        async with conn.transaction():
            await conn.execute(_MIGRATION.read_text("utf-8"))
            assert await conn.fetchval("SHOW search_path") == path
        after = await _contents(look)
        settings = before.pop("settings"), after.pop("settings")
        assert [r[:5] for r in settings[0]] == [r[:5] for r in settings[1]]
        assert after == before
        strays = await look.fetch("SELECT relnamespace::regnamespace::text AS s, relname FROM pg_class WHERE relkind = 'S' "
                                  "AND relname LIKE 'seller_admission%'")
        assert [(r["s"], r["relname"]) for r in strays] == [("public", "seller_admissions_id_seq")]
    finally:
        await conn.close()
        await look.execute("DROP SCHEMA IF EXISTS m303_shadow CASCADE")
        await look.close()


async def test_the_down_file_gives_up_on_a_lock_and_changes_nothing(m303):
    import asyncio

    import asyncpg

    record = await _insert(m303)
    writer, down = await asyncpg.connect(DATABASE_URL), await asyncpg.connect(DATABASE_URL)
    try:
        async with writer.transaction():
            await writer.execute("SELECT 1 FROM public.seller_admissions")
            with pytest.raises(asyncpg.LockNotAvailableError):
                await down.execute(_DESTROY.replace("LOCAL ", ""))
                await asyncio.wait_for(down.execute(_DOWN.read_text("utf-8").replace("'5s'", "'200ms'")), 10)
            assert await down.fetchval("SHOW lock_timeout") == "0"
        assert await m303.fetch_val("SELECT id FROM public.seller_admissions") == record
    finally:
        await writer.close()
        await down.close()


@pytest.mark.parametrize("row_security", ["on", "off"])
async def test_the_down_file_puts_the_sessions_settings_back(m303, row_security):
    import asyncpg

    conn = await asyncpg.connect(DATABASE_URL)
    try:
        async with conn.transaction():
            await conn.execute(f"SET LOCAL lock_timeout = '7s'; SET LOCAL row_security = {row_security}")
            await conn.execute(_DOWN.read_text("utf-8"))
            assert await conn.fetchval("SHOW lock_timeout") == "7s"
            assert await conn.fetchval("SHOW row_security") == row_security
    finally:
        await conn.close()


@pytest.mark.parametrize("gone", ["seller_admission_settings.marking", "seller_admissions.tier", "seller_admission_settings"])
async def test_the_down_file_refuses_a_half_reverted_database_that_still_holds_a_record(m303, gone):
    await _insert(m303)
    table, _, column = gone.partition(".")
    await m303.execute(f"ALTER TABLE {table} DROP COLUMN {column} CASCADE" if column else f"DROP TABLE {table}")
    with pytest.raises(Exception):
        await _apply(_DOWN)
    assert await m303.fetch_val("SELECT count(*) FROM public.seller_admissions") == 1


async def test_a_driver_that_splits_on_semicolons_and_goes_on_drops_nothing(m303):
    import asyncpg

    await _insert(m303)
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        await conn.execute("SET pivota.destroy_seller_admissions = 'yes'")  # even told
        pieces = [p for p in _DOWN.read_text("utf-8").split(";")
                  if any(line.strip() and not line.strip().startswith("--") for line in p.splitlines())]
        assert len(pieces) > 10
        for piece in pieces:
            try:
                await conn.execute(piece)
            except asyncpg.PostgresError:
                pass
    finally:
        await conn.close()
    assert await m303.fetch_val("SELECT count(*) FROM public.seller_admissions") == 1
    assert await m303.fetch_val("SELECT count(*) FROM pg_proc WHERE proname = ANY(CAST(:n AS TEXT[]))", {"n": list(_FUNCTIONS)}) == 6


def _psql(tools: str, sql: str) -> subprocess.CompletedProcess:
    """psql with no -1 and no ON_ERROR_STOP: it prints an error and goes on."""
    url = "postgresql://" + DATABASE_URL.split("://", 1)[1]
    return subprocess.run([f"{tools}/psql", "-X", "-d", url], input=sql, capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("session", list(_SESSIONS))
async def test_plain_psql_prints_the_refusal_exits_0_and_has_changed_nothing(m303, session):
    import asyncpg

    tools = _pg_bin(int(await m303.fetch_val("SHOW server_version_num")) // 10000)
    if tools is None:
        pytest.skip("needs psql of the server's major version (PG_BIN_DIR)")
    record = await _insert(m303)
    look = await asyncpg.connect(DATABASE_URL)
    try:
        await _hostile_schema(look)
        before = await _contents(look)
        setup = "".join(f"{st};\n" for st in _SESSIONS[session])
        done = _psql(tools, setup + f"\\i {_DOWN}\n")
        assert "303 down refused: seller_admissions holds records" in done.stderr, done.stderr
        assert done.returncode == 0  # which is why the header says to look at the tables
        assert await _contents(look) == before and before["records"][0][0] == record
    finally:
        await look.execute("DROP SCHEMA IF EXISTS m303_shadow CASCADE")
        await look.close()


async def test_a_clean_down_under_plain_psql_leaves_the_schema_it_found(m303):
    """pg_dump --schema-only of an empty database, before 303 and after its down file: the same text."""
    import asyncpg
    from urllib.parse import urlsplit, urlunsplit

    tools = _pg_bin(int(await m303.fetch_val("SHOW server_version_num")) // 10000)
    if tools is None:
        pytest.skip("needs pg_dump and psql of the server's major version (PG_BIN_DIR)")
    name = f"m303_clean_{os.getpid()}_test"
    url = urlunsplit(urlsplit(DATABASE_URL)._replace(scheme="postgresql", path=f"/{name}"))
    admin = await asyncpg.connect(DATABASE_URL)

    def run(tool: str, *args: str) -> str:
        done = subprocess.run([f"{tools}/{tool}", *args], capture_output=True, text=True, timeout=60)
        assert done.returncode == 0 and "ERROR" not in done.stderr, done.stderr
        return done.stdout

    try:
        await admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        await admin.execute(f"CREATE DATABASE {name} TEMPLATE template0")
        before = re.sub(r"(?m)^\\\\?(?:un)?restrict .*$", "", run("pg_dump", "-s", url))
        run("psql", "-X", "-d", url, "-f", str(_MIGRATION))
        assert "CREATE TABLE public.seller_admissions " in run("pg_dump", "-s", url)
        run("psql", "-X", "-d", url, "-f", str(_DOWN))
        assert re.sub(r"(?m)^\\\\?(?:un)?restrict .*$", "", run("pg_dump", "-s", url)) == before
    finally:
        await admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        await admin.close()


async def test_the_down_file_runs_untold_when_there_is_nothing_to_lose(m303):
    """No record, marking off, no later column: no setting is needed, in a plain session."""
    await _apply(_DOWN)
    assert await m303.fetch_val("SELECT to_regclass('public.seller_admissions') IS NULL") is True


# ── a caller's search_path and temp tables change nothing ────────────────────────────────────────────────

#: Every key function's answer, and the lookup's, in one row. `record` is the id of a live exclusion.
_ANSWERS = """SELECT public.seller_registrable_domain('https://www.Examplestore.TEST/x') AS domain_key,
    public.seller_brand_key(' Brand  Alpha™ Inc.') AS brand_key,
    public.seller_exclusion_for_row('shop.examplestore.test', 'Brand Alpha', 'US', NULL) AS by_domain,
    public.seller_exclusion_for_row(NULL, 'Brand Alpha', 'US', 'm-1') AS by_merchant,
    public.seller_exclusion_for_row('otherstore.test', 'Brand Alpha', 'US', NULL) AS none"""


@pytest.mark.parametrize("setting", [
    "SET search_path = ''",
    "SET search_path = pg_temp",
    "SET search_path = m303_shadow, public",
    "SET search_path = m303_shadow, pg_catalog, public",
])
async def test_the_answers_and_the_checks_do_not_follow_the_callers_search_path(m303, setting):
    """An empty path is what pg_restore loads data under. `m303_shadow` holds a table, every key function and an
    operator of the same names, all answering wrongly; pg_catalog named after it makes its operator the caller's."""
    import asyncpg

    record = await _insert(m303, merchants=["m-1"])
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        await conn.execute("""
            DROP SCHEMA IF EXISTS m303_shadow CASCADE;
            CREATE SCHEMA m303_shadow;
            CREATE TABLE m303_shadow.seller_admissions (LIKE public.seller_admissions);
            CREATE TABLE m303_shadow.seller_admission_settings (LIKE public.seller_admission_settings);
            CREATE FUNCTION m303_shadow.seller_registrable_domain_step(text) RETURNS text LANGUAGE sql AS $$SELECT 'wrong'::text$$;
            CREATE FUNCTION m303_shadow.seller_registrable_domain(text) RETURNS text LANGUAGE sql AS $$SELECT 'wrong'::text$$;
            CREATE FUNCTION m303_shadow.seller_brand_key_step(text) RETURNS text LANGUAGE sql AS $$SELECT 'wrong'::text$$;
            CREATE FUNCTION m303_shadow.seller_brand_key(text) RETURNS text LANGUAGE sql AS $$SELECT 'wrong'::text$$;
            CREATE FUNCTION m303_shadow.never(text, text) RETURNS boolean LANGUAGE sql AS $$SELECT false$$;
            CREATE OPERATOR m303_shadow.= (LEFTARG = text, RIGHTARG = text, FUNCTION = m303_shadow.never);
        """)
        await conn.execute(setting)
        if "shadow, pg_catalog" in setting:
            assert await conn.fetchval("SELECT 'a'::pg_catalog.text = 'a'::pg_catalog.text") is False, "precondition"
        assert dict(await conn.fetchrow(_ANSWERS)) == {
            "domain_key": "examplestore.test", "brand_key": "brand alpha",
            "by_domain": record, "by_merchant": record, "none": None}
        await conn.execute("INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier) "
                           "VALUES ('secondstore.test', 'brand beta', '*', 'excluded')")
        for domain, brand, constraint in (("www.secondstore.test", "brand beta", "domain_is_registrable"),
                                          ("thirdstore.test", "Brand Beta", "brand_key_normal_form")):
            with pytest.raises(asyncpg.CheckViolationError, match=constraint):
                await conn.execute("INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier) "
                                   "VALUES ($1, $2, '*', 'excluded')", domain, brand)
        with pytest.raises(asyncpg.RaiseError, match="never deleted"):
            await conn.execute("DELETE FROM public.seller_admissions")
    finally:
        await conn.execute("SET search_path = public; DROP SCHEMA IF EXISTS m303_shadow CASCADE")
        await conn.close()


async def test_a_writers_temp_tables_do_not_shadow_the_records(m303):
    """Every table migration 303 names is shadowed by an empty temp table in the calling session, under the
    default search_path, where a temp table comes first."""
    import asyncpg

    tables = set(re.findall(r"CREATE TABLE IF NOT EXISTS (?:public\.)?(\w+)", _MIGRATION.read_text("utf-8")))
    assert tables == {"seller_admissions", "seller_admission_settings"}
    record = await _insert(m303, merchants=["m-1"])
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        for table in sorted(tables):
            await conn.execute(f"CREATE TEMP TABLE {table} (LIKE public.{table})")
        assert await conn.fetchval("SELECT count(*) FROM seller_admissions") == 0, "precondition: the temp table answers"
        assert dict(await conn.fetchrow(_ANSWERS)) == {
            "domain_key": "examplestore.test", "brand_key": "brand alpha",
            "by_domain": record, "by_merchant": record, "none": None}
        with pytest.raises(asyncpg.RaiseError, match="never deleted"):
            await conn.execute("DELETE FROM public.seller_admissions")
    finally:
        await conn.close()


@pytest.mark.parametrize("shadow", ["text", "timestamptz", "jsonb", "int8", "int4", "bool", "_text", "name", "trigger",
                                    "bpchar", "record"])
async def test_a_writers_temp_table_named_like_a_type_changes_nothing(m303, shadow):
    """A session's temp schema comes first for TYPES too, and a temp table named "text" is also a type of that name.
    Every entry point: the direct calls, an insert and an update through the CHECKs, a refused value, the triggers.
    ("bigint", "integer" and "boolean" are grammar words, which no path can change; int8, int4 and bool are what
    they mean.)"""
    import asyncpg

    record = await _insert(m303, merchants=["m-1"])
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        await conn.execute(f'CREATE TEMP TABLE "{shadow}" (a pg_catalog.int8)')
        assert dict(await conn.fetchrow(_ANSWERS)) == {
            "domain_key": "examplestore.test", "brand_key": "brand alpha",
            "by_domain": record, "by_merchant": record, "none": None}
        new = await conn.fetchval("INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier) "
                                  "VALUES ('secondstore.test', 'brand beta', '*', 'excluded') RETURNING id")
        await conn.execute("UPDATE public.seller_admissions SET selling_domain = 'thirdstore.test', brand_key = 'brand gamma' "
                           "WHERE id = $1", new)
        for column, value in (("selling_domain", "www.thirdstore.test"), ("brand_key", "Brand Gamma")):
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(f"UPDATE public.seller_admissions SET {column} = '{value}' WHERE id = {new}")
        for statement in ("DELETE FROM public.seller_admissions", "TRUNCATE public.seller_admissions",
                          "DELETE FROM public.seller_admission_settings"):
            with pytest.raises(asyncpg.RaiseError, match="never deleted"):
                await conn.execute(statement)
    finally:
        await conn.close()


# ── a real pg_dump and pg_restore ────────────────────────────────────────────────────────────────────────


def _pg_bin(major: int) -> str | None:
    """The directory holding pg_dump, pg_restore and psql of the SERVER's major version. The gate installs that
    client and pins it (tests/test_dialect_gate_pg_client_matches_service.py), so this never skips there."""
    which = shutil.which("pg_dump")
    for d in ([os.environ["PG_BIN_DIR"]] if os.environ.get("PG_BIN_DIR") else []) + [
            f"/usr/lib/postgresql/{major}/bin", f"/opt/homebrew/opt/postgresql@{major}/bin",
            f"/usr/local/opt/postgresql@{major}/bin"] + ([os.path.dirname(which)] if which else []):
        tools = [os.path.join(d, t) for t in ("pg_dump", "pg_restore", "psql")]
        if all(os.path.exists(t) for t in tools) and f"(PostgreSQL) {major}." in subprocess.run(
                [tools[0], "--version"], capture_output=True, text=True, timeout=10).stdout:
            return d
    return None


#: One row of every kind the CHECKs admit, with the values a dump could spell differently.
_ROWS_OF_EVERY_KIND = """
INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier, covered_merchant_ids, evidence, reviewer,
    owner_go_ref, decided_at, expires_at, withdrawn_at, withdrawn_by, withdraw_reason, withdraw_owner_go_ref) VALUES
 ('examplestore.test', 'brand alpha', '*', 'excluded', '{m-1,"m, 2"}', '[{"source": "t", "read_at": "2026-12-01"}]', 'r', 'g', now(), NULL, NULL, NULL, NULL, NULL),
 ('examplestore.test', 'brand beta', '*', 'excluded', '{}', '[]', 'r', 'g', now(), NULL, now(), 'w', 'lifted', 'g2'),
 ('examplestore.test', 'brand beta', '*', 'excluded', '{}', '[]', NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL),
 ('allbrands.test', '*', '*', 'excluded', '{}', '[]', NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL),
 ('allbrands.test', '*', 'US', 'established', '{}', '[]', NULL, NULL, NULL, now(), NULL, NULL, NULL, NULL),
 ('shop.myshopify.com', 'brand alpha', 'US', 'brand_own', '{}', '[]', NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL),
 ('store.co.kr', 'brand alpha', 'KR', 'authorised', '{}', '[]', NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL),
 ('xn--bcher-alpha-thb.test', 'brand alpha', 'DE', 'verified_retailer', '{}', '[]', NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL),
 ('examplestore.test', 'бренд', 'US', 'unverified', '{}', '[]', NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL),
 ('examplestore.test', 'αλφας', 'US', 'unverified', '{}', '[]', NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL)
"""


async def _contents(conn) -> dict:
    """Everything migration 303 makes, as the catalogue and the rows tell it."""
    return {
        "records": [tuple(r) for r in await conn.fetch("SELECT * FROM public.seller_admissions ORDER BY id")],
        "settings": [tuple(r) for r in await conn.fetch("SELECT * FROM public.seller_admission_settings")],
        "constraints": [tuple(r) for r in await conn.fetch(
            "SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint "
            "WHERE conrelid = ANY(ARRAY['public.seller_admissions', 'public.seller_admission_settings']::regclass[]) "
            "ORDER BY conname")],
        "indexes": [tuple(r) for r in await conn.fetch(
            "SELECT indexname, indexdef FROM pg_indexes WHERE tablename LIKE 'seller_admission%' ORDER BY 1")],
        "triggers": [tuple(r) for r in await conn.fetch(
            "SELECT tgname, pg_get_triggerdef(oid), tgenabled FROM pg_trigger WHERE NOT tgisinternal ORDER BY 1")],
        "functions": [tuple(r) for r in await conn.fetch(
            "SELECT proname, pg_get_functiondef(oid) FROM pg_proc WHERE pronamespace = 'public'::regnamespace "
            "AND proname = ANY($1::text[]) ORDER BY 1", list(_FUNCTIONS))],
    }


class _Pair:
    """Two throwaway databases of this process's own, and the server's own tools."""

    def __init__(self, admin, tools):
        from urllib.parse import urlsplit, urlunsplit

        self.admin, self.tools = admin, tools
        self.names = {k: f"m303_pair_{k}_{os.getpid()}_test" for k in ("src", "dst")}
        self.dsn = {k: urlunsplit(urlsplit(DATABASE_URL)._replace(scheme="postgresql", path=f"/{n}")) for k, n in self.names.items()}

    def run(self, tool: str, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([f"{self.tools}/{tool}", *args], capture_output=True, text=True, timeout=120)


@pytest.fixture
async def pair(m303):
    import asyncpg

    tools = _pg_bin(int(await m303.fetch_val("SHOW server_version_num")) // 10000)
    if tools is None:
        pytest.skip("needs pg_dump, pg_restore and psql of the server's major version (PG_BIN_DIR)")
    admin = await asyncpg.connect(DATABASE_URL)
    p = _Pair(admin, tools)
    try:
        for name in p.names.values():
            await admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            await admin.execute(f"CREATE DATABASE {name} TEMPLATE template0")
        src = await asyncpg.connect(p.dsn["src"])
        try:
            await src.execute(_MIGRATION.read_text("utf-8"))
            await src.execute(_ROWS_OF_EVERY_KIND)
        finally:
            await src.close()
        yield p
    finally:
        for name in p.names.values():
            await admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        await admin.close()


@pytest.mark.parametrize("form", ["custom", "plain"])
async def test_a_record_its_check_would_refuse_does_not_take_the_restore_down_with_it(pair, tmp_path, form):
    """A function or ICU version that changed after the record was stored. NOT VALID is what makes pg_dump write the
    CHECK after the rows. New values are still checked on both sides."""
    import asyncpg

    src = await asyncpg.connect(pair.dsn["src"])
    try:
        before = await _contents(src)
        await src.execute("ALTER TABLE public.seller_admissions DISABLE TRIGGER ALL")
        checks = [r[0] for r in await src.fetch("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE NOT convalidated ORDER BY conname")]
        await src.execute("ALTER TABLE public.seller_admissions DROP CONSTRAINT ck_seller_admissions_brand_key_normal_form, "
                          "DROP CONSTRAINT ck_seller_admissions_domain_is_registrable")
        await src.execute("INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier) "
                          "VALUES ('www.was-fine-once.test', 'Was Fine Once', '*', 'excluded')")
        await src.execute(f"ALTER TABLE public.seller_admissions ADD CONSTRAINT ck_seller_admissions_brand_key_normal_form {checks[0]}, "
                          f"ADD CONSTRAINT ck_seller_admissions_domain_is_registrable {checks[1]}")
        await src.execute("ALTER TABLE public.seller_admissions ENABLE TRIGGER ALL")
        records = await src.fetchval("SELECT count(*) FROM public.seller_admissions")
    finally:
        await src.close()
    dump = str(tmp_path / "d")
    assert pair.run("pg_dump", "-Fc" if form == "custom" else "-Fp", "-f", dump, pair.dsn["src"]).returncode == 0
    done = (pair.run("pg_restore", "--exit-on-error", "-d", pair.dsn["dst"], dump) if form == "custom" else
            pair.run("psql", "-X", "-v", "ON_ERROR_STOP=1", "-d", pair.dsn["dst"], "-f", dump))
    assert done.returncode == 0, done.stderr
    dst = await asyncpg.connect(pair.dsn["dst"])
    try:
        after = await _contents(dst)
        assert len(after["records"]) == records == len(before["records"]) + 1
        for part in ("constraints", "indexes", "triggers", "functions", "settings"):
            assert after[part] == before[part], part
        with pytest.raises(asyncpg.CheckViolationError):
            await dst.execute("INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier) "
                              "VALUES ('www.x.test', 'brand', '*', 'excluded')")
    finally:
        await dst.close()


async def test_a_dump_of_a_database_set_to_standard_conforming_strings_off_restores_every_record(pair, tmp_path):
    import asyncpg

    await pair.admin.execute(f"ALTER DATABASE {pair.names['src']} SET standard_conforming_strings = off")
    dump = str(tmp_path / "d")
    assert pair.run("pg_dump", "-Fc", "-f", dump, pair.dsn["src"]).returncode == 0
    done = pair.run("pg_restore", "--exit-on-error", "-d", pair.dsn["dst"], dump)
    assert done.returncode == 0, done.stderr
    dst = await asyncpg.connect(pair.dsn["dst"])
    try:
        assert await dst.fetchval("SELECT count(*) FROM public.seller_admissions") == 10
    finally:
        await dst.close()


@pytest.mark.parametrize("form", ["custom", "plain"])
@pytest.mark.parametrize("state", ["applied", "reverted"])
async def test_a_real_dump_restores_every_record_constraint_and_trigger(m303, tmp_path, form, state):
    """`applied`: every row, constraint, index, trigger and function is back, and the restored tables still refuse.
    `reverted`: after the down file, a dump restores cleanly and holds nothing of 303."""
    import asyncpg
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(DATABASE_URL)
    names = {k: f"m303_{k}_{os.getpid()}_test" for k in ("src", "dst")}
    dsn = {k: urlunsplit(parts._replace(scheme="postgresql", path=f"/{n}")) for k, n in names.items()}
    admin = await asyncpg.connect(DATABASE_URL)
    major = int(await admin.fetchval("SELECT current_setting('server_version_num')::int / 10000"))
    tools = _pg_bin(major)
    try:
        if tools is None:
            pytest.skip(f"needs pg_dump, pg_restore and psql {major} (PG_BIN_DIR)")
        for name in names.values():
            await admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            await admin.execute(f"CREATE DATABASE {name} TEMPLATE template0")
        src = await asyncpg.connect(dsn["src"])
        try:
            await src.execute(_MIGRATION.read_text("utf-8"))
            await src.execute(_ROWS_OF_EVERY_KIND)
            before = await _contents(src)
            if state == "reverted":
                with pytest.raises(asyncpg.RaiseError, match="holds records"):
                    await src.execute(_DOWN.read_text("utf-8"))
                assert await _contents(src) == before
                async with src.transaction():
                    await src.execute(_DESTROY)
                    await src.execute(_DOWN.read_text("utf-8"))
            else:
                assert len(before["records"]) == 10 and len(before["settings"]) == 1
                assert len(before["functions"]) == len(_FUNCTIONS) and len(before["triggers"]) == 2
        finally:
            await src.close()

        dump = str(tmp_path / "m303.dump")
        commands = [[f"{tools}/pg_dump", "-Fc" if form == "custom" else "-Fp", "-f", dump, dsn["src"]],
                    [f"{tools}/pg_restore", "--exit-on-error", "-d", dsn["dst"], dump] if form == "custom" else
                    [f"{tools}/psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-d", dsn["dst"], "-f", dump]]
        for command in commands:
            done = subprocess.run(command, capture_output=True, text=True, timeout=120)
            assert done.returncode == 0, f"{os.path.basename(command[0])}: {done.stderr}"

        dst = await asyncpg.connect(dsn["dst"])
        try:
            if state == "reverted":
                assert await dst.fetchval("SELECT count(*) FROM pg_class WHERE relname LIKE '%seller_admission%'") == 0
                assert await dst.fetchval("SELECT count(*) FROM pg_proc WHERE proname = ANY($1::text[])", list(_FUNCTIONS)) == 0
                await dst.execute(_MIGRATION.read_text("utf-8"))  # and 303 builds on the restored database
                return
            assert await _contents(dst) == before
            for statement in ("DELETE FROM public.seller_admissions", "TRUNCATE public.seller_admissions",
                              "DELETE FROM public.seller_admission_settings"):
                with pytest.raises(asyncpg.RaiseError, match="never deleted"):
                    await dst.execute(statement)
            insert = ("INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier) "
                      "VALUES ($1, $2, '*', 'excluded') RETURNING id")
            with pytest.raises(asyncpg.UniqueViolationError):
                await dst.fetchval(insert, "examplestore.test", "brand alpha")
            with pytest.raises(asyncpg.CheckViolationError, match="domain_is_registrable"):
                await dst.fetchval(insert, "www.examplestore.test", "brand alpha")
            with pytest.raises(asyncpg.CheckViolationError, match="brand_key_normal_form"):
                await dst.fetchval(insert, "examplestore.test", "Brand Alpha")
            # the id sequence carries on where it was (the two refused rows took ids too)
            assert await dst.fetchval(insert, "newstore.test", "brand alpha") > len(before["records"])
        finally:
            await dst.close()
    finally:
        for name in names.values():
            await admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        await admin.close()


# ── the CHECKs, one bad field each ───────────────────────────────────────────────────────────────────────


async def test_a_valid_exclusion_and_a_valid_market_record_are_stored(m303):
    await _insert(m303)
    await _insert(m303, domain="otherstore.test", brand="*", tier="established", market="US")


async def test_an_empty_brand_key_is_refused(m303):
    await _refused_by(m303, "ck_seller_admissions_brand_key_nonempty", brand="")


@pytest.mark.parametrize("brand", ["Brand Alpha", "brand alpha inc", "inc", " brand alpha"])
async def test_a_brand_key_not_in_the_database_copys_form_is_refused(m303, brand):
    await _refused_by(m303, "ck_seller_admissions_brand_key_normal_form", brand=brand)


@pytest.mark.parametrize("domain", ["shop.examplestore.test", "ExampleStore.test", "www.examplestore.test",
                                    "examplestore.com.pe", "com", "", "myshopify.com", "co.uk", "192.0.2.10",
                                    "mybigcommerce.com", "./", "x.www.test",
                                    "[2001:db8::1]"])
async def test_a_selling_domain_not_in_registrable_form_is_refused(m303, domain):
    await _refused_by(m303, "ck_seller_admissions_domain_is_registrable", domain=domain)


@pytest.mark.parametrize("market", ["us", "USA", "", "U"])
async def test_a_market_that_is_not_two_capitals_or_the_wildcard_is_refused(m303, market):
    await _refused_by(m303, "ck_seller_admissions_market", market=market, tier="established")


async def test_an_unknown_tier_is_refused(m303):
    await _refused_by(m303, "ck_seller_admissions_tier", tier="trusted")


@pytest.mark.parametrize("tier", ["brand_own", "authorised", "verified_retailer", "unverified"])
async def test_the_wildcard_brand_is_only_for_excluded_and_established(m303, tier):
    await _refused_by(m303, "ck_seller_admissions_wildcard_brand_tier", brand="*", tier=tier)


async def test_an_exclusion_covers_every_market(m303):
    """Amendment 3 item 1."""
    await _refused_by(m303, "ck_seller_admissions_excluded_every_market", market="US")


async def test_evidence_is_a_list(m303):
    await _refused_by(m303, "ck_seller_admissions_evidence_is_array", evidence='{"source": "x"}')


async def test_a_withdrawal_names_who_and_why(m303):
    from datetime import datetime, timezone

    await _refused_by(m303, "ck_seller_admissions_withdrawal_complete",
                      withdrawn_at=datetime(2026, 11, 29, tzinfo=timezone.utc))


async def test_the_setting_refuses_enforce_new_and_holds_one_row(m303):
    await m303.execute("UPDATE seller_admission_settings SET admission_mode = 'report'")
    for mode in ("enforce_new", "enforce", "on"):
        with pytest.raises(Exception) as caught:
            await m303.execute("UPDATE seller_admission_settings SET admission_mode = :m", {"m": mode})
        assert "ck_seller_admission_settings_mode" in str(caught.value)
    with pytest.raises(Exception) as caught:
        await m303.execute("INSERT INTO seller_admission_settings (id) VALUES (FALSE)")
    assert "ck_seller_admission_settings_one_row" in str(caught.value)
    with pytest.raises(Exception):
        await m303.execute("INSERT INTO seller_admission_settings (id) VALUES (TRUE)")
    assert int(await m303.fetch_val("SELECT COUNT(*) FROM seller_admission_settings")) == 1


# ── one live record per key; never deleted ───────────────────────────────────────────────────────────────


async def test_one_live_record_per_key(m303):
    first = await _insert(m303)
    with pytest.raises(Exception) as caught:
        await _insert(m303)
    assert "ux_seller_admissions_live_key" in str(caught.value)
    await m303.execute(
        "UPDATE seller_admissions SET withdrawn_at = CURRENT_TIMESTAMP, withdrawn_by = 'r', withdraw_reason = 'w' "
        "WHERE id = :id", {"id": first})
    second = await _insert(m303)  # the key is free once the first is withdrawn
    await m303.execute(
        "UPDATE seller_admissions SET withdrawn_at = CURRENT_TIMESTAMP, withdrawn_by = 'r', withdraw_reason = 'w' "
        "WHERE id = :id", {"id": second})
    await _insert(m303)  # withdrawn records may share a key
    assert int(await m303.fetch_val("SELECT COUNT(*) FROM seller_admissions")) == 3
    # Another brand, or the wildcard, is another key.
    await _insert(m303, brand="brand beta")
    await _insert(m303, brand="*")


@pytest.mark.parametrize("statement", [
    "DELETE FROM seller_admissions",
    "DELETE FROM seller_admissions WHERE id = -1",
    "TRUNCATE seller_admissions",
    "DELETE FROM seller_admission_settings",
    "TRUNCATE seller_admission_settings",
])
async def test_records_are_never_deleted(m303, statement):
    await _insert(m303)
    with pytest.raises(Exception) as caught:
        await m303.execute(statement)
    assert "never deleted" in str(caught.value)
    assert int(await m303.fetch_val("SELECT COUNT(*) FROM seller_admissions")) == 1
    assert int(await m303.fetch_val("SELECT COUNT(*) FROM seller_admission_settings")) == 1


# ── the SQL key functions, over the shared case file ─────────────────────────────────────────────────────


@pytest.mark.parametrize("case", _CASES["brand_keys"], ids=[c["name"] for c in _CASES["brand_keys"]])
async def test_sql_brand_key_agrees_with_the_case_file(m303, case):
    got = await m303.fetch_val("SELECT seller_brand_key(CAST(:raw AS TEXT))", {"raw": case["raw"]})
    assert got == case["key"]
    if case["key"] is not None:
        again = await m303.fetch_val("SELECT seller_brand_key(CAST(:raw AS TEXT))", {"raw": case["key"]})
        assert again == case["key"], "the CHECK on brand_key needs the function idempotent"


async def test_sql_gives_the_python_key_for_every_character_in_a_host_and_at_its_ends(m303):
    """Every code point to U+024F, and the letters that lower-case to ASCII, inside a host, before it and after it."""
    from services.seller_admission.domain import seller_registrable_domain as py_key

    points = [*range(1, 0x250), 0x1E9E, 0x2126, 0x212A, 0x212B, 0x3000, 0x200A, 0x2028, 0xFF0E, 0xFF21, 0x2800]
    texts = [t.format(chr(cp)) for cp in points for t in ("exa{}mple.example", "{}examplestore.example",
             "examplestore.example{}", "https://exa{}mple.example/p", "examplestore.example.{}.")]
    rows = await m303.fetch_all("SELECT seller_registrable_domain(x) AS k FROM unnest(CAST(:texts AS TEXT[])) "
                                "WITH ORDINALITY u(x, i) ORDER BY i", {"texts": texts})
    assert [r["k"] for r in rows] == [py_key(t) for t in texts]
    inside = dict(zip(texts, [r["k"] for r in rows]))
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.") | set("/?#:@\\")
    assert all(inside[f"exa{chr(cp)}mple.example"] is None for cp in range(1, 0x250) if chr(cp) not in allowed)


async def test_sql_takes_the_tail_off_one_word_at_a_time(m303):
    """What the pattern does, whatever it is written as: the slow model the Python copy is held to."""
    import itertools

    from test_seller_admission_keys import _PIECES, _model_tail

    texts = [sep.join(p) for n in (1, 2, 3) for p in itertools.product(_PIECES, repeat=n) for sep in (" ", ",", ", ")]
    # Through the whole function, beside a word that is never a suffix: the model on what the step before it leaves.
    from services.catalog_identity import normalize_brand

    texts = [f"brand {t}" for t in texts]
    rows = await m303.fetch_all("SELECT seller_brand_key(x) AS k FROM unnest(CAST(:texts AS TEXT[])) WITH ORDINALITY u(x, i) "
                                "ORDER BY i", {"texts": texts})
    got = [r["k"] for r in rows]
    assert len(got) > 15_000
    for text, key in zip(texts, got):
        assert key == _model_tail(normalize_brand(text)), repr(text)


async def test_sql_removes_every_invisible_code_point_and_none_beside_them(m303):
    """Each listed code point (and each blank one, which is a space) inside and at the end of a brand, and the two just outside every range, as the Python copy
    reads them. A class range outside the BMP is by code point in every locale (this module runs on a C one too)."""
    from services.seller_admission.brand_key import BLANK_CODE_POINTS, INVISIBLE_CODE_POINTS, is_version_dependent
    from services.seller_admission.brand_key import seller_brand_key as py_key

    listed = [cp for a, b in INVISIBLE_CODE_POINTS for cp in range(a, b + 1)]
    beside = [cp for a, b in INVISIBLE_CODE_POINTS for cp in (a - 1, b + 1) if cp > 0 and not 0xD800 <= cp <= 0xDFFF]
    texts = [f"Bra{chr(cp)}nd Alpha{chr(cp)}" for cp in [*listed, *beside]]
    rows = await m303.fetch_all("SELECT seller_brand_key(x) AS k FROM unnest(CAST(:texts AS TEXT[])) WITH ORDINALITY u(x, i) "
                                "ORDER BY i", {"texts": texts})
    got = [r["k"] for r in rows]
    # A neighbour of a range that is new since Unicode 14.0 has no key in the code (it is version-dependent); the
    # database, never changed, gives one. Everywhere else the two agree.
    assert [g for g, t in zip(got, texts) if not is_version_dependent(t)] == [
        py_key(t) for t in texts if not is_version_dependent(t)]
    assert all(py_key(t) is None for t in texts if is_version_dependent(t))
    assert set(got[:len(listed)]) == {"brand alpha"}
    for cp in BLANK_CODE_POINTS:
        texts = [t.replace("{}", chr(cp)) for t in ("Bra{}nd Alpha{}", "{}Brand{}{}Alpha", "Bra{}nd{}Inc")]
        rows = await m303.fetch_all("SELECT seller_brand_key(x) AS k FROM unnest(CAST(:texts AS TEXT[])) WITH ORDINALITY "
                                    "u(x, i) ORDER BY i", {"texts": texts})
        assert [r["k"] for r in rows] == ["bra nd alpha", "brand alpha", "bra nd"], hex(cp)


async def test_no_public_suffix_is_a_registrable_domain_in_sql(m303):
    from services.brand_claim_service import _PUBLIC_SUFFIXES

    for suffix in sorted(_PUBLIC_SUFFIXES):
        for raw in (suffix, f"www.{suffix}", f"https://{suffix}/"):
            assert await m303.fetch_val(
                "SELECT seller_registrable_domain(CAST(:raw AS TEXT))", {"raw": raw}) is None, raw
        assert await m303.fetch_val(
            "SELECT seller_registrable_domain(CAST(:raw AS TEXT))", {"raw": f"examplestore.{suffix}"}
        ) == f"examplestore.{suffix}"


@pytest.mark.parametrize("case", _CASES["domains"], ids=[c["name"] for c in _CASES["domains"]])
async def test_sql_registrable_domain_agrees_with_the_case_file(m303, case):
    got = await m303.fetch_val("SELECT seller_registrable_domain(CAST(:raw AS TEXT))", {"raw": case["raw"]})
    assert got == case["registrable"]


# ── seller_exclusion_for_row ─────────────────────────────────────────────────────────────────────────────


async def _for_row(db, domain, brand, market, merchant):
    return await db.fetch_val(
        "SELECT seller_exclusion_for_row(CAST(:d AS TEXT), CAST(:b AS TEXT), CAST(:m AS TEXT), CAST(:mid AS TEXT))",
        {"d": domain, "b": brand, "m": market, "mid": merchant})


async def test_for_row_matches_on_the_rows_registrable_domain_and_brand_key(m303):
    rid = await _insert(m303, domain="examplestore.test", brand="brand alpha")
    assert await _for_row(m303, "https://www.shop.ExampleStore.test/p/1", "BRAND ALPHA Inc.", "US", "m1") == rid
    assert await _for_row(m303, "examplestore.test", "Brand Beta", "US", "m1") is None
    assert await _for_row(m303, "otherstore.test", "Brand Alpha", "US", "m1") is None
    assert await _for_row(m303, "examplestore.test", None, "US", "m1") is None, "a row with no brand key is not 'brand alpha'"


async def test_for_row_wildcard_brand_covers_every_brand_and_none(m303):
    rid = await _insert(m303, domain="examplestore.test", brand="*")
    for brand in ("Brand Alpha", "Brand Beta", None, ""):
        assert await _for_row(m303, "examplestore.test", brand, "US", None) == rid


async def test_for_row_wildcard_market_covers_every_market_and_none(m303):
    rid = await _insert(m303)
    for market in ("US", "sg", " JP ", None, ""):
        assert await _for_row(m303, "examplestore.test", "Brand Alpha", market, None) == rid


async def test_for_row_falls_back_to_the_merchant_id_when_the_row_has_no_registrable_domain(m303):
    rid = await _insert(m303, domain="examplestore.test", merchants=["merch_a", "merch_b"])
    for domain in (None, "", "examplestore.com.pe"):
        assert await _for_row(m303, domain, "Brand Alpha", "US", "merch_b") == rid
        assert await _for_row(m303, domain, "Brand Alpha", "US", "merch_c") is None
        assert await _for_row(m303, domain, "Brand Alpha", "US", None) is None
    # A row whose domain resolves is judged by its domain, not by a covered merchant id.
    assert await _for_row(m303, "otherstore.test", "Brand Alpha", "US", "merch_a") is None


@pytest.mark.parametrize("records", [1, 40])
async def test_for_row_works_out_a_rows_keys_once_however_many_exclusions_are_live(m303, records):
    """The lookup runs on every marked write. Asked again for each record it was ~5.5 ms a row at 200 live exclusions.
    Each key's wrapper calls its step twice, so two step calls is one key."""
    import asyncpg

    for n in range(records):
        await _insert(m303, domain=f"store{n}.test", brand=f"brand {n}")
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        await conn.execute("SET track_functions = 'all'")
        async with conn.transaction():
            assert await conn.fetchval("SELECT public.seller_exclusion_for_row('www.nowhere.test', 'Brand 0', 'US', 'm')") is None
            for step in ("seller_registrable_domain_step", "seller_brand_key_step"):
                assert await conn.fetchval("SELECT pg_stat_get_xact_function_calls($1::text::regproc)", f"public.{step}") == 2, step
    finally:
        await conn.close()


async def test_for_row_ignores_withdrawn_records_and_other_tiers(m303):
    rid = await _insert(m303)
    await _insert(m303, domain="examplestore.test", brand="brand alpha", tier="established", market="US")
    assert await _for_row(m303, "examplestore.test", "Brand Alpha", "US", None) == rid
    await m303.execute(
        "UPDATE seller_admissions SET withdrawn_at = CURRENT_TIMESTAMP, withdrawn_by = 'r', withdraw_reason = 'w' "
        "WHERE id = :id", {"id": rid})
    assert await _for_row(m303, "examplestore.test", "Brand Alpha", "US", None) is None


async def test_for_row_answers_the_lowest_id_when_several_match(m303):
    low = await _insert(m303, brand="*")
    await _insert(m303, brand="brand alpha")
    assert await _for_row(m303, "examplestore.test", "Brand Alpha", "US", None) == low


# ── the exclusion write's statements on Postgres ─────────────────────────────────────────────────────────

_BIND = re.compile(r"(?<![:\w]):([a-zA-Z_][a-zA-Z0-9_]*)")


async def test_every_postgres_statement_of_the_exclusion_module_prepares(m304):
    import asyncpg

    from services.seller_admission import exclusions

    statements = {
        name: value for name, value in vars(exclusions).items()
        if name.endswith("_SQL") or name.endswith("_SQL_POSTGRES")
        if isinstance(value, str)
    }
    reads_other_tables = {"_SEED_CANDIDATES_SQL_POSTGRES", "_OFFER_CANDIDATES_SQL_POSTGRES", "_PRODUCT_CANDIDATES_SQL",
                          "_LINK_COUNT_SQL", "_A2A_OPEN_COUNT_SQL", "_REAP_OPEN_COUNT_SQL"}
    ours = {name: sql for name, sql in statements.items() if name not in reads_other_tables}
    assert set(ours) == {"_LIVE_RECORD_SQL", "_DB_KEYS_SQL", "_INSERT_SQL_POSTGRES", "_LIFT_SQL", "_RECORD_SQL"}
    conn = await asyncpg.connect(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    failures = []
    try:
        for name, sql in sorted(ours.items()):
            order: list = []

            def positional(match):
                if match.group(1) not in order:
                    order.append(match.group(1))
                return f"${order.index(match.group(1)) + 1}"

            try:
                await conn.prepare(_BIND.sub(positional, sql))
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{name}: {type(exc).__name__}: {exc}")
    finally:
        await conn.close()
    # The candidate reads plan against the full migrated schema in tests/test_repo_sql_prepare_postgres.py;
    # this shared gate database may hold narrower copies of those tables.
    assert not failures, "\n".join(failures)


# The count statements read tables this shared gate database may hold in a narrower shape (other files create them
# with IF NOT EXISTS), or not at all. So the write tests build the six source tables, with the columns the counts
# read, in a private schema first on the search path, inside one transaction that is rolled back: nothing is left
# in the shared database, and no neighbour meets a narrow table.
_SOURCE_DDL = (
    "CREATE TABLE external_product_seeds (id TEXT PRIMARY KEY, status TEXT, domain TEXT, seed_data JSONB, "
    "canonical_url TEXT, destination_url TEXT)",
    "CREATE TABLE catalog_products (product_key TEXT PRIMARY KEY, source_domain TEXT, brand TEXT)",
    "CREATE TABLE catalog_offers (offer_id TEXT PRIMARY KEY, product_key TEXT, source_domain TEXT, "
    "suppression_reason TEXT, offer_payload JSONB)",
    "CREATE TABLE surface_click_events (click_id TEXT PRIMARY KEY, dest_domain TEXT, issued_at TIMESTAMPTZ, "
    "created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)",
    "CREATE TABLE a2a_rail_purchases (id TEXT PRIMARY KEY, merchant_domain TEXT, state TEXT, "
    "created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP, terminal_at TIMESTAMPTZ)",
    "CREATE TABLE reap_agentic_purchases (id TEXT PRIMARY KEY, merchant_domain TEXT, state TEXT, "
    "created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP, terminal_at TIMESTAMPTZ)",
)
_SOURCE_ROWS = (
    "INSERT INTO external_product_seeds VALUES "
    "('s1', 'active', 'www.examplestore.test', '{\"brand\": \"Brand Alpha\"}'), "
    "('s2', 'active', 'shop.examplestore.test', '{\"vendor\": \"BRAND ALPHA Inc.\"}'), "
    # The brand as serving reads it (row_keys.SEED_BRAND_PATHS): product.brand is not read.
    "('s8', 'active', 'examplestore.test', '{\"product\": {\"brand\": \"Brand Alpha\"}}'), "

    "('s3', 'active', 'examplestore.test', '{\"brand\": \"Brand Beta\"}'), "
    "('s4', 'disabled', 'examplestore.test', '{\"brand\": \"Brand Alpha\"}'), "
    "('s5', 'active', 'otherstore.test', '{\"brand\": \"Brand Alpha\"}'), "
    "('s6', 'active', 'examplestoreXtest', '{\"brand\": \"Brand Alpha\"}'), "
    # A lookalike that ENDS with the key but is another registrable domain, in every table: never counted.
    "('s7', 'active', 'badexamplestore.test', '{\"brand\": \"Brand Alpha\"}')",
    "INSERT INTO catalog_products VALUES ('p1', 'examplestore.test', 'Brand Alpha'), "
    "('p2', 'otherstore.test', 'Brand Alpha'), ('p3', 'badexamplestore.test', 'Brand Alpha')",
    # No domain column: the canonical URL is the address, port and 'www.' reduced away.
    "INSERT INTO external_product_seeds (id, status, domain, seed_data, canonical_url, destination_url) VALUES "
    "('s9', 'active', NULL, '{\"brand\": \"Brand Alpha\"}', 'https://www.examplestore.test:443/p/9', 'https://x.test/')",
    "INSERT INTO catalog_offers (offer_id, product_key, source_domain, suppression_reason, offer_payload) VALUES "
    "('o1', 'p1', NULL, NULL, '{\"destination_url\": \"https://www.examplestore.test/p/1\"}'), "
    "('o6', 'p1', NULL, NULL, '{\"destination_url\": \"https://click.linksynergy.com/x?murl=examplestore.test\"}')",
    "INSERT INTO catalog_offers VALUES "
    "('o2', 'p1', 'examplestore.test', 'quarantined'), "
    # An offer with no address of its own is not its product's seller by this count: the mark finds it by
    # merchant id (no record of this route covers one). An affiliate tracking link is not an address.
    "('o3', 'p2', NULL, NULL), ('o4', 'p1', NULL, NULL), ('o5', 'p1', 'badexamplestore.test', NULL)",
    "INSERT INTO surface_click_events (click_id, dest_domain, issued_at) VALUES "
    "('c1', 'examplestore.test', CURRENT_TIMESTAMP - INTERVAL '1 day'), "
    "('c2', 'examplestore.test', CURRENT_TIMESTAMP - INTERVAL '8 days'), "
    "('c3', 'otherstore.test', CURRENT_TIMESTAMP - INTERVAL '1 day'), "
    "('c4', 'badexamplestore.test', CURRENT_TIMESTAMP - INTERVAL '1 day')",
    "INSERT INTO a2a_rail_purchases (id, merchant_domain, state, terminal_at) VALUES "
    "('a1', 'examplestore.test', 'paying', NULL), "
    "('a2', 'examplestore.test', 'completed', CURRENT_TIMESTAMP + INTERVAL '1 hour'), "
    "('a3', 'examplestore.test', 'failed', CURRENT_TIMESTAMP - INTERVAL '1 hour'), "
    "('a4', 'badexamplestore.test', 'paying', NULL)",
    "INSERT INTO reap_agentic_purchases (id, merchant_domain, state, terminal_at) VALUES "
    "('r1', 'examplestore.test', 'failed', CURRENT_TIMESTAMP - INTERVAL '1 hour'), "
    "('r2', 'examplestore.test', 'processing', NULL)",
)
_EXPECTED_COUNTS = {
    # s1, s2 (a subdomain, brand from vendor) and s9 (its canonical URL); not s3 (another brand), s4 (disabled),
    # s5, s6, s7, s8 (product.brand is not read)
    "active_seed_rows": 3,
    # o1 (its payload's address); not o2 (suppressed), o3, o4 (no address), o5, o6 (an affiliate link)
    "unsuppressed_offers": 1,
    "catalog_products": 1,
    # c1; not c2 (older than the window), c3
    "issued_links_7d": 1,
    # a1, a2 (it ends after as_of, so it was open at as_of) and r2; not a3 or r1 (ended before as_of), not a4
    "open_checkouts": 3,
}


async def _with_private_sources(db, body):
    import uuid

    schema = f"seller_adm_src_{uuid.uuid4().hex[:8]}"
    transaction = await db.transaction()
    try:
        await db.execute(f"CREATE SCHEMA {schema}")
        await db.execute(f"SET LOCAL search_path TO {schema}, public")
        for statement in _SOURCE_DDL + _SOURCE_ROWS:
            await db.execute(statement)
        return await body()
    finally:
        await transaction.rollback()


async def test_write_then_lift_on_postgres_over_real_counts_and_the_database_key_check(m304):
    from datetime import datetime, timezone

    from services.seller_admission import exclusions

    async def body():
        domain, brand = "https://www.ExampleStore.test/", "BRAND ALPHA Inc."
        key = await exclusions.check_refusals(domain, brand)
        assert key == exclusions.ExclusionKey("examplestore.test", "brand alpha")
        as_of = datetime.now(timezone.utc)
        touched = await exclusions.count_touched(key, as_of)
        assert touched["unavailable"] == []
        assert touched["counts"] == _EXPECTED_COUNTS
        # Every status is marked: s4 (disabled) and o2 (suppressed) too.
        assert touched["marked_rows"] == {"external_product_seeds": 4, "catalog_offers": 2, "catalog_products": 1}
        assert touched["rows_to_mark"] == 7
        result = await exclusions.write_exclusion(
            domain=domain, brand=brand, evidence=[{"source": "https://www.example.com/notice", "read_at": "2026-11-28"}],
            owner_go_ref="owner-go-2026-11-29-a", confirm_counts=dict(touched["counts"]), as_of=as_of,
            requested_by_brand=False, reviewer="reviewer-a@example.com",
        )
        row = dict(await m304.fetch_one("SELECT * FROM seller_admissions WHERE id = :id", {"id": result["record_id"]}))
        assert (row["selling_domain"], row["brand_key"], row["market"], row["tier"]) == (
            "examplestore.test", "brand alpha", "*", "excluded")
        evidence = row["evidence"] if isinstance(row["evidence"], list) else json.loads(row["evidence"])
        assert evidence == [{"read_at": "2026-11-28", "source": "https://www.example.com/notice"}]
        assert await _for_row(m304, "shop.examplestore.test", "Brand Alpha", "US", None) == result["record_id"]
        with pytest.raises(exclusions.ExclusionRefused) as caught:
            await exclusions.check_refusals("examplestore.test", "Brand Alpha")
        assert caught.value.code == "live_record_exists"
        lifted = await exclusions.lift_exclusion(
            record_id=result["record_id"], owner_go_ref="owner-go-lift", reason="lifted", actor="reviewer-a@example.com")
        assert lifted["withdraw_owner_go_ref"] == "owner-go-lift"
        assert await _for_row(m304, "shop.examplestore.test", "Brand Alpha", "US", None) is None

    await _with_private_sources(m304, body)
    assert int(await m304.fetch_val("SELECT COUNT(*) FROM seller_admissions")) == 0, "rolled back with the sources"


@pytest.mark.parametrize("level", ["read_committed", "repeatable_read", "serializable"])
async def test_a_lift_304_refuses_is_the_named_refusal_and_not_a_fault(m304, level):
    """304 takes a withdrawal at READ COMMITTED only. Its refusal is an integrity error (check_violation), so the lift
    answers record_refused_by_database; any other SQLSTATE would reach the route as a fault."""
    from services.seller_admission import exclusions

    row = await m304.fetch_val(
        "INSERT INTO seller_admissions (selling_domain, brand_key, market, tier, origin) "
        "VALUES ('examplestore.test', 'brand alpha', '*', 'excluded', 'person') RETURNING id")
    lift = {"record_id": row, "owner_go_ref": "owner-go-lift", "reason": "lifted", "actor": "reviewer-a@example.com"}
    if level == "read_committed":
        async with m304.transaction(isolation=level):
            assert (await exclusions.lift_exclusion(**lift))["record_id"] == row
        return
    with pytest.raises(exclusions.ExclusionRefused) as caught:
        async with m304.transaction(isolation=level):
            await exclusions.lift_exclusion(**lift)
    assert caught.value.code == "record_refused_by_database"
    assert "READ COMMITTED only" in caught.value.detail["rule"]
    assert await _for_row(m304, "examplestore.test", "Brand Alpha", "US", None) == row


async def test_a_row_the_check_refuses_is_the_named_refusal_on_postgres(m304, monkeypatch):
    from datetime import datetime, timezone

    from services.seller_admission import exclusions

    async def not_registrable(*_a, **_k):
        return exclusions.ExclusionKey("Shop.ExampleStore.test", "brand alpha")

    monkeypatch.setattr(exclusions, "check_refusals", not_registrable)

    async def body():
        as_of = datetime.now(timezone.utc)
        touched = await exclusions.count_touched(exclusions.ExclusionKey("Shop.ExampleStore.test", "brand alpha"), as_of)
        with pytest.raises(exclusions.ExclusionRefused) as caught:
            await exclusions.write_exclusion(
                domain="x", brand="y", evidence=[{"source": "s", "read_at": "2026-11-28"}], owner_go_ref="go",
                confirm_counts=dict(touched["counts"]), as_of=as_of, requested_by_brand=False, reviewer="r",
            )
        assert caught.value.code == "record_refused_by_database"
        assert "ck_seller_admissions_domain_is_registrable" in caught.value.detail["rule"]

    await _with_private_sources(m304, body)


async def test_a_key_the_database_spells_differently_is_refused(m304):
    """Amendment 3 item 7, with a real disagreement: the database copy is replaced, for this test only, by one
    that keeps a trailing company suffix. The real function is put back however the test ends."""
    from services.seller_admission import exclusions

    try:
        await m304.execute(
            "CREATE OR REPLACE FUNCTION seller_brand_key(p_raw text) RETURNS text LANGUAGE sql IMMUTABLE STRICT AS "
            "$fn$ SELECT nullif(lower(btrim(p_raw)), '') $fn$")
        with pytest.raises(exclusions.ExclusionRefused) as caught:
            await exclusions.check_refusals("examplestore.test", "Brand Alpha Inc")
        assert caught.value.code == "key_mismatch_database"
        assert caught.value.detail["mismatch"]["brand_key"] == {"code": "brand alpha", "database": "brand alpha inc"}
        assert int(await m304.fetch_val("SELECT COUNT(*) FROM seller_admissions")) == 0
    finally:
        await _apply(_MIGRATION)
    assert await m304.fetch_val("SELECT seller_brand_key('Brand Alpha Inc')") == "brand alpha"


async def test_every_code_point_this_server_reads_otherwise_than_the_code_is_version_dependent(m304):
    """Every code point, through this server's NFKC (Postgres's own Unicode tables) and ICU lower case, alone and as a
    capital sigma's neighbour (whether the sigma ends the word): wherever the server and the code's Python differ, the
    code point is version-dependent or removed before anything else, so no code copy computes a key for it. On
    Postgres 15 here and 17 in CI. Against Unicode 15.1's NFKC the difference is the 62 Cyrillic modifier letters
    (U+1E030 to U+1E06D); under ICU 78 (Unicode 17) it found U+0295."""
    import unicodedata

    from services.seller_admission.brand_key import INVISIBLE_CODE_POINTS, is_version_dependent

    removed = {cp for a, b in INVISIBLE_CODE_POINTS for cp in range(a, b + 1)}
    rows = await m304.fetch_all(
        "SELECT n, normalize(chr(n), NFKC) AS nfkc, lower(chr(n) COLLATE \"und-x-icu\") AS low, "
        "right(lower(('a' || chr(n) || chr(931)) COLLATE \"und-x-icu\"), 1) AS after, "
        "substr(lower(('a' || chr(931) || chr(n)) COLLATE \"und-x-icu\"), 2, 1) AS before "
        "FROM generate_series(1, 1114111) n WHERE n NOT BETWEEN 55296 AND 57343")
    moved = []
    for r in rows:
        ch = chr(r["n"])
        python = (unicodedata.normalize("NFKC", ch), ch.lower(), ("a" + ch + "\u03a3").lower()[-1], ("a\u03a3" + ch).lower()[1])
        if (r["nfkc"], r["low"], r["after"], r["before"]) != python:
            moved.append(r["n"])
    outside = [f"{n:04X}" for n in moved if n not in removed and not is_version_dependent(chr(n))]
    assert outside == [], outside[:20]
    assert len(rows) == 0x110000 - 0x800 - 1

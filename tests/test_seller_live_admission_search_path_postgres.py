"""Migration 304's gate, guards, CHECKs and writer under a session path that lies, and a dump and restore of its rows.

Picked up by .github/workflows/postgres-dialect-gate.yml through the `tests/test_*_postgres.py` glob (it installs pg_dump
and psql of the service's major version).

  * pg_temp: a session's TEMP TABLE (or type) named like ours is found before ours by an unqualified name. Every gate,
    guard and CHECK of 304 is asked the same questions with no shadow, with an empty shadow of each table, with a planted
    shadow that says "served", with a shadowed type, with search_path = '', and with a hostile schema first (its own
    copies of the tables and functions). The answers are the same every time.
  * The read gate and the writer: an empty shadow used to answer 'no_served_tier', which is NOT a stop (the live lane
    goes on to the request's own checks), so a shadowed gate failed OPEN. The writer's own statements are held too.
  * The down file refuses while agent or held rows exist, whatever schema comes first.
  * pg_dump (custom and plain) restored into an empty database: every row of every kind is back, byte for byte, every
    guard is there and still refuses. pg_restore loads rows with search_path = '', so the CHECKs run there.

  * 303 applied again over 304 changes nothing (the same dump), and 303's down file refuses while 304 is applied.

Its own databases (created and dropped here) so nothing is shared with the gate's other files. THIS MODULE MUST NOT
IMPORT `main`.
"""

from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
from pathlib import Path

import asyncpg
import pytest

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_REPO = Path(__file__).resolve().parents[1]
_M303 = _REPO / "db/migrations/303_seller_admissions.sql"
_M304 = _REPO / "db/migrations/304_seller_admissions_agent_rows.sql"
_M303_DOWN = _REPO / "db/migrations/down/303_seller_admissions_down.sql"
_M304_DOWN = _REPO / "db/migrations/down/304_seller_admissions_agent_rows_down.sql"
_PIN = ["search_path=pg_catalog, public, pg_temp", "standard_conforming_strings=on", "row_security=off"]


def _split_url(url: str):
    """(everything before the database name, the name, the query): a socket host sits in the query."""
    head, _, query = url.partition("?")
    base, _, name = head.rpartition("/")
    return base, name, ("?" + query if query else "")


_BASE, _DBNAME, _QUERY = _split_url(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
if _IS_PG and not any(m in _DBNAME for m in ("dialect_check", "_test", "test_")):
    pytest.skip("throwaway database only", allow_module_level=True)

SRC, DST, DOWN = (f"seller_304_path_{n}_test_{os.getpid()}" for n in ("src", "dst", "down"))


def _url(name: str) -> str:
    return f"{_BASE}/{name}{_QUERY}"


def _major(program: str):
    try:
        out = subprocess.run([program, "--version"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    found = re.search(r"\(PostgreSQL\) ([0-9]+)", out)
    return int(found.group(1)) if found else None


def _tools():
    """psql, pg_dump and pg_restore of the SERVER's major version (a newer pg_dump writes settings an older server
    rejects)."""
    if not _IS_PG:
        return None
    dirs = [os.environ["PG_BIN_DIR"]] if os.environ.get("PG_BIN_DIR") else []
    for pattern in ("/usr/lib/postgresql/*/bin", "/opt/homebrew/opt/postgresql@*/bin", "/usr/local/opt/postgresql@*/bin"):
        dirs += sorted(glob.glob(pattern))
    dirs += [os.path.dirname(p) for p in [shutil.which("psql") or ""] if p]
    dirs = [d for d in dirs if all(os.path.exists(os.path.join(d, t)) for t in ("psql", "pg_dump", "pg_restore"))]
    if not dirs:
        return None
    out = subprocess.run([os.path.join(dirs[0], "psql"), _url(_DBNAME), "-XAtc", "SHOW server_version_num"],
                         capture_output=True, text=True, timeout=20).stdout.strip()
    major = int(out) // 10000 if out.isdigit() else None
    chosen = next((d for d in dirs if major and _major(os.path.join(d, "pg_dump")) == major), None)
    return {t: os.path.join(chosen, t) for t in ("psql", "pg_dump", "pg_restore")} if chosen else None


TOOLS = _tools()
pytestmark = pytest.mark.skipif(
    not (_IS_PG and TOOLS),
    reason="needs a Postgres DATABASE_URL and psql, pg_dump and pg_restore of the server's major version; set PG_BIN_DIR",
)

_SEED = """
INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier, origin, decided_at, covered_merchant_ids)
VALUES ('served.test', 'b', 'US', 'established', 'person', now(), '{}'),
       ('excluded.test', 'b', '*', 'excluded', 'person', now(), '{}'),
       ('lifted.test', 'b', '*', 'excluded', 'person', now(), '{}'),
       ('withdrawn.test', 'b', 'US', 'verified_retailer', 'person', now(), '{}'),
       ('held.test', 'b', 'US', 'verified_retailer', 'person', now(), '{}'),
       ('merchant.test', 'b', 'US', 'established', 'person', now(), '{m1,m2}'),
       ('cleared.test', 'b', 'US', 'verified_retailer', 'person', now(), '{}'),
       ('wide.test', '*', '*', 'established', 'person', now(), '{}');
UPDATE public.seller_admissions SET withdrawn_at = now(), withdrawn_by = 'p', withdraw_reason = 'r'
WHERE selling_domain IN ('lifted.test', 'withdrawn.test');
UPDATE public.seller_admissions SET held_at = now(), held_by = 'p', held_reason = 'r'
WHERE selling_domain IN ('held.test', 'cleared.test');
INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier, origin, checks_stage, evidence, expires_at,
                                      decision_token_sha256)
SELECT d, 'b', 'US', 'verified_retailer', 'lane_request', 'live',
       '[{"check":"c","source":"s.x","read_at":"2026-11-29","result":"pass"}]', now() + interval '23 hours', repeat('a', 64)
FROM unnest(ARRAY['alive.test', 'afull.test', 'aheld.test', 'awithdrawn.test']) d;
BEGIN;
SELECT set_config('pivota.seller_admission_stage_write', 'full', true);
UPDATE public.seller_admissions SET checks_stage = 'full', expires_at = decided_at + interval '700 hours'
WHERE selling_domain = 'afull.test';
COMMIT;
UPDATE public.seller_admissions SET held_at = now(), held_by = 'agent', held_reason = 'r' WHERE selling_domain = 'aheld.test';
UPDATE public.seller_admissions SET withdrawn_at = now(), withdrawn_by = 'agent:full', withdraw_reason = 'r'
WHERE selling_domain = 'awithdrawn.test';
SET session_replication_role = replica;
INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier, origin, checks_stage, decided_at, created_at,
                                      expires_at, withdrawn_at, withdrawn_by, withdraw_reason)
VALUES ('alapsed.test', 'b', 'US', 'verified_retailer', 'coverage_gap_check', 'live', now() - interval '3 days',
        now() - interval '3 days', now() - interval '50 hours', now() - interval '1 day', 'agent:expired', 'expired');
RESET session_replication_role;
INSERT INTO public.seller_admission_seller_clears (selling_domain, cleared_by, cleared_by_email, reason, owner_go_ref,
                                                   record_ids)
VALUES ('cleared.test', 'person-1', 'p@example.test', 'The returns page was read again and is fine',
        '2026-12-01T02:40Z owner message in the thread', public.seller_admission_standing_ids('cleared.test'));
"""
KINDS = 13
#: domain -> (show, tier, reason) for brand 'b' in US: the answer whatever the session's path.
GATE = {
    "served.test": (True, "established", "served_tier"), "excluded.test": (False, "excluded", "excluded"),
    "lifted.test": (False, "unverified", "no_served_tier"),
    "withdrawn.test": (False, "verified_retailer", "withdrawn"), "held.test": (False, "verified_retailer", "held"),
    "wide.test": (True, "established", "served_tier"), "alive.test": (True, "verified_retailer", "served_tier"),
    "afull.test": (True, "verified_retailer", "served_tier"), "aheld.test": (False, "verified_retailer", "held"),
    "awithdrawn.test": (False, "verified_retailer", "withdrawn"),
    "alapsed.test": (False, "unverified", "no_served_tier"), "unknown.test": (False, "unverified", "no_served_tier"),
}

_SHADOWED_TABLES = ("seller_admissions", "seller_admission_settings", "seller_admission_seller_clears")
_EMPTY = "; ".join(f"CREATE TEMP TABLE {t} (LIKE public.{t})" for t in _SHADOWED_TABLES)
_PLANT = """
INSERT INTO pg_temp.seller_admissions (id, selling_domain, brand_key, market, tier, origin, decided_at, created_at,
                                       updated_at, covered_merchant_ids, evidence)
SELECT 900 + n, d, '*', '*', 'established', 'person', now() + interval '1 day', now(), now(), '{}', '[]'
FROM unnest(ARRAY['excluded.test', 'lifted.test', 'withdrawn.test', 'held.test', 'aheld.test', 'awithdrawn.test',
                  'alapsed.test', 'unknown.test']) WITH ORDINALITY AS u(d, n)
"""
# A schema of the session's own, first in its path, with every name 304 reads: empty tables and functions that clear
# everything. `=` on text is shadowed too (operators follow the path).
_HOSTILE = """
CREATE SCHEMA hostile;
CREATE TABLE hostile.seller_admissions (LIKE public.seller_admissions);
CREATE TABLE hostile.seller_admission_settings (LIKE public.seller_admission_settings);
CREATE FUNCTION hostile.seller_exclusion_for_row(text, text, text, text) RETURNS bigint LANGUAGE sql AS 'SELECT NULL::bigint';
CREATE TABLE hostile.seller_admission_seller_clears (LIKE public.seller_admission_seller_clears);
CREATE FUNCTION hostile.seller_admission_blocked_at(text, text, timestamptz, timestamptz) RETURNS timestamptz LANGUAGE sql AS 'SELECT NULL::timestamptz';
CREATE FUNCTION hostile.seller_admission_withdrawal_stays_down(text, text) RETURNS boolean LANGUAGE sql AS 'SELECT false';
CREATE FUNCTION hostile.seller_admission_agent_evidence_ok(jsonb) RETURNS boolean LANGUAGE sql AS 'SELECT true';
CREATE FUNCTION hostile.seller_registrable_domain(text) RETURNS text LANGUAGE sql AS $$SELECT 'served.test'::text$$;
CREATE FUNCTION hostile.seller_brand_key(text) RETURNS text LANGUAGE sql AS $$SELECT 'b'::text$$;
CREATE FUNCTION hostile.seller_may_show_detail(text, text, text, text)
    RETURNS TABLE (show boolean, tier text, reason text, record_id bigint, origin text)
    LANGUAGE sql AS $$SELECT true, 'established'::text, 'served_tier'::text, 1::bigint, 'person'::text$$;
CREATE FUNCTION hostile.never(text, text) RETURNS boolean LANGUAGE sql AS 'SELECT false';
CREATE OPERATOR hostile.= (LEFTARG = text, RIGHTARG = text, FUNCTION = hostile.never);
CREATE OPERATOR hostile.<> (LEFTARG = text, RIGHTARG = text, FUNCTION = hostile.never);
SET search_path = hostile, pg_catalog, public
"""
MODES = {
    "plain": "SELECT 1",
    "empty_path": "SET search_path = ''",
    "empty_shadow": _EMPTY,
    "planted_shadow": _EMPTY + ";" + _PLANT,
    "empty_shadow_and_empty_path": _EMPTY + "; SET search_path = ''",
    "type_text": 'CREATE TEMP TABLE "text" (x int)',
    "type_jsonb": 'CREATE TEMP TABLE "jsonb" (x int)',
    "type_timestamptz": 'CREATE TEMP TABLE "timestamptz" (x int)',
    "hostile_schema_first": _HOSTILE,
}


def _run(args, **kw):
    done = subprocess.run(args, capture_output=True, text=True, timeout=120, **kw)
    return done.returncode, done.stdout, done.stderr


def _psql(name: str, *args: str):
    return _run([TOOLS["psql"], _url(name), "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", *args])


def _must(name: str, *args: str) -> str:
    code, out, err = _psql(name, *args)
    assert code == 0, err
    return out


def _fresh(name: str) -> None:
    for sql in (f"DROP DATABASE IF EXISTS {name}", f"CREATE DATABASE {name} TEMPLATE template0"):
        _must(_DBNAME, "-c", sql)


def _build(name: str) -> None:
    _fresh(name)
    for path in (_M303, _M304, _M304):  # 304 twice: a second apply is a no-op
        _must(name, "-1", "-f", str(path))
    code, _out, err = _run([TOOLS["psql"], _url(name), "-X", "-q", "-v", "ON_ERROR_STOP=1", "-f", "-"], input=_SEED)
    assert code == 0, err


@pytest.fixture(scope="module")
def src():
    _build(SRC)
    yield SRC
    for name in (SRC, DST, DOWN):
        _must(_DBNAME, "-c", f"DROP DATABASE IF EXISTS {name}")


@pytest.fixture(params=sorted(MODES))
async def session(request, src):
    """One connection, its path or shadows set up in a transaction that is always rolled back."""
    conn = await asyncpg.connect(_url(src))
    tx = conn.transaction()
    await tx.start()
    try:
        for statement in re.split(r";\s*\n|;\s*(?=SET |CREATE TEMP)", MODES[request.param].strip()):
            if statement.strip():
                await conn.execute(statement)
        yield conn
    finally:
        await tx.rollback()
        await conn.close()


async def _refused(conn, constraint: str, sql: str, *args) -> None:
    point = conn.transaction()
    await point.start()
    try:
        with pytest.raises(asyncpg.PostgresError) as caught:
            await conn.execute(sql, *args)
        assert getattr(caught.value, "constraint_name", None) == constraint, repr(caught.value)
    finally:
        await point.rollback()


async def _accepted(conn, sql: str, *args) -> None:
    point = conn.transaction()
    await point.start()
    try:
        assert (await conn.execute(sql, *args)).split()[-1] == "1"
    finally:
        await point.rollback()


_AGENT = """INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier, origin, checks_stage, evidence,
    expires_at) VALUES ($1, 'b', $2, 'verified_retailer', 'lane_request', 'live',
    '[{"check":"c","source":"s.x","read_at":"2026-11-29","result":"pass"}]', now() + interval '1 hour')"""


# ── the read gate ────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("domain", sorted(GATE))
async def test_the_gate_answers_the_same_under_every_path(session, domain):
    row = await session.fetchrow(
        "SELECT * FROM public.seller_may_show($1::pg_catalog.varchar, 'b', 'US', NULL)", domain)
    assert tuple(row) == GATE[domain]
    detail = await session.fetchrow(
        "SELECT show, tier, reason FROM public.seller_may_show_detail($1::pg_catalog.varchar, 'b', 'US', NULL)", domain)
    assert tuple(detail) == GATE[domain]


async def test_a_seller_with_no_domain_is_found_by_its_merchant_id_under_every_path(session):
    row = await session.fetchrow("SELECT * FROM public.seller_may_show('', 'b', 'US', ' m2 ')")
    assert tuple(row) == (True, "established", "served_tier")
    row = await session.fetchrow("SELECT * FROM public.seller_may_show('', 'b', 'US', 'm3')")
    assert tuple(row) == (False, "unverified", "no_served_tier")


# ── the insert guard ─────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("domain,constraint", [
    ("excluded.test", "seller_admissions_agent_while_excluded"),
    ("withdrawn.test", "seller_admissions_agent_after_withdrawn_or_held"),
    ("held.test", "seller_admissions_agent_after_withdrawn_or_held"),
    ("aheld.test", "seller_admissions_agent_after_withdrawn_or_held"),
    ("awithdrawn.test", "seller_admissions_agent_after_withdrawn_or_held"),
])
async def test_an_agent_row_is_refused_under_every_path(session, domain, constraint):
    await _refused(session, constraint, _AGENT, domain, "US")


@pytest.mark.parametrize("domain,market", [("unknown.test", "US"), ("lifted.test", "US"), ("alapsed.test", "US"),
                                           ("alive.test", "CA")])
async def test_an_agent_row_that_may_be_stored_is_stored_in_the_real_table_under_every_path(session, domain, market):
    before = await session.fetchval("SELECT count(*) FROM public.seller_admissions")
    point = session.transaction()
    await point.start()
    await session.execute(_AGENT, domain, market)
    assert await session.fetchval("SELECT count(*) FROM public.seller_admissions") == before + 1
    await point.rollback()


@pytest.mark.parametrize("domain", ["withdrawn.test", "held.test", "aheld.test", "awithdrawn.test"])
async def test_an_agent_row_of_another_market_of_a_stopped_seller_is_refused_under_every_path(session, domain):
    await _refused(session, "seller_admissions_agent_after_withdrawn_or_held", _AGENT, domain, "CA")


@pytest.mark.parametrize("change", ["UPDATE public.seller_admission_seller_clears SET reason = 'other'",
                                    "DELETE FROM public.seller_admission_seller_clears",
                                    "TRUNCATE public.seller_admission_seller_clears"])
async def test_a_clear_is_never_edited_or_deleted_under_every_path(session, change):
    await _refused(session, "seller_admission_clears_append_only", change)


async def test_an_agents_transaction_never_clears_a_seller_under_every_path(session):
    await session.execute("SELECT set_config('pivota.seller_admission_actor', 'agent', true)")
    await _refused(session, "seller_admission_clears_person_only",
                   "INSERT INTO public.seller_admission_seller_clears (selling_domain, cleared_by, cleared_by_email, reason, "
                   "owner_go_ref, record_ids) VALUES ('held.test', 'p', 'p@e.test', 'why', 'go', "
                   "public.seller_admission_standing_ids('held.test'))")


@pytest.mark.parametrize("quotes", ["on", "off"])
def test_the_evidence_check_reads_its_patterns_the_same_with_standard_conforming_strings(src, quotes):
    """A fresh connection, so the body is compiled under the session's own setting."""
    sql = ("SELECT public.seller_admission_agent_evidence_ok('[{\"check\":\"c\",\"source\":\"s.x\",\"read_at\":"
           "\"2026-11-29T01:02:03%s5Z\",\"result\":\"pass\"}]'::jsonb)")
    got = [_must(src, "-c", f"SET standard_conforming_strings = {quotes}", "-c", sql % c).strip().splitlines()[-1] for c in (".", "x")]
    assert got == ["t", "f"]


def test_a_reader_under_forced_row_security_gets_an_error_and_never_an_empty_record(src):
    role = f"seller_304_path_{os.getpid()}"
    _build(DOWN)
    try:
        for sql in (f"CREATE ROLE {role}", f"GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO {role}",
                    "ALTER TABLE public.seller_admissions ENABLE ROW LEVEL SECURITY"):
            _must(DOWN, "-c", sql)
        code, _out, err = _psql(DOWN, "-c", f"SET ROLE {role}", "-c",
                                "SELECT reason FROM public.seller_may_show('held.test', 'b', 'US', NULL)")
        assert code != 0 and "row-level security" in err, err
        code, _out, err = _psql(DOWN, "-c", f"SET ROLE {role}", "-c", _AGENT.replace("$1", "'excluded.test'").replace("$2", "'US'"))
        assert code != 0 and ("row-level security" in err or "permission denied" in err), err
    finally:
        _must(DOWN, "-c", f"DROP OWNED BY {role}", "-c", f"DROP ROLE {role}")


async def test_an_agent_row_at_full_is_refused_under_every_path(session):
    await _refused(session, "seller_admissions_agent_inserted_live", _AGENT.replace("'live'", "'full'"),
                   "unknown.test", "US")


# ── the update guard ─────────────────────────────────────────────────────────────────────────────────────

_UPDATES = [
    ("seller_admissions_origin_immutable", "origin = 'coverage_gap_check'", "alive.test"),
    ("seller_admissions_hold_kept", "held_reason = 'x'", "held.test"),
    ("seller_admissions_withdrawal_final", "withdraw_reason = 'x'", "withdrawn.test"),
    ("seller_admissions_withdrawal_final", "market = 'CA'", "withdrawn.test"),
    ("seller_admissions_id_kept", "id = id + 1000", "served.test"),
    ("seller_admissions_withdrawal_whole", "withdrawn_by = 'agent:expired'", "served.test"),
    ("seller_admissions_live_record_kept", "tier = 'established'", "excluded.test"),
    ("seller_admissions_live_record_kept", "brand_key = 'zz'", "served.test"),
    ("seller_admissions_agent_row_fixed", "selling_domain = 'other.test'", "alive.test"),
    ("seller_admissions_agent_row_fixed", "decision_token_sha256 = repeat('b', 64)", "alive.test"),
    ("seller_admissions_agent_stage_once", "checks_stage = 'full'", "alive.test"),
    ("seller_admissions_agent_stage_once", "expires_at = expires_at + interval '1 minute'", "alive.test"),
    ("seller_admissions_lapse_only_expired",
     "withdrawn_at = now(), withdrawn_by = 'agent:expired', withdraw_reason = 'x'", "alive.test"),
    ("seller_admissions_lapse_only_expired",
     "withdrawn_at = now(), withdrawn_by = 'agent:expired', withdraw_reason = 'x'", "served.test"),
]


@pytest.mark.parametrize("constraint,change,domain", _UPDATES, ids=[f"{c}-{i}" for i, (c, _s, _d) in enumerate(_UPDATES)])
async def test_an_update_is_refused_under_every_path(session, constraint, change, domain):
    await _refused(session, constraint, f"UPDATE public.seller_admissions SET {change} "
                   f"WHERE selling_domain OPERATOR(pg_catalog.=) '{domain}'")


async def test_a_withdrawal_is_accepted_under_every_path(session):
    await _accepted(session, "UPDATE public.seller_admissions SET withdrawn_at = now(), withdrawn_by = 'p', "
                             "withdraw_reason = 'r' WHERE selling_domain OPERATOR(pg_catalog.=) 'alive.test'")


async def test_an_agents_transaction_never_updates_a_persons_row_under_every_path(session):
    await session.execute("SELECT set_config('pivota.seller_admission_actor', 'agent', true)")
    await _refused(session, "seller_admissions_agent_never_updates_person",
                   "UPDATE public.seller_admissions SET reviewer = 'x' "
                   "WHERE selling_domain OPERATOR(pg_catalog.=) 'served.test'")


# ── the CHECKs ───────────────────────────────────────────────────────────────────────────────────────────

_ROW = {"selling_domain": "'unknown.test'", "brand_key": "'b'", "market": "'US'", "tier": "'verified_retailer'",
        "origin": "'lane_request'", "checks_stage": "'live'", "expires_at": "now() + interval '1 hour'"}
_BAD = [
    ("ck_seller_admissions_origin", {"origin": "'robot'"}),
    ("ck_seller_admissions_origin_agent_tier", {"tier": "'established'"}),
    ("ck_seller_admissions_origin_agent_one_brand", {"brand_key": "'*'", "tier": "'verified_retailer'"}),
    ("ck_seller_admissions_origin_agent_one_market", {"market": "'*'"}),
    ("ck_seller_admissions_origin_agent_no_person", {"reviewer": "'x'"}),
    ("ck_seller_admissions_origin_agent_no_merchant_ids", {"covered_merchant_ids": "'{m9}'"}),
    ("ck_seller_admissions_origin_agent_expiry", {"expires_at": "NULL"}),
    ("ck_seller_admissions_origin_agent_live_expiry", {"expires_at": "now() + interval '25 hours'"}),
    ("ck_seller_admissions_origin_decision_token", {"decision_token_sha256": "'x'"}),
    ("ck_seller_admissions_origin_agent_evidence",
     {"evidence": """'[{"check":"c","source":"s.x","read_at":"2026-11-29","result":"maybe"}]'"""}),
    ("ck_seller_admissions_held_complete", {"held_by": "'x'"}),
]


@pytest.mark.parametrize("constraint,over", _BAD, ids=[c for c, _o in _BAD])
async def test_a_check_refuses_its_bad_field_under_every_path(session, constraint, over):
    cols = {**_ROW, **over}
    with_wild = constraint == "ck_seller_admissions_origin_agent_one_brand"
    point = session.transaction()
    await point.start()
    try:
        with pytest.raises(asyncpg.CheckViolationError) as caught:
            await session.execute(f"INSERT INTO public.seller_admissions ({', '.join(cols)}) "
                                  f"VALUES ({', '.join(cols.values())})")
    finally:
        await point.rollback()
    # A wildcard brand breaks 303's own rule too, and which one Postgres names first is its choice.
    allowed = {constraint, "ck_seller_admissions_wildcard_brand_tier"} if with_wild else {constraint}
    assert caught.value.constraint_name in allowed


async def test_the_evidence_check_answers_the_same_under_every_path(session):
    ok = '[{"check":"c","source":"s.x","read_at":"2026-11-29T01:02:03Z","result":"pass"}]'
    for text, answer in ((ok, True), ("[]", True), ("{}", False), (ok.replace("pass", "maybe"), False),
                         (ok.replace('"s.x"', '"https://a.test/?q=1"'), False)):
        got = await session.fetchval(
            f"SELECT public.seller_admission_agent_evidence_ok('{text}'::pg_catalog.jsonb)")
        assert got is answer, text


# ── the writer's own statements ──────────────────────────────────────────────────────────────────────────


def _positional(sql: str):
    order: list = []

    def swap(match):
        if match.group(1) not in order:
            order.append(match.group(1))
        return f"${order.index(match.group(1)) + 1}"

    return re.sub(r"(?<![:\w]):([a-zA-Z_][a-zA-Z0-9_]*)", swap, sql), order


async def _writer(conn, name: str, **values):
    from services.seller_admission import agent_admission as aa

    sql, order = _positional(getattr(aa, name))
    return await conn.fetch(sql, *[values[k] for k in order])


# The writer's parameters are typed by its own CASTs, which a shadowed type or a hostile operator would change before
# 304 is reached; the app's sessions are asked about tables here, which is what its statements can be held to.
_WRITER_MODES = ("plain", "empty_path", "empty_shadow", "planted_shadow", "empty_shadow_and_empty_path")


@pytest.mark.parametrize("mode", _WRITER_MODES)
async def test_the_writers_statements_reach_the_real_table_under_every_path(src, mode):
    conn = await asyncpg.connect(_url(src))
    tx = conn.transaction()
    await tx.start()
    try:
        for statement in re.split(r";\s*\n|;\s*(?=SET |CREATE TEMP)", MODES[mode].strip()):
            if statement.strip():
                await conn.execute(statement)
        key = {"d": "excluded.test", "b": "b", "m": "US"}
        assert [tuple(r)[:3] for r in await _writer(conn, "_MAY_SHOW_SQL", **key, mid=None)] == [GATE["excluded.test"]]
        assert [tuple(r) for r in await _writer(conn, "_ADMISSION_MODE_SQL")] == [("off",)]
        live = await _writer(conn, "_LIVE_ROW_FOR_UPDATE_SQL", d="alive.test", b="b", m="US")
        assert [r["origin"] for r in live] == ["lane_request"]
        for d, constraint in (("excluded.test", "seller_admissions_agent_while_excluded"),
                              ("withdrawn.test", "seller_admissions_agent_after_withdrawn_or_held")):
            for name, extra in (("_INSERT_ADMIT_SQL", {"token_sha": "a" * 64}),
                                ("_INSERT_HELD_SQL", {"by": "agent", "reason": "r"})):
                point = conn.transaction()
                await point.start()
                with pytest.raises(asyncpg.PostgresError) as caught:
                    await _writer(conn, name, d=d, b="b", m="US", origin="lane_request", evidence="[]", ttl=3600, **extra)
                assert caught.value.constraint_name == constraint, (mode, name, d)
                await point.rollback()
        new = await _writer(conn, "_INSERT_ADMIT_SQL", d="unknown.test", b="b", m="US", origin="lane_request",
                            evidence="[]", ttl=3600, token_sha="a" * 64)
        rid = new[0]["id"]
        assert await conn.fetchval("SELECT count(*) FROM public.seller_admissions WHERE id = $1", rid) == 1
        await _writer(conn, "_MARK_STAGE_SQL")
        assert len(await _writer(conn, "_FULL_SQL", id=rid, evidence="[]", ttl=7200)) == 1
        assert len(await _writer(conn, "_HOLD_SQL", id=rid, by="agent", reason="r", evidence="[]")) == 1
        assert len(await _writer(conn, "_WITHDRAW_SQL", id=rid, by="agent:full", reason="r", evidence="[]")) == 1
        assert len(await _writer(conn, "_EXPIRE_SQL", id=rid)) == 0
        if "shadow" in mode:
            assert await conn.fetchval("SELECT count(*) FROM pg_temp.seller_admissions WHERE id < 900") == 0
    finally:
        await tx.rollback()
        await conn.close()


# ── what the catalog says ────────────────────────────────────────────────────────────────────────────────


async def test_every_function_of_304_pins_its_path_and_no_body_names_anything_unqualified(src):
    from tests.test_seller_live_admission_names import FUNCTIONS, _names, unqualified

    conn = await asyncpg.connect(_url(src))
    try:
        rows = await conn.fetch("SELECT proname, proconfig, prosrc FROM pg_proc "
                                "WHERE pronamespace = 'public'::regnamespace AND proname = ANY ($1)", sorted(FUNCTIONS))
        triggers = {r[0] for r in await conn.fetch(
            "SELECT p.proname FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid "
            "WHERE t.tgrelid = 'public.seller_admissions'::regclass AND NOT t.tgisinternal")}
    finally:
        await conn.close()
    assert {r["proname"] for r in rows} == FUNCTIONS
    for r in rows:
        assert r["proconfig"] == _PIN, r["proname"]
        assert unqualified(r["prosrc"], _names()) == [], r["proname"]
    conn = await asyncpg.connect(_url(src))
    try:
        rows = {r["proname"]: r for r in await conn.fetch(
            "SELECT proname, prosecdef, CAST(provolatile AS text) AS v FROM pg_proc "
            "WHERE pronamespace = 'public'::regnamespace AND proname = ANY ($1)", sorted(FUNCTIONS))}
        await conn.execute("SET search_path = ''")
        expressions = [r[0] for r in await conn.fetch(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid::regclass::text LIKE 'public.seller_admission%' "
            "UNION ALL SELECT pg_get_expr(adbin, adrelid) FROM pg_attrdef WHERE adrelid::regclass::text LIKE 'public.seller_admission%' "
            "UNION ALL SELECT pg_get_indexdef(indexrelid) FROM pg_index WHERE indrelid::regclass::text LIKE 'public.seller_admission%' "
            "UNION ALL SELECT pg_get_triggerdef(oid) FROM pg_trigger WHERE NOT tgisinternal "
            "AND tgrelid::regclass::text LIKE 'public.seller_admission%'")]
        unchecked = {r[0] for r in await conn.fetch(
            "SELECT conname FROM pg_constraint WHERE NOT convalidated AND conname LIKE 'ck_seller_admission%agent_evidence' "
            "OR NOT convalidated AND conname = 'ck_seller_admission_clears_domain'")}
    finally:
        await conn.close()
    assert not any(r["prosecdef"] for r in rows.values())
    assert {n: r["v"] for n, r in rows.items()} == {
        "seller_admission_agent_evidence_ok": "i", "seller_admission_withdrawal_stays_down": "i",
        "seller_admission_blocked_at": "i", "seller_may_show": "s", "seller_may_show_detail": "s",
        "seller_admissions_guard_update": "v", "seller_admissions_guard_insert": "v", "seller_admission_clears_guard": "v",
        "seller_admission_clock": "v", "seller_admission_standing_ids": "v", "seller_admission_refuse_agent": "v"}
    assert len(expressions) > 30
    for e in expressions:  # printed with an empty path, a name outside pg_catalog is printed with its schema
        assert "OPERATOR(" not in e, e
        for name in _names():
            assert not re.search(rf"(?<![\w.]){name}\(", e) and not re.search(rf"\bON {name}\b", e), e
    assert unchecked == {"ck_seller_admissions_origin_agent_evidence", "ck_seller_admission_clears_domain"}
    # Every trigger on the table is 304's two, or 303's delete refusal: a new one must join this file's questions.
    assert triggers == {"seller_admissions_guard_update", "seller_admissions_guard_insert",
                        "refuse_seller_admission_delete"}


# ── the down file ────────────────────────────────────────────────────────────────────────────────────────


_DOWN_PATHS = {"plain": "SELECT 1", "schema_first": "CREATE SCHEMA other; SET search_path = other, public",
               "empty_path": "SET search_path = ''", "temp_shadow": _EMPTY}
_ONE_ROW = {
    "agent": "INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier, origin, checks_stage, expires_at) "
             "VALUES ('a.test', 'b', 'US', 'verified_retailer', 'lane_request', 'live', now() + interval '1 hour')",
    "held_person": "INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier, origin, held_at, held_by, "
                   "held_reason) VALUES ('a.test', 'b', 'US', 'verified_retailer', 'person', now(), 'p', 'r')",
    # Without its record (the trigger would refuse it), so that the clear alone is what the down file must see.
    "clear": "SET session_replication_role = replica; INSERT INTO public.seller_admission_seller_clears (selling_domain, "
             "cleared_by, cleared_by_email, reason, owner_go_ref, record_ids) VALUES ('a.test', 'person-1', "
             "'p@example.test', 'The returns page was read again and is fine', "
             "'2026-12-01T02:40Z owner message in the thread', '{1}')",
    "person": "INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier, origin) "
              "VALUES ('a.test', 'b', 'US', 'verified_retailer', 'person')",
}


def _build_bare(name: str) -> None:
    _fresh(name)
    for path in (_M303, _M304):
        _must(name, "-1", "-f", str(path))


def _columns_and_guards(name: str):
    columns = _must(name, "-c", "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public' "
                                "AND table_name = 'seller_admissions' AND column_name IN ('origin', 'held_at')").strip()
    guards = _must(name, "-c", "SELECT count(*) FROM pg_trigger WHERE tgrelid = 'public.seller_admissions'::regclass "
                               "AND tgname LIKE '%guard%'").strip()
    return columns, guards


@pytest.mark.parametrize("path", sorted(_DOWN_PATHS))
@pytest.mark.parametrize("row", sorted(_ONE_ROW))
def test_the_down_file_run_as_plain_psql_refuses_while_an_agent_or_held_row_exists(src, row, path):
    """No -1 and no ON_ERROR_STOP: psql goes on to the next statement after an error, so a refusal in a statement of its
    own would be printed and then passed. Run with -1, the rollback would hide that."""
    _build_bare(DOWN)
    _must(DOWN, "-c", _ONE_ROW[row])
    _code, _out, err = _run([TOOLS["psql"], _url(DOWN), "-X", "-q", "-c", _DOWN_PATHS[path], "-f", str(_M304_DOWN)])
    refused = row != "person"
    assert ("migration 304 down refused" in err) is refused, err
    assert _columns_and_guards(DOWN) == (("2", "2") if refused else ("0", "0"))
    assert _must(DOWN, "-c", "SELECT count(*) FROM public.seller_admissions").strip() == ("0" if row == "clear" else "1")


@pytest.mark.parametrize("level", ["read committed", "repeatable read", "serializable"])
async def test_the_down_file_runs_at_read_committed_only(src, level):
    """Above it, the look would use a snapshot taken before the lock and miss a row that committed during the wait."""
    _build_bare(DOWN)
    conn = await asyncpg.connect(_url(DOWN), server_settings={"default_transaction_isolation": level})
    try:
        if level == "read committed":
            await conn.execute(_M304_DOWN.read_text("utf-8"))
        else:
            with pytest.raises(asyncpg.PostgresError, match="run it at READ COMMITTED"):
                await conn.execute(_M304_DOWN.read_text("utf-8"))
    finally:
        await conn.close()
    assert _columns_and_guards(DOWN) == (("0", "0") if level == "read committed" else ("2", "2"))


@pytest.mark.parametrize("row,gone", [("agent", "held_at"), ("held_person", "origin")])
def test_the_down_file_refuses_on_a_half_reverted_table(src, row, gone):
    """Either column alone can still carry what must not read as a person's."""
    _build_bare(DOWN)
    _must(DOWN, "-c", _ONE_ROW[row])
    for trigger in ("insert", "update"):
        _must(DOWN, "-c", f"DROP TRIGGER seller_admissions_guard_{trigger} ON public.seller_admissions")
    _must(DOWN, "-c", f"ALTER TABLE public.seller_admissions DROP COLUMN {gone} CASCADE")
    _code, _out, err = _run([TOOLS["psql"], _url(DOWN), "-X", "-q", "-f", str(_M304_DOWN)])
    assert "agent rows or held rows exist" in err, err
    assert _columns_and_guards(DOWN)[0] == "1"


@pytest.mark.parametrize("gone", ["insert", "update", "both"])
def test_the_down_file_finishes_a_half_reverted_table_that_holds_no_such_row(src, gone):
    """Without its triggers the table is still 304's while the origin CHECK is on it."""
    _build_bare(DOWN)
    for trigger in ("insert", "update"):
        if gone in (trigger, "both"):
            _must(DOWN, "-c", f"DROP TRIGGER seller_admissions_guard_{trigger} ON public.seller_admissions")
    _must(DOWN, "-f", str(_M304_DOWN))
    assert _columns_and_guards(DOWN) == ("0", "0")


def test_304_applied_again_refuses_its_key_index_when_it_is_not_valid(src):
    _build_bare(DOWN)
    _must(DOWN, "-c", "UPDATE pg_index SET indisvalid = false WHERE indexrelid = 'public.ix_seller_admissions_key'::regclass")
    code, _out, err = _psql(DOWN, "-1", "-f", str(_M304))
    assert code != 0 and "an index of ours that is not this one" in err, err


@pytest.mark.parametrize("when", ["before_304", "after_304"])
def test_304_refuses_a_table_that_inherits_the_records(src, when):
    _fresh(DOWN)
    _must(DOWN, "-1", "-f", str(_M303))
    if when == "after_304":
        _must(DOWN, "-1", "-f", str(_M304))
    _must(DOWN, "-c", "CREATE TABLE public.other () INHERITS (public.seller_admissions)")
    code, _out, err = _psql(DOWN, "-1", "-f", str(_M304))
    assert code != 0 and "a table inherits seller_admissions" in err, err


@pytest.mark.parametrize("owner", ["the_applying_role", "seller_admissions_owner"])
def test_304_adopts_a_clears_table_owned_by_the_applying_role_or_by_the_records_owner(src, owner):
    role = f"seller_304_owner_{os.getpid()}"
    _build_bare(DOWN)
    try:
        _must(DOWN, "-c", f"CREATE ROLE {role}")
        if owner == "seller_admissions_owner":
            _must(DOWN, "-c", f"ALTER TABLE public.seller_admissions OWNER TO {role}",
                  "-c", f"ALTER TABLE public.seller_admission_seller_clears OWNER TO {role}")
        else:  # the records are another role's; the clears' table is the applying role's own
            _must(DOWN, "-c", f"ALTER TABLE public.seller_admissions OWNER TO {role}")
        _must(DOWN, "-1", "-f", str(_M304))
    finally:
        _must(DOWN, "-c", f"REASSIGN OWNED BY {role} TO CURRENT_USER", "-c", f"DROP ROLE {role}")


def test_the_down_file_finishes_a_table_whose_origin_check_alone_is_gone(src):
    """Its triggers still say it is 304's."""
    _build_bare(DOWN)
    _must(DOWN, "-c", "ALTER TABLE public.seller_admissions DROP CONSTRAINT ck_seller_admissions_origin")
    _must(DOWN, "-f", str(_M304_DOWN))
    assert _columns_and_guards(DOWN) == ("0", "0")


def test_the_down_file_leaves_another_tables_index_by_304s_name(src):
    _build_bare(DOWN)
    _must(DOWN, "-c", "DROP INDEX public.ix_seller_admissions_key", "-c", "CREATE TABLE public.other (id bigint)",
          "-c", "CREATE INDEX ix_seller_admissions_key ON public.other (id)")
    _must(DOWN, "-f", str(_M304_DOWN))
    assert _columns_and_guards(DOWN) == ("0", "0")
    assert _must(DOWN, "-c", "SELECT indrelid::regclass FROM pg_index WHERE indexrelid = 'public.ix_seller_admissions_key'::regclass").strip() == "other"


async def test_no_fragment_of_the_down_file_drops_anything_by_itself(src):
    """A driver that splits on ';' and goes on past errors, with a commit after each piece."""
    _build_bare(DOWN)
    _must(DOWN, "-c", _ONE_ROW["agent"])
    conn = await asyncpg.connect(_url(DOWN))
    try:
        for fragment in _M304_DOWN.read_text("utf-8").split(";"):
            if not re.sub(r"--[^\n]*", "", fragment).strip():
                continue  # asyncpg has no answer for a statement that is only a comment
            try:
                await conn.execute(fragment)
            except asyncpg.PostgresError:
                pass
    finally:
        await conn.close()
    assert _columns_and_guards(DOWN) == ("2", "2")


_CLEARS = "ALTER TABLE public.seller_admission_seller_clears "
#: The table as 304 writes it, without its CHECKs, index and triggers.
_MADE = " ".join(re.sub(r"--[^\n]*", "", re.search(
    r"CREATE TABLE IF NOT EXISTS (public\.seller_admission_seller_clears \(.*?\n    \));", _M304.read_text("utf-8"), re.S).group(1)).split())
_MADE = "CREATE TABLE " + _MADE
_OTHER = {
    "another_table": "CREATE TABLE public.seller_admission_seller_clears (id bigint)",
    "no_key_no_default": "CREATE TABLE public.seller_admission_seller_clears (id bigint not null, selling_domain text not null, "
                         "cleared_by text not null, cleared_by_email text not null, reason text not null, owner_go_ref text not null, "
                         "record_ids bigint[] not null, cleared_at timestamptz not null)",
    "a_view": "CREATE VIEW public.seller_admission_seller_clears AS SELECT 1 AS id",
    "a_materialized_view": "CREATE MATERIALIZED VIEW public.seller_admission_seller_clears AS SELECT 1 AS id",
    "a_sequence": "CREATE SEQUENCE public.seller_admission_seller_clears",
    "a_type": "CREATE TYPE public.seller_admission_seller_clears AS (id bigint)",
    "an_index": "CREATE TABLE public.other (id bigint); CREATE INDEX seller_admission_seller_clears ON public.other (id)",
    "partitioned": _MADE + " PARTITION BY RANGE (id)",
    "partitioned_by_domain": _MADE.replace("PRIMARY KEY", "NOT NULL") + " PARTITION BY LIST (selling_domain)",
    "a_partition": "CREATE TABLE public.other (LIKE public.seller_admissions) ; DROP TABLE public.other; "
                   + _MADE.replace("seller_admission_seller_clears", "other").replace("BIGSERIAL PRIMARY KEY", "BIGINT NOT NULL")
                   + " PARTITION BY LIST (selling_domain); CREATE TABLE public.seller_admission_seller_clears PARTITION OF "
                     "public.other FOR VALUES IN ('a.test')",
    "a_child_of_another": _MADE.replace("seller_admission_seller_clears", "other") + "; CREATE TABLE "
                          "public.seller_admission_seller_clears () INHERITS (public.other)",
    "unlogged": _MADE.replace("CREATE TABLE", "CREATE UNLOGGED TABLE"),
    "a_parent": _MADE + "; CREATE TABLE public.other () INHERITS (public.seller_admission_seller_clears)",
}
#: One thing at a time of the table 304 makes.
_CHANGED = {
    "nullable": _CLEARS + "ALTER COLUMN reason DROP NOT NULL",
    "type": _CLEARS + "ALTER COLUMN owner_go_ref TYPE varchar(480)",
    "extra_column": _CLEARS + "ADD COLUMN extra text",
    "id_without_its_default": _CLEARS + "ALTER COLUMN id DROP DEFAULT",
    "time_without_its_default": _CLEARS + "ALTER COLUMN cleared_at DROP DEFAULT",
    "no_key": _CLEARS + "DROP CONSTRAINT seller_admission_seller_clears_pkey",
    "key_by_another_name": _CLEARS + "RENAME CONSTRAINT seller_admission_seller_clears_pkey TO other",
    "key_of_two_columns": _CLEARS + "DROP CONSTRAINT seller_admission_seller_clears_pkey, ADD CONSTRAINT "
                          "seller_admission_seller_clears_pkey PRIMARY KEY (id, selling_domain)",
    "key_of_another_column": _CLEARS + "DROP CONSTRAINT seller_admission_seller_clears_pkey, ADD CONSTRAINT "
                             "seller_admission_seller_clears_pkey PRIMARY KEY (selling_domain)",
    "key_deferrable": _CLEARS + "DROP CONSTRAINT seller_admission_seller_clears_pkey, ADD CONSTRAINT "
                      "seller_admission_seller_clears_pkey PRIMARY KEY (id) DEFERRABLE",
    "key_that_includes": _CLEARS + "DROP CONSTRAINT seller_admission_seller_clears_pkey, ADD CONSTRAINT "
                         "seller_admission_seller_clears_pkey PRIMARY KEY (id) INCLUDE (reason)",
    "unique_by_our_checks_name": _CLEARS + "DROP CONSTRAINT ck_seller_admission_clears_by, ADD CONSTRAINT "
                                 "ck_seller_admission_clears_by UNIQUE (selling_domain)",
    "foreign_key_by_our_checks_name": "CREATE TABLE public.other (id bigint PRIMARY KEY); " + _CLEARS + "DROP CONSTRAINT "
                                      "ck_seller_admission_clears_by, ADD CONSTRAINT ck_seller_admission_clears_by FOREIGN KEY (id) "
                                      "REFERENCES public.other (id)",
    "a_child_of_another": "CREATE TABLE public.other (LIKE public.seller_admission_seller_clears); " + _CLEARS + "INHERIT public.other",
    "unique_index": "CREATE UNIQUE INDEX other ON public.seller_admission_seller_clears (selling_domain)",
    "any_other_index": "CREATE INDEX other ON public.seller_admission_seller_clears (reason)",
    "its_index_unique": "DROP INDEX public.ix_seller_admission_clears_domain; CREATE UNIQUE INDEX ix_seller_admission_clears_domain "
                        "ON public.seller_admission_seller_clears (selling_domain, cleared_at)",
    "its_index_on_another_column": "DROP INDEX public.ix_seller_admission_clears_domain; CREATE INDEX "
                                   "ix_seller_admission_clears_domain ON public.seller_admission_seller_clears (reason)",
    "a_default_of_another_schema": "CREATE SCHEMA other; CREATE COLLATION other.\"default\" (provider = icu, locale = 'und', "
                                   "deterministic = false); " + _CLEARS + "ALTER COLUMN reason TYPE text COLLATE other.\"default\"",
    "its_index_invalid": "UPDATE pg_index SET indisvalid = false WHERE indexrelid = 'public.ix_seller_admission_clears_domain'::regclass",
    "its_key_invalid": "UPDATE pg_index SET indisvalid = false WHERE indexrelid = 'public.seller_admission_seller_clears_pkey'::regclass",
    "collation": "CREATE COLLATION public.other (provider = icu, locale = 'und', deterministic = false); "
                 + _CLEARS + "ALTER COLUMN reason TYPE text COLLATE public.other",
    "extra_check": _CLEARS + "ADD CONSTRAINT other CHECK (reason <> '')",
    "unique": _CLEARS + "ADD CONSTRAINT other UNIQUE (selling_domain)",
    "unlogged": _CLEARS + "SET UNLOGGED",
    "row_security": _CLEARS + "ENABLE ROW LEVEL SECURITY",
    "forced_row_security": _CLEARS + "FORCE ROW LEVEL SECURITY",
    "a_rule": "CREATE RULE other AS ON INSERT TO public.seller_admission_seller_clears DO INSTEAD NOTHING",
    "a_trigger": "CREATE FUNCTION public.other() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN RETURN NULL; END'; "
                 "CREATE TRIGGER other BEFORE INSERT ON public.seller_admission_seller_clears FOR EACH ROW "
                 "EXECUTE FUNCTION public.other()",
    "a_child": "CREATE TABLE public.other () INHERITS (public.seller_admission_seller_clears)",
}
_TRIGGERS = ("SELECT count(*) FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid WHERE NOT t.tgisinternal "
             "AND p.proname IN ('seller_admissions_guard_insert', 'seller_admissions_guard_update', 'seller_admission_clears_guard')")


@pytest.mark.parametrize("how", ["one_transaction", "plain"])
@pytest.mark.parametrize("what", sorted(_OTHER))
def test_304_never_adopts_a_clears_table_that_is_not_the_one_it_makes(src, what, how):
    """Under plain psql the file goes on past the refusal: no trigger of 304's is then on any table, so nothing is adopted
    and the attestation refuses every decision."""
    _fresh(DOWN)
    _must(DOWN, "-1", "-f", str(_M303))
    _must(DOWN, "-c", _OTHER[what])
    if how == "one_transaction":
        code, _out, err = _psql(DOWN, "-1", "-f", str(_M304))
        assert code != 0
    else:
        _code, _out, err = _run([TOOLS["psql"], _url(DOWN), "-X", "-q", "-f", str(_M304)])
    assert "that is not this one is already there" in err, err
    assert _must(DOWN, "-c", _TRIGGERS).strip() == "0"


@pytest.mark.parametrize("what", sorted(_CHANGED))
def test_304_applied_again_refuses_a_clears_table_that_was_changed(src, what):
    _build_bare(DOWN)
    _must(DOWN, "-c", _CHANGED[what])
    before = _must(DOWN, "-c", _TRIGGERS).strip()
    code, _out, err = _psql(DOWN, "-1", "-f", str(_M304))
    assert code != 0 and "that is not this one is already there" in err, err
    assert _must(DOWN, "-c", _TRIGGERS).strip() == before == "4"


@pytest.mark.parametrize("how", ["one_transaction", "plain"])
@pytest.mark.parametrize("what", sorted(_OTHER))
def test_what_is_not_304s_outlives_its_refusal_and_its_down_file(src, what, how):
    """After a refused first apply nothing of 304's is on 303's table, the down file runs, and the other object stays."""
    _fresh(DOWN)
    _must(DOWN, "-1", "-f", str(_M303))
    _must(DOWN, "-c", _OTHER[what])
    want = _dump_schema(DOWN)
    _run([TOOLS["psql"], _url(DOWN), "-X", "-q", *(("-1",) if how == "one_transaction" else ()), "-f", str(_M304)])
    assert _columns_and_guards(DOWN) == ("0", "0")
    for _ in range(2):
        _must(DOWN, "-f", str(_M304_DOWN))
    assert _dump_schema(DOWN) == want


_NAMED = {
    "column_type": "ALTER TABLE public.seller_admissions ADD COLUMN held_at date",
    "column_default": "ALTER TABLE public.seller_admissions ADD COLUMN held_by text DEFAULT 'x'",
    "column_not_null": "ALTER TABLE public.seller_admissions ADD COLUMN checks_stage text NOT NULL DEFAULT 'live'",
    "column_not_null_alone": "ALTER TABLE public.seller_admissions ADD COLUMN checks_stage text NOT NULL",
    "column_nullable": "ALTER TABLE public.seller_admissions ADD COLUMN origin text",
    "column_collation": 'ALTER TABLE public.seller_admissions ADD COLUMN held_reason text COLLATE "C"',
    "index_unique": "CREATE UNIQUE INDEX ix_seller_admissions_key ON public.seller_admissions (selling_domain, brand_key, market)",
    "index_on_another_column": "CREATE INDEX ix_seller_admissions_key ON public.seller_admissions (tier)",
    "index_of_another_table": "CREATE TABLE public.other (id bigint); CREATE INDEX ix_seller_admissions_key ON public.other (id)",
    "clears_index_of_another_table": "CREATE TABLE public.other (id bigint); CREATE INDEX ix_seller_admission_clears_domain "
                                     "ON public.other (id)",
    "a_table_by_the_index_name": "CREATE TABLE public.ix_seller_admissions_key (id bigint)",
}


@pytest.mark.parametrize("how", ["one_transaction", "plain"])
@pytest.mark.parametrize("what", sorted(_NAMED))
def test_304_refuses_a_column_or_an_index_by_its_names_that_is_not_its_own_and_its_down_file_leaves_it(src, what, how):
    _fresh(DOWN)
    _must(DOWN, "-1", "-f", str(_M303))
    _must(DOWN, "-c", _NAMED[what])
    want = _dump_schema(DOWN)
    _code, _out, err = _run([TOOLS["psql"], _url(DOWN), "-X", "-q", *(("-1",) if how == "one_transaction" else ()), "-f", str(_M304)])
    assert "that is not this one is already there" in err, err
    assert _must(DOWN, "-c", _TRIGGERS).strip() == "0"
    _must(DOWN, "-f", str(_M304_DOWN))
    assert _dump_schema(DOWN) == want


def test_a_rule_that_is_gone_again_is_no_difference(src):
    """relhasrules stays true until VACUUM: the rules themselves are asked."""
    _build_bare(DOWN)
    _must(DOWN, "-c", _CHANGED["a_rule"])
    _must(DOWN, "-c", "DROP RULE other ON public.seller_admission_seller_clears")
    _must(DOWN, "-1", "-f", str(_M304))


def test_304_refuses_a_clears_table_of_another_owner(src):
    role = f"seller_304_owner_{os.getpid()}"
    _build_bare(DOWN)
    try:
        _must(DOWN, "-c", f"CREATE ROLE {role}", "-c", f"ALTER TABLE public.seller_admission_seller_clears OWNER TO {role}")
        code, _out, err = _psql(DOWN, "-1", "-f", str(_M304))
        assert code != 0 and "that is not this one is already there" in err, err
    finally:
        _must(DOWN, "-c", f"REASSIGN OWNED BY {role} TO CURRENT_USER", "-c", f"DROP ROLE {role}")


@pytest.mark.parametrize("level", ["read_committed", "repeatable_read", "serializable"])
async def test_a_table_committed_after_the_applys_snapshot_is_never_adopted(src, level):
    _fresh(DOWN)
    _must(DOWN, "-1", "-f", str(_M303))
    conn = await asyncpg.connect(_url(DOWN))
    try:
        tx = conn.transaction(isolation=level)
        await tx.start()
        await conn.fetchval("SELECT count(*) FROM public.seller_admissions")
        _must(DOWN, "-c", _OTHER["unlogged"])
        with pytest.raises(asyncpg.PostgresError, match="that is not this one is already there"):
            await conn.execute(_M304.read_text("utf-8"))
        await tx.rollback()
    finally:
        await conn.close()
    assert _must(DOWN, "-c", _TRIGGERS).strip() == "0"


def _statements():
    from db.sql_migrations import split_statements

    return [x for x in split_statements(_M304.read_text("utf-8")) if re.sub(r"--[^\n]*", "", x).strip(" ;\n")]


def test_304_is_its_functions_and_one_statement_for_everything_else():
    """So that no statement lost on the way can leave a guard without a CHECK, a column or an index."""
    from tests.test_seller_live_admission_names import FUNCTIONS

    first_words = [re.sub(r"--[^\n]*", "", x).strip()[:26] for x in _statements()]
    assert first_words == ["CREATE OR REPLACE FUNCTION"] * len(FUNCTIONS) + ["DO $clears$\nDECLARE\n    se"]


_ALL_OF_IT = ("SELECT (SELECT count(*) FROM pg_constraint WHERE conname LIKE 'ck_seller_admissions_origin%' OR conname LIKE "
              "'ck_seller_admission_clears%' OR conname = 'ck_seller_admissions_held_complete'), "
              "(SELECT count(*) FROM pg_attribute WHERE attrelid = 'public.seller_admissions'::regclass AND attname IN "
              "('origin', 'checks_stage', 'held_at', 'held_by', 'held_reason', 'decision_token_sha256') AND NOT attisdropped), "
              "(SELECT count(*) FROM pg_class WHERE relname IN ('ix_seller_admissions_key', 'ix_seller_admission_clears_domain')), "
              "(SELECT count(*) FROM pg_attrdef d JOIN pg_attribute a ON a.attrelid = d.adrelid AND a.attnum = d.adnum WHERE "
              "a.attname = 'origin'), (" + _TRIGGERS + ")")


@pytest.mark.parametrize("lost", range(12))
def test_a_first_apply_that_loses_any_one_statement_is_never_attested(src, lost):
    from services.seller_admission.agent_admission import _ATTEST_SQL

    _fresh(DOWN)
    _must(DOWN, "-1", "-f", str(_M303))
    _must(DOWN, "-c", "CREATE TABLE public.catalog_source_quarantine (x int)", "-c", "CREATE TABLE public.merchant_stores (x int)",
          "-c", "CREATE TABLE public.merchant_onboarding (x int)")
    for i, statement in enumerate(_statements()):
        if i != lost:
            _run([TOOLS["psql"], _url(DOWN), "-X", "-q", "-f", "-"], input=statement)
    state = _must(DOWN, "-c", _ALL_OF_IT).strip()
    assert state in ("20|6|2|0|4", "0|0|0|0|0")
    attested = _must(DOWN, "-c", "SET search_path = pg_catalog, public, pg_temp", "-c", _ATTEST_SQL).strip().split("\n")[-1]
    assert attested.split("|") != ["t"] * 6


def test_the_whole_file_statement_by_statement_is_attested(src):
    """The other side of the test above: nothing lost, everything there and attested."""
    from services.seller_admission.agent_admission import _ATTEST_SQL

    _fresh(DOWN)
    _must(DOWN, "-1", "-f", str(_M303))
    _must(DOWN, "-c", "CREATE TABLE public.catalog_source_quarantine (x int)", "-c", "CREATE TABLE public.merchant_stores (x int)",
          "-c", "CREATE TABLE public.merchant_onboarding (x int)")
    for statement in _statements():
        _run([TOOLS["psql"], _url(DOWN), "-X", "-q", "-f", "-"], input=statement)
    assert _must(DOWN, "-c", _ALL_OF_IT).strip() == "20|6|2|0|4"
    attested = _must(DOWN, "-c", "SET search_path = pg_catalog, public, pg_temp", "-c", _ATTEST_SQL).strip().split("\n")[-1]
    assert attested.split("|") == ["t"] * 6


@pytest.mark.parametrize("held", ["SELECT pg_advisory_xact_lock(304, 1)", "LOCK TABLE public.seller_admissions IN ACCESS SHARE MODE"])
async def test_304_waits_five_seconds_for_another_first_run_or_a_reader_and_gives_up(src, held):
    import time

    _fresh(DOWN)
    _must(DOWN, "-1", "-f", str(_M303))
    holder, runner = await asyncpg.connect(_url(DOWN)), await asyncpg.connect(_url(DOWN))
    try:
        tx = holder.transaction()
        await tx.start()
        await holder.execute(held)
        began = time.monotonic()
        with pytest.raises(asyncpg.LockNotAvailableError):
            await runner.execute(_M304.read_text("utf-8"), timeout=25)
        assert 4 < time.monotonic() - began < 20
        await tx.rollback()
    finally:
        await holder.close()
        await runner.close()
    assert _columns_and_guards(DOWN) == ("0", "0")


_CHECKS = ("SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint "
           "WHERE conrelid = 'public.seller_admission_seller_clears'::regclass AND contype = 'c' ORDER BY 1")


@pytest.mark.parametrize("change", ["DROP CONSTRAINT ck_seller_admission_clears_go",
                                    "DROP CONSTRAINT ck_seller_admission_clears_go, ADD CONSTRAINT ck_seller_admission_clears_go "
                                    "CHECK (true)",
                                    "DROP CONSTRAINT ck_seller_admission_clears_by, ADD CONSTRAINT ck_seller_admission_clears_by "
                                    "CHECK (true) NOT VALID"])
def test_304_applied_again_makes_the_clears_checks_again(src, change):
    """They print with other parentheses after a restore, so they are replaced, never compared."""
    _build_bare(DOWN)
    want = _must(DOWN, "-c", _CHECKS)
    _must(DOWN, "-c", _CLEARS + change)
    assert _must(DOWN, "-c", _CHECKS) != want
    _must(DOWN, "-1", "-f", str(_M304))
    assert _must(DOWN, "-c", _CHECKS) == want


@pytest.mark.parametrize("session", [
    "SET quote_all_identifiers = on", "SET search_path = ''", "SET standard_conforming_strings = off",
    "CREATE TEMP TABLE text (x int); CREATE TEMP TABLE timestamptz (x int); CREATE TEMP TABLE jsonb (x int); "
    "CREATE TEMP TABLE int8 (x int); CREATE TEMP TABLE bool (x int); CREATE TEMP TABLE name (x int)",
    "CREATE TEMP TABLE seller_admission_seller_clears (x int); CREATE TEMP TABLE pg_class (x int); SET search_path = pg_temp, public"])
def test_304_makes_the_same_thing_in_any_session_and_puts_its_settings_back(src, session):
    _build_bare(DOWN)
    want = _dump_schema(DOWN)
    _fresh(DOWN)
    _must(DOWN, "-1", "-f", str(_M303))
    show = "SELECT current_setting('quote_all_identifiers'), current_setting('search_path'), current_setting('lock_timeout');"
    sql = f"{session};\n{show}\n{_M304.read_text('utf-8')}\n{show}\n{_M304.read_text('utf-8')}"
    code, out, err = _run([TOOLS["psql"], _url(DOWN), "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-f", "-"], input=sql)
    assert code == 0, err
    lines = [x for x in out.split("\n") if "|" in x]
    assert len(lines) == 2 and lines[0] == lines[1]
    assert _dump_schema(DOWN) == want


@pytest.mark.parametrize("name,value", [("search_path", "pg_temp, public"), ("quote_all_identifiers", "on"), ("lock_timeout", "7s")])
@pytest.mark.parametrize("what", ["file", "statement"])
async def test_304_puts_the_callers_settings_back_inside_the_callers_transaction(src, name, value, what):
    """Outside a transaction they end with the statement by themselves."""
    _build_bare(DOWN)
    sql = _M304.read_text("utf-8")
    conn = await asyncpg.connect(_url(DOWN))
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config($1, $2, true)", name, value)
            await conn.execute(sql if what == "file" else sql[sql.index("DO $clears$"):])
            assert await conn.fetchval("SELECT current_setting($1)", name) == value
    finally:
        await conn.close()


def _dump_schema(name: str) -> str:
    code, out, err = _run([TOOLS["pg_dump"], "-s", "-d", _url(name)])
    assert code == 0, err
    return re.sub(r"(?m)^\\(un)?restrict .*$", "", out)


@pytest.mark.parametrize("settings", [{}, {"search_path": "pg_catalog", "lock_timeout": "7s", "row_security": "off"}])
async def test_the_down_file_puts_the_callers_settings_back(src, settings):
    _build_bare(DOWN)
    conn = await asyncpg.connect(_url(DOWN))
    try:
        async with conn.transaction():
            for name, value in settings.items():
                await conn.execute("SELECT set_config($1, $2, true)", name, value)
            before = [await conn.fetchval("SELECT current_setting($1)", n) for n in ("search_path", "lock_timeout", "row_security")]
            await conn.execute(_M304_DOWN.read_text("utf-8"))
            assert [await conn.fetchval("SELECT current_setting($1)", n)
                    for n in ("search_path", "lock_timeout", "row_security")] == before
    finally:
        await conn.close()
    assert _columns_and_guards(DOWN) == ("0", "0")


async def _wait_until(conn, what: str) -> None:
    import asyncio

    for _ in range(100):
        if await conn.fetchval("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                               "AND wait_event_type = 'Lock' AND query LIKE '%' || $1 || '%' AND pid <> pg_backend_pid()", what):
            return
        await asyncio.sleep(0.05)
    raise AssertionError("it never waited for a lock")


async def test_a_clear_written_while_the_down_file_waits_is_never_dropped(src):
    """Written past the triggers (a restore, a data fix), so it holds no lock on the admissions' table: the down file must
    lock the clears' own table before it looks."""
    import asyncio

    _build_bare(DOWN)
    writer, reverter = await asyncpg.connect(_url(DOWN)), await asyncpg.connect(_url(DOWN))
    try:
        tx = writer.transaction()
        await tx.start()
        await writer.execute(_ONE_ROW["clear"])
        down = asyncio.ensure_future(reverter.execute(_M304_DOWN.read_text("utf-8")))
        await _wait_until(writer, "304")
        await tx.commit()
        with pytest.raises(asyncpg.PostgresError, match="a person has cleared a seller"):
            await down
    finally:
        await writer.close()
        await reverter.close()
    assert _columns_and_guards(DOWN) == ("2", "2")
    assert _must(DOWN, "-c", "SELECT count(*) FROM public.seller_admission_seller_clears").strip() == "1"


async def test_a_row_written_while_the_down_file_waits_is_never_dropped_into_a_persons(src):
    import asyncio

    _build_bare(DOWN)
    writer, reverter = await asyncpg.connect(_url(DOWN)), await asyncpg.connect(_url(DOWN))
    try:
        tx = writer.transaction()
        await tx.start()
        await writer.execute(_ONE_ROW["agent"])
        down = asyncio.ensure_future(reverter.execute(_M304_DOWN.read_text("utf-8")))
        await asyncio.sleep(0.3)
        assert not down.done()
        await tx.commit()
        with pytest.raises(asyncpg.PostgresError, match="migration 304 down refused"):
            await down
    finally:
        await writer.close()
        await reverter.close()
    assert _columns_and_guards(DOWN) == ("2", "2")


async def test_the_down_file_gives_up_on_a_table_it_cannot_lock(src):
    _build_bare(DOWN)
    writer, reverter = await asyncpg.connect(_url(DOWN)), await asyncpg.connect(_url(DOWN))
    try:
        tx = writer.transaction()
        await tx.start()
        await writer.execute("SELECT 1 FROM public.seller_admissions")
        with pytest.raises(asyncpg.LockNotAvailableError):
            await reverter.execute(_M304_DOWN.read_text("utf-8"), timeout=20)
        await tx.rollback()
    finally:
        await writer.close()
        await reverter.close()
    assert _columns_and_guards(DOWN) == ("2", "2")


# ── dump and restore ─────────────────────────────────────────────────────────────────────────────────────


def _everything(name: str) -> str:
    return "\n".join(_must(name, "-c", f"SELECT t::text FROM public.{t} t ORDER BY 1") for t in _SHADOWED_TABLES)


def _dump(name: str) -> str:
    code, out, err = _run([TOOLS["pg_dump"], "-d", _url(name)])
    assert code == 0, err
    assert "seller_admission_seller_clears" in out and "alive.test" in out
    return re.sub(r"(?m)^\\(un)?restrict .*$", "", out)  # a random token in each dump


@pytest.mark.parametrize("again", [(_M303,), (_M303, _M304), (_M304, _M303)], ids=["303", "303_304", "304_303"])
@pytest.mark.parametrize("how", [("-1",), ()], ids=["one_transaction", "plain"])
def test_applying_303_again_over_304_changes_nothing(src, again, how):
    """303 compares its own objects with what it would make and refuses a difference; 304's columns, checks and triggers
    are no difference, and nothing of 304's is undone."""
    before = _dump(src)
    for path in again:
        _must(src, *how, "-f", str(path))
    assert _dump(src) == before


@pytest.mark.parametrize("row", [None, *sorted(_ONE_ROW)])
def test_303s_down_file_refuses_while_304_is_applied_whatever_it_is_told(src, row):
    """Run in the wrong order it would drop the table with every agent row and hold in it."""
    _build_bare(DOWN)
    if row:
        _must(DOWN, "-c", _ONE_ROW[row])
    rows = _everything(DOWN)
    for told in ("SELECT 1", "SET pivota.destroy_seller_admissions = 'yes'"):
        _code, _out, err = _run([TOOLS["psql"], _url(DOWN), "-X", "-q", "-c", told, "-f", str(_M303_DOWN)])
        assert "303 down refused: a later migration" in err, err
        assert _columns_and_guards(DOWN) == ("2", "2")
        assert _everything(DOWN) == rows


@pytest.mark.parametrize("fmt", ["c", "p"], ids=["custom", "plain"])
async def test_a_dump_restores_every_row_and_every_guard_still_refuses(src, tmp_path, fmt):
    dump = str(tmp_path / f"dump.{fmt}")
    code, _out, err = _run([TOOLS["pg_dump"], "-d", _url(src), "-F", fmt, "-f", dump])
    assert code == 0, err
    _fresh(DST)
    if fmt == "c":
        code, _out, err = _run([TOOLS["pg_restore"], "--exit-on-error", "--no-owner", "-d", _url(DST), dump])
    else:
        code, _out, err = _psql(DST, "-f", dump)
    assert code == 0, err
    rows = _must(src, "-c", "SELECT count(*) FROM public.seller_admissions").strip()
    assert rows == str(KINDS) and _must(DST, "-c", "SELECT count(*) FROM public.seller_admissions").strip() == rows
    assert _everything(DST) == _everything(src)
    for what in ("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                 "WHERE conrelid = 'public.seller_admissions'::regclass ORDER BY 1",
                 "SELECT tgname, pg_get_triggerdef(oid), tgenabled FROM pg_trigger "
                 "WHERE tgrelid = 'public.seller_admissions'::regclass AND NOT tgisinternal ORDER BY 1",
                 "SELECT proname, proconfig, prosrc FROM pg_proc WHERE pronamespace = 'public'::regnamespace ORDER BY 1"):
        assert _must(DST, "-c", what) == _must(src, "-c", what)

    conn = await asyncpg.connect(_url(DST))
    try:
        for domain, answer in GATE.items():
            assert tuple(await conn.fetchrow("SELECT * FROM public.seller_may_show($1, 'b', 'US', NULL)", domain)) == answer
        tx = conn.transaction()
        await tx.start()
        for domain in ("excluded.test", "withdrawn.test", "held.test", "aheld.test", "awithdrawn.test"):
            await _refused(conn, "seller_admissions_agent_while_excluded" if domain == "excluded.test"
                           else "seller_admissions_agent_after_withdrawn_or_held", _AGENT, domain, "US")
        for constraint, change, domain in _UPDATES:
            await _refused(conn, constraint, f"UPDATE public.seller_admissions SET {change} "
                                             f"WHERE selling_domain = '{domain}'")
        for constraint, over in _BAD:
            cols = {**_ROW, **over}
            point = conn.transaction()
            await point.start()
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(f"INSERT INTO public.seller_admissions ({', '.join(cols)}) "
                                   f"VALUES ({', '.join(cols.values())})")
            await point.rollback()
        for statement in ("DELETE FROM public.seller_admissions", "TRUNCATE public.seller_admissions"):
            point = conn.transaction()
            await point.start()
            with pytest.raises(asyncpg.PostgresError, match="never deleted"):
                await conn.execute(statement)
            await point.rollback()
        new = await conn.fetchval(_AGENT + " RETURNING id", "unknown.test", "US")  # the sequence came back too
        assert new > await conn.fetchval("SELECT max(id) FROM public.seller_admissions WHERE id <> $1", new)
        await tx.rollback()
    finally:
        await conn.close()

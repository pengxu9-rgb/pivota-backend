"""Migration 333 (agent_purchase_access, its checks and its append-only events) on real Postgres.

What only Postgres shows: that 333 (the file, as its gated one-off applies it) runs twice, holds under an empty
search_path and refuses tables of another shape with nothing changed; that its CHECKs refuse any approver but the
automatic one of its environment, an approval or suspension with no one named or no reason, an unknown reason and a
`passed` that disagrees with its reason; that the checks cascade with their row; that the events table refuses
UPDATE, DELETE and TRUNCATE (a statement trigger); that the down file is one statement, refuses while any history
exists or outside READ COMMITTED; and that a real pg_dump and pg_restore of the database brings all three tables,
the function and the trigger back as they were. The store and gate tests (tests/test_agent_purchase_access.py) run here too, on the
applied file; the route tests run in tests/test_agent_go_live_routes_postgres.py.

    DATABASE_URL=postgresql://postgres@localhost:5432/pivota_golive_dialect_check \\
        python -m pytest tests/test_agent_purchase_access_postgres.py

THIS MODULE MUST NOT IMPORT `main` (the gate runs every test_*_postgres.py in one process).
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests.test_a2a_rail_held_wait_close_postgres import _pg_bin

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_SAFE_DB_MARKERS = ("_test", "dialect_check")
_DBNAME = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)

if _IS_PG:
    import inspect as _inspect

    from tests.test_agent_purchase_access import *  # noqa: F401,F403 - the store and gate tests, on Postgres
    from tests.test_agent_purchase_access import _db  # noqa: F401 - the autouse fixture

    # The job's tests take the `world` fixture, which builds SQLite tables and so skips itself on Postgres. The
    # Postgres gate fails on any skip (a skip there tests nothing), so they are not collected here: they run in the
    # SQLite file, and this file runs the migration and the store under them.
    _SQLITE_ONLY = sorted(n for n, f in list(globals().items())
                          if n.startswith("test_") and callable(f) and "world" in _inspect.signature(f).parameters)
    assert _SQLITE_ONLY, "the job's world-fixture tests are found by their parameter"
    for _name in _SQLITE_ONLY:
        del globals()[_name]

_ROOT = Path(__file__).resolve().parent.parent
_UP = _ROOT / "db/migrations/333_agent_purchase_access.sql.disabled"
_DOWN = _ROOT / "db/migrations/down/333_agent_purchase_access_down.sql"
_RUNNER = _ROOT / "scripts/ops/apply_parted_migration.py"
_DROP = ("DROP TABLE IF EXISTS public.agent_terms_acceptances",
         "DROP TABLE IF EXISTS public.agent_purchase_access_events",
         "DROP FUNCTION IF EXISTS public.agent_purchase_access_append_only()",
         "DROP TABLE IF EXISTS public.agent_purchase_access_checks",
         "DROP TABLE IF EXISTS public.agent_purchase_access")
_TABLES = ("('agent_purchase_access', 'agent_purchase_access_checks', 'agent_purchase_access_events', "
           "'agent_terms_acceptances')")


def _url() -> str:
    return DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")


def _runner():
    import importlib.util

    spec = importlib.util.spec_from_file_location("apply_parted_migration", _RUNNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(path: Path, *, options: str = "", url: str = ""):
    from urllib.parse import quote

    url = url or _url()
    if options:
        url = f"{url}{'&' if '?' in url else '?'}options={quote(options)}"
    lines = []
    code = _runner().run([str(path), "--apply"], url=url, out=lines.append)
    return code, "\n".join(lines)


@pytest.fixture
async def pg():
    from db.database import database

    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    try:
        for statement in _DROP:
            await database.execute(statement)
        yield database
    finally:
        try:
            for statement in _DROP:
                await database.execute(statement)
        finally:
            if database.is_connected:
                await database.disconnect()


_SHAPE_SQL = {
    "columns": f"""
        SELECT table_name || '.' || column_name AS k,
               concat_ws(' | ', data_type, character_maximum_length, is_nullable, column_default) AS v
          FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name IN {_TABLES}""",
    "constraints": f"""
        SELECT k.conname AS k, pg_catalog.pg_get_constraintdef(k.oid) AS v
          FROM pg_catalog.pg_constraint k
         WHERE k.conrelid IN (pg_catalog.to_regclass('public.agent_purchase_access'),
                              pg_catalog.to_regclass('public.agent_purchase_access_checks'),
                              pg_catalog.to_regclass('public.agent_purchase_access_events'),
                              pg_catalog.to_regclass('public.agent_terms_acceptances'))""",
    "indexes": f"""
        SELECT indexname AS k, indexdef AS v FROM pg_catalog.pg_indexes
         WHERE schemaname = 'public' AND tablename IN {_TABLES}""",
    "triggers": """
        SELECT t.tgname AS k, pg_catalog.pg_get_triggerdef(t.oid) AS v FROM pg_catalog.pg_trigger t
         WHERE t.tgrelid IN (pg_catalog.to_regclass('public.agent_purchase_access_events'),
                             pg_catalog.to_regclass('public.agent_terms_acceptances')) AND NOT t.tgisinternal""",
}


async def _shape(db):
    return {part: {r["k"]: r["v"] for r in await db.fetch_all(sql)} for part, sql in _SHAPE_SQL.items()}


def test_333_is_hand_applied_and_never_read_by_the_boot_runner():
    from db.sql_migrations import is_hand_applied_migration, list_migration_files

    assert is_hand_applied_migration(str(_UP))
    assert _UP.name not in {Path(p).name for p in list_migration_files(str(_ROOT))}


async def test_333_runs_twice_and_holds_under_an_empty_search_path(pg):
    code, printed = _run(_UP)
    assert code == 0, printed
    built = await _shape(pg)
    assert (len(built["columns"]), len(built["constraints"]), len(built["triggers"])) == (34, 20, 2), {
        k: len(v) for k, v in built.items()}
    code, printed = _run(_UP)
    assert code == 0, printed
    assert await _shape(pg) == built
    for statement in _DROP:
        await pg.execute(statement)
    code, printed = _run(_UP, options="-c search_path=")
    assert code == 0, printed
    assert await _shape(pg) == built


@pytest.mark.parametrize("ddl", [
    "CREATE TABLE public.agent_purchase_access (agent_id VARCHAR(50) PRIMARY KEY)",
    # The right parent, a checks table without its foreign key.
    "checks",
    # An events table with no check on its event.
    "events",
])
async def test_333_refuses_tables_of_another_shape_and_changes_nothing(pg, ddl):
    if ddl == "checks":
        assert _run(_UP)[0] == 0
        await pg.execute("ALTER TABLE public.agent_purchase_access_checks "
                         "DROP CONSTRAINT fk_agent_purchase_access_checks_access")
    elif ddl == "events":
        assert _run(_UP)[0] == 0
        name = await pg.fetch_val(
            "SELECT conname FROM pg_catalog.pg_constraint WHERE conrelid = 'public.agent_purchase_access_events'::regclass"
            " AND contype = 'c' AND pg_catalog.pg_get_constraintdef(oid) LIKE '%event%approved%'")
        await pg.execute(f'ALTER TABLE public.agent_purchase_access_events DROP CONSTRAINT "{name}"')
    else:
        await pg.execute(ddl)
    before = await _shape(pg)
    code, printed = _run(_UP)
    assert code != 0 and "333 refused" in printed, printed
    assert await _shape(pg) == before


@pytest.mark.parametrize("sql", [
    # Only the automatic approver of its own environment: never staff, never the other environment's.
    "INSERT INTO public.agent_purchase_access (agent_id, environment, status, approved_by, approved_at) "
    "VALUES ('agent_x', 'production', 'approved', 'auto:sandbox', now())",
    "INSERT INTO public.agent_purchase_access (agent_id, environment, status, approved_by, approved_at) "
    "VALUES ('agent_x', 'production', 'approved', 'lead@pivota.test', now())",
    "INSERT INTO public.agent_purchase_access (agent_id, environment, status, approved_by, approved_at) "
    "VALUES ('agent_x', 'sandbox', 'approved', 'auto:checks', now())",
    # A suspension names who and why.
    "INSERT INTO public.agent_purchase_access (agent_id, environment, status, suspended_by, suspended_at) "
    "VALUES ('agent_x', 'production', 'suspended', 'auto:signals', now())",
    "INSERT INTO public.agent_purchase_access (agent_id, environment, status, suspended_by, suspended_at, "
    "suspend_reason) VALUES ('agent_x', 'production', 'suspended', 'auto:signals', now(), 'bad_vibes')",
    "INSERT INTO public.agent_purchase_access (agent_id, environment, status) "
    "VALUES ('agent_x', 'production', 'ready_for_review')",
    "INSERT INTO public.agent_purchase_access (agent_id, environment, status) VALUES ('agent_x', 'production', 'approved')",
    "INSERT INTO public.agent_purchase_access (agent_id, environment, status) VALUES ('agent_x', 'sandbox', 'suspended')",
    "INSERT INTO public.agent_purchase_access (agent_id, environment) VALUES ('agent_x', 'staging')",
    "INSERT INTO public.agent_purchase_access (agent_id, environment, status) VALUES ('agent_x', 'sandbox', 'live')",
])
async def test_the_access_table_refuses_what_no_writer_may_write(pg, sql):
    import asyncpg

    assert _run(_UP)[0] == 0
    with pytest.raises(asyncpg.CheckViolationError):
        await pg.execute(sql)


@pytest.mark.parametrize("name,passed,reason", [("issuer_registered", True, "jwks_unreachable"),
                                                ("issuer_registered", False, "ok"),
                                                ("issuer_registered", False, "https://id.example/jwks.json"),
                                                ("store_domains", False, "no_issuer")])
async def test_a_check_row_holds_a_known_check_and_a_reason_code_that_agrees(pg, name, passed, reason):
    import asyncpg

    assert _run(_UP)[0] == 0
    await pg.execute("INSERT INTO public.agent_purchase_access (agent_id, environment) VALUES ('agent_x', 'production')")
    with pytest.raises(asyncpg.CheckViolationError):
        await pg.execute("INSERT INTO public.agent_purchase_access_checks (agent_id, environment, check_name, passed,"
                         " reason, checked_at) VALUES ('agent_x', 'production', :n, :p, :r, now())",
                         {"n": name, "p": passed, "r": reason})


@pytest.mark.parametrize("sql", [
    "INSERT INTO public.agent_purchase_access_events (agent_id, environment, event, actor, reason) "
    "VALUES ('agent_x', 'production', 'approved_by_hand', 'lead@pivota.test', 'staff')",
    "INSERT INTO public.agent_purchase_access_events (agent_id, environment, event, actor, reason) "
    "VALUES ('agent_x', 'production', 'suspended', 'auto:signals', 'looked_odd')",
    "INSERT INTO public.agent_purchase_access_events (agent_id, environment, event, actor, reason) "
    "VALUES ('agent_x', 'staging', 'suspended', 'auto:signals', 'refusal_spike')",
])
async def test_the_events_table_refuses_unknown_events_reasons_and_environments(pg, sql):
    import asyncpg

    assert _run(_UP)[0] == 0
    with pytest.raises(asyncpg.CheckViolationError):
        await pg.execute(sql)


@pytest.mark.parametrize("table,sql", [
    ("agent_purchase_access_events", "UPDATE public.agent_purchase_access_events SET actor = 'someone'"),
    ("agent_purchase_access_events", "DELETE FROM public.agent_purchase_access_events"),
    ("agent_purchase_access_events", "TRUNCATE public.agent_purchase_access_events"),
    ("agent_terms_acceptances", "UPDATE public.agent_terms_acceptances SET terms_version = 'terms-forged'"),
    ("agent_terms_acceptances", "DELETE FROM public.agent_terms_acceptances"),
    ("agent_terms_acceptances", "TRUNCATE public.agent_terms_acceptances"),
])
async def test_the_history_and_the_acceptances_are_append_only(pg, table, sql):
    import asyncpg

    from db import agent_purchase_access as store

    assert _run(_UP)[0] == 0
    await store.record_checks("agent_x", store.PRODUCTION,
                              [store.CheckResult(n, "ok") for n in store.CHECKS[store.PRODUCTION]])
    await store.record_acceptance("agent_x", "identity_x", "terms-2027-01", "a" * 64, "Example Partner Ltd")
    with pytest.raises(asyncpg.RaiseError, match=f"{table} is append-only"):
        await pg.execute(sql)
    assert await pg.fetch_val(f"SELECT count(*) FROM public.{table}") == 1


@pytest.mark.parametrize("identity,digest,name", [
    ("identity_x", "abc", "Example Partner Ltd"),             # short
    ("identity_x", "A" * 64, "Example Partner Ltd"),          # not lower-case hex
    ("identity_x", "g" * 64, "Example Partner Ltd"),          # not hex
    ("identity_x", "a" * 63 + " ", "Example Partner Ltd"),    # 64 long, one space
    ("", "a" * 64, "Example Partner Ltd"),                    # no identity
    ("   ", "a" * 64, "Example Partner Ltd"),                 # blank identity
    ("identity_x", "a" * 64, ""),                             # no business legal name
    ("identity_x", "a" * 64, " \t "),                        # a blank one
])
async def test_an_acceptance_holds_a_full_lowercase_hex_sha256_an_identity_and_a_business(pg, identity, digest, name):
    import asyncpg

    assert _run(_UP)[0] == 0
    with pytest.raises(asyncpg.CheckViolationError):
        await pg.execute("INSERT INTO public.agent_terms_acceptances (agent_id, identity_id, terms_version, "
                         "text_sha256, business_legal_name) VALUES ('agent_x', :identity, 'terms-2027-01', :digest, "
                         ":name)", {"identity": identity, "digest": digest, "name": name})
    await pg.execute("INSERT INTO public.agent_terms_acceptances (agent_id, identity_id, terms_version, text_sha256, "
                     "business_legal_name) VALUES ('agent_x', 'identity_x', 'terms-2027-01', :digest, 'A')",
                     {"digest": "0123456789abcdef" * 4})
    with pytest.raises(asyncpg.NotNullViolationError):  # the name is required, not defaulted
        await pg.execute("INSERT INTO public.agent_terms_acceptances (agent_id, identity_id, terms_version, "
                         "text_sha256) VALUES ('agent_x', 'identity_x', 'terms-2027-01', :digest)",
                         {"digest": "0123456789abcdef" * 4})


async def test_a_status_change_and_its_event_commit_together(pg, monkeypatch):
    """The event is written in the status change's transaction: an event that cannot be written leaves the status."""
    from db import agent_purchase_access as store

    assert _run(_UP)[0] == 0
    ok = [store.CheckResult(n, "ok") for n in store.CHECKS[store.PRODUCTION]]
    await store.record_checks("agent_x", store.PRODUCTION, ok[:4] + [
        store.CheckResult(store.OWNER_TERMS_ACCEPTED, "terms_not_accepted")])
    real = store._event

    async def broken(db, *a, **k):
        await real(db, *a, **k)
        raise RuntimeError("event write failed")

    monkeypatch.setattr(store, "_event", broken)
    with pytest.raises(RuntimeError):
        await store.record_checks("agent_x", store.PRODUCTION, ok)
    assert (await store.get("agent_x", store.PRODUCTION))["status"] == store.NOT_READY
    assert await pg.fetch_val("SELECT count(*) FROM public.agent_purchase_access_events") == 0


async def test_a_sandbox_auto_approval_is_allowed_and_checks_go_with_their_row(pg):
    assert _run(_UP)[0] == 0
    await pg.execute("INSERT INTO public.agent_purchase_access (agent_id, environment, status, approved_by, approved_at)"
                     " VALUES ('agent_x', 'sandbox', 'approved', 'auto:sandbox', now())")
    await pg.execute("INSERT INTO public.agent_purchase_access_checks (agent_id, environment, check_name, passed,"
                     " reason, checked_at) VALUES ('agent_x', 'sandbox', 'issuer_registered', true, 'ok', now())")
    await pg.execute("DELETE FROM public.agent_purchase_access WHERE agent_id = 'agent_x'")
    assert await pg.fetch_val("SELECT count(*) FROM public.agent_purchase_access_checks") == 0


def test_the_down_file_is_one_statement():
    from db.sql_migrations import split_statements

    body = "\n".join(line for line in _DOWN.read_text("utf-8").splitlines() if not line.startswith("--"))
    assert len([s for s in split_statements(body) if s.strip()]) == 1
    assert body.strip().startswith("DO $down$")


async def test_333_down_refuses_while_any_history_exists_and_drops_tables_without_it(pg):
    from db import agent_purchase_access as store

    assert _run(_UP)[0] == 0
    ok = [store.CheckResult(n, "ok") for n in store.CHECKS[store.PRODUCTION]]
    await store.record_checks("agent_x", store.PRODUCTION, ok[:4] + [
        store.CheckResult(store.OWNER_TERMS_ACCEPTED, "terms_not_accepted")])
    await store.record_checks("agent_y", store.SANDBOX, [store.CheckResult(n, "ok") for n in store.CHECKS["sandbox"]])
    code, printed = _run(_DOWN)
    assert code != 0 and "333 down refused: public.agent_purchase_access_events holds history" in printed, printed
    assert await pg.fetch_val("SELECT to_regclass('public.agent_purchase_access') IS NOT NULL")
    for statement in _DROP:
        await pg.execute(statement)
    assert _run(_UP)[0] == 0
    await store.record_acceptance("agent_x", "identity_x", "terms-2027-01", "a" * 64, "Example Partner Ltd")
    code, printed = _run(_DOWN)
    assert code != 0 and "333 down refused: public.agent_terms_acceptances holds acceptances" in printed, printed
    for statement in _DROP:
        await pg.execute(statement)
    assert _run(_UP)[0] == 0
    await store.record_checks("agent_x", store.PRODUCTION, ok[:4] + [
        store.CheckResult(store.OWNER_TERMS_ACCEPTED, "terms_not_accepted")])  # checks only: no history
    code, printed = _run(_DOWN)
    assert code == 0, printed
    for name in ("agent_purchase_access", "agent_purchase_access_checks", "agent_purchase_access_events",
                 "agent_terms_acceptances"):
        assert await pg.fetch_val(f"SELECT to_regclass('public.{name}') IS NULL"), name
    assert not await pg.fetch_val(
        "SELECT count(*) FROM pg_catalog.pg_proc WHERE proname = 'agent_purchase_access_append_only'")
    code, printed = _run(_DOWN)
    assert code == 0, "the down file on absent tables changes nothing and succeeds"


async def test_333_down_refuses_outside_read_committed(pg):
    assert _run(_UP)[0] == 0
    code, printed = _run(_DOWN, options="-c default_transaction_isolation=repeatable\\ read")
    assert code != 0 and "333 down refused: run it in READ COMMITTED" in printed, printed
    assert await pg.fetch_val("SELECT to_regclass('public.agent_purchase_access') IS NOT NULL")


async def test_333_survives_a_real_pg_dump_and_pg_restore(pg):
    import asyncpg

    from db import agent_purchase_access as store

    assert _run(_UP)[0] == 0
    await store.record_checks("agent_x", store.PRODUCTION,
                              [store.CheckResult(n, "ok") for n in store.CHECKS[store.PRODUCTION]])
    await store.suspend("agent_x", by=store.AUTO_SIGNALS, reason="refusal_spike",
                        detail="rows=20 refused=12 unknown=0 excluded=0")
    await store.record_acceptance("agent_x", "identity_x", "terms-2027-01", "a" * 64, "Example Partner Ltd")
    before = await _shape(pg)
    server = int((await pg.fetch_one("SHOW server_version_num"))["server_version_num"]) // 10000
    bin_dir = _pg_bin(server)
    if bin_dir is None:
        pytest.skip(f"needs pg_dump and pg_restore of the server's major ({server}); set PG_BIN_DIR")
    dump, restore = os.path.join(bin_dir, "pg_dump"), os.path.join(bin_dir, "pg_restore")
    base, _, name = _url().rpartition("/")
    name = name.split("?")[0]
    dst = f"{name}_333dst"
    admin = await asyncpg.connect(f"{base}/postgres")
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.execute(f'CREATE DATABASE "{dst}"')
        # The whole database, as a backup takes it: -t would leave out the trigger's function.
        blob = subprocess.run([dump, "-Fc", "--no-owner", "--no-privileges", f"{base}/{name}"],
                              capture_output=True, check=True).stdout
        done = subprocess.run([restore, "--exit-on-error", "--no-owner", "--no-privileges", "-d", f"{base}/{dst}"],
                              input=blob, capture_output=True)
        assert done.returncode == 0, done.stderr.decode()[-2000:]
        conn = await asyncpg.connect(f"{base}/{dst}")
        try:
            after = {part: {r["k"]: r["v"] for r in await conn.fetch(sql)} for part, sql in _SHAPE_SQL.items()}
            assert after == before
            assert await conn.fetchval("SELECT approved_by FROM public.agent_purchase_access") == "auto:checks"
            assert await conn.fetchval("SELECT count(*) FROM public.agent_purchase_access_checks") == 5
            assert await conn.fetchval("SELECT count(*) FROM public.agent_purchase_access_events") == 2
            assert await conn.fetchval("SELECT detail FROM public.agent_purchase_access_events "
                                       "WHERE event = 'suspended'") == "rows=20 refused=12 unknown=0 excluded=0"
            assert await conn.fetchval("SELECT identity_id FROM public.agent_terms_acceptances") == "identity_x"
            for table in ("agent_purchase_access_events", "agent_terms_acceptances"):
                with pytest.raises(asyncpg.RaiseError, match="append-only"):
                    await conn.execute(f"DELETE FROM public.{table}")
        finally:
            await conn.close()
        code, printed = _run(_UP, url=f"{base}/{dst}")
        assert code == 0, printed
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.close()

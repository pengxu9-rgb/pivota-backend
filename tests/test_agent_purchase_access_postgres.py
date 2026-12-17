"""Migration 333 (agent_purchase_access + agent_purchase_access_checks) on real Postgres.

What only Postgres shows: that 333 (the file, as its gated one-off applies it) runs twice, holds under an empty
search_path and refuses tables of another shape with nothing changed; that its CHECKs refuse an automatic
production approval, an approval or suspension with no one named, an unknown reason and a `passed` that disagrees
with its reason; that the checks cascade with their row; that the down file is one statement, refuses while a staff
decision exists or outside READ COMMITTED and drops the job's own rows; and that a real pg_dump and pg_restore brings
both tables back as they were. The store and gate tests (tests/test_agent_purchase_access.py) run here too, on the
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
    from tests.test_agent_purchase_access import *  # noqa: F401,F403 - the store and gate tests, on Postgres
    from tests.test_agent_purchase_access import _db  # noqa: F401 - the autouse fixture

_ROOT = Path(__file__).resolve().parent.parent
_UP = _ROOT / "db/migrations/333_agent_purchase_access.sql.disabled"
_DOWN = _ROOT / "db/migrations/down/333_agent_purchase_access_down.sql"
_RUNNER = _ROOT / "scripts/ops/apply_parted_migration.py"
_DROP = ("DROP TABLE IF EXISTS public.agent_purchase_access_checks",
         "DROP TABLE IF EXISTS public.agent_purchase_access")
_TABLES = "('agent_purchase_access', 'agent_purchase_access_checks')"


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
                              pg_catalog.to_regclass('public.agent_purchase_access_checks'))""",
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
    assert len(built["columns"]) == 16 and len(built["constraints"]) == 11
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
    None,
])
async def test_333_refuses_tables_of_another_shape_and_changes_nothing(pg, ddl):
    if ddl is None:
        assert _run(_UP)[0] == 0
        await pg.execute("ALTER TABLE public.agent_purchase_access_checks "
                         "DROP CONSTRAINT fk_agent_purchase_access_checks_access")
    else:
        await pg.execute(ddl)
    before = await _shape(pg)
    code, printed = _run(_UP)
    assert code != 0 and "333 refused" in printed, printed
    assert await _shape(pg) == before


@pytest.mark.parametrize("sql", [
    # The job may never approve production: an `auto:` approver is refused outside the sandbox.
    "INSERT INTO public.agent_purchase_access (agent_id, environment, status, approved_by, approved_at) "
    "VALUES ('agent_x', 'production', 'approved', 'auto:sandbox', now())",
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


async def test_333_down_refuses_while_a_staff_decision_exists_and_drops_the_jobs_own_rows(pg):
    from db import agent_purchase_access as store

    assert _run(_UP)[0] == 0
    ok = [store.CheckResult(n, "ok") for n in store.CHECKS[store.PRODUCTION]]
    await store.record_checks("agent_x", store.PRODUCTION, ok)
    await store.record_checks("agent_y", store.SANDBOX, [store.CheckResult(n, "ok") for n in store.CHECKS["sandbox"]])
    await store.approve("agent_x", by="lead@pivota.test")
    code, printed = _run(_DOWN)
    assert code != 0 and "333 down refused" in printed, printed
    await store.suspend("agent_x", by="lead@pivota.test")
    assert _run(_DOWN)[0] != 0, "a suspension is a staff decision too"
    await pg.execute("DELETE FROM public.agent_purchase_access WHERE environment = 'production'")
    code, printed = _run(_DOWN)  # what is left is the job's: a sandbox auto-approval and its checks
    assert code == 0, printed
    assert await pg.fetch_val("SELECT to_regclass('public.agent_purchase_access') IS NULL")
    assert await pg.fetch_val("SELECT to_regclass('public.agent_purchase_access_checks') IS NULL")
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
    await store.approve("agent_x", by="lead@pivota.test")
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
        blob = subprocess.run([dump, "-Fc", "--no-owner", "--no-privileges", "-t", "public.agent_purchase_access",
                               "-t", "public.agent_purchase_access_checks", f"{base}/{name}"],
                              capture_output=True, check=True).stdout
        done = subprocess.run([restore, "--exit-on-error", "--no-owner", "--no-privileges", "-d", f"{base}/{dst}"],
                              input=blob, capture_output=True)
        assert done.returncode == 0, done.stderr.decode()[-2000:]
        conn = await asyncpg.connect(f"{base}/{dst}")
        try:
            after = {part: {r["k"]: r["v"] for r in await conn.fetch(sql)} for part, sql in _SHAPE_SQL.items()}
            assert after == before
            assert await conn.fetchval("SELECT approved_by FROM public.agent_purchase_access") == "lead@pivota.test"
            assert await conn.fetchval("SELECT count(*) FROM public.agent_purchase_access_checks") == 4
        finally:
            await conn.close()
        code, printed = _run(_UP, url=f"{base}/{dst}")
        assert code == 0, printed
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.close()

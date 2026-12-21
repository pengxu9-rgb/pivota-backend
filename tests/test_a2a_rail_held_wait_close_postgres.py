"""The held-wait close's tests on Postgres: the SAME tests as tests/test_a2a_rail_held_wait_close.py (one source, dialect-aware).

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_dialect_check \\
        pytest tests/test_a2a_rail_held_wait_close_postgres.py
"""

from __future__ import annotations

import os

import pytest

from tests.test_a2a_rail_held_wait_close import *  # noqa: F401,F403 - the tests
from tests.test_a2a_rail_held_wait_close import _apply, _audit_308, _db, _fence, _held, _wait_dials, gate_on  # noqa: F401 - fixtures, helpers

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_DBNAME = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]

pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME or m in DATABASE_URL for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)


async def test_the_fence_holds_to_the_microsecond():
    """The stored times are microseconds: one off is another row's history."""
    from datetime import datetime, timedelta
    pid = await _held()
    fence = await _fence(pid)
    for key in ("pending_write_at", "state_entered_at"):
        near = (datetime.fromisoformat(fence[key]) + timedelta(microseconds=1)).isoformat()
        code, out, _ = await _apply(pid, fence={**fence, key: near})
        assert (code, out["reason"]) == (3, f"{key}_changed")
    assert (await _apply(pid, fence=fence))[0] == 0


async def test_two_operators_at_the_same_moment_end_it_once(monkeypatch, caplog):
    """Both read the held row and both decide to close it; the second's write then waits on the first's uncommitted one, on its
    own connection. The first commits: the second finds the row ended, writes nothing and logs no close."""
    import asyncio
    import contextvars
    import logging

    from db.database import database
    from services.payment_orchestration import a2a_rail_held_wait_close as close

    pid = await _held()
    f = await _fence(pid)
    expected = close.expected_from(code=f["code"], state_entered_at=f["state_entered_at"], pending_write=f["pending_write"],
                                   pending_write_at=f["pending_write_at"])
    real_read, real_write = close.ledger.get_held_wait_candidate, close.ledger.close_held_wait
    both_read, first_wrote, reads, waited = asyncio.Event(), asyncio.Event(), [], []

    async def read_then_wait_for_the_other(purchase_id):
        row = await real_read(purchase_id)
        reads.append(row["_raw_fence"])
        if len(reads) == 2:
            both_read.set()
        await asyncio.wait_for(both_read.wait(), 10)
        return row

    # Elect before acquiring a connection. Entering transaction() can yield, so
    # selecting the winner after entering let both tasks become the first writer.
    writers = iter(("first", "second"))
    second_pid = asyncio.get_running_loop().create_future()

    async def write_while_the_other_waits(purchase_id, **kw):
        if next(writers) == "second":
            await asyncio.wait_for(first_wrote.wait(), 10)
            async with database.transaction():
                second_pid.set_result((await database.fetch_one("SELECT pg_backend_pid() AS pid"))["pid"])
                return await real_write(purchase_id, **kw)

        async with database.transaction():
            done = await real_write(purchase_id, **kw)
            first_wrote.set()
            pid = await asyncio.wait_for(second_pid, 10)
            # Observe this exact pair of connections, not any unrelated lock wait.
            for _ in range(200):
                row = await database.fetch_one(
                    "SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid)) AS blocking", {"pid": pid})
                if row["blocking"]:
                    waited.append(True)
                    break
                await asyncio.sleep(0.02)
            return done

    monkeypatch.setattr(close.ledger, "get_held_wait_candidate", read_then_wait_for_the_other)
    monkeypatch.setattr(close.ledger, "close_held_wait", write_while_the_other_waits)

    def one(operator):
        return close.close(pid, expected=expected, operator=operator, evidence=close.evidence_from(
            reference="stmt-1", file_sha256="ab" * 32, observed_at=_observed(), provider_reference_kind="conversation_id",
            provider_reference=f"pvt-{pid}-0123abcd", attests_no_authorization=True, attests_no_charge=True,
            attests_no_merchant_order=True))

    with caplog.at_level(logging.WARNING):
        # An empty context each: a task that copies this one's would share its connection, and nothing would race.
        results = await asyncio.gather(*(asyncio.create_task(one(o), context=contextvars.Context()) for o in ("ops-1", "ops-2")))
    assert waited == [True] and len(reads) == 2 and reads[0] == reads[1]
    assert sorted((r["outcome"], r["reason"]) for r in results) == [
        ("refused", "fence_lost"), ("resolved", "operator_confirmed_not_charged")]
    assert len([r for r in caplog.records if "closed a held wait" in r.getMessage()]) == 1


def _observed():
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()


# ── migration 308 on Postgres: down, an empty search_path, a temporary twin, a real dump and restore ─────────────

_T308 = "public.a2a_rail_held_wait_close_audit"


async def _count_308():
    from db.database import database
    return (await database.fetch_one(f"SELECT COUNT(*) AS n FROM {_T308}"))["n"]


async def _objects_308():
    from db.database import database
    row = await database.fetch_one(
        "SELECT to_regclass('public.a2a_rail_held_wait_close_audit') IS NOT NULL AS has_table, EXISTS (SELECT 1 FROM pg_proc p "
        "JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'public' "
        "AND p.proname = 'prevent_a2a_rail_held_wait_close_audit_mutation') AS has_function")
    return bool(row["has_table"]), bool(row["has_function"])


async def test_308_down_refuses_while_a_record_exists_and_drops_everything_once_empty():
    from db.database import database
    import db.a2a_rail_ledger as ledger
    from tests.test_a2a_rail_held_wait_close import _DOWN_308, _apply_migration_308

    down = _DOWN_308.read_text("utf-8")
    pid = await _held()
    assert (await _apply(pid))[0] == 0
    with pytest.raises(Exception, match="308 down refused"):
        await database.execute(down)
    assert await _objects_308() == (True, True) and await ledger.held_wait_close_audit_ready() and await _count_308() == 1
    # Empty (a fresh apply on a dropped table): the table, its trigger and its function all go, and a second run is a no-op.
    await database.execute(f"DROP TABLE {_T308}")
    await _apply_migration_308()
    for _ in range(2):
        await database.execute(down)
        assert await _objects_308() == (False, False) and not await ledger.held_wait_close_audit_ready()
    await _apply_migration_308()
    assert await ledger.held_wait_close_audit_ready()


async def test_308_works_under_an_empty_search_path_and_a_temporary_twin_never_takes_the_record():
    """pg_restore runs with search_path ''; a writer's TEMP table of the same name comes first on an ordinary path. The
    trigger fires in both, and the close's qualified INSERT lands in the real table."""
    from db.database import database
    import db.a2a_rail_ledger as ledger

    pid = await _held()
    fence = await _fence(pid)
    async with database.connection() as connection:
        async with connection.transaction():
            await database.execute("SET LOCAL search_path = ''")
            with pytest.raises(Exception, match="append-only"):
                await database.execute(f"DELETE FROM {_T308}")
    async with database.connection():
        await database.execute("CREATE TEMP TABLE a2a_rail_held_wait_close_audit (LIKE public.a2a_rail_held_wait_close_audit)")
        try:
            assert (await _apply(pid, fence=fence))[0] == 0
            assert (await database.fetch_one("SELECT COUNT(*) AS n FROM pg_temp.a2a_rail_held_wait_close_audit"))["n"] == 0
            assert (await database.fetch_one(f"SELECT COUNT(*) AS n FROM {_T308}"))["n"] == 1
        finally:
            await database.execute("DROP TABLE pg_temp.a2a_rail_held_wait_close_audit")
    assert (await ledger.get_held_wait_close(pid))["operator_ref"] == "ops-1"


def _pg_bin(major):
    """The directory holding pg_dump and pg_restore of the SERVER's major, searched as
    tests/test_seller_admission_m1_postgres._pg_bin does. The gate and the 17 restore check install that client
    under /usr/lib/postgresql/<major>/bin, while PATH's pg_dump is Ubuntu's wrapper, which may report another major."""
    import shutil
    import subprocess
    which = shutil.which("pg_dump")
    for d in ([os.environ["PG_BIN_DIR"]] if os.environ.get("PG_BIN_DIR") else []) + [
            f"/usr/lib/postgresql/{major}/bin", f"/opt/homebrew/opt/postgresql@{major}/bin",
            f"/usr/local/opt/postgresql@{major}/bin"] + ([os.path.dirname(which)] if which else []):
        tools = [os.path.join(d, t) for t in ("pg_dump", "pg_restore")]
        if all(os.path.isfile(t) for t in tools) and all(f"(PostgreSQL) {major}." in subprocess.run(
                [t, "--version"], capture_output=True, text=True, timeout=10).stdout for t in tools):
            return d
    return None


async def test_308_survives_a_real_pg_dump_and_pg_restore_into_an_empty_database():
    """The record and its guard come back whole: pg_restore runs with search_path '' (the 303 trap)."""
    import subprocess

    import asyncpg

    from db.database import database
    from tests.test_a2a_rail_held_wait_close import _MIGRATION_308, _row_308
    from tests.test_a2a_rail_decline_close import _split

    server = int((await database.fetch_one("SHOW server_version_num"))["server_version_num"]) // 10000
    bin_dir = _pg_bin(server)
    if bin_dir is None:
        pytest.skip(f"needs pg_dump and pg_restore of the server's major ({server}); set PG_BIN_DIR")
    dump, restore = os.path.join(bin_dir, "pg_dump"), os.path.join(bin_dir, "pg_restore")
    dsn = DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")
    base, _, name = dsn.rpartition("/")
    name = name.split("?")[0]
    src, dst = f"{name}_308src", f"{name}_308dst"
    admin = await asyncpg.connect(f"{base}/postgres")
    try:
        for db in (src, dst):
            await admin.execute(f'DROP DATABASE IF EXISTS "{db}"')
            await admin.execute(f'CREATE DATABASE "{db}"')
        conn = await asyncpg.connect(f"{base}/{src}")
        try:
            for statement in _split(_MIGRATION_308.read_text("utf-8")):
                await conn.execute(statement)
            row = _row_308()
            cols = list(row)
            await conn.execute(f"INSERT INTO {_T308} ({', '.join(cols)}) VALUES ({', '.join(f'${i + 1}' for i in range(len(cols)))})",
                               *row.values())
        finally:
            await conn.close()
        blob = subprocess.run([dump, "-Fc", "--no-owner", "--no-privileges", f"{base}/{src}"], capture_output=True, check=True).stdout
        done = subprocess.run([restore, "--exit-on-error", "--no-owner", "--no-privileges", "-d", f"{base}/{dst}"], input=blob,
                              capture_output=True)
        assert done.returncode == 0, done.stderr.decode()[-2000:]
        conn = await asyncpg.connect(f"{base}/{dst}")
        try:
            assert await conn.fetchval(f"SELECT COUNT(*) FROM {_T308}") == 1
            assert await conn.fetchval(f"SELECT operator_ref FROM {_T308}") == "ops-1"
            for statement in (f"UPDATE {_T308} SET operator_ref = 'x'", f"DELETE FROM {_T308}", f"TRUNCATE {_T308}"):
                with pytest.raises(asyncpg.PostgresError, match="append-only"):
                    await conn.execute(statement)
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(f"INSERT INTO {_T308} SELECT 'ap_{'2' * 24}', from_state, from_code, from_state_entered_at, "
                                   "from_pending_write, from_pending_write_at, resolved_state, resolution_code, provider_status, "
                                   "operator_ref, evidence_source, 'stmt-other', evidence_file_sha256, evidence_observed_at, "
                                   "provider_reference_kind, attests_no_authorization, attests_no_charge, attests_no_merchant_order, "
                                   f"provider_origin, evidence_sha256, recorded_at FROM {_T308}")
            assert await conn.fetchval(
                "SELECT COUNT(*) FROM pg_trigger WHERE tgrelid = 'public.a2a_rail_held_wait_close_audit'::regclass "
                "AND tgname = 'a2a_rail_held_wait_close_audit_immutable' AND tgenabled = 'O'") == 1
        finally:
            await conn.close()
    finally:
        for db in (src, dst):
            await admin.execute(f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')
        await admin.close()

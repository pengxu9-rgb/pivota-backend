"""The held-order finish's tests on Postgres: the SAME tests as tests/test_a2a_rail_held_order_finish.py (one source,
dialect-aware), and what only Postgres shows: one statement, operators at the same moment, migration 340 itself.

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_dialect_check \\
        pytest tests/test_a2a_rail_held_order_finish_postgres.py
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

import db.a2a_rail_ledger as ledger
from db.database import database
from services.payment_orchestration import a2a_rail, a2a_rail_held_order_finish as finish
from tests.test_a2a_rail_held_order_finish import *  # noqa: F401,F403 - the tests
from tests.test_a2a_rail_held_order_finish import (  # noqa: F401 - fixtures, helpers
    PAID, REFUNDED, SHA, STORE_ORDER, TASK, _agrees, _apply, _apply_migration_340, _audit_340, _db, _dials, _drop_340, _DOWN_340,
    _evidence, _fence, _finish_dials, _held, _parts_340, _raw, _records, _row, _row_340, _write, both_endings,
)
from tests.test_a2a_rail_checkout import _client
from tests.test_a2a_rail_held_wait_close_postgres import _pg_bin

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_DBNAME = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]

pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME or m in DATABASE_URL for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)

_T340 = "public.a2a_rail_held_order_finish_audit"


async def test_the_fence_holds_to_the_microsecond():
    pid = await _held()
    fence = await _fence(pid)
    before = await _raw(pid)
    near = (datetime.fromisoformat(fence["state_entered_at"]) + timedelta(microseconds=1)).isoformat()
    code, out, _ = await _apply(pid, fence={**fence, "state_entered_at": near})
    assert (code, out["reason"]) == (3, "state_entered_at_changed")
    # The write's own fence too.
    assert await _write(pid, fence={"state_entered_at": before["state_entered_at"] + timedelta(microseconds=1)}) is False
    assert await _raw(pid) == before and await _records() == []
    assert (await _apply(pid, fence=fence))[0] == 0


def _given(command, **over):
    from dataclasses import replace
    ending = finish.PAID if command == PAID else finish.REFUNDED
    attests = {name: True for name in ending.attests}
    evidence = finish.evidence_from(
        ending, reference="store-mail-1", file_sha256=SHA, observed_at=(datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),
        order_number=STORE_ORDER, order_total="51.49", order_currency="USD", attests=attests)
    return ending, replace(evidence, **over)


async def _race(monkeypatch, calls):
    """Run `calls` (two coroutines' factories) on a connection each: both decide first, then the second's write waits on the
    first's uncommitted one. Returns their results, and proves that the wait happened."""
    real = ledger.finish_held_order
    first_wrote, waited, arrived, both = asyncio.Event(), [], [], asyncio.Event()
    second_pid = asyncio.get_running_loop().create_future()

    async def write(purchase_id, **kw):
        # Elected before a connection is taken: entering a transaction yields.
        arrived.append(purchase_id)
        mine = len(arrived)
        if mine == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 10)
        if mine == 2:
            await asyncio.wait_for(first_wrote.wait(), 10)
            async with database.transaction():
                second_pid.set_result((await database.fetch_one("SELECT pg_backend_pid() AS pid"))["pid"])
                return await real(purchase_id, **kw)
        async with database.transaction():
            done = await real(purchase_id, **kw)
            first_wrote.set()
            other = await asyncio.wait_for(second_pid, 10)
            for _ in range(200):
                row = await database.fetch_one("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid)) AS blocking", {"pid": other})
                if row["blocking"]:
                    waited.append(True)
                    break
                await asyncio.sleep(0.02)
            return done

    monkeypatch.setattr(ledger, "finish_held_order", write)
    # An empty context each: a task that copies this one's would share its connection, and nothing would race.
    results = await asyncio.gather(*(asyncio.create_task(call(), context=contextvars.Context()) for call in calls))
    assert waited == [True]
    return results


async def _call(pid, command, operator="ops-1", **over):
    ending, evidence = _given(command, **over)
    f = await _fence(pid)
    expected = finish.expected_from(code=f["code"], state_entered_at=f["state_entered_at"], token_digest16=f["token_digest16"],
                                    task_digest16=f["task_digest16"], pending_write=f["pending_write"])
    rail = _agrees(order_id=evidence.order_number)
    return lambda: finish.finish(pid, ending=ending, expected=expected, evidence=evidence, operator=operator, client=_client(rail))


@pytest.mark.parametrize("second", [PAID, REFUNDED])
async def test_two_operators_at_the_same_moment_finish_it_once(monkeypatch, caplog, second):
    pid = await _held()
    calls = [await _call(pid, PAID), await _call(pid, second, "ops-2", reference="store-mail-2", file_sha256="cd" * 32)]
    with caplog.at_level(logging.WARNING):
        results = await _race(monkeypatch, calls)
    assert sorted(r["outcome"] for r in results) == ["refused", "resolved"]
    [lost] = [r for r in results if r["outcome"] == "refused"]
    [won] = [r for r in results if r["outcome"] == "resolved"]
    assert lost["reason"] == "fence_lost"
    [record] = await _records()
    row = await _row(pid)
    assert record["resolution_code"] == row["last_error_code"] == won["reason"] and record["resolved_state"] == row["state"]
    assert len([r for r in caplog.records if "a2a_rail_held_order_finish:" in r.getMessage()]) == 1


@both_endings
async def test_two_purchases_given_one_store_order_at_the_same_moment_finish_one(monkeypatch, command):
    first, second = await _held(kept=False), await _held(kept=False)
    before = {pid: await _raw(pid) for pid in (first, second)}
    calls = [await _call(first, command), await _call(second, command, reference="store-mail-2", file_sha256="cd" * 32)]
    results = await _race(monkeypatch, calls)
    assert sorted((r["outcome"], r["reason"]) for r in results) == [
        ("refused", "order_number_already_used"), ("resolved", finish.PAID.code if command == PAID else finish.REFUNDED.code)]
    [record] = await _records()
    loser = second if record["purchase_id"] == first else first
    assert await _raw(loser) == before[loser]


@both_endings
async def test_a_refused_record_undoes_the_transition_in_the_same_statement(command):
    """The apply that fails between its two writes: the record is refused after the UPDATE ran. The row is exactly as it was,
    and the same apply works once the fault is gone."""
    pid = await _held()
    before = await _raw(pid)
    await database.execute("CREATE FUNCTION public.t340_boom() RETURNS trigger LANGUAGE plpgsql AS "
                           "$b$ BEGIN RAISE EXCEPTION 'disk on fire'; END $b$")
    try:
        await database.execute(f"CREATE TRIGGER t340_boom AFTER INSERT ON {_T340} FOR EACH ROW EXECUTE FUNCTION public.t340_boom()")
        with pytest.raises(Exception, match="disk on fire"):
            await _apply(pid, command)
        assert await _raw(pid) == before and await _records() == []
        await database.execute(f"DROP TRIGGER t340_boom ON {_T340}")
        assert (await _apply(pid, command))[0] == 0
    finally:
        await database.execute("DROP FUNCTION IF EXISTS public.t340_boom() CASCADE")


@both_endings
async def test_an_apply_whose_answer_was_lost_reads_as_done_when_it_runs_again(monkeypatch, command):
    pid = await _held()
    fence, evidence = await _fence(pid), _evidence(command)
    real = ledger.finish_held_order

    async def committed_then_lost(*a, **kw):
        assert await real(*a, **kw) is True
        raise ConnectionResetError("the connection was lost")
    with monkeypatch.context() as m:
        m.setattr(ledger, "finish_held_order", committed_then_lost)
        with pytest.raises(ConnectionResetError):
            await _apply(pid, command, fence=fence, evidence=evidence)
    after, records = await _raw(pid), await _records()
    code, out, _ = await _apply(pid, command, fence=fence, evidence=evidence)
    assert (code, out["outcome"]) == (0, "already_resolved")
    assert await _raw(pid) == after and await _records() == records and len(records) == 1


# ── migration 340 on Postgres: readiness, down, an empty search_path, a temporary twin, a real dump and restore ──


@pytest.mark.parametrize("break_it", [
    "DROP TRIGGER a2a_rail_held_order_finish_audit_immutable ON {t}",
    "ALTER TABLE {t} DISABLE TRIGGER a2a_rail_held_order_finish_audit_immutable",
    "DROP TRIGGER a2a_rail_held_order_finish_audit_immutable ON {t}; CREATE TRIGGER a2a_rail_held_order_finish_audit_immutable "
    "BEFORE UPDATE OR DELETE ON {t} FOR EACH STATEMENT EXECUTE FUNCTION public.prevent_a2a_rail_held_order_finish_audit_mutation()",
], ids=["none", "disabled", "no_truncate"])
async def test_a_guard_that_is_not_whole_is_not_ready(break_it):
    assert await ledger.held_order_finish_audit_ready()
    for statement in break_it.format(t=_T340).split("; "):
        await database.execute(statement)
    assert not await ledger.held_order_finish_audit_ready()


async def test_truncate_is_refused_and_a_second_run_of_340_changes_nothing():
    pid = await _held()
    assert (await _apply(pid))[0] == 0
    with pytest.raises(Exception, match="append-only"):
        await database.execute(f"TRUNCATE {_T340}")
    with pytest.raises(Exception, match="already exists"):
        await _apply_migration_340()
    assert len(await _records()) == 1 and await ledger.held_order_finish_audit_ready()


async def _objects_340():
    row = await database.fetch_one(
        "SELECT to_regclass('public.a2a_rail_held_order_finish_audit') IS NOT NULL AS has_table, EXISTS (SELECT 1 FROM pg_proc p "
        "JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'public' "
        "AND p.proname = 'prevent_a2a_rail_held_order_finish_audit_mutation') AS has_function")
    return bool(row["has_table"]), bool(row["has_function"])


async def test_340_down_refuses_while_a_record_exists_and_drops_everything_once_empty():
    down = _DOWN_340.read_text("utf-8")
    pid = await _held()
    assert (await _apply(pid))[0] == 0
    with pytest.raises(Exception, match="340 down refused"):
        await database.execute(down)
    assert await _objects_340() == (True, True) and await ledger.held_order_finish_audit_ready() and len(await _records()) == 1
    await database.execute(f"DROP TABLE {_T340}")
    await database.execute("DROP FUNCTION public.prevent_a2a_rail_held_order_finish_audit_mutation()")
    await _apply_migration_340()
    for _ in range(2):
        await database.execute(down)
        assert await _objects_340() == (False, False) and not await ledger.held_order_finish_audit_ready()
    await _apply_migration_340()
    assert await ledger.held_order_finish_audit_ready()


@both_endings
async def test_it_works_under_an_empty_search_path_and_temporary_twins_take_nothing(command):
    """A writer's TEMP tables of the same names come first on an ordinary path: every read and write here is qualified."""
    pid = await _held()
    fence = await _fence(pid)
    async with database.connection():
        for table in ("a2a_rail_held_order_finish_audit", "a2a_rail_purchases"):
            await database.execute(f"CREATE TEMP TABLE {table} (LIKE public.{table})")
        try:
            assert (await _apply(pid, command, fence=fence))[0] == 0
            for table, n in (("pg_temp.a2a_rail_held_order_finish_audit", 0), ("pg_temp.a2a_rail_purchases", 0), (_T340, 1)):
                assert (await database.fetch_one(f"SELECT COUNT(*) AS n FROM {table}"))["n"] == n, table
        finally:
            for table in ("a2a_rail_held_order_finish_audit", "a2a_rail_purchases"):
                await database.execute(f"DROP TABLE pg_temp.{table}")
    async with database.connection():
        async with database.transaction():
            await database.execute("SET LOCAL search_path = ''")
            assert await ledger.held_order_finish_audit_ready()
            assert (await ledger.get_held_order_finish(pid))["operator_ref"] == "ops-1"
            assert await ledger.store_order_number_used("ap_" + "0" * 24, "www.merchant.example", STORE_ORDER) is True
            with pytest.raises(Exception, match="append-only"):
                await database.execute(f"DELETE FROM {_T340}")


async def test_340_survives_a_real_pg_dump_and_pg_restore_into_an_empty_database():
    """The record, its indexes and its guard come back whole: pg_restore runs with search_path ''."""
    import asyncpg

    server = int((await database.fetch_one("SHOW server_version_num"))["server_version_num"]) // 10000
    bin_dir = _pg_bin(server)
    if bin_dir is None:
        pytest.skip(f"needs pg_dump and pg_restore of the server's major ({server}); set PG_BIN_DIR")
    dump, restore = os.path.join(bin_dir, "pg_dump"), os.path.join(bin_dir, "pg_restore")
    base, _, name = DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://").rpartition("/")
    name = name.split("?")[0]
    src, dst = f"{name}_340src", f"{name}_340dst"

    def insert(row):
        return (f"INSERT INTO {_T340} ({', '.join(row)}) VALUES ({', '.join(f'${i + 1}' for i in range(len(row)))})", *row.values())

    admin = await asyncpg.connect(f"{base}/postgres")
    try:
        for db in (src, dst):
            await admin.execute(f'DROP DATABASE IF EXISTS "{db}"')
            await admin.execute(f'CREATE DATABASE "{db}"')
        conn = await asyncpg.connect(f"{base}/{src}")
        try:
            async with conn.transaction():
                for statement in _parts_340()[0][2]:
                    await conn.execute(statement)
            await conn.execute(*insert(_row_340()))
        finally:
            await conn.close()
        blob = subprocess.run([dump, "-Fc", "--no-owner", "--no-privileges", f"{base}/{src}"], capture_output=True, check=True).stdout
        done = subprocess.run([restore, "--exit-on-error", "--no-owner", "--no-privileges", "-d", f"{base}/{dst}"], input=blob,
                              capture_output=True)
        assert done.returncode == 0, done.stderr.decode()[-2000:]
        conn = await asyncpg.connect(f"{base}/{dst}")
        try:
            assert await conn.fetchval(f"SELECT operator_ref FROM {_T340}") == "ops-1"
            for statement in (f"UPDATE {_T340} SET operator_ref = 'x'", f"DELETE FROM {_T340}", f"TRUNCATE {_T340}"):
                with pytest.raises(asyncpg.PostgresError, match="append-only"):
                    await conn.execute(statement)
            other = dict(purchase_id="ap_" + "2" * 24, evidence_reference="store-mail-2", evidence_file_sha256="2" * 64)
            with pytest.raises(asyncpg.UniqueViolationError, match="store_order"):
                await conn.execute(*insert(_row_340(**other, store_order_number="ab-1001")))
            with pytest.raises(asyncpg.UniqueViolationError, match="evidence_reference"):
                await conn.execute(*insert(_row_340(**{**other, "evidence_reference": "store-mail-1"}, store_order_number="2")))
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(*insert(_row_340(**other, store_order_number="2", order_total_minor=2501)))
            await conn.execute(*insert(_row_340(**other, store_order_number="2")))
            assert await conn.fetchval(
                f"SELECT COUNT(*) FROM pg_trigger WHERE tgrelid = '{_T340}'::regclass "
                "AND tgname = 'a2a_rail_held_order_finish_audit_immutable' AND tgenabled = 'O'") == 1
        finally:
            await conn.close()
    finally:
        for db in (src, dst):
            await admin.execute(f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')
        await admin.close()

"""The A2A worker's fast loop on Postgres: the SAME tests as tests/test_a2a_rail_loop.py (one source, dialect-aware),
collected here so the Postgres dialect gate runs them. The claims, the locks and one connection per step are the real ones.

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_dialect_check \\
        pytest tests/test_a2a_rail_loop_postgres.py
"""

from __future__ import annotations

import asyncio
import functools
import itertools
import os
from datetime import datetime, timezone

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from db.database import database
from services import audit_scheduler, scheduler_job_runner as runner
from services.payment_orchestration import a2a_rail_loop as loop, a2a_rail_pace as pace, a2a_rail_worker as worker
from tests.test_a2a_rail_loop import *  # noqa: F401,F403 - the tests
from tests.test_a2a_rail_loop import _db, _dials, _claims, _cut, _names, _open, _running, _until  # noqa: F401
from tests import test_a2a_rail_checkout as base, test_a2a_rail_fast_steps as fast

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_DBNAME = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]

# Replaces the imported SQLite-arm mark: run only on a throwaway Postgres database.
pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME or m in DATABASE_URL for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)


async def _backends(where):
    return await database.fetch_val(
        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid() AND " + where)


async def test_steps_side_by_side_are_so_many_sessions_and_an_idle_one_holds_none(monkeypatch):
    """A step holds a connection only while it talks to the database: four of them waiting for the rail hold none."""
    at_the_rail, talking, go = [], [], asyncio.Event()

    async def step(client, row, name):
        async with database.transaction():
            talking.append(await database.fetch_val("SELECT pg_backend_pid()"))
            await _until(lambda: len(talking) == 4)
        at_the_rail.append(row["id"])
        await go.wait()
        await worker.ledger.release_claim(row["id"], name, next_poll_at=worker._later(3600))
        return "waiting_on_buyer"

    monkeypatch.setattr(worker, "step", step)
    monkeypatch.setattr(loop, "LOOK_SECONDS", 30)  # no look of its own in between
    for buyer in range(4):
        await _open(buyer)
    async with _running():
        await _until(lambda: len(at_the_rail) == 4)
        assert len(set(talking)) == 4
        await _until(lambda: _nothing_in_a_transaction())
        go.set()
        await _until(lambda: loop._looking.counts.get("waiting_on_buyer") == 4)


async def _nothing_in_a_transaction():
    return await _backends("state <> 'idle'") == 0


async def test_a_run_cut_while_a_claim_waits_for_a_lock_gives_back_the_ones_before_it():
    """A real lock on the second row: the cut lands inside the claim's own statement, which the server then ends."""
    import asyncpg

    pids = [await _open(buyer) for buyer in range(3)]
    for i, pid in enumerate(pids):
        await base._ago("next_poll_at", 100 - i, pid)
    blocker = await asyncpg.connect(DATABASE_URL)
    try:
        await blocker.execute("BEGIN")
        await blocker.execute("SELECT 1 FROM a2a_rail_purchases WHERE id = $1 FOR UPDATE", pids[1])

        async def waits():
            # The blocker is inside a transaction, which would keep reading the first picture it took of the sessions.
            await blocker.execute("SELECT pg_stat_clear_snapshot()")
            return await blocker.fetchval("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                                          "AND wait_event_type = 'Lock' AND query LIKE '%SET claimed_by%'")

        await _cut(loop.run(base._client(base.Rail()), _names()), waits)
        assert await _claims() == {}  # while the lock is still there
    finally:
        await blocker.execute("ROLLBACK")
        await blocker.close()


# ── a release: the scheduler stops, then the pool is closed ──────────────────────────────────


async def _release_during(monkeypatch, rail, run):
    """The job as the scheduler runs it, stopped as main.shutdown_event stops it once the rail has the request."""
    client, count = base._client(rail), itertools.count()
    wrapped = functools.partial(runner.run_isolated, "a2a_rail_purchase_poll",
                                lambda: run(client, lambda: f"old-{next(count)}"), deadline_seconds=300)
    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.add_job(wrapped, "interval", seconds=20, max_instances=6, next_run_time=datetime.now(timezone.utc))
    scheduler.start()
    monkeypatch.setattr(audit_scheduler, "_SCHEDULER", scheduler)
    monkeypatch.setattr(audit_scheduler, "_DRAIN_SECONDS", 0.2)
    await asyncio.wait_for(rail.reached.wait(), 10)
    try:
        await asyncio.wait_for(audit_scheduler.stop_scheduler(), 10)
    finally:
        await database.disconnect()
        await database.connect()


@pytest.mark.parametrize("on_key,switch,pending,code", [
    (fast.POLL, "1", None, "paid_sent:1:await_unseen:paid_unseen"),
    (fast.PAID, "1", None, "paid_sent:1:await_unseen:paid_unseen"),
    (fast.POLL, "", worker.CHECKOUT_SETUP_ACTION, "paid_sent:1:await"),  # held for a person, as every cut relay was
])
async def test_what_a_release_cuts_is_written_down_before_the_pool_is_closed(monkeypatch, on_key, switch, pending, code):
    """The approval page is polled every few seconds, so most releases cut one. Its purchase stayed claimed for ten
    minutes, and was then held for a person: the buyer had approved, and nobody ordered."""
    pid = await (fast._polled() if on_key == fast.POLL else fast._asked())
    await fast._entered(pid, 12)
    await base._ago("next_poll_at", 1, pid)
    monkeypatch.setenv(pace.FAST_STEPS_ENV, switch)

    async def tick(client, new_name):
        return await worker.run_tick(client, new_name())

    await _release_during(monkeypatch, fast._Hangs(on_key), loop.run if switch else tick)
    row = await base._row(pid)
    assert (row["state"], row["claimed_by"], row["pending_write"], row["last_error_code"]) == (
        "awaiting_authorization", None, pending, code)
    if not switch:
        return
    # The next worker goes on, and the buyer's approval buys what it was given for.
    rail = base.Rail().on(fast.POLL, base._token_result()).on(fast.SETUP, base.CONFIRM_CARD).on(
        fast.CONFIRM, base._checkout_await())
    assert await base._step(rail, pid) == "placing" and rail.actions() == [fast.POLL, fast.SETUP, fast.CONFIRM]


async def test_a_stuck_steps_session_is_closed_when_its_run_is_cut(monkeypatch):
    """A step that waits for the database and will not end: its connection does not stay taken (scheduler_job_runner)."""
    import asyncpg

    monkeypatch.setattr(loop, "CUT_SECONDS", 0.2)
    pid = await _open()
    blocker = await asyncpg.connect(DATABASE_URL)
    over = asyncio.Event()

    async def stubborn(client, row, name):
        while not over.is_set():
            try:
                await database.execute("UPDATE a2a_rail_purchases SET updated_at = now() WHERE id = :i", {"i": pid})
                await over.wait()
            except asyncio.CancelledError:
                continue
            except Exception:  # its session was closed under it
                over.set()
        return "waiting_on_buyer"

    monkeypatch.setattr(worker, "step", stubborn)
    cut = []
    monkeypatch.setattr(runner, "cut_connection", lambda ctx, task, _real=runner.cut_connection: cut.append(_real(ctx, task)))
    run = asyncio.ensure_future(loop.run(base._client(base.Rail()), _names()))
    try:
        await _until(lambda: loop._in_hand)
        await blocker.execute("BEGIN")
        await blocker.execute("SELECT 1 FROM a2a_rail_purchases WHERE id = $1 FOR UPDATE", pid)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run, 10)
        assert len(cut) == 1 and not loop._in_hand
    finally:
        await blocker.execute("ROLLBACK")
        await blocker.close()
        over.set()
        await asyncio.sleep(0.1)

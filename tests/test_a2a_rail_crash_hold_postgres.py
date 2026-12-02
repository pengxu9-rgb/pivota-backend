"""The crash hold's tests on Postgres: the SAME tests as tests/test_a2a_rail_crash_hold.py, collected here so the Postgres
dialect gate runs them.

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_dialect_check \\
        pytest tests/test_a2a_rail_crash_hold_postgres.py
"""

from __future__ import annotations

import os

import pytest

from tests.test_a2a_rail_crash_hold import *  # noqa: F401,F403 - the tests
from tests.test_a2a_rail_crash_hold import _db, token_step_on  # noqa: F401 - the autouse fixtures

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_DBNAME = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]

pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME or m in DATABASE_URL for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)


async def test_a_hold_that_waits_for_a_lock_keeps_no_other_purchase_of_its_tick(monkeypatch, caplog):
    """The real lock, through the real runner: the cut tick ends in time, its other purchase's claim is given back at once, and the
    hold lands when the lock goes. On the tick's own connection the give-back would wait behind the hold's write."""
    import asyncio
    import logging
    import time

    import asyncpg

    import db.a2a_rail_ledger as ledger
    from services import scheduler_job_runner as runner
    from services.payment_orchestration import a2a_rail_worker as worker
    from tests import test_a2a_rail_crash_hold as base

    monkeypatch.setattr(worker, "HOLD_WRITE_SECONDS", 0.5)
    pid = (await base._open())["id"]
    other = (await base._open(agent_user_ref_hash="o" * 64))["id"]
    await base._ago("next_poll_at", 60, purchase_id=pid)
    await base._ago("next_poll_at", 1, purchase_id=other)
    real, blocker, ended = ledger.release_claim, await asyncpg.connect(DATABASE_URL), []

    async def release(purchase_id, worker_id, **kw):
        if kw and purchase_id == pid:
            await blocker.execute("BEGIN")
            await blocker.execute("SELECT 1 FROM a2a_rail_purchases WHERE id = $1 FOR UPDATE", pid)
            try:
                return await real(purchase_id, worker_id, **kw)
            finally:
                ended.append(purchase_id)
        return await real(purchase_id, worker_id, **kw)
    monkeypatch.setattr(ledger, "release_claim", release)
    rail = base.Rail().on("payment.method-view#submit", base.MONEY)

    async def tick():
        await worker.run_tick(base._client(rail), "a2aw_locked")
    caplog.set_level(logging.INFO)
    t0 = time.monotonic()
    try:
        with pytest.raises(runner.JobDeadlineExceeded) as cut:
            await runner.run_isolated("a2a_crash_hold_lock_test", tick, deadline_seconds=1.0)
        assert not cut.value.zombie and time.monotonic() - t0 < 4 and ended == []
        assert (await base._row(other))["claimed_by"] is None  # while the lock is still there
        assert (await base._row(pid))["claimed_by"] == "a2aw_locked"
        assert base._lines(caplog) == [base.LINE.format(pid, "money_result_seen") + " unconfirmed"]
    finally:
        await blocker.execute("ROLLBACK")
        await blocker.close()
    for _ in range(100):
        await asyncio.sleep(0.02)
        if not worker._HOLDS_ON_THE_WAY:
            break
    row = await base._row(pid)
    assert (row["last_error_code"], row["claimed_by"], ended, worker._HOLDS_ON_THE_WAY) == ("money_result_seen", None, [pid], set())

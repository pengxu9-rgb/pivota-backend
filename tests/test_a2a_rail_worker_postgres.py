"""The A2A rail worker's tests on Postgres: the SAME tests as tests/test_a2a_rail_worker.py (one source,
dialect-aware), collected here so the Postgres dialect gate runs them.

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_dialect_check \\
        pytest tests/test_a2a_rail_worker_postgres.py
"""

from __future__ import annotations

import os

import pytest

from tests.test_a2a_rail_worker import *  # noqa: F401,F403 - the tests
from tests.test_a2a_rail_worker import _db  # noqa: F401 - the autouse fixture (`import *` skips `_` names)

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_DBNAME = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]

# Replaces the imported SQLite-arm mark: run only on a throwaway Postgres database.
pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME or m in DATABASE_URL for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)


async def test_a_tick_cut_while_a_claim_waits_for_a_lock_gives_back_the_ones_before_it():
    """A real lock on the second row: the cut lands inside the claim's own statement, which the server then ends."""
    import asyncio

    import asyncpg

    import db.a2a_rail_ledger as ledger
    from services.payment_orchestration import a2a_rail_worker as worker
    from tests import test_a2a_rail_worker as base

    pids = [(await base._open(agent_user_ref_hash=f"{i:064d}"))["id"] for i in range(3)]
    for i, pid in enumerate(pids):
        await base._ago("next_poll_at", 100 - i, purchase_id=pid)
    blocker = await asyncpg.connect(DATABASE_URL)
    try:
        await blocker.execute("BEGIN")
        await blocker.execute("SELECT 1 FROM a2a_rail_purchases WHERE id = $1 FOR UPDATE", pids[1])
        tick = asyncio.ensure_future(worker.run_tick(base._client(base.Rail()), "a2aw_locked"))
        for _ in range(500):  # until the second claim's statement waits for the lock
            await asyncio.sleep(0.02)
            if await blocker.fetchval("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                                      "AND wait_event_type = 'Lock' AND query LIKE '%SET claimed_by%'"):
                break
        else:
            raise AssertionError("the claim never waited")
        tick.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(tick, 10)
        assert await base._claims() == {}  # while the lock is still there
    finally:
        await blocker.execute("ROLLBACK")
        await blocker.close()
    assert await base._claims() == {} and await ledger.list_claims_of("a2aw_locked") == []

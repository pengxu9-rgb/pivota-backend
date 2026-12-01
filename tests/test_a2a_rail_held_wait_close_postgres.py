"""The held-wait close's tests on Postgres: the SAME tests as tests/test_a2a_rail_held_wait_close.py (one source, dialect-aware).

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_dialect_check \\
        pytest tests/test_a2a_rail_held_wait_close_postgres.py
"""

from __future__ import annotations

import os

import pytest

from tests.test_a2a_rail_held_wait_close import *  # noqa: F401,F403 - the tests
from tests.test_a2a_rail_held_wait_close import _apply, _db, _fence, _held, _wait_dials, gate_on  # noqa: F401 - fixtures, helpers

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

    async def write_while_the_other_waits(purchase_id, **kw):
        if not first_wrote.is_set():
            async with database.transaction():
                first_wrote.set()
                done = await real_write(purchase_id, **kw)
                for _ in range(200):  # until the other's UPDATE waits on this row's lock
                    async with asyncpg_connection() as other:
                        if await other.fetchval("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                                                "AND wait_event_type = 'Lock' AND query LIKE '%a2a_rail_purchases%'"):
                            waited.append(True)
                            break
                    await asyncio.sleep(0.02)
                return done
        return await real_write(purchase_id, **kw)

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


def asyncpg_connection():
    from contextlib import asynccontextmanager

    import asyncpg

    @asynccontextmanager
    async def opened():
        conn = await asyncpg.connect(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
        try:
            yield conn
        finally:
            await conn.close()
    return opened()

"""tests/test_duplicate_purchase_relay.py on Postgres (one source, dialect-aware), for the Postgres dialect gate.

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_dialect_check \\
        pytest tests/test_duplicate_purchase_relay_postgres.py
"""

from __future__ import annotations

import asyncio
import contextvars
import os

import pytest

import db.a2a_rail_ledger as ledger
from db.database import database
from services.payment_orchestration import a2a_rail_worker as worker
from tests import test_a2a_rail_checkout as ck
from tests.test_duplicate_purchase_relay import *  # noqa: F401,F403 - the tests
from tests.test_duplicate_purchase_relay import _db, _dials  # noqa: F401 - the autouse fixtures (`import *` skips `_` names)

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_DBNAME = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]

# Replaces the imported SQLite-arm mark: run only on a throwaway Postgres database.
pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME or m in DATABASE_URL for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)


async def _buyer_lock_is_free(row):
    """Asked on another connection, as another worker's process would be."""
    async def ask():
        async with database.transaction():
            got = await database.fetch_one("SELECT pg_try_advisory_xact_lock(CAST(hashtext(CAST(:key AS TEXT)) AS BIGINT)) AS free",
                                           {"key": f"a2a_buyer:{row['agent_id']}:{row['agent_user_ref_hash']}"})
            return got["free"]
    return await asyncio.create_task(ask(), context=contextvars.Context())


async def test_the_payment_write_is_recorded_while_the_buyers_lock_is_held(monkeypatch):
    """Recorded after the lock is given back, a second worker could read in between, see nothing going out, and send too."""
    pid = await ck._approving()
    row = await ck._row(pid)
    real, free = ledger.mark_pending_write, []

    async def mark(purchase_id, worker_id, action):
        marked = await real(purchase_id, worker_id, action)
        if action == worker.CHECKOUT_RELAY_PAID_ACTION:
            free.append(await _buyer_lock_is_free(row))
        return marked

    monkeypatch.setattr(ledger, "mark_pending_write", mark)
    assert await ck._step(ck._approved(ck.Rail()), pid) == "placing"
    assert free == [False]
    assert await _buyer_lock_is_free(row) is True  # and it is given back

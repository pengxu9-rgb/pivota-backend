"""The gated expiry sweep (services/payment_orchestration/a2a_expiry over `_EXPIRE_WITH_CONSENT_SQL`) when its read of the consents fails IN FLIGHT on
Postgres: a lock timeout, a statement timeout, a cancel, a lost connection. A real server error inside a transaction aborts it;
the sweep runs that statement in a savepoint, so the rows still end and the caller's transaction goes on.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from services.payment_orchestration import a2a_expiry
from tests.test_a2a_rail_card_consent import _consent, _db, _row, _waiting, gate_on, ledger  # noqa: F401
from tests.test_a2a_rail_worker import EMAIL, _ago, token_step_on  # noqa: F401

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_DBNAME = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]

pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME or m in DATABASE_URL for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)


class Locked:
    """Another connection that holds the consents table, so the gated statement waits on it."""

    async def __aenter__(self):
        import asyncpg
        self.conn = await asyncpg.connect(DATABASE_URL)
        self.side = await asyncpg.connect(DATABASE_URL)
        await self.conn.execute("BEGIN")
        await self.conn.execute("LOCK TABLE agent_purchase_consents IN ACCESS EXCLUSIVE MODE")
        return self

    async def __aexit__(self, *exc):
        await self.conn.execute("ROLLBACK")
        await self.conn.close()
        await self.side.close()

    async def waiting_pid(self):
        for _ in range(100):
            pid = await self.side.fetchval(
                "SELECT pid FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"
                " AND query LIKE '%agent_purchase_consents c%' AND pid <> pg_backend_pid()")
            if pid:
                return pid
            await asyncio.sleep(0.05)
        raise AssertionError("the gated statement never waited on the consents")


async def _overdue():
    pid = await _waiting()
    await _ago("buyer_action_expires_at", 5, purchase_id=pid)
    return pid


async def _ended(pid):
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["buyer_email"]) == ("expired", "buyer_action_expired", None)


@pytest.mark.parametrize("setting, error", [("lock_timeout", "LockNotAvailableError"), ("statement_timeout", "QueryCanceledError")])
async def test_a_timeout_inside_a_callers_transaction_ends_the_rows_and_the_transaction_goes_on(setting, error, caplog):
    import logging
    from db.database import database
    caplog.set_level(logging.WARNING)
    pid = await _overdue()
    async with Locked():
        async with database.transaction():
            await database.execute(f"SET LOCAL {setting} = '400ms'")
            await database.execute("UPDATE a2a_rail_purchases SET product_name = 'before' WHERE id = :i", {"i": pid})
            assert await asyncio.wait_for(a2a_expiry.expire_overdue_purchases(), 10) == 1
            await database.execute("UPDATE a2a_rail_purchases SET variant_title = 'after' WHERE id = :i", {"i": pid})
            # The caller's own setting is still what it set.
            assert await database.fetch_val(f"SHOW {setting}") == "400ms"
    await _ended(pid)
    row = await _row(pid)
    assert (row["product_name"], row["variant_title"]) == ("before", "after")  # committed, both sides of the fault
    assert f"expiry sweep without the consents error_type={error}" in caplog.text and EMAIL not in caplog.text


async def test_a_caller_that_rolls_back_after_the_fault_takes_the_sweep_with_it():
    from db.database import database
    pid = await _overdue()
    before = await _row(pid)
    async with Locked():
        with pytest.raises(RuntimeError):
            async with database.transaction():
                await database.execute("SET LOCAL lock_timeout = '400ms'")
                assert await a2a_expiry.expire_overdue_purchases() == 1
                raise RuntimeError("the caller")
    assert await _row(pid) == before


async def test_a_cancel_on_its_own_ends_the_rows():
    """As the worker's tick calls it: no transaction around it."""
    pid = await _overdue()
    async with Locked() as locked:
        sweep = asyncio.ensure_future(a2a_expiry.expire_overdue_purchases())
        assert await locked.side.fetchval("SELECT pg_cancel_backend($1)", await locked.waiting_pid())
        assert await asyncio.wait_for(sweep, 10) == 1
    await _ended(pid)


async def test_a_lost_connection_ends_the_rows_now_or_at_the_next_sweep():
    pid = await _overdue()
    async with Locked() as locked:
        sweep = asyncio.ensure_future(a2a_expiry.expire_overdue_purchases())
        assert await locked.side.fetchval("SELECT pg_terminate_backend($1)", await locked.waiting_pid())
        [first] = await asyncio.wait_for(asyncio.gather(sweep, return_exceptions=True), 10)
    second = await a2a_expiry.expire_overdue_purchases()
    assert (first == 1 and second == 0) or (isinstance(first, Exception) and second == 1), (first, second)
    row = await _row(pid)
    assert row["state"] == "expired" and row["buyer_email"] is None


async def test_a_lost_connection_inside_a_callers_transaction_is_the_callers_error_and_changes_nothing():
    from db.database import database
    pid = await _overdue()
    before = await _row(pid)

    async def caller():
        async with database.transaction():
            await a2a_expiry.expire_overdue_purchases()
    async with Locked() as locked:
        task = asyncio.ensure_future(caller())
        assert await locked.side.fetchval("SELECT pg_terminate_backend($1)", await locked.waiting_pid())
        [out] = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 10)
    assert isinstance(out, Exception)
    assert await _row(pid) == before
    assert await a2a_expiry.expire_overdue_purchases() == 1  # and the next sweep does it


async def test_the_gate_off_sweep_never_waits_on_the_consents(monkeypatch):
    from services.payment_orchestration import purchase_consent
    pid = await _overdue()
    monkeypatch.setenv(purchase_consent.GATE_ENV, "")
    async with Locked():
        assert await asyncio.wait_for(a2a_expiry.expire_overdue_purchases(), 5) == 1
    await _ended(pid)


async def test_a_worker_tick_whose_sweep_lost_its_connection_still_steps_its_purchases(monkeypatch):
    """What a fault in the sweep may cost a tick: the sweep, nothing after it."""
    from services.payment_orchestration import a2a_rail_worker as worker
    from tests.test_a2a_rail_worker import ADD_PAGE, Rail, _client, _methods
    pid, live = await _overdue(), await _waiting()
    await _consent(live)
    await _ago("next_poll_at", 1, purchase_id=live)
    rail = Rail().on("payment.method-view#submit", _methods()).on("payment.method-add#submit", ADD_PAGE)

    async def tick():
        return await worker.run_tick(_client(rail), "a2aw_tick")
    async with Locked() as locked:
        task = asyncio.ensure_future(tick())
        assert await locked.side.fetchval("SELECT pg_terminate_backend($1)", await locked.waiting_pid())
        await asyncio.sleep(0.2)
    counts = await asyncio.wait_for(task, 20)
    assert counts.get("binding_page_issued") == 1, counts
    if counts.get("expired") != 1:
        assert await a2a_expiry.expire_overdue_purchases() == 1
    assert (await _row(pid))["state"] == "expired"

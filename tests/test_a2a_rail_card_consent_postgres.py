"""The A2A card-consent wait on Postgres: the SAME tests as tests/test_a2a_rail_card_consent.py (one source, dialect-aware),
plus the two-connection orders of the nudge and the claim.

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_dialect_check \\
        pytest tests/test_a2a_rail_card_consent_postgres.py
"""

from __future__ import annotations

import asyncio
import os

import pytest

from tests.test_a2a_rail_card_consent import *  # noqa: F401,F403 - the tests
from tests.test_a2a_rail_card_consent import _consent, _db, _row, _waiting, gate_on, ledger  # noqa: F401 - fixtures and helpers
from tests.test_a2a_rail_worker import W, _ago  # noqa: F401

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_DBNAME = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]

pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME or m in DATABASE_URL for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)
CLAIM = "UPDATE a2a_rail_purchases SET claimed_by = $2, claimed_at = now() WHERE id = $1 AND claimed_by IS NULL RETURNING id"
NUDGE = (ledger._ACCEPT_CARD_CONSENT_SQL.replace("CAST(:until AS TIMESTAMPTZ)", "(clock_timestamp() + interval '600 seconds')")
         .replace(":id", "$1").replace(":agent_id", "$2"))


async def _two():
    import asyncpg
    return await asyncpg.connect(DATABASE_URL), await asyncpg.connect(DATABASE_URL)


@pytest.mark.parametrize("claim_first", [True, False])
async def test_the_nudge_and_the_claim_never_deadlock_or_disturb_the_holder(claim_first):
    pid = await _waiting()
    a, b = await _two()
    try:
        ta = a.transaction()
        await ta.start()
        if claim_first:
            assert await a.fetchrow(CLAIM, pid, W)
            other = asyncio.ensure_future(b.fetchrow(NUDGE, pid, "agent_w"))
        else:
            assert await a.fetchrow(NUDGE, pid, "agent_w")
            other = asyncio.ensure_future(b.fetchrow(CLAIM, pid, W))
        await asyncio.sleep(0.3)
        assert not other.done()  # it waits for the row lock, it does not fail
        await ta.commit()
        got = await asyncio.wait_for(other, 5)
        row = await b.fetchrow("SELECT claimed_by, last_error_code, pending_write FROM a2a_rail_purchases WHERE id = $1", pid)
        assert row["claimed_by"] == W and row["pending_write"] is None and row["last_error_code"] == ledger.CARD_CONSENT_REQUIRED
        # Either way the second waits for the row and then goes on: the acceptance never moves a held row's next poll.
        assert got is not None
        due = await b.fetchval("SELECT next_poll_at <= clock_timestamp() FROM a2a_rail_purchases WHERE id = $1", pid)
        assert due is (not claim_first)
    finally:
        await a.close()
        await b.close()


async def test_a_consent_committed_while_the_mark_runs_is_seen_by_the_next_poll_only():
    """The write-ahead sees the consents committed before its own statement: one still uncommitted elsewhere is none."""
    pid = await _waiting()
    await _ago("next_poll_at", 1, purchase_id=pid)
    assert [r["id"] for r in await ledger.claim_due_purchases(W, limit=50)] == [pid]
    a, b = await _two()
    args = dict(sends=1, epoch=0)
    try:
        ta = a.transaction()
        await ta.start()
        await a.execute(
            "INSERT INTO agent_purchase_consents (id, rail, rail_purchase_id, agent_id, step, approval_epoch, terms_version,"
            " privacy_version, terms_url, privacy_url, evidence, offer_issued_at) VALUES ($1,'a2a',$2,'agent_w','card_binding',"
            "0,'terms-t1','privacy-t1','https://t.example','https://p.example','link_holder_on_pivota_page',now())",
            "apc_" + "0" * 24, pid)
        assert await ledger.mark_binding_write_with_consent(pid, W, "payment.method-add#submit", **args) is None
        await ta.commit()
        assert await ledger.mark_binding_write_with_consent(pid, W, "payment.method-add#submit", **args) is not None
    finally:
        await a.close()
        await b.close()


async def test_every_new_statement_prepares():
    a, b = await _two()
    try:
        for name in ("_MARK_BINDING_WITH_CONSENT_SQL", "_STORE_BINDING_PAGE_SQL", "_ACCEPT_CARD_CONSENT_SQL", "_RELEASE_REFUSED_BINDING_SQL", "_EXPIRE_SQL", "_EXPIRE_WITH_CONSENT_SQL",
                     "_END_WITHOUT_APPROVAL_CONSENT_SQL", "_CLEAR_HELD_WAIT_CONTACT_SQL", "_HOLD_CARD_CONSENT_WAIT_SQL"):
            sql, n, seen = getattr(ledger, name), 0, {}
            import re

            def bind(m):
                seen.setdefault(m.group(1), f"${len(seen) + 1}")
                return seen[m.group(1)]
            await a.prepare(re.sub(r"(?<!:):([a-z_]+)", bind, sql))
    finally:
        await a.close()
        await b.close()


async def test_a_failed_acceptance_goes_back_alone_the_consent_stays():
    """A real Postgres error aborts its transaction: the acceptance runs in a savepoint, so the consent still commits."""
    from db.database import database
    import db.agent_purchase_consents as consents_db
    from routes import agent_internal_commerce_purchases as internal

    pid = await _waiting()
    before = await _row(pid)
    real = ledger.accept_card_consent

    async def _broken(*a, **k):
        await database.execute("UPDATE a2a_rail_purchases SET next_poll_at = now() WHERE id = :i", {"i": pid})
        await database.execute("SELECT no_such_column FROM a2a_rail_purchases")
    ledger.accept_card_consent = _broken
    try:
        async with database.transaction():
            record, created = await _consent(pid)
            await internal._accept_card_consent(pid, "agent_w", record)
    finally:
        ledger.accept_card_consent = real
    assert created
    rows = await database.fetch_all("SELECT id FROM agent_purchase_consents WHERE rail_purchase_id = :i", {"i": pid})
    assert len(rows) == 1 and await _row(pid) == before
    async with database.transaction():
        await internal._accept_card_consent(pid, "agent_w", record)
    assert (await _row(pid))["next_poll_at"] < before["next_poll_at"]
    assert consents_db


async def test_the_sweep_never_sees_the_consent_without_its_deadline():
    """The consent and the deadline in one transaction, against the sweep on another connection."""
    from db.database import database

    pid = await _waiting()
    await database.execute("UPDATE a2a_rail_purchases SET buyer_action_expires_at = now() + interval '300 milliseconds' WHERE id = :i",
                           {"i": pid})
    async with database.transaction():
        record, _ = await _consent(pid)
        await ledger.accept_card_consent(pid, "agent_w", record["accepted_at"])
        await asyncio.sleep(0.5)  # the old deadline passes; the sweep runs elsewhere meanwhile
        a, b = await _two()
        try:
            other = asyncio.ensure_future(a.fetch(
                "SELECT id FROM a2a_rail_purchases WHERE id = $1 AND buyer_action_expires_at < clock_timestamp() FOR UPDATE", pid))
            await asyncio.sleep(0.2)
            assert not other.done()
        except BaseException:
            other.cancel()
            raise
    try:
        assert await asyncio.wait_for(other, 5) == []  # re-read after the commit: no longer overdue
    finally:
        await a.close()
        await b.close()
    assert (await _row(pid))["state"] == "needs_payment_method"

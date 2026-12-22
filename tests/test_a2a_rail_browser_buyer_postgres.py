"""The remembered browser on Postgres: the SAME tests as tests/test_a2a_rail_browser_buyer.py (one source), plus two connections
at once: the worker's claim against the move, and two browsers for one purchase.
"""

from __future__ import annotations

import asyncio
import contextvars
import os

import pytest

from tests.test_a2a_rail_browser_buyer import *  # noqa: F401,F403 - the tests
from tests.test_a2a_rail_browser_buyer import (  # noqa: F401 - fixtures and helpers
    BROWSER, OTHER, _accept, _consents, _db, _row, _waiting, gate_on, ledger, memory_on, token_step_on,
)

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_DBNAME = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]

pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME or m in DATABASE_URL for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)
CLAIM = "UPDATE a2a_rail_purchases SET claimed_by = 'w-race', claimed_at = now() WHERE id = $1 AND claimed_by IS NULL RETURNING member_id"


async def test_a_claim_and_the_move_never_leave_a_worker_with_the_other_member():
    """The worker acts as the member it claimed the row with. Claim first: the move waits for it, then says busy. Move first:
    the claim reads the new member."""
    import asyncpg
    pid = await _waiting()
    own = (await _row(pid))["member_id"]
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        claim = conn.transaction()
        await claim.start()
        assert await conn.fetchval(CLAIM, pid) == own
        post = asyncio.create_task(_accept(pid), context=contextvars.Context())
        await asyncio.sleep(0.5)
        assert not post.done()
        await claim.commit()
        busy = await asyncio.wait_for(post, 10)
        assert (busy.status_code, busy.json()["error"]) == (409, "browser_busy")
        assert (await _row(pid))["member_id"] == own and await _consents(pid) == []
        await conn.execute("UPDATE a2a_rail_purchases SET claimed_by = NULL, claimed_at = NULL WHERE id = $1", pid)
        assert (await _accept(pid)).json()["browser"] == "linked"
        assert await conn.fetchval(CLAIM, pid) == (await _row(pid))["member_id"] != own
    finally:
        await conn.close()


async def test_two_browsers_at_once_end_as_one_and_the_consent_names_it():
    pid = await _waiting()
    tasks = [asyncio.create_task(_accept(pid, b), context=contextvars.Context()) for b in (BROWSER, OTHER) * 2]
    answers = await asyncio.wait_for(asyncio.gather(*tasks), 20)
    assert sorted(a.status_code for a in answers) == [200, 200, 200, 201]
    assert sorted(a.json()["browser"] for a in answers) == ["linked", "linked", "not_offered", "not_offered"]
    assert await _consents(pid) == [(await _row(pid))["member_id"]]

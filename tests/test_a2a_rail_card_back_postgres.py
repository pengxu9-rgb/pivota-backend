"""Back to the saved cards on Postgres: the SAME tests as tests/test_a2a_rail_card_back.py (one source, dialect-aware), and
the races only two connections can show.

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_dialect_check \\
        pytest tests/test_a2a_rail_card_back_postgres.py
"""

from __future__ import annotations

import asyncio
import contextvars
import os

import pytest

from db.database import database
import db.a2a_rail_ledger as ledger
from tests.test_a2a_rail_card_back import *  # noqa: F401,F403 - the tests
from tests.test_a2a_rail_card_back import (  # noqa: F401 - the autouse fixtures and helpers (`import *` skips `_` names)
    AGENT, BOUND, NEWEST, OWNER, SAVED, VISA, W, _ago, _back, _binding_new, _db, _offered, _row, _says, _set, page, picker_on,
    token_step_on,
)

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_DBNAME = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]

# Replaces the imported SQLite-arm mark: run only on a throwaway Postgres database.
pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME or m in DATABASE_URL for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)


async def _race(first, second):
    """`first` runs and keeps its transaction open; `second`, on its own connection, must WAIT for the row and then answer on
    what `first` committed. (`databases` keeps the connection in the context: a fresh one each, or they would share it.)"""
    done, commit = asyncio.Event(), asyncio.Event()

    async def holder():
        async with database.transaction():
            got = await first()
            done.set()
            await commit.wait()
        return got

    async def waiter():
        async with database.transaction():
            return await second()

    a = contextvars.Context().run(asyncio.create_task, holder())
    await asyncio.wait_for(done.wait(), 5)
    b = contextvars.Context().run(asyncio.create_task, waiter())
    await asyncio.sleep(0.3)
    waited = not b.done()
    commit.set()
    return await asyncio.wait_for(a, 5), await asyncio.wait_for(b, 5), waited


async def _claims():
    return [r for r in await ledger.claim_due_purchases(W, limit=50)]


def _together(*calls):
    """Each on a connection of its own (`databases` keeps it in the context)."""
    return asyncio.wait_for(asyncio.gather(*(
        contextvars.Context().run(asyncio.create_task, call()) for call in calls)), 20)


async def test_a_worker_that_takes_the_row_first_has_the_new_card():
    pid, _ = await _binding_new()
    await _ago("next_poll_at", 1, purchase_id=pid)
    read = await _row(pid)

    async def claim_and_confirm():
        [row] = await _claims()
        assert row["id"] == pid
        assert await ledger.confirm_new_card_as_holder(pid, W, method_id="pm_new") is not None
        return await ledger.transition_as_holder(pid, W, from_states=["needs_payment_method"], to_state="quoting")

    first, second, waited = await _race(claim_and_confirm, lambda: ledger.back_to_saved_cards(read))
    assert first is not None and second is None and waited
    row = await _row(pid)
    assert (row["state"], row["payment_method_id"]) == ("quoting", "pm_new") and row["card_confirmed_at"] is not None


async def test_a_claim_alone_makes_the_write_wait_and_then_refuse():
    pid, _ = await _binding_new()
    await _ago("next_poll_at", 1, purchase_id=pid)
    read = await _row(pid)
    first, second, waited = await _race(_claims, lambda: ledger.back_to_saved_cards(read))
    assert [r["id"] for r in first] == [pid] and second is None and waited
    row = await _row(pid)
    assert (row["state"], row["claimed_by"]) == ("needs_payment_method", W) and row["card_new_requested_at"] is not None


async def test_once_the_buyer_went_back_first_a_worker_takes_the_row_as_it_is_then():
    pid, _ = await _binding_new()
    await _ago("next_poll_at", 1, purchase_id=pid)
    first, second, waited = await _race(lambda: _back(pid), _claims)
    assert first is not None and waited
    # Waited for the row and read it again: a claimed row is the one without the request, never the card page's.
    assert [(r["state"], r["payment_method_id"], r["card_new_requested_at"]) for r in second] == [("quoting", "pm_newest", None)]
    assert await ledger.confirm_new_card_as_holder(pid, W, method_id="pm_new") is None


async def test_two_at_once_go_back_once():
    pid, _ = await _binding_new()
    read = await _row(pid)
    first, second, waited = await _race(lambda: ledger.back_to_saved_cards(read), lambda: ledger.back_to_saved_cards(read))
    assert first is not None and second is None and waited
    assert ledger.went_back((await _row(pid))["card_options"]) == 1


async def test_the_sweep_and_the_write_never_both_win():
    for sweep_first in (True, False):
        pid, _ = await _binding_new()
        read = await _row(pid)
        # Old enough for the sweep by its age, its page still open: only the row lock decides who is first.
        await _ago("created_at", ledger.MAX_LIFETIME_SECONDS_DEFAULT + 60, purchase_id=pid)
        pair = ledger.expire_overdue_purchases, lambda: ledger.back_to_saved_cards(read)
        first, second, _waited = await _race(*(pair if sweep_first else pair[::-1]))
        row = await _row(pid)
        if sweep_first:
            assert (first, second, row["state"]) == (1, None, "expired")
        else:
            assert first is not None and row["state"] in ("quoting", "expired")
            assert row["card_new_requested_at"] is None


async def test_two_tabs_at_once_are_both_told_yes_and_it_counts_once(page):  # noqa: F811
    pid, _ = await _binding_new()
    answers = await _together(*[lambda: page("POST", pid, SAVED)] * 4)
    assert [a.status_code for a in answers] == [200] * 4
    row = await _row(pid)
    assert row["state"] == "quoting" and ledger.went_back(row["card_options"]) == 1


async def test_one_tab_goes_back_while_another_asks_for_a_new_card_again(page):  # noqa: F811
    """Whoever is first, the purchase is in one of the two states, never between them."""
    for _ in range(5):
        pid, _ = await _binding_new()
        back, new = await _together(lambda: page("POST", pid, SAVED), lambda: page("POST", pid, {"new_card": True}))
        assert back.status_code == 200 and (new.status_code, new.json().get("error")) in ((200, None), (409, "card_choice_closed"))
        row = await _row(pid)
        assert (row["state"], row["card_new_requested_at"], row["payment_method_id"]) == ("quoting", None, "pm_newest")


async def test_a_row_somebody_locks_for_long_is_busy_not_an_error(page):  # noqa: F811
    import asyncpg
    pid, _ = await _binding_new()
    before = await _row(pid)
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        held = conn.transaction()
        await held.start()
        await conn.execute("SELECT 1 FROM a2a_rail_purchases WHERE id = $1 FOR UPDATE", pid)
        busy = await asyncio.wait_for(page("POST", pid, SAVED), 15)
        assert (busy.status_code, busy.json()["error"]) == (409, "purchase_busy")
        await held.rollback()
    finally:
        await conn.close()
    assert await _row(pid) == before
    assert (await page("POST", pid, SAVED)).status_code == 200

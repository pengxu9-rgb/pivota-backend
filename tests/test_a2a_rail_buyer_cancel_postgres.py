"""The A2A buyer-cancel tests on Postgres: the SAME tests as tests/test_a2a_rail_buyer_cancel.py (one source,
dialect-aware), and the races only two connections can show.

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_dialect_check \\
        pytest tests/test_a2a_rail_buyer_cancel_postgres.py
"""

from __future__ import annotations

import asyncio
import contextvars
import os

import pytest

from db.database import database
import db.a2a_rail_ledger as ledger
from services.payment_orchestration import a2a_rail_worker as worker
from tests.test_a2a_rail_buyer_cancel import *  # noqa: F401,F403 - the tests
from tests.test_a2a_rail_buyer_cancel import (  # noqa: F401 - the autouse fixtures and helpers (`import *` skips `_` names)
    AGENT, OWNER, W, _ago, _approving, _cancel, _claimed, _db, _dials, _limits, _locked, _open, _row, _set,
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
CARDS = [{"id": "pm_visa", "network": "visa", "last4": "4242", "added_at": "2026-11-20T00:00:00Z"}]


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


def _mark(pid, action):
    return lambda: ledger.mark_pending_write(pid, W, action)


@pytest.mark.parametrize("action", ["payment.visa-action-required#paid", *sorted(worker._CHECKOUT_WRITES)])
@pytest.mark.parametrize("cancel_first", [True, False])
async def test_a_cancel_and_a_payment_write_never_both_win(action, cancel_first):
    pid = await _approving()
    await _claimed(pid)
    pair = (lambda: _cancel(pid)), _mark(pid, action)
    first, second, waited = await _race(*(pair if cancel_first else pair[::-1]))
    assert first is not None and second is None and waited
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["pending_write"]) == (
        ("expired", "buyer_cancelled", None) if cancel_first else ("awaiting_authorization", row["last_error_code"], action))


@pytest.mark.parametrize("cancel_first", [True, False])
async def test_a_cancel_and_the_move_to_paying_never_both_win(cancel_first):
    pid = await _approving()
    await _claimed(pid)

    async def pay():
        return await ledger.transition_as_holder(pid, W, from_states=["awaiting_authorization"], to_state="paying")

    pair = (lambda: _cancel(pid)), pay
    first, second, waited = await _race(*(pair if cancel_first else pair[::-1]))
    assert first is not None and second is None and waited
    assert (await _row(pid))["state"] == ("expired" if cancel_first else "paying")


async def test_a_claim_under_way_does_not_stop_the_cancel_and_then_sends_nothing():
    pid = await _approving()
    await _ago("next_poll_at", 1, pid)

    async def claim():
        return [r["id"] for r in await ledger.claim_due_purchases(W, limit=50)]

    first, second, waited = await _race(claim, lambda: _cancel(pid))
    assert first == [pid] and second is not None and waited
    assert (await _row(pid))["claimed_by"] is None
    assert await ledger.mark_pending_write(pid, W, "checkout.confirm#confirm") is None


async def test_a_claim_skips_a_purchase_being_cancelled():
    pid = await _approving()
    await _ago("next_poll_at", 1, pid)

    async def claim():
        return [r["id"] for r in await ledger.claim_due_purchases(W, limit=50)]

    first, second, _waited = await _race(lambda: _cancel(pid), claim)
    assert first is not None and second == []


@pytest.mark.parametrize("cancel_first", [True, False])
async def test_a_cancel_and_a_card_confirmation_end_cancelled_in_either_order(cancel_first):
    pid = await _locked()
    options = ledger.card_options_text(CARDS)
    await ledger.release_claim(pid, W)
    await _set(pid, card_options=options, last_error_code="card_choice_required")
    await database.execute("UPDATE a2a_rail_purchases SET buyer_action_expires_at = now() + interval '600 seconds' "
                           "WHERE id = :i", {"i": pid})

    async def confirm():
        return await ledger.confirm_card_choice(pid, AGENT, OWNER, method_id="pm_visa", options_text=options)

    pair = (lambda: _cancel(pid)), confirm
    first, second, waited = await _race(*(pair if cancel_first else pair[::-1]))
    # Confirming a card pays nothing: a cancel after it still ends the purchase; one before it leaves nothing to confirm.
    assert first is not None and waited and (second is None) is cancel_first
    row = await _row(pid)
    assert (row["state"], row["last_error_code"]) == ("expired", "buyer_cancelled")


async def test_two_cancels_at_once_end_it_once():
    pid = await _approving()
    first, second, waited = await _race(lambda: _cancel(pid), lambda: _cancel(pid))
    assert first is not None and second is None and waited

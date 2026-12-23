"""The buyer's cancel on the A2A rail: db/a2a_rail_ledger.cancel_by_buyer and the rule in
services/payment_orchestration/a2a_buyer_cancel, on SQLite, with the REAL worker and A2A client against a fake rail.

Pinned: only a purchase nothing was paid on can be ended, and once it is ended the worker sends nothing more, also when it
already held the row. tests/test_a2a_rail_buyer_cancel_postgres.py runs these on Postgres, with two-connection races.
"""

from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
import db.a2a_rail_ledger as ledger  # noqa: E402
from services.payment_orchestration import a2a_buyer_cancel, a2a_rail_worker as worker  # noqa: E402

# The checkout tests' fake rail, fixtures (autouse: the dials and clean tables) and helpers.
from tests.test_a2a_rail_checkout import (  # noqa: E402,F401
    VISA, W, Rail, _ago, _approved, _approving, _client, _db, _dials, _locked, _methods, _open, _placing, _row, _visa_page,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")

AGENT, OWNER = "agent_w", "h" * 64
PRE_PAYING = ("opened", "needs_payment_method", "quoting", "awaiting_authorization")


async def _set(pid, **columns):
    sets = ", ".join(f"{c} = :{c}" for c in columns)
    await database.execute(f"UPDATE a2a_rail_purchases SET {sets} WHERE id = :pid", {**columns, "pid": pid})


async def _cancel(pid, agent=AGENT, owner=OWNER):
    return await ledger.cancel_by_buyer(pid, agent, owner)


async def _claimed(pid):
    await _ago("next_poll_at", 1, pid)
    [row] = [r for r in await ledger.claim_due_purchases(W, limit=50) if r["id"] == pid]
    return row


def test_the_states_it_ends_are_every_state_before_paying():
    assert set(ledger.CANCEL_SOURCE_STATES) == set(PRE_PAYING) == (
        ledger.PURCHASE_STATES - ledger.TERMINAL_STATES - {"paying"})
    assert all("expired" in ledger.ALLOWED_TRANSITIONS[s] for s in ledger.CANCEL_SOURCE_STATES)


@pytest.mark.parametrize("state", PRE_PAYING)
async def test_it_ends_a_purchase_nothing_was_paid_on_and_erases_the_contact(state):
    pid = await _open()
    await _set(pid, state=state, payment_token_id="ptk_1", buyer_action_kind="approval",
               buyer_action_url="https://rail-dev.test/approve?t=x", claimed_by="w9")
    assert a2a_buyer_cancel.refusal(await _row(pid)) is None and a2a_buyer_cancel.offered(await _row(pid))
    ended = await _cancel(pid)
    row = await _row(pid)
    assert ended["id"] == pid and (row["state"], row["last_error_code"]) == ("expired", "buyer_cancelled")
    for gone in ("buyer_email", "shipping_address", "buyer_action_kind", "buyer_action_url", "buyer_action_expires_at",
                 "claimed_by", "claimed_at", "pending_write"):
        assert row[gone] is None, gone
    assert row["terminal_at"] is not None and row["payment_token_id"] == "ptk_1"  # the token stays recorded
    assert a2a_buyer_cancel.cancelled(row) and not a2a_buyer_cancel.offered(row)
    assert await _cancel(pid) is None  # ended once


@pytest.mark.parametrize("state", ["paying", "completed", "failed", "refused", "expired"])
async def test_a_payment_in_progress_or_an_ended_purchase_is_never_cancelled(state):
    pid = await _open()
    await _set(pid, state=state)
    before = await _row(pid)
    assert a2a_buyer_cancel.refusal(before) == a2a_buyer_cancel.TOO_LATE and not a2a_buyer_cancel.offered(before)
    assert not a2a_buyer_cancel.cancelled(before)
    assert await _cancel(pid) is None and await _row(pid) == before


@pytest.mark.parametrize("state", PRE_PAYING)
@pytest.mark.parametrize("write", sorted(worker._PAYMENT_WRITES | {"payment.token-setup#submit", "payment.method-add#submit"}))
async def test_a_write_out_to_the_rail_is_never_cancelled_and_reads_busy(state, write):
    pid = await _open()
    await _set(pid, state=state, pending_write=write)
    before = await _row(pid)
    assert a2a_buyer_cancel.refusal(before) == a2a_buyer_cancel.BUSY
    assert a2a_buyer_cancel.offered(before)  # the link does not blink while a write is out
    assert await _cancel(pid) is None and await _row(pid) == before


@pytest.mark.parametrize("columns", [
    {"last_error_code": "money_result_seen"}, {"last_error_code": "poll_failed:money_result_seen"},
    {"order_id": "vic:ord_1"},
])
async def test_a_held_result_or_an_order_at_the_rail_is_refused_by_the_statement_and_by_the_rule(columns):
    pid = await _open()
    await _set(pid, state="awaiting_authorization", **columns)
    before = await _row(pid)
    assert a2a_buyer_cancel.refusal(before) == a2a_buyer_cancel.TOO_LATE and not a2a_buyer_cancel.offered(before)
    assert await _cancel(pid) is None and await _row(pid) == before


@pytest.mark.parametrize("write", sorted(worker._VIC_WRITES))
def test_a_vic_order_going_out_is_not_offered(write):
    row = {"state": "awaiting_authorization", "pending_write": write}
    assert a2a_buyer_cancel.refusal(row) == a2a_buyer_cancel.TOO_LATE


@pytest.mark.parametrize("code", sorted(worker._HELD_SEGMENTS))
def test_a_purchase_a_person_must_look_at_is_not_offered(code):
    row = {"state": "quoting", "last_error_code": code}
    assert worker.held_for_a_person(row) and a2a_buyer_cancel.refusal(row) == a2a_buyer_cancel.TOO_LATE


def test_a_limit_purchase_may_be_ended_until_its_checkout_goes_out():
    limit = {"payment_mode": "limit"}
    assert ledger.limit_mode(limit)
    assert a2a_buyer_cancel.refusal({"state": "quoting", **limit}) is None
    assert a2a_buyer_cancel.refusal(
        {"state": "quoting", "pending_write": worker.LIMIT_DRAW_ACTION, **limit}) == a2a_buyer_cancel.BUSY
    assert a2a_buyer_cancel.refusal({"state": "awaiting_authorization", **limit}) == a2a_buyer_cancel.TOO_LATE


@pytest.fixture
async def _limits():
    """Migration 328's column on this test's table, as it is once limits are on."""
    if not await ledger._has_payment_mode_column():
        await database.execute("ALTER TABLE a2a_rail_purchases ADD COLUMN payment_mode VARCHAR(16)")
        yield
        await database.execute("ALTER TABLE a2a_rail_purchases DROP COLUMN payment_mode")
    else:
        yield


@pytest.mark.parametrize("state, mode, ends", [
    ("quoting", "limit", True), ("awaiting_authorization", "limit", False), ("awaiting_authorization", None, True)])
async def test_the_statement_itself_never_ends_a_limit_purchase_whose_checkout_is_going_out(_limits, state, mode, ends):
    pid = await _open()
    await _set(pid, state=state, payment_mode=mode, claimed_by="w9")
    before = await _row(pid)
    assert (a2a_buyer_cancel.refusal(before) is None) is ends  # the rule says the same
    ended = await _cancel(pid)
    if ends:
        assert ended["state"] == "expired" and (await _row(pid))["last_error_code"] == "buyer_cancelled"
    else:
        assert ended is None and await _row(pid) == before


async def test_only_its_own_buyer_can_end_it():
    pid = await _open()
    for agent, owner in (("agent_other", OWNER), (AGENT, "o" * 64), ("", OWNER), (AGENT, "")):
        assert await _cancel(pid, agent, owner) is None
    assert await _cancel("not-an-id") is None
    assert (await _row(pid))["state"] == "opened"


# ── against the worker ───────────────────────────────────────────────────────────────────────


async def test_cancelled_while_the_worker_holds_an_approved_purchase_nothing_is_paid():
    """The worker claimed the row to look at the approval; the buyer cancelled first. The rail would answer with an approved
    token and take the order: none of it is sent."""
    pid = await _approving()
    held = await _claimed(pid)
    assert await _cancel(pid) is not None
    rail = _approved(Rail())
    outcome = await worker.step(_client(rail), held, W)
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["pending_write"]) == ("expired", "buyer_cancelled", None), outcome
    sent = rail.actions()
    assert not [a for a in sent if a.startswith("checkout.") or a == "payment.visa-action-required#paid"], sent


async def test_cancelled_while_the_worker_holds_a_locked_purchase_no_token_is_asked_for():
    pid = await _locked()
    held = await _claimed(pid)
    assert await _cancel(pid) is not None
    rail = Rail().on("payment.method-view#submit", _methods(VISA)).on("payment.token-setup#submit", _visa_page())
    await worker.step(_client(rail), held, W)
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["payment_token_id"]) == ("expired", "buyer_cancelled", None)
    assert "payment.token-setup#submit" not in rail.actions()


async def test_every_write_the_worker_records_first_wins_over_the_cancel():
    pid = await _approving()
    await _claimed(pid)
    assert await ledger.mark_pending_write(pid, W, "payment.visa-action-required#paid") is not None
    assert await _cancel(pid) is None
    assert (await _row(pid))["state"] == "awaiting_authorization"


async def test_a_real_placed_purchase_is_never_cancelled():
    pid = await _placing()
    assert (await _row(pid))["state"] == "paying"
    assert await _cancel(pid) is None and a2a_buyer_cancel.refusal(await _row(pid)) == a2a_buyer_cancel.TOO_LATE


async def test_a_cancelled_purchase_is_never_picked_up_again():
    pid = await _approving()
    assert await _cancel(pid) is not None
    await _ago("next_poll_at", 1, pid)
    assert pid not in [r["id"] for r in await ledger.claim_due_purchases(W, limit=50)]

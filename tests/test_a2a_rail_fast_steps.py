"""The A2A worker's steps with A2A_RAIL_FAST_STEPS_ENABLED on (services/payment_orchestration/a2a_rail_pace), through the
REAL client against the fake provider of tests/test_a2a_rail_checkout.py. With the switch off nothing changes: that is
what every other file of this worker pins, unchanged.

Pinned: how soon each purchase is looked at again; the early `paid`, whose "no" decides nothing; a 429 on any request
slows every purchase down; one store read and one cart reservation for the quick polls of the same seconds, a fresh read
before every confirm; a cut that came before anything but the token step went out is no question for a person."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
from services.payment_orchestration import a2a_purchase_view as view  # noqa: E402
from services.payment_orchestration import a2a_rail, a2a_rail_pace as pace, a2a_rail_worker as worker  # noqa: E402
from tests import test_a2a_rail_checkout as base  # noqa: E402
from tests import test_a2a_mc_agentpay as mc  # noqa: E402
from tests import test_a2a_rail_worker as cards  # noqa: E402
from tests.test_a2a_rail_checkout import _db, _dials  # noqa: E402,F401 - the autouse fixtures

# The SQLite arm; tests/test_a2a_rail_fast_steps_postgres.py runs these same tests on Postgres.
pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")

VIEW, ADD, BOUND = "payment.method-view#submit", "payment.method-add#submit", "payment.method-add-required-card#bound"
PAID, POLL = "payment.visa-action-required#paid", "payment.await#poll"
SETUP, CONFIRM = "checkout.setup#submit", "checkout.confirm#confirm"


#: (when, seconds from then) for every time the worker worked out: what it chose, however slow the machine is.
_chosen = []


def _later(seconds, _real=worker._later):
    _chosen.append((_real(seconds), seconds))
    return _chosen[-1][0]


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.setenv(pace.FAST_STEPS_ENV, "1")
    monkeypatch.setattr(worker, "_later", _later)
    pace._reset_for_tests()
    _chosen.clear()
    yield
    pace._reset_for_tests()


@pytest.fixture
def off(on, monkeypatch):
    monkeypatch.delenv(pace.FAST_STEPS_ENV)


async def _wait(pid):
    """How many seconds the worker gave the purchase until it is looked at again."""
    at = (await base._row(pid))["next_poll_at"]
    at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    when, seconds = min(_chosen, key=lambda one: abs((one[0] - at).total_seconds()))
    assert abs((when - at).total_seconds()) < 1.1, "not a time the worker worked out"
    return seconds


async def _due_in(pid, seconds):
    assert await _wait(pid) == seconds


async def _entered(pid, seconds):
    await base._ago("state_entered_at", seconds, pid)


async def _code(pid):
    return (await base._row(pid))["last_error_code"]


# ── the card page ────────────────────────────────────────────────────────────────────────────


async def _binding():
    pid = await base._open()
    rail = cards.Rail().on(VIEW, cards._methods()).on(ADD, cards.ADD_PAGE)
    assert await base._step(rail, pid) == "binding_page_issued"
    return pid


async def test_a_card_page_is_looked_at_after_ten_seconds_then_every_five():
    pid = await _binding()
    await _due_in(pid, 10)
    pending = cards._methods({**cards.ACTIVE, "id": "pm_new", "status": "PENDING"})
    for elapsed, sent, due in ((12, 0, 5), (150, 1, 5), (200, 2, 10), (560, 3, 10), (700, 3, worker.POLL_BINDING)):
        await _entered(pid, elapsed)
        await database.execute("UPDATE a2a_rail_purchases SET last_error_code = :c WHERE id = :i",
                               {"c": f"bound_sent:{sent}", "i": pid})
        rail = cards.Rail().on(VIEW, pending)
        assert await base._step(rail, pid) == "waiting_on_buyer" and rail.actions() == [VIEW]
        await _due_in(pid, due)


async def test_bound_keeps_its_own_schedule():
    """Only the reads are quicker: `bound`, a write, goes out no sooner and no more often than it did."""
    pid = await _binding()
    pending = cards._methods({**cards.ACTIVE, "id": "pm_new", "status": "PENDING"})
    still = cards._task(("payment.method-add-await-card", {"status": "PENDING"}))
    sent = []
    for elapsed in (10, 30, 45, 61, 65, 150, 165, 181, 200, 400, 421):
        await _entered(pid, elapsed)
        rail = cards.Rail().on(VIEW, pending).on(BOUND, still)
        assert await base._step(rail, pid) == "waiting_on_buyer"
        if BOUND in rail.actions():
            sent.append(elapsed)
    assert sent == [61, 181, 421]


async def test_the_steps_the_worker_takes_itself_follow_at_once():
    pid = await base._open()
    assert await base._step(cards.Rail().on(VIEW, cards._methods(cards.ACTIVE)), pid) == "method_ready"
    await _due_in(pid, 0)


# ── the approval page ────────────────────────────────────────────────────────────────────────


async def _asked():
    """A purchase whose approval page just went out."""
    pid = await base._locked()
    rail = base.Rail().on(VIEW, base._methods(base.VISA)).on("payment.token-setup#submit", base._visa_page())
    assert await base._step(rail, pid) == "approval_page_issued"
    return pid


async def test_the_first_look_at_the_approval_page_asks_and_the_answer_is_polled_every_five_seconds():
    pid = await _asked()
    await _due_in(pid, 10)
    await _entered(pid, 10)
    rail = base.Rail().on(PAID, base._await())
    assert await base._step(rail, pid) == "waiting_on_buyer" and rail.actions() == [PAID]
    assert await _code(pid) == "paid_sent:1:await"
    await _due_in(pid, 5)
    for elapsed, due in ((15, 5), (150, 5), (200, 10), (650, worker.POLL_APPROVAL)):
        await _entered(pid, elapsed)
        rail = base.Rail().on(POLL, base._await())
        assert await base._step(rail, pid) == "waiting_on_buyer" and rail.actions() == [POLL]
        await _due_in(pid, due)
    # The buyer used the passkey: the poll after it sees the token, and the same step submits the order.
    rail = base.Rail().on(POLL, base._token_result()).on(SETUP, base.CONFIRM_CARD).on(CONFIRM, base._checkout_await())
    assert await base._step(rail, pid) == "placing" and rail.actions() == [POLL, SETUP, CONFIRM]


async def test_a_look_that_comes_too_soon_sends_nothing():
    pid = await _asked()
    await _entered(pid, 1)
    rail = base.Rail()
    assert await base._step(rail, pid) == "waiting_on_buyer" and rail.sent == []
    await _due_in(pid, 5)
    assert await _code(pid) == "paid_sent:0:visa"


NO = {
    "failed": base._token_result(status="FAILED", network_token=False),
    "unrecognised": base._task(base._card("payment.something-new", {"status": "?"})),
    "refused": httpx.Response(400),
}


@pytest.mark.parametrize("answer", sorted(NO))
async def test_the_early_paids_no_decides_nothing_and_the_next_one_does(answer):
    pid = await _asked()
    await _entered(pid, 10)
    assert await base._step(base.Rail().on(PAID, NO[answer]), pid) == "waiting_on_buyer"
    row = await base._row(pid)
    assert (row["state"], row["pending_write"], row["last_error_code"]) == (
        "awaiting_authorization", None, "paid_sent:1:visa:not_yet")
    # Nothing is sent until the time the worker always sent its first.
    await _entered(pid, 15)
    rail = base.Rail()
    assert await base._step(rail, pid) == "waiting_on_buyer" and rail.sent == []
    await _entered(pid, 31)
    assert await base._step(base.Rail().on(PAID, NO[answer]), pid) == "failed"
    assert (await base._row(pid))["state"] == "failed"


async def test_a_poll_the_early_paid_led_to_decides_nothing_either_until_the_worker_always_asked():
    """`paid` at 10 s is answered with the page to poll. That page was never asked before 30 s either."""
    pid = await _asked()
    await _entered(pid, 10)
    assert await base._step(base.Rail().on(PAID, base._await()), pid) == "waiting_on_buyer"
    for _ in range(2):
        await _entered(pid, 15)
        rail = base.Rail().on(POLL, NO["failed"])
        assert await base._step(rail, pid) == "waiting_on_buyer" and rail.actions() == [POLL]
        row = await base._row(pid)
        assert (row["state"], row["pending_write"], row["last_error_code"]) == (
            "awaiting_authorization", None, "paid_sent:1:await:not_yet")
        await _due_in(pid, 5)
    await _entered(pid, 31)
    assert await base._step(base.Rail().on(POLL, NO["failed"]), pid) == "failed"
    assert (await base._row(pid))["last_error_code"] == "token_failed"


async def test_off_a_no_to_a_poll_decides_at_any_time(monkeypatch):
    """The switch went off right after the early ask."""
    pid = await _asked()
    await _entered(pid, 10)
    await base._step(base.Rail().on(PAID, base._await()), pid)
    monkeypatch.delenv(pace.FAST_STEPS_ENV)
    await _entered(pid, 15)
    assert await base._step(base.Rail().on(POLL, NO["failed"]), pid) == "failed"


async def test_without_the_early_paid_the_first_one_goes_out_when_it_always_did_and_the_rest_stays_quick(monkeypatch):
    monkeypatch.setenv(pace.EARLY_PAID_ENV, "0")
    pid = await _asked()
    await _entered(pid, 10)
    rail = base.Rail()
    assert await base._step(rail, pid) == "waiting_on_buyer" and rail.sent == []
    await _due_in(pid, 5)
    await _entered(pid, 31)
    assert await base._step(base.Rail().on(PAID, base._await()), pid) == "waiting_on_buyer"
    await _due_in(pid, 5)
    assert await base._step(base.Rail().on(POLL, NO["failed"]), pid) == "failed"


async def test_without_the_early_paid_a_no_to_the_first_one_decides(monkeypatch):
    monkeypatch.setenv(pace.EARLY_PAID_ENV, "0")
    pid = await _asked()
    await _entered(pid, 31)
    assert await base._step(base.Rail().on(PAID, NO["failed"]), pid) == "failed"


async def test_the_early_paid_that_finds_the_buyer_done_goes_on_like_any_other():
    pid = await _asked()
    await _entered(pid, 9)
    rail = base._approved(base.Rail())
    assert await base._step(rail, pid) == "placing" and rail.actions() == [PAID, SETUP, CONFIRM]


async def test_the_early_paids_money_result_is_held_as_ever():
    pid = await _asked()
    await _entered(pid, 9)
    money = base._task(base._card("payment.pay-result", {"status": "success", "chargeNo": "c1"}))
    assert await base._step(base.Rail().on(PAID, money), pid) == "money_result_seen"
    row = await base._row(pid)
    assert row["pending_write"] == worker.CHECKOUT_RELAY_PAID_ACTION


# ── a Mastercard's approval page ─────────────────────────────────────────────────────────────

MC_NO = {
    "failed": mc.waiting("FAILED"),
    "unrecognised": NO["unrecognised"],
    "refused": NO["refused"],
    "its card cannot be charged": base._task(base._card("error", {"code": "PAYMENT_ERROR", "upstream_code": "INVALID_PAYMENT_METHOD"})),
    "its credential is refused": base._task(mc.DTVC_TEXT),
    "failed, a result that names no token": base._task(base._card("payment.token-result", {"status": "FAILED"})),
    "pending, a result that names no token": base._task(base._card("payment.token-result", {"status": "PENDING"})),
}


@pytest.fixture
def mc_early(monkeypatch):
    monkeypatch.setenv(pace.MC_EARLY_PAID_ENV, "8")


async def _mc_asked(monkeypatch, elapsed=10):
    """A purchase whose Mastercard approval page went out this long ago."""
    pid = await mc.approval(monkeypatch)
    assert await _code(pid) == "paid_sent:0:mastercard"
    await _entered(pid, elapsed)
    return pid


async def _no_yet(pid, code):
    row = await base._row(pid)
    assert (row["state"], row["pending_write"], row["last_error_code"]) == ("awaiting_authorization", None, code)


async def test_a_mastercard_is_first_asked_at_thirty_seconds_without_its_setting(monkeypatch):
    pid = await _mc_asked(monkeypatch, 25)
    rail = base.Rail()
    assert await base._step(rail, pid) == "waiting_on_buyer" and rail.sent == []
    await _entered(pid, 31)
    rail = base.Rail().on(mc.PAID, mc.waiting("PENDING"))
    assert await base._step(rail, pid) == "waiting_on_buyer" and rail.actions() == [mc.PAID]


async def test_asked_early_a_mastercard_is_polled_every_five_seconds_and_submitted_once_approved(monkeypatch, mc_early):
    pid = await _mc_asked(monkeypatch, 9)
    rail = base.Rail().on(mc.PAID, mc.waiting("PENDING"))
    assert await base._step(rail, pid) == "waiting_on_buyer" and rail.actions() == [mc.PAID]
    await _no_yet(pid, "paid_sent:1:mc_await")
    await _due_in(pid, 5)
    await _entered(pid, 14)
    rail = base.Rail().on(POLL, mc.waiting("PENDING"))
    assert await base._step(rail, pid) == "waiting_on_buyer" and rail.actions() == [POLL]
    await _entered(pid, 19)
    rail = base.Rail().on(POLL, mc.token()).on(SETUP, base.CONFIRM_CARD).on(CONFIRM, base._checkout_await())
    assert await base._step(rail, pid) == "placing" and rail.actions() == [POLL, SETUP, CONFIRM]


async def test_a_mastercard_approved_before_the_early_ask_goes_on_at_once(monkeypatch, mc_early):
    pid = await _mc_asked(monkeypatch, 9)
    rail = base.Rail().on(mc.PAID, mc.token()).on(SETUP, base.CONFIRM_CARD).on(CONFIRM, base._checkout_await())
    assert await base._step(rail, pid) == "placing" and rail.actions() == [mc.PAID, SETUP, CONFIRM]


@pytest.mark.parametrize("answer", sorted(MC_NO))
async def test_no_answer_to_the_early_ask_ends_a_mastercard_purchase_and_the_next_one_decides(monkeypatch, mc_early, answer):
    pid = await _mc_asked(monkeypatch)
    assert await base._step(base.Rail().on(mc.PAID, MC_NO[answer]), pid) == "waiting_on_buyer"
    await _no_yet(pid, "paid_sent:1:mastercard:not_yet")
    await _entered(pid, 20)
    rail = base.Rail()
    assert await base._step(rail, pid) == "waiting_on_buyer" and rail.sent == []
    await _entered(pid, 31)
    rail = base.Rail().on(mc.PAID, MC_NO[answer])
    assert await base._step(rail, pid) == "failed" and rail.actions() == [mc.PAID]


@pytest.mark.parametrize("answer", sorted(set(MC_NO) - {"unrecognised", "refused"}))
async def test_nor_does_a_poll_the_early_ask_led_to(monkeypatch, mc_early, answer):
    pid = await _mc_asked(monkeypatch)
    assert await base._step(base.Rail().on(mc.PAID, mc.waiting("PENDING")), pid) == "waiting_on_buyer"
    await _entered(pid, 15)
    rail = base.Rail().on(POLL, MC_NO[answer])
    assert await base._step(rail, pid) == "waiting_on_buyer" and rail.actions() == [POLL]
    await _no_yet(pid, "paid_sent:1:mc_await:not_yet")
    # The buyer was not done, that is all: the next poll has the token.
    await _entered(pid, 20)
    rail = base.Rail().on(POLL, mc.token()).on(SETUP, base.CONFIRM_CARD).on(CONFIRM, base._checkout_await())
    assert await base._step(rail, pid) == "placing" and rail.actions() == [POLL, SETUP, CONFIRM]


async def test_active_without_its_token_is_fetched_no_sooner_than_it_always_was(monkeypatch, mc_early):
    """The one fetch after a status-only ACTIVE was never measured, and a no to it ends the purchase."""
    pid = await _mc_asked(monkeypatch)
    await base._step(base.Rail().on(mc.PAID, mc.waiting("PENDING")), pid)
    await _entered(pid, 15)
    rail = base.Rail().on(POLL, mc.waiting("ACTIVE"))
    assert await base._step(rail, pid) == "waiting_on_buyer" and rail.actions() == [POLL]
    await _entered(pid, 31)
    rail = base.Rail().on(POLL, mc.waiting("ACTIVE")).on(mc.PAID, mc.token()).on(SETUP, base.CONFIRM_CARD).on(
        CONFIRM, base._checkout_await())
    assert await base._step(rail, pid) == "placing" and rail.actions() == [POLL, mc.PAID, SETUP, CONFIRM]


async def test_a_token_of_another_purchase_ends_it_at_any_time(monkeypatch, mc_early):
    pid = await _mc_asked(monkeypatch)
    other = base._task(base._card("payment.token-result", {"status": "FAILED", "paymentTokenId": "ptk_other"}))
    assert await base._step(base.Rail().on(mc.PAID, other), pid) == "failed"
    assert await _code(pid) == "token_mismatch"


async def test_an_early_ask_turned_away_for_too_many_requests_is_not_counted(monkeypatch, mc_early):
    pid = await _mc_asked(monkeypatch)
    assert await base._step(base.Rail().on(mc.PAID, httpx.Response(429)), pid) == "rail_refused"
    row = await base._row(pid)
    assert (row["state"], row["pending_write"]) == ("awaiting_authorization", None)
    assert row["last_error_code"].startswith("paid_sent:0:mastercard")


async def test_an_early_ask_whose_answer_was_lost_is_polled_never_sent_again(monkeypatch, mc_early):
    pid = await _mc_asked(monkeypatch)
    assert await base._step(base.Rail().on(mc.PAID, httpx.Response(504)), pid) == "waiting_on_buyer"
    await _no_yet(pid, "paid_sent:1:mc_await:paid_unseen")
    await _entered(pid, 15)
    rail = base.Rail().on(POLL, mc.token()).on(SETUP, base.CONFIRM_CARD).on(CONFIRM, base._checkout_await())
    assert await base._step(rail, pid) == "placing" and rail.actions() == [POLL, SETUP, CONFIRM]


async def test_from_thirty_seconds_on_a_mastercard_refusal_to_a_poll_decides(monkeypatch, mc_early):
    pid = await _mc_asked(monkeypatch)
    await base._step(base.Rail().on(mc.PAID, mc.waiting("PENDING")), pid)
    await _entered(pid, 31)
    assert await base._step(base.Rail().on(POLL, MC_NO["its card cannot be charged"]), pid) == "failed"
    assert await _code(pid) == "mc_invalid_payment_method"


@pytest.mark.parametrize("answer,state", [
    (base._task(base._card("payment.pay-result", {"status": "success", "chargeNo": "c1"})), "awaiting_authorization"),
    (base._task(base._card("error", {"code": "PAYMENT_ERROR", "upstream_code": "INVALID_PAYMENT_METHOD"}), base._card("checkout.await", {"checkoutId": "co_1"})), "paying"),
])
async def test_an_early_answer_that_may_mean_money_is_held_as_ever(monkeypatch, mc_early, answer, state):
    pid = await _mc_asked(monkeypatch)
    assert await base._step(base.Rail().on(mc.PAID, answer), pid) != "waiting_on_buyer"
    row = await base._row(pid)
    held = row["pending_write"] if state == "awaiting_authorization" else row["last_error_code"] == "checkout_setup_unresolved"
    assert row["state"] == state and held, "held for a person: nothing goes out again"
    await _entered(pid, 31)
    rail = base.Rail()
    await base._step(rail, pid)
    assert rail.sent == []


async def test_off_the_first_paid_waits_for_its_own_time(off):
    pid = await _asked()
    await _due_in(pid, worker.POLL_APPROVAL)
    await _entered(pid, 15)
    rail = base.Rail()
    assert await base._step(rail, pid) == "waiting_on_buyer" and rail.sent == []
    await _due_in(pid, worker.POLL_APPROVAL)
    await _entered(pid, 31)
    assert await base._step(base.Rail().on(PAID, NO["failed"]), pid) == "failed"


async def test_a_purchase_left_by_the_quick_pace_goes_on_without_it(monkeypatch):
    """The switch goes off, or a release goes back, while a buyer is on the page. The early ask was the first of the
    worker's own four: the next one is its second."""
    pid = await _asked()
    await _entered(pid, 10)
    await base._step(base.Rail().on(PAID, NO["failed"]), pid)
    assert await _code(pid) == "paid_sent:1:visa:not_yet"
    monkeypatch.delenv(pace.FAST_STEPS_ENV)
    await _entered(pid, 60)
    rail = base.Rail()
    assert await base._step(rail, pid) == "waiting_on_buyer" and rail.sent == []
    await _entered(pid, 91)
    rail = base._approved(base.Rail())
    assert await base._step(rail, pid) == "placing" and rail.actions() == [PAID, SETUP, CONFIRM]


async def test_a_purchase_begun_without_the_quick_pace_goes_on_with_it(off, monkeypatch):
    pid = await _asked()
    await _entered(pid, 31)
    assert await base._step(base.Rail().on(PAID, base._task(base._card("error", {"code": "NOT_VERIFIED", "recoverable": False}))), pid) == "waiting_on_buyer"
    assert await _code(pid) == "paid_sent:1:visa:error_card"
    monkeypatch.setenv(pace.FAST_STEPS_ENV, "1")
    await _entered(pid, 40)
    rail = base._approved(base.Rail())
    assert await base._step(rail, pid) == "placing" and rail.actions() == [PAID, SETUP, CONFIRM]


# ── the order being placed ───────────────────────────────────────────────────────────────────


async def test_an_order_being_placed_is_asked_for_every_five_seconds():
    pid = await base._placing()
    await _due_in(pid, 5)
    rail = base.Rail().on("checkout.await#poll", base._checkout_await(state="working"))
    await base._step(rail, pid)
    assert rail.actions() == ["checkout.await#poll"]
    await _due_in(pid, 5)


async def test_an_order_that_is_done_waits_for_no_further_look():
    """Its look would go on being counted among those of the buyers who do wait."""
    pid = await base._placing()
    assert pace.taken_up(pid) is None  # as the loop does before a step
    assert await base._step(base.Rail().on("checkout.await#poll", base._checkout_result()), pid) == "completed"
    assert pid not in pace._looks


async def test_off_an_order_being_placed_keeps_the_workers_own_number(off):
    pid = await base._placing()
    await _due_in(pid, worker.POLL_CHECKOUT)


# ── what failed ──────────────────────────────────────────────────────────────────────────────


async def test_a_failed_read_is_tried_again_in_seconds_and_less_and_less_often():
    pid = await base._open()
    for wait in (5, 10, 20, 40, 60):
        assert await base._step(cards.Rail().on(VIEW, httpx.Response(503)), pid) == "rail_read_failed"
        await _due_in(pid, wait)


async def test_a_429_slows_this_purchase_and_every_other_one():
    waiting = await _asked()
    pid = await base._open()
    assert await base._step(cards.Rail().on(VIEW, httpx.Response(429)), pid) == "rail_read_failed"
    await _due_in(pid, worker.POLL_RETRY)
    await _entered(waiting, 10)
    assert await base._step(base.Rail().on(PAID, base._await()), waiting) == "waiting_on_buyer"
    await _due_in(waiting, worker.POLL_APPROVAL)


async def test_a_throttled_token_exchange_is_a_429_too():
    """The provider turned the purchase away before its request went out: the answer has no status of its own."""
    pid, asked = await base._open(), []

    async def handler(request):
        asked.append(request.url.path)
        return httpx.Response(429)

    client = a2a_rail.A2ARailClient(base.BASE, base.KEY, transport=httpx.MockTransport(handler))
    await base._ago("next_poll_at", 1, pid)
    [row] = await worker.ledger.claim_due_purchases(base.W, limit=1)
    assert await worker.step(client, row, base.W) == "rail_read_failed" and asked == [a2a_rail.TOKEN_PATH]
    await _due_in(pid, worker.POLL_RETRY)
    assert not pace.quick()


@pytest.mark.parametrize("throttled", [SETUP, CONFIRM])
async def test_a_429_on_the_checkout_slows_every_purchase_down(throttled):
    """What becomes of the order itself is as ever: turned away, or held for a person."""
    pid = await _asked()
    await _entered(pid, 10)
    rail = base.Rail().on(PAID, base._token_result())
    rail.on(SETUP, httpx.Response(429) if throttled == SETUP else base.CONFIRM_CARD).on(CONFIRM, httpx.Response(429))
    await base._step(rail, pid)
    assert rail.actions() == [PAID, SETUP, CONFIRM][:2 if throttled == SETUP else 3]
    assert not pace.quick() and pace.places() == 1


async def test_a_throttled_paid_is_not_counted_and_not_hurried():
    pid = await _asked()
    await _entered(pid, 10)
    assert await base._step(base.Rail().on(PAID, httpx.Response(429)), pid) == "rail_refused"
    row = await base._row(pid)
    assert row["pending_write"] is None and row["last_error_code"].startswith("paid_sent:0:visa:rail_refused")
    await _due_in(pid, worker.POLL_RETRY)
    assert not pace.quick()  # and every other purchase slows down with it


async def _tried(pid, times, seconds):
    await database.execute("UPDATE a2a_rail_purchases SET attempts = :n WHERE id = :i", {"n": times, "i": pid})
    await base._ago("created_at", seconds, pid)


async def _a_binding_nobody_saw():
    pid = await base._open()
    await database.execute("UPDATE a2a_rail_purchases SET pending_write = :w, pending_write_at = CURRENT_TIMESTAMP WHERE id = :i",
                           {"w": ADD, "i": pid})
    return pid


@pytest.mark.parametrize("start,code", [(base._open, "attempts_exhausted"), (_a_binding_nobody_saw, "reconcile_exhausted")])
async def test_quicker_tries_do_not_end_a_purchase_sooner_than_the_same_number_of_ticks_did(start, code):
    """Twenty failed tries took a quarter of an hour. Seconds apart they are over in minutes, while the provider may be
    back in the next: with so many, a purchase ends once it is that old as well."""
    pid = await start()
    await _tried(pid, worker.MAX_OPENED_ATTEMPTS + 5, worker.OPENED_ATTEMPTS_SECONDS - 30)
    rail = cards.Rail().on(VIEW, httpx.Response(503))
    assert await base._step(rail, pid) == "rail_read_failed" and rail.actions() == [VIEW]
    await _tried(pid, worker.MAX_OPENED_ATTEMPTS + 5, worker.OPENED_ATTEMPTS_SECONDS + 1)
    rail = cards.Rail()
    assert await base._step(rail, pid) == "failed" and rail.sent == []
    assert await _code(pid) == code


async def test_an_old_purchase_that_was_tried_seldom_goes_on():
    pid = await base._open()
    await _tried(pid, 3, 5000)
    assert await base._step(cards.Rail().on(VIEW, httpx.Response(503)), pid) == "rail_read_failed"


async def test_off_the_number_of_tries_alone_ends_it(off):
    pid = await base._open()
    await _tried(pid, worker.MAX_OPENED_ATTEMPTS, 10)
    assert await base._step(cards.Rail(), pid) == "failed" and await _code(pid) == "attempts_exhausted"


async def test_a_step_that_crashed_is_tried_again_in_seconds(monkeypatch):
    pid = await base._open()
    await base._ago("next_poll_at", 1, pid)

    async def crash(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(worker, "step", crash)
    assert await worker.run_tick(base._client(base.Rail()), base.W) == {"error": 1}
    assert await _code(pid) == "worker_error"
    await _due_in(pid, 5)


# ── the store ────────────────────────────────────────────────────────────────────────────────


async def _guest_cart_purchase(monkeypatch):
    from services.payment_orchestration import guest_cart

    pid = await _asked()
    await database.execute("UPDATE a2a_rail_purchases SET product_key = :key, checkout_url = :url WHERE id = :pid",
                           {"key": guest_cart.FORM_PREFIX + "post.fixture:123",
                            "url": "https://merchant.example/item/one", "pid": pid})
    monkeypatch.setattr(worker, "_seller_cause", AsyncMock(return_value=None))
    resolve = AsyncMock(return_value="https://merchant.example/checkout/ephemeralkey123")
    monkeypatch.setattr(guest_cart, "resolve", resolve)
    return pid, resolve


async def _reserved():
    return await database.fetch_val("SELECT leases FROM crawl_egress_pacer WHERE bucket = 'store_check:host:merchant.example'")


async def test_a_carts_requests_are_reserved_once_for_the_polls_that_build_none(monkeypatch):
    pid, resolve = await _guest_cart_purchase(monkeypatch)
    await _entered(pid, 10)
    assert await base._step(base.Rail().on(PAID, base._await()), pid) == "waiting_on_buyer"
    for _ in range(4):
        assert await base._step(base.Rail().on(POLL, base._await()), pid) == "waiting_on_buyer"
    assert await _reserved() == 1 and resolve.await_count == 0
    # The poll that finds the token builds the one cart the reservation was for.
    rail = base.Rail().on(POLL, base._token_result()).on(SETUP, base.CONFIRM_CARD).on(CONFIRM, base._checkout_await())
    assert await base._step(rail, pid) == "placing"
    assert await _reserved() == 1 and resolve.await_count == 1


async def test_a_reservation_that_is_no_longer_in_the_stores_minute_is_made_again(monkeypatch):
    pid, _ = await _guest_cart_purchase(monkeypatch)
    await _entered(pid, 10)
    await base._step(base.Rail().on(PAID, base._await()), pid)
    pace._carts[pid] -= pace.CART_RESERVED_SECONDS
    await base._step(base.Rail().on(POLL, base._await()), pid)
    assert await _reserved() == 2


async def test_off_every_poll_reserves_its_own(off, monkeypatch):
    pid, _ = await _guest_cart_purchase(monkeypatch)
    await _entered(pid, 31)
    await base._step(base.Rail().on(PAID, base._await()), pid)
    await base._step(base.Rail().on(POLL, base._await()), pid)
    assert await _reserved() == 2


async def test_a_spent_store_budget_is_waited_for_as_long_as_it_says(monkeypatch):
    from services.payment_orchestration import store_fetch_budget

    pid, resolve = await _guest_cart_purchase(monkeypatch)
    await _entered(pid, 10)
    scope = store_fetch_budget.enter("agent_other", worker=True)
    try:
        await store_fetch_budget.spend("merchant.example", 6)
        await store_fetch_budget.spend("merchant.example", 6)
    finally:
        store_fetch_budget.leave(scope)
    rail = base.Rail()
    assert await base._step(rail, pid) == worker.STORE_CHECK_RATE_LIMITED
    assert rail.sent == [] and (await base._row(pid))["pending_write"] is None
    assert 2 <= await _wait(pid) <= 31  # six requests of five seconds each, never the whole minute
    assert not pace.cart_reserved(pid)  # nothing was reserved: the next poll must


# ── one request at a time at one store ───────────────────────────────────────────────────────


@pytest.mark.parametrize("fast", ["1", ""])
async def test_a_step_waits_for_the_other_steps_at_its_store_only_with_the_switch_on(monkeypatch, fast):
    from services.payment_orchestration import store_fetch_budget as budget

    monkeypatch.setenv(pace.FAST_STEPS_ENV, fast)
    seen = []

    async def take(client, row, name, *, vic=None):
        seen.append(budget.scope.get())
        return "done"

    monkeypatch.setattr(worker, "_take_step", take)
    assert await worker.step(None, {"id": "ap_1", "agent_id": "agent_w"}, "w") == "done"
    [scope] = seen
    assert (scope.agent_id, scope.worker, scope.one_at_a_time) == ("agent_w", True, bool(fast))
    assert budget.scope.get() is None


async def test_a_guest_cart_is_built_once_the_store_is_free(monkeypatch):
    """Another purchase is at the store, which takes requests one by one: the cart comes after it, and so does its clock."""
    from services.payment_orchestration import guest_cart, store_fetch_budget as budget

    anchor = "https://merchant.example/item/new-shade"
    there, gone, began = asyncio.Event(), [], []

    async def another_purchase():
        token = budget.enter("agent_other", worker=True, one_at_a_time=True)
        try:
            async with budget.turn("merchant.example"):
                there.set()
                await asyncio.sleep(0.1)
                gone.append(True)
        finally:
            budget.leave(token)

    async def resolve(req):
        began.append(bool(gone))
        return "https://merchant.example/checkout/opaquecheckout"

    monkeypatch.setattr(guest_cart, "resolve", resolve)
    req = guest_cart.CartRequest("ap_000000000000000000000001", "fixture", guest_cart.FORM_PREFIX + "post.x:1",
                                 "merchant.example", anchor)
    other = asyncio.create_task(another_purchase())
    await there.wait()
    token = budget.enter("agent_w", worker=True, one_at_a_time=True)
    try:
        relay = await base._relay(base._Provider(base._token_result(), base.CONFIRM_CARD),
                                  setup=base._setup(cart_request=req, checkout_url=anchor))
    finally:
        budget.leave(token)
    await other
    assert began == [True] and relay.checkout is not None


# ── the check right before the order is submitted ────────────────────────────────────────────


@pytest.fixture
def no_pause(monkeypatch):
    monkeypatch.setattr(pace, "CONFIRM_CHECK_AGAIN_SECONDS", 0)


def _seller_says(monkeypatch, *causes):
    """The relay's check passes; each check after it, right before the confirm, says the next of `causes`."""
    asked, left = [], list(causes)

    async def cause(step, *, kept=False):
        asked.append(kept)
        return left.pop(0) if not kept else None

    monkeypatch.setattr(worker, "_seller_cause", cause)
    return asked


async def _live():
    """A purchase of a live link: its store is read again right before the confirm."""
    pid = await _asked()
    key = worker.live_link.LIVE_PREFIXES[0] + "fixture:1"
    await database.execute("UPDATE a2a_rail_purchases SET product_key = :key WHERE id = :pid", {"key": key, "pid": pid})
    await _entered(pid, 10)
    return pid


async def test_a_seller_check_that_could_not_be_made_is_made_once_more_before_the_confirm(monkeypatch, no_pause):
    pid = await _live()
    asked = _seller_says(monkeypatch, worker.SELLER_CHECK_UNAVAILABLE, None)
    rail = base._approved(base.Rail())
    assert await base._step(rail, pid) == "placing"
    assert rail.actions() == [PAID, SETUP, CONFIRM] and asked == [True, False, False]


@pytest.mark.parametrize("causes", [
    (worker.SELLER_CHECK_UNAVAILABLE, worker.SELLER_CHECK_UNAVAILABLE),  # still not made
    (worker.SELLER_CHECK_UNAVAILABLE, worker.SELLER_EXCLUDED),
    (worker.SELLER_EXCLUDED,),  # an answer, not a missing one: never asked twice
])
async def test_only_a_check_that_passes_lets_the_order_out(monkeypatch, no_pause, causes):
    pid = await _live()
    asked = _seller_says(monkeypatch, *causes)
    rail = base._approved(base.Rail()).on("checkout.confirm#cancel", base.CANCELLED)
    await base._step(rail, pid)
    assert CONFIRM not in rail.actions() and "checkout.confirm#cancel" in rail.actions()
    assert asked == [True, *[False] * len(causes)]


async def test_off_a_check_that_could_not_be_made_ends_it_at_once(off, monkeypatch, no_pause):
    pid = await _live()
    await _entered(pid, 31)
    asked = []

    async def cause(step):  # the call it always made: no new argument
        asked.append(step.id)
        return None if len(asked) == 1 else worker.SELLER_CHECK_UNAVAILABLE

    monkeypatch.setattr(worker, "_seller_cause", cause)
    rail = base._approved(base.Rail()).on("checkout.confirm#cancel", base.CANCELLED)
    await base._step(rail, pid)
    assert CONFIRM not in rail.actions() and len(asked) == 2


# ── a step that is cut ───────────────────────────────────────────────────────────────────────


class _Hangs(base.Rail):
    """Answers like its base until `on_key` arrives, then says so and never answers it."""

    def __init__(self, on_key):
        super().__init__()
        self.on_key, self.reached = on_key, asyncio.Event()

    async def handler(self, request):
        if request.url.path != a2a_rail.TOKEN_PATH:
            data = json.loads(request.content)["params"]["message"]["parts"][0]["data"]
            if f"{data['component']}#{data['action']}" == self.on_key:
                self.sent.append({"key": self.on_key, "payload": None, "context": None, "pending": None})
                self.reached.set()
                await asyncio.sleep(60)
        return await super().handler(request)


async def _cut_at(pid, on_key, *before):
    rail = _Hangs(on_key)
    for key, answer in before:
        rail.on(key, answer)
    await base._ago("next_poll_at", 1, pid)
    tick = asyncio.ensure_future(worker.run_tick(base._client(rail), base.W))
    await asyncio.wait_for(rail.reached.wait(), 10)
    tick.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(tick, 10)
    return await base._row(pid)


async def _polled():
    pid = await _asked()
    await _entered(pid, 10)
    assert await base._step(base.Rail().on(PAID, base._await()), pid) == "waiting_on_buyer"
    return pid


async def test_a_poll_that_is_cut_leaves_nothing_for_a_person_and_the_next_worker_goes_on():
    pid = await _polled()
    row = await _cut_at(pid, POLL)
    assert (row["state"], row["pending_write"], row["claimed_by"], row["last_error_code"]) == (
        "awaiting_authorization", None, None, "paid_sent:1:await_unseen:paid_unseen")
    rail = base.Rail().on(POLL, base._token_result()).on(SETUP, base.CONFIRM_CARD).on(CONFIRM, base._checkout_await())
    assert await base._step(rail, pid) == "placing" and rail.actions() == [POLL, SETUP, CONFIRM]


@pytest.mark.parametrize("fast", ["1", ""])
@pytest.mark.parametrize("cut", [POLL, PAID])
@pytest.mark.parametrize("answer", ["its status alone", "the token without its card", "the card without its cryptogram"])
async def test_an_active_that_gives_no_card_after_a_cut_ends_as_after_any_unread_paid(monkeypatch, cut, answer, fast):
    """The answer nobody saw may have been the one with the card. Nothing went to the store: only its status is a question
    for a person, as ever; a token without its card can pay nothing, and the buyer may start again. The same whether the
    switch is still on or not."""
    pid = await (_polled() if cut == POLL else _asked())
    await _entered(pid, 12)
    await _cut_at(pid, cut)
    monkeypatch.setenv(pace.FAST_STEPS_ENV, fast)
    says = {"its status alone": base._await(status="ACTIVE"),
            "the token without its card": base._token_result(network_token=False),
            "the card without its cryptogram": base._token_result(network_token=base._network_token(cvv=""))}[answer]
    rail = base.Rail().on(POLL, says)
    await base._step(rail, pid)
    row = await base._row(pid)
    assert rail.actions() == [POLL]
    if answer == "its status alone":
        assert worker.held_for_a_person(row) and row["last_error_code"] == worker.CHECKOUT_SETUP_UNRESOLVED
    else:
        assert row["state"] == "failed" and row["last_error_code"].startswith("checkout_card_unavailable:")
        assert not worker.may_be_paid(row)


async def test_a_paid_that_is_cut_is_polled_from_there_never_sent_again():
    pid = await _asked()
    await _entered(pid, 10)
    row = await _cut_at(pid, PAID)
    assert (row["state"], row["pending_write"], row["claimed_by"], row["last_error_code"]) == (
        "awaiting_authorization", None, None, "paid_sent:1:await_unseen:paid_unseen")
    await _entered(pid, 100)  # past the second paid's time
    rail = base.Rail().on(POLL, base._token_result()).on(SETUP, base.CONFIRM_CARD).on(CONFIRM, base._checkout_await())
    assert await base._step(rail, pid) == "placing" and rail.actions() == [POLL, SETUP, CONFIRM]


@pytest.mark.parametrize("cut_at", [POLL, PAID])
async def test_the_token_may_have_been_in_the_answer_that_was_cut(cut_at):
    """Only one answer ever carries it. The poll after the cut then says ACTIVE without one: held for a person, who can ask
    the provider for it, and never failed; the buyer did approve."""
    pid = await (_polled() if cut_at == POLL else _asked())
    await _entered(pid, 12)
    await _cut_at(pid, cut_at)
    rail = base.Rail().on(POLL, base._await())
    assert await base._step(rail, pid) == "waiting_on_buyer"  # not yet: asked again as before the cut
    assert await _code(pid) == "paid_sent:1:await_unseen"
    await base._step(base.Rail().on(POLL, base._await(status="ACTIVE")), pid)
    row = await base._row(pid)
    assert (row["state"], row["last_error_code"]) == ("paying", worker.CHECKOUT_SETUP_UNRESOLVED)
    assert worker.held_for_a_person(row)
    rail = base._everything(base.Rail())
    await base._step(rail, pid)
    assert not {PAID, SETUP, CONFIRM} & set(rail.actions())


@pytest.mark.parametrize("variant,polls", [
    ("visa", "await_unseen"), ("sca", "await_unseen"), ("await", "await_unseen"), ("await_unseen", "await_unseen"),
    ("mastercard", "mc_await"), ("mc_await", "mc_await")])
async def test_how_a_cut_ask_is_polled_from_there(monkeypatch, variant, polls):
    """Mastercard keeps its own way of asking: its ACTIVE is fetched once more (a2a_rail_worker._fetch_mc_token)."""
    done = []

    class Step:
        id, worker = "ap_1", base.W

        async def release(self, seconds, code):
            done.append((seconds, code))

    async def clear(pid, actor, action):
        done.append((pid, actor, action))

    monkeypatch.setattr(worker.ledger, "clear_pending_write", clear)
    await worker._cut_before_setup(Step(), worker.CHECKOUT_SETUP_ACTION, 2, variant)
    code = f"paid_sent:2:{polls}:paid_unseen"
    assert done == [("ap_1", base.W, worker.CHECKOUT_SETUP_ACTION), (0, code)]
    assert worker._paid_state({"last_error_code": code}) == (2, polls)


@pytest.mark.parametrize("on_key,before", [
    (SETUP, [(POLL, base._token_result())]),
    (CONFIRM, [(POLL, base._token_result()), (SETUP, base.CONFIRM_CARD)]),
])
async def test_a_cut_once_the_card_went_out_is_held_as_ever(on_key, before):
    pid = await _polled()
    row = await _cut_at(pid, on_key, *before)
    assert row["pending_write"] in (worker.CHECKOUT_SETUP_ACTION, worker.CHECKOUT_CONFIRM_ACTION)
    # Nothing is ever sent again but the read-only lookup.
    for _ in range(2):
        rail = base._everything(base.Rail())
        await base._step(rail, pid)
        assert set(rail.actions()) <= {"checkout.lookup#submit"}


@pytest.mark.parametrize("on_key", [POLL, PAID])
async def test_off_a_cut_is_held_wherever_it_came(off, on_key):
    if on_key == POLL:
        pid = await base._approving()
        assert await base._step(base.Rail().on(PAID, base._await()), pid) == "waiting_on_buyer"
        marker = worker.CHECKOUT_SETUP_ACTION
    else:
        pid, marker = await base._approving(), worker.CHECKOUT_RELAY_PAID_ACTION
    assert (await _cut_at(pid, on_key))["pending_write"] == marker


async def test_a_cut_whose_record_cannot_be_cleared_in_time_is_held(monkeypatch):
    pid = await _polled()
    real = worker.ledger.clear_pending_write

    async def slow(*args):
        await asyncio.sleep(60)

    monkeypatch.setattr(worker, "HOLD_WRITE_SECONDS", 0.05)
    monkeypatch.setattr(worker.ledger, "clear_pending_write", slow)
    row = await _cut_at(pid, POLL)
    assert (row["pending_write"], row["claimed_by"]) == (worker.CHECKOUT_SETUP_ACTION, None)
    monkeypatch.setattr(worker.ledger, "clear_pending_write", real)
    rail = base._everything(base.Rail())
    await base._step(rail, pid)
    assert rail.actions() in ([], ["checkout.lookup#submit"])


async def test_the_relay_says_whether_a_setup_could_have_gone_out():
    """`CutBeforeSetup` for a cancel at the token step alone; a plain cancel once the card was on its way."""
    for on_key, before in ((PAID, []), (SETUP, [(PAID, base._token_result())])):
        rail = _Hangs(on_key)
        for key, answer in before:
            rail.on(key, answer)
        relay = asyncio.ensure_future(base._relay(rail))
        await asyncio.wait_for(rail.reached.wait(), 10)
        relay.cancel()
        with pytest.raises(asyncio.CancelledError) as cut:
            await relay
        assert isinstance(cut.value, a2a_rail.CutBeforeSetup) is (on_key == PAID)


async def test_a_relay_cut_right_after_the_token_came_keeps_nothing_of_it(monkeypatch):
    real, readers = a2a_rail.A2ARailClient._send, []

    async def cut_after(self, **kw):
        readers.append(kw["inspect"])
        await real(self, **kw)
        raise asyncio.CancelledError

    monkeypatch.setattr(a2a_rail.A2ARailClient, "_send", cut_after)
    with pytest.raises(a2a_rail.CutBeforeSetup):
        await base._relay(base._Provider(base._token_result()))
    [read] = readers
    assert [cell.cell_contents for cell in read.__closure__ if isinstance(cell.cell_contents, dict)] == [{}]


# ── what a buyer who waits for the order reads ───────────────────────────────────────────────


@pytest.mark.parametrize("fast", ["1", ""])
async def test_while_the_order_goes_out_it_is_being_placed_and_not_held(monkeypatch, fast):
    """With the switch on or off. The move to `paying` writes a hold code, for a step that never comes back. A page that
    reads every second lands in that step on every order: it must not say "we're checking what happened, don't try again"."""
    monkeypatch.setenv(pace.FAST_STEPS_ENV, fast)
    pid = await _asked()
    await _entered(pid, 40)
    seen = {}

    class Rail(base.Rail):
        async def handler(self, request):
            answer = await super().handler(request)
            if self.sent and self.sent[-1]["key"] == CONFIRM:
                seen["row"] = await base._row(pid)
            return answer

    assert await base._step(base._approved(Rail()), pid) == "placing"
    row = seen["row"]
    assert (row["state"], row["last_error_code"], row["pending_write"]) == (
        "paying", worker.CHECKOUT_CONFIRM_PENDING_CHECK, worker.CHECKOUT_CONFIRM_ACTION)
    during, after = view.build_view(row), view.build_view(await base._row(pid))
    assert during["last_error_code"] == worker.CHECKOUT_PLACING and "reconciliation_required" not in during
    assert {**during, "updated_at": None} == {**after, "updated_at": None}

    # Only what is shown: a write finds the row held, as ever. And only while that step can still be running.
    assert worker.held_for_a_person(row) and worker.may_be_paid(row)
    entered = row["state_entered_at"]
    for gone in ({"claimed_by": None, "claimed_at": None}, {"claimed_by": None},  # nobody is at it
                 {"claimed_at": entered + timedelta(seconds=1)},       # a later claim found it like this
                 {"state_entered_at": entered - timedelta(seconds=91),
                  "claimed_at": entered - timedelta(seconds=99)}):     # its worker died in it
        held = view.build_view({**row, **gone})
        assert held["reconciliation_required"] is True and held["retry_allowed"] is False, gone
        assert held["last_error_code"] == worker.CHECKOUT_CONFIRM_PENDING_CHECK
    for code in worker.held_checkout_codes() - {worker.CHECKOUT_CONFIRM_PENDING_CHECK}:  # an answer that means a person
        assert view.build_view({**row, "last_error_code": code})["reconciliation_required"] is True, code

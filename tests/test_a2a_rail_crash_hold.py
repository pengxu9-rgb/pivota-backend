"""A write left pending by a step that CRASHED, and an answer that reported money moving: both wait for a human, the buyer's page
says so (the code holds `outcome_unknown` / `money_result_seen`), and the line the hold alert counts is written once.

On SQLite, through the REAL client against a fake rail; tests/test_a2a_rail_crash_hold_postgres.py runs the same on Postgres.
"""

from __future__ import annotations

import logging
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
import db.a2a_rail_ledger as ledger  # noqa: E402
from services.payment_orchestration import a2a_expiry, a2a_purchase_view, a2a_rail, a2a_rail_worker as worker  # noqa: E402
from tests import test_a2a_rail_checkout as checkout  # noqa: E402
from tests.test_a2a_rail_worker import (  # noqa: E402
    ADD_PAGE, EMAIL, MONEY, Rail, VISA, W, _ago, _approving, _client, _db, _locked, _methods, _open, _row, _step,  # noqa: F401
    token_step_on,  # noqa: F401 - the autouse fixtures
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")

ADD, BOUND = "payment.method-add#submit", "payment.method-add-required#bound"
HELD = "outcome_unknown:worker_error"
LINE = "a2a_rail_worker: checkout held for a human purchase={} code={}"


def _lines(caplog):
    return [r.getMessage() for r in caplog.records if "held for a human" in r.getMessage()]


async def _crashed(state, write, code, **columns):
    pid = (await _open())["id"]
    page = {} if state != "needs_payment_method" else {  # without a page it would be the consent wait (test_a2a_rail_card_consent)
        "buyer_action_kind": "card_binding", "buyer_action_url": "https://rail-dev.test/bind?t=abc"}
    values = {"state": state, "pending_write": write, "last_error_code": code, **page, **columns}
    sets = ", ".join(f"{k} = :{k}" for k in values)
    await database.execute(f"UPDATE a2a_rail_purchases SET {sets}, pending_write_at = CURRENT_TIMESTAMP WHERE id = :id",
                           {**values, "id": pid})
    return pid


#: (state, the write left pending, the code the crash left, the code it is held with)
ROWS = [
    ("opened", ADD, "worker_error", HELD),
    ("opened", worker.VIEW_METHODS[0] + "#select", "worker_error", HELD),
    ("needs_payment_method", BOUND, "bound_sent:2:worker_error", "bound_sent:2:" + HELD),
    ("quoting", "payment.token-setup#submit", "worker_error", HELD),
    ("quoting", "payment.method-list#select-method", "worker_error", HELD),
    ("awaiting_authorization", "payment.visa-action-required#paid", "paid_sent:1:visa:worker_error", "paid_sent:1:visa:" + HELD),
    ("awaiting_authorization", worker.CHECKOUT_RELAY_PAID_ACTION, "paid_sent:3:visa:worker_error", "paid_sent:3:visa:" + HELD),
    ("awaiting_authorization", worker.CHECKOUT_SETUP_ACTION, "paid_sent:2:await:worker_error", "paid_sent:2:await:" + HELD),
    ("paying", worker.CHECKOUT_CONFIRM_ACTION, "worker_error", HELD),
    ("paying", worker.CHECKOUT_CANCEL_ACTION, "worker_error", HELD),
]


@pytest.mark.parametrize("state,write,code,held", ROWS, ids=[f"{r[0]}-{r[1]}" for r in ROWS])
async def test_a_crashed_write_says_held_once_and_stays_unread_for_good(caplog, state, write, code, held):
    pid = await _crashed(state, write, code)
    before = await _row(pid)
    with caplog.at_level(logging.INFO):
        for _ in range(4):
            rail = Rail()
            assert await _step(rail, pid) == "pending_write_unreconcilable" and rail.sent == []
            assert await a2a_expiry.expire_overdue_purchases() == 0
    row = await _row(pid)
    assert (row["state"], row["pending_write"], row["last_error_code"]) == (state, write, held)
    moved = {k for k in row if row[k] != before[k]}
    assert moved <= {"last_error_code", "next_poll_at", "updated_at", "attempts"} and len(held) <= 64
    assert _lines(caplog) == [LINE.format(pid, HELD)]
    # What it logged before, it still logs, on every look.
    assert len([r for r in caplog.records if "left by a crashed step" in r.getMessage()]) == 4


@pytest.mark.parametrize("state,write,code,held", ROWS, ids=[f"{r[0]}-{r[1]}" for r in ROWS])
async def test_its_readers_read_it_as_they_did(state, write, code, held):
    """Older workers stop on the LAST segment, the schedules read the first ones, the scorecard counts it as held. The agent's
    read differs in the code alone."""
    from jobs import purchase_rail_scorecard as scorecard
    pid = await _crashed(state, write, code)
    old = await _row(pid)
    await _step(Rail(), pid)
    new = await _row(pid)
    assert worker._last_code(new) == "worker_error" == worker._last_code(old)
    assert worker._paid_state(new) == worker._paid_state(old) and worker._bound_count(new) == worker._bound_count(old)
    assert scorecard._a2a_held({**new, "write_pending": 1}, (), ())
    a, b = a2a_purchase_view.build_view(old), a2a_purchase_view.build_view(new)  # `old` is the crashed row, not yet looked at
    assert {k for k in {**a, **b} if a.get(k) != b.get(k)} <= {"last_error_code", "updated_at"}
    assert b["last_error_code"] == held and "outcome_unknown" in held.split(":")


@pytest.mark.parametrize("state,write,code,held", ROWS, ids=[f"{r[0]}-{r[1]}" for r in ROWS])
async def test_it_is_looked_at_every_ten_minutes_not_every_one(state, write, code, held):
    pid = await _crashed(state, write, code)
    for _ in range(2):
        await _step(Rail(), pid)
        row = await _row(pid)
        wait = (worker._aware(row["next_poll_at"]) - worker._now()).total_seconds()
        assert 590 <= wait <= 601 and row["claimed_by"] is None


async def test_only_the_code_that_says_held_means_it_was_said(caplog):
    """`outcome_unknown` anywhere else in the code is another code's: the line is still owed, once."""
    pid = await _crashed("quoting", "payment.token-setup#submit", "outcome_unknown:http_500:worker_error")
    with caplog.at_level(logging.INFO):
        for _ in range(3):
            assert await _step(Rail(), pid) == "pending_write_unreconcilable"
    assert _lines(caplog) == [LINE.format(pid, HELD)] and (await _row(pid))["last_error_code"].endswith(HELD)


async def test_a_row_held_before_this_code_existed_is_said_once_and_one_already_said_is_not():
    """Rows an older worker left: `...:worker_error`. And a row whose code says it already: nothing again."""
    pid = await _crashed("quoting", "payment.token-setup#submit", HELD)
    seen = []

    class Catch(logging.Handler):
        def emit(self, record):
            seen.append(record.getMessage())
    worker.logger.addHandler(handler := Catch())
    try:
        assert await _step(Rail(), pid) == "pending_write_unreconcilable"
    finally:
        worker.logger.removeHandler(handler)
    assert not [m for m in seen if "held for a human" in m] and (await _row(pid))["last_error_code"] == HELD


async def test_the_contact_purge_still_takes_its_contact_and_moves_nothing():
    pid = await _crashed("awaiting_authorization", worker.CHECKOUT_RELAY_PAID_ACTION, "paid_sent:1:visa:worker_error")
    await _step(Rail(), pid)
    assert (await _row(pid))["buyer_email"] == EMAIL
    await _ago("created_at", 73 * 3600, purchase_id=pid)
    await ledger.purge_stale_contact()
    assert await _step(Rail(), pid) == "pending_write_unreconcilable"
    row = await _row(pid)
    assert row["buyer_email"] is None and row["state"] == "awaiting_authorization" and row["pending_write"]


@pytest.mark.parametrize("state,code", [("opened", "worker_error"), ("quoting", "worker_error"),
                                        ("awaiting_authorization", "paid_sent:0:visa:worker_error")])
async def test_a_crash_that_left_no_write_is_retried_and_is_no_hold(caplog, state, code):
    pid = await _crashed(state, None, code)
    await _step(Rail().on("payment.method-view#submit", _methods(VISA)), pid)
    assert HELD not in str((await _row(pid))["last_error_code"]) and not _lines(caplog)


async def test_an_unseen_answer_that_was_recorded_as_such_is_no_crash(caplog):
    """`outcome_unknown` without the crash: read back and gone on with, as before."""
    pid = await _crashed("opened", ADD, "outcome_unknown:timeout")
    assert await _step(Rail().on("payment.method-view#submit", _methods(VISA)), pid) == "method_ready"
    assert (await _row(pid))["state"] == "quoting" and not _lines(caplog)


# ── the crash itself, through run_tick ───────────────────────────────────────────────────────


async def test_a_step_that_raises_with_the_relay_out_is_held_for_the_buyer_and_the_alert(monkeypatch, caplog):
    monkeypatch.setenv(a2a_rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV, "1")
    pid = await _relay_crashed(monkeypatch)
    row = await _row(pid)
    assert row["pending_write"] == worker.CHECKOUT_RELAY_PAID_ACTION and row["last_error_code"] == "paid_sent:0:visa:worker_error"
    assert _lines(caplog) == []
    for _ in range(3):
        rail = checkout.Rail()
        assert await checkout._step(rail, pid) == "pending_write_unreconcilable" and rail.sent == []
    assert (await _row(pid))["last_error_code"] == "paid_sent:0:visa:" + HELD
    assert _lines(caplog) == [LINE.format(pid, HELD)]


async def _relay_crashed(monkeypatch):
    pid = await checkout._approving()
    real = worker._Step.relay

    async def relay(self, *a, **k):
        await real(self, *a, **k)
        raise RuntimeError("the step dies with the relay's answer in hand")
    monkeypatch.setattr(worker._Step, "relay", relay)
    await checkout._ago("next_poll_at", 1, pid)
    assert (await worker.run_tick(checkout._client(checkout._approved(checkout.Rail())), W)).get("error") == 1
    monkeypatch.setattr(worker._Step, "relay", real)
    return pid


async def test_a_hold_that_could_not_be_written_is_said_again_and_stays_pending(monkeypatch, caplog):
    """The release fails: the next look says it again rather than never."""
    pid = await _crashed("quoting", "payment.token-setup#submit", "worker_error")
    real = worker._Step.release

    async def broken(self, *a, **k):
        raise RuntimeError("database blip")
    monkeypatch.setattr(worker._Step, "release", broken)
    await _ago("next_poll_at", 1, purchase_id=pid)
    assert (await worker.run_tick(_client(Rail()), W)).get("error") == 1
    monkeypatch.setattr(worker._Step, "release", real)
    assert (await _row(pid))["last_error_code"] == "worker_error"
    for _ in range(2):
        assert await _step(Rail(), pid) == "pending_write_unreconcilable"
    assert _lines(caplog) == [LINE.format(pid, HELD) + " unconfirmed", LINE.format(pid, HELD)]
    assert (await _row(pid))["last_error_code"] == HELD


# ── an answer that reported money moving ─────────────────────────────────────────────────────


async def _parks(rail, pid, caplog, *, step=_step):
    with caplog.at_level(logging.INFO):
        assert await step(rail, pid) == "money_result_seen"
        assert len([r for r in caplog.records if "parked for a human" in r.getMessage()]) == 1
        for _ in range(3):
            later = type(rail)()
            assert await step(later, pid) == "money_result_parked" and later.sent == []
    assert "money_result_seen" in (await _row(pid))["last_error_code"]
    assert _lines(caplog) == [LINE.format(pid, "money_result_seen")]


async def test_money_on_a_card_read_raises_the_alert_once(caplog):
    await _parks(Rail().on("payment.method-view#submit", MONEY), (await _open())["id"], caplog)


@pytest.mark.parametrize("where", ["token-setup", "add"])
async def test_money_on_a_write_raises_the_alert_once(caplog, where):
    if where == "add":
        pid, rail = (await _open())["id"], Rail().on("payment.method-view#submit", _methods()).on(ADD, MONEY)
    else:
        pid, rail = await _locked(), Rail().on("payment.method-view#submit", _methods(VISA)).on("payment.token-setup#submit", MONEY)
    await _parks(rail, pid, caplog)


async def test_money_on_the_approval_raises_the_alert_once(caplog):
    pid = await _approving()
    await _ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, purchase_id=pid)
    await _parks(Rail().on("payment.visa-action-required#paid", MONEY), pid, caplog)


async def test_money_on_a_held_checkout_s_lookup_raises_the_alert_once(monkeypatch, caplog):
    monkeypatch.setenv(a2a_rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV, "1")
    pid = await _crashed("paying", None, "checkout_confirm_unresolved", checkout_task_id="task_1",
                         payment_token_id="ptk_1", order_id="ord_1", quoted_total_minor=5149, ceiling_source="allowance_v1")
    await _ago("state_entered_at", worker.CHECKOUT_LOOKUP_FIRST_SECONDS + 5, purchase_id=pid)
    await _parks(Rail().on("checkout.lookup#submit", MONEY), pid, caplog)


async def test_every_place_that_parks_on_money_writes_the_alert_s_line():
    """The code is written in one place only, beside the line; nobody parks without it."""
    import inspect
    source = inspect.getsource(worker)
    assert source.count("_release_held(s, MONEY_RESULT_SEEN") == 1 and worker.MONEY_RESULT_SEEN == "money_result_seen"
    assert not re.search(r'\brelease\([^)]*(?:"money_result_seen"|MONEY_RESULT_SEEN)', source)
    assert "_release_held(s, MONEY_RESULT_SEEN)" in inspect.getsource(worker._park_money_result)


# ── the line stands for a row that is held ───────────────────────────────────────────────────


async def _money(pid):
    return await worker.step(_client(Rail().on("payment.method-view#submit", MONEY)), await _claimed(pid), W)


async def _claimed(pid):
    await _ago("next_poll_at", 1, purchase_id=pid)
    [row] = [r for r in await ledger.claim_due_purchases(W) if r["id"] == pid]
    return row


async def test_the_line_is_written_after_the_hold(monkeypatch, caplog):
    real, seen = ledger.release_claim, []

    async def release(*a, **k):
        seen.append(len(_lines(caplog)))
        return await real(*a, **k)
    monkeypatch.setattr(ledger, "release_claim", release)
    pid = (await _open())["id"]
    with caplog.at_level(logging.INFO):
        assert await _money(pid) == "money_result_seen"
        crashed = await _crashed("quoting", "payment.token-setup#submit", "worker_error")
        assert await worker.step(_client(Rail()), await _claimed(crashed), W) == "pending_write_unreconcilable"
    assert seen == [0, 1]
    assert _lines(caplog) == [LINE.format(pid, "money_result_seen"), LINE.format(crashed, HELD)]


@pytest.mark.parametrize("how", ["raises", "is cut", "finds the claim gone"])
@pytest.mark.parametrize("kind", ["money", "crash"])
async def test_a_hold_that_was_not_written_is_said_as_unconfirmed(monkeypatch, caplog, kind, how):
    import asyncio
    pid = (await _open())["id"] if kind == "money" else await _crashed("quoting", "payment.token-setup#submit", "worker_error")
    before = await _row(pid)

    async def release(*a, **k):
        if how == "raises":
            raise RuntimeError("database blip")
        if how == "is cut":
            raise asyncio.CancelledError()
        return None
    row = await _claimed(pid)
    monkeypatch.setattr(ledger, "release_claim", release)
    rail = Rail().on("payment.method-view#submit", MONEY)
    with caplog.at_level(logging.INFO):
        if how == "finds the claim gone":
            assert await worker.step(_client(rail), row, W) in ("money_result_seen", "pending_write_unreconcilable")
        else:
            raised = asyncio.CancelledError if how == "is cut" else worker.HoldNotWritten if kind == "money" else RuntimeError
            with pytest.raises(raised):
                await worker.step(_client(rail), row, W)
    code = "money_result_seen" if kind == "money" else HELD
    assert _lines(caplog) == [LINE.format(pid, code) + " unconfirmed"]
    assert (await _row(pid))["last_error_code"] == before["last_error_code"]  # and so it is not in the list


# ── a step that is cut while it writes the hold, and a write that raises ─────────────────────


class _Slow:
    """release_claim, held up until `go`; the claims given back (`next_poll_at` unset) are not."""

    def __init__(self, monkeypatch):
        import asyncio
        self.go, self.begun, self.given_back = asyncio.Event(), asyncio.Event(), []
        real = ledger.release_claim

        async def release(purchase_id, worker_id, **kw):
            if not kw:
                self.given_back.append(purchase_id)
                return await real(purchase_id, worker_id)
            self.begun.set()
            await self.go.wait()
            return await real(purchase_id, worker_id, **kw)
        monkeypatch.setattr(ledger, "release_claim", release)


async def _a_hold(kind):
    """A purchase whose next step writes a hold, and the rail that makes it: (id, rail, the code it ends with)."""
    pid = (await _open())["id"] if kind == "money" else await _crashed("quoting", "payment.token-setup#submit", "worker_error")
    await _ago("next_poll_at", 1, purchase_id=pid)
    return pid, Rail().on("payment.method-view#submit", MONEY), "money_result_seen" if kind == "money" else HELD


@pytest.mark.parametrize("kind", ["money", "crash"])
async def test_a_tick_that_is_cut_waits_for_the_hold_it_was_writing(monkeypatch, caplog, kind):
    import asyncio
    pid, rail, code = await _a_hold(kind)
    slow = _Slow(monkeypatch)
    with caplog.at_level(logging.INFO):
        tick = asyncio.ensure_future(worker.run_tick(_client(rail), W))
        await asyncio.wait_for(slow.begun.wait(), 5)
        tick.cancel()
        await asyncio.sleep(0.05)
        assert not tick.done() and _lines(caplog) == []
        slow.go.set()
        with pytest.raises(asyncio.CancelledError):  # the cancel goes on
            await asyncio.wait_for(tick, 5)
    row = await _row(pid)
    assert (row["last_error_code"], row["claimed_by"]) == (code, None)
    assert _lines(caplog) == [LINE.format(pid, code)] and worker._HOLDS_ON_THE_WAY == set()


@pytest.mark.parametrize("kind", ["money", "crash"])
async def test_it_waits_a_bounded_while_and_never_takes_the_claim_from_under_the_write(monkeypatch, caplog, kind):
    import asyncio
    import time
    pid, rail, code = await _a_hold(kind)
    other = (await _open(agent_user_ref_hash="o" * 64))["id"]  # claimed by the same tick, not stepped yet
    await _ago("next_poll_at", 0, purchase_id=other)
    before = (await _row(pid))["last_error_code"]
    slow = _Slow(monkeypatch)
    monkeypatch.setattr(worker, "HOLD_WRITE_SECONDS", 0.2)
    with caplog.at_level(logging.INFO):
        tick = asyncio.ensure_future(worker.run_tick(_client(rail), W))
        await asyncio.wait_for(slow.begun.wait(), 5)
        tick.cancel()
        t0 = time.monotonic()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(tick, 5)
        assert 0.15 <= time.monotonic() - t0 <= 2
    assert _lines(caplog) == [LINE.format(pid, code) + " unconfirmed"] and (await _row(pid))["last_error_code"] == before
    assert slow.given_back == [other] and (await _row(pid))["claimed_by"] == W and worker._HOLDS_ON_THE_WAY == {(pid, W)}
    # And the write that was on its way still lands.
    slow.go.set()
    for _ in range(50):
        await asyncio.sleep(0.02)
        if not worker._HOLDS_ON_THE_WAY:
            break
    row = await _row(pid)
    assert (row["last_error_code"], row["claimed_by"], worker._HOLDS_ON_THE_WAY) == (code, None, set())


async def test_a_write_that_never_ends_keeps_no_later_tick_s_claim(monkeypatch):
    """Its claim was requeued, and another tick (another worker id) holds the purchase: cut, that one gives it back."""
    import asyncio
    pid, rail, _ = await _a_hold("money")
    slow = _Slow(monkeypatch)
    monkeypatch.setattr(worker, "HOLD_WRITE_SECONDS", 0.05)
    tick = asyncio.ensure_future(worker.run_tick(_client(rail), W))
    await asyncio.wait_for(slow.begun.wait(), 5)
    tick.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(tick, 5)
    assert worker._HOLDS_ON_THE_WAY == {(pid, W)} and (await _row(pid))["claimed_by"] == W
    await _ago("claimed_at", worker.STALE_LEASE_SECONDS + 5, purchase_id=pid)
    assert await ledger.requeue_stale_claims(lease_seconds=worker.STALE_LEASE_SECONDS) == 1
    hanging = asyncio.Event()

    async def hang(client, row, w, **kw):
        hanging.set()
        await asyncio.sleep(60)
    with monkeypatch.context() as m:
        m.setattr(worker, "step", hang)
        later = asyncio.ensure_future(worker.run_tick(_client(rail), "a2aw_later"))
        await asyncio.wait_for(hanging.wait(), 5)
        assert (await _row(pid))["claimed_by"] == "a2aw_later"
        later.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(later, 5)
    assert (await _row(pid))["claimed_by"] is None and slow.given_back == [pid]
    slow.go.set()  # the late write: its claim is gone, it changes nothing
    await asyncio.sleep(0.1)
    assert (await _row(pid))["last_error_code"] is None and worker._HOLDS_ON_THE_WAY == set()


async def test_the_hold_is_written_on_a_connection_of_its_own(monkeypatch):
    """Not the context the tick runs in: what is kept in it (its connection) is another's."""
    import contextvars
    mark = contextvars.ContextVar("a2a_crash_hold_test", default=None)
    real, seen = ledger.release_claim, []

    async def release(*a, **kw):
        seen.append(mark.get())
        return await real(*a, **kw)
    monkeypatch.setattr(ledger, "release_claim", release)
    pid = (await _open())["id"]
    row = await _claimed(pid)
    mark.set("the tick's")
    assert await worker.step(_client(Rail().on("payment.method-view#submit", MONEY)), row, W) == "money_result_seen"
    assert seen == [None]


@pytest.mark.parametrize("code, taken", [
    ("money_result_seen", False), ("cards_read:money_result_seen", False), (None, True), ("shipping_address_required", True),
    ("cards_read:timeout", True)])
async def test_a_row_parked_on_a_money_answer_takes_no_address(code, taken):
    pid = (await _open())["id"]
    await database.execute("UPDATE a2a_rail_purchases SET buyer_email = NULL, shipping_address = NULL, last_error_code = :c WHERE id = :i",
                           {"c": code, "i": pid})
    before = await _row(pid)
    address = {"firstName": "Zq", "lastName": "Zq", "addressLine1": "1 Zq", "city": "Zq", "country": "US"}
    out = await ledger.submit_shipping_address(pid, before["agent_id"], before["agent_user_ref_hash"], buyer_email="zq@example.test",
                                               shipping_address=address)
    assert (out is not None) is taken
    row = await _row(pid)
    assert (row["buyer_email"], bool(row["shipping_address"])) == (("zq@example.test", True) if taken else (None, False))


async def test_a_second_cancel_does_not_wait(monkeypatch, caplog):
    import asyncio
    pid, rail, code = await _a_hold("money")
    slow = _Slow(monkeypatch)
    with caplog.at_level(logging.INFO):
        tick = asyncio.ensure_future(worker.run_tick(_client(rail), W))
        await asyncio.wait_for(slow.begun.wait(), 5)
        tick.cancel()
        await asyncio.sleep(0.02)
        tick.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(tick, 1)
    assert _lines(caplog) == [LINE.format(pid, code) + " unconfirmed"]
    slow.go.set()
    await asyncio.sleep(0.1)
    assert (await _row(pid))["last_error_code"] == code and worker._HOLDS_ON_THE_WAY == set()


async def test_a_cut_hold_whose_write_fails_says_so_and_goes_on_with_the_cancel(monkeypatch, caplog):
    import asyncio
    pid, rail, code = await _a_hold("money")
    begun, go = asyncio.Event(), asyncio.Event()
    real = ledger.release_claim

    async def release(purchase_id, worker_id, **kw):
        if kw:
            begun.set()
            await go.wait()
            raise RuntimeError("database blip")
        return await real(purchase_id, worker_id)
    monkeypatch.setattr(ledger, "release_claim", release)
    with caplog.at_level(logging.INFO):
        tick = asyncio.ensure_future(worker.run_tick(_client(rail), W))
        await asyncio.wait_for(begun.wait(), 5)
        tick.cancel()
        await asyncio.sleep(0.02)
        go.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(tick, 5)
    assert _lines(caplog) == [LINE.format(pid, code) + " unconfirmed"]
    assert (await _row(pid))["claimed_by"] is None and worker._HOLDS_ON_THE_WAY == set()


async def test_a_cut_hold_whose_claim_was_gone_is_not_confirmed(monkeypatch, caplog):
    import asyncio
    pid, rail, code = await _a_hold("money")
    begun, go = asyncio.Event(), asyncio.Event()
    real = ledger.release_claim

    async def release(purchase_id, worker_id, **kw):
        if not kw:
            return await real(purchase_id, worker_id)
        begun.set()
        await go.wait()
        return None
    monkeypatch.setattr(ledger, "release_claim", release)
    with caplog.at_level(logging.INFO):
        tick = asyncio.ensure_future(worker.run_tick(_client(rail), W))
        await asyncio.wait_for(begun.wait(), 5)
        tick.cancel()
        await asyncio.sleep(0.02)
        go.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(tick, 5)
    assert _lines(caplog) == [LINE.format(pid, code) + " unconfirmed"]


def test_the_bound_fits_the_runner_s_grace_and_the_platform_s():
    from services import audit_scheduler, scheduler_job_runner
    assert worker.HOLD_WRITE_SECONDS + 1 <= scheduler_job_runner.DEFAULT_CANCEL_GRACE_SECONDS
    assert audit_scheduler._DRAIN_DEFAULT_SECONDS + worker.HOLD_WRITE_SECONDS + 2 <= 10
    assert worker.HOLD_WRITE_SECONDS == 3.0


def _blip(monkeypatch, times):
    """The first `times` writes that carry a code raise."""
    real, left = ledger.release_claim, [times]

    async def release(purchase_id, worker_id, **kw):
        if kw and left[0] > 0:
            left[0] -= 1
            raise RuntimeError("database blip")
        return await real(purchase_id, worker_id, **kw)
    monkeypatch.setattr(ledger, "release_claim", release)


@pytest.mark.parametrize("before,state,after", [
    (None, "opened", "money_result_seen"), ("cards_read:timeout", "opened", "money_result_seen"),
    ("bound_sent:2", "needs_payment_method", "bound_sent:2:money_result_seen")])
async def test_a_money_park_whose_write_raised_is_written_by_the_crash_release(monkeypatch, caplog, before, state, after):
    page = {"buyer_action_kind": "card_binding", "buyer_action_url": "https://rail-dev.test/b", "payment_method_id": "pm_x"}
    pid = (await _open())["id"]
    values = {"state": state, "last_error_code": before, **(page if state != "opened" else {})}
    await database.execute(f"UPDATE a2a_rail_purchases SET {', '.join(f'{k} = :{k}' for k in values)} WHERE id = :i", {**values, "i": pid})
    await _ago("next_poll_at", 1, purchase_id=pid)
    _blip(monkeypatch, 1)
    with caplog.at_level(logging.INFO):
        assert (await worker.run_tick(_client(Rail().on("payment.method-view#submit", MONEY)), W)).get("error") == 1
    row = await _row(pid)
    assert (row["last_error_code"], row["claimed_by"]) == (after, None)
    assert _lines(caplog) == [LINE.format(pid, "money_result_seen") + " unconfirmed"]
    assert [r["id"] for r in await _list_held()] == [pid]
    rail = Rail()
    assert await _step(rail, pid) == "money_result_parked" and rail.sent == []
    # The log says what failed, never the error's text.
    assert [r.getMessage() for r in caplog.records if "step failed" in r.getMessage()] == [
        f"a2a_rail_worker: step failed purchase={pid} error_type=HoldNotWritten"]


async def test_a_money_park_over_a_sticky_code_is_written_by_the_crash_release_too(monkeypatch):
    """A held checkout's lookup that reports money: its own park replaces the hold's code, and so does the crash release."""
    monkeypatch.setenv(a2a_rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV, "1")
    pid = await _crashed("paying", None, "checkout_confirm_unresolved", checkout_task_id="task_1",
                         payment_token_id="ptk_1", order_id="ord_1", quoted_total_minor=5149, ceiling_source="allowance_v1")
    await _ago("state_entered_at", worker.CHECKOUT_LOOKUP_FIRST_SECONDS + 5, purchase_id=pid)
    await _ago("next_poll_at", 1, purchase_id=pid)
    _blip(monkeypatch, 1)
    assert (await worker.run_tick(_client(Rail().on("checkout.lookup#submit", MONEY)), W)).get("error") == 1
    assert (await _row(pid))["last_error_code"] == "money_result_seen"


async def test_both_writes_raising_leaves_the_line_and_nothing_else(monkeypatch, caplog):
    pid, rail, code = await _a_hold("money")
    _blip(monkeypatch, 2)
    with caplog.at_level(logging.INFO):
        assert (await worker.run_tick(_client(rail), W)).get("error") == 1
    row = await _row(pid)
    assert row["last_error_code"] is None and row["claimed_by"] == W  # its lease is given back by the requeue
    assert _lines(caplog) == [LINE.format(pid, code) + " unconfirmed"] and await _list_held() == []


async def test_a_crash_hold_whose_write_raised_keeps_what_the_crash_release_writes(monkeypatch):
    pid, rail, _ = await _a_hold("crash")
    _blip(monkeypatch, 1)
    assert (await worker.run_tick(_client(rail), W)).get("error") == 1
    assert (await _row(pid))["last_error_code"] == "worker_error"


async def test_a_hold_already_said_says_nothing_however_its_release_ends(monkeypatch, caplog):
    pid = await _crashed("quoting", "payment.token-setup#submit", HELD)
    row = await _claimed(pid)

    async def release(*a, **k):
        return None
    monkeypatch.setattr(ledger, "release_claim", release)
    with caplog.at_level(logging.INFO):
        assert await worker.step(_client(Rail()), row, W) == "pending_write_unreconcilable"
    assert _lines(caplog) == []


# ── list-held shows every row the alert fires on ─────────────────────────────────────────────


async def _list_held(*argv):
    import io
    import json
    import jobs.a2a_rail_operator as operator
    out = io.StringIO()
    assert await operator.run(["list-held", *argv], out=out, client=None) == 0
    return [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]


ALERTED = [(code, state, write, prefix) for code, state, write, prefix in (
    (HELD, "opened", ADD, ""), (HELD, "needs_payment_method", BOUND, "bound_sent:1:"), (HELD, "quoting", "payment.token-setup#submit", ""),
    (HELD, "awaiting_authorization", worker.CHECKOUT_RELAY_PAID_ACTION, "paid_sent:1:visa:"), (HELD, "paying", worker.CHECKOUT_CONFIRM_ACTION, ""),
    ("worker_error", "quoting", "payment.token-setup#submit", ""),
    ("money_result_seen", "opened", None, ""), ("money_result_seen", "needs_payment_method", BOUND, "bound_sent:1:"),
    ("money_result_seen", "quoting", "payment.token-setup#submit", ""), ("money_result_seen", "awaiting_authorization", None, "paid_sent:1:await:"),
    ("money_result_seen", "paying", worker.CHECKOUT_CONFIRM_ACTION, ""))]


@pytest.mark.parametrize("code,state,write,prefix", ALERTED, ids=[f"{r[0]}-{r[1]}" for r in ALERTED])
async def test_list_held_lists_what_no_command_ends_and_says_so(code, state, write, prefix):
    pid = await _crashed(state, write, prefix + code, payment_token_id="ptk_secret", buyer_action_url="https://rail-dev.test/x")
    [row] = await _list_held()
    assert (row["id"], row["state"], row["last_error_code"], row["pending_write"]) == (pid, state, prefix + code, write)
    assert row["ended_by"].startswith("no command ends this row")
    assert set(row) == {"id", "state", "last_error_code", "pending_write", "claimed_by", "has_task", "state_entered_at", "updated_at",
                        "ended_by"}
    assert not re.search("ptk_secret|https://|" + re.escape(EMAIL), str(row))


async def test_list_held_lists_every_checkout_hold_code_the_alert_fires_on():
    """Every code `_checkout_hold` and `_hold_before_paying` may write. Only an order held on its item price names its own two
    commands: the others have resolve-held or close-declined."""
    want = {}
    for code in sorted(worker.held_checkout_codes()):
        want[await _crashed("paying", None, code, payment_token_id="ptk_1")] = code
    listed = await _list_held("--limit", "200")
    assert {r["id"]: r["last_error_code"] for r in listed} == want
    assert {r["last_error_code"]: "finish-paid" in r["ended_by"] and "finish-refunded" in r["ended_by"]
            for r in listed if "ended_by" in r} == {worker.CHECKOUT_ITEM_PRICE_MISMATCH: True}


def test_the_alert_s_line_is_written_in_three_places_and_each_writes_a_listed_code():
    import inspect
    source = inspect.getsource(worker)
    assert source.count("a2a_rail_worker: checkout held for a human purchase=") == 3
    for writer in (worker._hold_before_paying, worker._checkout_hold, worker._release_held):
        assert inspect.getsource(writer).count("checkout held for a human purchase=") == 1
    # LIMIT_DRAW_UNSPENT and LIMIT_FENCE_HELD (PR 4): a limit purchase held for a person (`held_for_a_person`). The
    # fourth LIMIT_FENCE_HELD is _limit_draw_pending's production stop (defence in depth: nothing drawn, held).
    assert sorted(re.findall(r"_release_held\(s, ([^,)]+)", source)) == [
        "HELD_WAIT", "LIMIT_DRAW_UNSPENT", "LIMIT_FENCE_HELD", "LIMIT_FENCE_HELD", "LIMIT_FENCE_HELD",
        "LIMIT_FENCE_HELD", "MONEY_RESULT_SEEN"]
    assert worker.held_for_a_person({"last_error_code": worker.LIMIT_DRAW_UNSPENT})
    assert worker.held_for_a_person({"last_error_code": worker.LIMIT_FENCE_HELD})
    # The two that take a code are given a hold code only: a constant of the list, or the lookup of one.
    given = [a.split(", ", 1)[-1] if a.startswith(("action, ", "resolves, ", "None, ", "MC_FETCH, ")) else a for a in re.findall(
        r"return await _(?:checkout_hold|hold_before_paying)\(s, (.*)\)$", source, re.M)]
    assert len(given) == len(re.findall(r"(?<!def )_(?:checkout_hold|hold_before_paying)\(s,", source)) > 25
    # Only these four bound, successful results can retain private URL evidence.
    # Check the keyword separately so every hold code still goes through the alert list below.
    # One of them also keeps its order's facts, for the person who settles it.
    evidence, order = ", status_url=url", ", status_url=url, order=kept"
    assert [arg for arg in given if ", order=" in arg] == ["CHECKOUT_ITEM_PRICE_MISMATCH" + order]
    given = [arg.replace(order, evidence) for arg in given]
    assert sorted(arg.removesuffix(evidence) for arg in given if arg.endswith(evidence)) == [
        "CHECKOUT_ITEM_PRICE_MISMATCH", "CHECKOUT_PAYMENT_NO_ORDER", "CHECKOUT_TOTAL_OVER_APPROVED",
        "CHECKOUT_TOTAL_UNVERIFIED"]
    given = [arg.removesuffix(evidence) for arg in given]
    names = {name for name in given if re.fullmatch("[A-Z_]+", name)}
    assert {getattr(worker, name) for name in names} <= worker.held_checkout_codes()
    assert set(given) - names == {"CHECKOUT_CONFIRM_CONFLICT if status == 409 else CHECKOUT_CONFIRM_AMBIGUOUS_4XX", "_CHECKOUT_UNKNOWN[status]"}
    assert set(worker._CHECKOUT_UNKNOWN.values()) <= worker.held_checkout_codes()


@pytest.mark.parametrize("state,write,code,order_id", [
    ("paying", None, "money_result_seen", "vic:ord_1"), ("awaiting_authorization", None, "money_result_seen", "vic:ord_1"),
    ("awaiting_authorization", worker.VIC_AUTHORIZATION, "money_result_seen", None),
    ("quoting", worker.VIC_SUBMIT, "worker_error", None), ("quoting", worker.VIC_SUBMIT, "worker_error", "vic:ord_1")])
async def test_a_vic_order_is_told_apart(state, write, code, order_id):
    """Its step has its own holds: the list never says of one what it says of a row of ours."""
    import jobs.a2a_rail_operator as operator
    pid = await _crashed(state, write, code, order_id=order_id)
    [row] = await _list_held()
    assert row["id"] == pid and row["ended_by"] == operator.VIC_ORDER != operator.NO_COMMAND and "vic" not in row


@pytest.mark.parametrize("order_id", [None, "vic:ord_1"])
@pytest.mark.parametrize("state", ["awaiting_authorization", "paying"])
async def test_a_vic_authorization_whose_step_crashed_is_not_listed_the_worker_goes_on_with_it(state, order_id):
    await _crashed(state, worker.VIC_AUTHORIZATION, "worker_error", order_id=order_id)
    assert await _list_held() == []


@pytest.mark.parametrize("order_id", [None, "ord_1", "pvt_vic:1", "victory"])
async def test_any_other_order_is_not_a_vic_one(order_id):
    import jobs.a2a_rail_operator as operator
    await _crashed("awaiting_authorization", worker.CHECKOUT_RELAY_PAID_ACTION, "paid_sent:1:visa:" + HELD, order_id=order_id)
    [row] = await _list_held()
    assert row["ended_by"] == operator.NO_COMMAND


async def test_no_row_that_is_not_held_takes_a_place_in_the_list():
    """The limit counts held rows only, in both halves; the oldest first."""
    for code in ("checkout_placing", "checkout_confirm_unresolved_not", "checkout_read:http_500", None):
        for _ in range(2):
            pid = await _crashed("paying", None, code, payment_token_id="ptk_1")
            await _ago("updated_at", 9000, purchase_id=pid)
    held = []
    for i, code in enumerate(sorted(worker.held_checkout_codes())[:3]):
        held.append(await _crashed("paying", None, code, payment_token_id="ptk_1"))
        await _ago("updated_at", 5000 - i, purchase_id=held[-1])
    for _ in range(3):
        await _crashed("awaiting_authorization", worker.VIC_AUTHORIZATION, "worker_error")
    crashed = await _crashed("quoting", "payment.token-setup#submit", "worker_error")
    assert [r["id"] for r in await _list_held("--limit", "3")] == [*held, crashed]
    assert [r["id"] for r in await _list_held("--limit", "1")] == [held[0], crashed]


async def test_only_a_whole_hold_code_is_listed():
    """Never a part of one, nor one with more before or after it. (The ledger stores no code with a comma in it.)"""
    assert not any(ledger._CODE_RE.match(code) for code in ("a,b", ",", "checkout_x,"))
    codes = sorted(worker.held_checkout_codes())
    for code in {codes[0][:-1], codes[0][1:], codes[0][3:-3], codes[0] + "x", "x" + codes[0], "checkout"}:
        await _crashed("paying", None, code, payment_token_id="ptk_1")
    assert await _list_held() == []
    ends = [await _crashed("paying", None, code, payment_token_id="ptk_1") for code in (codes[0], codes[-1])]
    assert {r["id"] for r in await _list_held()} == set(ends)


async def test_a_row_with_no_code_takes_a_card(monkeypatch):
    """NULL is no park: each of the three statements on its own."""
    from tests import test_a2a_rail_card_choice as choice
    from services.payment_orchestration import purchase_consent
    monkeypatch.setenv(ledger.CARD_PICKER_ENABLED_ENV, "1")
    monkeypatch.setenv(purchase_consent.GATE_ENV, "1")
    for take in ("confirm", "new", "bound"):
        pid = await choice._waiting(choice.OLDER, choice.NEWEST)
        text = (await choice._choice(pid))["options_text"]
        if take == "bound":
            assert await ledger.request_new_card(pid, choice.AGENT, choice.OWNER) is not None
            await database.execute("UPDATE a2a_rail_purchases SET state = 'needs_payment_method', payment_method_id = 'pm_new', "
                                   "claimed_by = :w, claimed_at = CURRENT_TIMESTAMP, last_error_code = NULL WHERE id = :i", {"w": W, "i": pid})
            taken = await ledger.confirm_new_card_as_holder(pid, W, method_id="pm_new")
        else:
            await database.execute("UPDATE a2a_rail_purchases SET last_error_code = NULL WHERE id = :i", {"i": pid})
            taken = await (ledger.confirm_card_choice(pid, choice.AGENT, choice.OWNER, method_id="pm_newest", options_text=text)
                           if take == "confirm" else ledger.request_new_card(pid, choice.AGENT, choice.OWNER))
        assert taken is not None, take


@pytest.mark.parametrize("code", ["money_result_seen", "bound_sent:1:money_result_seen"])
async def test_a_held_row_takes_no_card(monkeypatch, code):
    """The card choice is neither offered nor taken, saved or new, by the read and by each statement on its own."""
    from tests import test_a2a_rail_card_choice as choice
    from services.payment_orchestration import purchase_consent
    monkeypatch.setenv(ledger.CARD_PICKER_ENABLED_ENV, "1")
    monkeypatch.setenv(purchase_consent.GATE_ENV, "1")
    for order_id in (None, "vic:ord_1"):
        pid = await choice._waiting(choice.OLDER, choice.NEWEST)
        text = (await choice._choice(pid))["options_text"]
        await database.execute("UPDATE a2a_rail_purchases SET last_error_code = :c, order_id = :o WHERE id = :i",
                               {"c": code, "o": order_id, "i": pid})
        before = await _row(pid)
        assert await choice._choice(pid) is None
        assert await ledger.confirm_card_choice(pid, choice.AGENT, choice.OWNER, method_id="pm_newest", options_text=text) is None
        assert await ledger.request_new_card(pid, choice.AGENT, choice.OWNER) is None
        assert await _row(pid) == before
        # The same row without the park is taken: nothing else refused it.
        await database.execute("UPDATE a2a_rail_purchases SET last_error_code = 'card_choice_required' WHERE id = :i", {"i": pid})
        assert await choice._choice(pid) is not None
        assert await ledger.confirm_card_choice(pid, choice.AGENT, choice.OWNER, method_id="pm_newest", options_text=text) is not None


async def test_a_crashed_write_offers_no_card_and_a_row_parked_on_money_confirms_no_new_one(monkeypatch):
    from tests import test_a2a_rail_card_choice as choice
    from services.payment_orchestration import purchase_consent
    monkeypatch.setenv(ledger.CARD_PICKER_ENABLED_ENV, "1")
    monkeypatch.setenv(purchase_consent.GATE_ENV, "1")
    pid = await choice._waiting(choice.OLDER, choice.NEWEST)
    for code in ("worker_error", HELD):
        await database.execute("UPDATE a2a_rail_purchases SET pending_write = :w, last_error_code = :c WHERE id = :i",
                               {"w": ADD, "c": code, "i": pid})
        assert await choice._choice(pid) is None, code
    await database.execute("UPDATE a2a_rail_purchases SET pending_write = NULL, last_error_code = 'worker_error' WHERE id = :i", {"i": pid})
    assert await choice._choice(pid) is not None  # a crash that left no write is retried: still the buyer's
    asked = await ledger.request_new_card(pid, choice.AGENT, choice.OWNER)
    assert asked is not None
    sets = ("state = 'needs_payment_method', payment_method_id = 'pm_new', claimed_by = :w, claimed_at = CURRENT_TIMESTAMP, "
            "last_error_code = :c")
    for code, taken in (("bound_sent:1:money_result_seen", False), ("money_result_seen", False), ("bound_sent:1", True)):
        await database.execute(f"UPDATE a2a_rail_purchases SET {sets} WHERE id = :i", {"w": W, "c": code, "i": pid})
        assert (await ledger.confirm_new_card_as_holder(pid, W, method_id="pm_new") is not None) is taken, code


@pytest.mark.parametrize("state,write,code", [
    ("opened", None, "worker_error"), ("quoting", None, "worker_error"), ("opened", ADD, "outcome_unknown:timeout"),
    ("awaiting_authorization", "payment.visa-action-required#paid", "paid_sent:1:visa"), ("paying", None, "checkout_placing"),
    ("failed", None, "money_result_seen"), ("expired", ADD, "worker_error"), ("opened", None, None)])
async def test_list_held_lists_nothing_else(state, write, code):
    await _crashed(state, write, code)
    assert await _list_held() == []


async def test_list_held_is_a_read_and_keeps_its_limit():
    pids = [await _crashed("quoting", "payment.token-setup#submit", "worker_error") for _ in range(3)]
    before = [await _row(p) for p in pids]
    assert len(await _list_held("--limit", "2")) == 2 and len(await _list_held()) == 3
    assert [await _row(p) for p in pids] == before


# ── a held row offers the buyer no step, on any read ─────────────────────────────────────────

PAGE = "https://rail-dev.test/approve?t=1"
STEP_KEYS = ("hosted_url", "hosted_url_expires_at", "card_consent_required", "shipping_address_required", "card_choice_required", "buyer_step")
PARENT = {"id": "pp_" + "0" * 24, "rail": "a2a", "executor": "rail_managed"}


async def _page_row(state, write, code, **columns):
    kind = {"needs_payment_method": "card_binding", "awaiting_authorization": "approval"}[state]
    pid = await _crashed(state, write, code, **{"buyer_action_kind": kind, "buyer_action_url": PAGE, **columns})
    await _ago("buyer_action_expires_at", -900, purchase_id=pid)
    return pid


async def _body(pid):
    from services.payment_orchestration import purchase_view
    detail = await a2a_purchase_view.owner_view(purchase_id=pid, agent_id="agent_w", agent_user_ref_hash="h" * 64)
    return purchase_view.unified_body({**PARENT, "rail_purchase_id": pid}, detail)


@pytest.fixture
def page_host(monkeypatch):
    import hashlib
    monkeypatch.setenv(a2a_purchase_view.HOSTED_HOSTS_ENV, hashlib.sha256(b"rail-dev.test").hexdigest())


PAGE_ROWS = [("needs_payment_method", BOUND, "bound_sent:1:"), ("awaiting_authorization", worker.CHECKOUT_RELAY_PAID_ACTION, "paid_sent:1:visa:"),
             ("awaiting_authorization", "payment.visa-action-required#paid", "paid_sent:1:visa:")]


@pytest.mark.parametrize("gate", ["", "1"])
@pytest.mark.parametrize("state,write,prefix", PAGE_ROWS, ids=[r[1] for r in PAGE_ROWS])
async def test_the_read_offers_no_step_from_the_crash_on(monkeypatch, page_host, gate, state, write, prefix):
    from services.payment_orchestration import purchase_consent
    monkeypatch.setenv(purchase_consent.GATE_ENV, gate)
    if gate:
        monkeypatch.setattr(purchase_consent, "gate", _no_gate)
    for code in ("worker_error", HELD, "money_result_seen"):
        pid = await _page_row(state, write, prefix + code)
        body = await _body(pid)
        assert "next_action" not in body and not set(STEP_KEYS) & set(body["detail"]), code
        assert "rail-dev.test" not in str(body) and body["poll_after_seconds"] is not None and body["rail_state"] == state
    # The same row with nothing of the kind: its step, as ever.
    pid = await _page_row(state, write, (prefix + "x").rstrip("x").rstrip(":"))
    assert (await _body(pid))["next_action"]["url"] == PAGE


async def _no_gate(detail, **_):
    """The gate's own work is not what is tested here: what it is given is."""
    return dict(detail)


async def test_a_crash_that_left_no_write_keeps_its_step(page_host):
    pid = await _page_row("awaiting_authorization", None, "paid_sent:0:visa:worker_error")
    assert (await _body(pid))["next_action"]["url"] == PAGE


async def test_a_vic_order_keeps_its_step(page_host):
    pid = await _page_row("awaiting_authorization", worker.VIC_AUTHORIZATION, "worker_error", order_id="vic:ord_1")
    assert (await _body(pid))["next_action"]["url"] == PAGE


@pytest.mark.parametrize("order,write,code,parked", [
    ("vic:ord_1", None, "money_result_seen", "money_result_parked"),
    ("vic:ord_1", worker.VIC_AUTHORIZATION, "money_result_seen", "money_result_parked"),
    (None, worker.VIC_SUBMIT, "worker_error", "pending_write_unreconcilable"),
    (None, worker.VIC_AUTHORIZATION, "worker_error", "pending_write_unreconcilable"),
])
async def test_a_vic_purchase_parked_by_the_worker_has_no_buyer_step(page_host, order, write, code, parked):
    # A stale approval page used to survive even when the worker refuses to act.
    pid = await _page_row("awaiting_authorization", write, code, order_id=order)
    rail = Rail()
    before = await _body(pid)
    assert await _step(rail, pid) == parked and not rail.sent
    for body in (before, await _body(pid)):
        assert body["reconciliation_required"] and body["retry_allowed"] is False
        assert "next_action" not in body and PAGE not in str(body)


async def test_the_address_the_consent_and_the_card_choice_are_not_offered_either(monkeypatch):
    from datetime import datetime, timedelta, timezone
    soon = datetime.now(timezone.utc) + timedelta(minutes=10)
    monkeypatch.setattr(a2a_purchase_view.a2a_shipping_address, "awaits_contact", lambda row, now: True)
    monkeypatch.setattr(a2a_purchase_view, "card_choice_waits", lambda row, now: True)
    monkeypatch.setattr(a2a_purchase_view.purchase_consent, "gate_on", lambda: True)
    row = {"id": "ap_" + "0" * 24, "state": "needs_payment_method", "buyer_action_expires_at": soon, "pending_write": ADD}
    offered = {"shipping_address_required", "card_choice_required", "card_consent_required"}
    assert offered <= set(a2a_purchase_view.build_view({**row, "last_error_code": "card_consent_required:1"}))
    for code in ("card_consent_required:1:worker_error", "card_consent_required:1:" + HELD):
        assert not offered & set(a2a_purchase_view.build_view({**row, "last_error_code": code}))


async def test_a_replayed_create_offers_no_step(page_host):
    """The door answers a replay from the same view (both its open and its dark replay)."""
    import json
    import routes.agent_commerce_purchases as door
    pid = await _page_row("awaiting_authorization", worker.CHECKOUT_RELAY_PAID_ACTION, "paid_sent:1:visa:worker_error")
    dark = await door._replay_while_dark(pid, item_source="cart_link", agent_id="agent_w", owner="h" * 64)
    assert dark.status_code == 202 and "rail-dev.test" not in dark.body.decode() and "next_action" not in json.loads(dark.body)
    view = await a2a_purchase_view.owner_view(purchase_id=pid, agent_id="agent_w", agent_user_ref_hash="h" * 64)
    again = door._a2a_accepted_from_view(pid, view)
    assert "rail-dev.test" not in again.body.decode() and "next_action" not in json.loads(again.body)


async def test_no_event_tells_the_agent_to_act_on_it(monkeypatch, page_host):
    from services.payment_orchestration import purchase_events
    told, skipped = [], []

    async def record(**kw):
        told.append(kw)

    async def skip(parent, rail_state, state, event_type, why):
        skipped.append((event_type, why))
    monkeypatch.setattr(purchase_events.events_db, "record_event", record)
    monkeypatch.setattr(purchase_events, "_record_skip", skip)
    for code, want in (("paid_sent:1:visa", False), ("paid_sent:1:visa:worker_error", True), ("paid_sent:1:visa:" + HELD, True)):
        pid = await _page_row("awaiting_authorization", worker.CHECKOUT_RELAY_PAID_ACTION, code)
        outcome = await purchase_events._detect_one({**PARENT, "rail_purchase_id": pid, "agent_id": "agent_w", "agent_user_ref_hash": "h" * 64,
                                                     "rail_state": "awaiting_authorization", "no_page": False})
        assert (outcome == "no_action") is want, code
    assert len(told) == 1 and skipped == [("purchase.action_required", "no_action")] * 2
    assert "rail-dev.test" not in str(skipped)


@pytest.mark.parametrize("row,held", [
    ({}, False), ({"last_error_code": None, "pending_write": None}, False), ({"last_error_code": "worker_error"}, False),
    ({"last_error_code": "worker_error", "pending_write": ADD}, True), ({"last_error_code": "worker_error:x", "pending_write": ADD}, False),
    ({"last_error_code": "not_worker_error", "pending_write": ADD}, False), ({"last_error_code": "money_result_seen"}, True),
    ({"last_error_code": "paid_sent:1:await:money_result_seen"}, True), ({"last_error_code": "no_money_result_seen"}, False),
    ({"last_error_code": "worker_error", "pending_write": "vic.order#submit"}, False),
    ({"last_error_code": "money_result_seen", "order_id": "vic:1"}, False)])
def test_the_rule(row, held):
    assert ledger.unread_hold(row) is held

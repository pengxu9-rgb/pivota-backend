"""With the consent gate on, a locked A2A purchase sends the rail nothing for its token, and asks for no new card, before the
buyer accepted the approval's terms (db/a2a_rail_ledger.mark_pending_write_with_approval_consent), through the REAL A2A client
against the worker tests' fake rail. The gate on with the card picker off ends the purchase instead; with the picker on the
consent is always there, so nothing changes: pinned through the real routes. The _postgres file runs these on Postgres.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
import db.a2a_rail_ledger as ledger  # noqa: E402
import db.agent_purchase_consents as consents_db  # noqa: E402
from services.payment_orchestration import a2a_rail_worker as worker, purchase_consent  # noqa: E402

import tests.test_a2a_rail_worker as base  # noqa: E402
from tests.test_a2a_rail_worker import (  # noqa: E402,F401
    ACTIVE, ADD_PAGE, ADDRESS, EMAIL, VISA, W, Rail, _ago, _claim, _client, _db, _methods, _open, _row, _step, _visa_page,
    token_step_on,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")

AGENT, OWNER = "agent_w", "h" * 64
VIEW, SETUP, SELECT, ADD = ("payment.method-view#submit", "payment.token-setup#submit", "payment.method-list#select-method",
                            "payment.method-add#submit")
UNIONPAY = {**VISA, "id": "pm_up", "payment_brand": "unionpay"}


@pytest.fixture(autouse=True)
async def gate_on_picker_off(monkeypatch, _db):  # noqa: F811
    monkeypatch.setenv(purchase_consent.GATE_ENV, "1")
    monkeypatch.delenv(ledger.CARD_PICKER_ENABLED_ENV, raising=False)
    await database.execute("DELETE FROM agent_purchase_consents")
    yield
    await database.execute("DELETE FROM agent_purchase_consents")


async def _locked(method=VISA):
    """A purchase that was past its first step when the settings changed: opened and locked with the gate off."""
    with pytest.MonkeyPatch.context() as before:
        before.delenv(purchase_consent.GATE_ENV, raising=False)
        return await base._locked(method)


async def _consent(pid, *, step="approval", epoch=None, rail="a2a", agent=AGENT):
    await consents_db.record(
        rail=rail, rail_purchase_id=pid, agent_id=agent, step=step,
        approval_epoch=purchase_consent.approval_epoch("a2a", step) if epoch is None else epoch, terms_version="t",
        privacy_version="p", terms_url="https://legal.example/t", privacy_url="https://legal.example/p",
        offer_issued_at=datetime.now(timezone.utc))


def _rail(method=VISA):
    return Rail().on(VIEW, _methods(method)).on(SETUP, _visa_page()).on(ADD, ADD_PAGE)


@pytest.mark.parametrize("method", [VISA, UNIONPAY, {**VISA, "payment_brand": "mastercard"}])
async def test_without_the_approvals_terms_nothing_is_asked_for_and_the_purchase_ends(method):
    pid = await _locked(method)
    rail = _rail(method)
    assert await _step(rail, pid) == "failed"
    assert rail.actions() == [VIEW]  # the card read alone
    assert EMAIL not in repr(rail.sent) and "recipient" not in repr(rail.sent)
    row = await _row(pid)
    assert (row["state"], row["last_error_code"]) == ("failed", worker.APPROVAL_CONSENT_MISSING)
    assert worker.APPROVAL_CONSENT_MISSING == "approval_consent_missing"  # the gateway's list has this word
    # "Nothing was ordered", from the row itself: no token, no page, no checkout task, no write left, the contact gone.
    assert (row["payment_token_id"], row["buyer_action_url"], row["checkout_task_id"], row["merchant_order_id"],
            row["pending_write"], row["buyer_email"], row["shipping_address"]) == (None,) * 7


@pytest.mark.parametrize("method", [VISA, UNIONPAY])
async def test_with_them_the_request_goes_out_as_before(method):
    pid = await _locked(method)
    await _consent(pid)
    rail = _rail(method)
    assert await _step(rail, pid) == "approval_page_issued" and rail.actions() == [VIEW, SETUP]
    [(key, payload, pending)] = [s for s in rail.sent if s[0] == SETUP]
    assert pending == key  # write-ahead
    assert ("recipient_account" in payload) == (method is UNIONPAY)


@pytest.mark.parametrize("other", [
    dict(step="card_binding"), dict(step="shipping_address"), dict(step="card_binding", epoch=1),
    dict(step="shipping_address", epoch=1), dict(epoch=0), dict(epoch=2), dict(rail="reap"), dict(pid=True)])
async def test_another_consent_is_not_this_one(other):
    pid = await _locked()
    if other.pop("pid", None):
        await _consent((await _open())["id"])
    else:
        await _consent(pid, **other)
    rail = _rail()
    assert await _step(rail, pid) == "failed" and rail.actions() == [VIEW]


@pytest.mark.parametrize("epoch", [2, 7])
async def test_the_epoch_is_the_consent_writes_own_function(monkeypatch, epoch):
    """1 on both rails until something writes the A2A re-quote edge (purchase_consent.approval_epoch): when it moves, the
    write-ahead moves with it, because it is the same function the consent write and the reads ask."""
    monkeypatch.setattr(purchase_consent, "approval_epoch", lambda rail, step: epoch if step == "approval" else 0)
    pid = await _locked()
    await _consent(pid, epoch=1)
    rail = _rail()
    assert await _step(rail, pid) == "failed" and rail.actions() == [VIEW]
    pid = await _locked()
    await _consent(pid, epoch=epoch)
    rail = _rail()
    assert await _step(rail, pid) == "approval_page_issued" and rail.actions() == [VIEW, SETUP]


async def test_a_card_adopted_from_the_wait_sends_nothing_without_the_approval(monkeypatch):
    """A waiting purchase, a payer-named card turns up ACTIVE, the order is locked: no approval at all."""
    monkeypatch.setenv(ledger.CARD_PICKER_ENABLED_ENV, "1")
    pid = (await _open())["id"]
    assert await _step(Rail().on(VIEW, _methods()), pid) == ledger.CARD_CONSENT_REQUIRED
    rail = Rail().on(VIEW, _methods(UNIONPAY))
    assert await _step(rail, pid) == ledger.CARD_CONSENT_REQUIRED and rail.actions() == []  # not even looked for
    await _consent(pid, step="card_binding")  # the card step's terms only
    assert await _step(Rail().on(VIEW, _methods(UNIONPAY)), pid) == "method_ready"
    await database.execute("UPDATE a2a_rail_purchases SET order_id = 'pvt-x', quoted_total_minor = 5149 WHERE id = :i", {"i": pid})
    monkeypatch.delenv(ledger.CARD_PICKER_ENABLED_ENV)  # turned off under it
    rail = _rail(UNIONPAY)
    assert await _step(rail, pid) == "failed" and rail.actions() == [VIEW] and EMAIL not in repr(rail.sent)


async def test_the_pickers_second_request_is_guarded_too():
    pid = await _locked()
    await _consent(pid)
    rail = Rail().on(VIEW, _methods(VISA)).on(SETUP, _methods(VISA)).on(SELECT, _visa_page())
    assert await _step(rail, pid) == "approval_page_issued" and rail.actions() == [VIEW, SETUP, SELECT]
    # The consent cannot go away (the table is insert-only); if it ever did, the second request is not sent.
    pid = await _locked()
    await _consent(pid)

    class Gone(Rail):
        pass
    rail = Gone().on(VIEW, _methods(VISA)).on(SETUP, _methods(VISA)).on(SELECT, _visa_page())
    real, calls = ledger.mark_pending_write_with_approval_consent, []

    async def once(*a, **k):
        calls.append(a)
        if len(calls) == 2:
            await database.execute("DELETE FROM agent_purchase_consents WHERE rail_purchase_id = :i", {"i": pid})
        return await real(*a, **k)
    ledger.mark_pending_write_with_approval_consent = once
    try:
        assert await _step(rail, pid) == "failed"
    finally:
        ledger.mark_pending_write_with_approval_consent = real
    assert rail.actions() == [VIEW, SETUP] and (await _row(pid))["last_error_code"] == worker.APPROVAL_CONSENT_MISSING


async def test_a_new_card_from_the_choice_needs_the_approval_in_its_own_statement(monkeypatch):
    monkeypatch.setenv(ledger.CARD_PICKER_ENABLED_ENV, "1")
    for consented in (False, True):
        pid = await _locked()
        assert await _step(Rail().on(VIEW, _methods(VISA)), pid) == worker.CARD_CHOICE_REQUIRED
        assert await ledger.request_new_card(pid, AGENT, OWNER) is not None
        if consented:
            await _consent(pid)
        rail = _rail()
        out = await _step(rail, pid)
        if consented:
            assert out == "binding_page_issued" and rail.actions() == [ADD]
        else:
            assert out == "failed" and rail.actions() == [] and EMAIL not in repr(rail.sent)
            assert (await _row(pid))["last_error_code"] == worker.APPROVAL_CONSENT_MISSING


async def test_the_gate_off_marks_as_before_and_reads_no_consent(monkeypatch):
    monkeypatch.delenv(purchase_consent.GATE_ENV)

    async def never(*a, **k):
        raise AssertionError("the gate is off")
    monkeypatch.setattr(ledger, "mark_pending_write_with_approval_consent", never)
    pid = await _locked(UNIONPAY)
    rail = _rail(UNIONPAY)
    assert await _step(rail, pid) == "approval_page_issued" and rail.actions() == [VIEW, SETUP]


@pytest.mark.parametrize("gate", ["", "1"])
async def test_a_worker_that_lost_the_row_ends_nothing(gate, monkeypatch):
    monkeypatch.setenv(purchase_consent.GATE_ENV, gate)
    pid = await _locked()
    await _claim(pid)
    row = await _row(pid)
    await database.execute("UPDATE a2a_rail_purchases SET claimed_by = 'a2aw_other' WHERE id = :i", {"i": pid})
    rail = _rail()
    assert await worker.step(_client(rail), row, W) == "lost" and SETUP not in rail.actions()
    assert (await _row(pid))["state"] == "quoting"


# ── the gate on, the picker off: nothing is asked of anybody ─────────────────────────────────


@pytest.mark.parametrize("cards", [[], [ACTIVE], [UNIONPAY]])
async def test_a_new_purchase_ends_at_its_first_step_with_no_rail_call_at_all(cards):
    pid = (await _open(shipping_address=ADDRESS))["id"]
    rail = Rail().on(VIEW, _methods(*cards))
    assert await _step(rail, pid) == "failed" and rail.actions() == [] and rail.sent == []
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["buyer_email"], row["shipping_address"], row["payment_token_id"],
            row["card_network"], row["card_last4"], row["card_method_id"]) == (
        "failed", worker.APPROVAL_CONSENT_MISSING, None, None, None, None, None, None)


async def test_a_wait_whose_picker_went_off_ends_before_anybody_types_a_card(monkeypatch):
    monkeypatch.setenv(ledger.CARD_PICKER_ENABLED_ENV, "1")
    for consented in (False, True):
        pid = (await _open(shipping_address=ADDRESS))["id"]
        assert await _step(Rail().on(VIEW, _methods()), pid) == ledger.CARD_CONSENT_REQUIRED
        if consented:
            await _consent(pid, step="card_binding")
        with monkeypatch.context() as off:
            off.delenv(ledger.CARD_PICKER_ENABLED_ENV)
            rail = Rail()
            assert await _step(rail, pid) == "failed" and rail.actions() == []
        row = await _row(pid)
        assert (row["last_error_code"], row["buyer_email"]) == (worker.APPROVAL_CONSENT_MISSING, None)


async def test_a_purchase_past_the_wait_is_not_ended_where_it_stands(monkeypatch):
    """Its card page is out (the buyer accepted, and its email went with it): it goes on being read."""
    monkeypatch.setenv(ledger.CARD_PICKER_ENABLED_ENV, "1")
    pid = (await _open(shipping_address=ADDRESS))["id"]
    await _step(Rail().on(VIEW, _methods()), pid)
    await _consent(pid, step="card_binding")
    assert await _step(Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE), pid) == "binding_page_issued"
    monkeypatch.delenv(ledger.CARD_PICKER_ENABLED_ENV)
    rail = Rail().on(VIEW, _methods())
    assert await _step(rail, pid) == "waiting_on_buyer" and rail.actions() == [VIEW]
    row = await _row(pid)
    assert (row["state"], row["buyer_action_kind"]) == ("needs_payment_method", "card_binding")


async def test_a_wait_with_its_request_out_is_not_ended_by_the_settings(monkeypatch):
    monkeypatch.setenv(ledger.CARD_PICKER_ENABLED_ENV, "1")
    pid = (await _open(shipping_address=ADDRESS))["id"]
    await _step(Rail().on(VIEW, _methods()), pid)
    await _consent(pid, step="card_binding")
    await _step(Rail().on(VIEW, _methods()).on(ADD, httpx.ConnectTimeout("x")), pid)
    monkeypatch.delenv(ledger.CARD_PICKER_ENABLED_ENV)
    rail = Rail().on(VIEW, _methods())
    assert await _step(rail, pid) == "reconciled" and rail.actions() == [VIEW]  # read first
    assert await _step(Rail(), pid) == "failed"


async def test_the_whole_path_from_the_first_step_never_sends_a_contact():
    """From the door's row to the end, polled as the worker does, whatever the rail would answer: no call carries the buyer."""
    sent = []
    for cards in ([], [UNIONPAY]):
        pid = (await _open(shipping_address=ADDRESS))["id"]
        for _ in range(4):
            await _ago("next_poll_at", 1, purchase_id=pid)
            rail = Rail().on(VIEW, _methods(*cards)).on(ADD, ADD_PAGE).on(SETUP, _visa_page())
            await worker.run_tick(_client(rail), W)
            sent += rail.sent
        assert (await _row(pid))["last_error_code"] == worker.APPROVAL_CONSENT_MISSING
    assert sent == []


@pytest.mark.parametrize("consented", [False, True])
async def test_the_paying_card_is_written_only_once_the_approval_is_known(consented):
    pid = await _locked()
    if consented:
        await _consent(pid)
    await _step(_rail(), pid)
    row = await _row(pid)
    assert (row["card_network"], row["card_last4"], row["card_method_id"]) == (
        ("visa", VISA["last4"], VISA["id"]) if consented else (None, None, None))


# ── an acceptance between the two statements ─────────────────────────────────────────────────


async def test_an_acceptance_that_lands_after_the_check_is_used_at_the_next_poll(monkeypatch):
    pid = await _locked()
    real = ledger.mark_pending_write_with_approval_consent

    async def late(*a, **k):
        row = await real(*a, **k)
        await _consent(pid)
        return row
    with monkeypatch.context() as m:
        m.setattr(ledger, "mark_pending_write_with_approval_consent", late)
        rail = _rail()
        assert await _step(rail, pid) == "lost" and rail.actions() == [VIEW]
    row = await _row(pid)
    assert (row["state"], row["pending_write"], row["claimed_by"], row["buyer_email"]) == ("quoting", None, None, EMAIL)
    assert row["next_poll_at"].replace(tzinfo=timezone.utc) <= datetime.now(timezone.utc) + timedelta(seconds=1)
    rail = _rail()
    assert await _step(rail, pid) == "approval_page_issued" and rail.actions() == [VIEW, SETUP]


async def _end(pid, *, worker_id=W, epoch=1, code="approval_consent_missing"):
    return await ledger.end_without_approval_consent_as_holder(pid, worker_id, code=code, epoch=epoch)


async def test_the_ending_is_the_transitions_own_shape():
    ended = []
    for by_statement in (True, False):
        pid = await _locked()
        await _claim(pid)
        if by_statement:
            assert await _end(pid) is not None
        else:
            assert await ledger.transition_as_holder(pid, W, from_states=["quoting"], to_state="failed",
                                                     last_error_code="approval_consent_missing")
        row = await _row(pid)
        ended.append({k: (v is not None if k.endswith("_at") else v) for k, v in row.items()
                      if k not in ("id", "member_id", "created_at", "consented_at", "updated_at")})
    assert ended[0] == ended[1]


async def test_the_ending_clears_a_page_and_stamps_when_it_ended():
    from tests.test_a2a_rail_worker import _ago as ago
    pid = await _locked()
    await _claim(pid)
    await ago("state_entered_at", 3600, purchase_id=pid)
    await database.execute(
        "UPDATE a2a_rail_purchases SET buyer_action_kind = 'approval', buyer_action_url = 'https://x.example/p', "
        "buyer_action_expires_at = created_at WHERE id = :i", {"i": pid})
    row = await _end(pid)
    assert (row["buyer_action_kind"], row["buyer_action_url"], row["buyer_action_expires_at"]) == (None, None, None)
    for column in ("state_entered_at", "terminal_at"):
        at = row[column] if row[column].tzinfo else row[column].replace(tzinfo=timezone.utc)
        assert abs((datetime.now(timezone.utc) - at).total_seconds()) < 60, column


async def test_the_ending_refuses_a_row_it_is_not_for():
    pid = await _locked()
    assert await _end(pid) is None  # not claimed
    await _claim(pid)
    assert await _end(pid, worker_id="a2aw_other") is None
    before = await _row(pid)
    for column, value in (("pending_write", SETUP), ("payment_token_id", "tok_x"), *[
            ("state", s) for s in sorted(ledger.PURCHASE_STATES - {"quoting"})]):
        await database.execute(f"UPDATE a2a_rail_purchases SET {column} = :v WHERE id = :i", {"v": value, "i": pid})
        assert await _end(pid) is None
        await database.execute(f"UPDATE a2a_rail_purchases SET {column} = :v WHERE id = :i", {"v": before[column], "i": pid})
    await _consent(pid)
    assert await _end(pid) is None and await _row(pid) == before  # accepted: nothing ends it
    assert await _end(pid, epoch=2) is not None  # another approval's consent is not this one's


@pytest.mark.parametrize("other", [dict(step="card_binding"), dict(step="card_binding", epoch=1), dict(epoch=0), dict(rail="reap")])
async def test_only_this_purchases_own_approval_keeps_it(other):
    pid = await _locked()
    await _claim(pid)
    await _consent(pid, **other)
    assert await _end(pid) is not None


async def test_another_purchases_approval_does_not_keep_it():
    pid = await _locked()
    await _consent((await _open())["id"])
    await _claim(pid)
    assert await _end(pid) is not None


# ── the statement ────────────────────────────────────────────────────────────────────────────


async def _mark(pid, *, worker_id=W, action=SETUP, epoch=1):
    return await ledger.mark_pending_write_with_approval_consent(pid, worker_id, action, epoch=epoch)


@pytest.mark.parametrize("statement", ["mark", "end"])
async def test_each_statement_touches_its_own_row_only(statement):
    """Two purchases held by one worker, in the same state, alike in everything but the id."""
    pid, other = await _locked(), await _locked()
    for p in (pid, other):
        if statement == "mark":
            await _consent(p)
        await _ago("next_poll_at", 1, purchase_id=p)
    await ledger.claim_due_purchases(W, limit=50)
    assert [(await _row(p))["claimed_by"] for p in (pid, other)] == [W, W]
    before = await _row(other)
    assert await (_mark if statement == "mark" else _end)(pid) is not None
    assert await _row(other) == before and (await _row(pid)) != before


async def test_the_mark_needs_the_holder_no_pending_write_and_the_consent_and_stamps_its_time():
    pid = await _locked()
    await _consent(pid)
    assert await _mark(pid) is None  # not claimed
    await _claim(pid)
    assert await _mark(pid, worker_id="a2aw_other") is None
    assert await _mark(pid, epoch=2) is None
    before = await _row(pid)
    marked = await _mark(pid)
    assert marked["pending_write"] == SETUP
    assert abs((marked["pending_write_at"].replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)).total_seconds()) < 5
    assert {k: v for k, v in marked.items() if k not in ("pending_write", "pending_write_at", "updated_at")} == {
        k: v for k, v in before.items() if k not in ("pending_write", "pending_write_at", "updated_at")}
    assert await _mark(pid) is None  # one at a time


@pytest.mark.parametrize("state", sorted(ledger.PURCHASE_STATES - {"quoting"}))
async def test_the_mark_is_for_a_locked_purchase_only(state):
    pid = await _locked()
    await _consent(pid)
    await _claim(pid)
    await database.execute("UPDATE a2a_rail_purchases SET state = :s WHERE id = :i", {"s": state, "i": pid})
    before = await _row(pid)
    assert await _mark(pid) is None and await _row(pid) == before


# ── the picker on: unchanged, through the real routes ────────────────────────────────────────


async def test_every_way_the_picker_records_a_choice_has_the_consent_the_write_ahead_asks_for(monkeypatch):
    """The card-choice POST refuses without the approval consent and records nothing; with it, the worker's next step asks
    for exactly what it asked for before the write-ahead required anything. If a way to a confirmed card without the
    consent ever exists, the purchase fails here instead of sending."""
    monkeypatch.setenv(ledger.CARD_PICKER_ENABLED_ENV, "1")
    seen = {}
    real = ledger.mark_pending_write_with_approval_consent

    async def spy(*a, **k):
        row = await real(*a, **k)
        seen[a[2]] = row is not None
        return row
    monkeypatch.setattr(ledger, "mark_pending_write_with_approval_consent", spy)
    for new_card in (False, True):
        pid = await _locked()
        assert await _step(Rail().on(VIEW, _methods(VISA)), pid) == worker.CARD_CHOICE_REQUIRED
        choice = await ledger.get_card_choice_for_owner(pid, AGENT, OWNER)
        snapshot = await purchase_consent.snapshot(AGENT, [("a2a", pid)])
        step = purchase_consent.STEP_FOR_STATE["locking"]
        assert step == "approval" and not purchase_consent.satisfied(snapshot, "a2a", pid, step)  # what the route reads first
        await _consent(pid)
        assert purchase_consent.satisfied(await purchase_consent.snapshot(AGENT, [("a2a", pid)]), "a2a", pid, step)
        if new_card:
            assert await ledger.request_new_card(pid, AGENT, OWNER)
        else:
            assert await ledger.confirm_card_choice(pid, AGENT, OWNER, method_id="pm_visa", options_text=choice["options_text"])
        rail = _rail()
        out = await _step(rail, pid)
        assert (out, rail.actions()) == (("binding_page_issued", [ADD]) if new_card else ("approval_page_issued", [VIEW, SETUP]))
    assert seen == {SETUP: True, ADD: True}


def test_the_route_asks_for_exactly_the_consent_the_write_ahead_asks_for():
    import inspect
    from routes import agent_internal_commerce_purchases as internal
    source = inspect.getsource(internal.confirm_card_choice_for_gateway)
    check = source.index("purchase_consent.satisfied(consents, \"a2a\", rail_id, purchase_consent.STEP_FOR_STATE[\"locking\"])")
    for write in ("_record_new_card(", "_record_card_choice("):
        assert check < source.index(write)
    # Nothing else in the program records a choice.
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    for name in ("confirm_card_choice(", "request_new_card("):
        users = {str(p.relative_to(root)) for d in ("routes", "services", "jobs", "db", "scripts") for p in (root / d).rglob("*.py")
                 if name in p.read_text("utf-8")}
        assert users == {"routes/agent_internal_commerce_purchases.py", "db/a2a_rail_ledger.py"}


async def test_the_consent_lookups_agree_on_the_epoch():
    """`satisfied` (the routes, the views) and the write-ahead read the same key for the same purchase."""
    pid = await _locked()
    await _consent(pid)
    await _claim(pid)
    assert purchase_consent.satisfied(await purchase_consent.snapshot(AGENT, [("a2a", pid)]), "a2a", pid, "approval")
    assert await _mark(pid, epoch=purchase_consent.approval_epoch("a2a", "approval")) is not None
    assert httpx and timedelta and ACTIVE and _ago

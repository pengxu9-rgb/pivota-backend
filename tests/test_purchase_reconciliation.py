"""Held purchases through the real owner reads and stored action delivery guard, on SQLite."""

import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from test_agenpas_consent_gate import (  # noqa: E402,F401
    AGENT, DOOR, EMAIL, FUTURE, STREET, URLS, _a2a, _db, _env, _internal,
    _mounted, _no_network, _reap, _request, _pre_gate_deliveries, _CapturingHttp, gate,
    INTERNAL, READ_KEY, _post, _rows, _consent, _waiting, capture, _submit_address, _contact,
)
from db import agent_purchase_ledger as parents  # noqa: E402
from db.database import IS_POSTGRES, database  # noqa: E402
from services.payment_orchestration import (  # noqa: E402
    a2a_rail_worker as worker, purchase_consent, purchase_events, purchase_reconciliation as recovery,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="SQLite owner reads and event fixtures")


def _poll_only(body):
    for view in (body, body["detail"]):
        assert view["reconciliation_required"] is True and view["retry_allowed"] is False
        assert not view.get("contact_reentry_required")
        assert not ({"next_action", "hosted_url", "hosted_url_expires_at", "approval_deadline",
                     "consent", "buyer_step", "card_choice", "card_choice_required", "shipping_address_required",
                     "card_consent_required"} & view.keys())
    text = json.dumps(body)
    assert not any(value in text for value in (*URLS.values(), EMAIL, STREET, '"pending_write":', "agent_user_ref_hash"))


async def _approval(rail):
    if rail == "a2a":
        return await _a2a("awaiting_authorization", buyer_action_kind="approval",
                          buyer_action_url=URLS["A_approve"], buyer_action_expires_at=FUTURE)
    return await _reap("approval", "awaiting_approval", reap_checkout_id="co_test",
                       hosted_url=URLS["R_approve"], hosted_url_expires_at=FUTURE)


async def _hold(rail, rail_id):
    if rail == "a2a":
        await database.execute(
            "UPDATE a2a_rail_purchases SET last_error_code='paid_sent:1:visa:worker_error', "
            "pending_write='checkout.relay#paid' WHERE id=:id", {"id": rail_id})
    else:
        await database.execute(
            "UPDATE reap_agentic_purchases SET last_error_code='checkout_unresolvable:3:unreadable' "
            "WHERE id=:id", {"id": rail_id})


@pytest.mark.parametrize("rail", ["a2a", "reap"])
async def test_same_state_hold_suppresses_actions_on_every_live_read_and_detection(gate, rail):
    rid = await _approval(rail)
    initial = (await _request("GET", f"{DOOR}/{rid}")).json()
    assert initial["next_action"]["consent_required"]
    await _hold(rail, rid)
    single = (await _request("GET", f"{DOOR}/{rid}")).json()
    assert single["purchase_id"] == initial["purchase_id"]
    assert single["state"] == "awaiting_buyer_authorization"
    assert single["poll_after_seconds"] == initial["poll_after_seconds"]
    _poll_only(single)
    _poll_only((await _internal(rid)).json())
    assert (await _request("GET", DOOR)).json()["purchases"] == [single]
    assert "recorded" not in await purchase_events.detect()
    assert not await database.fetch_val("SELECT COUNT(*) FROM agent_purchase_events WHERE status='pending'")


@pytest.mark.parametrize("rail", ["a2a", "reap"])
async def test_already_queued_action_is_withheld_on_hold_even_with_consent_gate_off(rail):
    rid = await _approval(rail)
    original = (await _request("GET", f"{DOOR}/{rid}")).json()
    assert original["next_action"]["url"]
    assert await purchase_consent.gate_stored_payload(original, agent_id=AGENT) is original
    assert (await purchase_events.detect())["recorded"] == 1
    saved = json.loads(await database.fetch_val("SELECT payload FROM agent_purchase_events"))
    await _hold(rail, rid)
    _poll_only(await purchase_consent.gate_stored_payload(saved, agent_id=AGENT))
    assert saved["next_action"]["url"] == original["next_action"]["url"]
    assert "reconciliation_required" not in saved


async def test_unreadable_or_moved_action_never_replays_or_claims_a_hold(monkeypatch, caplog):
    rid = await _approval("a2a")
    payload = (await _request("GET", f"{DOOR}/{rid}")).json()
    await database.execute("UPDATE a2a_rail_purchases SET state='completed' WHERE id=:id", {"id": rid})
    moved = await recovery.recheck_stored_action(payload, agent_id=AGENT)
    other = await recovery.recheck_stored_action(payload, agent_id="agent_other")

    async def unavailable(*args):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(parents, "get_for_agent", unavailable)
    caplog.set_level("WARNING", logger=recovery.__name__)
    unread = await recovery.recheck_stored_action(payload, agent_id=AGENT)
    for view in (moved, other, unread):
        assert "next_action" not in view and "hosted_url" not in view["detail"]
        assert view["retry_allowed"] is False and "reconciliation_required" not in view
    # The failed owner read is logged, by exception type only: no purchase id, URL or exception text.
    [line] = [r.getMessage() for r in caplog.records if r.name == recovery.__name__]
    assert line.endswith("error_type=RuntimeError")
    assert not any(value in line for value in (rid, payload["purchase_id"], URLS["A_approve"], "unavailable"))


async def test_webhook_retry_drops_pre_hold_action_without_changing_the_event_id(monkeypatch):
    from services import agent_webhook_service as webhooks

    rid = await _approval("reap")
    uses = await _pre_gate_deliveries({"R_approve": rid}, monkeypatch)
    await _hold("reap", rid)
    assert (await webhooks.retry_delivery(AGENT, uses["retry"]))["status"] == "delivered"
    [envelope] = [json.loads(body) for body in _CapturingHttp.bodies]
    assert envelope["id"] == "evt_consent_1"
    _poll_only(envelope["data"])


async def test_payment_without_an_order_blocks_a_stale_challenge_but_a_terminal_read_clears_hold():
    rid = await _a2a("paying", buyer_action_kind="authenticate", buyer_action_url=URLS["A_3ds"],
                     buyer_action_expires_at=FUTURE)
    active = (await _request("GET", f"{DOOR}/{rid}")).json()
    assert active["next_action"]["kind"] == "authenticate" and "retry_allowed" not in active
    await database.execute("UPDATE a2a_rail_purchases SET last_error_code='checkout_payment_no_order' WHERE id=:id",
                           {"id": rid})
    held = (await _request("GET", f"{DOOR}/{rid}")).json()
    assert held["state"] == "placing"
    _poll_only(held)
    await database.execute("UPDATE a2a_rail_purchases SET state='completed', merchant_order_id='101' WHERE id=:id",
                           {"id": rid})
    done = (await _request("GET", f"{DOOR}/{rid}")).json()
    assert "reconciliation_required" not in done and done["order_reference"] == "101"


def test_hold_classification_follows_the_worker_and_does_not_turn_ordinary_reads_into_holds():
    for code in (*worker.held_checkout_codes(), *worker._VIC_HOLD_CODES, "money_result_seen",
                 "pending_write_unreconcilable", "vic_order_mismatch"):
        assert recovery.needs_reconciliation("a2a", {"state": "paying", "last_error_code": "prefix:" + code})
    assert not recovery.needs_reconciliation("a2a", {"state": "paying", "last_error_code": "worker_error"})
    assert not recovery.needs_reconciliation("a2a", {"state": "quoting", "pending_write": "payment.token-setup"})
    assert not recovery.needs_reconciliation("reap", {"state": "quoting", "dispatch_tracking_version": 1})
    assert not recovery.needs_reconciliation("reap", {"state": "processing", "reap_checkout_id": "co_test",
                                                     "last_error_code": "checkout_read_permanent:1:unreadable"})


@pytest.mark.parametrize("state,fields", [
    ("quoting", {"dispatch_tracking_version": None}),
    ("quoting", {"checkout_dispatch_key": "test_dispatch"}),
    ("awaiting_approval", {"dispatch_tracking_version": None}),
    ("processing", {"reap_checkout_id": "co_test", "last_error_code": "checkout_unresolvable:3:unreadable"}),
])
async def test_reap_dispatch_uncertainty_is_poll_only(state, fields):
    rid = await _reap("dispatch", state, **fields)
    _poll_only((await _request("GET", f"{DOOR}/{rid}")).json())


async def test_a_reap_checkout_being_created_right_now_is_not_told_as_a_hold():
    """Every purchase of this rail passes through it for some seconds: an agent that asks just then must not hear "do not
    retry, somebody looks into it". Only while a worker is at it, and only what is shown: a write takes the row as held."""
    now = datetime.now(timezone.utc)
    at = lambda seconds: (now - timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S")  # noqa: E731 - SQLite's own form
    sending = {"checkout_dispatch_key": "test_dispatch", "claimed_by": "worker-1", "claimed_at": at(20)}
    rid = await _reap("dispatch", "quoting", **sending)
    body = (await _request("GET", f"{DOOR}/{rid}")).json()
    for view in (body, body["detail"]):
        assert not {"reconciliation_required", "retry_allowed", "next_action"} & view.keys()
    assert (body["rail_state"], body["poll_after_seconds"]) == ("quoting", 5)
    assert body["detail"]["checkout_dispatch_state"] == "dispatch_started"
    row = dict(await database.fetch_one("SELECT * FROM reap_agentic_purchases WHERE id = :id", {"id": rid}))
    assert recovery.needs_reconciliation("reap", row)
    row["claimed_at"] = now - timedelta(seconds=20)
    assert recovery.create_in_flight(row) and not recovery.create_in_flight({**row, "claimed_by": None})

    for name, held in (("nobody_at_it", {"claimed_by": None, "claimed_at": None}),
                       ("its_worker_died", {"claimed_at": at(95)}),
                       ("legacy", {"dispatch_tracking_version": None}),
                       ("outcome_unknown", {"last_error_code": "checkout_dispatch_unresolved"}),
                       ("page_refused", {"last_error_code": "checkout_created_hosted_url_refused"})):
        rid = await _reap(name, "quoting", **{**sending, **held})
        _poll_only((await _request("GET", f"{DOOR}/{rid}")).json())


@pytest.mark.parametrize("rail", ["reap", "a2a"])
async def test_a_previously_offered_consent_cannot_be_recorded_during_a_hold(gate, rail):
    gate.setenv(purchase_consent.MIN_DWELL_ENV, "0")
    rid = await _approval(rail)
    assert (await _request("GET", f"{DOOR}/{rid}")).status_code == 200
    consent = (await _internal(rid)).json()["consent"]
    offer = consent["offer"]
    submission = {k: consent[k] for k in ("step", "terms_version", "privacy_version")}
    submission.update(offer_id=offer["id"], issued_at=offer["issued_at"])
    await _hold(rail, rid)
    response = await _post(rid, submission)
    assert response.status_code == 409 and "consent_stale" in response.text
    assert not await _rows()


@pytest.mark.parametrize("new_action", [
    {"buyer_action_url": None},
    {"buyer_action_url": URLS["A_approve"] + "x"},
    {"buyer_action_expires_at": "2000-01-01 00:00:00"},
])
async def test_queued_action_must_still_be_offered_in_the_same_state(new_action):
    rid = await _approval("a2a")
    original = (await _request("GET", f"{DOOR}/{rid}")).json()
    assert original["next_action"]["url"]
    field, value = next(iter(new_action.items()))
    await database.execute(f"UPDATE a2a_rail_purchases SET {field}=:value WHERE id=:id",
                           {"value": value, "id": rid})
    delivered = await purchase_consent.gate_stored_payload(original, agent_id=AGENT)
    assert "next_action" not in delivered and "hosted_url" not in delivered["detail"]
    assert delivered["retry_allowed"] is False and "reconciliation_required" not in delivered


async def test_previously_consenting_buyer_cannot_change_card_on_hold(gate):
    gate.setenv("AGENPAS_CARD_PICKER_ENABLED", "1")
    rid = await _a2a("quoting", payment_method_id="card_1", card_options=json.dumps([{"id": "card_1"}]),
                     buyer_action_expires_at=FUTURE, last_error_code="card_choice_required")
    await _consent({"card": rid}, "card", step="approval")
    await _request("GET", f"{DOOR}/{rid}")
    choice = (await _internal(rid)).json()["card_choice"]
    await database.execute("UPDATE a2a_rail_purchases SET last_error_code='pending_write_unreconcilable' "
                           "WHERE id=:id", {"id": rid})
    _poll_only((await _internal(rid)).json())
    for body in ({"handle": choice["cards"][0]["handle"]}, {"new_card": True}):
        reply = await _request("POST", f"{INTERNAL}/{rid}/card-choice", agent=False, json=body,
                               headers={"X-Internal-Key": READ_KEY, "X-Agenpas-Agent-Id": AGENT})
        assert reply.status_code == 409 and "card_choice_closed" in reply.text
    row = await database.fetch_one("SELECT card_confirmed_at, card_new_requested_at FROM a2a_rail_purchases "
                                   "WHERE id=:id", {"id": rid})
    assert row["card_confirmed_at"] is None and row["card_new_requested_at"] is None


async def test_held_purchase_does_not_accept_an_outstanding_shipping_form(capture):
    rid = await _waiting()
    await _consent({"shipping": rid}, "shipping", step="shipping_address")
    assert (await _internal(rid)).json()["next_action"]["kind"] == "shipping_address"
    await database.execute("UPDATE a2a_rail_purchases SET last_error_code='pending_write_unreconcilable' "
                           "WHERE id=:id", {"id": rid})
    _poll_only((await _internal(rid)).json())
    before = await _contact(rid)
    assert (await _submit_address(rid)).status_code == 409
    assert await _contact(rid) == before


def test_vic_specific_holds_still_block_the_authorization_step():
    assert recovery.needs_reconciliation("a2a", {
        "state": "quoting", "pending_write": worker.VIC_SUBMIT, "last_error_code": "worker_error"})
    row = {"state": "awaiting_authorization", "order_id": "vic:order", "pending_write": worker.VIC_AUTHORIZATION}
    assert not recovery.needs_reconciliation("a2a", {**row, "last_error_code": "worker_error"})
    for code in (*worker._VIC_HOLD_CODES, "vic_order_mismatch", "pending_write_unreconcilable", "money_result_seen"):
        assert recovery.needs_reconciliation("a2a", {**row, "last_error_code": code})


async def test_guard_fails_closed_for_missing_covered_rows_and_leaves_other_rails_alone(monkeypatch):
    from routes import agent_internal_commerce_purchases as internal

    for rail in ("a2a", "reap"):
        assert await internal._blocked_action(rail, "missing", AGENT, lock=False)

    async def unexpected(*args, **kwargs):
        pytest.fail("unrelated rail was sent through the A2A/Reap guard")

    monkeypatch.setattr(internal.action_guard, "action_guard", unexpected)
    monkeypatch.setattr(internal.a2a_ledger, "bound_lock_waits", unexpected)
    assert not await internal._blocked_action("shop_pay", "unrelated", AGENT)


#: A state the purchase can move to between the write's first read and its locked re-read. Neither is a hold,
#: so only the write's `expected_state` check can refuse it.
_MOVED_ON = {"a2a": "paying", "reap": "processing"}


@pytest.mark.parametrize("gated", [True, False], ids=["gate_on_locked", "gate_off_unlocked"])
@pytest.mark.parametrize("rail", ["a2a", "reap"])
async def test_a_state_change_between_the_first_read_and_the_locked_reread_refuses_the_consent(
        gate, monkeypatch, rail, gated):
    from routes import agent_internal_commerce_purchases as internal

    gate.setenv(purchase_consent.MIN_DWELL_ENV, "0")
    rid = await _approval(rail)
    assert (await _request("GET", f"{DOOR}/{rid}")).status_code == 200
    consent = (await _internal(rid)).json()["consent"]
    submission = {k: consent[k] for k in ("step", "terms_version", "privacy_version")}
    submission.update(offer_id=consent["offer"]["id"], issued_at=consent["offer"]["issued_at"])
    if not gated:
        gate.setenv(purchase_consent.GATE_ENV, "0")
    table = "a2a_rail_purchases" if rail == "a2a" else "reap_agentic_purchases"
    real_guard = internal.action_guard.action_guard
    rereads = []

    async def moved_before_the_reread(guard_rail, rail_id, agent_id, *, lock):
        # The rail moves on after the route's first read and before its guard re-reads (under the lock, gated).
        await database.execute(f"UPDATE {table} SET state = :s WHERE id = :id", {"s": _MOVED_ON[rail], "id": rail_id})
        guard = await real_guard(guard_rail, rail_id, agent_id, lock=lock)
        rereads.append((lock, guard["state"]))
        assert not recovery.needs_reconciliation(rail, guard)  # not a hold: the state check alone must refuse
        return guard

    monkeypatch.setattr(internal.action_guard, "action_guard", moved_before_the_reread)
    response = await _post(rid, submission)
    assert rereads == [(gated, _MOVED_ON[rail])]
    assert response.status_code == 409 and "consent_stale" in response.text
    assert not await _rows()

"""Held purchases through the real owner reads and stored action delivery guard, on SQLite."""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from test_agenpas_consent_gate import (  # noqa: E402,F401
    AGENT, DOOR, EMAIL, FUTURE, STREET, URLS, _a2a, _db, _env, _internal,
    _mounted, _no_network, _reap, _request, _pre_gate_deliveries, _CapturingHttp, gate,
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
                     "consent", "buyer_step", "card_choice_required", "shipping_address_required",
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


async def test_unreadable_or_moved_action_never_replays_or_claims_a_hold(monkeypatch):
    rid = await _approval("a2a")
    payload = (await _request("GET", f"{DOOR}/{rid}")).json()
    await database.execute("UPDATE a2a_rail_purchases SET state='completed' WHERE id=:id", {"id": rid})
    moved = await recovery.recheck_stored_action(payload, agent_id=AGENT)
    other = await recovery.recheck_stored_action(payload, agent_id="agent_other")

    async def unavailable(*args):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(parents, "get_for_agent", unavailable)
    unread = await recovery.recheck_stored_action(payload, agent_id=AGENT)
    for view in (moved, other, unread):
        assert "next_action" not in view and "hosted_url" not in view["detail"]
        assert view["retry_allowed"] is False and "reconciliation_required" not in view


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

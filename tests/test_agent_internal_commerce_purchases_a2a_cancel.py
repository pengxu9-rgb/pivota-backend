"""The AgenPas internal read's `can_cancel` and its cancel route on the A2A rail (AGENPAS_BUYER_CANCEL_ENABLED; the rule is
services/payment_orchestration/a2a_buyer_cancel, the statement db/a2a_rail_ledger.cancel_by_buyer).

On SQLite, over the REAL app, with the internal read's own fixtures.
"""

from __future__ import annotations

import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
import db.a2a_rail_ledger as a2a_ledger  # noqa: E402
from routes import agent_internal_commerce_purchases as internal_routes  # noqa: E402
from services.payment_orchestration import a2a_buyer_cancel  # noqa: E402

# The internal read's fixtures (autouse) and helpers; never a test function, so nothing is collected twice.
from tests.test_agent_internal_commerce_purchases import (  # noqa: E402,F401
    AGENT, EMAIL, INTERNAL, OTHER_AGENT, PUBLIC, STREET, _a2a, _db, _env, _get, _headers, _mounted, _no_network, _public, app,
)
from tests.test_agent_internal_commerce_purchases_a2a_card_choice import (  # noqa: E402
    _error, _handle, _post, _waiting,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; the statement runs on Postgres from its own file")


@pytest.fixture(autouse=True)
def cancel_on(monkeypatch):
    monkeypatch.setenv(a2a_buyer_cancel.ENABLED_ENV, "1")


async def _row(rail_id):
    return await a2a_ledger.get_purchase_internal(rail_id)


async def _set(rail_id, **columns):
    sets = ", ".join(f"{c} = :{c}" for c in columns)
    await database.execute(f"UPDATE a2a_rail_purchases SET {sets} WHERE id = :pid", {**columns, "pid": rail_id})


async def _cancel(rail_id, **headers):
    return await _post(f"{INTERNAL}/{rail_id}/cancel", headers=_headers(**headers), json={})


@pytest.mark.parametrize("state", ["opened", "needs_payment_method", "quoting", "awaiting_authorization"])
async def test_the_buyer_ends_an_unapproved_purchase_at_once(state, caplog):
    rail_id = await _a2a(state=state)
    assert (await _get(f"{INTERNAL}/{rail_id}", headers=_headers())).json()["can_cancel"] is True
    with caplog.at_level(logging.WARNING):
        resp = await _cancel(rail_id)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["state"], body["detail"]["last_error_code"]) == ("expired", "buyer_cancelled")
    assert "can_cancel" not in body and not (body.get("next_action") or {}).get("url")
    row = await _row(rail_id)
    assert (row["state"], row["buyer_email"], row["shipping_address"]) == ("expired", None, None)
    # The agent reads the same ending; the audit line names the purchase and nothing of the buyer.
    public = (await _public(f"{PUBLIC}/{rail_id}")).json()
    assert (public["state"], public["detail"]["last_error_code"]) == ("expired", "buyer_cancelled")
    assert "can_cancel" not in public
    [line] = [r.getMessage() for r in caplog.records if "buyer cancelled" in r.getMessage()]
    assert rail_id in line and f"from_state={state}" in line and EMAIL not in line and STREET not in line
    again = await _cancel(rail_id)  # a double tap, or a retry after a lost answer
    assert again.status_code == 200 and again.json() == body


async def test_the_parent_id_names_the_same_purchase():
    rail_id = await _a2a(state="quoting")
    parent = (await _get(f"{INTERNAL}/{rail_id}", headers=_headers())).json()["purchase_id"]
    assert (await _cancel(parent)).status_code == 200
    assert (await _row(rail_id))["last_error_code"] == "buyer_cancelled"


@pytest.mark.parametrize("columns", [
    {"state": "paying"}, {"state": "completed"}, {"state": "failed"}, {"state": "expired"},
    {"state": "awaiting_authorization", "last_error_code": "money_result_seen"},
    {"state": "awaiting_authorization", "order_id": "vic:ord_1"},
    {"state": "quoting", "last_error_code": "vic_limit_fence_held"},
])
async def test_a_payment_in_progress_a_held_or_an_ended_purchase_is_refused_and_unchanged(columns):
    rail_id = await _a2a(state="quoting")
    await _set(rail_id, **columns)
    before = await _row(rail_id)
    assert "can_cancel" not in (await _get(f"{INTERNAL}/{rail_id}", headers=_headers())).json()
    resp = await _cancel(rail_id)
    assert (resp.status_code, _error(resp)) == (409, "cancel_too_late")
    assert await _row(rail_id) == before


async def test_a_write_out_to_the_rail_reads_busy_and_then_the_same_request_ends_it():
    rail_id = await _a2a(state="quoting")
    await _set(rail_id, pending_write="payment.token-setup#submit")
    assert (await _get(f"{INTERNAL}/{rail_id}", headers=_headers())).json()["can_cancel"] is True
    resp = await _cancel(rail_id)
    assert (resp.status_code, _error(resp)) == (409, "purchase_busy")
    assert (await _row(rail_id))["state"] == "quoting"
    await _set(rail_id, pending_write=None)
    assert (await _cancel(rail_id)).status_code == 200


async def test_a_limit_purchase_whose_checkout_is_going_out_is_refused(monkeypatch):
    rail_id = await _a2a(state="awaiting_authorization")
    monkeypatch.setattr(a2a_ledger, "limit_mode", lambda row: True)
    resp = await _cancel(rail_id)
    assert (resp.status_code, _error(resp)) == (409, "cancel_too_late")


async def test_the_switch_off_leaves_the_body_as_it_was_and_refuses_the_write(monkeypatch):
    rail_id = await _a2a(state="quoting")
    on = (await _get(f"{INTERNAL}/{rail_id}", headers=_headers())).json()
    for value in (None, "", "0", "false"):
        if value is None:
            monkeypatch.delenv(a2a_buyer_cancel.ENABLED_ENV)
        else:
            monkeypatch.setenv(a2a_buyer_cancel.ENABLED_ENV, value)
        off = (await _get(f"{INTERNAL}/{rail_id}", headers=_headers())).json()
        assert "can_cancel" not in off and {**off, "can_cancel": True} == on
        resp = await _cancel(rail_id)
        assert (resp.status_code, _error(resp)) == (409, "cancel_unavailable")
    assert (await _row(rail_id))["state"] == "quoting"


async def test_another_agent_an_unknown_id_and_a_bad_key_change_nothing():
    rail_id = await _a2a(state="quoting")
    for resp in (await _cancel(rail_id, agent=OTHER_AGENT), await _cancel("ap_" + "0" * 24)):
        assert (resp.status_code, _error(resp)) == (404, "purchase_not_found")
    headers = {k: v for k, v in _headers().items() if "agent-id" not in k.lower()}
    assert (await _post(f"{INTERNAL}/{rail_id}/cancel", headers=headers)).status_code == 400
    bad = {k: ("x" * 40 if "key" in k.lower() else v) for k, v in _headers().items()}
    assert (await _post(f"{INTERNAL}/{rail_id}/cancel", headers=bad)).status_code == 401
    assert (await _row(rail_id))["state"] == "quoting"


async def test_a_failed_write_is_a_503_and_a_lock_wait_says_when_to_retry(monkeypatch):
    rail_id = await _a2a(state="quoting")

    class _LockTimeout(Exception):
        sqlstate = "55P03"

    async def boom(*_a, **_k):
        raise raised

    monkeypatch.setattr(a2a_ledger, "cancel_by_buyer", boom)
    raised = _LockTimeout("busy")
    resp = await _cancel(rail_id)
    assert resp.status_code == 503 and resp.headers.get("retry-after") == "2"
    raised = RuntimeError(f"db down {EMAIL}")
    resp = await _cancel(rail_id)
    assert resp.status_code == 503 and EMAIL not in resp.text
    assert (await _row(rail_id))["state"] == "quoting"


async def test_a_failed_cancel_read_drops_the_field_never_the_body(monkeypatch):
    rail_id = await _a2a(state="quoting")

    def boom(_row):
        raise RuntimeError("x")

    monkeypatch.setattr(a2a_buyer_cancel, "offered", boom)
    resp = await _get(f"{INTERNAL}/{rail_id}", headers=_headers())
    assert resp.status_code == 200 and "can_cancel" not in resp.json()


async def test_the_card_answer_keeps_the_cancel_and_a_cancel_closes_the_card_choice(monkeypatch):
    from services.payment_orchestration import purchase_consent

    monkeypatch.setenv(a2a_ledger.CARD_PICKER_ENABLED_ENV, "1")
    monkeypatch.setenv(purchase_consent.GATE_ENV, "1")
    rail_id = await _waiting()
    chosen = await _post(f"{INTERNAL}/{rail_id}/card-choice", headers=_headers(),
                         json={"handle": _handle(rail_id, "pm_older")})
    assert chosen.status_code == 200 and chosen.json()["can_cancel"] is True
    other = await _waiting()
    assert (await _cancel(other)).status_code == 200
    late = await _post(f"{INTERNAL}/{other}/card-choice", headers=_headers(), json={"handle": _handle(other, "pm_older")})
    assert (late.status_code, _error(late)) == (409, "card_choice_closed")
    assert (await _row(other))["state"] == "expired"


async def test_a_purchase_on_another_rail_has_no_cancel():
    from tests.test_agent_internal_commerce_purchases import _reap  # the other rail's fixture purchase

    created = await _reap()
    purchase_id = created if isinstance(created, str) else created["id"]
    body = (await _get(f"{INTERNAL}/{purchase_id}", headers=_headers())).json()
    assert body["rail"] == "reap" and "can_cancel" not in body
    resp = await _cancel(purchase_id)
    assert (resp.status_code, _error(resp)) == (409, "cancel_unavailable")


def test_the_route_is_on_the_internal_router_only():
    paths = [r.path for r in internal_routes.router.routes if r.path.endswith("/cancel")]
    assert paths == [f"{INTERNAL}/{{purchase_id}}/cancel"]

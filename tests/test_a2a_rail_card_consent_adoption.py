"""A waiting A2A purchase whose buyer's card turned ACTIVE through ANOTHER purchase's page, end to end over the REAL app (the
agent's door, the internal read the AgenPaz page is built from, the consent POST) and the worker against the fake rail: until
the buyer accepts this purchase's card terms the card is not looked for and the page still offers the terms; then the next poll
uses the card, with no second card page.
"""

from __future__ import annotations

import hashlib
import os
import sys
from datetime import datetime, timedelta, timezone

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
import db.a2a_rail_ledger as a2a_ledger  # noqa: E402
import tests.test_a2a_rail_worker as rail_tests  # noqa: E402 - the fake rail only
from services.payment_orchestration import a2a_rail_worker as worker, purchase_consent  # noqa: E402

# The consent gate's own fixtures (autouse) and helpers; never a test function, so nothing is collected twice.
from tests.test_agenpas_consent_gate import (  # noqa: E402,F401
    _REAL_ASYNC_CLIENT, DOOR, EMAIL, STREET, _db, _env, _internal, _mounted, _no_network, _offer, _pageless, _post, _request, gate,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the routes are dialect-free; the SQL is tested on Postgres elsewhere")

VIEW, ADD = "payment.method-view#submit", "payment.method-add#submit"
CARD = {**rail_tests.ACTIVE, "id": "pm_elsewhere"}


async def _poll(rail_id, rail, monkeypatch):
    await database.execute("UPDATE a2a_rail_purchases SET next_poll_at = :d WHERE id = :i",
                           {"d": datetime.now(timezone.utc) - timedelta(seconds=2), "i": rail_id})
    [row] = [r for r in await a2a_ledger.claim_due_purchases("a2aw_adopt", limit=50) if r["id"] == rail_id]
    with monkeypatch.context() as fake:  # the routes' tests forbid every client; this one's transport is the fake rail
        fake.setattr(httpx, "AsyncClient", _REAL_ASYNC_CLIENT)
        return await worker.step(rail_tests._client(rail), row, "a2aw_adopt")


@pytest.mark.parametrize("order", ["card first", "card after the page was read", "card while the offer is open"])
async def test_the_page_offers_the_terms_until_they_are_accepted_and_then_the_card_is_used(gate, monkeypatch, order):
    gate.setenv(purchase_consent.MIN_DWELL_ENV, "0")
    gate.setenv(a2a_ledger.CARD_PICKER_ENABLED_ENV, "1")
    monkeypatch.setattr(rail_tests.a2a_rail, "ALLOWED_HOST_SHA256",
                        frozenset({hashlib.sha256(rail_tests.HOST.encode()).hexdigest()}))
    rail_id = await _pageless()
    elsewhere = {"active": order == "card first"}

    def rail():
        return rail_tests.Rail().on(VIEW, rail_tests._methods(*([CARD] if elsewhere["active"] else [])))

    async def offered():
        read = (await _internal(rail_id)).json()
        assert read["state"] == "needs_payment_method"
        assert (read["consent"]["step"], read["consent"]["satisfied"], read["consent"]["available"]) == ("card_binding", False, True)
        assert read["consent"]["offer"]["id"]  # the page shows the terms and their button, not "waiting for your card"
        assert read["next_action"]["kind"] == "card_binding" and read["next_action"]["consent_required"] is True
        assert "url" not in read["next_action"] and "hosted_url" not in read["detail"]
        door = (await _request("GET", f"{DOOR}/{rail_id}")).json()
        assert door["next_action"]["consent_required"] is True
        return read

    await offered()
    if order == "card after the page was read":
        elsewhere["active"] = True
    for _ in range(3):  # polls before the acceptance: nothing is asked of the rail, the page stays on the terms
        seen = rail()
        assert await _poll(rail_id, seen, monkeypatch) == a2a_ledger.CARD_CONSENT_REQUIRED and seen.actions() == []
        await offered()
    elsewhere["active"] = True
    assert (await _post(rail_id, _offer(rail_id, "card_binding"))).status_code == 201
    seen = rail()
    assert await _poll(rail_id, seen, monkeypatch) == "method_ready"
    assert seen.actions() == [VIEW]  # read and used: no card page asked for, and no contact sent
    assert EMAIL not in repr(seen.sent) and STREET not in repr(seen.sent)
    row = await a2a_ledger.get_purchase_internal(rail_id)
    assert (row["state"], row["payment_method_id"], row["buyer_action_kind"], row["buyer_action_url"], row["pending_write"]) == (
        "quoting", "pm_elsewhere", None, None, None)
    # The buyer is past the card step: the page asks for the approval's terms next, never for a card.
    read = (await _internal(rail_id)).json()
    assert read["state"] == "locking" and read["consent"]["step"] == "approval" and read["consent"]["satisfied"] is False


async def test_accepted_with_no_card_yet_the_card_page_is_asked_for_once(gate, monkeypatch):
    gate.setenv(purchase_consent.MIN_DWELL_ENV, "0")
    gate.setenv(a2a_ledger.CARD_PICKER_ENABLED_ENV, "1")
    monkeypatch.setattr(rail_tests.a2a_rail, "ALLOWED_HOST_SHA256",
                        frozenset({hashlib.sha256(rail_tests.HOST.encode()).hexdigest()}))
    rail_id = await _pageless()
    assert (await _post(rail_id, _offer(rail_id, "card_binding"))).status_code == 201
    seen = rail_tests.Rail().on(VIEW, rail_tests._methods()).on(ADD, rail_tests.ADD_PAGE)
    assert await _poll(rail_id, seen, monkeypatch) == "binding_page_issued" and seen.actions() == [VIEW, ADD]
    # A card that turned ACTIVE elsewhere after the page went out is used too, and no second page is asked for.
    seen = rail_tests.Rail().on(VIEW, rail_tests._methods(CARD))
    assert await _poll(rail_id, seen, monkeypatch) == "method_ready" and seen.actions() == [VIEW]


async def test_the_workers_tick_is_what_tells_a_lapse_apart(gate, monkeypatch):
    """The tick runs the sweep that knows the consents (services/payment_orchestration/a2a_expiry), not the ledger's plain one."""
    monkeypatch.setattr(rail_tests.a2a_rail, "ALLOWED_HOST_SHA256",
                        frozenset({hashlib.sha256(rail_tests.HOST.encode()).hexdigest()}))
    for value, want in (("1", a2a_ledger.CARD_CONSENT_EXPIRED), ("", "buyer_action_expired")):
        gate.setenv(purchase_consent.GATE_ENV, value)
        rail_id = await _pageless()
        await database.execute("UPDATE a2a_rail_purchases SET buyer_action_expires_at = :d WHERE id = :i",
                               {"d": datetime.now(timezone.utc) - timedelta(seconds=5), "i": rail_id})
        with monkeypatch.context() as fake:
            fake.setattr(httpx, "AsyncClient", _REAL_ASYNC_CLIENT)
            counts = await worker.run_tick(rail_tests._client(rail_tests.Rail()), "a2aw_tick", limit=1)
        assert counts.get("expired") == 1
        row = await a2a_ledger.get_purchase_internal(rail_id)
        assert (row["state"], row["last_error_code"]) == ("expired", want)

"""The create door refuses a second purchase of an item the same buyer may already have paid for, whatever idempotency key it
carries (routes/agent_commerce_purchases._refuse_if_in_progress). Real router, real ledger; the catalog read and the click
write are the create door's own fakes. The worker's half is tests/test_duplicate_purchase_relay.py."""

from __future__ import annotations

import pytest

from db.database import IS_POSTGRES, database
from routes import agent_commerce_purchases as unified_routes
from services.payment_orchestration import a2a_rail_worker as worker
from tests import test_agent_commerce_purchase_create as door
from tests.test_agent_commerce_purchase_create import (  # noqa: F401 - the door's harness, its autouse fixtures included
    BASE, _db, _env, _no_network, body, client, stubs,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")

HELD = worker.CHECKOUT_CONFIRM_UNRESOLVED


async def _first(client, **over):
    resp = await client.post(BASE, body(**over))
    assert resp.status_code == 202, resp.text
    return resp.json()["purchase_id"]


async def _set(pid, **columns):
    for name, value in columns.items():
        await database.execute(f"UPDATE a2a_rail_purchases SET {name} = :v WHERE id = :id", {"v": value, "id": pid})


@pytest.mark.parametrize("columns", [
    {"state": "paying"}, {"state": "paying", "last_error_code": HELD},
    {"state": "paying", "last_error_code": "checkout_total_unverified"},
    {"state": "awaiting_authorization", "last_error_code": "paid_sent:1:visa:money_result_seen"},
], ids=["placing", "held_unseen", "held_paid", "money_seen"])
async def test_a_new_key_cannot_open_the_same_item_again_while_the_first_may_be_paid(client, stubs, columns):
    first = await _first(client)
    await _set(first, **columns)
    before = await door._written_counts()
    resp = await client.post(BASE, body(idempotency_key="key-2"))
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == {"error": "purchase_in_progress", "purchase_id": first, "rail": "a2a"}
    assert await door._written_counts() == before, "nothing was written, the refused key included"
    # Another quantity is the same item, and the refused key is not spent: once the first one is over it opens.
    again = await client.post(BASE, body(idempotency_key="key-2", quantity=2))
    assert (again.status_code, again.json()["detail"]["purchase_id"]) == (409, first)
    await _set(first, state="failed", last_error_code="card_declined")
    assert await _first(client, idempotency_key="key-2") != first


async def test_the_first_ones_own_key_still_replays_it(client, stubs):
    first = await _first(client)
    await _set(first, state="paying", last_error_code=HELD)
    assert await _first(client) == first


@pytest.mark.parametrize("state", ["opened", "needs_payment_method", "quoting", "awaiting_authorization", "completed",
                                   "failed", "refused", "expired"])
async def test_a_purchase_nobody_can_have_paid_or_a_finished_one_does_not_block(client, stubs, state):
    first = await _first(client)
    await _set(first, state=state)
    assert await _first(client, idempotency_key="key-2") != first


async def test_another_item_another_buyer_and_another_agent_are_not_blocked(client, stubs, monkeypatch):
    first = await _first(client)
    await _set(first, state="paying", last_error_code=HELD)
    door.CALLER.agent_user_ref = "user-grace"
    assert await _first(client, idempotency_key="key-2") != first
    door.CALLER.agent_user_ref, door.CALLER.agent_id = door.USER_REF, "agent_other"
    assert await _first(client, idempotency_key="key-3") != first
    door.CALLER.agent_id = door.AGENT

    async def _other_variant(**kwargs):
        return dict(door.FACTS), "merch_obs_shop_a", "49922977038614", "brand_official"

    monkeypatch.setattr(unified_routes.reap_routes, "_load_cart_link_item", _other_variant)
    assert await _first(client, idempotency_key="key-4") != first


async def test_the_same_item_under_another_product_key_is_still_the_same_item(client, stubs):
    first = await _first(client)
    await _set(first, state="paying")
    stubs.facts["product_key"] = "pk_from_a_live_link"
    resp = await client.post(BASE, body(idempotency_key="key-2", product_key="pk_from_a_live_link"))
    assert (resp.status_code, resp.json()["detail"]["purchase_id"]) == (409, first)

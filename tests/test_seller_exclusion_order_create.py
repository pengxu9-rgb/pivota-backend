"""ADR-033 P4 on the two order-create routes, through the real routes, the real error envelope and real order rows
(the harness of tests/order_create_one_per_quote_cases.py): POST /agent/v1/orders/create and POST /agent/v2/orders.

An excluded seller's NEW order is refused with the write step never entered; an unexcluded seller's order is written;
a check that cannot be read, with no snapshot, is 503; an order that already exists is answered, not refused."""

from __future__ import annotations

import pytest

from order_create_one_per_quote_cases import AGENT_A, World, world  # noqa: F401
from services.seller_admission import exclusion_check as sx

EXCLUDED = 7


@pytest.fixture
def answer(monkeypatch):
    """What the live read answers: None, a record id, or an exception."""
    state = {"value": None, "refs": []}

    async def _live(ref, brands, db):
        state["refs"].append((ref.merchant_id, brands is not None))
        if isinstance(state["value"], Exception):
            raise state["value"]
        return state["value"]

    async def _down(db=None):
        raise ConnectionError("down")

    sx.reset_state()
    monkeypatch.setenv("SELLER_EXCLUSION", "on")
    monkeypatch.setattr(sx, "_checkout_live_record", _live)
    monkeypatch.setattr(sx, "load_snapshot", _down)
    yield state
    sx.reset_state()


def _refusal(answer):
    return answer.status, answer.body["error"]["details"]["error"], answer.body["error"]["details"]["message"]


@pytest.mark.parametrize("route", ["v1", "v2"])
async def test_an_excluded_sellers_new_order_is_refused_and_another_is_written(world: World, answer, monkeypatch, route):  # noqa: F811,E501
    quote = world.quotes.add()
    answer["value"] = EXCLUDED
    refusing = []
    count = sx._count
    monkeypatch.setattr(sx, "_count", lambda name, *a, **k: (refusing.append(k.get("surface"))
                                                             if name == "checkout_refused" else count(name, *a, **k)))
    refused = await world.create(route, quote)
    # Each route by its own check: v2 refuses before it enters v1's create.
    assert refusing == [{"v1": "agent_orders_create", "v2": "agent_v2_orders"}[route]]
    assert _refusal(refused) == (409, "seller_excluded", sx.REFUSAL_MESSAGES["seller_excluded"])
    assert await world.orders_for(quote) == []
    answer["value"] = None
    assert (await world.create(route, quote)).status == 200
    assert len(await world.orders_for(quote)) == 1
    assert all(merchant and has_brands for merchant, has_brands in answer["refs"]), "the items' brands are loadable"


@pytest.mark.parametrize("route", ["v1", "v2"])
async def test_an_unreadable_check_with_no_snapshot_refuses_the_new_order(world: World, answer, route):  # noqa: F811
    quote = world.quotes.add()
    answer["value"] = ConnectionError("down")
    refused = await world.create(route, quote)
    assert _refusal(refused) == (503, "seller_check_unavailable", sx.REFUSAL_MESSAGES["seller_check_unavailable"])
    assert await world.orders_for(quote) == []


@pytest.mark.parametrize("route", ["v1", "v2"])
async def test_an_order_that_exists_is_answered_after_its_seller_was_excluded(world: World, answer, route):  # noqa: F811
    quote = world.quotes.add()
    made = await world.create(route, quote)
    answer["value"] = EXCLUDED
    again = await world.create(route, quote)
    assert made.status == 200
    if route == "v1":
        assert again.status == 200 and again.order_id == made.order_id
    else:  # v2's own answer for a consumed quote: it names the order it made
        assert again.status == 409 and again.body["error"]["details"]["error"] == "QUOTE_CONSUMED"
    assert len(await world.orders_for(quote)) == 1


@pytest.mark.parametrize("route", ["v1", "v2"])
async def test_the_switch_off_reads_nothing(world: World, answer, monkeypatch, route):  # noqa: F811
    monkeypatch.delenv("SELLER_EXCLUSION")
    answer["value"] = EXCLUDED
    assert (await world.create(route, world.quotes.add())).status == 200
    assert answer["refs"] == []

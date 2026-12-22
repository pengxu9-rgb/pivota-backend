"""One buyer, one store item, one payment: which item a purchase buys (services/payment_orchestration/purchase_item.py), and
the worker's check just before card details go to the store (a2a_rail_worker._mark_payment_write).

Two purchases of one item may both wait for their buyer; approving both must not charge twice. The second ends with nothing
sent. Real ledger, real worker; the provider is the checkout tests' fake. The create door's half is
tests/test_duplicate_purchase_create.py."""

from __future__ import annotations

import asyncio
import contextvars
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

import db.a2a_rail_ledger as ledger
from db.database import IS_POSTGRES, database
from services.outbound_links_service import build_shopify_cart_permalink, build_woo_checkout_link
from services.payment_orchestration import a2a_rail_worker as worker, browser_cart, purchase_item, storefront_links
from services.payment_orchestration import shopify_link_evidence as live_link
from tests import test_a2a_rail_checkout as ck
from tests.test_a2a_rail_checkout import _db, _dials  # noqa: F401 - the checkout harness's autouse fixtures

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")

HELD = worker.CHECKOUT_CONFIRM_UNRESOLVED


# ── which item a purchase buys ───────────────────────────────────────────────────────────────────────────────────


def _item(url, *, domain="store.example", title=None, key=None):
    return purchase_item.item_of({"merchant_domain": domain, "checkout_url": url, "variant_title": title,
                                  "product_key": key})


def _shopify(variant="101", quantity=1, click="clk_aaaaaaaa", country="US", domain="store.example"):
    return build_shopify_cart_permalink(shop_domain=domain, variant_id=variant, click_id=click, quantity=quantity,
                                        country=country)


def _woo(product="55", quantity=1, click="clk_aaaaaaaa", domain="store.example"):
    return build_woo_checkout_link(shop_domain=domain, product_id=product, click_id=click, quantity=quantity)


def test_our_own_shopify_and_woo_links_name_the_item_whatever_the_click_quantity_or_country():
    assert _item(_shopify()) == _item(_shopify(quantity=3, click="clk_bbbbbbbb", country="CA"))
    assert _item(_shopify()) == _item(_shopify(domain="www.store.example"), domain="www.store.example")
    assert _item(_shopify()) != _item(_shopify(variant="102"))
    # Shopify numbers variants across all its stores: one store behind a second host is the same item.
    assert _item(_shopify()) == _item(_shopify(domain="store.myshopify.com"), domain="store.myshopify.com")
    assert _item(_woo()) == _item(_woo(quantity=2, click="clk_bbbbbbbb")) == ("woocommerce", "store.example", "55")
    assert _item(_woo()) != _item(_woo(product="56"))
    assert _item(_woo()) != _item(_woo(domain="other.example"), domain="other.example")
    # A title never splits a link that names its own variant.
    assert _item(_shopify(), title="Rose") == _item(_shopify(), title="Rosé")


def _selection(platform, **over):
    values = {"product_id": "9", "handle": "/product/jacket", "variant_id": "7", "quantity": 1, "unit_minor": 1000,
              "available": 1, "brand": "B", "product_name": "Jacket", "variant_title": None, "observed_at": 0, "started": 0.0}
    values["store"] = live_link.Store("store.example", "store.example", "store.example", "m")
    return live_link.Selection(platform=platform, **{**values, **over})


def test_every_other_platforms_link_from_its_real_builder_names_the_item(monkeypatch):
    monkeypatch.setattr(storefront_links, "enabled", lambda platform: True)
    monkeypatch.setattr(storefront_links, "product_page", lambda path: True)
    made = {
        "bigcommerce": lambda n, click: storefront_links.checkout_url(
            _selection("bigcommerce", checkout_sku=f"SKU-{n}"), click),
        "structured": lambda n, click: storefront_links.checkout_url(
            _selection("structured", checkout_path=f"/cart/add?id={n}", variant_id=str(n)), click),
    }
    monkeypatch.setattr(storefront_links, "_checkout_path", lambda host, url, variant: url.split("store.example", 1)[1])
    for name, build in made.items():
        first, again, other = build(1, "clk_aaaaaaaa"), build(1, "clk_bbbbbbbb"), build(2, "clk_aaaaaaaa")
        assert first and again and other and first != again, name
        assert _item(first) == _item(again) != _item(other), name


@pytest.mark.parametrize("platform", ["formget", "formpost", *browser_cart.STRATEGIES])
def test_two_options_of_one_guest_cart_page_are_two_items(platform, monkeypatch):
    """The link is only the product page, and the live read gives no option title: the purchase's own key names the option.
    Both come from the real `Selection` and its builder, which is what the create door stores."""
    monkeypatch.setattr(storefront_links, "enabled", lambda platform: True)
    small = _selection(platform, checkout_path="/x", product_id="SKU-S", variant_id="SKU-S")
    medium = _selection(platform, checkout_path="/x", product_id="SKU-M", variant_id="SKU-M", unit_minor=1200)
    links = [storefront_links.checkout_url(one, "clk_aaaaaaaa") for one in (small, medium)]
    assert links == ["https://store.example/product/jacket"] * 2 and small.variant_title is medium.variant_title is None
    assert _item(links[0], key=small.product_key) != _item(links[1], key=medium.product_key)
    # Another live read of the same option may bind to another store id (a renamed product): still the same item.
    again = replace(small, store=replace(small.store, store_id="formpost.other"))
    assert again.product_key != small.product_key
    assert _item(links[0], key=small.product_key) == _item(links[0], key=again.product_key)


def test_another_platforms_cart_link_is_never_read_as_a_shopify_variant(monkeypatch):
    """A structured store may sell through `/cart/<its own number>:1`. Its numbers are its own: the same one at another store
    is another item. The link is the real builder's, its path check included."""
    monkeypatch.setattr(storefront_links, "enabled", lambda platform: True)
    items = []
    for host in ("store.example", "other.example"):
        one = _selection("structured", checkout_path="/cart/1001:1", product_id="1001", variant_id="1001",
                         store=live_link.Store(host, host, "structured.1", "m"))
        link = storefront_links.checkout_url(one, "clk_aaaaaaaa")
        assert link.startswith(f"https://{host}/cart/1001:1"), link
        items.append(_item(link, domain=host, key=one.product_key))
    assert items[0] != items[1] and items[0] != _item(_shopify(variant="1001"))


def test_the_live_key_prefix_is_the_one_the_live_read_writes():
    assert purchase_item._LIVE_PAGE_KEY == live_link.OTHER_PREFIX


_T0 = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)
_POLLING = {"state": "awaiting_authorization", "last_error_code": "paid_sent:0:visa:worker_error",
            "pending_write": worker.CHECKOUT_RELAY_PAID_ACTION, "claimed_by": "w1", "claimed_at": _T0}


# ── who may have been charged ────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("row,paid", [
    ({"state": "paying"}, True), ({"state": "completed"}, True),
    ({"state": "paying", "last_error_code": HELD}, True),
    ({"state": "opened"}, False), ({"state": "awaiting_authorization", "payment_token_id": "ptk_1"}, False),
    ({"state": "awaiting_authorization", "payment_token_id": "ptk_1", "last_error_code": "paid_sent:1:visa"}, False),
    # Something said money moved, or a payment write nobody saw answered: never "not charged".
    ({"state": "awaiting_authorization", "last_error_code": "paid_sent:1:visa:money_result_seen"}, True),
    ({"state": "awaiting_authorization", "payment_token_id": "ptk_1", "last_error_code": "paid_sent:1:visa:worker_error",
      "pending_write": worker.CHECKOUT_RELAY_PAID_ACTION}, True),
    # Held over a card page, before any token: nobody was charged, the buyer may start again.
    ({"state": "needs_payment_method", "last_error_code": "worker_error", "pending_write": "payment.method-add#submit"}, False),
    # The same over a token request that left no token; `ord_1` is our own reference, a VIC order's is the rail's.
    ({"state": "quoting", "last_error_code": "worker_error", "pending_write": "payment.token-setup#submit",
      "order_id": "ord_1"}, False),
    ({"state": "awaiting_authorization", "last_error_code": "worker_error", "pending_write": worker.VIC_AUTHORIZATION,
      "order_id": "vic:ord_1"}, True),
    ({"state": "failed", "last_error_code": "card_declined"}, False), ({"state": "expired"}, False),
    # A write of THIS claim, beside the word of an earlier error: a poll still out, most often of an unapproved purchase.
    ({**_POLLING, "pending_write_at": _T0 + timedelta(seconds=2)}, False),
    # The crashed step's own write, the row claimed again to be read: still held.
    ({**_POLLING, "pending_write_at": _T0 - timedelta(minutes=5)}, True),
    ({**_POLLING, "pending_write_at": _T0 - timedelta(minutes=5), "claimed_by": None, "claimed_at": None}, True),
    # The limit's draw is a payment write like the others: going out now, or left by a crashed step.
    ({**_POLLING, "state": "quoting", "pending_write": worker.LIMIT_DRAW_ACTION, "pending_write_at": _T0 + timedelta(seconds=2)}, False),
    ({**_POLLING, "state": "quoting", "pending_write": worker.LIMIT_DRAW_ACTION, "pending_write_at": _T0 - timedelta(minutes=5)}, True),
    # Money seen, or already paying: whatever is out now does not undo it.
    ({**_POLLING, "pending_write_at": _T0 + timedelta(seconds=2),
      "last_error_code": "paid_sent:1:visa:money_result_seen"}, True),
    ({**_POLLING, "pending_write_at": _T0 + timedelta(seconds=2), "state": "paying"}, True),
])
def test_may_be_paid(row, paid):
    assert worker.may_be_paid(row) is paid


# ── the worker, just before card details go to the store ─────────────────────────────────────────────────────────


async def _set(pid, **columns):
    for name, value in columns.items():
        await database.execute(f"UPDATE a2a_rail_purchases SET {name} = :v WHERE id = :id", {"v": value, "id": pid})


async def _two_waiting():
    return await ck._approving(), await ck._approving()


async def test_two_purchases_approved_for_one_item_send_the_card_once():
    first, second = await _two_waiting()
    assert await ck._step(ck._approved(ck.Rail()), first) == "placing"
    rail = ck._approved(ck.Rail())
    assert await ck._step(rail, second) == "failed"
    assert rail.sent == [], "the second purchase sent something"
    row = await ck._row(second)
    assert (row["state"], row["last_error_code"], row["pending_write"], row["claimed_by"]) == (
        "failed", worker.DUPLICATE_PURCHASE, None, None)
    assert (row["buyer_email"], row["shipping_address"]) == (None, None)
    assert (await ck._row(first))["state"] == "paying"


async def test_one_completed_after_the_second_was_opened_still_stops_it():
    first, second = await _two_waiting()
    await ck._ago("created_at", 60, second)
    assert await ck._step(ck._approved(ck.Rail()), first) == "placing"
    await _set(first, state="completed", claimed_by=None)
    await ck._ago("terminal_at", 1, first)
    rail = ck._approved(ck.Rail())
    assert await ck._step(rail, second) == "failed" and rail.sent == []


async def test_one_completed_before_the_second_was_opened_is_an_intended_second_buy():
    first, second = await _two_waiting()
    await _set(first, state="completed")
    await ck._ago("terminal_at", 600, first)
    assert await ck._step(ck._approved(ck.Rail()), second) == "placing"


@pytest.mark.parametrize("ended", ["failed", "refused", "expired"])
async def test_an_ended_purchase_never_stops_another(ended):
    first, second = await _two_waiting()
    await _set(first, state=ended)
    assert await ck._step(ck._approved(ck.Rail()), second) == "placing"


@pytest.mark.parametrize("columns", [
    {"agent_user_ref_hash": "g" * 64}, {"agent_id": "agent_other"},
    {"checkout_url": "https://merchant.example/cart/40000000002:1"},
], ids=["buyer", "agent", "variant"])
async def test_another_buyer_agent_or_option_never_stops_it(columns):
    first, second = await _two_waiting()
    await _set(first, state="paying", **columns)
    assert await ck._step(ck._approved(ck.Rail()), second) == "placing"


async def test_while_the_others_card_details_are_going_out_this_one_waits_and_keeps_its_schedule():
    first, second = await _two_waiting()
    await _set(first, pending_write=worker.CHECKOUT_RELAY_PAID_ACTION)
    before = await ck._row(second)
    rail = ck._approved(ck.Rail())
    assert await ck._step(rail, second) == worker.DUPLICATE_PURCHASE_WAIT
    row = await ck._row(second)
    assert rail.sent == [] and row["state"] == "awaiting_authorization" and row["pending_write"] is None
    assert row["claimed_by"] is None and worker._paid_state(row) == worker._paid_state(before)
    assert not worker.held_for_a_person(row)
    # The other's send ended with nothing sent: this one goes on by itself.
    await _set(first, pending_write=None, state="failed")
    assert await ck._step(ck._approved(ck.Rail()), second) == "placing"


@pytest.mark.parametrize("action", sorted(worker._CHECKOUT_WRITES | {worker.LIMIT_DRAW_ACTION}))
async def test_any_payment_write_of_the_other_makes_this_one_wait(action):
    first, second = await _two_waiting()
    await _set(first, pending_write=action)
    rail = ck._approved(ck.Rail())
    assert await ck._step(rail, second) == worker.DUPLICATE_PURCHASE_WAIT
    assert rail.sent == [] and (await ck._row(second))["pending_write"] is None


async def test_a_poll_of_the_other_after_an_old_error_makes_this_one_wait_not_end():
    """An error's word stays on the row while its next, healthy poll is out: nobody approved that one, so an approved
    purchase must not be ended for it."""
    first, second = await _two_waiting()
    await _set(first, last_error_code="paid_sent:0:visa:worker_error")
    await ck._ago("next_poll_at", 1, first)
    [claimed] = [r for r in await ledger.claim_due_purchases("w-other", limit=50) if r["id"] == first]
    assert claimed["claimed_by"] == "w-other"
    assert await ledger.mark_pending_write(first, "w-other", worker.CHECKOUT_RELAY_PAID_ACTION) is not None
    rail = ck._approved(ck.Rail())
    assert await ck._step(rail, second) == worker.DUPLICATE_PURCHASE_WAIT
    assert rail.sent == [] and (await ck._row(second))["state"] == "awaiting_authorization"


async def test_a_crashed_payment_write_of_the_other_ends_this_one():
    first, second = await _two_waiting()
    await _set(first, pending_write=worker.CHECKOUT_RELAY_PAID_ACTION, last_error_code="paid_sent:1:visa:worker_error")
    rail = ck._approved(ck.Rail())
    assert await ck._step(rail, second) == "failed" and rail.sent == []


async def test_before_any_token_a_duplicate_is_refused_not_failed():
    """The limit's draw is marked in `quoting`: nothing exists yet, so it ends as every pre-token refusal does."""
    first, second = await ck._approving(), await ck._locked()
    await _set(first, state="paying")
    await ck._ago("next_poll_at", 1, second)
    [row] = [r for r in await ledger.claim_due_purchases(ck.W, limit=50) if r["id"] == second]
    marked, outcome = await worker._mark_payment_write(worker._Step(ck._client(ck.Rail()), row, ck.W), worker.LIMIT_DRAW_ACTION)
    ended = await ck._row(second)
    assert (marked, outcome) == (None, "refused")
    assert (ended["state"], ended["refusal_reason"], ended["pending_write"], ended["claimed_by"]) == (
        "refused", worker.DUPLICATE_PURCHASE, None, None)


async def test_a_lone_purchase_writes_ahead_exactly_as_before():
    pid = await ck._approving()
    rail = ck._approved(ck.Rail())
    assert await ck._step(rail, pid) == "placing"
    assert rail.sent[0]["pending"] == worker.CHECKOUT_RELAY_PAID_ACTION


def test_every_send_that_can_lead_to_a_payment_is_marked_through_the_one_check():
    import inspect
    import re

    source = inspect.getsource(worker)
    marked = set(re.findall(r"_mark_payment_write\(s, ([A-Za-z_]+)\)", source))
    assert marked == {"CHECKOUT_SETUP_ACTION", "action", "MC_FETCH", "LIMIT_DRAW_ACTION"}
    # A plain write-ahead of a payment write exists only for the two that FOLLOW one of those on the same row.
    plain = set(re.findall(r"ledger\.mark_pending_write\(s\.id, s\.worker, ([A-Za-z_]+)\)", source))
    assert plain & {"CHECKOUT_SETUP_ACTION", "CHECKOUT_RELAY_PAID_ACTION", "MC_FETCH", "LIMIT_DRAW_ACTION",
                    "LIMIT_RELAY_ACTION"} == set()
    assert {"CHECKOUT_CONFIRM_ACTION", "CHECKOUT_CANCEL_ACTION"} <= plain
    assert worker._PAYMENT_WRITES == worker._CHECKOUT_WRITES | {worker.LIMIT_DRAW_ACTION}


async def test_two_workers_at_once_let_exactly_one_send():
    """On Postgres the two write-aheads really run together, on two connections, under the buyer's lock."""
    first, second = await _two_waiting()
    for pid in (first, second):
        await ck._ago("next_poll_at", 1, pid)
    rows = {row["id"]: row for row in await ledger.claim_due_purchases(ck.W, limit=50)}

    async def _mark(pid):
        step = worker._Step(ck._client(ck.Rail()), rows[pid], ck.W)
        return await worker._mark_payment_write(step, worker.CHECKOUT_RELAY_PAID_ACTION)

    if IS_POSTGRES:
        # A context of its own is a connection of its own (db.database), as two worker processes have.
        answers = await asyncio.gather(*(asyncio.create_task(_mark(pid), context=contextvars.Context())
                                         for pid in (first, second)))
    else:
        answers = [await _mark(first), await _mark(second)]
    assert sorted(outcome for _, outcome in answers) == ["", worker.DUPLICATE_PURCHASE_WAIT]
    pending = await database.fetch_all("SELECT id FROM a2a_rail_purchases WHERE pending_write IS NOT NULL")
    assert len(pending) == 1

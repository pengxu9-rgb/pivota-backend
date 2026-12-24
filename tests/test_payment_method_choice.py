"""How the buyer said they want to pay (services/payment_orchestration/payment_programs.py), on SQLite, through the REAL
create routes and ledgers of tests/test_agent_commerce_purchase_create.py.

Pinned: switched off, a create that states a method is refused, never opened without it; switched on, only a rail with a
program that takes it is asked, never another, and a method nothing takes is refused by name before anything is read or
written; the method is stored on the partner's own row in the create's transaction, or nothing is; one key is one
method; a setting reorders or removes a program and never adds one; and a new partner cannot be added to the table
without the lists that count and report its purchases.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

import db.a2a_rail_ledger as a2a_ledger
import routes.agent_commerce_purchases as door
import routes.agent_commerce_reap as reap_routes
from db.database import IS_POSTGRES, database
from services.payment_orchestration import a2a_rail, payment_programs as programs, router as rail_router
from tests.test_agent_commerce_purchase_create import (  # noqa: F401 - fixtures
    _REAL_START_REAP, AGENT, BASE, REAP_DOOR, _count, _db, _env, _link_policy_stubs, _no_network, _nothing_written,
    _open_reap_purchase_on_its_own_door, _policy_body, body, client, reap_door_open, stubs,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; the migration's Postgres file covers the column")

VISA = {"type": "card", "network": "visa"}
MASTERCARD = {"type": "card", "network": "mastercard"}
SHOP_PAY = {"type": "wallet", "wallet": "shop_pay"}


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv(programs.ENABLED_ENV, "1")
    monkeypatch.setenv(a2a_rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV, "1")  # without it no Mastercard pays, so none is offered


async def _stated(pid):
    table = "a2a_rail_purchases" if pid.startswith("ap_") else "reap_agentic_purchases"
    return (await database.fetch_one(f"SELECT stated_payment_method AS m FROM {table} WHERE id = :i", {"i": pid}))["m"]


async def _plan():
    row = await database.fetch_one("SELECT routing_plan FROM agent_purchases")
    return json.loads(row["routing_plan"]) if isinstance(row["routing_plan"], str) else row["routing_plan"]


def _refused(resp, *methods):
    assert resp.status_code == 400, resp.text
    detail = resp.json().get("detail") or resp.json()["error"]["details"]
    assert detail["error"] == programs.NOT_AVAILABLE and detail["payment_methods"] == list(methods), detail


# ── switched off ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("stated", [VISA, MASTERCARD, SHOP_PAY])
@pytest.mark.parametrize("change", [{}, {"payment_preference": {"rail": "a2a"}}, {"payment_preference": {"rail": "reap"}}])
async def test_switched_off_a_stated_method_is_refused_never_dropped(client, stubs, stated, change):  # noqa: F811
    """2026-12-24: a create that stated a Mastercard was opened as if it had said nothing, and the buyer got the wrong card page."""
    _refused(await client.post(BASE, body(payment_method=stated, **change)))
    assert stubs.reap == [] and stubs.catalog == [] and stubs.clicks == []
    await _nothing_written()


@pytest.mark.parametrize("stated", ["visa", {"type": "card"}, 7, [], {"type": "wallet", "wallet": []}, {"type": "card", "network": {}}])
async def test_switched_off_a_malformed_one_is_ignored_as_any_unknown_field(client, stubs, stated):  # noqa: F811
    resp = await client.post(BASE, body(payment_method=stated))
    assert resp.status_code == 202 and resp.json()["rail"] == "a2a", resp.text
    assert await _stated(resp.json()["purchase_id"]) is None
    assert (await _plan())["policy"] == "env_v1"


async def test_a_retry_after_the_switch_went_off_is_the_same_purchase(client, stubs, monkeypatch):  # noqa: F811
    monkeypatch.setenv(programs.ENABLED_ENV, "1")
    opened = await client.post(BASE, body(payment_method=VISA, idempotency_key="key-on-off"))
    monkeypatch.setenv(programs.ENABLED_ENV, "0")
    again = await client.post(BASE, body(payment_method=VISA, idempotency_key="key-on-off"))
    assert opened.status_code == again.status_code == 202, (opened.text, again.text)
    assert again.json()["purchase_id"] == opened.json()["purchase_id"]


async def test_a_key_refused_while_it_was_off_can_be_used_once_it_is_on(client, stubs, monkeypatch):  # noqa: F811
    monkeypatch.setenv(programs.ENABLED_ENV, "0")
    _refused(await client.post(BASE, body(payment_method=VISA, idempotency_key="key-off-on")))
    monkeypatch.setenv(programs.ENABLED_ENV, "1")
    opened = await client.post(BASE, body(payment_method=VISA, idempotency_key="key-off-on"))
    assert opened.status_code == 202 and await _stated(opened.json()["purchase_id"]) == "card:visa"


# ── switched on ──────────────────────────────────────────────────────────────────────────────


async def test_no_method_stated_is_routed_and_recorded_exactly_as_before(client, stubs, on):  # noqa: F811
    resp = await client.post(BASE, body())
    assert resp.json()["rail"] == "a2a" and await _stated(resp.json()["purchase_id"]) is None
    assert await _plan() == {**(await _plan()), "policy": "env_v1", "dropped": {"reap": "a2a_preferred"}}


async def test_a_stated_visa_goes_where_visa_goes_today_and_is_stored_with_the_purchase(client, stubs, on):  # noqa: F811
    resp = await client.post(BASE, body(payment_method=VISA))
    assert resp.status_code == 202 and resp.json()["rail"] == "a2a", resp.text
    assert await _stated(resp.json()["purchase_id"]) == "card:visa"
    plan = await _plan()
    assert (plan["basis"], plan["policy"], plan["dropped"]) == (
        "orchestrator_selected_rail", "env_v1_method", {"reap": "a2a_preferred"})
    assert VISA["network"] not in resp.text  # the answer is unchanged


async def test_a_visa_the_first_rail_cannot_take_goes_to_the_next_that_takes_visa(client, stubs, on, monkeypatch):  # noqa: F811
    monkeypatch.setenv(rail_router.A2A_RAIL_MERCHANTS_ENV, "other.example:US")
    assert (await client.post(BASE, body(payment_method=VISA))).json() == {"handled_by": "reap"}
    assert stubs.reap[0]["payment_method"] == VISA, "the Reap route reads the method from the same body"
    assert stubs.reap_routing == [{"basis": "orchestrator_selected_rail", "dropped": {"a2a": "merchant_not_proven"},
                                   "policy": "env_v1_method", "market": "US"}]


@pytest.mark.parametrize("change", [{}, {"payment_preference": {"rail": "a2a"}}, {"item_source": "reap_variant"}])
async def test_a_mastercard_no_program_takes_is_refused_by_name_before_any_read(  # noqa: F811
        client, stubs, on, monkeypatch, change):
    async def _never(*a, **k):
        raise AssertionError("a rail's heartbeat was read")

    monkeypatch.setattr(a2a_ledger, "worker_is_alive", _never)
    _refused(await client.post(BASE, body(payment_method=MASTERCARD, **change)), VISA)
    assert stubs.reap == [] and stubs.catalog == [] and stubs.clicks == []
    await _nothing_written()


async def test_a_mastercard_goes_to_the_rail_that_takes_it_once_its_program_is_on(client, stubs, on, monkeypatch):  # noqa: F811
    monkeypatch.setenv(a2a_rail.MC_FLAG, "1")
    resp = await client.post(BASE, body(payment_method=MASTERCARD))
    assert resp.status_code == 202 and resp.json()["rail"] == "a2a", resp.text
    assert await _stated(resp.json()["purchase_id"]) == "card:mastercard"
    assert (await _plan())["dropped"] == {"reap": "payment_method_unsupported"}


@pytest.mark.parametrize("env,value", [
    ("A2A_RAIL_ENABLED", "0"), ("A2A_RAIL_PILOT_AGENT_IDS", "agent_other"), ("A2A_RAIL_MERCHANTS", "other.example:US")])
async def test_a_mastercard_its_only_rail_cannot_take_is_never_sent_to_another(  # noqa: F811
        client, stubs, on, monkeypatch, env, value):
    monkeypatch.setenv(a2a_rail.MC_FLAG, "1")
    monkeypatch.setenv(env, value)
    _refused(await client.post(BASE, body(payment_method=MASTERCARD)), VISA)
    assert stubs.reap == []
    await _nothing_written()


async def test_what_is_offered_instead_is_what_this_request_could_be_paid_with(  # noqa: F811
        client, stubs, on, monkeypatch):
    """Two methods must never send the agent back and forth, each offering the other at a store that takes neither."""
    monkeypatch.setenv(a2a_rail.MC_FLAG, "1")
    monkeypatch.setenv(programs.OFF_ENV, "reap_visa")
    monkeypatch.setenv(rail_router.A2A_RAIL_MERCHANTS_ENV, "other.example:US")
    monkeypatch.setenv(rail_router.SHOP_PAY_RAIL_ENABLED_ENV, "1")
    monkeypatch.setenv(rail_router.SHOP_PAY_RAIL_CREATE_ENABLED_ENV, "1")
    for stated in (VISA, MASTERCARD, SHOP_PAY):
        _refused(await client.post(BASE, body(payment_method=stated)))
    monkeypatch.setenv(a2a_rail.MC_FLAG, "0")  # nothing takes it at all: answered from the table, no read
    monkeypatch.delenv(programs.OFF_ENV)
    _refused(await client.post(BASE, body(payment_method=MASTERCARD)), VISA)
    await _nothing_written()


async def test_an_explicit_rail_that_does_not_take_the_method_is_refused_with_what_it_takes(  # noqa: F811
        client, stubs, on, monkeypatch):
    monkeypatch.setenv(a2a_rail.MC_FLAG, "1")
    _refused(await client.post(BASE, body(payment_method=MASTERCARD, payment_preference={"rail": "reap"})), VISA)
    assert stubs.reap == []
    await _nothing_written()


async def test_a_wallet_is_refused_while_its_rail_is_dark_and_is_that_rails_explicit_choice_when_on(  # noqa: F811
        client, stubs, on, monkeypatch):
    _refused(await client.post(BASE, body(payment_method=SHOP_PAY)), VISA)
    monkeypatch.setenv(rail_router.SHOP_PAY_RAIL_ENABLED_ENV, "1")
    monkeypatch.setenv(rail_router.SHOP_PAY_RAIL_CREATE_ENABLED_ENV, "1")
    seen = []
    real = rail_router.choose_rail
    monkeypatch.setattr(rail_router, "choose_rail", lambda **k: seen.append(k["preferred"]) or real(**k))
    _refused(await client.post(BASE, body(payment_method=SHOP_PAY)), VISA)  # on, but not for this agent
    assert seen[0] == "shop_pay"
    _refused(await client.post(BASE, body(payment_method=SHOP_PAY, payment_preference={"rail": "a2a"})), VISA)
    await _nothing_written()


@pytest.mark.parametrize("bad", ["visa", 7, [], {}, {"type": "card"}, {"type": "card", "network": "VISA"},
                                 {"type": "card", "network": ["visa"]}, {"type": "card", "network": "visa", "rail": "reap"},
                                 {"type": "wallet", "wallet": "link"},
                                 {"type": "wallet", "wallet": []}, {"type": "wallet", "wallet": {}}, {"type": "cash", "network": "visa"}])
async def test_a_malformed_method_is_refused_and_opens_nothing(client, stubs, on, bad):  # noqa: F811
    resp = await client.post(BASE, body(payment_method=bad))
    assert resp.status_code == 400 and "invalid_request" in resp.text, resp.text
    await _nothing_written()


# ── settings ─────────────────────────────────────────────────────────────────────────────────


async def test_the_order_setting_moves_a_stated_visa_and_nothing_else_and_reads_no_other_rail(  # noqa: F811
        client, stubs, on, monkeypatch):
    monkeypatch.setenv(programs.ORDER_ENV, "card:visa = reap_visa > a2a_visa")
    reads = []

    async def _alive():
        reads.append("a2a")
        return True

    monkeypatch.setattr(a2a_ledger, "worker_is_alive", _alive)
    assert (await client.post(BASE, body(payment_method=VISA))).json() == {"handled_by": "reap"}
    assert reads == [] and stubs.reap_routing[0]["dropped"] == {"a2a": "reap_preferred"}
    assert (await client.post(BASE, body(idempotency_key="key-2"))).json()["rail"] == "a2a"


def test_a_setting_removes_or_reorders_and_never_adds(monkeypatch):
    monkeypatch.setenv(programs.ORDER_ENV, "card:mastercard=reap_visa>nobody; card:visa=nobody>reap_visa;junk")
    assert programs.rails_for(programs.MASTERCARD) == ()
    assert programs.rails_for(programs.VISA) == ("reap", "a2a"), "a program the order leaves out still comes after"
    monkeypatch.setenv(programs.OFF_ENV, "reap_visa, nobody")
    assert programs.rails_for(programs.VISA) == ("a2a",)


def test_a_method_is_offered_only_for_a_purchase_its_program_can_pay(on, monkeypatch):
    monkeypatch.setenv(a2a_rail.MC_FLAG, "1")
    assert [programs.rails_for(programs.MASTERCARD, c) for c in ("USD", "usd", "CAD", None)] == [("a2a",), ("a2a",), (), ("a2a",)]
    assert programs.rails_for(programs.VISA, "CAD") == ("a2a", "reap"), "no currency of its own: the rail's checks decide"
    assert MASTERCARD not in programs.available(currency="CAD") and MASTERCARD in programs.available(currency="USD")
    assert programs.wrong_card("a2a", "card:visa", "mastercard", "CAD") and not programs.wrong_card("a2a", "card:visa", "mastercard", "USD")
    monkeypatch.setenv(a2a_rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV, "0")
    assert programs.rails_for(programs.MASTERCARD, "USD") == ()


async def test_a_stated_mastercard_outside_its_currency_is_refused_at_the_create(client, stubs, on, monkeypatch):  # noqa: F811
    """Not after the buyer has added a card that could never pay for it."""
    monkeypatch.setenv(a2a_rail.MC_FLAG, "1")
    monkeypatch.setattr(programs, "PROGRAMS", tuple(
        replace(p, currencies=frozenset({"EUR"})) if p.name == "a2a_agentpay" else p for p in programs.PROGRAMS))
    _refused(await client.post(BASE, body(payment_method=MASTERCARD)), VISA)
    await _nothing_written()


def test_the_sandbox_takes_visa_on_the_simulated_rail_only(monkeypatch):
    monkeypatch.setattr(programs, "is_sandbox", lambda: True)
    monkeypatch.setenv(a2a_rail.MC_FLAG, "1")
    assert (programs.rails_for(programs.VISA), programs.rails_for(programs.MASTERCARD)) == (("reap",), ())
    both = tuple(p if p.name != "a2a_visa" else programs.Program(p.name, p.rail, p.accepts, frozenset({"live", "sandbox"}))
                 for p in programs.PROGRAMS)
    monkeypatch.setattr(programs, "PROGRAMS", both)
    assert programs.rails_for(programs.VISA) == ("reap", "a2a"), "the sandbox's own order, once both run there"


# ── one key is one method ────────────────────────────────────────────────────────────────────


async def test_one_key_with_another_method_is_a_conflict_never_the_first_purchase(client, stubs, on, monkeypatch):  # noqa: F811
    monkeypatch.setenv(a2a_rail.MC_FLAG, "1")
    pid = (await client.post(BASE, body(payment_method=VISA))).json()["purchase_id"]
    assert (await client.post(BASE, body(payment_method=VISA))).json()["purchase_id"] == pid
    for other in (dict(payment_method=MASTERCARD), {}):
        resp = await client.post(BASE, body(**other))
        assert resp.status_code == 409 and "idempotency_conflict" in resp.text and pid in resp.text, resp.text
    assert await _count("a2a_rail_purchases") == 1


async def test_a_retry_of_a_method_no_longer_available_still_replays(client, stubs, on, monkeypatch):  # noqa: F811
    monkeypatch.setenv(a2a_rail.MC_FLAG, "1")
    pid = (await client.post(BASE, body(payment_method=MASTERCARD))).json()["purchase_id"]
    monkeypatch.setenv(a2a_rail.MC_FLAG, "0")
    resp = await client.post(BASE, body(payment_method=MASTERCARD))
    assert resp.status_code == 202 and resp.json()["purchase_id"] == pid


# ── stored with the purchase, or no purchase ─────────────────────────────────────────────────


async def test_without_the_column_a_stated_create_opens_nothing_and_any_other_create_is_untouched(  # noqa: F811
        client, stubs, on):
    await database.execute("ALTER TABLE a2a_rail_purchases DROP COLUMN stated_payment_method")
    resp = await client.post(BASE, body(payment_method=VISA))
    assert resp.status_code == 503 and "checkout_outcome_unknown" in resp.text, resp.text
    await _nothing_written()
    assert (await client.post(BASE, body())).status_code == 202


# ── the Reap route itself, and product links ─────────────────────────────────────────────────


async def test_the_reap_route_stores_refuses_replays_and_recovers_by_the_same_method(  # noqa: F811
        client, stubs, reap_door_open, on, monkeypatch):
    await _open_reap_purchase_on_its_own_door(client, monkeypatch)
    monkeypatch.setattr(reap_routes, "start_reap_purchase", _REAL_START_REAP)
    before = await _count("reap_agentic_purchases")
    asked = body(payment_method=VISA, idempotency_key="key-visa")
    opened = await client.post(REAP_DOOR, asked)
    assert opened.status_code == 202, opened.text
    pid = opened.json()["purchase_id"]
    assert pid.startswith("rp_") and await _stated(pid) == "card:visa"
    assert (await client.post(REAP_DOOR, asked)).json()["purchase_id"] == pid
    found = await client.post(f"{REAP_DOOR}/recover", asked)
    assert found.status_code == 200 and found.json()["id"] == pid, found.text
    for door_path in (REAP_DOOR, f"{REAP_DOOR}/recover", f"{REAP_DOOR}/{pid}/resume"):
        resp = await client.post(door_path, body(idempotency_key="key-visa"))
        assert resp.status_code == 409 and "idempotency_conflict" in resp.text, (door_path, resp.text)
    resumed = await client.post(f"{REAP_DOOR}/{pid}/resume", asked)
    assert "contact_reentry_not_required" in resumed.text, "the same request, past the key check"
    _refused(await client.post(REAP_DOOR, body(payment_method=MASTERCARD, idempotency_key="key-mc")), VISA)
    assert await _count("reap_agentic_purchases") == before + 1


async def test_a_visa_handed_to_the_real_reap_route_is_stored_there(  # noqa: F811
        client, stubs, reap_door_open, on, monkeypatch):
    await _open_reap_purchase_on_its_own_door(client, monkeypatch)
    monkeypatch.setattr(reap_routes, "start_reap_purchase", _REAL_START_REAP)
    monkeypatch.setenv(programs.ORDER_ENV, "card:visa=reap_visa")
    resp = await client.post(BASE, body(payment_method=VISA, idempotency_key="key-handed"))
    assert resp.status_code == 202, resp.text
    assert await _stated(resp.json()["purchase_id"]) == "card:visa"


async def test_a_product_link_keeps_its_rail_and_is_refused_when_that_rail_does_not_take_the_method(  # noqa: F811
        client, stubs, on, monkeypatch):
    _link_policy_stubs(monkeypatch)
    monkeypatch.setenv(programs.ORDER_ENV, "card:visa=reap_visa>a2a_visa")
    monkeypatch.setenv(rail_router.SHOP_PAY_RAIL_ENABLED_ENV, "1")  # never offered here: the lane is held to one rail
    monkeypatch.setenv(rail_router.SHOP_PAY_RAIL_CREATE_ENABLED_ENV, "1")
    _refused(await client.post(BASE, {**_policy_body(), "payment_method": MASTERCARD}), VISA)
    await _nothing_written()
    resp = await client.post(BASE, {**_policy_body(), "payment_method": VISA})
    assert resp.status_code == 202, resp.text
    pid = resp.json()["purchase_id"]
    assert pid.startswith("ap_") and await _stated(pid) == "card:visa" and stubs.reap == []
    assert (await _plan())["dropped"] == {"reap": "link_policy"}


async def test_a_link_agent_the_lane_is_dark_for_learns_nothing_about_methods(client, stubs, on, monkeypatch):  # noqa: F811
    monkeypatch.delenv("AGENT_PURCHASE_LINK_PREPARE_ENABLED", raising=False)
    resp = await client.post(BASE, {**_policy_body(), "payment_method": MASTERCARD})
    assert resp.status_code == 404 and programs.NOT_AVAILABLE not in resp.text


# ── the table ────────────────────────────────────────────────────────────────────────────────


def test_the_fingerprint_of_a_request_that_states_nothing_is_unchanged():
    facts = dict(merchant_domain="m.example", product_key="p", variant_key=None, quantity=1, email="a@b.test",
                 shipping_address={}, return_url="https://x.test")
    plain = reap_routes._request_hash(**facts)
    assert str(plain) == str(reap_routes._request_hash(**facts, payment_method=None))
    assert str(plain) != str(reap_routes._request_hash(**facts, payment_method="card:visa"))


@pytest.mark.parametrize("label,method", [("VISA", "card:visa"), ("Master Card", "card:mastercard"), ("MC", "card:mastercard"),
                                          ("China UnionPay", "card:unionpay"), ("visa debit", None), ("", None), (None, None)])
def test_a_partners_card_label_names_a_method_only_when_it_is_a_network_we_know(label, method):
    assert programs.method_of_card(label) == method


@pytest.mark.parametrize("rail,stated,label,mc,wrong", [
    ("a2a", "card:visa", "visa", "0", False),
    ("a2a", "card:visa", "mastercard", "0", True),       # nothing on this rail takes it
    ("a2a", "card:visa", "mastercard", "1", False),      # the same partner takes it: carry on
    ("a2a", "card:mastercard", "visa", "1", False),
    ("a2a", "card:mastercard", "mastercard", "0", False),  # what was stated: its program's own checks answer
    ("reap", "card:visa", "MASTERCARD", "1", True),      # another partner taking it changes nothing here
    ("reap", "card:visa", "AMEX", "0", True),
    ("a2a", "card:visa", "scheme_x", "0", False),        # no evidence
    ("a2a", None, "mastercard", "0", False),             # nothing stated: as before
])
def test_the_wrong_card_rule(on, monkeypatch, rail, stated, label, mc, wrong):
    monkeypatch.setenv(a2a_rail.MC_FLAG, mc)
    assert programs.wrong_card(rail, stated, label) is wrong
    monkeypatch.setenv(programs.ENABLED_ENV, "0")  # the worker's process, or later: what was stored still holds
    assert programs.wrong_card(rail, stated, label) is wrong


#: Rails in the table whose purchases the event job does not read yet. Dark; it must be read before it opens to anyone.
_NO_EVENTS_YET = {"shop_pay"}


def test_a_partner_in_the_table_is_in_every_list_that_counts_or_reports_its_purchases():
    """A row added for a new partner without these is a partner whose purchases escape the daily caps or tell no agent."""
    import inspect

    from services.payment_orchestration import purchase_events, starter_caps
    from services.payment_orchestration.rails import RAIL_ID_PREFIX

    tables = {"a2a": "a2a_rail_purchases", "reap": "reap_agentic_purchases", "shop_pay": "shop_pay_purchases"}
    source = inspect.getsource(purchase_events)
    for rail in {p.rail for p in programs.PROGRAMS}:
        assert rail in tables, f"{rail}: name its purchase table here, then add it to the lists below"
        assert tables[rail] in starter_caps.RAIL_TABLES
        assert rail in RAIL_ID_PREFIX.values()
        assert (f'("{rail}", ' in source) is (rail not in _NO_EVENTS_YET), rail
    assert len({p.name for p in programs.PROGRAMS}) == len(programs.PROGRAMS)
    assert door.payment_programs is programs

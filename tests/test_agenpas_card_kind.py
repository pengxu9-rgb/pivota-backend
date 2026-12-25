"""Which kind of card the buyer is about to add, asked on the page (AGENPAS_CARD_KIND_ENABLED; payment_programs.networks_offered):
offered where the next press can open the card page, recorded with that press or not at all. On SQLite, over the REAL app, with
the consent gate's own fixtures; the transactions on Postgres are in tests/test_agenpas_card_kind_postgres.py. That the worker
opens the partner's page for the stated kind is in tests/test_a2a_mc_agentpay.py.
"""

from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
import db.a2a_rail_ledger as a2a_ledger  # noqa: E402
import db.agent_purchase_ledger as purchases  # noqa: E402
from services.payment_orchestration import a2a_rail, payment_programs, purchase_consent  # noqa: E402

# The gate's fixtures (autouse) and helpers; never a test function, so nothing is collected twice.
from tests.test_agenpas_consent_gate import (  # noqa: E402,F401
    AGENT, FUTURE, INTERNAL, READ_KEY, URLS, _a2a, _db, _env, _internal, _mounted, _no_network, _offer, _post, _reap,
    _refused, _request, _rows, gate,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs from the _postgres file")

CARDS = [{"id": "pm_newest", "network": "visa", "last4": "4242", "added_at": "2026-11-20T00:00:00Z"},
         {"id": "pm_older", "network": "visa", "last4": "1881", "added_at": "2026-10-02T00:00:00Z"}]
BOTH = ["visa", "mastercard"]


@pytest.fixture
def kinds(gate):  # noqa: F811
    gate.setenv(a2a_ledger.CARD_PICKER_ENABLED_ENV, "1")
    gate.setenv(payment_programs.CARD_KIND_ENV, "1")
    gate.setenv(a2a_rail.MC_FLAG, "1")
    gate.setenv(a2a_rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV, "1")
    gate.delenv(payment_programs.OFF_ENV, raising=False)
    return gate


async def _first(**columns) -> str:
    """A purchase of a buyer with no card: it waits for the card step's terms, no page asked for."""
    return await _a2a("needs_payment_method", last_error_code=a2a_ledger.CARD_CONSENT_REQUIRED,
                      buyer_action_expires_at=FUTURE, **columns)


async def _choosing(**columns) -> str:
    rail_id = await _a2a("quoting", card_options=a2a_ledger.card_options_text(CARDS), payment_method_id="pm_newest",
                         last_error_code="card_choice_required", buyer_action_expires_at=FUTURE, **columns)
    return rail_id


async def _read(rail_id):
    ensure = purchases.ensure_reap_parent if rail_id.startswith("rp_") else purchases.ensure_a2a_parent
    await ensure(rail_id, basis="backfill")
    answer = await _internal(rail_id)
    assert answer.status_code == 200, answer.text
    return answer.json()


async def _stated(rail_id):
    return (await a2a_ledger.get_purchase_internal(rail_id))["stated_payment_method"]


async def _choose(rail_id, body):
    await purchases.ensure_a2a_parent(rail_id, basis="backfill")
    return await _request("POST", f"{INTERNAL}/{rail_id}/card-choice", agent=False, json=body,
                          headers={"X-Internal-Key": READ_KEY, "X-Agenpas-Agent-Id": AGENT})


def _error(answer):
    body = answer.json()
    return body.get("error") if isinstance(body.get("error"), str) else (body.get("detail") or {}).get("error")


def _kind(rail_id, network, step="card_binding"):
    return {**_offer(rail_id, step), "card_network": network}


# ── what the page is offered ─────────────────────────────────────────────────────────────────


async def test_both_places_that_add_a_card_offer_the_kinds_that_can_pay(kinds):
    for rail_id in (await _first(), await _choosing()):
        assert (await _read(rail_id))["card_networks"] == BOTH


async def test_with_the_switch_off_the_read_is_the_one_it_was(kinds):
    for rail_id in (await _first(), await _choosing()):
        on = await _read(rail_id)
        kinds.delenv(payment_programs.CARD_KIND_ENV)
        off = await _read(rail_id)
        kinds.setenv(payment_programs.CARD_KIND_ENV, "1")
        on.pop("card_networks")
        for body in (on, off):
            body["consent"].pop("offer", None)  # minted per read
        assert off == on


@pytest.mark.parametrize("setting,value", [
    (a2a_rail.MC_FLAG, "0"), (a2a_rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV, "0"), (payment_programs.OFF_ENV, "a2a_agentpay")])
async def test_with_no_kind_on_that_has_a_page_of_its_own_nothing_is_asked(kinds, setting, value):
    kinds.setenv(setting, value)
    assert "card_networks" not in await _read(await _first())


async def test_a_kind_that_does_not_pay_in_the_currency_is_not_offered(kinds):
    assert "card_networks" not in await _read(await _first(currency="SGD"))


async def test_once_the_partners_one_page_takes_every_card_the_kinds_are_one_again(kinds):
    """Taking `own_card_page` off the row is all it takes: the page then has its one "Add a new card"."""
    import dataclasses
    kinds.setattr(payment_programs, "PROGRAMS", tuple(dataclasses.replace(p, own_card_page=False) for p in payment_programs.PROGRAMS))
    for rail_id in (await _first(), await _choosing()):
        assert "card_networks" not in await _read(rail_id)
    assert [p.name for p in payment_programs.programs_for(payment_programs.MASTERCARD, "USD")] == ["a2a_agentpay"]  # it still pays


@pytest.mark.parametrize("stated,offered", [("card:mastercard", ["mastercard"]), ("card:visa", ["visa"]), ("card:amex", None)])
async def test_what_the_buyer_told_the_agent_is_not_asked_again(kinds, stated, offered):
    for rail_id in (await _first(stated_payment_method=stated), await _choosing(stated_payment_method=stated)):
        assert (await _read(rail_id)).get("card_networks") == offered


@pytest.mark.parametrize("where,columns", [
    ("first", {"buyer_action_kind": "card_binding", "buyer_action_url": URLS["A_bind"]}),
    ("choosing", {"card_new_requested_at": "2026-12-01 00:00:00"}), ("choosing", {"card_confirmed_at": "2026-12-01 00:00:00"}),
    ("choosing", {"payment_token_id": "ptk_1"}),
])
async def test_nothing_is_offered_once_no_press_opens_the_card_page(kinds, where, columns):
    rail_id = await (_first if where == "first" else _choosing)(**columns)
    assert "card_networks" not in await _read(rail_id)


async def test_the_other_rail_never_offers_it(kinds):
    rail_id = await _reap("R", "needs_enrollment")
    assert "card_networks" not in await _read(rail_id)


def test_a_row_read_without_the_column_offers_nothing(kinds):
    assert payment_programs.networks_offered("a2a", {"currency": "USD"}) == []
    assert payment_programs.networks_offered("a2a", {"currency": "USD", "stated_payment_method": None}) == BOTH


async def test_a_read_that_fails_drops_it_and_never_the_body(kinds):
    rail_id = await _first()

    async def failing(*a, **k):
        raise RuntimeError("no")

    await purchases.ensure_a2a_parent(rail_id, basis="backfill")
    kinds.setattr(payment_programs, "networks_offered", lambda *a: (_ for _ in ()).throw(RuntimeError("no")))
    assert "card_networks" not in await _read(rail_id)


@pytest.mark.parametrize("code,network", [("bound_sent:0:agentpay", "mastercard"), ("bound_sent:2:agentpay:retry1", "mastercard"),
                                          ("bound_sent:1", None), (None, None)])
async def test_the_page_for_one_kind_of_card_says_which(kinds, code, network):
    page = {"buyer_action_kind": "card_binding", "buyer_action_url": URLS["A_bind"], "last_error_code": code}
    rail_id = await _a2a("needs_payment_method", buyer_action_expires_at=FUTURE, **page)
    assert "card_page_network" not in await _read(rail_id)  # its terms are not accepted: no page to open yet
    assert (await _post(rail_id, _offer(rail_id, "card_binding"))).status_code == 201
    assert (await _read(rail_id)).get("card_page_network") == network
    kinds.delenv(payment_programs.CARD_KIND_ENV)
    assert "card_page_network" not in await _read(rail_id)


# ── the first card: with the card step's terms ───────────────────────────────────────────────


@pytest.mark.parametrize("network", BOTH)
async def test_the_kind_is_recorded_with_the_terms(kinds, network):
    rail_id = await _first()
    answer = await _post(rail_id, _kind(rail_id, network))
    assert answer.status_code == 201, answer.text
    assert await _stated(rail_id) == {"visa": payment_programs.VISA, "mastercard": payment_programs.MASTERCARD}[network]
    assert [r["step"] for r in await _rows()] == ["card_binding"]
    assert "card_networks" not in await _read(rail_id)  # accepted: the worker asks for that page now
    assert (await _post(rail_id, _kind(rail_id, network))).status_code == 200


async def test_the_first_press_wins_over_a_second_tab(kinds):
    rail_id = await _first()
    assert (await _post(rail_id, _kind(rail_id, "mastercard"))).status_code == 201
    late = await _post(rail_id, _kind(rail_id, "visa"))
    assert (late.status_code, _error(late)) == (409, "consent_stale")
    assert await _stated(rail_id) == payment_programs.MASTERCARD


async def test_a_page_that_sends_no_kind_goes_on_as_before(kinds):
    rail_id = await _first()
    assert (await _post(rail_id, _offer(rail_id, "card_binding"))).status_code == 201
    assert await _stated(rail_id) is None


async def test_a_kind_that_is_not_on_offer_records_nothing(kinds):
    rail_id = await _first()
    kinds.setenv(a2a_rail.MC_FLAG, "0")
    await _refused(rail_id, _kind(rail_id, "mastercard"), 409, "consent_stale")
    await _refused(rail_id, _kind(rail_id, "amex"), 409, "consent_stale")
    kinds.setenv(a2a_rail.MC_FLAG, "1")
    kinds.delenv(payment_programs.CARD_KIND_ENV)
    await _refused(rail_id, _kind(rail_id, "visa"), 409, "consent_stale")
    kinds.setenv(payment_programs.CARD_KIND_ENV, "1")
    kinds.delenv(purchase_consent.GATE_ENV)
    await _refused(rail_id, _kind(rail_id, "visa"), 409, "consent_stale")
    assert await _stated(rail_id) is None


@pytest.mark.parametrize("network", ["", "Visa", "a card", "shop_pay", 1, None, ["visa"]])
async def test_a_kind_we_do_not_know_is_no_consent_body(kinds, network):
    rail_id = await _first()
    await _refused(rail_id, _kind(rail_id, network), 400, "consent_refused")


async def test_only_the_card_steps_terms_take_a_kind(kinds):
    rail_id = await _choosing()
    await _refused(rail_id, _kind(rail_id, "visa", step="approval"), 400, "consent_refused")


async def test_a_refusal_after_the_check_leaves_no_kind_behind(kinds):
    import routes.agent_internal_commerce_purchases as internal
    rail_id = await _first()

    async def busy(*a):
        return "busy"

    kinds.setattr(internal, "_bind_browser", busy)
    kinds.setenv(a2a_ledger.BROWSER_MEMORY_ENABLED_ENV, "1")
    answer = await _post(rail_id, {**_kind(rail_id, "visa"), "browser_buyer": "a" * 64})
    assert (answer.status_code, _error(answer)) == (409, "browser_busy")
    assert await _stated(rail_id) is None and await _rows() == []


async def test_a_kind_that_is_not_written_leaves_no_terms_accepted(kinds):
    rail_id = await _first()

    async def lost(*a):
        return False

    with kinds.context() as m:
        m.setattr(a2a_ledger, "state_card_kind", lost)
        assert (await _post(rail_id, _kind(rail_id, "visa"))).status_code == 503
    assert await _rows() == [] and await _stated(rail_id) is None


# ── a new card from the saved ones ───────────────────────────────────────────────────────────


async def _agreed(rail_id):
    assert (await _post(rail_id, {**_offer(rail_id, "approval"), "also": "card_binding"})).status_code == 201


@pytest.mark.parametrize("network", BOTH)
async def test_the_kind_is_recorded_with_the_request_for_a_new_card(kinds, network):
    rail_id = await _choosing()
    await _agreed(rail_id)
    answer = await _choose(rail_id, {"new_card": True, "card_network": network})
    assert answer.status_code == 200, answer.text
    assert answer.json()["card_choice"]["new_card"] is True and "card_networks" not in answer.json()
    row = await a2a_ledger.get_purchase_internal(rail_id)
    assert row["stated_payment_method"] == f"card:{network}" and row["card_new_requested_at"] is not None


async def test_a_new_card_of_a_kind_not_on_offer_is_stale_and_asks_for_nothing(kinds):
    rail_id = await _choosing()
    await _agreed(rail_id)
    kinds.setenv(a2a_rail.MC_FLAG, "0")
    answer = await _choose(rail_id, {"new_card": True, "card_network": "mastercard"})
    assert (answer.status_code, _error(answer)) == (409, "card_choice_stale")
    row = await a2a_ledger.get_purchase_internal(rail_id)
    assert row["stated_payment_method"] is None and row["card_new_requested_at"] is None


async def test_a_new_card_without_a_kind_goes_on_as_before(kinds):
    rail_id = await _choosing()
    await _agreed(rail_id)
    assert (await _choose(rail_id, {"new_card": True})).status_code == 200
    assert await _stated(rail_id) is None


async def test_a_request_the_purchase_does_not_take_leaves_no_kind_behind(kinds):
    rail_id = await _choosing()
    await _agreed(rail_id)
    await database.execute("UPDATE a2a_rail_purchases SET claimed_by = 'w1' WHERE id = :i", {"i": rail_id})
    answer = await _choose(rail_id, {"new_card": True, "card_network": "mastercard"})
    assert (answer.status_code, _error(answer)) == (409, "card_choice_stale")
    assert await _stated(rail_id) is None


@pytest.mark.parametrize("body", [
    {"new_card": True, "card_network": "nope"}, {"new_card": True, "card_network": None}, {"card_network": "visa"},
    {"new_card": True, "card_network": "visa", "more": 1}, {"saved_card": True, "card_network": "visa"},
    {"handle": "a" * 24, "card_network": "visa"}])
async def test_any_other_body_is_refused(kinds, body):
    rail_id = await _choosing()
    await _agreed(rail_id)
    answer = await _choose(rail_id, body)
    assert (answer.status_code, _error(answer)) == (400, "invalid_card_choice")
    assert await _stated(rail_id) is None


@pytest.mark.parametrize("switch", [True, False])
async def test_going_back_to_the_saved_cards_takes_the_kind_back(kinds, switch):
    rail_id = await _choosing()
    await _agreed(rail_id)
    assert (await _choose(rail_id, {"new_card": True, "card_network": "mastercard"})).status_code == 200
    if not switch:
        kinds.delenv(payment_programs.CARD_KIND_ENV)
    assert (await _choose(rail_id, {"saved_card": True})).status_code == 200
    assert await _stated(rail_id) == (None if switch else payment_programs.MASTERCARD)


# ── a buyer with no card yet, on the choice ──────────────────────────────────────────────────


async def test_the_read_and_the_answer_of_a_choice_with_no_saved_card(kinds):
    rail_id = await _a2a("quoting", card_options=a2a_ledger.FIRST_CARD_TEXT, last_error_code="card_choice_required",
                         buyer_action_expires_at=FUTURE)
    body = await _read(rail_id)
    choice = body["card_choice"]
    assert (choice["first_card"], choice["cards"], choice["confirmed"], choice["new_card"]) == (True, [], False, False)
    assert body["card_networks"] == BOTH and body["consent"]["also"] == "card_binding"
    refused = await _choose(rail_id, {"new_card": True, "card_network": "visa"})
    assert (refused.status_code, _error(refused)) == (409, "consent_required")
    await _agreed(rail_id)
    stale = await _choose(rail_id, {"handle": "a" * 24})
    assert (stale.status_code, _error(stale)) == (409, "card_choice_stale")
    asked = await _choose(rail_id, {"new_card": True, "card_network": "mastercard"})
    assert asked.status_code == 200, asked.text
    assert (asked.json()["card_choice"]["first_card"], asked.json()["card_choice"]["new_card"]) == (True, True)
    assert "can_use_saved_card" not in asked.json() and await _stated(rail_id) == payment_programs.MASTERCARD
    public = await _request("GET", f"/agent/v2/commerce/purchases/{rail_id}")
    assert "first_card" not in public.text and "card_choice\":" not in public.text.replace("card_choice_required", "")

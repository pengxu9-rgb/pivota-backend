"""A buyer with no card approves the purchase while adding one (AGENPAS_APPROVE_WITH_FIRST_CARD_ENABLED; a2a_rail_worker
`_approves_with_first_card`): the price is locked FIRST and the purchase waits on the same card choice as everybody's, with no
saved card. What is pinned: nothing of the buyer's goes to the rail before they approve; the amount they approve is the locked
one and the token is asked for exactly that; the card they add is the only one it is asked on; and off, or wherever the
purchase is not that plain, the card comes first as before. On SQLite, through the REAL A2A client against the worker tests'
fake rail; tests/test_a2a_first_card_approval_postgres.py runs these on Postgres.
"""

from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
import db.a2a_rail_ledger as ledger  # noqa: E402
from services.payment_orchestration import (  # noqa: E402
    a2a_delivery_details, a2a_purchase_view, a2a_rail, a2a_rail_worker as worker, a2a_ship_to, purchase_consent)

from tests.test_a2a_rail_card_choice import AGENT, OWNER, _approval_consent, picker_on  # noqa: E402,F401
from tests.test_a2a_rail_worker import (  # noqa: E402,F401
    ACTIVE, ADD_PAGE, EMAIL, PAGE, VISA, Rail, _ago, _db, _methods, _open, _row, _state_method, _step, _visa_page, token_step_on)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")

VIEW, ADD, MINT = "payment.method-view#submit", "payment.method-add#submit", "payment.token-setup#submit"
ADDRESS = {"firstName": "Pat", "lastName": "Example", "phone": "+15550100", "addressLine1": "1 Example St",
           "city": "Placeholder City", "region": "CA", "postalCode": "00000", "country": "US"}
NEW = {**ACTIVE, "id": "pm_new", "payment_brand": "visa", "last4": "7777", "created_at": "2026-11-26T12:00:00Z"}
WAITS = ledger.CARD_CHOICE_REQUIRED


@pytest.fixture(autouse=True)
def on(monkeypatch, picker_on):  # noqa: F811
    monkeypatch.setenv(worker.FIRST_CARD_APPROVAL_ENABLED_ENV, "1")
    monkeypatch.setenv(a2a_rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV, "1")
    for name in (ledger.BROWSER_MEMORY_ENABLED_ENV, a2a_rail.MC_FLAG, worker.A2A_RAIL_CHECKOUT_CEILING_MAX_MINOR_ENV):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


async def _next(rail, pid):
    await _ago("next_poll_at", 1, purchase_id=pid)
    return await _step(rail, pid)


async def _waiting(**kw):
    """A buyer with no card, waiting on the choice: two looks at the cards, nothing else sent."""
    pid = (await _open(**{"shipping_address": ADDRESS, **kw}))["id"]
    rail = Rail().on(VIEW, _methods(), _methods())
    assert await _step(rail, pid) == "first_card"
    assert await _next(rail, pid) == WAITS
    assert rail.actions() == [VIEW, VIEW] and EMAIL not in repr(rail.sent)
    return pid


async def _choice(pid):
    return await ledger.get_card_choice_for_owner(pid, AGENT, OWNER)


async def test_the_price_is_locked_and_the_page_offers_only_to_add_a_card():
    pid = await _waiting()
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["payment_method_id"], row["payment_token_id"]) == ("quoting", WAITS, None, None)
    assert row["quoted_total_minor"] == worker.checkout_ceiling(row)[0] > row["our_price_minor"]
    choice = await _choice(pid)
    assert (choice["first_card"], choice["options"], choice["confirmed"], choice["new_card"]) == (True, [], False, False)
    assert choice["expires_at"] is not None
    view = a2a_purchase_view.build_view(row)
    assert view["card_choice_required"]["expires_at"] == row["buyer_action_expires_at"]
    # It waits as every choice does: another look changes nothing, and the deadline stays.
    assert await _next(Rail().on(VIEW, _methods()), pid) == WAITS
    assert (await _row(pid))["buyer_action_expires_at"] == row["buyer_action_expires_at"]


async def test_the_approval_goes_on_with_the_card_they_add_for_the_amount_they_saw():
    pid = await _waiting()
    seen = (await _row(pid))["quoted_total_minor"]
    await _approval_consent(pid)
    assert await ledger.request_new_card(pid, AGENT, OWNER) is not None
    rail = Rail().on(ADD, ADD_PAGE)
    assert await _next(rail, pid) == "binding_page_issued"
    assert rail.actions() == [ADD] and rail.sent[0][1] == {"user_email": EMAIL}
    assert (await _row(pid))["buyer_action_url"] == PAGE
    # Another card of theirs never stands in for the one they are adding.
    assert await _next(Rail().on(VIEW, _methods(VISA, {**NEW, "status": "PENDING"})), pid) == "waiting_on_buyer"
    assert await _next(Rail().on(VIEW, _methods(VISA, NEW)), pid) == "method_ready"
    rail = Rail().on(VIEW, _methods(VISA, NEW)).on(MINT, _visa_page())
    assert await _next(rail, pid) == "approval_page_issued"
    [payload] = [sent for key, sent, _ in rail.sent if key == MINT]
    assert (payload["payment_method_id"], payload["amount_cents"]) == ("pm_new", seen)
    row = await _row(pid)
    assert (row["state"], row["quoted_total_minor"], row["card_last4"]) == ("awaiting_authorization", seen, "7777")


@pytest.mark.parametrize("stated,mastercard,sent", [
    ("card:mastercard", "1", {"brand": "mastercard_agentpay"}), ("card:visa", "1", {"user_email": EMAIL}), (None, None, {"user_email": EMAIL})])
async def test_the_page_that_opens_is_the_one_for_the_kind_they_picked(on, stated, mastercard, sent):
    if mastercard:
        on.setenv(a2a_rail.MC_FLAG, mastercard)
    pid = await _waiting()
    await _approval_consent(pid)
    if stated:
        await _state_method(pid, stated)
    assert await ledger.request_new_card(pid, AGENT, OWNER) is not None
    rail = Rail().on(ADD, ADD_PAGE)
    assert await _next(rail, pid) == "binding_page_issued" and rail.sent[0][1] == sent


async def test_a_mastercard_whose_page_is_off_in_the_worker_ends_with_nothing_asked_of_the_rail(on):
    """`web` offers the kinds from its own settings. Said before the price or picked on the page: never the ordinary page."""
    async def ended(purchase, rail):
        assert await _next(rail, purchase) == "failed" and ADD not in rail.actions()
        row = await _row(purchase)
        assert (row["state"], row["last_error_code"], row["pending_write"], row["payment_token_id"]) == ("failed", worker.MC_PAGE_OFF, None, None)

    early = (await _open(shipping_address=ADDRESS))["id"]
    await _state_method(early, "card:mastercard")
    await ended(early, Rail().on(VIEW, _methods()))
    pid = await _waiting()
    await _approval_consent(pid)
    await _state_method(pid, "card:mastercard")
    assert await ledger.request_new_card(pid, AGENT, OWNER) is not None
    await ended(pid, Rail())


async def test_without_the_approval_nothing_is_asked_of_the_rail():
    pid = await _waiting()
    assert await ledger.request_new_card(pid, AGENT, OWNER) is not None  # the page's route refuses it before this
    rail = Rail()
    assert await _next(rail, pid) == "failed" and rail.actions() == []
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["payment_token_id"]) == ("failed", worker.APPROVAL_CONSENT_MISSING, None)


async def test_a_card_added_elsewhere_meanwhile_is_offered_as_a_saved_one():
    pid = await _waiting()
    assert await _next(Rail().on(VIEW, _methods(VISA)), pid) == WAITS
    choice = await _choice(pid)
    assert "first_card" not in choice and [o["id"] for o in choice["options"]] == ["pm_visa"] and choice["selected"] == "pm_visa"


async def test_the_address_can_be_corrected_while_they_decide(on):
    on.setenv(a2a_ship_to.ENABLED_ENV, "1")
    on.setenv(a2a_delivery_details.CHANGE_ENABLED_ENV, "1")
    pid = await _waiting()
    row = await _row(pid)
    assert a2a_delivery_details.changeable(row) is True and "ship_to" in a2a_ship_to.for_row(row)
    key, corrected = "k" * 40, {**ADDRESS, "email": "new@example.test", "addressLine1": "2 Example St"}
    out = await a2a_delivery_details.change_on_page(
        pid, AGENT, OWNER, {**corrected, "ship_to_ref": a2a_delivery_details.reference(row, key)}, key)
    assert out == {"changed": True}
    assert (await _row(pid))["shipping_address"]["addressLine1"] == "2 Example St"
    assert await ledger.request_new_card(pid, AGENT, OWNER) is not None
    assert a2a_delivery_details.changeable(await _row(pid)) is False


async def test_it_ends_with_its_deadline_and_nothing_was_asked_for():
    from services.payment_orchestration import a2a_expiry
    pid = await _waiting()
    await _ago("buyer_action_expires_at", 5, purchase_id=pid)
    assert await _choice(pid) is None and await ledger.request_new_card(pid, AGENT, OWNER) is None
    await a2a_expiry.expire_overdue_purchases()
    row = await _row(pid)
    assert (row["state"], row["payment_token_id"], row["buyer_email"]) == ("expired", None, None)


async def test_an_unseen_request_for_the_card_page_is_read_then_asked_again():
    import httpx
    pid = await _waiting()
    await _approval_consent(pid)
    await ledger.request_new_card(pid, AGENT, OWNER)
    await _next(Rail().on(ADD, httpx.ConnectTimeout("boom")), pid)
    assert (await _row(pid))["pending_write"] == ADD
    assert await _next(Rail().on(VIEW, _methods()), pid) == "reconciled"
    assert await _next(Rail().on(ADD, ADD_PAGE), pid) == "binding_page_issued"


@pytest.mark.parametrize("name,value", [
    (worker.FIRST_CARD_APPROVAL_ENABLED_ENV, "0"), (ledger.BROWSER_MEMORY_ENABLED_ENV, "1"),
    (a2a_rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV, "0"), (worker.A2A_RAIL_TOKEN_STEP_ENABLED_ENV, "0")])
async def test_with_a_switch_that_says_no_the_card_comes_first_as_before(on, name, value):
    on.setenv(name, value)
    pid = (await _open(shipping_address=ADDRESS))["id"]
    assert await _step(Rail().on(VIEW, _methods()), pid) == ledger.CARD_CONSENT_REQUIRED
    assert (await _row(pid))["state"] == "needs_payment_method"


async def test_a_contact_the_checkout_could_not_be_sent_keeps_the_card_first():
    pid = (await _open(shipping_address={k: v for k, v in ADDRESS.items() if k != "phone"}))["id"]
    assert await _step(Rail().on(VIEW, _methods()), pid) == ledger.CARD_CONSENT_REQUIRED


async def test_a_buyer_with_a_card_waits_on_their_cards_as_before():
    pid = (await _open(shipping_address=ADDRESS))["id"]
    assert await _step(Rail().on(VIEW, _methods(VISA)), pid) == "method_ready"
    assert await _next(Rail().on(VIEW, _methods(VISA)), pid) == WAITS
    assert "first_card" not in await _choice(pid)


@pytest.mark.parametrize("when", ["before the price", "while it waits"])
async def test_the_choice_turned_off_meanwhile_ends_it_with_nothing_asked_for(on, when):
    if when == "while it waits":
        pid = await _waiting()
    else:
        pid = (await _open(shipping_address=ADDRESS))["id"]
        assert await _step(Rail().on(VIEW, _methods()), pid) == "first_card"
    on.delenv(ledger.CARD_PICKER_ENABLED_ENV)
    rail = Rail().on(VIEW, _methods(), _methods())
    for _ in range(3):
        if (await _row(pid))["state"] != "quoting":
            break
        await _next(rail, pid)
    row = await _row(pid)
    assert (row["state"], row["payment_token_id"]) == ("failed", None) and set(rail.actions()) <= {VIEW}


async def test_the_switch_turned_off_meanwhile_changes_nothing_for_one_on_its_way(on):
    pid = await _waiting()
    on.delenv(worker.FIRST_CARD_APPROVAL_ENABLED_ENV)
    await _approval_consent(pid)
    await ledger.request_new_card(pid, AGENT, OWNER)
    assert await _next(Rail().on(ADD, ADD_PAGE), pid) == "binding_page_issued"


def test_a_reader_that_does_not_know_the_mark_finds_no_cards():
    assert ledger.decode_card_options(ledger.FIRST_CARD_TEXT) is None and ledger.went_back(ledger.FIRST_CARD_TEXT) == 0
    assert ledger.cards_before(ledger.FIRST_CARD_TEXT) == [] and not ledger.new_card_spent(ledger.FIRST_CARD_TEXT)


@pytest.mark.parametrize("bad", [{"options": [{"id": "pm_visa", "network": "visa", "last4": "4242", "added_at": None}]},
                                 {"default_method_id": "pm_visa"}, {"went_back": 1}, {"late": ["pm_visa"]}])
async def test_a_first_card_has_no_options(bad):
    with pytest.raises(ValueError):
        await ledger.park_for_card_choice_as_holder(
            "ap_" + "0" * 24, "w1", **{"options": [], "default_method_id": None, "expires_at": worker._later(60),
                                       "next_poll_at": worker._later(1), "first_card": True, **bad})

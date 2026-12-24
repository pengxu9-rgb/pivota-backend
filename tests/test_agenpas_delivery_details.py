"""The delivery details of an open A2A purchase, outside the AgenPaz page's first form: given in the chat (POST
/agent/v2/commerce/purchases/{id}/delivery-details) and changed on the page before the approval (POST
/agent/internal/commerce/purchases/{id}/ship-to). The rule is services/payment_orchestration/a2a_delivery_details.

The routes and the worker are the real ones, on the minimal app of tests/test_agenpas_shipping_address (never `main`);
tests/test_agenpas_delivery_details_postgres.py runs the same tests on Postgres.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
from datetime import datetime, timedelta, timezone

import pytest

from db.database import IS_POSTGRES, database
import db.a2a_rail_ledger as a2a_ledger
import db.agent_purchase_ledger as purchases
import db.reap_agentic_ledger as reap_ledger
import routes.agent_commerce_purchases as unified_routes
import routes.agent_internal_commerce_purchases as internal_routes
from db.buyer_vault import hash_agent_user_ref
from services.payment_orchestration import a2a_delivery_details as details
from services.payment_orchestration import a2a_rail_worker as worker
from services.payment_orchestration import a2a_ship_to, purchase_consent
from services.payment_orchestration import a2a_shipping_address as shipping_capture
import tests.test_a2a_rail_checkout as ck

# The minimal app, its fixtures (autouse) and helpers; never a test function, so nothing is collected twice.
from tests.test_agenpas_shipping_address import (  # noqa: F401
    ADDRESS, AGENT, BASE, CALLER, EMAIL, INTERNAL, KEY, NEEDLES, OTHER_AGENT, USER_REF, _app_log, _approval_consent, _auth,
    _create, _db, _env, _error, _form, _headers, _http, _no_network, _says, _step, _store_partial, _submit, app, stubs,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")

NEW = {"firstName": "Samnew", "lastName": "Otherly", "phone": "+15125550142", "addressLine1": "9 Changed Road",
       "city": "Newtown", "region": "CA", "postalCode": "94199", "country": "US"}
NEW_EMAIL = "samnew@example.test"
NEW_NEEDLES = tuple(v for v in (NEW_EMAIL, *NEW.values()) if len(v) > 3)
CARDS = [{"id": "pm_newest", "network": "visa", "last4": "4242", "added_at": "2026-11-20T00:00:00Z"},
         {"id": "pm_older", "network": "visa", "last4": "1881", "added_at": "2026-10-02T00:00:00Z"}]
SWITCHES = {details.CHANGE_ENABLED_ENV: "1", details.CHAT_ENABLED_ENV: "1", a2a_ship_to.ENABLED_ENV: "1"}


@pytest.fixture(autouse=True)
def _switches(_env, monkeypatch):
    for name, value in SWITCHES.items():
        monkeypatch.setenv(name, value)
    # What `mount` recorded for another file of the same run (its dial off): the page would then offer no terms here.
    monkeypatch.setattr(purchase_consent, "_WRITE_MOUNTED", None)


@pytest.fixture(autouse=True)
async def _consents(_db):
    await database.execute("DELETE FROM agent_purchase_consents")


async def _row(pid):
    return await a2a_ledger.get_purchase_internal(pid)


async def _set(pid, **columns):
    await database.execute(f"UPDATE a2a_rail_purchases SET {', '.join(f'{k} = :{k}' for k in columns)} WHERE id = :id",
                           {**columns, "id": pid})


# ── from the chat ────────────────────────────────────────────────────────────────────────────


def _buyer(email=EMAIL, address=ADDRESS):
    return {"buyer": {**({"email": email} if email is not None else {}),
                      **({"shipping_address": dict(address)} if address is not None else {})}}


async def _tell(pid, body=None, **kwargs):
    return await _http("POST", f"{BASE}/{pid}/delivery-details", json=_buyer() if body is None else body, **kwargs)


async def _open(**over):
    """An open purchase that waits for its delivery details; nobody accepted any terms."""
    return await _create(consented=False, email=None, **over)


async def test_what_the_buyer_said_in_the_chat_is_added_to_the_open_purchase_and_it_goes_on(caplog):
    pid = await _open()
    assert await _step(ck.Rail(), pid) == worker.SHIPPING_ADDRESS_REQUIRED  # parked, waiting for the buyer
    with caplog.at_level(logging.DEBUG):
        answer = await _tell(pid)
        again = await _tell(pid)
    assert answer.status_code == 200, answer.text
    assert (answer.json()["delivery_details"], answer.json()["rail_purchase_id"]) == ("added", pid)
    assert "next_action" not in answer.json() and answer.headers["cache-control"] == "no-store"
    assert (again.status_code, again.json()["delivery_details"]) == (200, "already_saved")
    row = await _row(pid)
    assert (row["buyer_email"], row["shipping_address"], row["last_error_code"]) == (EMAIL, ADDRESS, None)
    # Said once in the audit line, by the purchase alone; no value in an answer or a log.
    assert caplog.text.count("delivery details added from the chat") == 1
    for text in (answer.text, again.text, _app_log(caplog)):
        assert not [n for n in NEEDLES if _says(text, n)]
    # The worker takes it from there, as after the page's form.
    assert await _step(ck.Rail().on("payment.method-view#submit", ck._methods(ck.VISA)), pid) == "method_ready"


async def test_by_the_parents_id_too():
    pid = await _open()
    parent = (await purchases.get_by_rail_id_for_agent("a2a", pid, AGENT))["id"]
    assert (await _tell(parent)).status_code == 200
    assert (await _row(pid))["shipping_address"] == ADDRESS


async def test_only_what_is_missing_is_filled():
    pid = await _create(consented=False)  # opened with the email
    assert (await _tell(pid, _buyer(email=None))).status_code == 200
    assert ((await _row(pid))["buyer_email"], (await _row(pid))["shipping_address"]) == (EMAIL, ADDRESS)
    # An address with parts missing counts as none: it is asked for whole, and taken whole.
    pid = await _create(consented=False, idempotency_key="k-2")
    await _store_partial(pid)
    short = await _tell(pid, _buyer(email=None, address={"city": "Newtown"}))
    assert short.status_code == 422 and short.json()["field_errors"]["addressLine1"] == "required"
    assert (await _tell(pid, _buyer(email=None))).status_code == 200
    assert (await _row(pid))["shipping_address"] == ADDRESS


@pytest.mark.parametrize("body", [_buyer(address=NEW), _buyer(email=NEW_EMAIL), _buyer(NEW_EMAIL, NEW), _buyer(None, NEW)],
                         ids=["address", "email", "both", "address_alone"])
@pytest.mark.parametrize("by", ["create", "page", "chat"])
async def test_the_chat_never_replaces_what_is_there(by, body):
    if by == "create":
        pid = await _create(consented=False, address=dict(ADDRESS))
    else:
        pid = await _create(email=None)
        assert (await (_submit(pid) if by == "page" else _tell(pid))).status_code == 200
    other = await _tell(pid, body)
    assert (other.status_code, _error(other)) == (409, "delivery_details_already_set")
    assert not [n for n in (*NEEDLES, *NEW_NEEDLES) if _says(other.text, n)]
    row = await _row(pid)
    assert (row["buyer_email"], row["shipping_address"]) == (EMAIL, ADDRESS)


async def test_another_email_is_refused_whole_even_when_the_address_is_missing():
    pid = await _create(consented=False)
    resp = await _tell(pid, _buyer(NEW_EMAIL))
    assert (resp.status_code, _error(resp)) == (409, "delivery_details_already_set")
    assert (await _row(pid))["shipping_address"] is None


async def test_the_page_and_the_chat_at_once_one_wins():
    pid = await _create(email=None)
    page, chat = await asyncio.gather(
        asyncio.create_task(_submit(pid, _form(addressLine1="1 First St")), context=contextvars.Context()),
        asyncio.create_task(_tell(pid), context=contextvars.Context()))
    assert sorted([page.status_code, chat.status_code]) == [200, 409], (page.text, chat.text)
    assert (await _row(pid))["shipping_address"]["addressLine1"] == ("1 First St" if page.status_code == 200 else ADDRESS["addressLine1"])


@pytest.mark.parametrize("body,errors", [
    (_buyer(address=None), {f: "required" for f in shipping_capture.REQUIRED_ADDRESS_FIELDS}),
    (_buyer(email=None), {"email": "required"}),
    (_buyer(email="not-an-email"), {"email": "invalid"}),
    (_buyer(address={**ADDRESS, "country": "CA"}), {"country": "unsupported"}),
    (_buyer(address={**ADDRESS, "city": 12}), {"city": "invalid"}),
    (_buyer(address={**ADDRESS, "firstName": "\u3164"}), {"firstName": "invalid"}),  # reads as nothing: the page could not show it
    (_buyer(address={**ADDRESS, "addressLine2": "4111 1111 1111 1111"}), {"addressLine2": "invalid"}),
], ids=["no_address", "no_email", "email", "country", "not_text", "unseen", "card_number"])
async def test_what_cannot_be_taken_is_a_422_naming_fields_never_values(body, errors):
    pid = await _open()
    resp = await _tell(pid, body)
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"status": "error", "error": "invalid_delivery_details", "field_errors": errors}
    row = await _row(pid)
    assert (row["buyer_email"], row["shipping_address"]) == (None, None)


@pytest.mark.parametrize("raw", [
    b"", b"no json", b"[]", b"{}", b'{"buyer": null}', b'{"buyer": {}}', b'{"buyer": {"email": "a@example.test"}, "x": 1}',
    b'{"buyer": {"email": "a@example.test", "consent_version": "v"}}', b'{"buyer": {"shipping_address": "1 Main St"}}',
    b'{"buyer": {"shipping_address": null}}', b'{"buyer": {"shipping_address": {"email": "a@example.test"}}}',
])
async def test_any_other_body_is_refused_whole(raw):
    pid = await _open()
    resp = await _http("POST", f"{BASE}/{pid}/delivery-details", content=raw, headers={"content-type": "application/json"})
    assert (resp.status_code, _error(resp)) == (400, "invalid_request")
    assert (await _row(pid))["buyer_email"] is None


async def test_another_buyers_purchase_and_none_are_the_same_404():
    pid = await _open()
    answers = [await _tell("ap_" + "0" * 24), await _tell("pp_" + "0" * 24), await _tell("nonsense")]
    CALLER.agent_user_ref = "user-somebody-else"
    answers.append(await _tell(pid))
    CALLER.agent_id, CALLER.agent_user_ref = OTHER_AGENT, USER_REF
    answers.append(await _tell(pid))
    assert [(r.status_code, _error(r)) for r in answers] == [(404, "purchase_not_found")] * 5
    assert (await _row(pid))["buyer_email"] is None


@pytest.mark.parametrize("columns,code", [
    ({"state": "expired"}, "purchase_ended"), ({"state": "completed"}, "purchase_ended"),
    ({"state": "paying"}, "delivery_details_closed"), ({"state": "needs_payment_method"}, "delivery_details_closed"),
    ({"last_error_code": "money_result_seen"}, "delivery_details_closed"),
    ({"contact_purged_at": datetime(2026, 11, 1, tzinfo=timezone.utc)}, "delivery_details_closed"),
    ({"buyer_action_expires_at": datetime(2026, 11, 1, tzinfo=timezone.utc)}, "delivery_details_closed"),
], ids=["expired", "completed", "paying", "card_page", "held", "purged", "too_late"])
async def test_a_purchase_that_does_not_wait_takes_nothing(columns, code):
    pid = await _open()
    await _set(pid, **columns)
    resp = await _tell(pid)
    assert (resp.status_code, _error(resp)) == (409, code)
    assert (await _row(pid))["buyer_email"] is None


@pytest.mark.parametrize("code", [
    worker.CHECKOUT_CONFIRM_UNRESOLVED, worker.CHECKOUT_TOTAL_UNVERIFIED, worker.VIC_SUBMIT_UNRESOLVED,
    "pending_write_unreconcilable"])
async def test_an_open_purchase_that_a_person_holds_takes_nothing_and_stays_as_it_was(code):
    """By the route's own look alone: the statement refuses a pending write and a money result, not the other holds."""
    pid = await _open()
    await _set(pid, last_error_code=code)
    before = await _row(pid)
    assert before["state"] == "opened" and not before["pending_write"]
    resp = await _tell(pid)
    assert (resp.status_code, _error(resp)) == (409, "delivery_details_closed")
    assert await _row(pid) == before


@pytest.mark.parametrize("buyer", [
    {"pilot": True, "checkout_scope": False}, {"pilot": False, "checkout_scope": True}, None,
], ids=["no_checkout_scope", "no_purchase_grant", "direct_without_a_grant"])
async def test_a_buyer_who_may_not_buy_gets_the_dark_404_and_nothing_is_written(monkeypatch, buyer):
    pid = await _open()
    before = await _row(pid)
    if buyer is None:  # a partner's own buyer, whose agent is on the rollout list without them
        monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", json.dumps([[AGENT, "chatgpt", "pilot", 30]]))
    else:
        monkeypatch.setitem(app.dependency_overrides, unified_routes.purchase_buyer,
                            lambda: unified_routes.OAuthBuyer(agent_user_ref=USER_REF, **buyer))
    resp = await _tell(pid)
    assert (resp.status_code, _error(resp)) == (404, "not_available")
    assert await _row(pid) == before


async def test_a_signed_in_buyer_who_may_buy_adds_their_details(monkeypatch):
    pid = await _open()
    monkeypatch.setitem(app.dependency_overrides, unified_routes.purchase_buyer, lambda: unified_routes.OAuthBuyer(
        pilot=True, checkout_scope=True, agent_user_ref=USER_REF))
    resp = await _tell(pid)
    assert (resp.status_code, resp.json().get("delivery_details")) == (200, "added")
    assert (await _row(pid))["shipping_address"] == ADDRESS


async def test_a_market_switched_off_since_is_said_by_name(monkeypatch):
    pid = await _open()
    monkeypatch.setenv("A2A_RAIL_MARKETS", "CA")
    resp = await _tell(pid)
    assert (resp.status_code, _error(resp)) == (409, "shipping_country_unsupported")


async def test_a_reap_purchase_asks_for_none():
    purchase = await reap_ledger.create_purchase(
        buyer_ref="bref_pat", agent_id=AGENT, agent_user_ref_hash=hash_agent_user_ref(USER_REF),
        merchant_domain="merchant.example", product_key="pk_1", product_name="Placeholder", quantity=1,
        currency="USD", our_price_minor=4650, buyer_email=EMAIL, shipping_address={"addressLine1": "1 Main St"})
    await purchases.ensure_reap_parent(purchase["id"], basis="backfill")
    resp = await _tell(purchase["id"])
    assert (resp.status_code, _error(resp)) == (409, "delivery_details_closed")


async def test_a_fault_is_a_503_and_quotes_nothing(monkeypatch, caplog):
    pid = await _open()

    async def broken(*a, **k):
        raise RuntimeError(f"{EMAIL} {ADDRESS['addressLine1']}")

    monkeypatch.setattr(a2a_ledger, "submit_shipping_address", broken)
    with caplog.at_level(logging.DEBUG):
        resp = await _tell(pid)
    assert resp.status_code == 503
    assert not [n for n in NEEDLES if _says(resp.text + _app_log(caplog), n)]


#: Every switch the chat needs on. The first is its own; each other one off closes it too.
NEEDED = [details.CHAT_ENABLED_ENV, details.CHANGE_ENABLED_ENV, a2a_ship_to.ENABLED_ENV, a2a_ledger.CARD_PICKER_ENABLED_ENV,
          purchase_consent.GATE_ENV, "A2A_SHIPPING_CAPTURE_ENABLED", purchases.AGENT_PURCHASE_LEDGER_ENABLED_ENV]


@pytest.mark.parametrize("name", NEEDED)
@pytest.mark.parametrize("value", [None, "0", "off", "2"])
async def test_the_chat_is_closed_with_any_switch_it_needs_off(monkeypatch, name, value):
    pid = await _open()
    monkeypatch.delenv(name) if value is None else monkeypatch.setenv(name, value)
    resp = await _tell(pid)
    assert (resp.status_code, _error(resp)) == (404, "not_available")
    assert details.chat_enabled() is (name == purchases.AGENT_PURCHASE_LEDGER_ENABLED_ENV)
    assert (await _row(pid))["buyer_email"] is None


async def test_nothing_of_this_is_on_by_itself(monkeypatch):
    for name in (details.CHAT_ENABLED_ENV, details.CHANGE_ENABLED_ENV):
        monkeypatch.delenv(name)
    assert not details.chat_enabled() and not details.change_enabled()


# ── the change on the page ───────────────────────────────────────────────────────────────────


async def _waiting(address=ADDRESS, consented=True, **columns):
    """A purchase that waits for the buyer's approval on the page, as the worker parks it."""
    pid = await _create(consented=False, address=dict(address), idempotency_key=f"k-{datetime.now().timestamp()}")
    await _set(pid, **{"state": "quoting", "card_options": a2a_ledger.card_options_text(CARDS), "payment_method_id": "pm_newest",
                       "order_id": "pvt.order", "quoted_total_minor": 6000, "last_error_code": "card_choice_required",
                       "buyer_action_expires_at": datetime.now(timezone.utc) + timedelta(seconds=1800), **columns})
    if consented:
        await _approval_consent(pid)
    return pid


async def _page(pid):
    resp = await _http("GET", f"{INTERNAL}/{pid}", headers=_headers())
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _change(pid, body=None, *, ref=None, headers=None, **over):
    body = {"email": NEW_EMAIL, **NEW, "ship_to_ref": ref or (await _page(pid)).get("ship_to_ref"), **over} if body is None else body
    return await _http("POST", f"{INTERNAL}/{pid}/ship-to", json=body, headers=headers or _headers())


async def _choose(pid, ref=None, **body):
    body = body or {"handle": a2a_ledger.card_handle(pid, "pm_older", KEY)}
    return await _http("POST", f"{INTERNAL}/{pid}/card-choice", headers=_headers(),
                       json={**body, **({"ship_to_ref": ref} if ref is not None else {})})


async def test_the_page_is_told_the_email_and_that_both_may_be_changed():
    pid = await _waiting()
    page = await _page(pid)
    assert page["ship_to"]["line1"] == ADDRESS["addressLine1"] and page["ship_to_email"] == EMAIL
    assert page["can_change_ship_to"] is True and len(page["ship_to_ref"]) == 32
    assert ADDRESS["phone"] not in json.dumps(page)  # the phone is never shown
    public = await _http("GET", f"{BASE}/{pid}")
    for needle in (*NEEDLES, "ship_to", page["ship_to_ref"]):
        assert not _says(public.text, needle), needle


async def test_the_buyers_change_is_what_the_page_then_shows_and_the_rest_stays(caplog):
    pid = await _waiting()
    before, seen = await _row(pid), await _page(pid)
    with caplog.at_level(logging.DEBUG):
        resp = await _change(pid)
    assert resp.status_code == 200, resp.text
    row = await _row(pid)
    assert (row["buyer_email"], row["shipping_address"]) == (NEW_EMAIL, NEW)
    changed = {k for k in row if row[k] != before[k]}
    assert changed <= {"buyer_email", "shipping_address", "updated_at"}, changed  # the price, the cards, the deadline stay
    page = await _page(pid)
    assert (page["ship_to"]["line1"], page["ship_to_email"]) == (NEW["addressLine1"], NEW_EMAIL)
    assert page["ship_to_ref"] != seen["ship_to_ref"]
    assert resp.headers["cache-control"] == "no-store"  # kept nowhere
    assert caplog.text.count("buyer changed the delivery details") == 1
    assert not [n for n in (*NEEDLES, *NEW_NEEDLES) if _says(_app_log(caplog), n)]


@pytest.mark.parametrize("consented", [True, False], ids=["accepted", "offered"])
async def test_the_change_answers_the_whole_read_so_the_page_goes_on_from_it(consented, monkeypatch):
    """Without the read's `consent`, the page would say "not available" beside a change that was saved."""
    pid = await _waiting(consented=consented)
    # An offer's id is made from its second, so two reads around a tick differ: one second for both.
    monkeypatch.setattr(purchase_consent, "issued_at_text", lambda moment: "2026-12-24T00:00:00Z")
    answer, page = (await _change(pid)).json(), await _page(pid)
    assert answer["consent"]["step"] == "approval" and answer["consent"]["satisfied"] is consented
    for body in (answer, page):
        assert consented or body["consent"]["offer"]["issued_at"] == "2026-12-24T00:00:00Z"
        assert body["can_change_ship_to"] is True and body["card_choice"]["cards"]
    assert answer == page


async def test_the_phone_left_out_stays_and_one_given_is_taken():
    pid = await _waiting()
    assert (await _change(pid, phone=" ")).status_code == 200
    assert (await _row(pid))["shipping_address"]["phone"] == ADDRESS["phone"]
    assert (await _change(pid)).status_code == 200
    assert (await _row(pid))["shipping_address"]["phone"] == NEW["phone"]


async def test_the_same_change_again_is_the_same_answer_and_a_page_that_showed_the_old_details_is_told():
    pid = await _waiting()
    old = (await _page(pid))["ship_to_ref"]
    assert (await _change(pid, ref=old)).status_code == 200
    assert (await _change(pid, ref=old)).status_code == 200  # the first answer was lost: the same details again
    for ref in (old, "0" * 32, "é", 7, ["x"]):
        stale = await _change(pid, ref=ref, city="Thirdtown")
        assert (stale.status_code, _error(stale)) == (409, "ship_to_changed"), ref
    assert (await _row(pid))["shipping_address"] == NEW


async def test_an_approval_brings_back_what_the_buyer_saw():
    pid = await _waiting()
    old = (await _page(pid))["ship_to_ref"]
    assert (await _change(pid)).status_code == 200  # in another tab
    for ref, body in ((old, {}), (None, {}), (old, {"new_card": True}), (None, {"new_card": True}), ("", {}), (7, {})):
        refused = await _choose(pid, ref, **body)
        assert (refused.status_code, _error(refused)) == (409, "ship_to_changed"), (ref, body)
    row = await _row(pid)
    assert (row["card_confirmed_at"], row["card_new_requested_at"]) == (None, None)
    now = (await _page(pid))["ship_to_ref"]
    assert (await _choose(pid, now)).status_code == 200
    assert (await _row(pid))["card_confirmed_at"] is not None
    # Approved: the same approval again is the same answer (whatever it brings), and nothing may be changed any more.
    assert (await _choose(pid, now)).status_code == (await _choose(pid)).status_code == 200
    page = await _page(pid)
    assert "can_change_ship_to" not in page and page["ship_to_email"] == NEW_EMAIL
    closed = await _change(pid, city="Thirdtown")
    assert (closed.status_code, _error(closed)) == (409, "ship_to_closed")
    assert (await _row(pid))["shipping_address"] == NEW


async def test_a_new_card_is_asked_for_with_what_the_buyer_saw_and_closes_the_change():
    pid = await _waiting()
    ref = (await _page(pid))["ship_to_ref"]
    assert (await _choose(pid, ref, new_card=True)).status_code == 200
    assert (await _choose(pid, new_card=True)).status_code == 200  # a repeat
    closed = await _change(pid)
    assert (closed.status_code, _error(closed)) == (409, "ship_to_closed")
    # Back to the saved cards needs no reference: nothing is approved by it.
    assert (await _choose(pid, saved_card=True)).status_code == 200


async def test_a_change_and_an_approval_at_once_never_pay_for_an_address_the_buyer_did_not_see():
    for n in range(4):
        pid = await _waiting()
        ref = (await _page(pid))["ship_to_ref"]
        calls = [lambda: _change(pid, ref=ref), lambda: _choose(pid, ref)]
        first, second = await asyncio.gather(*[
            asyncio.create_task(call(), context=contextvars.Context()) for call in (calls if n % 2 else calls[::-1])])
        change, approval = (first, second) if n % 2 else (second, first)
        row = await _row(pid)
        assert sorted([change.status_code, approval.status_code]) == [200, 409], (change.text, approval.text)
        if approval.status_code == 200:
            assert row["shipping_address"] == ADDRESS and row["card_confirmed_at"] is not None
            assert _error(change) == "ship_to_closed"
        else:
            assert row["shipping_address"] == NEW and row["card_confirmed_at"] is None
            assert _error(approval) == "ship_to_changed"


@pytest.mark.parametrize("over,errors", [
    ({"country": "CA"}, {"country": "unsupported"}), ({"country": "GB"}, {"country": "unsupported"}),
    ({"email": None}, {"email": "required"}), ({"email": "nobody"}, {"email": "invalid"}),
    ({"addressLine1": ""}, {"addressLine1": "required"}), ({"phone": "call me"}, {"phone": "invalid"}),
    ({"city": "x" * 121}, {"city": "too_long"}), ({"lastName": "\u3164", "city": "\u2800"}, {"lastName": "invalid", "city": "invalid"}),
    ({"addressLine2": "4111 1111 1111 1111"}, {"addressLine2": "invalid"}),
], ids=["another_market", "no_market", "no_email", "email", "no_line", "phone", "too_long", "unseen", "card_number"])
async def test_a_change_that_cannot_be_taken_names_the_fields_and_writes_nothing(over, errors):
    pid = await _waiting()
    resp = await _change(pid, **over)
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"status": "error", "error": "invalid_shipping_address", "field_errors": errors}
    row = await _row(pid)
    assert (row["buyer_email"], row["shipping_address"]) == (EMAIL, ADDRESS)


@pytest.mark.parametrize("raw", [b"", b"no json", b"[]", b'"text"'])
async def test_a_body_that_is_no_form_is_refused(raw):
    pid = await _waiting()
    resp = await _http("POST", f"{INTERNAL}/{pid}/ship-to", content=raw, headers={**_headers(), "content-type": "application/json"})
    assert resp.status_code == 422 and resp.json()["field_errors"] == {"body": "invalid"}


@pytest.mark.parametrize("columns", [
    {"state": "opened"}, {"state": "needs_payment_method"}, {"state": "awaiting_authorization"}, {"state": "paying"},
    {"state": "expired"}, {"last_error_code": None}, {"last_error_code": "money_result_seen"}, {"payment_token_id": "ptk_1"},
    {"pending_write": "payment.token-setup#submit"}, {"card_options": None},
    {"buyer_action_expires_at": datetime(2026, 11, 1, tzinfo=timezone.utc)}, {"buyer_action_expires_at": None},
    {"contact_purged_at": datetime(2026, 11, 1, tzinfo=timezone.utc)}, {"order_id": "vic:ord_1"},
], ids=lambda c: "-".join(f"{k}_{v}"[:40] for k, v in c.items()))
async def test_no_change_outside_the_wait_for_the_approval(columns):
    pid = await _waiting()
    ref = (await _page(pid))["ship_to_ref"]
    await _set(pid, **columns)
    assert "can_change_ship_to" not in await _page(pid)
    resp = await _change(pid, ref=ref)
    assert (resp.status_code, _error(resp)) == (409, "ship_to_closed")
    assert (await _row(pid))["shipping_address"] == ADDRESS


async def test_a_purchase_paid_from_a_limit_takes_no_change(monkeypatch):
    """Its column (migration 328) is not in every database: the row is given one here."""
    pid = await _waiting()
    ref, row = (await _page(pid))["ship_to_ref"], await _row(pid)
    assert details.changeable(row) and not details.changeable({**row, "payment_mode": a2a_ledger.PAYMENT_MODE_LIMIT})
    real = a2a_ledger.get_purchase_for_owner

    async def limited(*a):
        return {**await real(*a), "payment_mode": a2a_ledger.PAYMENT_MODE_LIMIT}

    monkeypatch.setattr(a2a_ledger, "get_purchase_for_owner", limited)
    resp = await _change(pid, ref=ref)
    assert (resp.status_code, _error(resp)) == (409, "ship_to_closed")
    assert (await _row(pid))["shipping_address"] == ADDRESS


async def test_a_worker_on_the_row_is_a_moment_to_wait():
    pid = await _waiting(claimed_by="w1", claimed_at=datetime.now(timezone.utc))
    assert (await _page(pid))["can_change_ship_to"] is True
    resp = await _change(pid)
    assert (resp.status_code, _error(resp)) == (409, "purchase_busy")
    await _set(pid, claimed_by=None, claimed_at=None)
    assert (await _change(pid)).status_code == 200


async def test_the_statement_itself_writes_only_over_what_was_seen():
    """The compare-and-swap, past every check above it."""
    pid = await _waiting()
    owner = (AGENT, (await _row(pid))["agent_user_ref_hash"])
    write = dict(buyer_email=NEW_EMAIL, shipping_address=NEW, seen_email=EMAIL, seen_address=ADDRESS)
    change = a2a_ledger.change_delivery_details
    assert await change(pid, *owner, **{**write, "seen_email": "other@example.test"}) is None
    assert await change(pid, *owner, **{**write, "seen_address": {**ADDRESS, "city": "Elsewhere"}}) is None
    assert await change(pid, OTHER_AGENT, owner[1], **write) is None
    assert await change(pid, AGENT, "f" * 64, **write) is None
    past = datetime(2026, 11, 1, tzinfo=timezone.utc)
    for name, value, normal in (("state", "opened", "quoting"), ("pending_write", "x", None), ("payment_token_id", "ptk_1", None),
                                ("contact_purged_at", past, None), ("card_confirmed_at", past, None), ("claimed_by", "w1", None),
                                ("card_new_requested_at", past, None), ("last_error_code", "money_result_seen", "card_choice_required"),
                                ("card_options", None, a2a_ledger.card_options_text(CARDS)),
                                ("buyer_action_expires_at", past, datetime.now(timezone.utc) + timedelta(seconds=900))):
        await _set(pid, **{name: value})
        assert await change(pid, *owner, **write) is None, name
        await _set(pid, **{name: normal})
    with pytest.raises(ValueError):
        await change(pid, *owner, **{**write, "buyer_email": " "})
    assert (await _row(pid))["shipping_address"] == ADDRESS
    assert (await change(pid, *owner, **write))["shipping_address"] == NEW


async def test_the_change_is_keyed_and_scoped_like_the_read(monkeypatch):
    pid = await _waiting()
    ref = (await _page(pid))["ship_to_ref"]
    assert (await _change(pid, ref=ref, headers=_headers(key="k" * 40))).status_code == 401
    assert (await _change(pid, ref=ref, headers=_headers(agent=OTHER_AGENT))).status_code == 404
    assert (await _change(pid, ref=ref, headers=_headers(agent="has spaces"))).status_code == 400
    assert (await _change("ap_" + "0" * 24, ref=ref)).status_code == 404
    assert (await _row(pid))["shipping_address"] == ADDRESS


async def test_a_fault_or_a_lock_held_too_long_changes_nothing_and_quotes_nothing(monkeypatch, caplog):
    pid = await _waiting()
    ref = (await _page(pid))["ship_to_ref"]

    async def broken(*a, **k):
        raise RuntimeError(f"{NEW_EMAIL} {NEW['addressLine1']}")

    with caplog.at_level(logging.DEBUG):
        with monkeypatch.context() as m:
            m.setattr(a2a_ledger, "change_delivery_details", broken)
            resp = await _change(pid, ref=ref)
        assert (resp.status_code, _error(resp)) == (503, "temporarily_unavailable")
        with monkeypatch.context() as m:
            m.setattr(internal_routes, "is_lock_timeout", lambda exc: True)
            m.setattr(a2a_ledger, "change_delivery_details", broken)
            busy = await _change(pid, ref=ref)
        assert (busy.status_code, _error(busy)) == (409, "purchase_busy")
    assert not [n for n in (*NEEDLES, *NEW_NEEDLES) if _says(resp.text + busy.text + _app_log(caplog), n)]


@pytest.mark.parametrize("name", [details.CHANGE_ENABLED_ENV, a2a_ship_to.ENABLED_ENV, a2a_ledger.CARD_PICKER_ENABLED_ENV,
                                  purchase_consent.GATE_ENV])
async def test_with_the_change_off_the_page_is_told_nothing_new_and_may_change_nothing(monkeypatch, name):
    pid = await _waiting()
    ref = (await _page(pid))["ship_to_ref"]
    monkeypatch.delenv(name)
    page = await _page(pid)
    assert not {"ship_to_email", "ship_to_ref", "can_change_ship_to"} & set(page)
    resp = await _change(pid, ref=ref)
    assert (resp.status_code, _error(resp)) == (409, "ship_to_change_unavailable")
    assert (await _row(pid))["shipping_address"] == ADDRESS


async def test_with_the_change_off_an_approval_is_as_before_with_or_without_a_reference(monkeypatch):
    monkeypatch.delenv(details.CHANGE_ENABLED_ENV)
    for ref in (None, "0" * 32):
        assert (await _choose(await _waiting(), ref)).status_code == 200
        assert (await _choose(await _waiting(), ref, new_card=True)).status_code == 200


async def test_an_address_the_page_does_not_show_asks_for_no_reference_but_a_wrong_one_is_still_wrong():
    """As before the change: such a purchase is approved without one, and its checkout then refuses the address."""
    pid = await _waiting(address={**ADDRESS, "firstName": "\u3164"})
    page = await _page(pid)
    assert not {"ship_to", "ship_to_email", "ship_to_ref", "can_change_ship_to"} & set(page)
    wrong = await _choose(pid, "0" * 32)
    assert (wrong.status_code, _error(wrong)) == (409, "ship_to_changed")
    assert (await _choose(pid)).status_code == 200


@pytest.mark.parametrize("body", [{"ship_to_ref": "0" * 32}, {"handle": "a" * 24, "ship_to_ref": "0" * 32, "x": 1},
                                  {"handle": "a" * 24, "new_card": True, "ship_to_ref": "0" * 32}])
async def test_the_reference_does_not_open_the_approvals_body(body):
    resp = await _http("POST", f"{INTERNAL}/{await _waiting()}/card-choice", headers=_headers(), json=body)
    assert (resp.status_code, _error(resp)) == (400, "invalid_card_choice")


def test_the_reference_names_the_purchase_the_email_and_the_address_and_says_none_of_them():
    row = {"id": "ap_" + "1" * 24, "buyer_email": EMAIL, "shipping_address": dict(ADDRESS)}
    ref = details.reference(row, KEY)
    assert ref == details.reference({**row, "shipping_address": json.dumps(ADDRESS)}, KEY)  # as SQLite hands it over
    others = [{**row, "id": "ap_" + "2" * 24}, {**row, "buyer_email": NEW_EMAIL}, {**row, "shipping_address": None},
              *[{**row, "shipping_address": {**ADDRESS, k: "x"}} for k in ADDRESS]]
    assert len({ref, details.reference(row, KEY + "x"), *[details.reference(o, KEY) for o in others]}) == len(others) + 2
    with pytest.raises(ValueError):
        details.reference(row, "")


# ── the whole way ────────────────────────────────────────────────────────────────────────────


async def test_an_address_from_the_chat_corrected_on_the_page_is_the_one_the_store_gets(caplog):
    with caplog.at_level(logging.DEBUG):
        pid = await _open()
        assert await _step(ck.Rail(), pid) == worker.SHIPPING_ADDRESS_REQUIRED
        assert (await _tell(pid)).status_code == 200
        outcome = None
        for _ in range(4):  # the card on file, the lock, the wait for the approval
            outcome = await _step(ck.Rail().on("payment.method-view#submit", ck._methods(ck.VISA)), pid)
            if outcome == worker.CARD_CHOICE_REQUIRED:
                break
        assert outcome == worker.CARD_CHOICE_REQUIRED
        locked = (await _row(pid))["quoted_total_minor"]
        page = await _page(pid)
        assert (page["ship_to_email"], page["ship_to"]["line1"]) == (EMAIL, ADDRESS["addressLine1"])
        # The buyer sees what the assistant heard wrong, corrects it, and approves what they then see.
        await _approval_consent(pid)
        page = (await _change(pid)).json()
        assert (await _http("POST", f"{INTERNAL}/{pid}/card-choice", headers=_headers(), json={
            "handle": page["card_choice"]["cards"][0]["handle"], "ship_to_ref": page["ship_to_ref"]})).status_code == 200
        rail = ck.Rail().on("payment.method-view#submit", ck._methods(ck.VISA)).on("payment.token-setup#submit", ck._visa_page())
        outcome = await _step(rail, pid)
        if outcome != "approval_page_issued":
            outcome = await _step(rail, pid)
        assert outcome == "approval_page_issued" and (await _row(pid))["quoted_total_minor"] == locked
        assert (await _page(pid))["ship_to_email"] == NEW_EMAIL
        late = await _change(pid, city="Thirdtown")
        assert (late.status_code, _error(late)) == (409, "ship_to_closed")
        await ck._ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, pid)
        rail = ck._approved(ck.Rail())
        assert await _step(rail, pid) == "placing"
    sent = rail.payload("checkout.setup#submit")["shipping"]
    assert (sent["email"], sent["address1"], sent["city"], sent["zip_code"], sent["phone"], sent["first_name"]) == (
        NEW_EMAIL, NEW["addressLine1"], NEW["city"], NEW["postalCode"], NEW["phone"], NEW["firstName"])
    assert "address2" not in sent  # the old second line went with the old address
    assert not [n for n in (*NEEDLES, *NEW_NEEDLES) if _says(_app_log(caplog), n)]

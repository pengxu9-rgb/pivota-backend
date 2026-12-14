"""The AgenPas internal read's `ship_to` and `token_requested` (services/payment_orchestration/a2a_ship_to), SQLite, over the
REAL app. The point of most tests: the buyer's address is in that one answer, in two states, with the dial on, and in
nothing an agent, a webhook or a log ever gets. Every address field holds a string that exists nowhere else.
"""

from __future__ import annotations

import json
import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
import db.a2a_rail_ledger as a2a_ledger  # noqa: E402
import db.agent_purchase_ledger as purchases  # noqa: E402
import routes.agent_internal_commerce_purchases as internal_routes  # noqa: E402
from services.payment_orchestration import a2a_ship_to, purchase_consent, purchase_events  # noqa: E402
from services.payment_orchestration import a2a_rail_worker as worker  # noqa: E402

# The internal read's fixtures (autouse) and helpers; never a test function, so nothing is collected twice.
from tests.test_agent_internal_commerce_purchases import (  # noqa: E402,F401
    AGENT, INTERNAL, PUBLIC, USER_REF, _a2a, _db, _env, _get, _headers, _mounted, _no_network, _public, _reap,
)
from db.buyer_vault import hash_agent_user_ref  # noqa: E402

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs from the _postgres file")

ADDRESS = {
    "firstName": "Zqfirst", "lastName": "Zqlast", "phone": "+1 555 010 7731", "addressLine1": "7731 Zqline One",
    "addressLine2": "Zqline Two", "city": "Zqcity", "region": "ZQ", "postalCode": "Q7731Z", "country": "US",
}
EMAIL = "zqbuyer@example.test"
SHOWN = {"first_name": "Zqfirst", "last_name": "Zqlast", "line1": "7731 Zqline One", "line2": "Zqline Two", "city": "Zqcity",
         "region": "ZQ", "postal_code": "Q7731Z", "country": "US"}
#: What must never turn up elsewhere. ("US" and "ZQ" are too short to search a whole body for: the Zq strings stand in. Each
#: holds a character no random id, time or number has, so none is found by chance.)
NEEDLES = [v for k, v in ADDRESS.items() if k not in ("country", "region")] + [EMAIL, "ship_to", "token_requested"]
STATES = ["opened", "needs_payment_method", "quoting", "awaiting_authorization", "paying", "completed", "failed", "refused", "expired"]
SHOWING = {"quoting", "awaiting_authorization"}


@pytest.fixture(autouse=True)
def dial(monkeypatch):
    monkeypatch.setenv(a2a_ship_to.ENABLED_ENV, "1")
    return monkeypatch


async def _row(state="quoting", *, address=ADDRESS, email=EMAIL, currency="USD", checkout_url="https://merchant.example/cart/1:1",
               **columns):
    ap = (await a2a_ledger.create_purchase(
        agent_id=AGENT, agent_user_ref_hash=hash_agent_user_ref(USER_REF), merchant_domain="merchant.example",
        checkout_url=checkout_url, currency=currency, our_price_minor=4650, product_name="Placeholder Serum",
        buyer_email=email, shipping_address=address))["id"]
    updates = {"state": state, **columns}
    assignments = ", ".join(f"{k} = :{k}" for k in updates)
    await database.execute(f"UPDATE a2a_rail_purchases SET {assignments} WHERE id = :id", {**updates, "id": ap})
    await purchases.ensure_a2a_parent(ap, basis="backfill")
    return ap


async def _internal(ap):
    answer = await _get(f"{INTERNAL}/{ap}", headers=_headers())
    assert answer.status_code == 200, answer.text
    return answer.json()


def _logged(caplog):
    """Everything logged at any level, but the SQL drivers' own DEBUG echo of a statement's values (the rows' INSERT and
    reads, whatever this feature does)."""
    drivers = ("aiosqlite", "databases", "asyncpg", "sqlalchemy")
    records = [r for r in caplog.records if not (r.name.split(".")[0] in drivers and r.levelno <= logging.DEBUG)]
    assert records  # the capture is not blind
    return "\n".join([r.getMessage() for r in records] + [str(r.exc_info) for r in records if r.exc_info])


def _without(body):
    return {k: v for k, v in body.items() if k not in ("ship_to", "token_requested", "consent")}


# ── where it is ──────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("gate", ["", "1"])
@pytest.mark.parametrize("state", STATES)
async def test_the_address_is_in_the_internal_read_on_the_way_to_the_approval_and_nowhere_else(dial, state, gate):
    dial.setenv(purchase_consent.GATE_ENV, gate)
    ap = await _row(state)
    body = await _internal(ap)
    assert body.get("ship_to") == (SHOWN if state in SHOWING else None)
    assert body["token_requested"] is False
    assert _without(body) == (await _public(f"{PUBLIC}/{ap}")).json()
    text = json.dumps(_without(body))
    assert not [n for n in NEEDLES if n in text]


@pytest.mark.parametrize("value", [None, "", "0", "false", "off", "no", "enabled", "2"])
@pytest.mark.parametrize("state", sorted(SHOWING))
async def test_the_dial_off_is_the_body_byte_for_byte(dial, state, value):
    ap = await _row(state, payment_token_id="tok_zq")
    dial.delenv(a2a_ship_to.ENABLED_ENV)
    before = await _get(f"{INTERNAL}/{ap}", headers=_headers())
    if value is not None:
        dial.setenv(a2a_ship_to.ENABLED_ENV, value)
    after = await _get(f"{INTERNAL}/{ap}", headers=_headers())
    assert after.content == before.content and b"ship_to" not in after.content and b"token_requested" not in after.content


@pytest.mark.parametrize("value", ["1", "true", "on", "yes", "YES", "True", "ON", " 1 ", "\tyes\n"])
async def test_the_dial_on_however_it_is_spelled(dial, value):
    dial.setenv(a2a_ship_to.ENABLED_ENV, value)
    assert (await _internal(await _row("quoting")))["ship_to"] == SHOWN


async def test_an_answer_that_may_carry_it_is_never_stored_and_any_other_is_as_it_was(dial):
    ap, handle = await _choosing(dial)
    read = await _get(f"{INTERNAL}/{ap}", headers=_headers())
    chosen = await _card_choice_post(ap, {"handle": handle})
    assert (read.headers.get("cache-control"), chosen.headers.get("cache-control")) == ("no-store", "no-store")
    assert chosen.status_code == 200 and "ship_to" in chosen.json()
    dial.delenv(a2a_ship_to.ENABLED_ENV)
    for answer in (await _get(f"{INTERNAL}/{ap}", headers=_headers()), await _card_choice_post(ap, {"handle": handle})):
        assert answer.status_code == 200 and "cache-control" not in answer.headers


async def test_a_reap_purchase_has_neither():
    body = await _internal(await _reap(state="awaiting_approval"))
    assert "ship_to" not in body and "token_requested" not in body


@pytest.mark.parametrize("gate", ["", "1"])
async def test_nothing_an_agent_gets_carries_it_in_any_state(dial, gate, caplog):
    caplog.set_level(logging.DEBUG)
    dial.setenv(purchase_consent.GATE_ENV, gate)
    ids = [await _row(state, payment_token_id="tok_zq") for state in STATES]
    texts = [(await _public(f"{PUBLIC}/{ap}")).text for ap in ids]
    parents = [(await purchases.get_by_rail_id_for_agent("a2a", ap, AGENT))["id"] for ap in ids]
    texts += [(await _public(f"{PUBLIC}/{pp}")).text for pp in parents]
    listing = await _public(f"{PUBLIC}?limit=50")
    assert listing.status_code == 200 and all(ap in listing.text for ap in ids)
    texts.append(listing.text)
    for ap in ids:
        await _internal(ap)
    await purchase_events.detect()
    events = [dict(r) for r in await database.fetch_all("SELECT * FROM agent_purchase_events")]
    assert len(events) >= 4
    texts.append(json.dumps(events, default=str))
    texts.append(_logged(caplog))
    for text in texts:
        assert not [n for n in NEEDLES if n in text]


async def test_the_shipping_address_posts_answer_does_not_carry_it(dial):
    import httpx
    from main import app
    from services.payment_orchestration import a2a_shipping_address as capture
    from tests.test_agent_internal_commerce_purchases import _REAL_ASYNC_CLIENT

    async def _snapshot(*a, **k):
        return {}
    dial.setattr(capture, "capture_enabled", lambda: True)
    dial.setattr(purchase_consent, "satisfied", lambda *a, **k: True)
    dial.setattr(purchase_consent, "snapshot", _snapshot)
    address = {**ADDRESS, "region": "CA", "postalCode": "94105", "phone": "+14155550173"}
    ap = await _row("quoting", address=address)
    async with _REAL_ASYNC_CLIENT(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        answer = await http.post(f"{INTERNAL}/{ap}/shipping-address", headers=_headers(), json={"email": EMAIL, **address})
    assert answer.status_code == 200, answer.text  # the same contact again: the unified view
    assert answer.json()["rail_purchase_id"] == ap
    assert not [n for n in (*NEEDLES, address["phone"]) if n in answer.text]
    assert '"94105"' not in answer.text  # as a value: five digits alone are in a random id by chance


CARDS = [{"id": "pm_newest", "network": "visa", "last4": "4242", "added_at": "2026-11-20T00:00:00Z"},
         {"id": "pm_older", "network": "visa", "last4": "1881", "added_at": "2026-10-02T00:00:00Z"}]


async def _card_choice_post(ap, payload):
    import httpx
    from main import app
    from tests.test_agent_internal_commerce_purchases import _REAL_ASYNC_CLIENT
    async with _REAL_ASYNC_CLIENT(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        return await http.post(f"{INTERNAL}/{ap}/card-choice", headers=_headers(), json=payload)


async def _choosing(dial, **columns):
    from datetime import datetime, timedelta, timezone
    import db.agent_purchase_consents as consents_db
    dial.setenv(purchase_consent.GATE_ENV, "1")
    dial.setenv(a2a_ledger.CARD_PICKER_ENABLED_ENV, "1")
    await database.execute("DELETE FROM agent_purchase_consents")
    ap = await _row("quoting", card_options=a2a_ledger.card_options_text(CARDS), payment_method_id="pm_newest",
                    last_error_code="card_choice_required",
                    buyer_action_expires_at=datetime.now(timezone.utc) + timedelta(seconds=1800), **columns)
    await consents_db.record(
        rail="a2a", rail_purchase_id=ap, agent_id=AGENT, step="approval",
        approval_epoch=purchase_consent.approval_epoch("a2a", "approval"), terms_version="t", privacy_version="p",
        terms_url="https://legal.example/t", privacy_url="https://legal.example/p", offer_issued_at=datetime.now(timezone.utc))
    return ap, a2a_ledger.card_handle(ap, "pm_older", internal_routes._handle_key())


@pytest.mark.parametrize("payload", ["handle", "new_card"])
async def test_the_card_choice_answer_carries_what_the_read_does(dial, payload):
    ap, handle = await _choosing(dial)
    answer = await _card_choice_post(ap, {"handle": handle} if payload == "handle" else {"new_card": True})
    assert answer.status_code == 200, answer.text
    assert (answer.json()["ship_to"], answer.json()["token_requested"]) == (SHOWN, False)
    read = await _internal(ap)
    assert (read["ship_to"], read["token_requested"]) == (SHOWN, False)
    assert not [n for n in NEEDLES if n in (await _public(f"{PUBLIC}/{ap}")).text]


async def test_a_repeated_card_choice_at_the_approval_page_carries_it_too(dial):
    ap, handle = await _choosing(dial)
    assert (await _card_choice_post(ap, {"handle": handle})).status_code == 200
    await database.execute("UPDATE a2a_rail_purchases SET state = 'awaiting_authorization', payment_token_id = 'tok_zq' WHERE id = :i", {"i": ap})
    answer = await _card_choice_post(ap, {"handle": handle})
    assert answer.status_code == 200, answer.text
    assert (answer.json()["state"], answer.json()["ship_to"], answer.json()["token_requested"]) == (
        "awaiting_buyer_authorization", SHOWN, True)


async def test_the_card_choice_answer_with_the_dial_off_or_refused_carries_nothing(dial):
    ap, handle = await _choosing(dial)
    refused = await _card_choice_post(ap, {"handle": "0" * 24})
    assert refused.status_code == 409 and not [n for n in NEEDLES if n in refused.text]
    dial.delenv(a2a_ship_to.ENABLED_ENV)
    answer = await _card_choice_post(ap, {"handle": handle})
    assert answer.status_code == 200 and not [n for n in NEEDLES if n in answer.text]


async def test_a_card_choice_answer_whose_address_cannot_be_read_goes_out_without_it(dial):
    ap, handle = await _choosing(dial)

    def boom(row):
        raise RuntimeError(ADDRESS["addressLine1"])
    dial.setattr(a2a_ship_to, "for_row", boom)
    answer = await _card_choice_post(ap, {"handle": handle})
    assert answer.status_code == 200 and not [n for n in NEEDLES if n in answer.text]
    assert answer.json()["card_choice"]["confirmed"] is True


# ── what it is: the checkout's own values ────────────────────────────────────────────────────


def _as_row(address=ADDRESS, **over):
    return {"id": "ap_" + "1" * 24, "state": "quoting", "buyer_email": EMAIL, "shipping_address": address, "currency": "USD",
            "checkout_url": "https://merchant.example/cart/1:1", "quoted_total_minor": 5000, **over}


ROWS = [
    _as_row(), _as_row({**ADDRESS, "addressLine2": None}), _as_row({k: v for k, v in ADDRESS.items() if k != "region"}),
    _as_row({k: v for k, v in ADDRESS.items() if k not in ("region", "postalCode", "addressLine2")}),
    _as_row({**ADDRESS, "country": "us"}), _as_row({**ADDRESS, "firstName": "  Zq  "}), _as_row({**ADDRESS, "city": "Zq‮gnp"}),
    _as_row({**ADDRESS, "extra": "x"}),
    *[_as_row({k: v for k, v in ADDRESS.items() if k != missing}) for missing in
      ("firstName", "lastName", "phone", "addressLine1", "city", "country")],
    *[_as_row({**ADDRESS, k: bad}) for k in ("firstName", "addressLine1", "addressLine2", "city", "postalCode")
      for bad in ("", "   ", "a\x00b", "4111 1111 1111 1111", "x" * 257, 7)],
    _as_row({**ADDRESS, "country": "CA"}), _as_row(currency="CAD"), _as_row(buyer_email=None), _as_row(checkout_url=None),
    _as_row(None), _as_row({}), _as_row("text"), _as_row([]),
]


@pytest.mark.parametrize("row", ROWS)
def test_what_is_shown_is_what_the_checkout_would_be_sent(row):
    setup, shown = worker._checkout_setup(row), worker.checkout_ship_to(row)
    if setup is None:
        assert shown is None and "ship_to" not in a2a_ship_to.for_row(row)
        return
    assert shown == {k: v for k, v in setup.shipping.items() if k not in ("email", "phone")}
    out = a2a_ship_to.for_row(row)["ship_to"]
    assert sorted(out.values()) == sorted(shown.values()) and len(out) == len(shown)
    assert EMAIL not in out.values() and ADDRESS["phone"] not in out.values()
    assert out["line1"] == setup.shipping["address1"] and out.get("line2") == setup.shipping.get("address2")
    assert (out["first_name"], out["last_name"], out["city"], out["country"]) == tuple(
        setup.shipping[k] for k in ("first_name", "last_name", "city", "country"))
    assert (out.get("region"), out.get("postal_code")) == (setup.shipping.get("state"), setup.shipping.get("zip_code"))


def test_rows_of_both_kinds_are_compared():
    kinds = [worker._checkout_setup(row) is None for row in ROWS]
    assert kinds.count(True) >= 15 and kinds.count(False) >= 8


def test_every_shipping_field_is_either_shown_or_withheld_on_purpose():
    from services.payment_orchestration import a2a_rail
    every = set(a2a_rail.CHECKOUT_SHIPPING_REQUIRED) | set(a2a_rail.CHECKOUT_SHIPPING_OPTIONAL)
    assert every - set(worker.SHIP_TO_FIELDS) == {"email", "phone"}
    assert set(a2a_ship_to._NAMES) == set(worker.SHIP_TO_FIELDS)


@pytest.mark.parametrize("columns", [
    {"address": None, "email": None}, {"address": {**ADDRESS, "country": "CA"}}, {"email": None},
    {"address": {k: v for k, v in ADDRESS.items() if k != "phone"}},
])
async def test_a_checkout_that_could_not_be_sent_shows_no_address(columns):
    body = await _internal(await _row("awaiting_authorization", **columns))
    assert "ship_to" not in body and body["token_requested"] is False


async def test_a_purged_contact_shows_no_address():
    ap = await _row("quoting")
    await database.execute("UPDATE a2a_rail_purchases SET buyer_email = NULL, shipping_address = NULL WHERE id = :i", {"i": ap})
    assert "ship_to" not in await _internal(ap)


async def test_another_agents_purchase_is_a_404_with_the_dial_on():
    ap = await _row("quoting")
    answer = await _get(f"{INTERNAL}/{ap}", headers=_headers(agent="agent_someone_else"))
    assert answer.status_code == 404 and not [n for n in NEEDLES if n in answer.text]


async def test_only_the_owners_own_row_is_read():
    """The read itself, past the parent's scoping: another owner, another agent, no such row."""
    ap = await _row("quoting")
    parent = {"rail": "a2a", "rail_purchase_id": ap}
    owner = hash_agent_user_ref(USER_REF)
    assert (await internal_routes._ship_to(parent, AGENT, owner))["ship_to"] == SHOWN
    for agent_id, who in ((AGENT, hash_agent_user_ref("somebody else")), ("agent_someone_else", owner), (AGENT, ""), (AGENT, owner + " ")):
        assert await internal_routes._ship_to(parent, agent_id, who) == {}, (agent_id, who)
    assert await internal_routes._ship_to({**parent, "rail_purchase_id": "ap_" + "0" * 24}, AGENT, owner) == {}


HELD_CODES = sorted({
    "money_result_seen", "checkout_setup_unresolved", "outcome_unknown:worker_error", "vic_order_mismatch", "vic_order_stale",
    "vic_total_over_approved", "pending_write_unreconcilable", "checkout_confirm_pending_check",
    *worker.held_checkout_codes(), *worker._VIC_HOLD_CODES})


@pytest.mark.parametrize("state", sorted(SHOWING))
@pytest.mark.parametrize("code", HELD_CODES)
async def test_no_held_row_carries_the_address(state, code):
    for prefix in ("", "paid_sent:1:visa:"):
        body = await _internal(await _row(state, last_error_code=prefix + code))
        assert "ship_to" not in body and body["token_requested"] is (code in worker._TOKEN_UNSEEN_CODES)


@pytest.mark.parametrize("state", sorted(SHOWING))
@pytest.mark.parametrize("write", ["payment.method-add#submit", "payment.token-setup#submit", worker.CHECKOUT_RELAY_PAID_ACTION])
@pytest.mark.parametrize("code", ["worker_error", "paid_sent:1:visa:worker_error", "outcome_unknown:worker_error", "money_result_seen"])
async def test_a_write_a_crashed_step_left_carries_none_and_the_same_crash_with_no_write_is_retried(state, write, code):
    assert "ship_to" not in await _internal(await _row(state, last_error_code=code, pending_write=write))
    retried = code in ("worker_error", "paid_sent:1:visa:worker_error")
    assert ("ship_to" in await _internal(await _row(state, last_error_code=code))) is retried


@pytest.mark.parametrize("state", sorted(SHOWING))
@pytest.mark.parametrize("columns", [
    dict(last_error_code=None), dict(last_error_code="card_choice_required"), dict(last_error_code="paid_sent:1:visa"),
    dict(last_error_code="paid_sent:1:visa:error_card"), dict(last_error_code="cards_read:timeout"),
    dict(last_error_code="outcome_unknown:timeout", pending_write="payment.token-setup#submit"),
    dict(last_error_code="xmoney_result_seen"), dict(last_error_code="checkout_setup_unresolved_not"), dict(order_id="ord_1"),
    dict(order_id="victory"), dict(order_id="x:vic:1")])
async def test_a_row_that_goes_on_by_itself_carries_it(state, columns):
    assert (await _internal(await _row(state, **columns)))["ship_to"] == SHOWN


@pytest.mark.parametrize("state", sorted(SHOWING))
@pytest.mark.parametrize("columns", [
    dict(order_id="vic:ord_1"), dict(order_id="vic:ord_1", payment_token_id="tok_zq"),
    dict(pending_write=worker.VIC_SUBMIT), dict(pending_write=worker.VIC_AUTHORIZATION)])
async def test_a_vic_order_carries_none(state, columns):
    """It sends the stored address, not the checkout's: what would be shown is not what would be sent."""
    body = await _internal(await _row(state, **columns))
    assert "ship_to" not in body and "token_requested" in body


@pytest.mark.parametrize("field", ["firstName", "lastName", "addressLine1", "addressLine2", "city", "region", "postalCode"])
async def test_a_value_that_is_no_text_is_no_address_and_never_an_error(dial, field):
    """A lone surrogate (SQLite keeps one, Postgres refuses it): the read answers, and the card choice is not recorded and then lost."""
    ap, handle = await _choosing(dial)
    import json as _json
    await database.execute("UPDATE a2a_rail_purchases SET shipping_address = :a WHERE id = :i",
                           {"a": _json.dumps({**ADDRESS, field: "Zq\ud800"}), "i": ap})
    assert "ship_to" not in await _internal(ap)
    answer = await _card_choice_post(ap, {"handle": handle})
    assert answer.status_code == 200 and "ship_to" not in answer.json() and "token_requested" in answer.json()
    assert (await database.fetch_one("SELECT card_confirmed_at AS c FROM a2a_rail_purchases WHERE id = :i", {"i": ap}))["c"]


def test_a_letter_this_python_does_not_know_is_nothing_and_the_docs_name_its_table():
    """A newer table shows more, never less: what is blocked today and not tomorrow is only ever a letter assigned since."""
    import unicodedata
    assert a2a_ship_to.UNICODE_VERSION == unicodedata.unidata_version
    assert tuple(int(n) for n in a2a_ship_to.UNICODE_VERSION.split(".")) >= (14, 0, 0)
    newest = chr(0x31350)  # CJK extension H, Unicode 15.0
    assert a2a_ship_to.reads_as_something(newest) is (unicodedata.category(newest) == "Lo")
    assert "14.0" in a2a_ship_to.__doc__


@pytest.mark.parametrize("where", ["get_purchase_for_owner", "for_row"])
async def test_a_fault_drops_both_members_and_logs_no_value(dial, where, caplog):
    ap = await _row("quoting")
    expected = _without(await _internal(ap))
    caplog.clear()
    if where == "for_row":
        def boom(row):
            raise RuntimeError(json.dumps(row, default=str))
        dial.setattr(a2a_ship_to, "for_row", boom)
    else:
        real = a2a_ledger.get_purchase_for_owner
        calls = []

        async def boom(*a, **k):
            calls.append(1)
            if len(calls) > 1:  # the view's own read is the first
                raise RuntimeError(EMAIL + ADDRESS["addressLine1"])
            return await real(*a, **k)
        dial.setattr(a2a_ledger, "get_purchase_for_owner", boom)
    caplog.set_level(logging.DEBUG)
    body = await _internal(ap)
    assert body == expected and "ship-to read failed error_type=RuntimeError" in caplog.text
    assert not [n for n in NEEDLES if n in _logged(caplog)]


# ── token_requested ──────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("columns, said", [
    ({}, False),
    ({"payment_token_id": "tok_zq"}, True),
    *[({"pending_write": w}, True) for w in sorted(worker._TOKEN_WRITES)],
    ({"pending_write": "payment.method-add#submit"}, False),
    ({"last_error_code": "shipping_market_mismatch"}, False),
    ({"last_error_code": "shipping_market_mismatch", "payment_token_id": "tok_zq"}, True),
    ({"last_error_code": "checkout_contact_incomplete", "payment_token_id": "tok_zq"}, True),
    ({"last_error_code": "stale"}, False),
    ({"last_error_code": "stale", "payment_token_id": "tok_zq"}, True),
    ({"last_error_code": "token_currency_unsupported"}, False),
    *[({"last_error_code": c}, True) for c in sorted(worker._TOKEN_UNSEEN_CODES)],
    ({"last_error_code": "reconcile_exhausted:http_error"}, True),
    ({"refusal_reason": "buyer_approval_missing"}, True),
    ({"last_error_code": "card_consent_expired"}, False),
    ({"last_error_code": "binding_not_started"}, False),
])
async def test_token_requested_is_yes_whenever_a_token_may_exist(state, columns, said):
    body = await _internal(await _row(state, **columns))
    assert body["token_requested"] is said
    assert "tok_zq" not in json.dumps(body)


def test_the_codes_that_mean_an_unseen_token_are_the_workers_own():
    # Typed here: a code dropped from the list would drop from the cases above with it.
    assert worker._TOKEN_UNSEEN_CODES == {"token_request_unresolved", "reconcile_exhausted", "approval_page_invalid",
                                          "token_answer_unrecognised", "token_id_unstorable", "buyer_approval_missing"}
    import inspect
    source = inspect.getsource(worker)
    for code in worker._TOKEN_UNSEEN_CODES:
        assert source.count(f'"{code}"') >= 2, code  # listed, and written somewhere


# ── a value that reads as nothing (one list for both repos) ──────────────────────────────────

TEXT = json.loads((__import__("pathlib").Path(__file__).parent / "fixtures" / "agenpas_ship_to_text.json").read_text())


def test_the_unseen_characters_are_the_list_both_repos_hold():
    listed = {cp for a, b in TEXT["ignorable_ranges"] for cp in range(int(a, 16), int(b, 16) + 1)} | {int(h, 16) for h in TEXT["blank_symbols"]}
    assert listed == {cp for cp in range(0x110000) if a2a_ship_to._unseen(chr(cp))} and len(listed) > 4000


@pytest.mark.parametrize("field", ["first_name", "last_name", "address1", "address2", "city", "state", "zip_code"])
def test_a_value_that_reads_as_nothing_is_no_address(monkeypatch, field):
    sent = {"first_name": "Zqfirst", "last_name": "Zqlast", "address1": "7731 Zqline", "city": "Zqcity", "country": "US"}
    for text, shown in [*((t, False) for t in TEXT["not_shown"]), *((t, True) for t in [*TEXT["shown"], *TEXT["joined"]])]:
        monkeypatch.setattr(worker, "checkout_ship_to", lambda row: {**sent, field: text})
        out = a2a_ship_to.for_row({"state": "quoting"})
        assert ("ship_to" in out) is shown, (field, text)
        assert not shown or out["ship_to"][a2a_ship_to._NAMES[field]] == text


@pytest.mark.parametrize("text", ["\u0301", "\u0301-", "\u093e", "\u20dd", " \u0308 ", "\u094d\u200d"])
def test_a_mark_with_no_letter_is_nothing_to_read(text):
    """The gateway's own rule (a letter or a digit): else the approval would be offered beside an address the page blocks."""
    assert not a2a_ship_to.reads_as_something(text) and a2a_ship_to.reads_as_something("a" + text)


def test_a_joiner_is_no_letter_and_takes_none_away():
    """The page draws the one inside a Persian or Indic word as it is: here it must neither make a name nor unmake one."""
    for text in TEXT["joined"]:
        assert {c for c in text if c in "\u200c\u200d"} and a2a_ship_to.reads_as_something(text)
        assert all(a2a_ship_to._unseen(c) for c in "\u200c\u200d")
        assert not a2a_ship_to.reads_as_something("".join(c for c in text if c in "\u200c\u200d"))


async def test_through_the_real_read_too(dial):
    for first, shown in (("ㅤ", False), ("Zqㅤ", True)):
        ap = await _row("quoting", address={**ADDRESS, "firstName": first})
        body = (await _get(f"{INTERNAL}/{ap}", headers=_headers())).json()
        assert ("ship_to" in body) is shown, first
        assert "token_requested" in body


def test_a_held_segment_holds_the_row_wherever_it_stands_in_the_code():
    """Every producer writes the held segment last today; the rule is any segment, and that is pinned."""
    from services.payment_orchestration import a2a_rail_worker as w
    assert w.held_for_a_person({"last_error_code": f"x:{w.MONEY_RESULT_SEEN}:y", "pending_write": None})

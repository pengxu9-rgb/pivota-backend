"""routes/agent_product_selections.py step 4: quote, eligibility and approve from a selection.

Approve runs the REAL create attempt (routes/agent_commerce_purchases._create_attempt) over the REAL A2A ledger and key
table, with the create route's own link-lane stubs (tests/test_agent_commerce_purchase_create.py: the catalog load,
the click write, the Tier B verdict). Quote and eligibility stub the preview core they call (`_prepare_link_selection`,
the catalog checks), which the prepare route's own tests own. SQLite arm; the PostgreSQL gate runs it from
tests/test_agent_product_selections_postgres.py.
"""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse

import db.agents as agents_db
import routes.agent_commerce_purchases as door
import routes.agent_commerce_reap as reap_routes
import routes.agent_product_selections as route
import services.purchase_request_fingerprint as request_fingerprint
import services.reap_agentic_purchase as reap_svc
from db import agent_product_selections as ledger
from db.database import database
from tests.test_agent_commerce_purchase_create import (  # noqa: F401 - autouse fixtures and the link-lane stubs
    AGENT, FACTS, SHOP, VARIANT, _REAL_ASYNC_CLIENT, _db, _env, _link_policy_stubs, _no_network, stubs,
)
from tests.test_agent_product_selections_db import isolated_db  # noqa: F401

KEY = "k" * 40
OWNER = "d" * 64
DISPLAY = "e" * 64
URL = f"https://{SHOP}/products/gloss"
INTERNAL = "/agent/internal/commerce/product-selections"
HEADERS = {"X-Internal-Key": KEY, "X-Agenpas-Agent-Id": AGENT}

app = FastAPI()
app.include_router(route.internal_router)


@pytest.fixture
def page(monkeypatch, stubs, isolated_db):
    from tests.test_agenpas_shipping_address import CAPTURE_ENV

    _link_policy_stubs(monkeypatch)
    for name, value in {
        **CAPTURE_ENV, "AGENPAS_INTERNAL_READ_ENABLED": "1", "A2A_RAIL_CHECKOUT_STEP_ENABLED": "1",
        "A2A_RAIL_TOKEN_STEP_ENABLED": "1", "PIVOTA_ENV": "staging",
        route.ENABLED_ENV: "1", route.INTERNAL_KEY_ENV: KEY,
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("AGENT_PURCHASE_GATEWAY_ONLY", raising=False)
    assert door.shipping_capture.capture_enabled()
    agents = {AGENT: {"agent_id": AGENT, "agent_name": "Selection Test", "allowed_merchants": None, "is_active": True}}

    async def get_agent(agent_id):
        return dict(agents[agent_id]) if agent_id in agents else None

    monkeypatch.setattr(agents_db, "get_agent", get_agent)
    prepared = []

    async def prepare(context, req):
        prepared.append((str(context.agent_id), req.product_url, req.variant_id, req.merchant_domain))
        return JSONResponse(content={"execution_rail": "a2a", "selection": {
            "variant_id": req.variant_id, "unit_price_minor": stubs.facts["our_price_minor"], "currency": "USD",
            "product_name": FACTS["product_name"], "variant_title": FACTS["variant_title"]}})

    monkeypatch.setattr(door, "_prepare_link_selection", prepare)
    clock = {"now": 1_000}
    monkeypatch.setattr(route, "_now", lambda: clock["now"])
    return type("Page", (), {"agents": agents, "prepared": prepared, "clock": clock, "stubs": stubs})


async def call(path, body=None, headers=HEADERS):
    async with _REAL_ASYNC_CLIENT(transport=httpx.ASGITransport(app=app), base_url="https://backend.example") as http:
        return await http.post(f"{INTERNAL}{path}", content=json.dumps(body), headers=headers)


async def opened(page) -> dict:
    kind, row = await ledger.open_or_get(
        agent_id=AGENT, agent_user_ref_hash=OWNER, client_reference="chat-1", gateway_user_ref="usr_fixtureFixture01",
        merchant_domain=SHOP, product_url=URL, suggested_variant_id=None, now=1_000, expires_at=1_000 + 86_400)
    assert kind == "created"
    return row


async def quoted(page) -> dict:
    row = await opened(page)
    response = await call(f"/{row['selection_id']}/quote", {"version": row["version"], "variant_id": VARIANT})
    assert response.status_code == 200, response.text
    return response.json()


def approval(view, **over):
    body = {"version": view["version"], "variant_id": VARIANT, "unit_minor": FACTS["our_price_minor"],
            "display_hash": DISPLAY, "consent_version": "terms-2026-10"}
    body.update(over)
    return body


async def a2a_rows() -> list:
    return [dict(r) for r in await database.fetch_all(
        "SELECT id, agent_id, agent_user_ref_hash, our_price_minor FROM a2a_rail_purchases")]


async def key_rows() -> list:
    return [dict(r) for r in await database.fetch_all(
        "SELECT idempotency_key, purchase_id FROM reap_agentic_purchase_keys")]


# ── quote ──────────────────────────────────────────────────────────────────────────────────────────────────────


async def test_a_quote_prices_the_pick_through_the_preview_and_records_it(page):
    view = await quoted(page)
    assert view["phase"] == "verified" and view["offer_expires_at"] == 1_000 + route.QUOTE_TTL_SECONDS
    assert view["quote"] == {"variant_id": VARIANT, "unit_minor": 2820, "currency": "USD",
                             "product_name": "Lip Gloss", "variant_title": "01 Rose"}
    assert view["data"]["quote"] == view["quote"]
    assert page.prepared == [(AGENT, URL, VARIANT, SHOP)]


async def test_a_quote_refusal_is_named_and_changes_nothing(page, monkeypatch):
    row = await opened(page)

    async def refuse(context, req):
        raise reap_svc.PurchaseRefused("row_variant_unverified")

    monkeypatch.setattr(door, "_prepare_link_selection", refuse)
    response = await call(f"/{row['selection_id']}/quote", {"version": 1, "variant_id": VARIANT})
    assert response.json() == {"error": "row_variant_unverified"}
    assert (await ledger.read(selection_id=row["selection_id"], agent_id=AGENT))["version"] == 1


async def test_a_dark_preview_or_a_resolved_other_variant_is_not_a_quote(page, monkeypatch):
    row = await opened(page)

    async def dark(context, req):
        return door._dark()

    monkeypatch.setattr(door, "_prepare_link_selection", dark)
    assert (await call(f"/{row['selection_id']}/quote", {"version": 1, "variant_id": VARIANT})).status_code == 404

    async def other(context, req):
        return JSONResponse(content={"selection": {"variant_id": "1", "unit_price_minor": 1, "currency": "USD"}})

    monkeypatch.setattr(door, "_prepare_link_selection", other)
    response = await call(f"/{row['selection_id']}/quote", {"version": 1, "variant_id": VARIANT})
    assert response.json() == {"error": "row_variant_unverified"}


async def test_a_stale_version_or_an_inactive_agent_reads_no_store(page):
    row = await opened(page)
    stale = await call(f"/{row['selection_id']}/quote", {"version": 7, "variant_id": VARIANT})
    assert stale.json() == {"error": "selection_stale"}
    page.agents[AGENT]["is_active"] = False
    gone = await call(f"/{row['selection_id']}/quote", {"version": 1, "variant_id": VARIANT})
    assert (gone.status_code, gone.json()) == (404, {"error": "not_available"})
    assert page.prepared == []


# ── eligibility ────────────────────────────────────────────────────────────────────────────────────────────────


async def test_eligibility_names_the_picks_the_catalog_would_price_and_writes_nothing(page, monkeypatch):
    row = await opened(page)
    seen = []

    async def store(host, domain, market):
        seen.append(("store", host, domain, market))

    async def resolve(context, host, normalized, market):
        return "pk_1"

    async def excluded(**kwargs):
        seen.append(("seller", kwargs["product_key"]))

    async def checked(*, variant_id, **kwargs):
        if variant_id == "2":
            raise reap_svc.PurchaseRefused("row_not_found")
        return dict(FACTS), variant_id, "sku"

    monkeypatch.setattr(door, "_eligible_link_store", store)
    monkeypatch.setattr(reap_routes, "_resolve_link_for_agent", resolve)
    monkeypatch.setattr(reap_routes, "_refuse_if_seller_excluded", excluded)
    monkeypatch.setattr(reap_routes, "_checked_cart_selection", checked)
    response = await call(f"/{row['selection_id']}/eligibility", {"variant_ids": [VARIANT, "2"]})
    assert response.json() == {"selection_id": row["selection_id"], "eligible": [VARIANT], "refused": {"2": "row_not_found"}}
    assert seen == [("store", SHOP, SHOP, "US"), ("seller", "pk_1")]
    assert (await ledger.read(selection_id=row["selection_id"], agent_id=AGENT))["version"] == 1


@pytest.mark.parametrize("bad", [{"variant_ids": []}, {"variant_ids": ["0"]}, {"variant_ids": ["1", "1"]},
                                 {"variant_ids": [str(i) for i in range(1, 102)]}, {"variant_ids": [1]}, {}])
async def test_eligibility_refuses_a_malformed_list(page, bad):
    row = await opened(page)
    assert (await call(f"/{row['selection_id']}/eligibility", bad)).json() == {"error": "invalid_selection_state"}


# ── approve: through the real create ───────────────────────────────────────────────────────────────────────────


async def test_approve_opens_one_a2a_purchase_under_the_partners_agent_owner_and_the_rows_key(page):
    view = await quoted(page)
    response = await call(f"/{view['selection_id']}/approve", approval(view))
    assert response.status_code == 200, response.text
    body = response.json()
    purchase_id = body["purchase"]["purchase_id"]
    assert purchase_id.startswith("ap_") and body["phase"] == "started" and body["purchase_id"] == purchase_id
    assert body["approval"] == {"variant_id": VARIANT, "unit_minor": 2820, "display_hash": DISPLAY, "approved_at": 1_000}
    assert await a2a_rows() == [{"id": purchase_id, "agent_id": AGENT, "agent_user_ref_hash": OWNER,
                                 "our_price_minor": 2820}]
    row = await ledger.read(selection_id=view["selection_id"], agent_id=AGENT)
    assert await key_rows() == [{"idempotency_key": row["idempotency_key"], "purchase_id": purchase_id}]
    assert len(page.stubs.clicks) == 1


async def test_a_capped_starter_agent_opens_nothing_at_approve(page, monkeypatch):
    """The selection path opens its purchase through the create door (_create_attempt), so it runs the same gates as
    a direct create: here the starter caps, while AGENT_STARTER_CAPS_ENABLED is on. (The lane's purchase-access gate
    at approve: the door's _link_prepare_enabled, see test_agent_product_selections_routes.)"""
    from services.payment_orchestration import purchase_access, starter_caps

    # Admitted by migration 333's table alone (the A2A env list exempts an agent from the caps), caps not lifted.
    monkeypatch.setenv("A2A_RAIL_PILOT_AGENT_IDS", "agent_someone_else")
    monkeypatch.setattr(purchase_access, "approved_agents",
                        lambda environment: frozenset({AGENT}) if environment == "production" else frozenset())
    monkeypatch.setattr(purchase_access, "starter", lambda agent_id: True)
    monkeypatch.setattr(purchase_access, "current_environment", lambda: "production")
    monkeypatch.setenv(starter_caps.SPEND_ENV, "USD:2000")  # the pick costs 2820
    monkeypatch.setenv(starter_caps.ENABLED_ENV, "true")
    view = await quoted(page)
    response = await _approve(view)
    assert (response.status_code, response.json().get("error")) == (429, "agent_daily_limit_reached"), response.text
    assert await a2a_rows() == [] and page.stubs.clicks == []
    assert (await _row(view))["phase"] == "review_required", "a definite refusal: nothing opened under the key"


async def test_approving_an_item_the_buyer_may_already_have_paid_for_opens_nothing_and_names_that_purchase(page):
    first = await quoted(page)
    paid = (await _approve(first)).json()["purchase"]["purchase_id"]
    await database.execute(
        "UPDATE a2a_rail_purchases SET state = 'paying', last_error_code = 'checkout_confirm_unresolved' WHERE id = :id",
        {"id": paid})
    kind, row = await ledger.open_or_get(
        agent_id=AGENT, agent_user_ref_hash=OWNER, client_reference="chat-2", gateway_user_ref="usr_fixtureFixture01",
        merchant_domain=SHOP, product_url=URL, suggested_variant_id=None, now=1_000, expires_at=1_000 + 86_400)
    assert kind == "created" and row["selection_id"] != first["selection_id"]
    quote = await call(f"/{row['selection_id']}/quote", {"version": row["version"], "variant_id": VARIANT})
    response = await _approve(quote.json())
    assert response.status_code == 409, response.text
    answer = response.json()
    assert (answer["error"], answer["purchase_id"], answer["rail"]) == ("purchase_in_progress", paid, "a2a")
    assert [r["id"] for r in await a2a_rows()] == [paid] and len(await key_rows()) == 1
    assert (await _row(quote.json()))["phase"] == "review_required"


async def test_approve_twice_is_one_purchase(page):
    view = await quoted(page)
    first = (await call(f"/{view['selection_id']}/approve", approval(view))).json()
    again = await call(f"/{view['selection_id']}/approve", approval(view))
    assert again.status_code == 200 and again.json()["purchase_id"] == first["purchase_id"]
    assert len(await a2a_rows()) == 1 and len(page.stubs.clicks) == 1
    other = await call(f"/{view['selection_id']}/approve", approval(view, display_hash="f" * 64))
    assert other.json() == {"error": "selection_stale"}


async def test_a_crash_before_the_open_leaves_starting_and_the_retry_opens_once(page, monkeypatch):
    view = await quoted(page)
    real = door._create_attempt

    async def crash(**kwargs):
        raise RuntimeError("the instance went away")

    monkeypatch.setattr(door, "_create_attempt", crash)
    lost = await call(f"/{view['selection_id']}/approve", approval(view))
    assert (lost.status_code, lost.json()) == (503, {"error": "checkout_outcome_unknown"})
    assert (await ledger.read(selection_id=view["selection_id"], agent_id=AGENT))["phase"] == "starting"
    monkeypatch.setattr(door, "_create_attempt", real)
    retry = await call(f"/{view['selection_id']}/approve", approval(view))
    assert retry.status_code == 200 and retry.json()["phase"] == "started"
    assert len(await a2a_rows()) == 1


async def test_a_lost_started_write_replays_the_same_purchase_on_retry(page, monkeypatch):
    view = await quoted(page)
    real_advance = ledger.advance

    async def no_started(**kwargs):
        if kwargs["to_phase"] == "started":
            raise RuntimeError("the database went away")
        return await real_advance(**kwargs)

    monkeypatch.setattr(ledger, "advance", no_started)
    first = await call(f"/{view['selection_id']}/approve", approval(view))
    purchase_id = first.json()["purchase"]["purchase_id"]
    assert first.json()["phase"] == "starting"
    monkeypatch.setattr(ledger, "advance", real_advance)
    retry = await call(f"/{view['selection_id']}/approve", approval(view))
    assert retry.json()["purchase_id"] == purchase_id and retry.json()["phase"] == "started"
    assert len(await a2a_rows()) == 1 and len(page.stubs.clicks) == 1


async def test_a_price_change_after_the_quote_opens_nothing_and_asks_the_buyer_again(page):
    view = await quoted(page)
    page.stubs.facts["our_price_minor"] = 2900
    response = await call(f"/{view['selection_id']}/approve", approval(view))
    assert response.json() == {"error": "price_changed"}
    assert (await ledger.read(selection_id=view["selection_id"], agent_id=AGENT))["phase"] == "review_required"
    assert await a2a_rows() == [] and await key_rows() == [] and page.stubs.clicks == []
    redraft = await call(f"/{view['selection_id']}/state",
                         {"version": view["version"] + 2, "action": "draft", "data": {"picks": {}}})
    assert redraft.json()["phase"] == "choosing"


@pytest.mark.parametrize("over, error", [
    ({"unit_minor": 2900}, "price_changed"),
    ({"variant_id": "1"}, "selection_stale"),
    ({"version": 1}, "selection_stale"),
])
async def test_an_approval_unlike_the_quote_is_refused_before_anything(page, over, error):
    view = await quoted(page)
    response = await call(f"/{view['selection_id']}/approve", approval(view, **over))
    assert response.json() == {"error": error}
    assert (await ledger.read(selection_id=view["selection_id"], agent_id=AGENT))["phase"] == "verified"
    assert await a2a_rows() == []


async def test_an_expired_quote_is_refused(page):
    view = await quoted(page)
    page.clock["now"] = view["offer_expires_at"]
    assert (await call(f"/{view['selection_id']}/approve", approval(view))).json() == {"error": "quote_expired"}


async def test_another_agents_page_cannot_approve(page):
    view = await quoted(page)
    response = await call(f"/{view['selection_id']}/approve", approval(view),
                          headers={**HEADERS, "X-Agenpas-Agent-Id": "agent_other"})
    assert response.status_code == 404 and await a2a_rows() == []


async def test_a_dark_door_or_a_gone_agent_opens_nothing(page, monkeypatch):
    view = await quoted(page)
    monkeypatch.setenv(door.purchases.AGENT_PURCHASE_LEDGER_ENABLED_ENV, "0")
    dark = await call(f"/{view['selection_id']}/approve", approval(view))
    assert (dark.status_code, dark.json()) == (404, {"error": "not_available"})
    assert (await ledger.read(selection_id=view["selection_id"], agent_id=AGENT))["phase"] == "review_required"
    assert await a2a_rows() == [] and page.stubs.clicks == []


@pytest.mark.parametrize("bad", [
    {"unit_minor": "2820"}, {"display_hash": "E" * 64}, {"variant_id": "0"}, {"consent_version": None},
    {"extra": 1},
])
async def test_a_malformed_approval_is_400(page, bad):
    view = await quoted(page)
    response = await call(f"/{view['selection_id']}/approve", approval(view, **bad))
    assert response.json() == {"error": "invalid_selection_state"}


# ── be#3145 review: the key first, proof before review_required ─────────────────────────────────────────────────


OTHER = "49922977038614"


async def _approve(view, **over):
    return await call(f"/{view['selection_id']}/approve", approval(view, **over))


async def _row(view):
    return await ledger.read(selection_id=view["selection_id"], agent_id=AGENT)


async def _open_but_lose_the_started_write(view, monkeypatch) -> str:
    real_advance = ledger.advance

    async def no_started(**kwargs):
        if kwargs["to_phase"] == "started":
            raise RuntimeError("the database went away")
        return await real_advance(**kwargs)

    monkeypatch.setattr(ledger, "advance", no_started)
    first = await _approve(view)
    monkeypatch.setattr(ledger, "advance", real_advance)
    assert first.status_code == 200 and (await _row(view))["phase"] == "starting"
    return first.json()["purchase"]["purchase_id"]


@pytest.mark.parametrize("switch", ["lane_off", "agent_inactive", "agent_gone", "door_dark", "no_merchant_scope"])
async def test_a_retry_from_starting_answers_the_keys_purchase_whatever_was_switched_off_since(page, monkeypatch, switch):
    """The reviewer's probe: the first approve opened ap_, the `started` write failed, an operator switched something
    off, the retry came. Before: RETRY 404, PHASE review_required, PURCHASES 1. Now: the key row first, no gate."""
    view = await quoted(page)
    purchase_id = await _open_but_lose_the_started_write(view, monkeypatch)
    if switch == "lane_off":
        monkeypatch.setattr(door, "_link_prepare_enabled", lambda agent_id: False)
    elif switch == "agent_inactive":
        page.agents[AGENT]["is_active"] = False
    elif switch == "agent_gone":
        del page.agents[AGENT]
    elif switch == "door_dark":
        monkeypatch.setenv(door.purchases.AGENT_PURCHASE_LEDGER_ENABLED_ENV, "0")
    else:
        monkeypatch.setattr(route, "has_no_merchant_scope", lambda context: True)
    retry = await _approve(view)
    assert retry.status_code == 200, retry.text
    assert retry.json()["phase"] == "started" and retry.json()["purchase_id"] == purchase_id
    assert retry.json()["purchase"]["purchase_id"] == purchase_id
    assert len(await a2a_rows()) == 1 and len(page.stubs.clicks) == 1
    # A different approval on the recorded row is stale; the row is not stuck and no second purchase comes of it.
    other = await _approve(view, variant_id=OTHER)
    assert (other.status_code, other.json()) == (409, {"error": "selection_stale"})
    assert len(await a2a_rows()) == 1


@pytest.mark.parametrize("door_on", [True, False])
async def test_a_purchase_the_owner_view_cannot_read_is_outcome_unknown_never_review_required(page, monkeypatch, door_on):
    """A 404 is not proof: the dark replay answers `_dark()` for an ap_ its owner view cannot see, and `_a2a_accepted`
    answers purchase_not_found. Either way the row stays `starting` (503)."""
    view = await quoted(page)
    await _open_but_lose_the_started_write(view, monkeypatch)
    if not door_on:
        monkeypatch.setenv(door.purchases.AGENT_PURCHASE_LEDGER_ENABLED_ENV, "0")

    async def unseen(**kwargs):
        return None

    monkeypatch.setattr(door.a2a_purchase_view, "owner_view", unseen)
    retry = await _approve(view)
    assert (retry.status_code, retry.json()) == (503, {"error": "checkout_outcome_unknown"})
    assert (await _row(view))["phase"] == "starting"
    if not door_on:
        return  # with the door off the lane gate refuses first; the key row case above is the dark one
    # ... and the 404 straight from the create (the key row aside) is judged by its body.
    monkeypatch.setattr(route, "_key_purchase", lambda row: _none())

    async def not_found(**kwargs):
        return reap_routes._not_found()

    monkeypatch.setattr(door, "_create_attempt", not_found)
    assert (await _approve(view)).json() == {"error": "checkout_outcome_unknown"}
    assert (await _row(view))["phase"] == "starting"


async def _none():
    return None


async def test_an_unjudgeable_key_fingerprint_keeps_starting(page, monkeypatch):
    view = await quoted(page)

    async def no_fingerprint_key(**kwargs):
        raise reap_svc.PurchaseRefused(request_fingerprint.REFUSAL, "no purchase request hash key")

    monkeypatch.setattr(reap_routes, "_replayed_purchase_id", no_fingerprint_key)
    response = await _approve(view)
    assert (response.status_code, response.json()) == (503, {"error": "checkout_outcome_unknown"})
    assert (await _row(view))["phase"] == "starting" and await a2a_rows() == []


async def test_an_unreadable_key_row_keeps_starting_and_opens_nothing(page, monkeypatch):
    view = await quoted(page)
    real = database.fetch_one

    async def broken(query, *args, **kwargs):
        if "FROM reap_agentic_purchase_keys" in str(query) and "idempotency_key = :idempotency_key" in str(query) \
                and "request_hash" not in str(query):
            raise RuntimeError("the database went away")
        return await real(query, *args, **kwargs)

    monkeypatch.setattr(database, "fetch_one", broken)
    response = await _approve(view)
    assert (response.status_code, response.json()) == (503, {"error": "checkout_outcome_unknown"})
    assert (await _row(view))["phase"] == "starting" and await a2a_rows() == []


async def test_a_refusal_that_races_an_open_answers_the_purchase_not_review_required(page, monkeypatch):
    """`_definite_refusal` reads the key row right before the move: a refusal raised after the key opened a purchase
    (here: the create opens it, then a later step refuses) records the purchase instead."""
    view = await quoted(page)
    real = door._create_attempt

    async def open_then_refuse(**kwargs):
        await real(**kwargs)
        raise reap_svc.PurchaseRefused("merchant_not_eligible")

    monkeypatch.setattr(door, "_create_attempt", open_then_refuse)
    response = await _approve(view)
    assert response.status_code == 200, response.text
    assert response.json()["phase"] == "started" and len(await a2a_rows()) == 1


async def test_a_purchase_opened_while_a_concurrent_refusal_moved_the_row_on_is_still_recorded(page, monkeypatch):
    view = await quoted(page)
    real = door._create_attempt

    async def refused_meanwhile(**kwargs):
        answer = await real(**kwargs)
        row = await _row(view)  # another approve's refusal won the CAS while this one was opening
        assert await ledger.advance(selection_id=row["selection_id"], agent_id=AGENT, expected_version=row["version"],
                                    to_phase="review_required", from_phases=("starting",), now=1_000)
        return answer

    monkeypatch.setattr(door, "_create_attempt", refused_meanwhile)
    response = await _approve(view)
    assert response.status_code == 200, response.text
    row = await _row(view)
    assert row["phase"] == "started" and row["purchase_id"] == response.json()["purchase"]["purchase_id"]


async def test_a_reapprove_after_review_required_with_another_variant_opens_it_once(page, monkeypatch):
    """review_required now means the key opened nothing, so the re-approve (the same key, another variant and so
    another request hash) opens its purchase: no idempotency_conflict, no row stuck in `starting`."""
    view = await quoted(page)
    page.agents[AGENT]["is_active"] = False
    gone = await _approve(view)
    assert (gone.status_code, gone.json()) == (404, {"error": "not_available"})
    row = await _row(view)
    assert row["phase"] == "review_required" and await key_rows() == []
    page.agents[AGENT]["is_active"] = True
    real_catalog = reap_routes._load_cart_link_item

    async def sku(**kwargs):  # the store's second variant, as the catalog would name it
        return f"sku:{kwargs['variant_id']}" if kwargs.get("variant_id") == OTHER else None

    monkeypatch.setattr(reap_routes, "_resolve_selected_variant_key", sku)

    async def either_variant(**kwargs):
        facts, merchant, variant, basis = await real_catalog(**kwargs)
        return facts, merchant, (OTHER if OTHER in str(kwargs.get("variant_key")) else variant), basis

    monkeypatch.setattr(reap_routes, "_load_cart_link_item", either_variant)
    drafted = await call(f"/{view['selection_id']}/state", {"version": row["version"], "action": "draft", "data": {}})
    assert drafted.status_code == 200, drafted.text
    requote = await call(f"/{view['selection_id']}/quote", {"version": drafted.json()["version"], "variant_id": OTHER})
    assert requote.status_code == 200, requote.text
    again = await call(f"/{view['selection_id']}/approve", approval(requote.json(), variant_id=OTHER))
    assert again.status_code == 200, again.text
    assert again.json()["phase"] == "started" and len(await a2a_rows()) == 1
    assert [k["idempotency_key"] for k in await key_rows()] == [row["idempotency_key"]]


@pytest.mark.parametrize("switch", ["market_off", "woo"])
async def test_eligibility_runs_prepares_lane_checks_first(page, monkeypatch, switch):
    row = await opened(page)
    if switch == "market_off":
        monkeypatch.setattr(door, "_link_market_enabled", lambda market, currency: False)
    else:
        monkeypatch.setattr(route.woo_cart, "is_woo_merchant", lambda domain: True)
    response = await call(f"/{row['selection_id']}/eligibility", {"variant_ids": [VARIANT]})
    assert (response.status_code, response.json()) == (404, {"error": "not_available"})


async def test_pilot_stop_refuses_the_stored_owner_before_approval(page, monkeypatch):
    view = await quoted(page)
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", f'[["{AGENT}","chance","off",10]]')
    result = await call(f"/{view['selection_id']}/approve", approval(view))
    assert result.status_code == 404
    assert not await a2a_rows() and not await key_rows()


@pytest.mark.parametrize("mode", ["pilot", "pilot_open"])
async def test_pilot_selection_rechecks_owner_and_preserves_existing_result(page, monkeypatch, mode):
    import time
    from scripts.agent_access_grant import compile_grant

    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", json.dumps([[AGENT, "chance", mode, 30]]))
    monkeypatch.delenv("MCP_PILOT_BUYERS_JSON", raising=False)
    if mode == "pilot":
        now = int(time.time())
        grant = compile_grant(["pilot", [AGENT, "https://id.example", "direct", "buyer"], now + 120, True, OWNER], now)
        monkeypatch.setenv("MCP_PILOT_BUYERS_JSON", json.dumps(grant["MCP_PILOT_BUYERS_JSON"]))
    view = await quoted(page)
    path = f"/{view['selection_id']}/approve"
    first = await call(path, approval(view))
    assert first.status_code == 200, first.text
    if mode == "pilot":
        monkeypatch.delenv("MCP_PILOT_BUYERS_JSON")
    else:
        monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", json.dumps([[AGENT, "chance", "off", 30]]))
    replay = await call(path, approval(view))
    assert replay.status_code == 200
    assert replay.json()["purchase"] == {"purchase_id": first.json()["purchase"]["purchase_id"]}
    assert len(page.stubs.clicks) == 1 and len(await key_rows()) == 1


async def test_selection_drops_conditional_gift_and_keeps_original_unit_price(page, monkeypatch):
    import json
    preview = door._prepare_link_selection
    hint = {"status": "conditional", "currency": "USD", "checkout_verified": False, "offers": [{"kind": "gift"}]}

    async def with_gift(context, req):
        response = await preview(context, req)
        return JSONResponse({**json.loads(response.body), "promotion": hint})

    monkeypatch.setattr(door, "_prepare_link_selection", with_gift)
    view = await quoted(page)
    assert "promotion" not in view["quote"]
    assert view["quote"]["unit_minor"] == 2820 and view["quote"]["variant_id"] == VARIANT

"""routes/agent_product_selections.py (step 3b): the partner create (replay first, the lane's gates, gateway only) and
the gateway page's read/state (own key, agent-scoped, CAS). The ledger is real (SQLite or the PostgreSQL gate); the
lane's gates are stubbed at the door module, where the route calls them."""

import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

import routes.agent_commerce_purchases as door
import routes.agent_commerce_woo_cart as woo_cart
import routes.agent_product_selections as route
import services.reap_agentic_purchase as reap_svc
from db import agent_product_selections as ledger
from routes.agent_auth import get_agent_context
from routes.agent_user_auth import AgentUserContext, get_agent_user_context
from services.payment_orchestration import router as rail_router
from utils import purchase_gateway_channel as gateway_channel
from tests.test_agent_product_selections_db import isolated_db  # noqa: F401

AGENT = "agent_chance_us"
OWNER = "b" * 64
KEY = "k" * 40
URL = "https://shop.example/products/glow-serum"
BODY = {"product_url": URL, "merchant_domain": "shop.example", "market_country": "US",
        "client_reference": "chat-42/msg-7", "gateway_user_ref": "usr_fixtureFixture01"}
PARTNER = "/agent/v2/commerce/product-selections"
#: Saved at import: a network guard another collected file installs swaps httpx.AsyncClient during a test.
_HTTP = httpx.AsyncClient
INTERNAL = "/agent/internal/commerce/product-selections"


@pytest.fixture
def gates(monkeypatch):
    """The lane open for AGENT, every store gate passing. Tests close one gate at a time."""
    state = SimpleNamespace(prepare=True, market=True, woo=False, rail="a2a", store_refusal=None, calls=[])

    async def owner_hash(agent_user, agent_id):
        if agent_user is None:
            raise reap_svc.PurchaseRefused("agent_user_required")
        return OWNER if agent_user.agent_user_ref == "buyer-1" else "c" * 64

    async def eligible(host, domain, market):
        state.calls.append(("eligible", host, domain, market))
        if state.store_refusal:
            raise reap_svc.PurchaseRefused(state.store_refusal)

    async def alive(**_):
        return True

    async def may_run(*_, **__):
        return True

    monkeypatch.setattr(door, "_owner_hash", owner_hash)
    monkeypatch.setattr(door, "_link_prepare_enabled", lambda agent_id: state.prepare and agent_id == AGENT)
    monkeypatch.setattr(door, "_link_market_enabled", lambda market, currency: state.market)
    monkeypatch.setattr(door, "_link_rail", lambda: "a2a")
    monkeypatch.setattr(door, "_a2a_worker_alive", alive)
    monkeypatch.setattr(door, "_a2a_agent_may_run", may_run)
    monkeypatch.setattr(door, "_eligible_link_store", eligible)
    monkeypatch.setattr(woo_cart, "is_woo_merchant", lambda domain: state.woo)
    monkeypatch.setattr(rail_router, "choose_rail", lambda **_: SimpleNamespace(rail=state.rail))
    monkeypatch.setattr(route, "_now", lambda: 1_000)
    monkeypatch.setenv(route.ENABLED_ENV, "1")
    monkeypatch.setenv(route.INTERNAL_KEY_ENV, KEY)
    # The create takes the buyer's gateway ref only beside a verified gateway identity: shadow, and a fake verifier
    # that accepts exactly the fixture's token (create() sends it unless told not to).
    monkeypatch.setenv("AGENT_PURCHASE_GATEWAY_ONLY", "shadow")

    async def verify(token):
        if token == GATEWAY_TOKEN:
            return gateway_channel.VERDICT_OK, {"email": "gateway@fixture.example"}, "fixture"
        return "invalid", None, None

    monkeypatch.setattr(gateway_channel, "verify", verify)
    return state


def _app(agent_id=AGENT, buyer="buyer-1", allowed=None):
    app = FastAPI()
    app.include_router(route.partner_router)
    app.include_router(route.internal_router)
    app.dependency_overrides[get_agent_context] = lambda: SimpleNamespace(
        agent_id=agent_id, agent={"agent_id": agent_id}, allowed_merchants=allowed)
    app.dependency_overrides[get_agent_user_context] = lambda: (
        AgentUserContext(agent_user_ref=buyer, issuer="https://issuer.example", subject=buyer) if buyer else None)
    return app


async def _call(app, method, path, body=None, headers=None):
    async with _HTTP(transport=httpx.ASGITransport(app=app), base_url="https://backend.example") as http:
        content = body if isinstance(body, (str, bytes)) or body is None else json.dumps(body)
        return await http.request(method, path, content=content, headers=headers or {})


GATEWAY_TOKEN = "fixture-gateway-identity"


async def create(app=None, body=BODY, gateway=True):
    headers = {gateway_channel.GATEWAY_IDENTITY_HEADER: GATEWAY_TOKEN} if gateway else {}
    return await _call(app or _app(), "POST", PARTNER, body, headers)


def page(agent=AGENT, key=KEY):
    return {"X-Internal-Key": key, "X-Agenpas-Agent-Id": agent}


async def test_create_returns_the_partner_view_and_a_replay_returns_the_same_row(gates, isolated_db):
    first = await create()
    assert first.status_code == 201, first.text
    view = first.json()
    assert view["status"] == "awaiting_buyer" and view["phase"] == "choosing" and view["version"] == 1
    assert view["expires_at"] == 1_000 + 24 * 3600 and view["purchase_id"] is None
    assert set(view) == {"selection_id", "status", "phase", "version", "expires_at", "merchant_domain",
                         "product_url", "suggested_variant_id", "purchase_id"}
    assert first.headers["cache-control"] == "no-store"
    gates.prepare = False  # a replay answers whatever the gates say today: it opens nothing
    again = await create()
    assert again.status_code == 200 and again.json() == view


async def test_another_product_under_the_same_reference_is_a_conflict(gates, isolated_db):
    assert (await create()).status_code == 201
    other = await create(body={**BODY, "product_url": "https://shop.example/products/other"})
    assert (other.status_code, other.json()) == (409, {"error": "idempotency_conflict"})


async def test_the_reference_is_per_buyer_and_per_agent(gates, isolated_db):
    a = (await create()).json()["selection_id"]
    b = (await create(_app(buyer="buyer-2"))).json()["selection_id"]
    assert a != b
    gates.prepare = True
    monkey_agent = _app(agent_id="agent_other")
    assert (await create(monkey_agent)).status_code == 404, "the lane is off for that agent"


@pytest.mark.parametrize("close, expected", [
    ("prepare", (404, "not_available")),
    ("market", (404, "not_available")),
    ("woo", (404, "not_available")),
    ("rail", (404, "not_available")),
    ("merchant_not_eligible", (None, "merchant_not_eligible")),
    ("merchant_not_purchasable", (None, "merchant_not_purchasable")),
])
async def test_a_new_selection_passes_every_gate_of_the_lane(gates, isolated_db, close, expected):
    if close == "prepare":
        gates.prepare = False
    elif close == "market":
        gates.market = False
    elif close == "woo":
        gates.woo = True
    elif close == "rail":
        gates.rail = "reap"
    else:
        gates.store_refusal = close
    response = await create()
    if expected[0] is not None:
        assert response.status_code == expected[0]
    else:
        assert 400 <= response.status_code < 500
    assert response.json()["error"] == expected[1]
    assert await ledger.read_for_owner(agent_id=AGENT, agent_user_ref_hash=OWNER,
                                       client_reference=BODY["client_reference"]) is None


async def test_the_store_gate_reads_the_host_and_its_merchant_key(gates, isolated_db):
    await create(body={**BODY, "merchant_domain": "WWW.Shop.Example",
                       "product_url": "https://www.shop.example/products/glow-serum"})
    assert gates.calls == [("eligible", "www.shop.example", "shop.example", "US")]


async def test_no_merchant_scope_and_no_buyer_are_refused(gates, isolated_db):
    assert (await create(_app(allowed=[]))).status_code == 404
    no_buyer = await create(_app(buyer=None))
    assert no_buyer.json()["error"] == "agent_user_required"


@pytest.mark.parametrize("bad", [
    # Not exactly "US", and not a well-formed market the rail does not serve (that is market_not_supported, below).
    {**BODY, "market_country": "us"}, {**BODY, "market_country": " GB"}, {**BODY, "market_country": "GB "},
    {**BODY, "market_country": "GBR"}, {**BODY, "market_country": "G1"}, {**BODY, "market_country": ""},
    {**BODY, "market_country": 1},
    {**BODY, "product_url": "https://shop.example/collections/x/products/glow-serum"},
    {**BODY, "product_url": "https://shop.example/products/glow-serum?variant=1"},
    {**BODY, "merchant_domain": "other.example"},
    {**BODY, "gateway_user_ref": "not-a-ref"},
    {**BODY, "client_reference": ""},
    {**BODY, "suggested_variant_id": 101},
    {**BODY, "extra": 1},
    {k: v for k, v in BODY.items() if k != "client_reference"},
    "not json",
    json.dumps(BODY) + " " * 5000,
])
async def test_malformed_bodies_are_400_and_write_nothing(gates, isolated_db, monkeypatch, bad):
    monkeypatch.delenv("A2A_RAIL_MARKETS", raising=False)
    response = await create(body=bad)
    assert (response.status_code, response.json()) == (400, {"error": "invalid_request"})


# ── MARKET_NOT_SUPPORTED: a well-formed market the A2A rail does not serve, named in prepare's place ──


def _with_envelope(app):
    """The app as main.py serves it: ErrorHandlerMiddleware re-wraps every 4xx (the gateway reads either shape)."""
    from middleware.error_handler import ErrorHandlerMiddleware

    app.add_middleware(ErrorHandlerMiddleware)
    return app


async def _nothing_written():
    assert await ledger.read_for_owner(agent_id=AGENT, agent_user_ref_hash=OWNER,
                                       client_reference=BODY["client_reference"]) is None


@pytest.mark.parametrize("sent, named", [("GB", "GB"), ("gb", "GB"), ("CA", "CA"), ("JP", "JP")])
async def test_an_unserved_market_is_named_and_nothing_is_written_or_read(
        gates, isolated_db, monkeypatch, sent, named):
    monkeypatch.setenv("A2A_RAIL_MARKETS", "US")
    response = await create(body={**BODY, "market_country": sent})
    assert response.status_code == 400, response.text
    assert response.json() == {"error": "market_not_supported", "field": "market_country", "value": named,
                               "supported_markets": ["US"]}
    assert gates.calls == []  # the store is never read
    await _nothing_written()


async def test_the_refusal_lists_the_markets_on_and_reaches_the_wire_in_the_apps_envelope(
        gates, isolated_db, monkeypatch):
    from tests.market_not_supported_wire import record_wire

    monkeypatch.setenv("A2A_RAIL_MARKETS", "US")
    response = await create(_with_envelope(_app()), body={**BODY, "market_country": "GB"})
    assert response.status_code == 400, response.text
    data = {"error": "market_not_supported", "field": "market_country", "value": "GB", "supported_markets": ["US"]}
    assert response.json()["detail"] == response.json()["error"]["details"] == data
    record_wire("selection_400_market_not_supported", response)
    # On: US, TW, CA. Served (a2a_markets.served_markets): the US and CA; TW's dollar is not measured.
    monkeypatch.setenv("A2A_RAIL_MARKETS", "US,TW,CA")
    listed = await create(body={**BODY, "market_country": "GB"})
    assert listed.json()["supported_markets"] == ["CA", "US"]


async def test_a_served_market_other_than_the_us_is_still_invalid_request(gates, isolated_db, monkeypatch):
    # Which markets this route takes is unchanged: the US only.
    monkeypatch.setenv("A2A_RAIL_MARKETS", "US,CA")
    response = await create(body={**BODY, "market_country": "CA"})
    assert (response.status_code, response.json()) == (400, {"error": "invalid_request"})
    await _nothing_written()


@pytest.mark.parametrize("gate", ["lane_off", "not_pilot", "no_merchant_scope", "woo_seller"])
async def test_the_hidden_gates_answer_before_the_market(gates, isolated_db, monkeypatch, gate):
    # The agent and lane dark gates hide whether this caller may use the lane at all (or at a WooCommerce seller):
    # each answers first, exactly as it does for the US, and never market_not_supported.
    monkeypatch.setenv("A2A_RAIL_MARKETS", "US")
    app = _app()
    if gate == "lane_off":
        gates.prepare = False
    elif gate == "not_pilot":
        app = _app(agent_id="agent_other")
    elif gate == "no_merchant_scope":
        app = _app(allowed=[])
    else:
        gates.woo = True
    answers = {}
    for market in ("GB", "US"):
        response = await create(app, body={**BODY, "market_country": market,
                                           "client_reference": f"hidden-{gate}-{market}"})
        answers[market] = (response.status_code, response.json())
    assert answers["GB"] == answers["US"] == (404, {"error": "not_available"}), answers
    assert gates.calls == []


@pytest.mark.parametrize("close", ["us_switched_off", "rail", "merchant_not_eligible"])
async def test_the_store_seller_and_rail_gates_answer_after_the_market(gates, isolated_db, monkeypatch, close):
    # Prepare's order: the market is named before the US switch, the rail router and the store's eligibility.
    monkeypatch.setenv("A2A_RAIL_MARKETS", "US")
    if close == "us_switched_off":
        gates.market = False
    elif close == "rail":
        gates.rail = "reap"
    else:
        gates.store_refusal = close
    response = await create(body={**BODY, "market_country": "GB"})
    assert (response.status_code, response.json()["error"]) == (400, "market_not_supported"), response.text
    assert gates.calls == []
    await _nothing_written()


async def test_an_unserved_market_never_replays_a_references_row(gates, isolated_db, monkeypatch):
    monkeypatch.setenv("A2A_RAIL_MARKETS", "US")
    assert (await create()).status_code == 201
    again = await create(body={**BODY, "market_country": "GB"})
    assert (again.status_code, again.json()["error"]) == (400, "market_not_supported"), again.text
    assert (await create()).status_code == 200  # the US request still replays its row


async def test_the_create_is_gateway_only_when_enforced(gates, isolated_db, monkeypatch):
    monkeypatch.setenv("AGENT_PURCHASE_GATEWAY_ONLY", "enforce")
    response = await create(gateway=False)
    assert response.status_code == 403
    assert await ledger.read_for_owner(agent_id=AGENT, agent_user_ref_hash=OWNER,
                                       client_reference=BODY["client_reference"]) is None


async def test_the_page_reads_its_selection_with_what_it_needs_and_no_owner_hash(gates, isolated_db):
    sid = (await create()).json()["selection_id"]
    response = await _call(_app(), "GET", f"{INTERNAL}/{sid}", headers=page())
    assert response.status_code == 200, response.text
    view = response.json()
    assert view["gateway_user_ref"] == "usr_fixtureFixture01" and view["agent_id"] == AGENT
    assert view["data"] is None and view["approval"] is None and view["offer_expires_at"] is None
    assert OWNER not in response.text and "psk_" not in response.text
    assert "agent_user_ref_hash" not in view and "idempotency_key" not in view


async def test_the_page_is_scoped_to_the_agent_on_its_link(gates, isolated_db):
    sid = (await create()).json()["selection_id"]
    for path in (f"{INTERNAL}/{sid}", f"{INTERNAL}/sel_{'0' * 24}", f"{INTERNAL}/not-an-id"):
        response = await _call(_app(), "GET", path, headers=page(agent="agent_other" if sid in path else AGENT))
        assert (response.status_code, response.json()) == (404, {"error": "selection_not_found"}), path
    missing = await _call(_app(), "GET", f"{INTERNAL}/{sid}", headers={"X-Internal-Key": KEY})
    assert missing.json() == {"error": "agent_id_required"}


@pytest.mark.parametrize("key, expected", [(None, 401), ("x" * 40, 401), (KEY.upper(), 401), ("é".encode("latin-1") * 40, 401)])
async def test_the_internal_key_is_required(gates, isolated_db, key, expected):
    headers = {"X-Agenpas-Agent-Id": AGENT, **({"X-Internal-Key": key} if key else {})}
    response = await _call(_app(), "GET", f"{INTERNAL}/sel_{'0' * 24}", headers=headers)
    assert response.status_code == expected


@pytest.mark.parametrize("server_key", ["", "short", "shared"])
async def test_a_missing_short_or_shared_server_key_refuses_everyone(gates, isolated_db, monkeypatch, server_key):
    if server_key == "shared":
        monkeypatch.setenv("AGENPAS_INTERNAL_READ_KEY", KEY)
    else:
        monkeypatch.setenv(route.INTERNAL_KEY_ENV, server_key)
    response = await _call(_app(), "GET", f"{INTERNAL}/sel_{'0' * 24}", headers=page())
    assert response.status_code == 503


async def test_draft_and_cancel_are_compare_and_set(gates, isolated_db):
    sid = (await create()).json()["selection_id"]
    state = f"{INTERNAL}/{sid}/state"
    drafted = await _call(_app(), "POST", state, {"version": 1, "action": "draft", "data": {"picks": {"Size": "M"}}},
                          headers=page())
    assert drafted.status_code == 200, drafted.text
    assert drafted.json()["version"] == 2 and drafted.json()["data"] == {"picks": {"Size": "M"}}
    stale = await _call(_app(), "POST", state, {"version": 1, "action": "cancel"}, headers=page())
    assert (stale.status_code, stale.json()) == (409, {"error": "selection_stale"})
    cancelled = await _call(_app(), "POST", state, {"version": 2, "action": "cancel"}, headers=page())
    assert cancelled.json()["phase"] == "closed" and cancelled.json()["status"] == "closed"
    after = await _call(_app(), "POST", state, {"version": 3, "action": "draft", "data": {}}, headers=page())
    assert after.status_code == 409
    replay = await create()
    assert replay.json()["status"] == "closed", "the partner sees the buyer's cancel"


async def test_a_draft_clears_a_held_quote_and_another_agent_cannot_write(gates, isolated_db):
    sid = (await create()).json()["selection_id"]
    row = await ledger.read(selection_id=sid, agent_id=AGENT)
    verified = await ledger.advance(selection_id=sid, agent_id=AGENT, expected_version=row["version"],
                                    to_phase="verified", now=1_010, offer_expires_at=1_130)
    other = await _call(_app(), "POST", f"{INTERNAL}/{sid}/state",
                        {"version": verified["version"], "action": "cancel"}, headers=page(agent="agent_other"))
    assert other.status_code == 404
    drafted = await _call(_app(), "POST", f"{INTERNAL}/{sid}/state",
                          {"version": verified["version"], "action": "draft", "data": {"picks": {}}}, headers=page())
    assert drafted.json()["phase"] == "choosing" and drafted.json()["offer_expires_at"] is None


@pytest.mark.parametrize("bad", [
    {"version": 1, "action": "approve"},
    {"version": 1, "action": "draft"},
    {"version": 1, "action": "draft", "data": {"email": "a@b.c"}},
    {"version": 1, "action": "cancel", "data": {}},
    {"version": "1", "action": "cancel"},
    {"version": 1, "action": "cancel", "phase": "started"},
    "[]",
])
async def test_malformed_state_writes_are_400(gates, isolated_db, bad):
    sid = (await create()).json()["selection_id"]
    response = await _call(_app(), "POST", f"{INTERNAL}/{sid}/state", bad, headers=page())
    assert (response.status_code, response.json()) == (400, {"error": "invalid_selection_state"})
    assert (await ledger.read(selection_id=sid, agent_id=AGENT))["version"] == 1


async def test_the_dial_off_is_a_missing_route_and_mount_registers_nothing(gates, isolated_db, monkeypatch):
    sid = (await create()).json()["selection_id"]
    monkeypatch.setenv(route.ENABLED_ENV, "0")
    assert (await create()).status_code == 404
    assert (await _call(_app(), "GET", f"{INTERNAL}/{sid}", headers=page())).status_code == 404
    bare = FastAPI()
    assert route.mount(bare) is False
    assert not [r for r in bare.routes if "product-selections" in getattr(r, "path", "")]
    monkeypatch.setenv(route.ENABLED_ENV, "1")
    assert route.mount(bare) is True
    assert {r.path for r in bare.routes if "product-selections" in getattr(r, "path", "")} == {
        PARTNER, f"{INTERNAL}/{{selection_id}}", f"{INTERNAL}/{{selection_id}}/state",
        f"{INTERNAL}/{{selection_id}}/quote", f"{INTERNAL}/{{selection_id}}/eligibility",
        f"{INTERNAL}/{{selection_id}}/approve"}


@pytest.mark.parametrize("dial", ["off", "shadow", "enforce"])
async def test_a_direct_caller_cannot_name_a_buyer_gateway_ref_whatever_the_dial(gates, isolated_db, monkeypatch, dial):
    """be#3144 review (d): the body's gateway_user_ref is the gateway's word, taken only beside a verified gateway
    identity; with the dial off nothing is verified, so the create is refused and nothing is written."""
    monkeypatch.setenv("AGENT_PURCHASE_GATEWAY_ONLY", dial)
    for gateway in (False,) if dial == "off" else (False, True):
        response = await create(gateway=gateway)
        if gateway:
            assert response.status_code == 201, response.text
        else:
            assert response.status_code == 403
            assert await ledger.read_for_owner(agent_id=AGENT, agent_user_ref_hash=OWNER,
                                               client_reference=BODY["client_reference"]) is None
    if dial == "off":  # a valid gateway token is not even read with the dial off: still refused
        assert (await create()).status_code == 403


async def test_pilot_selections_refuses_invalid_and_valid_new_bodies_identically(gates, isolated_db, monkeypatch):
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", json.dumps([[AGENT, "custom", "pilot", 30]]))
    for payload in ({}, BODY):
        response = await create(body=payload)
        assert (response.status_code, response.json()) == (404, {"error": "not_available"})


async def test_unapproved_production_agent_gets_go_live_required_on_selection_create_while_replays_survive(
        gates, isolated_db, monkeypatch):
    from routes import agent_go_live

    first = await create()
    assert first.status_code == 201, first.text
    sid = first.json()["selection_id"]

    monkeypatch.setenv("PIVOTA_ENV", "production")
    monkeypatch.setenv(agent_go_live.ROUTES_ENABLED_ENV, "1")
    monkeypatch.setenv("AGENT_PURCHASE_LINK_PREPARE_ENABLED", "1")
    monkeypatch.setenv("PAYMENT_ORCHESTRATOR_ENABLED", "1")
    monkeypatch.setenv("AGENT_PURCHASE_LEDGER_ENABLED", "1")
    monkeypatch.setenv("A2A_RAIL_ENABLED", "1")
    monkeypatch.setenv("A2A_RAIL_CREATE_ENABLED", "1")
    monkeypatch.setenv("A2A_RAIL_PILOT_AGENT_IDS", "agent_other")
    gates.prepare = False

    replay = await create()
    assert replay.status_code == 200 and replay.json()["selection_id"] == sid

    fresh = await create(body={**BODY, "client_reference": "chat-42/unapproved-1"})
    assert fresh.status_code == 409, fresh.text
    assert fresh.json() == {"error": "agent_go_live_required", "go_live_url": "https://developer.pivota.cc/go-live"}

"""routes/agent_product_baskets.py (ADR-035 D7, phase B1): the partner create (replay first, the lane's gates, a
failing store leaves at once, gateway only) and the gateway page's read/state (the selection page's key,
agent-scoped, CAS; the agent's lines are never rewritten). The ledger is real (SQLite or the PostgreSQL gate); the
lane's gates are stubbed where the selection route calls them."""

import copy
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

import routes.agent_commerce_purchases as door
import routes.agent_product_baskets as route
import routes.agent_product_selections as selection_routes
import services.agent_basket_presence as presence
import services.reap_agentic_purchase as reap_svc
from db import agent_product_baskets as ledger
from routes.agent_auth import get_agent_context
from routes.agent_user_auth import AgentUserContext, get_agent_user_context
from utils import purchase_gateway_channel as gateway_channel
from tests.test_agent_product_baskets_db import isolated_db  # noqa: F401

AGENT = "agent_chance_us"
OWNER = "b" * 64
KEY = "k" * 40
TEE = "https://goods.example/products/pocket-tee"
TINT = "https://shop.example/products/lip-tint"
BALM = "https://shop.example/products/lip-balm"
BODY = {"market_country": "US", "client_reference": "chat-42/basket-1", "gateway_user_ref": "usr_fixtureFixture01",
        "items": [{"product_url": TEE, "merchant_domain": "goods.example", "suggested_variant_id": "101"},
                  {"product_url": TINT, "merchant_domain": "shop.example"},
                  {"product_url": BALM, "merchant_domain": "shop.example", "quantity": 2}]}
PARTNER = "/agent/v2/commerce/baskets"
INTERNAL = "/agent/internal/commerce/baskets"
#: Saved at import: a network guard another collected file installs swaps httpx.AsyncClient during a test.
_HTTP = httpx.AsyncClient


@pytest.fixture
def gates(monkeypatch):
    """The lane open for AGENT and every store passing. Tests close one gate at a time."""
    state = SimpleNamespace(prepare=True, refusals={}, calls=[])

    async def owner_hash(agent_user, agent_id):
        if agent_user is None:
            raise reap_svc.PurchaseRefused("agent_user_required")
        return OWNER if agent_user.agent_user_ref == "buyer-1" else "c" * 64

    async def store_gates(context, host):
        state.calls.append(host)
        refusal = state.refusals.get(host)
        if refusal == "dark":
            return selection_routes._error(404, "not_available")
        if refusal:
            raise reap_svc.PurchaseRefused(refusal)
        return None

    monkeypatch.setattr(door, "_owner_hash", owner_hash)
    monkeypatch.setattr(door, "_link_prepare_enabled", lambda agent_id: state.prepare and agent_id == AGENT)
    monkeypatch.setattr(selection_routes, "_store_gates", store_gates)
    monkeypatch.setattr(route, "_now", lambda: 1_000)
    monkeypatch.setenv(route.ENABLED_ENV, "1")
    monkeypatch.setenv(selection_routes.INTERNAL_KEY_ENV, KEY)
    # The create takes the buyer's gateway ref only beside a verified gateway identity: shadow, and a fake verifier
    # that accepts exactly the fixture's token (create() sends it unless told not to).
    monkeypatch.setenv("AGENT_PURCHASE_GATEWAY_ONLY", "shadow")

    async def verify(token):
        if token == GATEWAY_TOKEN:
            return gateway_channel.VERDICT_OK, {"email": "gateway@fixture.example"}, "fixture"
        return "invalid", None, None

    monkeypatch.setattr(gateway_channel, "verify", verify)
    # A stand-in for the rail's presence verifier (ADR-035 D7.1): start() records the exact scope it was asked for;
    # confirm() verifies a reference only for that same scope, and only once the buyer's passkey passed.
    state.verifier = FakeVerifier()
    monkeypatch.setattr(presence, "verifier", lambda: state.verifier)
    return state


def _app(agent_id=AGENT, buyer="buyer-1"):
    app = FastAPI()
    app.include_router(route.partner_router)
    app.include_router(route.internal_router)
    app.dependency_overrides[get_agent_context] = lambda: SimpleNamespace(
        agent_id=agent_id, agent={"agent_id": agent_id}, allowed_merchants=None)
    app.dependency_overrides[get_agent_user_context] = lambda: (
        AgentUserContext(agent_user_ref=buyer, issuer="https://issuer.example", subject=buyer) if buyer else None)
    return app


async def _call(app, method, path, body=None, headers=None):
    async with _HTTP(transport=httpx.ASGITransport(app=app), base_url="https://backend.example") as http:
        content = body if isinstance(body, (str, bytes)) or body is None else json.dumps(body)
        return await http.request(method, path, content=content, headers=headers or {})


GATEWAY_TOKEN = "fixture-gateway-identity"


class FakeVerifier:
    def __init__(self):
        self.started, self.passed, self.confirms = {}, set(), []

    async def start(self, scope):
        ref = f"vpk_fixture_{len(self.started) + 1:04d}"
        self.started[ref] = scope
        return presence.Challenge(ref, "card_passkey", {"challenge": "fixture"})

    async def confirm(self, scope, ref):
        self.confirms.append((scope, ref))
        if self.started.get(ref) == scope and ref in self.passed:
            return presence.Verified(ref, "card_passkey")
        return presence.Refused("not_verified")


async def create(app=None, body=BODY, gateway=True):
    headers = {gateway_channel.GATEWAY_IDENTITY_HEADER: GATEWAY_TOKEN} if gateway else {}
    return await _call(app or _app(), "POST", PARTNER, body, headers)


def page(agent=AGENT, key=KEY):
    return {"X-Internal-Key": key, "X-Agenpas-Agent-Id": agent}


async def state(basket_id, body, agent=AGENT):
    return await _call(_app(), "POST", f"{INTERNAL}/{basket_id}/state", body, page(agent))


async def test_create_groups_lines_by_store_and_a_replay_returns_the_same_basket(gates, isolated_db):
    first = await create()
    assert first.status_code == 201, first.text
    view = first.json()
    assert view["status"] == "awaiting_buyer" and view["phase"] == "choosing" and view["version"] == 1
    assert view["expires_at"] == 1_000 + 24 * 3600
    assert [(s["store_no"], s["merchant_domain"], s["state"]) for s in view["stores"]] == [
        (1, "goods.example", "pending"), (2, "shop.example", "pending")]
    assert [(line["line_no"], line["store_no"], line["quantity"]) for line in view["lines"]] == [
        (1, 1, 1), (2, 2, 1), (3, 2, 2)]
    assert set(view) == {"basket_id", "status", "phase", "version", "expires_at", "stores", "lines"}
    assert first.headers["cache-control"] == "no-store"
    assert gates.calls == ["goods.example", "shop.example"], "each store's gates once, in order"
    gates.prepare = False  # a replay answers whatever the gates say today: it opens nothing
    again = await create()
    assert again.status_code == 200 and again.json() == view


async def test_other_lines_under_the_same_reference_are_a_conflict(gates, isolated_db):
    assert (await create()).status_code == 201
    for items in (BODY["items"][:2], [*BODY["items"][:2], {**BODY["items"][2], "quantity": 3}]):
        other = await create(body={**BODY, "items": items})
        assert (other.status_code, other.json()) == (409, {"error": "idempotency_conflict"})


async def test_the_reference_is_per_buyer_and_the_lane_per_agent(gates, isolated_db):
    a = (await create()).json()["basket_id"]
    b = (await create(_app(buyer="buyer-2"))).json()["basket_id"]
    assert a != b
    off = await create(_app(agent_id="agent_other"))
    assert (off.status_code, off.json()) == (404, {"error": "not_available"})
    assert (await create(_app(buyer=None))).json() == {"error": "agent_user_required"}


async def test_a_failing_store_leaves_the_basket_at_once_and_all_failing_writes_nothing(gates, isolated_db):
    gates.refusals = {"shop.example": "merchant_not_purchasable"}
    view = (await create()).json()
    assert [(s["state"], s["reason"]) for s in view["stores"]] == [
        ("pending", None), ("skipped", "merchant_not_purchasable")]
    gates.refusals = {"goods.example": "dark", "shop.example": "dark"}
    none = await create(body={**BODY, "client_reference": "chat-42/basket-2"})
    assert (none.status_code, none.json()) == (404, {"error": "not_available"})
    gates.refusals = {"goods.example": "merchant_not_eligible", "shop.example": "dark"}
    first = await create(body={**BODY, "client_reference": "chat-42/basket-3"})
    assert first.json() == {"error": "merchant_not_eligible"}
    for ref in ("chat-42/basket-2", "chat-42/basket-3"):
        assert await ledger.read_for_owner(agent_id=AGENT, agent_user_ref_hash=OWNER, client_reference=ref) is None


@pytest.mark.parametrize("change", [
    lambda b: b.update(market_country="CA"),
    lambda b: b.update(extra=1),
    lambda b: b.pop("gateway_user_ref"),
    lambda b: b.update(items=[]),
    lambda b: b.update(items=[{"product_url": TEE, "merchant_domain": "goods.example"}] * 2),
    lambda b: b.update(items=[{"product_url": f"https://s{i}.example/products/p", "merchant_domain": f"s{i}.example"}
                              for i in range(6)]),
    lambda b: b.update(items=[{"product_url": f"https://goods.example/products/p{i}",
                               "merchant_domain": "goods.example"} for i in range(21)]),
    lambda b: b["items"][0].update(merchant_domain="shop.example"),
    lambda b: b["items"][0].update(product_url="https://goods.example/collections/all"),
    lambda b: b["items"][0].update(product_url="http://goods.example/products/pocket-tee"),
    lambda b: b["items"][0].update(quantity=0),
    lambda b: b["items"][0].update(quantity=11),
    lambda b: b["items"][0].update(quantity="2"),
    lambda b: b["items"][0].update(suggested_variant_id=101),
    lambda b: b["items"][0].update(note="gift"),
])
async def test_create_refuses_malformed_bodies(gates, isolated_db, change):
    body = copy.deepcopy(BODY)
    change(body)
    response = await create(body=body)
    assert (response.status_code, response.json()) == (400, {"error": "invalid_request"})


async def test_the_www_host_and_its_bare_domain_are_one_store(gates, isolated_db):
    items = [{"product_url": "https://www.shop.example/products/lip-tint", "merchant_domain": "www.shop.example"},
             {"product_url": BALM, "merchant_domain": "shop.example"}]
    view = (await create(body={**BODY, "items": items})).json()
    assert [line["store_no"] for line in view["lines"]] == [1, 1] and len(view["stores"]) == 1


async def test_the_page_reads_its_own_view_scoped_by_agent_and_key(gates, isolated_db):
    basket_id = (await create()).json()["basket_id"]
    read = await _call(_app(), "GET", f"{INTERNAL}/{basket_id}", headers=page())
    assert read.status_code == 200
    view = read.json()
    assert view["gateway_user_ref"] == "usr_fixtureFixture01" and view["page"] == {} and view["approval"] is None
    assert all(s["limit_minor"] is None for s in view["stores"])
    assert "agent_user_ref_hash" not in view and "idempotency_key" not in json.dumps(view)
    assert (await _call(_app(), "GET", f"{INTERNAL}/{basket_id}", headers=page(agent="agent_other"))).status_code == 404
    assert (await _call(_app(), "GET", f"{INTERNAL}/{basket_id}", headers=page(key="x" * 40))).status_code == 401
    assert (await _call(_app(), "GET", f"{INTERNAL}/bsk_nothere", headers=page())).status_code == 404


async def test_a_draft_replaces_only_the_page_snapshot_and_a_stale_version_loses(gates, isolated_db):
    view = (await create()).json()
    page_data = {"picks": {"2": {"Format": "Refill only"}}, "lines": "not the agent's lines"}
    saved = await state(view["basket_id"], {"version": 1, "action": "draft", "data": page_data})
    assert saved.status_code == 200, saved.text
    after = saved.json()
    assert after["version"] == 2 and after["page"] == page_data and after["lines"] == view["lines"]
    stale = await state(view["basket_id"], {"version": 1, "action": "draft", "data": {}})
    assert (stale.status_code, stale.json()) == (409, {"error": "basket_stale"})
    assert (await state(view["basket_id"], {"version": 2, "action": "draft",
                                            "data": {"email": "x@example.com"}})).status_code == 400


async def test_remove_store_takes_one_store_out_but_never_the_last(gates, isolated_db):
    view = (await create()).json()
    removed = await state(view["basket_id"], {"version": 1, "action": "remove_store", "store_no": 2})
    assert removed.status_code == 200, removed.text
    after = removed.json()
    assert after["version"] == 2 and [(s["state"], s["reason"]) for s in after["stores"]] == [
        ("pending", None), ("skipped", "buyer_removed")]
    last = await state(view["basket_id"], {"version": 2, "action": "remove_store", "store_no": 1})
    assert (last.status_code, last.json()) == (409, {"error": "basket_stale"})
    again = await state(view["basket_id"], {"version": 2, "action": "remove_store", "store_no": 2})
    assert again.status_code == 409


async def test_cancel_closes_and_a_closed_basket_takes_nothing(gates, isolated_db):
    view = (await create()).json()
    closed = await state(view["basket_id"], {"version": 1, "action": "cancel"})
    assert closed.status_code == 200 and closed.json()["status"] == "closed"
    late = await state(view["basket_id"], {"version": 2, "action": "draft", "data": {}})
    assert late.status_code == 409


@pytest.mark.parametrize("body", [
    {"version": 1, "action": "approve"},
    {"version": "1", "action": "cancel"},
    {"version": 1, "action": "cancel", "data": {}},
    {"version": 1, "action": "draft"},
    {"version": 1, "action": "draft", "data": []},
    {"version": 1, "action": "draft", "data": {"x": "y" * (64 * 1024)}},
    {"version": 1, "action": "remove_store"},
    {"version": 1, "action": "remove_store", "store_no": 6},
    {"version": 1, "action": "remove_store", "store_no": 1, "data": {}},
])
async def test_state_refuses_malformed_bodies(gates, isolated_db, body):
    basket_id = (await create()).json()["basket_id"]
    response = await state(basket_id, body)
    assert (response.status_code, response.json()) == (400, {"error": "invalid_basket_state"})


async def test_the_dial_off_answers_as_a_path_that_does_not_exist(gates, isolated_db, monkeypatch):
    basket_id = (await create()).json()["basket_id"]
    monkeypatch.delenv(route.ENABLED_ENV)
    assert (await create()).json() == {"detail": "Not Found"}
    assert (await _call(_app(), "GET", f"{INTERNAL}/{basket_id}", headers=page())).json() == {"detail": "Not Found"}
    assert route.mount(FastAPI()) is False
    monkeypatch.setenv(route.ENABLED_ENV, "1")
    assert route.mount(FastAPI()) is True


def test_the_partner_create_runs_behind_the_gateway_channel():
    from utils import purchase_gateway_channel as channel

    create_route = next(r for r in route.partner_router.routes if "POST" in r.methods)
    labels = [channel.channel_route(d.call) for d in create_route.dependant.dependencies]
    assert "baskets.create" in labels


# ── the approval ─────────────────────────────────────────────────────────────────────────────────────────────

CHECKS = {
    "1": {"lines": [{"line_no": 1, "variant_id": "101", "unit_minor": 1600, "quantity": 1}],
          "limit_minor": 2240, "checked_until": 1_900},
    "2": {"lines": [{"line_no": 2, "variant_id": "201", "unit_minor": 1400, "quantity": 1},
                    {"line_no": 3, "variant_id": "301", "unit_minor": 500, "quantity": 2}],
          "limit_minor": 3100, "checked_until": 1_900},
}
SHOWN = "e" * 64


async def _ready(checks=CHECKS, body=BODY):
    """A basket the per-store check (the next step) has made ready: its checks written straight to the ledger."""
    view = (await create(body=body)).json()
    basket = await ledger.read(basket_id=view["basket_id"], agent_id=AGENT)
    data = {**basket["data"], "checks": checks}
    return await ledger.advance(basket_id=basket["basket_id"], agent_id=AGENT, expected_version=basket["version"],
                                to_phase="ready", now=1_000, data=data)


async def _ready_other():
    return await _ready(body={**BODY, "client_reference": "chat-42/basket-other"})


async def _terms(basket_id):
    return (await _call(_app(), "GET", f"{INTERNAL}/{basket_id}", headers=page())).json()["terms"]


async def approve(basket_id, body, agent=AGENT):
    return await _call(_app(), "POST", f"{INTERNAL}/{basket_id}/approve", body, page(agent))


def _terms_body(basket, terms, **over):
    return {"version": basket["version"], "limits": terms["limits"], "line_set_digest": terms["line_set_digest"],
            "display_hash": SHOWN, "consent_version": route.CONSENT_VERSION, **over}


def _body(basket, terms, presence_ref="vpk_never_started", **over):
    return {**_terms_body(basket, terms), "presence_ref": presence_ref, **over}


async def _passkey(gates, basket, terms, passed=True):
    """The buyer's passkey for exactly these terms: the page starts it, the buyer passes it."""
    started = await _call(_app(), "POST", f"{INTERNAL}/{basket['basket_id']}/presence", _terms_body(basket, terms),
                          page())
    assert started.status_code == 200, started.text
    ref = started.json()["presence_ref"]
    assert started.json() == {"presence_ref": ref, "kind": "card_passkey", "step": {"challenge": "fixture"}}
    if passed:
        gates.verifier.passed.add(ref)
    return ref


async def _confirmed_body(gates, basket, terms, **over):
    return _body(basket, terms, presence_ref=await _passkey(gates, basket, terms), **over)


async def test_the_page_reads_the_terms_only_while_ready(gates, isolated_db):
    view = (await create()).json()
    assert await _terms(view["basket_id"]) is None
    basket = await _ready()
    terms = await _terms(basket["basket_id"])
    assert terms["limits"] == {"1": 2240, "2": 3100} and terms["total_limit_minor"] == 5340
    assert terms["consent_version"] == "agenpaz-basket-v1" and terms["expired"] is False
    assert len(terms["line_set_digest"]) == 64


async def test_approve_records_the_one_approval_and_every_store_limit(gates, isolated_db):
    basket = await _ready()
    terms = await _terms(basket["basket_id"])
    body = await _confirmed_body(gates, basket, terms)
    response = await approve(basket["basket_id"], body)
    assert response.status_code == 200, response.text
    view = response.json()
    assert view["status"] == "placing" and view["phase"] == "approved"
    assert view["approval"]["total_limit_minor"] == 5340 and view["approval"]["display_hash"] == SHOWN
    assert view["approval"]["line_set_digest"] == terms["line_set_digest"]
    assert view["approval"]["approval_expires_at"] == 1_000 + ledger.APPROVAL_SECONDS
    assert [(s["state"], s["limit_minor"]) for s in view["stores"]] == [("approved", 2240), ("approved", 3100)]
    assert all(s["purchase_id"] is None for s in view["stores"]), "nothing is placed in phase B1"
    again = await approve(basket["basket_id"], body)
    assert again.status_code == 200 and again.json() == view, "the same approval replays"
    for over in ({"display_hash": "f" * 64}, {"presence_ref": "vpk_another_one"}):
        other = await approve(basket["basket_id"], {**body, **over})
        assert (other.status_code, other.json()) == (409, {"error": "basket_stale"}), over


async def test_the_body_must_echo_the_recomputed_terms(gates, isolated_db):
    basket = await _ready()
    terms = await _terms(basket["basket_id"])
    for over, error in (
        ({"limits": {"1": 2240, "2": 9999}}, "basket_changed"),
        ({"limits": {"1": 2240}}, "basket_changed"),
        ({"line_set_digest": "0" * 64}, "basket_changed"),
        ({"version": basket["version"] + 1}, "basket_stale"),
    ):
        response = await approve(basket["basket_id"], _body(basket, terms, **over))
        assert (response.status_code, response.json()) == (409, {"error": error}), over
    assert (await ledger.read(basket_id=basket["basket_id"], agent_id=AGENT))["approved_at"] is None


async def test_an_expired_check_or_a_draft_blocks_the_approval(gates, isolated_db, monkeypatch):
    basket = await _ready()
    terms = await _terms(basket["basket_id"])
    monkeypatch.setattr(route, "_now", lambda: 1_900)
    late = await approve(basket["basket_id"], _body(basket, terms))
    assert (late.status_code, late.json()) == (409, {"error": "check_expired"})
    monkeypatch.setattr(route, "_now", lambda: 1_000)
    drafted = await state(basket["basket_id"], {"version": basket["version"], "action": "draft", "data": {}})
    assert drafted.json()["checks"] == {} and drafted.json()["terms"] is None, "a change drops the checks"
    stale = await approve(basket["basket_id"], _body(basket, terms, version=drafted.json()["version"]))
    assert (stale.status_code, stale.json()) == (409, {"error": "basket_stale"})


async def test_a_removed_store_is_not_in_the_terms(gates, isolated_db):
    view = (await create()).json()
    removed = (await state(view["basket_id"], {"version": 1, "action": "remove_store", "store_no": 2})).json()
    basket = await ledger.read(basket_id=view["basket_id"], agent_id=AGENT)
    ready = await ledger.advance(basket_id=basket["basket_id"], agent_id=AGENT, expected_version=removed["version"],
                                 to_phase="ready", now=1_000, data={**basket["data"], "checks": {"1": CHECKS["1"]}})
    terms = await _terms(ready["basket_id"])
    assert terms["limits"] == {"1": 2240}
    approved = (await approve(ready["basket_id"], await _confirmed_body(gates, ready, terms))).json()
    assert [(s["state"], s["limit_minor"]) for s in approved["stores"]] == [("approved", 2240), ("skipped", None)]


@pytest.mark.parametrize("checks", [
    {"1": CHECKS["1"]},
    {**CHECKS, "1": {**CHECKS["1"], "limit_minor": 1000}},
    {**CHECKS, "1": {**CHECKS["1"], "lines": [{**CHECKS["1"]["lines"][0], "variant_id": "0"}]}},
    {**CHECKS, "1": {**CHECKS["1"], "lines": [{**CHECKS["1"]["lines"][0], "quantity": 2}]}},
    {**CHECKS, "2": {**CHECKS["2"], "lines": CHECKS["2"]["lines"][:1]}},
])
async def test_a_check_that_does_not_cover_every_line_gives_no_terms(gates, isolated_db, checks):
    basket = await _ready(checks)
    assert await _terms(basket["basket_id"]) is None
    body = {"version": basket["version"], "limits": {"1": 2240, "2": 3100}, "line_set_digest": "a" * 64,
            "display_hash": SHOWN, "consent_version": route.CONSENT_VERSION, "presence_ref": "vpk_never_started"}
    response = await approve(basket["basket_id"], body)
    assert (response.status_code, response.json()) == (409, {"error": "basket_changed"})


@pytest.mark.parametrize("over", [
    {"consent_version": "agenpas-selection-v1"},
    {"display_hash": "E" * 64},
    {"limits": {"6": 100}},
    {"limits": {"1": 0}},
    {"limits": []},
    {"extra": 1},
    {"presence_ref": None},
    {"presence_ref": "no spaces allowed"},
    {"presence_ref": "x" * 65},
])
async def test_approve_refuses_malformed_bodies(gates, isolated_db, over):
    basket = await _ready()
    body = {"version": basket["version"], "limits": {"1": 2240, "2": 3100}, "line_set_digest": "a" * 64,
            "display_hash": SHOWN, "consent_version": route.CONSENT_VERSION, "presence_ref": "vpk_never_started",
            **over}
    response = await approve(basket["basket_id"], body)
    assert (response.status_code, response.json()) == (400, {"error": "invalid_basket_state"})


async def test_concurrent_approvals_of_the_same_terms_all_answer_the_approval(gates, isolated_db):
    from tests.test_agent_product_baskets_db import race

    basket = await _ready()
    terms = await _terms(basket["basket_id"])
    body = await _confirmed_body(gates, basket, terms)
    results = await race(*(approve(basket["basket_id"], body) for _ in range(3)))
    assert [r.status_code for r in results] == [200, 200, 200]
    assert len({json.dumps(r.json(), sort_keys=True) for r in results}) == 1


# ── a paused store (M4) ──────────────────────────────────────────────────────────────────────────────────────

async def _paused(gates):
    """An approved basket whose second store's checkout asked more than its limit (the placing driver's pause)."""
    basket = await _ready()
    terms = await _terms(basket["basket_id"])
    approved = (await approve(basket["basket_id"], await _confirmed_body(gates, basket, terms))).json()
    store = approved["stores"][1]
    placing_row = await ledger.advance_store(basket_id=basket["basket_id"], agent_id=AGENT, store_no=2,
                                             expected_version=store["version"], to_state="placing", now=1_100,
                                             purchase_id="ap_" + "9" * 24)
    paused = await ledger.advance_store(basket_id=basket["basket_id"], agent_id=AGENT, store_no=2,
                                        expected_version=placing_row["version"], to_state="paused", now=1_200,
                                        reason="over_limit", asked_minor=store["limit_minor"] + 300)
    return basket["basket_id"], paused


async def _store_passkey(gates, basket_id, paused, passed=True):
    started = await _call(_app(), "POST", f"{INTERNAL}/{basket_id}/stores/2/presence",
                          {"store_version": paused["version"], "limit_minor": paused["asked_minor"]}, page())
    assert started.status_code == 200, started.text
    ref = started.json()["presence_ref"]
    if passed:
        gates.verifier.passed.add(ref)
    return ref


async def test_the_buyer_approves_exactly_what_a_paused_store_asked(gates, isolated_db):
    basket_id, paused = await _paused(gates)
    ref = await _store_passkey(gates, basket_id, paused)
    read = (await _call(_app(), "GET", f"{INTERNAL}/{basket_id}", headers=page())).json()
    shown = read["stores"][1]
    assert (shown["state"], shown["asked_minor"], shown["version"]) == ("paused", paused["asked_minor"], paused["version"])
    url = f"{INTERNAL}/{basket_id}/stores/2/reapprove"
    for body, expected in (
        ({"store_version": paused["version"], "limit_minor": paused["asked_minor"] - 1, "presence_ref": ref},
         (409, "basket_changed")),
        ({"store_version": paused["version"] + 1, "limit_minor": paused["asked_minor"], "presence_ref": ref},
         (409, "basket_stale")),
        ({"store_version": paused["version"], "limit_minor": paused["asked_minor"]}, (400, "invalid_basket_state")),
        ({"store_version": paused["version"], "limit_minor": paused["asked_minor"], "presence_ref": "bad ref"},
         (400, "invalid_basket_state")),
    ):
        response = await _call(_app(), "POST", url, body, page())
        assert (response.status_code, response.json()["error"]) == expected, body
    assert (await _call(_app(), "POST", f"{INTERNAL}/{basket_id}/stores/1/reapprove",
                        {"store_version": 1, "limit_minor": 1, "presence_ref": ref}, page())).status_code == 409, \
        "store 1 is not paused"
    ok = await _call(_app(), "POST", url, {"store_version": paused["version"], "limit_minor": paused["asked_minor"],
                                           "presence_ref": ref}, page())
    assert ok.status_code == 200, ok.text
    store = ok.json()["stores"][1]
    assert (store["state"], store["limit_minor"], store["asked_minor"]) == ("approved", paused["asked_minor"], None)
    other = await _call(_app(), "POST", url, {"store_version": paused["version"], "limit_minor": paused["asked_minor"],
                                              "presence_ref": ref}, page(agent="agent_other"))
    assert other.status_code == 404


async def test_the_buyer_skips_a_paused_store(gates, isolated_db):
    basket_id, paused = await _paused(gates)
    url = f"{INTERNAL}/{basket_id}/stores/2/skip"
    skipped = await _call(_app(), "POST", url, {"store_version": paused["version"]}, page())
    assert skipped.status_code == 200
    assert [(s["state"], s["reason"]) for s in skipped.json()["stores"]][1] == ("skipped", "buyer_skipped")
    again = await _call(_app(), "POST", url, {"store_version": paused["version"]}, page())
    assert (again.status_code, again.json()) == (409, {"error": "basket_stale"})


@pytest.mark.parametrize("mode", ["off", "shadow", "enforce"])
async def test_the_buyer_gateway_ref_is_taken_only_beside_a_verified_gateway(gates, isolated_db, monkeypatch, mode):
    monkeypatch.setenv("AGENT_PURCHASE_GATEWAY_ONLY", mode)
    for headers in ({}, {gateway_channel.GATEWAY_IDENTITY_HEADER: "not-the-gateway"}):
        response = await _call(_app(), "POST", PARTNER, BODY, headers)
        assert response.status_code == 403, (mode, headers, response.text)
    assert await ledger.read_for_owner(agent_id=AGENT, agent_user_ref_hash=OWNER,
                                       client_reference=BODY["client_reference"]) is None, "nothing was written"
    verified = await create()
    assert verified.status_code == (403 if mode == "off" else 201), (mode, verified.text)


# ── the buyer is present at the money step (ADR-035 D7.1) ────────────────────────────────────────────────────

async def _all_rows():
    from tests.test_agent_product_baskets_db import _tables

    return await _tables(ledger.database)


async def test_with_no_verifier_nothing_starts_and_nothing_is_approved(gates, isolated_db, monkeypatch):
    monkeypatch.setattr(presence, "verifier", lambda: None)
    assert presence.verifier() is None
    basket = await _ready()
    terms = await _terms(basket["basket_id"])
    before = await _all_rows()
    started = await _call(_app(), "POST", f"{INTERNAL}/{basket['basket_id']}/presence", _terms_body(basket, terms), page())
    assert (started.status_code, started.json()) == (503, {"error": "buyer_presence_unavailable"})
    refused = await approve(basket["basket_id"], _body(basket, terms, presence_ref="vpk_made_up_by_agent"))
    assert (refused.status_code, refused.json()) == (403, {"error": "buyer_presence_required"})
    assert await _all_rows() == before, "no row, no state change"


async def test_the_production_seam_has_no_verifier_yet():
    import importlib

    assert importlib.reload(presence).verifier() is None


async def test_the_agent_holding_the_link_cannot_approve_without_the_buyers_passkey(gates, isolated_db):
    """The agent calls the page's approve server to server (the internal route, as the gateway would) with every
    term right and each kind of proof it could produce: none of them was passed by the buyer."""
    basket = await _ready()
    terms = await _terms(basket["basket_id"])
    unpassed = await _passkey(gates, basket, terms, passed=False)   # started, never passed: no buyer
    other_basket = await _ready_other()
    other_terms = await _terms(other_basket["basket_id"])
    elsewhere = await _passkey(gates, other_basket, other_terms)      # passed, but for another basket
    shown_else = await _call(_app(), "POST", f"{INTERNAL}/{basket['basket_id']}/presence",
                             _terms_body(basket, terms, display_hash="c" * 64), page())
    other_screen = shown_else.json()["presence_ref"]                   # passed, but for another approval screen
    gates.verifier.passed.add(other_screen)
    before = await _all_rows()
    for ref in ("vpk_made_up_by_agent", unpassed, elsewhere, other_screen):
        refused = await approve(basket["basket_id"], _body(basket, terms, presence_ref=ref))
        assert (refused.status_code, refused.json()) == (403, {"error": "buyer_presence_required"}), ref
    assert await _all_rows() == before, "no row, no state change"
    assert (await ledger.read(basket_id=basket["basket_id"], agent_id=AGENT))["phase"] == "ready"
    scopes = {ref: scope for scope, ref in gates.verifier.confirms}
    assert scopes[unpassed].limits == {1: 2240, 2: 3100} and scopes[unpassed].store_no == 0
    assert scopes[unpassed].merchants == {1: "goods.example", 2: "shop.example"} and scopes[unpassed].total_minor == 5340
    assert scopes[unpassed].display_hash == SHOWN and scopes[unpassed].line_set_digest == terms["line_set_digest"]


async def test_a_passed_proof_approves_once_and_never_another_basket(gates, isolated_db):
    basket = await _ready()
    terms = await _terms(basket["basket_id"])
    body = await _confirmed_body(gates, basket, terms)
    assert (await approve(basket["basket_id"], body)).status_code == 200
    other = await _ready_other()
    other_terms = await _terms(other["basket_id"])
    # Even a verifier that said yes for the other basket cannot make the database take the same proof twice.
    import dataclasses

    passed_for_first = gates.verifier.started[body["presence_ref"]]
    gates.verifier.started[body["presence_ref"]] = dataclasses.replace(
        passed_for_first, basket_id=other["basket_id"], limits={int(n): v for n, v in other_terms["limits"].items()},
        line_set_digest=other_terms["line_set_digest"])
    before = await _all_rows()
    reused = await approve(other["basket_id"], _body(other, other_terms, presence_ref=body["presence_ref"]))
    assert reused.status_code in (403, 409), reused.text
    assert await _all_rows() == before, "no row, no state change"


async def test_the_agent_cannot_reapprove_a_paused_store_without_the_buyers_passkey(gates, isolated_db, monkeypatch):
    basket_id, paused = await _paused(gates)
    url = f"{INTERNAL}/{basket_id}/stores/2/reapprove"
    whole = (await ledger.read(basket_id=basket_id, agent_id=AGENT))["stores"][0]["limit_presence_ref"]
    unpassed = await _store_passkey(gates, basket_id, paused, passed=False)
    before = await _all_rows()
    for ref in ("vpk_made_up_by_agent", unpassed, whole):
        refused = await _call(_app(), "POST", url, {"store_version": paused["version"],
                                                    "limit_minor": paused["asked_minor"], "presence_ref": ref}, page())
        assert (refused.status_code, refused.json()) == (403, {"error": "buyer_presence_required"}), ref
    monkeypatch.setattr(presence, "verifier", lambda: None)
    started = await _call(_app(), "POST", f"{INTERNAL}/{basket_id}/stores/2/presence",
                          {"store_version": paused["version"], "limit_minor": paused["asked_minor"]}, page())
    assert (started.status_code, started.json()) == (503, {"error": "buyer_presence_unavailable"})
    gates.verifier.passed.add(unpassed)
    none = await _call(_app(), "POST", url, {"store_version": paused["version"], "limit_minor": paused["asked_minor"],
                                             "presence_ref": unpassed}, page())
    assert (none.status_code, none.json()) == (403, {"error": "buyer_presence_required"}), "no verifier, no limit"
    assert await _all_rows() == before, "no row, no state change"
    store = (await ledger.read(basket_id=basket_id, agent_id=AGENT))["stores"][1]
    assert (store["state"], store["asked_minor"]) == ("paused", paused["asked_minor"])


async def test_a_store_passkey_is_scoped_to_that_store_and_its_ask(gates, isolated_db):
    basket_id, paused = await _paused(gates)
    ref = await _store_passkey(gates, basket_id, paused)
    scope = gates.verifier.started[ref]
    assert (scope.store_no, dict(scope.limits), dict(scope.merchants), scope.total_minor) == (
        2, {2: paused["asked_minor"]}, {2: "shop.example"}, paused["asked_minor"])
    wrong = await _call(_app(), "POST", f"{INTERNAL}/{basket_id}/stores/2/presence",
                        {"store_version": paused["version"], "limit_minor": paused["asked_minor"] + 1}, page())
    assert (wrong.status_code, wrong.json()) == (409, {"error": "basket_changed"})


async def test_a_refused_start_names_its_reason(gates, isolated_db):
    basket = await _ready()
    terms = await _terms(basket["basket_id"])

    async def refuse(scope):
        return presence.Refused("no_saved_card")

    gates.verifier.start = refuse
    started = await _call(_app(), "POST", f"{INTERNAL}/{basket['basket_id']}/presence", _terms_body(basket, terms), page())
    assert (started.status_code, started.json()) == (409, {"error": "buyer_presence_refused", "reason": "no_saved_card"})
    stale = await _call(_app(), "POST", f"{INTERNAL}/{basket['basket_id']}/presence",
                        _terms_body(basket, terms, limits={"1": 1}), page())
    assert (stale.status_code, stale.json()) == (409, {"error": "basket_changed"})


# ── the per-store check ──────────────────────────────────────────────────────────────────────────────────────

PRICES = {"101": 1600, "201": 1400, "301": 500, "302": 650}


@pytest.fixture
def priced(gates, monkeypatch):
    """The selection quote's own preview, stubbed: a price per variant; a refusal or the dark answer per variant."""
    from fastapi.responses import JSONResponse

    seen = SimpleNamespace(calls=[], refusals={})

    async def agent_context(agent_id, request):
        if agent_id != AGENT:
            raise selection_routes._Answer(selection_routes._error(404, "not_available"))
        return SimpleNamespace(agent_id=agent_id)

    async def prepare(context, req):
        seen.calls.append((req.merchant_domain, req.product_url, req.variant_id, req.quantity))
        refusal = seen.refusals.get(req.variant_id)
        if refusal == "dark":
            return JSONResponse({"error": "not_available"}, status_code=404)
        if refusal:
            raise reap_svc.PurchaseRefused(refusal)
        return JSONResponse({"selection": {"variant_id": req.variant_id, "unit_price_minor": PRICES[req.variant_id],
                                           "currency": "USD", "product_name": "Item", "variant_title": "Default"}})

    monkeypatch.setattr(selection_routes, "_agent_context", agent_context)
    monkeypatch.setattr(door, "_prepare_link_selection", prepare)
    monkeypatch.delenv("A2A_RAIL_CHECKOUT_CEILING_MAX_MINOR", raising=False)
    monkeypatch.delenv("A2A_RAIL_CHECKOUT_TAX_ALLOWANCE_BPS", raising=False)
    monkeypatch.delenv("A2A_RAIL_CHECKOUT_SHIPPING_ALLOWANCE_MINOR", raising=False)
    return seen


async def check(basket_id, body, agent=AGENT):
    return await _call(_app(), "POST", f"{INTERNAL}/{basket_id}/check", body, page(agent))


async def test_checking_every_store_makes_the_basket_ready_with_the_checkouts_own_limits(gates, priced, isolated_db):
    view = (await create()).json()
    one = await check(view["basket_id"], {"version": 1, "store_no": 1, "variants": {"1": "101"}})
    assert one.status_code == 200, one.text
    assert one.json()["phase"] == "choosing", "one store of two checked"
    first = one.json()["checks"]["1"]
    # $16 + 15% tax allowance ($2.40) + one $10 shipping allowance
    assert (first["limit_minor"], first["parts"]) == (2840, {"items_minor": 1600, "tax_allowance_minor": 240,
                                                              "shipping_allowance_minor": 1000})
    assert first["checked_until"] == 1_000 + route.QUOTE_TTL_SECONDS
    two = await check(view["basket_id"], {"version": 2, "store_no": 2, "variants": {"2": "201", "3": "302"}})
    after = two.json()
    assert after["phase"] == "ready" and after["version"] == 3
    # $14 + 2 x $6.50 = $27; tax $4.05; ONE shipping allowance for the store
    assert after["checks"]["2"]["limit_minor"] == 2700 + 405 + 1000
    assert after["terms"]["limits"] == {"1": 2840, "2": 4105} and after["terms"]["total_limit_minor"] == 6945
    assert priced.calls[-1] == ("shop.example", BALM, "302", 2), "each line at its own quantity"
    ready = {"basket_id": view["basket_id"], "version": 3}
    approved = await approve(view["basket_id"], await _confirmed_body(gates, ready, after["terms"]))
    assert approved.status_code == 200 and approved.json()["approval"]["total_limit_minor"] == 6945


async def test_a_refused_line_is_named_and_changes_nothing(priced, isolated_db):
    view = (await create()).json()
    priced.refusals = {"302": "variant_out_of_stock"}
    refused = await check(view["basket_id"], {"version": 1, "store_no": 2, "variants": {"2": "201", "3": "302"}})
    assert (refused.status_code, refused.json()) == (409, {"error": "variant_out_of_stock", "line_no": 3})
    priced.refusals = {"201": "dark"}
    dark = await check(view["basket_id"], {"version": 1, "store_no": 2, "variants": {"2": "201", "3": "301"}})
    assert (dark.status_code, dark.json()) == (409, {"error": "not_available", "line_no": 2})
    unchanged = await ledger.read(basket_id=view["basket_id"], agent_id=AGENT)
    assert unchanged["version"] == 1 and "checks" not in unchanged["data"]


async def test_a_check_needs_the_current_version_a_pending_store_and_every_line(priced, isolated_db):
    view = (await create()).json()
    for body, expected in (
        ({"version": 2, "store_no": 1, "variants": {"1": "101"}}, (409, "basket_stale")),
        ({"version": 1, "store_no": 2, "variants": {"2": "201"}}, (400, "invalid_basket_state")),
        ({"version": 1, "store_no": 2, "variants": {"2": "201", "3": "301", "1": "101"}}, (400, "invalid_basket_state")),
        ({"version": 1, "store_no": 3, "variants": {}}, (400, "invalid_basket_state")),
        ({"version": 1, "store_no": 1, "variants": {"1": 101}}, (400, "invalid_basket_state")),
        ({"version": 1, "store_no": 1}, (400, "invalid_basket_state")),
    ):
        response = await check(view["basket_id"], body)
        assert (response.status_code, response.json()["error"]) == expected, body
    await state(view["basket_id"], {"version": 1, "action": "remove_store", "store_no": 2})
    skipped = await check(view["basket_id"], {"version": 2, "store_no": 2, "variants": {"2": "201", "3": "301"}})
    assert (skipped.status_code, skipped.json()) == (409, {"error": "basket_stale"})
    alone = await check(view["basket_id"], {"version": 2, "store_no": 1, "variants": {"1": "101"}})
    assert alone.json()["phase"] == "ready", "the only store left is checked"
    assert (await check(view["basket_id"], {"version": 3, "store_no": 1, "variants": {"1": "101"}},
                        agent="agent_other")).status_code == 404


async def test_a_lane_closed_since_the_create_answers_not_available(priced, isolated_db, monkeypatch):
    view = (await create()).json()

    async def closed(agent_id, request):
        raise selection_routes._Answer(selection_routes._error(404, "not_available"))

    monkeypatch.setattr(selection_routes, "_agent_context", closed)
    response = await check(view["basket_id"], {"version": 1, "store_no": 1, "variants": {"1": "101"}})
    assert (response.status_code, response.json()) == (404, {"error": "not_available"})
    assert priced.calls == []


async def test_pilot_stop_blocks_basket_pricing_before_a_store_read(gates, priced, isolated_db, monkeypatch):
    view = (await create()).json()
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", f'[["{AGENT}","chance","off",10]]')
    result = await check(view["basket_id"], {"version": 1, "store_no": 1, "variants": {"1": "101"}})
    assert result.status_code == 404 and not priced.calls


async def test_pilot_baskets_refuses_invalid_and_valid_new_bodies_identically(gates, isolated_db, monkeypatch):
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", json.dumps([[AGENT, "custom", "pilot", 30]]))
    for payload in ({}, BODY):
        response = await create(body=payload)
        assert (response.status_code, response.json()) == (404, {"error": "not_available"})


async def test_store_promotions_never_reduce_limits_or_apply_to_other_sellers(priced, isolated_db, monkeypatch):
    from fastapi.responses import JSONResponse
    preview = door._prepare_link_selection
    hint = {"currency": "USD", "status": "conditional", "checkout_verified": False,
            "offers": [{"kind": "free_shipping", "threshold_minor": 3900, "boundary": "inclusive"}]}

    async def prepare(context, req):
        response = await preview(context, req)
        if req.variant_id == "101":
            return JSONResponse({**json.loads(response.body), "promotion": hint})
        return response

    monkeypatch.setattr(door, "_prepare_link_selection", prepare)
    bid = (await create()).json()["basket_id"]
    await check(bid, {"version": 1, "store_no": 1, "variants": {"1": "101"}})
    result = (await check(bid, {"version": 2, "store_no": 2, "variants": {"2": "201", "3": "302"}})).json()
    assert "promotion" not in result["checks"]["1"]["lines"][0]
    assert all("promotion" not in line for line in result["checks"]["2"]["lines"])
    assert result["terms"]["limits"] == {"1": 2840, "2": 4105}


async def test_unapproved_production_agent_gets_go_live_required_on_basket_create_while_replays_survive(
        gates, isolated_db, monkeypatch):
    from routes import agent_go_live

    first = await create()
    assert first.status_code == 201, first.text
    bid = first.json()["basket_id"]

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
    assert replay.status_code == 200 and replay.json()["basket_id"] == bid

    fresh = await create(body={**BODY, "client_reference": "chat-42/unapproved-basket-1"})
    assert fresh.status_code == 409, fresh.text
    assert fresh.json() == {"error": "agent_go_live_required", "go_live_url": "https://developer.pivota.cc/go-live"}

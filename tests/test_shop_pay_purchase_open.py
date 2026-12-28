"""The purchase door opens and reads Shop Pay purchases (ADR-036 S1 PR 4c), on SQLite.

POST /agent/v2/commerce/purchases with `payment_preference.rail` = "shop_pay" opens an `sp_` purchase only when every
router filter passes (its worker's heartbeat read here); it stores no buyer contact, writes the purchase and its key in
one unit, and its parent says the rail's own executor. GET reads it through the unified body: the buyer's steps on the
AgenPaz page (`wallet_sign_in`, `pay_confirm`) carry no URL, the store's escalation page only when it passes the
sender's own host rule. Stubbed as in tests/test_agent_commerce_purchase_create.py: auth, our catalog read, the Tier B
verdict, the click write and the Reap route. No route may reach the network.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
from db.schema_guard import ensure_required_schema_light  # noqa: E402
from db.buyer_vault import hash_agent_user_ref  # noqa: E402
import db.agent_purchase_ledger as purchases  # noqa: E402
import db.shop_pay_rail_ledger as sp_ledger  # noqa: E402
import db.tierb_cart_link_eligibility as tierb_eligibility  # noqa: E402
import routes.agent_commerce_purchases as unified_routes  # noqa: E402
import routes.agent_commerce_reap as reap_routes  # noqa: E402
from middleware.error_handler import ErrorHandlerMiddleware  # noqa: E402
from routes.agent_auth import get_agent_context  # noqa: E402
from routes.agent_user_auth import AgentUserContext, get_agent_user_context  # noqa: E402
from services.payment_orchestration import purchase_consent, purchase_view  # noqa: E402
from services.payment_orchestration import router as rail_router  # noqa: E402
from services.payment_orchestration import shop_pay_purchase_view as sp_view  # noqa: E402

app = FastAPI()
app.add_middleware(ErrorHandlerMiddleware)
app.include_router(unified_routes.router)

_REAL_ASYNC_CLIENT = httpx.AsyncClient
#: The REAL Tier B gate, captured before `stubs` swaps it, for the TIERB_ELIGIBILITY_GATE_RETIRED tests.
_REAL_TIERB_GATE = tierb_eligibility.is_cart_link_eligible

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm")

BASE = "/agent/v2/commerce/purchases"
AGENT = "agent_shop_pay_door"
USER_REF = "user-shop-pay-door"
SHOP = "shoppay-open.example"
VARIANT = "49922977038613"
EMAIL = "buyer@example.test"
ADDRESS = {"firstName": "Test", "lastName": "Buyer", "phone": "+15550100", "addressLine1": "1 Test Street",
           "city": "Testville", "country": "US", "postalCode": "00000"}
FACTS = {"shop_domain": SHOP, "our_price_minor": 2820, "currency": "USD", "market_country": "US",
         "product_name": "Lip Gloss", "product_key": "pk_1", "variant_title": "01 Rose"}

_TABLES = ("agent_purchases", "shop_pay_purchases", "shop_pay_rail_worker_heartbeat", "shop_pay_rail_stops", "reap_agentic_purchase_keys",
           "a2a_rail_purchases", "a2a_rail_worker_heartbeat", "a2a_rail_contact_purge_heartbeat")


@pytest.fixture(autouse=True)
async def _db():
    if not database.is_connected:
        await database.connect()
    for table in _TABLES:
        await database.execute(f"DROP TABLE IF EXISTS {table}")
    await ensure_required_schema_light()
    await sp_ledger.record_worker_heartbeat()  # the rail's worker is ticking, unless a test says not
    yield


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv(rail_router.PAYMENT_ORCHESTRATOR_ENABLED_ENV, "1")
    monkeypatch.setenv(purchases.AGENT_PURCHASE_LEDGER_ENABLED_ENV, "1")
    monkeypatch.setenv(sp_ledger.SHOP_PAY_RAIL_SCHEMA_ENABLED_ENV, "true")
    monkeypatch.setenv(rail_router.SHOP_PAY_RAIL_ENABLED_ENV, "1")
    monkeypatch.setenv(rail_router.SHOP_PAY_RAIL_CREATE_ENABLED_ENV, "1")
    monkeypatch.setenv(rail_router.SHOP_PAY_RAIL_PILOT_AGENT_IDS_ENV, AGENT)
    monkeypatch.delenv(rail_router.SHOP_PAY_RAIL_MARKETS_ENV, raising=False)
    monkeypatch.delenv(rail_router.SHOP_PAY_RAIL_MERCHANTS_ENV, raising=False)
    # The A2A rail is off: a request with no choice goes to Reap, never to this rail.
    monkeypatch.delenv("A2A_RAIL_ENABLED", raising=False)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    class _NetworkForbidden:
        def __init__(self, *a, **k):
            raise AssertionError("the door reached the network")

    monkeypatch.setattr(httpx, "AsyncClient", _NetworkForbidden, raising=True)


class Stubs:
    def __init__(self):
        self.catalog = []
        self.clicks = []
        self.reap = []


@pytest.fixture(autouse=True)
def stubs(monkeypatch):
    s = Stubs()

    async def _catalog(*, merchant_domain, product_key, variant_key, market_country, market_currency=None):
        s.catalog.append((merchant_domain, product_key, variant_key, market_country, market_currency))
        return dict(FACTS), "merch_obs_shop_a", VARIANT, "brand_official"

    async def _click(click):
        s.clicks.append(click)

    async def _eligible(domain, market):
        return True

    async def _reap(request, context, agent_user):
        s.reap.append(json.loads(await request.body()))
        return JSONResponse(status_code=202, content={"handled_by": "reap"})

    monkeypatch.setattr(reap_routes, "_load_cart_link_item", _catalog)
    monkeypatch.setattr(unified_routes, "issue_click", _click)
    monkeypatch.setattr(tierb_eligibility, "is_cart_link_eligible", _eligible)
    monkeypatch.setattr(reap_routes, "start_reap_purchase", _reap)
    return s


class _Caller:
    agent_id = AGENT
    agent_user_ref: Optional[str] = USER_REF
    agent_name = "Shop Pay Door Test"
    allowed_merchants = None
    session_id = "session_shop_pay_door"

    def can_access_merchant(self, merchant_id: str) -> bool:
        return True


CALLER = _Caller()


@pytest.fixture
def client():
    CALLER.agent_id, CALLER.agent_user_ref = AGENT, USER_REF

    async def _agent():
        return CALLER

    def _user():
        ref = CALLER.agent_user_ref
        return AgentUserContext(agent_user_ref=ref) if ref else None

    app.dependency_overrides[get_agent_context] = _agent
    app.dependency_overrides[get_agent_user_context] = _user

    class _Harness:
        async def post(self, url, body):
            async with _REAL_ASYNC_CLIENT(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
                return await http.post(url, json=body)

        async def get(self, url):
            async with _REAL_ASYNC_CLIENT(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
                return await http.get(url)

    try:
        yield _Harness()
    finally:
        app.dependency_overrides.pop(get_agent_context, None)
        app.dependency_overrides.pop(get_agent_user_context, None)


def body(**over) -> Dict[str, Any]:
    b = {
        "item_source": "cart_link", "merchant_domain": SHOP, "product_key": "pk_1", "quantity": 1,
        "buyer": {"email": EMAIL, "shipping_address": dict(ADDRESS), "consent_version": "terms-2026-10"},
        "idempotency_key": "key-sp-1", "expected_unit_price_minor": 2820, "expected_currency": "USD",
        "payment_preference": {"rail": "shop_pay"},
    }
    b.update(over)
    return b


async def _count(table: str) -> int:
    row = await database.fetch_one(f"SELECT COUNT(*) AS n FROM {table}")
    return int(row["n"])


OWNER = hash_agent_user_ref(USER_REF)


async def _open(client) -> str:
    resp = await client.post(BASE, body())
    assert resp.status_code == 202, resp.text
    return resp.json()["purchase_id"]


def _journalled(**cols) -> Dict[str, Any]:
    """The columns a `completing` / `completed` row must hold (the ledger's CHECKs), plus `cols`."""
    now = datetime.now(timezone.utc)
    return {"complete_started_at": now, "store_checkout_id": "gid://shopify/Checkout/9", "pay_confirmed_at": now,
            "pay_checkout_fingerprint": "f" * 64, "pay_total_minor": 3319, "pay_currency": "USD", **cols}


async def _set(purchase_id: str, **cols) -> None:
    sets = ", ".join(f"{k} = :{k}" for k in cols)
    await database.execute(f"UPDATE shop_pay_purchases SET {sets} WHERE id = :id", {**cols, "id": purchase_id})


# ── the open ─────────────────────────────────────────────────────────────────────────────────


async def test_an_explicit_choice_opens_a_shop_pay_purchase_with_our_price_link_and_click_and_no_contact(client, stubs):
    resp = await client.post(BASE, body())
    assert resp.status_code == 202, resp.text
    out = resp.json()
    assert (out["rail"], out["state"], out["rail_state"], out["variant_title"]) == (
        "shop_pay", "routing", "opened", "01 Rose")
    assert out["purchase_id"].startswith("sp_") and stubs.reap == []
    row = await sp_ledger.get_purchase_internal(out["purchase_id"])
    assert (row["agent_id"], row["agent_user_ref_hash"]) == (AGENT, OWNER)
    assert (row["merchant_domain"], row["market"], row["currency"], row["our_price_minor"], row["quantity"]) == (
        SHOP, "US", "USD", 2820, 1)
    assert row["consent_version"] == "terms-2026-10"
    # NO BUYER CONTACT: the rail has no column for it, and no value of the body's is anywhere on the row.
    stored = json.dumps({k: str(v) for k, v in row.items()})
    for value in (EMAIL, "1 Test Street", "+15550100", "Testville"):
        assert value not in stored
    # The link is OURS: the catalog's variant, the click we minted, the buyer's market; priced in the market's currency.
    [click] = stubs.clicks
    assert click.surface == "shop_pay_cart_link" and click.destination_url == row["checkout_url"]
    assert row["checkout_url"].startswith(f"https://{SHOP}/cart/{VARIANT}:1")
    assert click.click_id in row["checkout_url"] and "country=US" in row["checkout_url"]
    assert stubs.catalog == [(SHOP, "pk_1", None, "US", "USD")]
    # The purchase and its key, one unit; its parent says the rail's own executor and why it was chosen.
    assert await _count("reap_agentic_purchase_keys") == 1 and await _count("a2a_rail_purchases") == 0
    parent = await purchases.get_by_rail_id_for_owner("shop_pay", out["purchase_id"], AGENT, OWNER)
    assert (parent["rail"], parent["executor"]) == ("shop_pay", "ucp_complete")
    plan = parent["routing_plan"] if isinstance(parent["routing_plan"], dict) else json.loads(parent["routing_plan"])
    assert (plan["rail"], plan["executor"], plan["basis"], plan["market"]) == (
        "shop_pay", "ucp_complete", "buyer_selected_rail", "US")


async def test_the_buyers_a2a_purchase_of_the_item_that_may_be_paid_refuses_this_rail_too(client, stubs):
    """Another rail is not a way around it (routes/agent_commerce_purchases._refuse_if_in_progress)."""
    import db.a2a_rail_ledger as a2a_ledger

    held = await a2a_ledger.create_purchase(
        agent_id=AGENT, agent_user_ref_hash=OWNER, merchant_domain=SHOP, currency="USD", our_price_minor=2820, quantity=1,
        checkout_url=f"https://{SHOP}/cart/{VARIANT}:1?attributes[pivota_click_id]=clk_aaaaaaaa", product_key="pk_1",
        product_name="Lip Gloss", variant_title="01 Rose", consent_version="terms-2026-10")
    await database.execute("UPDATE a2a_rail_purchases SET state = 'paying' WHERE id = :id", {"id": held["id"]})
    resp = await client.post(BASE, body())
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == {"error": "purchase_in_progress", "purchase_id": held["id"], "rail": "a2a"}
    assert [await _count(t) for t in ("shop_pay_purchases", "reap_agentic_purchase_keys")] == [0, 0]
    await database.execute("UPDATE a2a_rail_purchases SET state = 'completed' WHERE id = :id", {"id": held["id"]})
    assert (await _open(client)).startswith("sp_")


async def test_the_same_key_and_body_replays_the_purchase_and_opens_nothing_more(client, stubs):
    first = await _open(client)
    again = await client.post(BASE, body())
    assert again.status_code == 202 and again.json()["purchase_id"] == first and again.json()["rail"] == "shop_pay"
    assert await _count("shop_pay_purchases") == 1 and len(stubs.clicks) == 1


async def test_a_dark_door_still_replays_the_callers_own_purchase_read_only(client, stubs, monkeypatch):
    first = await _open(client)
    monkeypatch.delenv(rail_router.PAYMENT_ORCHESTRATOR_ENABLED_ENV)
    again = await client.post(BASE, body())
    assert again.status_code == 202 and again.json()["purchase_id"] == first
    assert await _count("shop_pay_purchases") == 1 and len(stubs.clicks) == 1


async def test_a_lost_key_race_to_a_shop_pay_purchase_answers_with_it(client, stubs, monkeypatch):
    winner = await _open(client)
    real_claim = reap_routes._claim_idempotency_key

    async def _other_won(**kw):
        await real_claim(**kw)
        return winner

    monkeypatch.setattr(reap_routes, "_claim_idempotency_key", _other_won)
    resp = await client.post(BASE, body(idempotency_key="key-sp-2"))
    assert resp.status_code == 202 and resp.json()["purchase_id"] == winner
    assert await _count("shop_pay_purchases") == 1  # ours rolled back with its key write


@pytest.mark.parametrize("why", ["no_heartbeat", "stale_heartbeat", "schema_off", "create_dial_off", "not_pilot"])
async def test_every_closed_filter_is_refused_by_name_with_nothing_written(client, stubs, monkeypatch, why):
    if why == "no_heartbeat":
        await database.execute("DELETE FROM shop_pay_rail_worker_heartbeat")
    elif why == "stale_heartbeat":
        await database.execute("UPDATE shop_pay_rail_worker_heartbeat SET ticked_at = :t",
                               {"t": datetime.now(timezone.utc) - timedelta(hours=2)})
    elif why == "schema_off":
        monkeypatch.delenv(sp_ledger.SHOP_PAY_RAIL_SCHEMA_ENABLED_ENV)
    elif why == "create_dial_off":
        monkeypatch.delenv(rail_router.SHOP_PAY_RAIL_CREATE_ENABLED_ENV)
    else:
        monkeypatch.setenv(rail_router.SHOP_PAY_RAIL_PILOT_AGENT_IDS_ENV, "agent_someone_else")
    resp = await client.post(BASE, body())
    assert resp.status_code == 404 and "not_available_on_this_rail" in resp.text
    assert stubs.reap == [] and stubs.catalog == [] and stubs.clicks == []
    assert await _count("shop_pay_purchases") == 0 and await _count("agent_purchases") == 0


async def test_the_heartbeat_is_read_only_for_an_explicit_choice_the_rail_could_take(client, stubs, monkeypatch):
    reads = []
    real = sp_ledger.worker_is_alive

    async def _spy(**kw):
        reads.append(1)
        return await real(**kw)

    monkeypatch.setattr(sp_ledger, "worker_is_alive", _spy)
    no_choice = body()
    no_choice.pop("payment_preference")
    await client.post(BASE, no_choice)
    await client.post(BASE, body(idempotency_key="key-reap", payment_preference={"rail": "reap"}))
    monkeypatch.delenv(rail_router.SHOP_PAY_RAIL_CREATE_ENABLED_ENV)
    await client.post(BASE, body(idempotency_key="key-off"))
    assert reads == []
    # No choice never lands on this rail.
    assert await _count("shop_pay_purchases") == 0 and len(stubs.reap) == 2


async def test_a_heartbeat_read_that_fails_is_not_alive(client, stubs, monkeypatch):
    async def _boom(**kw):
        raise RuntimeError("db down")

    monkeypatch.setattr(sp_ledger, "worker_is_alive", _boom)
    resp = await client.post(BASE, body())
    assert resp.status_code == 404 and await _count("shop_pay_purchases") == 0


async def test_a_changed_price_is_refused_before_any_write(client, stubs):
    resp = await client.post(BASE, body(expected_unit_price_minor=2821))
    assert resp.status_code == 409 and "price_changed" in resp.text
    assert stubs.clicks == [] and await _count("shop_pay_purchases") == 0


# ── TIERB_ELIGIBILITY_GATE_RETIRED: the REAL gate over an EMPTY verdict table ─────────────────


async def _real_tierb_gate_and_no_verdict(monkeypatch, switch):
    monkeypatch.setattr(tierb_eligibility, "is_cart_link_eligible", _REAL_TIERB_GATE)
    await database.execute("DELETE FROM tierb_cart_link_eligibility")
    if switch is None:
        monkeypatch.delenv(tierb_eligibility.RETIRED_ENV, raising=False)
    else:
        monkeypatch.setenv(tierb_eligibility.RETIRED_ENV, switch)


@pytest.mark.parametrize("switch", [None, "0", "true"])
async def test_switch_off_no_tierb_verdict_is_still_merchant_not_eligible(client, stubs, monkeypatch, switch):
    await _real_tierb_gate_and_no_verdict(monkeypatch, switch)
    resp = await client.post(BASE, body())
    assert resp.status_code == 409 and "merchant_not_eligible" in resp.text, resp.text
    assert stubs.clicks == [] and stubs.catalog == [] and await _count("shop_pay_purchases") == 0


async def test_switch_on_no_tierb_verdict_opens_the_shop_pay_purchase(client, stubs, monkeypatch):
    await _real_tierb_gate_and_no_verdict(monkeypatch, "1")
    pid = await _open(client)
    assert pid.startswith("sp_") and len(stubs.clicks) == 1


@pytest.mark.parametrize("why, reason", [("price", "price_changed"), ("disabled", "merchant_disabled"),
                                         ("seller_excluded", "seller_excluded")])
async def test_switch_on_every_other_refusal_still_happens_before_any_write(client, stubs, monkeypatch, why, reason):
    await _real_tierb_gate_and_no_verdict(monkeypatch, "1")
    b = body()
    if why == "price":
        b = body(expected_unit_price_minor=2821)
    elif why == "disabled":
        await database.execute(
            "INSERT INTO reap_agentic_eligibility (merchant_domain, product_key, variant_key, market_country, enabled) "
            "VALUES (:d, '', '', 'US', FALSE)", {"d": SHOP})
    else:
        async def _excluded(**kwargs):
            raise reap_routes.svc.PurchaseRefused("seller_excluded")

        monkeypatch.setattr(reap_routes, "_refuse_if_seller_excluded", _excluded)
    try:
        resp = await client.post(BASE, b)
    finally:
        # This file does not drop the operator's table between tests: the row goes with the test.
        await database.execute("DELETE FROM reap_agentic_eligibility WHERE merchant_domain = :d", {"d": SHOP})
    assert resp.status_code == 409 and reason in resp.text, resp.text
    assert stubs.clicks == [] and await _count("shop_pay_purchases") == 0


@pytest.mark.parametrize("settle_skipped", [False, True])
async def test_gateway_only_enforce_opens_no_shop_pay_purchase_without_the_identity(
        client, stubs, monkeypatch, settle_skipped):
    """AGENT_PURCHASE_GATEWAY_ONLY=enforce (utils/purchase_gateway_channel.py): a request with no gateway identity is
    the 403 and opens nothing on this rail. `settle_skipped` simulates a future path that never settles the deferred
    refusal: the Shop Pay open point still refuses it, before the click, the purchase and the key."""
    from utils import purchase_gateway_channel as channel

    monkeypatch.setenv(channel.AGENT_PURCHASE_GATEWAY_ONLY_ENV, "enforce")
    if settle_skipped:
        monkeypatch.setattr(channel, "settle_deferred", lambda *a, **k: None)
    resp = await client.post(BASE, body())
    detail = resp.json().get("detail")
    assert resp.status_code == 403 and isinstance(detail, dict) and detail.get("error") == "gateway_required", resp.text
    assert stubs.clicks == [] and stubs.reap == []
    assert await _count("shop_pay_purchases") == 0 and await _count("reap_agentic_purchase_keys") == 0


# ── the read ─────────────────────────────────────────────────────────────────────────────────


async def test_the_unified_read_shows_the_rail_and_no_secret_column(client):
    purchase_id = await _open(client)
    await _set(purchase_id, buyer_token_ciphertext="v1:k1:not-a-real-token", store_checkout_id="gid://shopify/Checkout/9")
    got = (await client.get(f"{BASE}/{purchase_id}")).json()
    assert (got["rail"], got["executor"], got["state"], got["rail_state"]) == (
        "shop_pay", "ucp_complete", "routing", "opened")
    text = json.dumps(got)
    for secret in ("not-a-real-token", "Checkout/9", "buyer_token", "store_checkout_id", "pay_checkout_fingerprint",
                   "complete_started_at", "claimed_by"):
        assert secret not in text
    assert "next_action" not in got
    # The parent's id reads it too.
    parent = await purchases.get_by_rail_id_for_owner("shop_pay", purchase_id, AGENT, OWNER)
    assert (await client.get(f"{BASE}/{parent['id']}")).json()["rail_purchase_id"] == purchase_id


@pytest.mark.parametrize("state,kind,unified", [
    ("awaiting_shop_login", "wallet_sign_in", "needs_payment_method"),
    ("awaiting_pay", "pay_confirm", "awaiting_buyer_authorization"),
])
async def test_a_step_on_our_page_is_a_next_action_with_no_url(client, state, kind, unified):
    purchase_id = await _open(client)
    expires = datetime.now(timezone.utc) + timedelta(minutes=20)
    await _set(purchase_id, state=state, buyer_action_kind=kind, buyer_action_expires_at=expires,
               buyer_action_url="https://shop.app/should-never-show")
    got = (await client.get(f"{BASE}/{purchase_id}")).json()
    assert got["state"] == unified and got["next_action"]["kind"] == kind
    assert "url" not in got["next_action"] and "should-never-show" not in json.dumps(got)
    # Past its deadline: no step.
    await _set(purchase_id, buyer_action_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
    assert "next_action" not in (await client.get(f"{BASE}/{purchase_id}")).json()


async def test_a_recorded_pay_tap_is_no_longer_a_step(client):
    purchase_id = await _open(client)
    await _set(purchase_id, state="awaiting_pay", buyer_action_kind="pay_confirm",
               buyer_action_expires_at=datetime.now(timezone.utc) + timedelta(minutes=20),
               pay_confirmed_at=datetime.now(timezone.utc))
    assert "next_action" not in (await client.get(f"{BASE}/{purchase_id}")).json()


@pytest.mark.parametrize("url,shown", [
    (f"https://{SHOP}/checkouts/c/abc/challenge", True),
    (f"https://www.{SHOP}/checkouts/c/abc/challenge", True),
    ("https://shop.app/pay/challenge/abc", True),
    ("https://evil.example/challenge", False),
    (f"http://{SHOP}/challenge", False),
    (f"https://{SHOP}:8443/challenge", False),
    (f"https://user@{SHOP}/challenge", False),
])
async def test_the_stores_escalation_page_is_shown_only_on_its_hosts(client, url, shown):
    purchase_id = await _open(client)
    await _set(purchase_id, **_journalled(state="completing", buyer_action_kind="authenticate", buyer_action_url=url))
    got = (await client.get(f"{BASE}/{purchase_id}")).json()
    assert got["state"] == "placing"
    if shown:
        assert got["next_action"] == {"type": "open_url", "kind": "authenticate", "url": url, "expires_at": None}
    else:
        assert "next_action" not in got and url not in json.dumps(got)


async def test_a_completed_purchase_names_its_order_and_its_vetted_order_page(client):
    purchase_id = await _open(client)
    await _set(purchase_id, **_journalled(
        state="completed", merchant_order_id="gid://shopify/Order/77", merchant_order_status_url=
        "https://evil.example/orders/77", terminal_at=datetime.now(timezone.utc)))
    got = (await client.get(f"{BASE}/{purchase_id}")).json()
    assert got["state"] == "completed" and got["order_reference"] == "gid://shopify/Order/77"
    assert got["totals"]["final_total_minor"] == 3319 and got["poll_after_seconds"] is None
    assert "merchant_order_status_url" not in got["detail"]


async def test_another_buyer_or_agent_reads_nothing(client):
    purchase_id = await _open(client)
    CALLER.agent_user_ref = "user-someone-else"
    assert (await client.get(f"{BASE}/{purchase_id}")).status_code == 404
    CALLER.agent_user_ref, CALLER.agent_id = USER_REF, "agent_other"
    assert (await client.get(f"{BASE}/{purchase_id}")).status_code == 404


async def test_owner_view_answers_only_the_owner_and_its_agent(client):
    """owner_view itself, below the routes: another owner, another agent or both get None, as a missing id does
    (a scope-free read, ledger.get_purchase_internal say, would answer all of them)."""
    purchase_id = await _open(client)
    parent = await database.fetch_one("SELECT id, rail_purchase_id FROM agent_purchases WHERE id = :i OR rail_purchase_id = :i",
                                      {"i": purchase_id})
    parent_id, rail_id = parent["id"], parent["rail_purchase_id"]
    assert rail_id.startswith("sp_")
    mine = await sp_view.owner_view(purchase_id=rail_id, agent_id=AGENT, agent_user_ref_hash=OWNER)
    assert mine is not None and mine["id"] == rail_id
    other_owner = hash_agent_user_ref("user-someone-else")
    for agent_id, owner in ((AGENT, other_owner), ("agent_other", OWNER), ("agent_other", other_owner)):
        assert await sp_view.owner_view(purchase_id=rail_id, agent_id=agent_id, agent_user_ref_hash=owner) is None
    assert await sp_view.owner_view(purchase_id="sp_" + "0" * 24, agent_id=AGENT, agent_user_ref_hash=OWNER) is None


async def test_the_doors_parent_lookup_answers_only_the_owner_and_heals_nothing_for_anyone_else(client):
    """routes/agent_commerce_purchases._parent_for itself, by the rail id: another owner or agent gets None, and a
    missing parent is never healed for them."""
    purchase_id = await _open(client)
    parent = await database.fetch_one("SELECT id, rail_purchase_id FROM agent_purchases WHERE id = :i OR rail_purchase_id = :i",
                                      {"i": purchase_id})
    rail_id = parent["rail_purchase_id"]
    other_owner = hash_agent_user_ref("user-someone-else")
    for agent_id, owner in ((AGENT, other_owner), ("agent_other", OWNER)):
        assert await unified_routes._parent_for(rail_id, agent_id, owner) is None
        assert await unified_routes._parent_for(parent["id"], agent_id, owner) is None
    assert (await unified_routes._parent_for(rail_id, AGENT, OWNER))["id"] == parent["id"]
    await database.execute("DELETE FROM agent_purchases WHERE id = :i", {"i": parent["id"]})
    assert await unified_routes._parent_for(rail_id, AGENT, other_owner) is None
    assert await _count("agent_purchases") == 0, "no parent healed for another owner"
    assert (await unified_routes._parent_for(rail_id, AGENT, OWNER))["rail_purchase_id"] == rail_id


async def test_another_buyer_or_agent_reads_nothing_by_either_id(client):
    """The door's read by the parent's pp_ id and by the rail's sp_ id: the owner check holds on both paths."""
    purchase_id = await _open(client)
    parent = await database.fetch_one("SELECT id, rail_purchase_id FROM agent_purchases WHERE id = :i OR rail_purchase_id = :i",
                                      {"i": purchase_id})
    parent_id, rail_id = parent["id"], parent["rail_purchase_id"]
    assert parent_id.startswith("pp_")
    for read_id in (parent_id, rail_id):
        assert (await client.get(f"{BASE}/{read_id}")).status_code == 200, read_id
        CALLER.agent_user_ref = "user-someone-else"
        try:
            assert (await client.get(f"{BASE}/{read_id}")).status_code == 404, read_id
            CALLER.agent_user_ref, CALLER.agent_id = USER_REF, "agent_other"
            assert (await client.get(f"{BASE}/{read_id}")).status_code == 404, read_id
        finally:
            CALLER.agent_user_ref, CALLER.agent_id = USER_REF, AGENT


async def test_a_missing_parent_is_healed_on_read_and_on_the_list(client):
    purchase_id = await _open(client)
    await database.execute("DELETE FROM agent_purchases")
    got = (await client.get(f"{BASE}/{purchase_id}")).json()
    assert got["rail_purchase_id"] == purchase_id and got["rail"] == "shop_pay"
    await database.execute("DELETE FROM agent_purchases")
    listed = (await client.get(BASE)).json()["purchases"]
    assert [p["rail_purchase_id"] for p in listed] == [purchase_id]
    parent = await purchases.get_by_rail_id_for_owner("shop_pay", purchase_id, AGENT, OWNER)
    plan = parent["routing_plan"] if isinstance(parent["routing_plan"], dict) else json.loads(parent["routing_plan"])
    assert (parent["executor"], plan["executor"], plan["basis"]) == ("ucp_complete", "ucp_complete", "backfill")


async def test_with_the_rails_table_flag_off_nothing_is_read_or_healed(client, monkeypatch):
    purchase_id = await _open(client)
    await database.execute("DELETE FROM agent_purchases")
    monkeypatch.delenv(sp_ledger.SHOP_PAY_RAIL_SCHEMA_ENABLED_ENV)
    assert (await client.get(f"{BASE}/{purchase_id}")).status_code == 404
    assert (await client.get(BASE)).json()["purchases"] == []
    assert await purchases.heal_shop_pay_parents_for_owner(AGENT, OWNER) == 0


# ── pure rules ───────────────────────────────────────────────────────────────────────────────


def test_a_page_only_step_never_carries_a_url_whatever_the_detail_holds():
    parent = {"id": "pp_" + "1" * 24, "rail": "shop_pay", "executor": "ucp_complete",
              "rail_purchase_id": "sp_" + "1" * 24, "created_at": None}
    for rail_state, kind in (("awaiting_shop_login", "wallet_sign_in"), ("awaiting_pay", "pay_confirm")):
        out = purchase_view.unified_body(parent, {
            "state": rail_state, "hosted_url": "https://shop.app/x",
            "page_step": {"kind": kind, "expires_at": "2026-12-11T00:00:00Z"}})
        assert out["next_action"] == {"kind": kind, "expires_at": "2026-12-11T00:00:00Z"}
        # A page step naming another kind than the state's is no step.
        wrong = "pay_confirm" if kind == "wallet_sign_in" else "wallet_sign_in"
        assert "next_action" not in purchase_view.unified_body(parent, {"state": rail_state,
                                                                         "page_step": {"kind": wrong}})


def test_the_rail_asks_for_its_sign_in_consent_only_while_it_waits_for_the_login():
    for rail_state in sp_ledger.PURCHASE_STATES:
        expected = "wallet_sign_in" if rail_state == "awaiting_shop_login" else None
        assert purchase_consent.step_for("shop_pay", rail_state) == expected
    for unified in ("locking", "awaiting_buyer_authorization", "placing"):
        assert purchase_consent.view_step("shop_pay", unified, {}) is None
        assert purchase_consent.consent_block(agent_id=AGENT, rail="shop_pay", rail_purchase_id="sp_" + "1" * 24,
                                              unified=unified, consents=frozenset()) is None
    block = purchase_consent.consent_block(agent_id=AGENT, rail="shop_pay", rail_purchase_id="sp_" + "1" * 24,
                                           unified="needs_payment_method", consents=frozenset())
    assert block["step"] == "wallet_sign_in" and block["satisfied"] is False
    # The other rails are unchanged.
    assert purchase_consent.view_step("a2a", "needs_payment_method", {}) == "card_binding"
    assert purchase_consent.step_for("reap", "awaiting_approval") == "approval"


def test_the_view_is_an_allowlist():
    row = {c: f"v-{c}" for c in ("buyer_token_ciphertext", "buyer_token_expires_at", "store_checkout_id",
                                 "pay_checkout_fingerprint", "pay_instrument_label", "complete_started_at",
                                 "claimed_by", "claimed_at", "agent_user_ref_hash", "checkout_url")}
    row.update(state="awaiting_pay", merchant_domain=SHOP, currency="USD")
    view = sp_view.build_view(row)
    assert not any(str(v).startswith("v-") for v in json.dumps(view, default=str).split('"'))


# ── PURCHASE_DOOR_LIVE_QUOTE_RAILS_ENABLED (default off) ─────────────────────────────────────


def _door_quote_obj(price_minor: int, *, variant_id: str = VARIANT, currency: str = "USD", age_s: int = 5):
    from services import a2a_door_live_proof as door_live

    return door_live.DoorLiveProof(
        variant_id=variant_id, price_minor=price_minor, currency=currency,
        read_at=datetime.now(timezone.utc) - timedelta(seconds=age_s),
    )


async def test_shop_pay_ignores_door_read_when_rails_quote_switch_is_off(client, stubs, monkeypatch):
    from services import a2a_door_live_proof as door_live

    monkeypatch.setenv(door_live.A2A_DOOR_LIVE_PROOF_ENABLED_ENV, "1")
    monkeypatch.setenv(door_live.A2A_DOOR_LIVE_QUOTE_ENABLED_ENV, "1")
    monkeypatch.delenv(door_live.PURCHASE_DOOR_LIVE_QUOTE_RAILS_ENABLED_ENV, raising=False)

    async def _never_gateway(*a, **k):  # pragma: no cover
        raise AssertionError("from_gateway must not run while rails quote switch is off")

    async def _resolve(*, merchant_domain, product_key, variant_id, market_country):
        return None

    monkeypatch.setattr(door_live, "from_gateway", _never_gateway)
    monkeypatch.setattr(reap_routes, "_resolve_selected_variant_key", _resolve)
    resp = await client.post(
        BASE, body(variant_id=VARIANT, door_read={"source": "ucp_lookup_catalog"}, expected_unit_price_minor=2999))
    assert resp.status_code == 409 and "price_changed" in resp.text, resp.text
    assert stubs.clicks == [] and await _count("shop_pay_purchases") == 0


@pytest.mark.parametrize("minor", [2500, 2999])
async def test_shop_pay_uses_verified_door_quote_when_rails_quote_switch_is_on(client, stubs, monkeypatch, minor):
    from services import a2a_door_live_proof as door_live

    monkeypatch.setenv(door_live.A2A_DOOR_LIVE_PROOF_ENABLED_ENV, "1")
    monkeypatch.setenv(door_live.A2A_DOOR_LIVE_QUOTE_ENABLED_ENV, "1")
    monkeypatch.setenv(door_live.PURCHASE_DOOR_LIVE_QUOTE_RAILS_ENABLED_ENV, "1")
    quote = _door_quote_obj(minor)
    seen = []

    async def _gateway_yes(headers, *, state=None):
        return True

    async def _resolve(*, merchant_domain, product_key, variant_id, market_country):
        return None

    async def _catalog(*, merchant_domain, product_key, variant_key, market_country, market_currency=None,
                       door_read=None):
        seen.append(door_read)
        return {**FACTS, "door_quote": quote, "live_priced": True}, "merch_obs_shop_a", VARIANT, "brand_official"

    monkeypatch.setattr(door_live, "from_gateway", _gateway_yes)
    monkeypatch.setattr(reap_routes, "_resolve_selected_variant_key", _resolve)
    monkeypatch.setattr(reap_routes, "_load_cart_link_item", _catalog)
    read = {"source": "ucp_lookup_catalog"}
    resp = await client.post(BASE, body(variant_id=VARIANT, door_read=read, expected_unit_price_minor=minor))
    assert resp.status_code == 202, resp.text
    assert seen == [read]
    purchase_id = resp.json()["purchase_id"]
    row = await sp_ledger.get_purchase_internal(purchase_id)
    assert row["our_price_minor"] == minor and row["currency"] == "USD"
    [click] = stubs.clicks
    assert click.context["price_source"] == "door_live"
    assert click.context["catalog_unit_minor"] == 2820
    assert click.context["quoted_unit_minor"] == minor
    assert click.context["quoted_at"] == quote.read_at.isoformat()


@pytest.mark.parametrize("case,expected,quote_kw,want", [
    ("unauth", 2999, {}, "price_changed"),
    ("mismatch", 2820, {"price_minor": 2999}, "price_changed"),
    ("expired", 2999, {"price_minor": 2999, "age_s": 65}, "row_price_stale"),
    ("wrong-variant", 2999, {"price_minor": 2999, "variant_id": "49922977038699"}, "row_variant_unverified"),
    ("wrong-currency", 2999, {"price_minor": 2999, "currency": "CAD"}, "row_variant_unverified"),
    ("over-cap", 2999, {"price_minor": 2999}, "amount_over_limit"),
])
async def test_shop_pay_door_quote_guards_fail_closed(client, stubs, monkeypatch, case, expected, quote_kw, want):
    from services import a2a_door_live_proof as door_live

    monkeypatch.setenv(door_live.A2A_DOOR_LIVE_PROOF_ENABLED_ENV, "1")
    monkeypatch.setenv(door_live.A2A_DOOR_LIVE_QUOTE_ENABLED_ENV, "1")
    monkeypatch.setenv(door_live.PURCHASE_DOOR_LIVE_QUOTE_RAILS_ENABLED_ENV, "1")
    if case == "over-cap":
        monkeypatch.setattr(rail_router, "amount_ok", lambda total, cur: total < 2999)

    async def _gateway(headers, *, state=None):
        return case != "unauth"

    async def _resolve(*, merchant_domain, product_key, variant_id, market_country):
        return None

    async def _catalog(*, merchant_domain, product_key, variant_key, market_country, market_currency=None,
                       door_read=None):
        extra = {"door_quote": _door_quote_obj(**quote_kw), "live_priced": True} if door_read is not None else {}
        return {**FACTS, **extra}, "merch_obs_shop_a", VARIANT, "brand_official"

    monkeypatch.setattr(door_live, "from_gateway", _gateway)
    monkeypatch.setattr(reap_routes, "_resolve_selected_variant_key", _resolve)
    monkeypatch.setattr(reap_routes, "_load_cart_link_item", _catalog)
    resp = await client.post(
        BASE, body(variant_id=VARIANT, door_read={"source": "ucp_lookup_catalog"}, expected_unit_price_minor=expected))
    assert resp.status_code == 409 and want in resp.text, resp.text
    assert stubs.clicks == [] and await _count("shop_pay_purchases") == 0

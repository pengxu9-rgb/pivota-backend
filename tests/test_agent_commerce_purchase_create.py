"""POST /agent/v2/commerce/purchases (routes/agent_commerce_purchases.create_purchase) and the rail router
(services/payment_orchestration/router.py), on SQLite, over the REAL router (in a minimal app) and the REAL ledgers.

Stubbed: the two auth dependencies, OUR catalog read for a cart link (`_load_cart_link_item`: the Reap
cart-link lane's tests own it), the Tier B verdict, the click write, and the Reap route (a request handed
to Reap is recorded, not run: the Reap route's tests own what it does). No route may reach the network.

Pinned: the dial; the key is looked up BEFORE the router (a retry replays the original on its rail); an
explicit rail the router cannot honour is a 404 and is never sent to the other rail; the A2A create makes
every check before any write and writes the purchase and its key in one unit; nothing is the caller's
(price, link, click); the parent records why the rail was chosen.
"""

from __future__ import annotations

import inspect
import json
import os
import sys
from typing import Any, Dict, Optional

import httpx
import pytest
from fastapi.responses import JSONResponse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
from db.schema_guard import ensure_required_schema_light  # noqa: E402
from db.buyer_vault import hash_agent_user_ref  # noqa: E402
import db.a2a_rail_ledger as a2a_ledger  # noqa: E402
import db.agent_purchase_ledger as purchases  # noqa: E402
import db.reap_agentic_ledger as reap_ledger  # noqa: E402
import db.tierb_cart_link_eligibility as tierb_eligibility  # noqa: E402
import routes.agent_commerce_purchases as unified_routes  # noqa: E402
import routes.agent_commerce_reap as reap_routes  # noqa: E402
from services.payment_orchestration import router as rail_router  # noqa: E402
from routes.agent_auth import get_agent_context  # noqa: E402
from routes.agent_user_auth import AgentUserContext, get_agent_user_context  # noqa: E402

# A MINIMAL app (the router under test and the app's error middleware), never `main`: the Postgres gate
# shares one process and one database, and main's model registrations poison every gate file after it
# (see tests/test_agent_commerce_reap_routes_postgres.py).
from fastapi import FastAPI  # noqa: E402
from middleware.error_handler import ErrorHandlerMiddleware  # noqa: E402

app = FastAPI()
app.add_middleware(ErrorHandlerMiddleware)
app.include_router(unified_routes.router)
app.include_router(reap_routes.router)  # the REAL Reap door, for the shared-key cases

_REAL_ASYNC_CLIENT = httpx.AsyncClient
#: The REAL Reap create, captured before the autouse `stubs` fixture swaps the door's hand-off for a
#: recorder; the tests of a hand-off that must actually replay put it back.
_REAL_START_REAP = reap_routes.start_reap_purchase
#: The REAL Tier B gate, captured before `stubs` swaps it, for the TIERB_ELIGIBILITY_GATE_RETIRED tests.
_REAL_TIERB_GATE = tierb_eligibility.is_cart_link_eligible

# The SQLite arm; tests/test_agent_commerce_purchase_create_postgres.py runs these same tests on Postgres.
pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")

BASE = "/agent/v2/commerce/purchases"
AGENT = "agent_create_route"
USER_REF = "user-ada"
SHOP = "example.myshopify.com"
VARIANT = "49922977038613"
EMAIL = "ada@example.test"
ADDRESS = {"firstName": "Ada", "lastName": "Lovelace", "phone": "+15550100", "addressLine1": "900 Brannan St",
           "city": "San Francisco", "country": "US", "postalCode": "94103"}
FACTS = {"shop_domain": SHOP, "our_price_minor": 2820, "currency": "USD", "market_country": "US",
         "product_name": "Lip Gloss", "product_key": "pk_1", "variant_title": "01 Rose"}


_TABLES = ("agent_purchases", "a2a_rail_purchases", "a2a_rail_buyer_refs", "reap_agentic_purchase_keys",
           "reap_agentic_purchases", "reap_agentic_eligibility", "reap_agentic_buyer_refs",
           "a2a_rail_worker_heartbeat", "a2a_rail_contact_purge_heartbeat")


@pytest.fixture(autouse=True)
async def _db():
    if not database.is_connected:
        await database.connect()
    if not IS_POSTGRES:
        for table in _TABLES:
            await database.execute(f"DROP TABLE IF EXISTS {table}")
        await ensure_required_schema_light()
        await a2a_ledger.record_worker_heartbeat()  # an armed worker is ticking, unless a test says not
        await a2a_ledger.record_contact_purge_heartbeat()  # and the contact purge is running
        yield
        return
    # On Postgres these tables are shared with other files (one gate database): emptied, never dropped.
    await ensure_required_schema_light()
    for table in _TABLES:
        await database.execute(f"DELETE FROM {table}")
    await a2a_ledger.record_worker_heartbeat()
    await a2a_ledger.record_contact_purge_heartbeat()
    # asyncpg's pool belongs to this test's event loop: give it back at the end of every test.
    try:
        yield
    finally:
        await database.disconnect()


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv(rail_router.PAYMENT_ORCHESTRATOR_ENABLED_ENV, "1")
    monkeypatch.setenv(purchases.AGENT_PURCHASE_LEDGER_ENABLED_ENV, "1")
    monkeypatch.setenv("A2A_RAIL_ENABLED", "1")
    monkeypatch.setenv(rail_router.A2A_RAIL_CREATE_ENABLED_ENV, "1")
    monkeypatch.setenv(rail_router.A2A_RAIL_PILOT_AGENT_IDS_ENV, f"{AGENT},agent_other")
    monkeypatch.setenv(rail_router.A2A_RAIL_MERCHANTS_ENV, f"{SHOP}:US, other.example:SG")
    monkeypatch.setenv(rail_router.A2A_RAIL_MAX_TOTAL_MINOR_ENV, "USD:10000, SGD:13500")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    class _NetworkForbidden:
        def __init__(self, *a, **k):
            raise AssertionError("the create route reached the network")

    monkeypatch.setattr(httpx, "AsyncClient", _NetworkForbidden, raising=True)


class Stubs:
    def __init__(self):
        self.catalog = []
        self.catalog_currency = []  # the `market_currency` the A2A route priced the cart link in
        self.clicks = []
        self.reap = []
        self.reap_routing = []  # what the route left on request.state for the Reap route, per hand-over
        self.tierb = True
        self.facts = dict(FACTS)


@pytest.fixture(autouse=True)
def stubs(monkeypatch):
    s = Stubs()

    async def _catalog(*, merchant_domain, product_key, variant_key, market_country, market_currency=None):
        s.catalog.append((merchant_domain, product_key, variant_key, market_country))
        s.catalog_currency.append(market_currency)
        return dict(s.facts), "merch_obs_shop_a", VARIANT, "brand_official"

    async def _click(click):
        s.clicks.append(click)

    async def _eligible(domain, market):
        return s.tierb

    async def _reap(request, context, agent_user):
        s.reap.append(json.loads(await request.body()))
        s.reap_routing.append(getattr(request.state, "purchase_routing", None))
        return JSONResponse(status_code=202, content={"handled_by": "reap"})

    monkeypatch.setattr(reap_routes, "_load_cart_link_item", _catalog)
    monkeypatch.setattr(unified_routes, "issue_click", _click)
    monkeypatch.setattr(tierb_eligibility, "is_cart_link_eligible", _eligible)
    monkeypatch.setattr(reap_routes, "start_reap_purchase", _reap)
    return s


class _Caller:
    agent_id = AGENT
    agent_user_ref: Optional[str] = USER_REF
    agent_name = "Create Route Test"
    allowed_merchants = None
    session_id = "session_create_route"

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
        async def post(self, url, body, headers=None):
            transport = httpx.ASGITransport(app=app)
            async with _REAL_ASYNC_CLIENT(transport=transport, base_url="http://test") as http:
                return await http.post(url, json=body, headers=headers)

        async def get(self, url):
            transport = httpx.ASGITransport(app=app)
            async with _REAL_ASYNC_CLIENT(transport=transport, base_url="http://test") as http:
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
        "idempotency_key": "key-1", "expected_unit_price_minor": 2820, "expected_currency": "USD",
    }
    b.update(over)
    return b


async def _count(table: str) -> int:
    row = await database.fetch_one(f"SELECT COUNT(*) AS n FROM {table}")
    return int(row["n"])


_WRITTEN_TABLES = ("a2a_rail_purchases", "a2a_rail_buyer_refs", "reap_agentic_purchase_keys", "agent_purchases")


async def _written_counts() -> Dict[str, int]:
    return {table: await _count(table) for table in _WRITTEN_TABLES}


async def _nothing_written(since: Optional[Dict[str, int]] = None):
    """No row in any written table, or (with `since`, from `_written_counts()`) none added since then."""
    expected = since if since is not None else {table: 0 for table in _WRITTEN_TABLES}
    assert await _written_counts() == expected


# ── the door ─────────────────────────────────────────────────────────────────────────────────


async def test_dark_until_the_orchestrator_dial_is_on(client, stubs, monkeypatch):
    monkeypatch.delenv(rail_router.PAYMENT_ORCHESTRATOR_ENABLED_ENV)
    resp = await client.post(BASE, body())
    assert resp.status_code == 404 and "not_available" in resp.text
    assert stubs.reap == [] and stubs.catalog == []
    await _nothing_written()


async def test_a_buyer_is_required(client, stubs):
    CALLER.agent_user_ref = None
    resp = await client.post(BASE, body())
    assert resp.status_code == 401
    await _nothing_written()


async def test_consent_is_required_before_any_read_or_write(client, stubs):
    b = body()
    b["buyer"].pop("consent_version")
    resp = await client.post(BASE, b)
    assert resp.status_code == 400 and "consent_required" in resp.text
    assert stubs.catalog == [] and stubs.reap == []
    await _nothing_written()


# ── the A2A create ───────────────────────────────────────────────────────────────────────────


async def test_an_agent_approved_only_in_the_purchase_access_table_opens_a2a_and_a_suspension_closes_it(
        client, stubs, monkeypatch):
    """Migration 333 through the real door: the env pilot list names another agent; the job's automatic approval in
    the table (all five checks passing) admits the caller once AGENT_PURCHASE_ACCESS_READ_ENABLED is on, its starter
    caps refuse a create past its day with 429, and a suspension refuses it again at the next refresh while the
    purchase it already opened stays as it was. The env list stays the override throughout."""
    from db import agent_purchase_access as access
    from services.payment_orchestration import purchase_access
    from tests.agent_purchase_access_fixtures import reset_333

    await reset_333()
    purchase_access.reset_for_tests()
    monkeypatch.setenv(rail_router.A2A_RAIL_PILOT_AGENT_IDS_ENV, "agent_other")
    assert await access.record_checks(AGENT, access.PRODUCTION, [
        access.CheckResult(n, "ok") for n in access.CHECKS[access.PRODUCTION]]) == access.APPROVED
    monkeypatch.setenv("AGENT_STARTER_CAPS_ORDERS_PER_DAY", "1")
    monkeypatch.setenv("AGENT_STARTER_CAPS_ENABLED", "true")
    try:
        resp = await client.post(BASE, body(payment_preference={"rail": "a2a"}))
        assert resp.status_code == 404 and "not_available_on_this_rail" in resp.text, "the read switch is off"
        monkeypatch.setenv(purchase_access.READ_ENABLED_ENV, "true")
        resp = await client.post(BASE, body(payment_preference={"rail": "a2a"}, idempotency_key="key-table-1"))
        assert resp.status_code == 202, resp.text
        opened = resp.json()
        assert opened["rail"] == "a2a"
        resp = await client.post(BASE, body(payment_preference={"rail": "a2a"}, idempotency_key="key-table-1"))
        assert resp.status_code in (200, 202) and resp.json()["purchase_id"] == opened["purchase_id"], (
            "a replay is never capped")
        resp = await client.post(BASE, body(payment_preference={"rail": "a2a"}, idempotency_key="key-table-cap"))
        assert resp.status_code == 429 and resp.json()["detail"] == {"error": "agent_daily_limit_reached"}, resp.text
        from tests.market_not_supported_wire import DAILY_LIMIT_WIRE_OUT_ENV, record_wire

        record_wire("create_429_agent_daily_limit_reached", resp, env=DAILY_LIMIT_WIRE_OUT_ENV)  # the gateway's copy
        await access.suspend(AGENT, by="ops@pivota.test")
        purchase_access.reset_for_tests()  # the next refresh, without waiting 30 s
        resp = await client.post(BASE, body(payment_preference={"rail": "a2a"}, idempotency_key="key-table-2"))
        assert resp.status_code == 404 and "not_available_on_this_rail" in resp.text
        row = await a2a_ledger.get_purchase_internal(opened["purchase_id"])
        assert row["state"] == "opened", "a suspension never touches a purchase already open"
        monkeypatch.setenv(rail_router.A2A_RAIL_PILOT_AGENT_IDS_ENV, AGENT)  # the env list overrides the table
        resp = await client.post(BASE, body(payment_preference={"rail": "a2a"}, idempotency_key="key-table-3"))
        assert resp.status_code == 202, resp.text
    finally:
        purchase_access.reset_for_tests()


async def test_an_eligible_request_opens_an_a2a_purchase_with_our_price_link_and_click(client, stubs):
    resp = await client.post(BASE, body())
    assert resp.status_code == 202, resp.text
    out = resp.json()
    assert (out["rail"], out["state"], out["rail_state"], out["variant_title"]) == (
        "a2a", "routing", "opened", "01 Rose")
    assert out["purchase_id"].startswith("ap_") and stubs.reap == []
    row = await a2a_ledger.get_purchase_internal(out["purchase_id"])
    assert (row["agent_id"], row["agent_user_ref_hash"]) == (AGENT, hash_agent_user_ref(USER_REF))
    assert (row["merchant_domain"], row["our_price_minor"], row["currency"], row["quantity"]) == (SHOP, 2820, "USD", 1)
    assert (row["buyer_email"], row["shipping_address"]["addressLine1"]) == (EMAIL, "900 Brannan St")
    assert row["consent_version"] == "terms-2026-10" and row["consented_at"] is not None
    # The link is OURS: the verified variant, the click we minted, the buyer's market.
    [click] = stubs.clicks
    assert click.surface == "a2a_cart_link" and click.agent_id == AGENT and click.destination_url == row["checkout_url"]
    assert row["checkout_url"].startswith(f"https://{SHOP}/cart/{VARIANT}:1")
    assert click.click_id in row["checkout_url"] and "country=US" in row["checkout_url"]
    # The key is in the one table both rails share; the parent says why this rail.
    key = await database.fetch_one("SELECT purchase_id FROM reap_agentic_purchase_keys WHERE idempotency_key = 'key-1'")
    assert key["purchase_id"] == out["purchase_id"]
    parent = await database.fetch_one("SELECT rail, routing_plan FROM agent_purchases")
    plan = json.loads(parent["routing_plan"]) if isinstance(parent["routing_plan"], str) else parent["routing_plan"]
    assert parent["rail"] == "a2a"
    assert plan == {"rail": "a2a", "executor": "rail_managed", "basis": "orchestrator_selected_rail",
                    "dropped": {"reap": "a2a_preferred"}, "policy": rail_router.POLICY_VERSION, "market": "US"}


async def test_the_created_purchase_reads_back_through_the_unified_get(client):
    pid = (await client.post(BASE, body())).json()["purchase_id"]
    got = await client.get(f"{BASE}/{pid}")
    assert got.status_code == 200, got.text
    assert (got.json()["rail"], got.json()["state"], got.json()["rail_purchase_id"]) == ("a2a", "routing", pid)


async def test_a_retry_with_the_same_key_replays_the_same_purchase_and_writes_nothing(client, stubs):
    first = (await client.post(BASE, body())).json()
    again = await client.post(BASE, body())
    assert again.status_code == 202 and again.json()["purchase_id"] == first["purchase_id"]
    assert await _count("a2a_rail_purchases") == 1 and len(stubs.clicks) == 1 and len(stubs.catalog) == 1


async def test_a_retry_replays_on_its_original_rail_even_when_the_router_would_now_say_otherwise(client, stubs, monkeypatch):
    first = (await client.post(BASE, body())).json()
    monkeypatch.delenv(rail_router.A2A_RAIL_MERCHANTS_ENV)  # the merchant is no longer routable to a2a
    again = await client.post(BASE, body())
    assert again.json()["purchase_id"] == first["purchase_id"] and stubs.reap == []


async def test_the_same_key_for_a_different_body_is_a_conflict_that_names_the_keys_purchase(client):
    pid = (await client.post(BASE, body())).json()["purchase_id"]
    resp = await client.post(BASE, body(quantity=2))
    assert resp.status_code == 409 and "idempotency_conflict" in resp.text
    detail = resp.json().get("detail") or resp.json()
    assert (detail["purchase_id"], detail["rail"]) == (pid, "a2a")
    assert await _count("a2a_rail_purchases") == 1


async def _stored_request_hash() -> str:
    return await database.fetch_val("SELECT request_hash FROM reap_agentic_purchase_keys WHERE idempotency_key = 'key-1'")


async def test_the_a2a_key_stores_only_a_keyed_fingerprint_of_the_body(client):
    """services/purchase_request_fingerprint: the A2A door writes the shared key table through the Reap
    route's one writer, so its row is `h2:` keyed, never the unsalted digest of the buyer's contact."""
    from services.purchase_request_fingerprint import KEYED_RE, LEGACY_RE

    pid = (await client.post(BASE, body())).json()["purchase_id"]
    assert pid.startswith("ap_")
    stored = await _stored_request_hash()
    assert KEYED_RE.fullmatch(stored) and not LEGACY_RE.fullmatch(stored), stored
    assert stored == str(_body_hash(body())) and stored != _body_hash(body()).legacy_sha256
    again = await client.post(BASE, body())
    assert again.status_code == 202 and again.json()["purchase_id"] == pid
    changed = body()
    changed["buyer"]["email"] = "grace@example.test"
    assert (await client.post(BASE, changed)).status_code == 409
    assert await _stored_request_hash() == stored


async def test_an_a2a_key_written_before_the_keyed_fingerprint_still_replays_and_conflicts(client):
    pid = (await client.post(BASE, body())).json()["purchase_id"]
    legacy = _body_hash(body()).legacy_sha256
    await database.execute("UPDATE reap_agentic_purchase_keys SET request_hash = :h WHERE idempotency_key = 'key-1'",
                           {"h": legacy})
    again = await client.post(BASE, body())
    assert again.status_code == 202 and again.json()["purchase_id"] == pid, again.text
    resp = await client.post(BASE, body(quantity=2))
    assert resp.status_code == 409 and "idempotency_conflict" in resp.text
    assert await _stored_request_hash() == legacy and await _count("a2a_rail_purchases") == 1


async def test_without_the_fingerprint_key_a_new_a2a_attempt_is_a_503_and_writes_nothing(client, stubs, monkeypatch):
    from services.purchase_request_fingerprint import KEY_ENV, REFUSAL

    monkeypatch.delenv(KEY_ENV, raising=False)
    resp = await client.post(BASE, body())
    assert resp.status_code == 503 and REFUSAL in resp.text, resp.text
    await _nothing_written()
    assert stubs.clicks == [] and stubs.catalog == [] and stubs.reap == []


async def test_a_conflict_never_names_another_owners_purchase_or_a_marker(client, stubs):
    # Another end user's key with the same name: not this caller's row, so no conflict and no id at all.
    await client.post(BASE, body())
    CALLER.agent_user_ref = "user-grace"
    other = await client.post(BASE, body(quantity=2))
    assert other.status_code == 202 and other.json()["purchase_id"] not in ("", None)
    # A refusal tombstone under this key: a conflict, with no id.
    CALLER.agent_user_ref = USER_REF
    await database.execute(
        "UPDATE reap_agentic_purchase_keys SET purchase_id = 'refused:merchant_not_eligible' "
        "WHERE agent_user_ref_hash = :h", {"h": hash_agent_user_ref(USER_REF)})
    resp = await client.post(BASE, body(quantity=3))
    assert resp.status_code == 409 and "idempotency_conflict" in resp.text
    assert "purchase_id" not in resp.text


async def test_a_selected_variant_id_opens_on_the_catalogs_own_sku_and_is_fingerprinted_as_sent(client, stubs, monkeypatch):
    resolved = []

    async def _resolve(*, merchant_domain, product_key, variant_id, market_country):
        resolved.append((merchant_domain, product_key, variant_id, market_country))
        return f"{product_key}::sku_catalogs_own"

    monkeypatch.setattr(reap_routes, "_resolve_selected_variant_key", _resolve)
    resp = await client.post(BASE, body(variant_id=VARIANT))
    assert resp.status_code == 202 and resp.json()["rail"] == "a2a", resp.text
    assert resolved == [(SHOP, "pk_1", VARIANT, "US")]
    assert [c[2] for c in stubs.catalog] == ["pk_1::sku_catalogs_own"]  # loaded by the RESOLVED key
    again = await client.post(BASE, body(variant_id=VARIANT))
    assert again.json()["purchase_id"] == resp.json()["purchase_id"] and len(resolved) == 1  # a replay resolves nothing
    # The fingerprint is what was sent: the same key with the resolved sku SPELLED out is another body.
    spelled = await client.post(BASE, body(variant_key="pk_1::sku_catalogs_own"))
    assert spelled.status_code == 409 and "idempotency_conflict" in spelled.text
    # Another variant at the SAME shown price under the same key: another body, never a replay of this one.
    other = await client.post(BASE, body(variant_id="49922977038699"))
    assert other.status_code == 409 and "idempotency_conflict" in other.text
    assert await _count("a2a_rail_purchases") == 1


async def test_a_variant_id_beside_a_variant_key_is_refused_before_any_read(client, stubs):
    resp = await client.post(BASE, body(variant_id=VARIANT, variant_key="pk_1::sku_x"))
    assert resp.status_code == 400 and "invalid_request" in resp.text
    assert stubs.catalog == [] and await _count("a2a_rail_purchases") == 0


async def test_a_create_naming_the_canonical_placeholder_is_refused_before_the_catalog_read(client, stubs):
    # The placeholder names no variant, so nothing would hold the purchase to the one the caller saw.
    resp = await client.post(BASE, body(variant_key="pk_1::canonical"))
    assert resp.status_code == 409 and "row_variant_unverified" in resp.text, resp.text
    assert stubs.catalog == [] and await _count("a2a_rail_purchases") == 0


async def test_a_key_that_opened_a_reap_purchase_is_replayed_by_the_reap_route(client, stubs):
    req = unified_routes.CreatePurchaseRequest.model_validate(body())
    request_hash = reap_routes._request_hash(
        merchant_domain=SHOP, product_key="pk_1", variant_key=None, quantity=1, email=EMAIL,
        shipping_address=reap_routes._buyer_address_for_client(req.buyer), return_url=reap_routes._default_return_url(),
        item_source="cart_link", expected_unit_price_minor=2820, expected_currency="USD")
    await database.execute(
        "INSERT INTO reap_agentic_purchase_keys (agent_id, agent_user_ref_hash, idempotency_key, purchase_id, request_hash) "
        "VALUES (:a, :h, 'key-1', 'rp_0123456789abcdef01234567', :r)",
        {"a": AGENT, "h": hash_agent_user_ref(USER_REF), "r": request_hash})
    resp = await client.post(BASE, body())
    assert resp.json() == {"handled_by": "reap"} and len(stubs.reap) == 1
    assert stubs.catalog == [] and await _count("a2a_rail_purchases") == 0
    # A replay is not a routing decision: nothing is handed over for the parent row.
    assert stubs.reap_routing == [None]


@pytest.mark.parametrize("setup,status,reason", [
    ("price", 409, "price_changed"),
    ("tierb", 409, "merchant_not_eligible"),
    ("over_cap", 409, "amount_over_limit"),
    ("disabled", 409, "merchant_disabled"),
])
async def test_every_refusal_happens_before_any_write(client, stubs, monkeypatch, setup, status, reason):
    b = body()
    if setup == "price":
        stubs.facts["our_price_minor"] = 2990
    elif setup == "tierb":
        stubs.tierb = False
    elif setup == "over_cap":
        b = body(quantity=4)  # 4 x 2820 > 10000
    elif setup == "disabled":
        await database.execute(
            "INSERT INTO reap_agentic_eligibility (merchant_domain, product_key, variant_key, market_country, enabled) "
            "VALUES (:d, '', '', 'US', FALSE)", {"d": SHOP})
    resp = await client.post(BASE, b)
    assert resp.status_code == status and reason in resp.text, resp.text
    assert stubs.clicks == [] and stubs.reap == []
    await _nothing_written()


# ── TIERB_ELIGIBILITY_GATE_RETIRED: the REAL gate over an EMPTY verdict table ─────────────────


async def _real_tierb_gate_and_no_verdict(monkeypatch, switch):
    monkeypatch.setattr(tierb_eligibility, "is_cart_link_eligible", _REAL_TIERB_GATE)
    await database.execute("DELETE FROM tierb_cart_link_eligibility")
    if switch is None:
        monkeypatch.delenv(tierb_eligibility.RETIRED_ENV, raising=False)
    else:
        monkeypatch.setenv(tierb_eligibility.RETIRED_ENV, switch)


@pytest.mark.parametrize("switch", [None, "", "0", "true", "on", " 1"])
async def test_switch_off_no_tierb_verdict_is_still_merchant_not_eligible(client, stubs, monkeypatch, switch):
    await _real_tierb_gate_and_no_verdict(monkeypatch, switch)
    resp = await client.post(BASE, body())
    assert resp.status_code == 409 and "merchant_not_eligible" in resp.text, resp.text
    assert stubs.clicks == [] and stubs.reap == [] and stubs.catalog == []
    await _nothing_written()


async def test_switch_on_no_tierb_verdict_opens_the_a2a_purchase(client, stubs, monkeypatch):
    await _real_tierb_gate_and_no_verdict(monkeypatch, "1")
    resp = await client.post(BASE, body())
    assert resp.status_code == 202, resp.text
    assert resp.json()["rail"] == "a2a" and len(stubs.clicks) == 1 and stubs.reap == []


@pytest.mark.parametrize("setup,status,reason", [
    ("price", 409, "price_changed"),
    ("over_cap", 409, "amount_over_limit"),
    ("disabled", 409, "merchant_disabled"),
    ("seller_excluded", 409, "seller_excluded"),
])
async def test_switch_on_every_other_refusal_still_happens_before_any_write(
        client, stubs, monkeypatch, setup, status, reason):
    await _real_tierb_gate_and_no_verdict(monkeypatch, "1")
    b = body()
    if setup == "price":
        stubs.facts["our_price_minor"] = 2990
    elif setup == "over_cap":
        b = body(quantity=4)  # 4 x 2820 > 10000
    elif setup == "disabled":
        await database.execute(
            "INSERT INTO reap_agentic_eligibility (merchant_domain, product_key, variant_key, market_country, enabled) "
            "VALUES (:d, '', '', 'US', FALSE)", {"d": SHOP})
    elif setup == "seller_excluded":
        async def _excluded(**kwargs):
            raise reap_routes.svc.PurchaseRefused("seller_excluded")

        monkeypatch.setattr(reap_routes, "_refuse_if_seller_excluded", _excluded)
    resp = await client.post(BASE, b)
    assert resp.status_code == status and reason in resp.text, resp.text
    assert stubs.clicks == [] and stubs.reap == []
    await _nothing_written()


@pytest.mark.parametrize("switch, refused", [(None, "merchant_not_eligible"), ("1", None)])
async def test_the_fenced_link_store_check_passes_only_the_tierb_check_when_retired(monkeypatch, switch, refused):
    """`_eligible_link_store` (the non-dynamic fenced link path): the switch passes the verdict, and an
    operator's "off" still refuses with the switch on."""
    await _real_tierb_gate_and_no_verdict(monkeypatch, switch)
    if refused:
        with pytest.raises(reap_routes.svc.PurchaseRefused) as caught:
            await unified_routes._eligible_link_store(SHOP, SHOP, "US")
        assert caught.value.reason == refused
    else:
        assert await unified_routes._eligible_link_store(SHOP, SHOP, "US") is None
    await database.execute(
        "INSERT INTO reap_agentic_eligibility (merchant_domain, product_key, variant_key, market_country, enabled) "
        "VALUES (:d, '', '', 'US', FALSE)", {"d": SHOP})
    with pytest.raises(reap_routes.svc.PurchaseRefused) as caught:
        await unified_routes._eligible_link_store(SHOP, SHOP, "US")
    assert caught.value.reason == "merchant_disabled"


async def test_a_new_attempt_without_the_shown_money_is_refused(client, stubs):
    b = body()
    b.pop("expected_unit_price_minor"), b.pop("expected_currency")
    resp = await client.post(BASE, b)
    assert resp.status_code == 400 and "invalid_request" in resp.text
    await _nothing_written()


async def test_a_lost_key_race_rolls_ours_back_and_answers_the_winner(client, stubs, monkeypatch):
    winner = (await client.post(BASE, body(idempotency_key="key-0"))).json()["purchase_id"]

    async def _other_won(**kwargs):
        return winner

    monkeypatch.setattr(reap_routes, "_claim_idempotency_key", _other_won)
    resp = await client.post(BASE, body())
    assert resp.json()["purchase_id"] == winner
    assert await _count("a2a_rail_purchases") == 1  # ours was rolled back with its key write


async def test_a_lost_key_race_to_a_reap_purchase_is_handed_to_the_reap_route(client, stubs, monkeypatch):
    async def _reap_won(**kwargs):
        return "rp_0123456789abcdef01234567"

    monkeypatch.setattr(reap_routes, "_claim_idempotency_key", _reap_won)
    resp = await client.post(BASE, body())
    assert resp.json() == {"handled_by": "reap"} and await _count("a2a_rail_purchases") == 0
    # The router chose the OTHER rail for this request; the winner's own create recorded its decision.
    assert stubs.reap_routing == [None]


@pytest.mark.parametrize("winner", ["xp_0123456789abcdef01234567", "refused:merchant_not_eligible", "x"])
async def test_a_lost_key_race_to_a_purchase_on_no_rail_this_door_opens_is_refused_never_read_as_a2a(
        client, stubs, monkeypatch, winner):
    async def _other_won(**kwargs):
        return winner

    read_as_a2a = []
    real = unified_routes._a2a_accepted

    async def _spy(purchase_id, *a, **k):
        read_as_a2a.append(purchase_id)
        return await real(purchase_id, *a, **k)

    monkeypatch.setattr(reap_routes, "_claim_idempotency_key", _other_won)
    monkeypatch.setattr(unified_routes, "_a2a_accepted", _spy)
    resp = await client.post(BASE, body())
    assert resp.status_code == 404 and "not_available_on_this_rail" in resp.text, resp.text
    assert read_as_a2a == [] and await _count("a2a_rail_purchases") == 0


def test_a_conflict_names_the_callers_own_purchase_on_every_rail():
    for purchase_id in ("rp_0123456789abcdef01234567", "ap_0123456789abcdef01234567", "sp_0123456789abcdef01234567"):
        assert reap_routes._RAIL_PURCHASE_ID_RE.fullmatch(purchase_id)
        exc = unified_routes.reap_svc.PurchaseRefused("idempotency_conflict")
        exc.existing_purchase_id = purchase_id
        got = json.loads(reap_routes._refused(exc).body)
        assert got["purchase_id"] == purchase_id and got["rail"] == {"rp": "reap", "ap": "a2a", "sp": "shop_pay"}[
            purchase_id[:2]]
    for not_one in ("sp_0123", "xp_0123456789abcdef01234567", "refused:merchant_not_eligible"):
        assert not reap_routes._RAIL_PURCHASE_ID_RE.fullmatch(not_one)


# ── routing ──────────────────────────────────────────────────────────────────────────────────


_DROPPED_FOR = {
    "rail_off": "a2a_rail_disabled", "create_off": "a2a_rail_disabled", "worker_down": "a2a_worker_unavailable",
    "worker_stale": "a2a_worker_unavailable", "purge_down": "a2a_worker_unavailable",
    "purge_stale": "a2a_worker_unavailable", "not_pilot": "agent_not_in_pilot", "not_proven": "merchant_not_proven",
    "currency": "currency_unsupported", "no_cap": "amount_limit_unset", "variant_lane": "item_source_unsupported",
    "offer_code": "offer_code_unsupported",
}


@pytest.mark.parametrize("change", ["rail_off", "create_off", "worker_down", "worker_stale", "purge_down", "purge_stale",
                                    "not_pilot", "not_proven", "currency", "no_cap", "variant_lane", "offer_code"])
async def test_without_a_choice_an_ineligible_request_goes_to_reap_unchanged(client, stubs, monkeypatch, change):
    b = body()
    if change == "worker_down":
        await database.execute("DELETE FROM a2a_rail_worker_heartbeat")
    elif change == "worker_stale":
        await _age_heartbeat(seconds=a2a_ledger.WORKER_HEARTBEAT_MAX_AGE_SECONDS + 60)
    elif change == "purge_down":
        await database.execute("DELETE FROM a2a_rail_contact_purge_heartbeat")
    elif change == "purge_stale":
        await _age_purge_heartbeat(seconds=a2a_ledger.CONTACT_PURGE_HEARTBEAT_MAX_AGE_SECONDS + 60)
    elif change == "currency":
        stubs.facts["currency"] = "SGD"
        b = body(expected_currency="SGD")  # SGD has a cap; the token step cannot carry it
    elif change == "rail_off":
        monkeypatch.delenv("A2A_RAIL_ENABLED")
    elif change == "create_off":
        monkeypatch.delenv(rail_router.A2A_RAIL_CREATE_ENABLED_ENV)
    elif change == "not_pilot":
        CALLER.agent_id = "agent_not_in_pilot"
    elif change == "not_proven":
        monkeypatch.setenv(rail_router.A2A_RAIL_MERCHANTS_ENV, f"{SHOP}:SG")
    elif change == "no_cap":
        monkeypatch.setenv(rail_router.A2A_RAIL_MAX_TOTAL_MINOR_ENV, "lots")
    elif change == "variant_lane":
        b = body(item_source="reap_variant")
    elif change == "offer_code":
        b = body(offer_code="WELCOME10")
    resp = await client.post(BASE, b)
    assert resp.json() == {"handled_by": "reap"}
    assert stubs.reap == [b]  # the body as sent
    # ... and the decision goes with it, for the parent row the Reap route writes: who decided, the
    # named reason the other rail was dropped, the rule set and the buyer's market.
    assert stubs.reap_routing == [{
        "basis": "orchestrator_selected_rail", "dropped": {"a2a": _DROPPED_FOR[change]},
        "policy": rail_router.POLICY_VERSION, "market": "US",
    }]
    await _nothing_written()


async def test_an_explicit_reap_choice_goes_to_reap_even_when_a2a_could_take_it(client, stubs):
    resp = await client.post(BASE, body(payment_preference={"rail": "reap"}))
    assert resp.json() == {"handled_by": "reap"} and len(stubs.reap) == 1
    assert stubs.reap_routing == [{
        "basis": "buyer_selected_rail", "dropped": {"a2a": "not_selected"},
        "policy": rail_router.POLICY_VERSION, "market": "US",
    }]
    await _nothing_written()


@pytest.mark.parametrize("change", ["worker_down", "currency", "not_pilot", "not_proven", "offer_code"])
async def test_an_explicit_a2a_choice_it_cannot_take_is_a_404_never_reap(client, stubs, monkeypatch, change):
    b = body(payment_preference={"rail": "a2a"})
    if change == "worker_down":
        await database.execute("DELETE FROM a2a_rail_worker_heartbeat")
    elif change == "currency":
        stubs.facts["currency"] = "SGD"
        b["expected_currency"] = "SGD"
    elif change == "not_pilot":
        CALLER.agent_id = "agent_not_in_pilot"
    elif change == "not_proven":
        monkeypatch.setenv(rail_router.A2A_RAIL_MERCHANTS_ENV, "")
    else:
        b["offer_code"] = "WELCOME10"
    resp = await client.post(BASE, b)
    assert resp.status_code == 404 and "not_available_on_this_rail" in resp.text
    # The reason is not in the answer: an agent cannot learn the pilot list or the merchant list from it.
    for word in ("pilot", "proven", "offer", "worker", "currency"):
        assert word not in resp.text
    assert stubs.reap == [] and stubs.catalog == []
    await _nothing_written()


def _policy_body():
    request = body(product_url=f"https://{SHOP}/products/gloss", variant_id=VARIANT,
                   payment_preference={"rail": "a2a", "source": "link_policy"})
    request.pop("product_key")
    return request


def _link_policy_stubs(monkeypatch):
    # The product URL cases own the real catalog checks. Here exercise the real routing plan and key.
    monkeypatch.setenv("AGENT_PURCHASE_LINK_PREPARE_ENABLED", "1")

    async def resolve(*args, **kwargs):
        return FACTS["product_key"]

    async def sku(**kwargs):
        return None

    load = reap_routes._load_cart_link_item

    async def priced_load(*, priced_sku, **kwargs):
        priced_sku["sku_key"] = "selected"
        return await load(**kwargs)

    async def check_price(**kwargs):
        assert kwargs["priced"] == {"sku_key": "selected"}

    monkeypatch.setattr(reap_routes, "_load_cart_link_item", priced_load)
    monkeypatch.setattr(reap_routes, "_check_priced_sku", check_price)
    monkeypatch.setattr(reap_routes, "_resolved_product_key", resolve)
    monkeypatch.setattr(reap_routes, "_resolve_selected_variant_key", sku)


async def test_link_policy_is_a_router_decision_and_replays_even_with_pilot_off(client, stubs, monkeypatch):
    _link_policy_stubs(monkeypatch)
    request = _policy_body()
    opened = await client.post(BASE, request)
    assert opened.status_code == 202, opened.text
    pid = opened.json()["purchase_id"]
    parent = await database.fetch_one("SELECT routing_plan FROM agent_purchases WHERE rail_purchase_id = :p", {"p": pid})
    plan = json.loads(parent["routing_plan"]) if isinstance(parent["routing_plan"], str) else parent["routing_plan"]
    assert plan["basis"] == "orchestrator_selected_rail" and plan["dropped"] == {"reap": "link_policy"}
    monkeypatch.delenv("AGENT_PURCHASE_LINK_PREPARE_ENABLED")
    monkeypatch.setattr(CALLER, "allowed_merchants", [])
    retry = await client.post(BASE, request)
    assert retry.status_code == 202 and retry.json()["purchase_id"] == pid
    assert len(stubs.clicks) == 1 and len(stubs.catalog) == 1 and not stubs.reap


@pytest.mark.parametrize("disabled,missing", [
    ("A2A_SHIPPING_CAPTURE_ENABLED", ("email", "shipping_address")),
    ("AGENPAS_CONSENT_GATE", ("email", "shipping_address")),
    ("AGENPAS_CONSENT_WRITE_ENABLED", ("shipping_address",)),
    ("AGENPAS_INTERNAL_READ_ENABLED", ("email",)),
    ("AGENT_PURCHASE_LINK_PREPARE_ENABLED", ("email", "shipping_address")),
])
async def test_hosted_link_replay_survives_capture_shutdown(client, stubs, monkeypatch, disabled, missing):
    from tests.test_agenpas_shipping_address import CAPTURE_ENV

    _link_policy_stubs(monkeypatch)
    for name, value in {
        **CAPTURE_ENV, "AGENPAS_INTERNAL_READ_ENABLED": "1", "A2A_RAIL_CHECKOUT_STEP_ENABLED": "1",
        "A2A_RAIL_TOKEN_STEP_ENABLED": "1", "PIVOTA_ENV": "staging",
    }.items():
        monkeypatch.setenv(name, value)
    assert unified_routes.shipping_capture.capture_enabled()
    request = _policy_body()
    for field in missing:
        request["buyer"].pop(field)
    opened = await client.post(BASE, request)
    assert opened.status_code == 202, opened.text
    pid = opened.json()["purchase_id"]
    assert pid.startswith("ap_")
    before = await _every_row()
    monkeypatch.setenv(disabled, "0")

    async def never(*args, **kwargs):
        pytest.fail("replay or blocked create reached a fresh admission check")

    monkeypatch.setattr(unified_routes, "_a2a_worker_alive", never)
    monkeypatch.setattr(reap_routes, "_resolved_product_key", never)
    retry = await client.post(BASE, request)
    assert retry.status_code == 202 and retry.json() == opened.json()
    _assert_dark(await client.post(BASE, {**request, "idempotency_key": "fresh"}))
    changed = await client.post(BASE, {**request, "quantity": 2})
    assert changed.status_code == 409 and "idempotency_conflict" in changed.text and pid in changed.text
    for attr, other in (("agent_id", "agent_other"), ("agent_user_ref", "other-buyer")):
        with monkeypatch.context() as scoped:
            scoped.setattr(CALLER, attr, other)
            response = await client.post(BASE, request)
            _assert_dark(response)
            assert pid not in response.text
    assert await _every_row() == before
    assert len(stubs.clicks) == len(stubs.catalog) == 1 and not stubs.reap


async def test_capture_off_replay_is_only_for_tagged_a2a_product_links(client, stubs, monkeypatch):
    monkeypatch.setenv("A2A_SHIPPING_CAPTURE_ENABLED", "0")
    request = _policy_body()
    request["buyer"].pop("shipping_address")

    async def unexpected(*args, **kwargs):
        pytest.fail("unexpected lookup or rail handoff")

    monkeypatch.setattr(reap_routes, "_replayed_purchase_id", unexpected)
    for preference in (None, {"rail": "a2a"}, {"rail": "a2a", "source": "other"},
                       {"rail": "reap", "source": "link_policy"}, {"rail": "shop_pay", "source": "link_policy"}):
        response = await client.post(BASE, {**request, "payment_preference": preference})
        assert response.status_code == 400 and "invalid_request" in response.text
    catalog = {**request, "product_key": "pk_1"}
    catalog.pop("product_url")
    assert (await client.post(BASE, catalog)).status_code == 400

    async def other_rail(**kwargs):
        return "rp_" + "a" * 24

    monkeypatch.setattr(reap_routes, "_replayed_purchase_id", other_rail)
    monkeypatch.setattr(reap_routes, "_owner_view", unexpected)
    _assert_dark(await client.post(BASE, request))
    assert not stubs.clicks and not stubs.catalog and not stubs.reap
    await _nothing_written()


async def test_link_policy_refuses_a_woo_seller_before_any_lookup_and_still_replays_the_owner(
        client, stubs, monkeypatch):
    # The tagged link lane is Shopify-only. A new tagged attempt at a listed WooCommerce seller is the dark
    # answer before routing and before any catalog or Shopify read; the owner's same key and body still replay.
    import routes.agent_commerce_woo_cart as woo_cart

    monkeypatch.setenv("AGENT_PURCHASE_LINK_PREPARE_ENABLED", "1")

    async def resolve(*args, **kwargs):
        return FACTS["product_key"]

    async def sku(**kwargs):
        return None

    load = reap_routes._load_cart_link_item

    async def priced_load(*, priced_sku, **kwargs):
        priced_sku["sku_key"] = "selected"
        return await load(**kwargs)

    async def check_price(**kwargs):
        return None

    monkeypatch.setattr(reap_routes, "_load_cart_link_item", priced_load)
    monkeypatch.setattr(reap_routes, "_check_priced_sku", check_price)
    monkeypatch.setattr(reap_routes, "_resolved_product_key", resolve)
    monkeypatch.setattr(reap_routes, "_resolve_selected_variant_key", sku)
    request = _policy_body()
    opened = await client.post(BASE, request)
    assert opened.status_code == 202, opened.text
    pid = opened.json()["purchase_id"]

    monkeypatch.setenv(woo_cart.ENABLED_ENV, "1")
    monkeypatch.setenv(woo_cart.MERCHANTS_ENV, SHOP)

    async def forbidden(*args, **kwargs):
        raise AssertionError("a tagged attempt at a WooCommerce seller reached a lookup")

    for module, name in ((reap_routes, "_resolve_link_for_agent"), (reap_routes, "_resolved_product_key"),
                         (reap_routes, "_resolve_selected_variant_key"), (reap_routes, "_load_cart_link_item"),
                         (woo_cart, "load_woo_cart_link_item"), (unified_routes, "_a2a_worker_alive"),
                         (tierb_eligibility, "is_cart_link_eligible")):
        monkeypatch.setattr(module, name, forbidden)
    retry = await client.post(BASE, request)
    assert retry.status_code == 202 and retry.json()["purchase_id"] == pid, retry.text
    request["idempotency_key"] = "tagged-woo-new-attempt"
    refused = await client.post(BASE, request)
    assert refused.status_code == 404 and refused.json()["detail"] == {"error": "not_available"}, refused.text
    assert len(stubs.clicks) == 1 and not stubs.reap


@pytest.mark.parametrize("case", ["dark", "unhealthy", "catalog", "reap", "shop_pay", "country", "currency"])
async def test_link_policy_can_only_narrow_and_never_falls_back(client, stubs, monkeypatch, case):
    monkeypatch.setenv("AGENT_PURCHASE_LINK_PREPARE_ENABLED", "1")
    request = _policy_body()
    if case == "dark":
        monkeypatch.delenv("AGENT_PURCHASE_LINK_PREPARE_ENABLED")
    elif case == "unhealthy":
        await database.execute("DELETE FROM a2a_rail_worker_heartbeat")
    elif case == "catalog":
        request.pop("product_url")
        request["product_key"] = FACTS["product_key"]
    elif case in ("reap", "shop_pay"):
        request["payment_preference"]["rail"] = case
    elif case == "country":
        request["buyer"]["shipping_address"]["country"] = "CA"
    else:
        request["expected_currency"] = "CAD"
    response = await client.post(BASE, request)
    if case == "country":
        # A market the rail does not serve is named (routes/agent_commerce_purchases.py `_market_not_supported`): still
        # nothing read, opened or written, and no other rail.
        assert response.status_code == 400 and response.json()["detail"] == {
            "error": "market_not_supported", "field": "buyer.shipping_address.country", "value": "CA",
            "supported_markets": ["US"]}, response.text
    else:
        assert response.status_code == 404, response.text
    assert not stubs.clicks and not stubs.catalog and not stubs.reap
    await _nothing_written()


async def test_an_explicit_a2a_choice_records_the_buyer_as_the_decider(client):
    pid = (await client.post(BASE, body(payment_preference={"rail": "a2a"}))).json()["purchase_id"]
    parent = await database.fetch_one("SELECT routing_plan FROM agent_purchases WHERE rail_purchase_id = :p", {"p": pid})
    plan = json.loads(parent["routing_plan"]) if isinstance(parent["routing_plan"], str) else parent["routing_plan"]
    assert plan["basis"] == "buyer_selected_rail" and plan["dropped"] == {"reap": "not_selected"}


# ── the Shop Pay rail (ADR-036): refused unless every filter passes (opened: tests/test_shop_pay_purchase_open.py) ──


def _shop_pay_on(monkeypatch):
    monkeypatch.setenv(rail_router.SHOP_PAY_RAIL_ENABLED_ENV, "1")
    monkeypatch.setenv(rail_router.SHOP_PAY_RAIL_CREATE_ENABLED_ENV, "1")
    monkeypatch.setenv(rail_router.SHOP_PAY_RAIL_PILOT_AGENT_IDS_ENV, AGENT)


@pytest.mark.parametrize("dials", ["off", "on"])
async def test_an_explicit_shop_pay_choice_is_refused_by_name_never_opened_on_another_rail(client, stubs, monkeypatch, dials):
    if dials == "on":
        _shop_pay_on(monkeypatch)
    resp = await client.post(BASE, body(payment_preference={"rail": "shop_pay"}))
    assert resp.status_code == 404 and "not_available_on_this_rail" in resp.text
    for word in ("pilot", "worker", "shop_pay_rail"):
        assert word not in resp.text
    assert stubs.reap == [] and stubs.catalog == [] and stubs.clicks == []
    await _nothing_written()


async def test_a_rail_the_door_does_not_open_is_never_opened_as_a2a(client, stubs, monkeypatch):
    """The door's own guard, whatever the router says: only `a2a` and `shop_pay` are opened past the Reap hand-off."""
    monkeypatch.setattr(rail_router, "choose_rail", lambda **kw: rail_router.RailChoice(
        rail="some_new_rail", basis="buyer_selected_rail", dropped={"reap": "not_selected", "a2a": "not_selected"}))
    resp = await client.post(BASE, body(payment_preference={"rail": "shop_pay"}))
    assert resp.status_code == 404 and "not_available_on_this_rail" in resp.text
    assert stubs.reap == [] and stubs.catalog == []
    await _nothing_written()


@pytest.mark.parametrize("door", ["on", "dark"])
async def test_a_key_naming_another_rails_purchase_is_never_answered_as_a2a(client, stubs, monkeypatch, door):
    if door == "dark":
        monkeypatch.delenv(rail_router.PAYMENT_ORCHESTRATOR_ENABLED_ENV)

    async def _replayed(**kw):
        return "xp_" + "0" * 24  # a rail id this door opens on no rail

    async def _no_a2a_read(**kw):
        raise AssertionError("an sp_ id was read as an A2A purchase")

    monkeypatch.setattr(reap_routes, "_replayed_purchase_id", _replayed)
    monkeypatch.setattr(unified_routes, "_a2a_accepted", _no_a2a_read)
    monkeypatch.setattr(unified_routes.a2a_purchase_view, "owner_view", _no_a2a_read)
    resp = await client.post(BASE, body())
    assert resp.status_code == 404 and "not_available" in resp.text
    assert stubs.reap == [] and stubs.catalog == []
    await _nothing_written()


def test_shop_pay_is_taken_only_on_an_explicit_choice_and_every_filter_is_named(monkeypatch):
    _shop_pay_on(monkeypatch)
    facts = dict(agent_id=AGENT, merchant_domain=SHOP, market_country="US", item_source="cart_link", currency="USD",
                 worker_alive=True)
    # No choice: never a candidate, never listed as dropped.
    for preferred in (None, "a2a", "reap"):
        choice = rail_router.choose_rail(**facts, preferred=preferred, shop_pay_worker_alive=True)
        assert choice.rail != "shop_pay" and "shop_pay" not in choice.dropped
    taken = rail_router.choose_rail(**facts, preferred="shop_pay", shop_pay_worker_alive=True)
    assert (taken.rail, taken.basis, taken.refusal) == ("shop_pay", "buyer_selected_rail", None)
    assert taken.dropped == {"reap": "not_selected", "a2a": "not_selected"}

    def refused(preferred="shop_pay", alive=True, **over):
        return rail_router.choose_rail(**{**facts, **over}, preferred=preferred, shop_pay_worker_alive=alive)

    assert refused(alive=False).refusal == "shop_pay_worker_unavailable"
    assert refused(agent_id="agent_other").refusal == "agent_not_in_pilot"
    assert refused(item_source="merchant_item").refusal == "item_source_unsupported"
    assert refused(has_offer_code=True).refusal == "offer_code_unsupported"
    assert refused(market_country="SG", currency="SGD").refusal == "market_unsupported"
    assert refused(currency="CAD").refusal == "currency_market_mismatch"
    monkeypatch.setenv(rail_router.SHOP_PAY_RAIL_MERCHANTS_ENV, "other.example, www.third.example")
    assert refused().refusal == "merchant_not_in_pilot"
    monkeypatch.setenv(rail_router.SHOP_PAY_RAIL_MERCHANTS_ENV, f"www.{SHOP}")
    assert refused().refusal is None
    monkeypatch.delenv(rail_router.SHOP_PAY_RAIL_CREATE_ENABLED_ENV)
    assert refused().refusal == "shop_pay_rail_disabled"


@pytest.mark.parametrize("raw,markets", [
    ("", {"US"}), ("us", {"US"}), ("US, CA", {"US", "CA"}), ("USA, 1A, ", {"US"}), ("ca", {"CA"}),
])
def test_shop_pay_markets_are_the_us_unless_set_and_a_bad_entry_never_widens(monkeypatch, raw, markets):
    monkeypatch.setenv(rail_router.SHOP_PAY_RAIL_MARKETS_ENV, raw)
    assert rail_router.shop_pay_markets() == markets


def test_the_partner_rails_lists_are_unchanged_by_the_shop_pay_rail():
    assert rail_router.RAILS == ("reap", "a2a", "shop_pay")
    assert rail_router.PARTNER_AGENT_RAILS == ("reap", "a2a")


def test_the_decision_record_is_the_parent_writers_keyword_arguments():
    choice = rail_router.choose_rail(
        agent_id="agent_x", merchant_domain=SHOP, market_country="sg", item_source="cart_link", currency="USD",
        worker_alive=True)
    record = rail_router.decision_record(choice, market_country="sg")
    assert record == {"basis": "orchestrator_selected_rail", "dropped": {"a2a": "agent_not_in_pilot"},
                      "policy": rail_router.POLICY_VERSION, "market": "SG"}
    # A copy: the stored record cannot change the frozen choice it was made from.
    record["dropped"]["a2a"] = "edited"
    assert choice.dropped == {"a2a": "agent_not_in_pilot"}
    for writer in (purchases.ensure_reap_parent, purchases.ensure_a2a_parent):
        assert set(record) <= set(inspect.signature(writer).parameters)


# ── the router, pure ─────────────────────────────────────────────────────────────────────────


def test_merchant_entries_are_parsed_strictly_and_folded(monkeypatch):
    monkeypatch.setenv(rail_router.A2A_RAIL_MERCHANTS_ENV,
                       " Shop-A.Example:us ,bad, x.example:USA, :US, y.example: , www.brand.example:SG, bad host:US")
    assert rail_router.proven_merchants() == frozenset({("shop-a.example", "US"), ("brand.example", "SG")})


@pytest.mark.parametrize("raw,total,currency,ok", [
    ("USD:10000", 10000, "USD", True), ("USD:10000", 10001, "USD", False),
    ("USD:10000", 5000, "SGD", False),            # a currency with no cap is refused
    ("usd:10000, SGD:13500", 13000, "SGD", True), ("10000", 1, "USD", False),
    ("USD:0", 1, "USD", False), ("USD:-5", 1, "USD", False), ("USD:abc", 1, "USD", False),
    ("USD:10000", True, "USD", False),
])
def test_the_amount_cap_is_per_currency_and_fails_closed(monkeypatch, raw, total, currency, ok):
    # While the cap is SET it applies as before.
    monkeypatch.setenv("A2A_RAIL_MARKETS", "US,SG")
    monkeypatch.setenv(rail_router.A2A_RAIL_MAX_TOTAL_MINOR_ENV, raw)
    assert rail_router.amount_ok(total, currency) is ok


@pytest.mark.parametrize("raw", [None, "", "  "])
@pytest.mark.parametrize("markets,total,currency,ok", [
    (None, 1, "USD", True), (None, 5_000_000, "USD", True),          # unset: no spending cap of ours
    (None, rail_router.AMOUNT_SANITY_MAX_MINOR, "USD", True),        # the broken-number bound, inclusive
    (None, rail_router.AMOUNT_SANITY_MAX_MINOR + 1, "USD", False),
    (None, 5000, "SGD", False),                                      # its market is off
    ("US,SG", 5000, "sgd", True), ("US,JP", 50_000_000, "JPY", True),
    (None, 0, "USD", False), (None, -5, "USD", False), (None, True, "USD", False), (None, 10.0, "USD", False),
    (None, 1, "", False), (None, 1, None, False),
])
def test_with_the_cap_unset_there_is_no_cap_only_the_broken_number_bound(monkeypatch, raw, markets, total, currency, ok):
    if raw is None:
        monkeypatch.delenv(rail_router.A2A_RAIL_MAX_TOTAL_MINOR_ENV, raising=False)
    else:
        monkeypatch.setenv(rail_router.A2A_RAIL_MAX_TOTAL_MINOR_ENV, raw)
    if markets is not None:
        monkeypatch.setenv("A2A_RAIL_MARKETS", markets)
    assert rail_router.amount_ok(total, currency) is ok


def test_the_bound_holds_under_a_set_cap_too(monkeypatch):
    monkeypatch.setenv(rail_router.A2A_RAIL_MAX_TOTAL_MINOR_ENV, f"USD:{10 ** 11}")
    assert rail_router.amount_ok(rail_router.AMOUNT_SANITY_MAX_MINOR, "USD") is True
    assert rail_router.amount_ok(rail_router.AMOUNT_SANITY_MAX_MINOR + 1, "USD") is False


@pytest.mark.parametrize("raw,dropped", [(None, None), ("", None), (" ", None), ("lots", "amount_limit_unset"),
                                         ("USD:0", "amount_limit_unset"), ("USD:10000", None)])
def test_only_a_set_but_unusable_cap_drops_the_rail(monkeypatch, raw, dropped):
    # Unset or blank is no cap, never a reason to drop the rail; a value naming no usable cap cannot be read.
    if raw is None:
        monkeypatch.delenv(rail_router.A2A_RAIL_MAX_TOTAL_MINOR_ENV, raising=False)
    else:
        monkeypatch.setenv(rail_router.A2A_RAIL_MAX_TOTAL_MINOR_ENV, raw)
    monkeypatch.setattr(rail_router, "a2a_create_dials_on", lambda: True)
    reason = rail_router.a2a_unavailable_reason(
        agent_id=AGENT, merchant_domain=SHOP, market_country="US", item_source="cart_link", currency="USD",
        worker_alive=True)
    assert reason == dropped


def test_the_router_names_every_rail_it_drops():
    args = dict(merchant_domain=SHOP, market_country="US", item_source="cart_link", currency="USD", worker_alive=True)
    choice = rail_router.choose_rail(agent_id="agent_x", **args)
    assert (choice.rail, choice.basis, choice.dropped) == ("reap", "orchestrator_selected_rail", {"a2a": "agent_not_in_pilot"})
    refused = rail_router.choose_rail(agent_id="agent_x", preferred="a2a", **args)
    assert (refused.rail, refused.refusal) == (None, "agent_not_in_pilot")


@pytest.mark.parametrize("worker_alive", [False, None, True])
def test_an_agent_outside_the_pilot_is_told_so_whatever_the_heartbeat(worker_alive):
    # The route never reads the heartbeat for a non-pilot agent and passes False; the reason must still
    # be the pilot, not a worker that may well be ticking.
    args = dict(merchant_domain=SHOP, market_country="US", item_source="cart_link", currency="USD",
                worker_alive=worker_alive)
    assert rail_router.choose_rail(agent_id="agent_x", **args).dropped == {"a2a": "agent_not_in_pilot"}
    assert rail_router.choose_rail(agent_id="agent_x", preferred="a2a", **args).refusal == "agent_not_in_pilot"


@pytest.mark.parametrize("over,reason", [
    ({"worker_alive": False}, "a2a_worker_unavailable"),
    ({"worker_alive": None}, "a2a_worker_unavailable"),  # not a yes
    ({"currency": "SGD"}, "currency_unsupported"),
    ({"currency": ""}, "currency_unsupported"),
    ({"currency": "usd"}, None),
    ({}, None),
], ids=["worker_down", "worker_unknown", "sgd", "no_currency", "lower_case_usd", "eligible"])
def test_the_router_refuses_a_dead_worker_and_a_currency_the_token_cannot_carry(over, reason):
    args = dict(agent_id=AGENT, merchant_domain=SHOP, market_country="US", item_source="cart_link",
                currency="USD", worker_alive=True)
    args.update(over)
    choice = rail_router.choose_rail(**args)
    if reason is None:
        assert choice.rail == "a2a"
    else:
        assert (choice.rail, choice.dropped) == ("reap", {"a2a": reason})
        assert rail_router.choose_rail(preferred="a2a", **args).refusal == reason


def test_the_routers_currencies_are_the_token_steps():
    from services.payment_orchestration import a2a_rail, a2a_rail_worker

    assert a2a_rail_worker.TOKEN_CURRENCIES is a2a_rail.TOKEN_CURRENCIES


async def _age_heartbeat(*, seconds: int) -> None:
    if IS_POSTGRES:
        await database.execute("UPDATE a2a_rail_worker_heartbeat SET ticked_at = now() - (:s * INTERVAL '1 second')",
                               {"s": seconds})
    else:
        await database.execute("UPDATE a2a_rail_worker_heartbeat SET ticked_at = datetime('now', '-' || :s || ' seconds')",
                               {"s": seconds})


async def _age_purge_heartbeat(*, seconds: int) -> None:
    if IS_POSTGRES:
        await database.execute(
            "UPDATE a2a_rail_contact_purge_heartbeat SET ran_at = now() - (:s * INTERVAL '1 second')", {"s": seconds})
    else:
        await database.execute(
            "UPDATE a2a_rail_contact_purge_heartbeat SET ran_at = datetime('now', '-' || :s || ' seconds')", {"s": seconds})


async def test_a_heartbeat_inside_the_window_admits_the_rail(client, stubs):
    await _age_heartbeat(seconds=a2a_ledger.WORKER_HEARTBEAT_MAX_AGE_SECONDS - 60)
    await _age_purge_heartbeat(seconds=a2a_ledger.CONTACT_PURGE_HEARTBEAT_MAX_AGE_SECONDS - 60)
    resp = await client.post(BASE, body())
    assert resp.status_code == 202 and resp.json()["rail"] == "a2a"


@pytest.mark.parametrize("how", ["down", "stale"])
async def test_a_stalled_contact_purge_refuses_an_explicit_a2a_choice(client, stubs, how):
    """Fail closed: the buyer terms promise deletion within 72 h, so no purge, no A2A purchase."""
    if how == "down":
        await database.execute("DELETE FROM a2a_rail_contact_purge_heartbeat")
    else:
        await _age_purge_heartbeat(seconds=a2a_ledger.CONTACT_PURGE_HEARTBEAT_MAX_AGE_SECONDS + 60)
    resp = await client.post(BASE, body(payment_preference={"rail": "a2a"}))
    assert resp.status_code == 404 and "not_available_on_this_rail" in resp.text
    assert "purge" not in resp.text and "worker" not in resp.text  # the reason is logged, not answered
    await _nothing_written()


async def test_an_unreadable_purge_heartbeat_keeps_the_rail_closed(client, stubs, monkeypatch, caplog):
    import logging

    async def broken(**_kw):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(a2a_ledger, "contact_purge_is_alive", broken)
    with caplog.at_level(logging.WARNING):
        assert (await client.post(BASE, body())).json() == {"handled_by": "reap"}
    assert "a2a contact purge heartbeat unreadable error_type=RuntimeError" in caplog.text, "the purge read is named"
    await _nothing_written()


def test_the_purge_heartbeat_window_outlives_two_missed_runs_and_ends_before_the_promise():
    from jobs import a2a_rail_contact_purge as purge_job
    from services.audit_scheduler import run_deadline_for

    # Runs every 15 min (cron :03/:18/:33/:48): two missed runs put three slots between stamps, and
    # the late run may take its deadline. A window shorter than that closes A2A on a healthy purge.
    assert a2a_ledger.CONTACT_PURGE_HEARTBEAT_MAX_AGE_SECONDS >= 3 * 900 + run_deadline_for("a2a_rail_contact_purge")
    # A purchase admitted on the last fresh stamp still has its contact purged at 71 h, before 72 h.
    assert purge_job.PURGE_AGE_SECONDS < 72 * 3600


async def test_an_unreadable_heartbeat_keeps_the_rail_closed(client, stubs, monkeypatch):
    async def broken(**_kw):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(a2a_ledger, "worker_is_alive", broken)
    resp = await client.post(BASE, body())
    assert resp.json() == {"handled_by": "reap"}
    await _nothing_written()


@pytest.mark.parametrize("why", ["rail_off", "not_pilot", "reap_chosen"])
async def test_the_heartbeat_is_read_only_for_a_request_the_rail_could_take(client, stubs, monkeypatch, why):
    calls = []

    async def spy(**_kw):
        calls.append(1)
        return True

    monkeypatch.setattr(a2a_ledger, "worker_is_alive", spy)
    b = body()
    if why == "rail_off":
        monkeypatch.delenv(rail_router.A2A_RAIL_CREATE_ENABLED_ENV)
    elif why == "not_pilot":
        CALLER.agent_id = "agent_not_in_pilot"
    else:
        b = body(payment_preference={"rail": "reap"})
    assert (await client.post(BASE, b)).json() == {"handled_by": "reap"}
    assert calls == []


async def test_a_request_the_rail_could_take_reads_the_heartbeat_once(client, stubs, monkeypatch):
    calls = []
    real = a2a_ledger.worker_is_alive

    async def spy(**kw):
        calls.append(1)
        return await real(**kw)

    monkeypatch.setattr(a2a_ledger, "worker_is_alive", spy)
    resp = await client.post(BASE, body())
    assert resp.status_code == 202 and resp.json()["rail"] == "a2a" and calls == [1]


async def test_a_slow_heartbeat_read_keeps_the_rail_closed(client, stubs, monkeypatch):
    import asyncio

    async def slow(**_kw):
        await asyncio.sleep(5)
        return True

    monkeypatch.setattr(a2a_ledger, "worker_is_alive", slow)
    monkeypatch.setattr(unified_routes, "_HEARTBEAT_READ_TIMEOUT_S", 0.05)
    assert (await client.post(BASE, body())).json() == {"handled_by": "reap"}
    await _nothing_written()


def test_the_heartbeat_window_outlives_the_slowest_tick_cadence():
    from services.audit_scheduler import run_deadline_for

    # The job's interval is clamped to at most 600 s and a tick may run for its deadline: a window
    # shorter than both would close the rail between two healthy ticks.
    assert a2a_ledger.WORKER_HEARTBEAT_MAX_AGE_SECONDS >= 600 + run_deadline_for("a2a_rail_purchase_poll")


# ── review round 1 ───────────────────────────────────────────────────────────────────────────


async def test_dark_while_the_ledger_is_dark_too(client, stubs, monkeypatch):
    monkeypatch.delenv(purchases.AGENT_PURCHASE_LEDGER_ENABLED_ENV)
    resp = await client.post(BASE, body())
    assert resp.status_code == 404 and "not_available" in resp.text
    assert stubs.catalog == [] and stubs.reap == []
    await _nothing_written()


@pytest.mark.parametrize("merchants", [f"{SHOP}:US", ""])
async def test_a_money_less_attempt_is_refused_the_same_whatever_the_merchant_lists_say(client, stubs, monkeypatch, merchants):
    monkeypatch.setenv(rail_router.A2A_RAIL_MERCHANTS_ENV, merchants)
    b = body(payment_preference={"rail": "a2a"})
    b.pop("expected_unit_price_minor"), b.pop("expected_currency")
    resp = await client.post(BASE, b)
    assert resp.status_code == 400 and "invalid_request" in resp.text
    await _nothing_written()


@pytest.mark.parametrize("buyer,reason", [
    ({"email": "not an email"}, "invalid_request"),
    ({"shipping_address": {k: v for k, v in ADDRESS.items() if k != "phone"}}, "invalid_address"),
])
async def test_the_buyer_is_admitted_by_the_rails_own_rules_before_any_read(client, stubs, buyer, reason):
    b = body()
    b["buyer"].update(buyer)
    resp = await client.post(BASE, b)
    assert resp.status_code == 400 and reason in resp.text, resp.text
    assert stubs.catalog == [] and stubs.clicks == []
    await _nothing_written()


async def test_the_a2a_rail_keeps_its_own_phone_rule(client, stubs):
    # The country-code rule is the other rail's partner's. This rail still takes the phone as the buyer wrote it.
    b = body()
    b["buyer"]["shipping_address"] = {**b["buyer"]["shipping_address"], "phone": "(415) 555-0100"}
    resp = await client.post(BASE, b)
    assert resp.status_code == 202 and resp.json()["rail"] == "a2a", resp.text


async def test_with_no_cap_set_the_rail_is_taken_and_a_large_total_opens(client, stubs, monkeypatch):
    # Unset is no cap: no `amount_limit_unset`, and a total over any old cap opens.
    monkeypatch.delenv(rail_router.A2A_RAIL_MAX_TOTAL_MINOR_ENV, raising=False)
    price = 5_000_000
    stubs.facts["our_price_minor"] = price
    resp = await client.post(BASE, body(expected_unit_price_minor=price))
    assert resp.status_code == 202 and resp.json()["rail"] == "a2a", resp.text


async def test_with_no_cap_set_a_total_that_cannot_be_a_price_is_refused(client, stubs, monkeypatch):
    monkeypatch.delenv(rail_router.A2A_RAIL_MAX_TOTAL_MINOR_ENV, raising=False)
    price = rail_router.AMOUNT_SANITY_MAX_MINOR + 1
    stubs.facts["our_price_minor"] = price
    resp = await client.post(BASE, body(expected_unit_price_minor=price))
    assert resp.status_code == 409 and "amount_over_limit" in resp.text
    await _nothing_written()


async def test_a_currency_with_no_cap_is_refused(client, stubs, monkeypatch):
    # Caps exist, but none for the shown currency (USD, the one currency the token step carries).
    monkeypatch.setenv(rail_router.A2A_RAIL_MAX_TOTAL_MINOR_ENV, "SGD:13500")
    resp = await client.post(BASE, body())
    assert resp.status_code == 409 and "amount_over_limit" in resp.text
    await _nothing_written()


async def test_the_purchasability_gate_applies_when_enforced(client, stubs, monkeypatch):
    import db.merchant_purchasability as purchasability

    async def _not_purchasable(domain, market):
        return False

    monkeypatch.setattr(purchasability, "is_enforcement_enabled", lambda: True)
    monkeypatch.setattr(purchasability, "is_purchasable", _not_purchasable)
    resp = await client.post(BASE, body())
    assert resp.status_code == 409 and "merchant_not_purchasable" in resp.text
    assert stubs.catalog == []
    await _nothing_written()


async def test_a_database_failure_in_the_unit_is_outcome_unknown_and_writes_nothing(client, stubs, monkeypatch):
    async def _fails(**kwargs):
        raise RuntimeError("database went away")

    monkeypatch.setattr(a2a_ledger, "create_purchase", _fails)
    resp = await client.post(BASE, body())
    assert resp.status_code == 503 and "checkout_outcome_unknown" in resp.text
    await _nothing_written()


async def test_a_value_the_ledger_refuses_is_a_refusal_not_a_500(client, stubs, monkeypatch):
    async def _refuses(**kwargs):
        raise ValueError("checkout_url must be on merchant_domain")

    monkeypatch.setattr(a2a_ledger, "create_purchase", _refuses)
    resp = await client.post(BASE, body())
    assert resp.status_code == 409 and "row_not_found" in resp.text
    await _nothing_written()


async def test_a_key_pointing_at_a_missing_a2a_purchase_is_not_found(client, stubs):
    req = unified_routes.CreatePurchaseRequest.model_validate(body())
    request_hash = reap_routes._request_hash(
        merchant_domain=SHOP, product_key="pk_1", variant_key=None, quantity=1, email=EMAIL,
        shipping_address=reap_routes._buyer_address_for_client(req.buyer), return_url=reap_routes._default_return_url(),
        item_source="cart_link", expected_unit_price_minor=2820, expected_currency="USD")
    await database.execute(
        "INSERT INTO reap_agentic_purchase_keys (agent_id, agent_user_ref_hash, idempotency_key, purchase_id, request_hash) "
        "VALUES (:a, :h, 'key-1', 'ap_0123456789abcdef01234567', :r)",
        {"a": AGENT, "h": hash_agent_user_ref(USER_REF), "r": request_hash})
    resp = await client.post(BASE, body())
    assert resp.status_code == 404 and stubs.catalog == [] and await _count("a2a_rail_purchases") == 0


@pytest.fixture
def reap_door_open(monkeypatch):
    """The REAL Reap route's gates open (it is the code under test here, not the stub)."""
    for name, value in (("REAP_AGENTIC_ENABLED", "1"), ("REAP_AGENTIC_CREATE_ENABLED", "1"),
                        ("REAP_AGENTIC_CART_LINK_ENABLED", "1"), ("REAP_AGENTIC_PILOT_SCOPE", "unrestricted"),
                        ("REAP_API_BASE_URL", "https://reap.test"), ("REAP_API_KEY", "reap_test_key")):
        monkeypatch.setenv(name, value)


@pytest.mark.parametrize("path", ["/agent/v2/commerce/reap/purchases", "/agent/v2/commerce/reap/purchases/recover"])
async def test_the_reap_door_names_a_purchase_its_key_opened_on_the_other_rail(client, stubs, reap_door_open, path):
    pid = (await client.post(BASE, body())).json()["purchase_id"]
    resp = await client.post(path, body())  # the same key and body, on the old door
    assert resp.status_code == 409 and "opened_on_another_rail" in resp.text, resp.text
    assert pid in resp.text
    assert await _count("a2a_rail_purchases") == 1 and await _count("reap_agentic_purchases") == 0


async def test_the_stored_buyer_is_the_cleaned_one(client):
    b = body()
    b["buyer"]["shipping_address"] = {**ADDRESS, "city": "San\u200bFrancisco"}
    b["buyer"]["email"] = " ada@example.test "
    pid = (await client.post(BASE, b)).json()["purchase_id"]
    row = await a2a_ledger.get_purchase_internal(pid)
    assert row["shipping_address"]["city"] == "SanFrancisco" and row["buyer_email"] == EMAIL



async def test_the_reap_door_losing_a_key_race_to_another_rail_names_the_winner_and_scrubs_its_own_row(
        client, stubs, reap_door_open, monkeypatch):
    """The REAL Reap create, up to its key claim; the key was won by an A2A purchase. Its own row is refused as a
    duplicate with the PII gone, and the answer names the winner (never a 404 or 503 the client could read as
    "not created")."""
    import db.reap_agentic_ledger as reap_ledger

    clicks = []

    async def _click(click):
        clicks.append(click)

    async def _a2a_won(**kwargs):
        return "ap_0123456789abcdef01234567"

    # The buyer identity is the Reap route's own business (its tests own the minting): a minted buyer stands in.
    await database.execute(
        "INSERT INTO reap_agentic_buyer_refs (buyer_id, reap_buyer_ref, consent_version, consented_at) "
        "VALUES ('buyer_race', 'bref_race', 'terms-2026-10', CURRENT_TIMESTAMP)")

    async def _buyer(**kwargs):
        return "buyer_race"

    async def _bref(buyer_id, **kwargs):
        return "bref_race"

    monkeypatch.setattr(reap_routes, "_buyer_id_for", _buyer)
    monkeypatch.setattr(reap_routes, "_reap_buyer_ref", _bref)
    monkeypatch.setattr(reap_routes, "issue_click", _click)
    monkeypatch.setattr(reap_routes, "_claim_idempotency_key", _a2a_won)
    resp = await client.post("/agent/v2/commerce/reap/purchases", body())
    assert resp.status_code == 409 and "opened_on_another_rail" in resp.text, resp.text
    assert "ap_0123456789abcdef01234567" in resp.text
    [row] = await database.fetch_all("SELECT id FROM reap_agentic_purchases")
    reap_row = await reap_ledger.get_purchase_internal(row["id"])
    assert (reap_row["state"], reap_row["refusal_reason"]) == ("refused", "duplicate_idempotency_key")
    assert reap_row["buyer_email"] is None and reap_row["shipping_address"] is None



@pytest.mark.parametrize("path", ["/agent/v2/commerce/reap/purchases", "/agent/v2/commerce/reap/purchases/recover"])
async def test_the_reap_door_names_its_own_purchase_on_a_conflict(client, stubs, reap_door_open, monkeypatch, path):
    """The REAL Reap create opens an rp_ purchase; a different body under the same key, on create or recovery,
    is a 409 that names it (and its rail)."""
    await database.execute(
        "INSERT INTO reap_agentic_buyer_refs (buyer_id, reap_buyer_ref, consent_version, consented_at) "
        "VALUES ('buyer_conflict', 'bref_conflict', 'terms-2026-10', CURRENT_TIMESTAMP)")

    async def _buyer(**kwargs):
        return "buyer_conflict"

    async def _bref(buyer_id, **kwargs):
        return "bref_conflict"

    async def _click(click):
        return None

    monkeypatch.setattr(reap_routes, "_buyer_id_for", _buyer)
    monkeypatch.setattr(reap_routes, "_reap_buyer_ref", _bref)
    monkeypatch.setattr(reap_routes, "issue_click", _click)
    opened = await client.post("/agent/v2/commerce/reap/purchases", body())
    assert opened.status_code == 202, opened.text
    pid = opened.json()["purchase_id"]
    assert pid.startswith("rp_")
    resp = await client.post(path, body(quantity=2))
    assert resp.status_code == 409 and "idempotency_conflict" in resp.text, resp.text
    detail = resp.json().get("detail") or resp.json()
    assert (detail["purchase_id"], detail["rail"]) == (pid, "reap")


# ── a Reap retry while Reap's create is off ──────────────────────────────────────────────────
# The door hands a key that opened a Reap purchase to the Reap route (a replay, and the loser of a
# same-key race). With Reap's create dial or the rail off, that hand-off must still replay the
# purchase: a 404 there tells the client nothing exists while the purchase goes on.

REAP_DOOR = "/agent/v2/commerce/reap/purchases"


async def _open_reap_purchase_on_its_own_door(client, monkeypatch) -> Dict[str, Any]:
    """The REAL Reap create opens an rp_ purchase under `body()`'s key; returns the 202 body a
    same-key replay gets while create is on."""
    await database.execute(
        "INSERT INTO reap_agentic_buyer_refs (buyer_id, reap_buyer_ref, consent_version, consented_at) "
        "VALUES ('buyer_off', 'bref_off', 'terms-2026-10', CURRENT_TIMESTAMP)")

    async def _buyer(**kwargs):
        return "buyer_off"

    async def _bref(buyer_id, **kwargs):
        return "bref_off"

    async def _click(click):
        return None

    monkeypatch.setattr(reap_routes, "_buyer_id_for", _buyer)
    monkeypatch.setattr(reap_routes, "_linked_buyer_id", _buyer)  # the replay's read of the same buyer
    monkeypatch.setattr(reap_routes, "_reap_buyer_ref", _bref)
    monkeypatch.setattr(reap_routes, "issue_click", _click)
    opened = await client.post(REAP_DOOR, body())
    assert opened.status_code == 202, opened.text
    assert opened.json()["purchase_id"].startswith("rp_")
    normal = await client.post(REAP_DOOR, body())
    assert normal.status_code == 202 and normal.json()["purchase_id"] == opened.json()["purchase_id"]
    return normal.json()


def _turn_reap_create_off(monkeypatch, how: str) -> None:
    monkeypatch.setenv("REAP_AGENTIC_CREATE_ENABLED" if how == "create_off" else "REAP_AGENTIC_ENABLED", "0")


async def _all_rows() -> Dict[str, Any]:
    tables = _WRITTEN_TABLES + ("reap_agentic_purchases", "reap_agentic_buyer_refs")
    return {t: sorted((sorted(dict(r).items()) for r in await database.fetch_all(f"SELECT * FROM {t}")), key=repr)
            for t in tables}


@pytest.mark.parametrize("how", ["create_off", "rail_off"])
@pytest.mark.parametrize("path", ["replay", "lost_race"])
async def test_a_reap_retry_handed_off_while_reap_create_is_off_replays_the_purchase(
        client, stubs, reap_door_open, monkeypatch, how, path):
    normal = await _open_reap_purchase_on_its_own_door(client, monkeypatch)
    _turn_reap_create_off(monkeypatch, how)
    monkeypatch.setattr(reap_routes, "start_reap_purchase", _REAL_START_REAP)
    lookups = []
    if path == "lost_race":
        # The door's own lookup misses the key (a concurrent request is still writing it), the router
        # sends the attempt to the other rail, and that rail's key claim loses to the Reap purchase.
        real_lookup = reap_routes._replayed_purchase_id

        async def _missed_once(**kwargs):
            lookups.append(kwargs["idempotency_key"])
            return None if len(lookups) == 1 else await real_lookup(**kwargs)

        monkeypatch.setattr(reap_routes, "_replayed_purchase_id", _missed_once)
    before = await _all_rows()

    resp = await client.post(BASE, body())

    assert resp.status_code == 202, resp.text
    assert resp.json() == normal, "the same answer the Reap door's own replay gives"
    assert await _all_rows() == before
    if path == "lost_race":
        # door lookup (missed), the A2A key claim's re-read (the Reap winner), the Reap route's replay
        assert lookups == ["key-1"] * 3 and stubs.catalog, "precondition: the race path ran"


@pytest.mark.parametrize("how", ["create_off", "rail_off"])
async def test_a_new_attempt_handed_to_reap_while_its_create_is_off_is_still_refused(
        client, stubs, reap_door_open, monkeypatch, how):
    await _open_reap_purchase_on_its_own_door(client, monkeypatch)
    _turn_reap_create_off(monkeypatch, how)
    monkeypatch.setattr(reap_routes, "start_reap_purchase", _REAL_START_REAP)
    before = await _all_rows()
    resp = await client.post(BASE, body(idempotency_key="key-new", payment_preference={"rail": "reap"}))
    assert resp.status_code == 404 and "not_available_on_this_rail" in resp.text, resp.text
    assert await _all_rows() == before


async def test_the_reap_door_names_a_purchase_its_key_opened_on_the_other_rail_while_reap_create_is_off(
        client, stubs, reap_door_open, monkeypatch):
    pid = (await client.post(BASE, body())).json()["purchase_id"]
    monkeypatch.setenv("REAP_AGENTIC_CREATE_ENABLED", "0")
    resp = await client.post(REAP_DOOR, body())
    assert resp.status_code == 409 and "opened_on_another_rail" in resp.text and pid in resp.text, resp.text
    assert await _count("reap_agentic_purchases") == 0


# ── S-29 P2-1: the lookup that picks the buyer's hash cannot answer ──────────────────────────
# With the dedicated key mounted, every purchase route resolves the buyer's hash with one lookup
# (dedicated hash, or the legacy one for a buyer with older rows). When that lookup fails, the route
# answers a retryable 503 and writes nothing: either guess would miss the buyer's idempotency key,
# and the retry could open a second purchase under the other hash.

_S29_DEDICATED = "dedicated-test-key"
_S29_LEGACY = "legacy-copy-test-key"


def _s29_hash(key: str, raw: str) -> str:
    import hashlib
    import hmac

    return hmac.new(key.encode(), raw.encode(), hashlib.sha256).hexdigest()


@pytest.fixture
async def s29_tables():
    """Every owner-keyed table the lookup reads. Prod creates `buyer_identity_links` from the model
    metadata at boot; this file's schema step does not, so a real lookup here would fail on it."""
    from sqlalchemy.schema import CreateTable

    from db.buyer_vault import buyer_identity_links

    await database.execute(CreateTable(buyer_identity_links, if_not_exists=True))


@pytest.fixture
def s29_mounted(monkeypatch, s29_tables):
    """After the mount: the dedicated key, the legacy copy, and a token key that has rotated away."""
    monkeypatch.setenv("BUYER_IDENTITY_LINK_SECRET", _S29_DEDICATED)
    monkeypatch.setenv("BUYER_IDENTITY_LINK_LEGACY_SECRET", _S29_LEGACY)
    monkeypatch.setenv("CHECKOUT_TOKEN_SECRET", "rotated-token-test-key")
    monkeypatch.delenv("BUYER_IDENTITY_LINK_LEGACY_READ", raising=False)


@pytest.fixture
def s29_lookup(monkeypatch):
    """`down()` makes the lookup fail the way a busy database does; `up()` restores the real one."""
    import db.buyer_vault as buyer_vault

    real = buyer_vault._owner_rows_exist
    calls = []

    async def _timeout(agent_id, ref_hash):
        calls.append((agent_id, ref_hash))
        raise RuntimeError("canceling statement due to statement timeout")

    class _Switch:
        def down(self):
            monkeypatch.setattr(buyer_vault, "_owner_rows_exist", _timeout)

        def up(self):
            monkeypatch.setattr(buyer_vault, "_owner_rows_exist", real)

    _Switch.calls = calls
    return _Switch()


def _assert_retryable_503(resp):
    assert resp.status_code == 503, resp.text
    assert resp.headers.get("retry-after") == "1"
    assert "TEMPORARY_UNAVAILABLE" in resp.text


async def test_a_failed_hash_lookup_is_a_503_that_writes_nothing_and_the_retry_opens_one_purchase(
        client, stubs, s29_mounted, s29_lookup):
    """A buyer first seen after the mount (P2-1's case): the old code answered the legacy hash here."""
    s29_lookup.down()
    for _ in range(2):
        _assert_retryable_503(await client.post(BASE, body()))
    await _nothing_written()
    assert stubs.catalog == [] and stubs.clicks == [] and stubs.reap == []
    assert len(s29_lookup.calls) == 2

    s29_lookup.up()
    first = await client.post(BASE, body())
    assert first.status_code == 202, first.text
    again = await client.post(BASE, body())
    assert again.status_code == 202 and again.json()["purchase_id"] == first.json()["purchase_id"]
    assert await _count("a2a_rail_purchases") == 1 and await _count("agent_purchases") == 1
    row = await a2a_ledger.get_purchase_internal(first.json()["purchase_id"])
    assert row["agent_user_ref_hash"] == _s29_hash(_S29_DEDICATED, USER_REF)
    key = await database.fetch_one(
        "SELECT agent_user_ref_hash FROM reap_agentic_purchase_keys WHERE idempotency_key = 'key-1'")
    assert key["agent_user_ref_hash"] == _s29_hash(_S29_DEDICATED, USER_REF)


async def test_a_buyer_with_a_pre_mount_purchase_gets_a_503_then_replays_it_under_the_legacy_hash(
        client, stubs, monkeypatch, s29_tables, s29_lookup):
    """Before the mount the token key holds the old value; ops copies it into the legacy variable,
    mounts the dedicated key, then rotates the token key. The buyer's retry still finds its key."""
    for name in ("BUYER_IDENTITY_LINK_SECRET", "BUYER_IDENTITY_LINK_LEGACY_SECRET", "BUYER_ACTION_TOKEN_SECRET",
                 "AGENT_CHECKOUT_TOKEN_SECRET", "BUYER_IDENTITY_LINK_LEGACY_READ"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CHECKOUT_TOKEN_SECRET", _S29_LEGACY)
    original = await client.post(BASE, body())
    assert original.status_code == 202, original.text
    pid = original.json()["purchase_id"]
    assert (await a2a_ledger.get_purchase_internal(pid))["agent_user_ref_hash"] == _s29_hash(_S29_LEGACY, USER_REF)

    monkeypatch.setenv("BUYER_IDENTITY_LINK_LEGACY_SECRET", _S29_LEGACY)
    monkeypatch.setenv("BUYER_IDENTITY_LINK_SECRET", _S29_DEDICATED)
    monkeypatch.setenv("CHECKOUT_TOKEN_SECRET", "rotated-token-test-key")

    s29_lookup.down()
    _assert_retryable_503(await client.post(BASE, body()))
    _assert_retryable_503(await client.get(BASE))
    assert await _count("a2a_rail_purchases") == 1 and len(stubs.clicks) == 1

    s29_lookup.up()
    again = await client.post(BASE, body())
    assert again.status_code == 202 and again.json()["purchase_id"] == pid
    listed = await client.get(BASE)
    assert listed.status_code == 200 and [p["rail_purchase_id"] for p in listed.json()["purchases"]] == [pid]
    assert await _count("a2a_rail_purchases") == 1 and len(stubs.clicks) == 1


@pytest.mark.parametrize(
    "method,path",
    [
        ("post", BASE),
        ("get", BASE),
        ("get", f"{BASE}/ap_0123456789abcdef01234567"),
        ("post", "/agent/v2/commerce/reap/purchases"),
        ("post", "/agent/v2/commerce/reap/purchases/recover"),
        ("post", "/agent/v2/commerce/reap/purchases/rp_0123456789abcdef01234567/resume"),
        ("get", "/agent/v2/commerce/reap/purchases"),
        ("get", "/agent/v2/commerce/reap/purchases/rp_0123456789abcdef01234567"),
    ],
    ids=["create", "list", "get", "reap-create", "reap-recover", "reap-resume", "reap-list", "reap-get"],
)
async def test_every_purchase_route_answers_503_when_the_hash_lookup_fails(
        client, stubs, reap_door_open, s29_mounted, s29_lookup, method, path):
    s29_lookup.down()
    resp = await (client.post(path, body()) if method == "post" else client.get(path))
    _assert_retryable_503(resp)
    assert s29_lookup.calls, "the route never reached the lookup"
    await _nothing_written()
    assert await _count("reap_agentic_purchases") == 0
    assert stubs.catalog == [] and stubs.clicks == []


@pytest.mark.parametrize(
    "mount",
    [
        {"BUYER_IDENTITY_LINK_SECRET": "same-value-test-key", "BUYER_IDENTITY_LINK_LEGACY_SECRET": "same-value-test-key"},
        {"BUYER_IDENTITY_LINK_LEGACY_SECRET": "a-wrong-copy-test-key"},
    ],
    ids=["new-key-equal-to-the-copy", "wrong-copy-alone"],
)
async def test_a_misconfigured_mount_keeps_a_pre_mount_buyer_on_todays_hash(client, stubs, monkeypatch, s29_tables, mount):
    """S-29b N-1. Each mistake at mount time used to (or could) move existing buyers onto a new hash,
    so a retry missed its idempotency key. Now the buyer's retry replays its original purchase."""
    for name in ("BUYER_IDENTITY_LINK_SECRET", "BUYER_IDENTITY_LINK_LEGACY_SECRET", "BUYER_ACTION_TOKEN_SECRET",
                 "AGENT_CHECKOUT_TOKEN_SECRET", "BUYER_IDENTITY_LINK_LEGACY_READ"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CHECKOUT_TOKEN_SECRET", _S29_LEGACY)
    original = await client.post(BASE, body())
    assert original.status_code == 202, original.text
    pid = original.json()["purchase_id"]

    for name, value in mount.items():
        monkeypatch.setenv(name, value)
    again = await client.post(BASE, body())
    assert again.status_code == 202 and again.json()["purchase_id"] == pid, again.text
    assert await _count("a2a_rail_purchases") == 1 and len(stubs.clicks) == 1
    assert (await a2a_ledger.get_purchase_internal(pid))["agent_user_ref_hash"] == _s29_hash(_S29_LEGACY, USER_REF)


async def _s29_owner_hashes() -> set:
    """Every (table, owner hash) the create route writes: a 503 must leave every one of them alone."""
    found = set()
    for table in _WRITTEN_TABLES:
        for r in await database.fetch_all(f"SELECT agent_user_ref_hash FROM {table}"):
            found.add((table, r["agent_user_ref_hash"]))
    return found


def _assert_misconfigured_503(resp):
    """The copy missing with the window open: the same 503 code and shape, a config-fault message."""
    assert resp.status_code == 503, resp.text
    assert resp.headers.get("retry-after") == "30"
    assert "TEMPORARY_UNAVAILABLE" in resp.text
    assert "Buyer identity hash key configuration refused: the legacy key copy is missing" in resp.text
    assert "database busy" not in resp.text


async def test_the_new_key_without_the_copy_is_a_503_that_writes_nothing(client, stubs, monkeypatch, s29_tables):
    """Step 4 before step 2 (the new key mounted, no copy): every buyer gets a retryable 503 and no
    row is written under any hash, instead of silently guessing. Mounting the copy is the fix."""
    for name in ("BUYER_IDENTITY_LINK_SECRET", "BUYER_IDENTITY_LINK_LEGACY_SECRET", "BUYER_ACTION_TOKEN_SECRET",
                 "AGENT_CHECKOUT_TOKEN_SECRET", "BUYER_IDENTITY_LINK_LEGACY_READ"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CHECKOUT_TOKEN_SECRET", _S29_LEGACY)
    pid = (await client.post(BASE, body())).json()["purchase_id"]
    counts, before = await _written_counts(), await _s29_owner_hashes()

    monkeypatch.setenv("BUYER_IDENTITY_LINK_SECRET", _S29_DEDICATED)
    _assert_misconfigured_503(await client.post(BASE, body()))
    CALLER.agent_user_ref = "post-mount-user-placeholder"
    _assert_misconfigured_503(await client.post(BASE, body()))
    await _nothing_written(since=counts)
    assert len(stubs.clicks) == 1 and await _s29_owner_hashes() == before

    monkeypatch.setenv("BUYER_IDENTITY_LINK_LEGACY_SECRET", _S29_LEGACY)  # the fix: mount the copy
    CALLER.agent_user_ref = USER_REF
    again = await client.post(BASE, body())
    assert again.status_code == 202 and again.json()["purchase_id"] == pid
    await _nothing_written(since=counts)


async def test_removing_the_copy_after_the_rotation_is_a_503_and_only_remounting_it_keeps_every_buyer(
        client, stubs, monkeypatch, s29_tables):
    """S-29c. After the rotation, a fallback for a missing copy would be the ROTATED token key:
    every buyer, pre- and post-mount, would move onto a new hash. Instead: 503, nothing written,
    no new hash. Re-mounting the copy is the ONLY remedy: every buyer replays its own purchase.
    Closing the window is not one: the pre-mount buyer then misses its idempotency key and its
    history (nothing rehashes its rows), so its retry opens a SECOND purchase."""
    for name in ("BUYER_IDENTITY_LINK_SECRET", "BUYER_IDENTITY_LINK_LEGACY_SECRET", "BUYER_ACTION_TOKEN_SECRET",
                 "AGENT_CHECKOUT_TOKEN_SECRET", "BUYER_IDENTITY_LINK_LEGACY_READ"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CHECKOUT_TOKEN_SECRET", _S29_LEGACY)
    pre_pid = (await client.post(BASE, body())).json()["purchase_id"]  # a pre-mount buyer

    monkeypatch.setenv("BUYER_IDENTITY_LINK_LEGACY_SECRET", _S29_LEGACY)  # steps 2-5
    monkeypatch.setenv("BUYER_IDENTITY_LINK_SECRET", _S29_DEDICATED)
    post_ref = "post-mount-user-placeholder"
    CALLER.agent_user_ref = post_ref
    post = await client.post(BASE, body())
    assert post.status_code == 202, post.text
    post_pid = post.json()["purchase_id"]
    monkeypatch.setenv("CHECKOUT_TOKEN_SECRET", "rotated-token-test-key")  # step 6
    counts, before = await _written_counts(), await _s29_owner_hashes()
    assert {h for _t, h in before} == {_s29_hash(_S29_LEGACY, USER_REF), _s29_hash(_S29_DEDICATED, post_ref)}

    monkeypatch.delenv("BUYER_IDENTITY_LINK_LEGACY_SECRET")  # the copy removed, window still open
    for ref in (USER_REF, post_ref, "new-user-placeholder"):
        CALLER.agent_user_ref = ref
        _assert_misconfigured_503(await client.post(BASE, body()))
        _assert_misconfigured_503(await client.get(BASE))
    await _nothing_written(since=counts)
    assert len(stubs.clicks) == 2 and await _s29_owner_hashes() == before

    monkeypatch.setenv("BUYER_IDENTITY_LINK_LEGACY_SECRET", _S29_LEGACY)  # the remedy: mount the copy again
    for ref, pid in ((USER_REF, pre_pid), (post_ref, post_pid)):
        CALLER.agent_user_ref = ref
        again = await client.post(BASE, body())
        assert again.status_code == 202 and again.json()["purchase_id"] == pid, again.text
    await _nothing_written(since=counts)
    assert len(stubs.clicks) == 2 and await _s29_owner_hashes() == before

    # NOT a remedy: the copy removed again and the window closed. The post-mount buyer is fine, the
    # pre-mount buyer is cut off from its rows: no history, and its retry is a second purchase.
    monkeypatch.delenv("BUYER_IDENTITY_LINK_LEGACY_SECRET")
    monkeypatch.setenv("BUYER_IDENTITY_LINK_LEGACY_READ", "off")
    CALLER.agent_user_ref = post_ref
    again = await client.post(BASE, body())
    assert again.status_code == 202 and again.json()["purchase_id"] == post_pid
    CALLER.agent_user_ref = USER_REF
    listed = await client.get(BASE)
    assert listed.status_code == 200 and listed.json()["purchases"] == []
    split = await client.post(BASE, body())
    assert split.status_code == 202 and split.json()["purchase_id"] not in (pre_pid, post_pid)
    assert await _count("a2a_rail_purchases") == 3 and len(stubs.clicks) == 3


# ── ADR-030 D11: the token rail's agent runs only where the run condition holds (step 2b, PR C) ──


class _RunConditionReads:
    """Stand-ins for the two record reads (the readers' own suites own what they read), recording
    every call. `fact` and `clear` are the answers."""

    def __init__(self, monkeypatch, *, fact: Optional[bool] = True, clear: Optional[bool] = True):
        import db.merchant_agent_checkout_facts as checkout_facts
        import db.partner_agent_merchant_blocks as agent_blocks

        self.fact, self.clear, self.calls = fact, clear, []

        async def _fact(domain):
            self.calls.append(("fact", domain))
            return self.fact

        async def _clear(rail, domain):
            self.calls.append(("clear", rail, domain))
            return self.clear

        monkeypatch.setattr(checkout_facts, "run_condition_answer", _fact)
        monkeypatch.setattr(agent_blocks, "clear_answer", _clear)


@pytest.mark.parametrize("unmet", ["no_fact", "open_block", "fact_unreadable", "block_unreadable"])
async def test_without_a_choice_a_merchant_failing_the_run_condition_goes_to_reap(client, stubs, monkeypatch, unmet):
    """A drop, not a refusal: the record is per rail, so the other partner may still take it (and applies
    its own filter there). The decision names the reason and the rule set that had it. A record that cannot
    be read is a drop at the door too: only the worker's relay waits one out."""
    monkeypatch.setenv(rail_router.PARTNER_AGENT_RUN_CONDITION_RAILS_ENV, "a2a")
    reads = _RunConditionReads(
        monkeypatch, fact={"no_fact": False, "fact_unreadable": None}.get(unmet, True),
        clear={"open_block": False, "block_unreadable": None}.get(unmet, True))
    resp = await client.post(BASE, body())
    assert resp.json() == {"handled_by": "reap"}
    assert stubs.reap_routing == [{
        "basis": "orchestrator_selected_rail", "dropped": {"a2a": "agent_run_condition_unmet"},
        "policy": rail_router.POLICY_VERSION_RUN_CONDITION, "market": "US",
    }]
    assert reads.calls[0] == ("fact", SHOP) and all(call[1] == "a2a" for call in reads.calls[1:])
    assert stubs.catalog == []
    await _nothing_written()


async def test_an_explicit_a2a_choice_failing_the_run_condition_is_the_same_404(client, stubs, monkeypatch):
    monkeypatch.setenv(rail_router.PARTNER_AGENT_RUN_CONDITION_RAILS_ENV, "a2a")
    _RunConditionReads(monkeypatch, fact=False)
    resp = await client.post(BASE, body(payment_preference={"rail": "a2a"}))
    assert resp.status_code == 404 and "not_available_on_this_rail" in resp.text
    for word in ("fact", "block", "protocol", "run_condition"):
        assert word not in resp.text
    assert stubs.reap == [] and stubs.catalog == []
    await _nothing_written()


async def test_a_merchant_meeting_the_run_condition_opens_on_the_token_rail(client, stubs, monkeypatch):
    monkeypatch.setenv(rail_router.PARTNER_AGENT_RUN_CONDITION_RAILS_ENV, "reap,a2a")
    reads = _RunConditionReads(monkeypatch)
    resp = await client.post(BASE, body())
    assert resp.status_code == 202 and resp.json()["rail"] == "a2a", resp.text
    assert reads.calls == [("fact", SHOP), ("clear", "a2a", SHOP)]
    parent = await database.fetch_one(
        "SELECT routing_plan FROM agent_purchases WHERE rail_purchase_id = :p", {"p": resp.json()["purchase_id"]})
    plan = json.loads(parent["routing_plan"]) if isinstance(parent["routing_plan"], str) else parent["routing_plan"]
    assert plan["policy"] == rail_router.POLICY_VERSION_RUN_CONDITION


@pytest.mark.parametrize("why", ["unset", "reap_only", "not_a_rail", "reap_chosen", "not_pilot",
                                 "worker_down", "variant_lane"])
async def test_the_run_condition_is_read_only_for_a_request_the_token_rail_would_take(client, stubs, monkeypatch, why):
    """So a create the filter cannot change pays for no read, and keeps its own drop reason."""
    monkeypatch.setenv(rail_router.PARTNER_AGENT_RUN_CONDITION_RAILS_ENV, "a2a")
    reads = _RunConditionReads(monkeypatch, fact=False, clear=False)
    b = body()
    if why == "unset":
        monkeypatch.delenv(rail_router.PARTNER_AGENT_RUN_CONDITION_RAILS_ENV)
    elif why == "reap_only":
        monkeypatch.setenv(rail_router.PARTNER_AGENT_RUN_CONDITION_RAILS_ENV, "reap")
    elif why == "not_a_rail":
        monkeypatch.setenv(rail_router.PARTNER_AGENT_RUN_CONDITION_RAILS_ENV, "all, A2A_RAIL")
    elif why == "reap_chosen":
        b = body(payment_preference={"rail": "reap"})
    elif why == "not_pilot":
        CALLER.agent_id = "agent_not_in_pilot"
    elif why == "worker_down":
        await database.execute("DELETE FROM a2a_rail_worker_heartbeat")
    else:
        b = body(item_source="reap_variant")
    resp = await client.post(BASE, b)
    assert reads.calls == []
    if why in ("unset", "reap_only", "not_a_rail"):
        assert resp.status_code == 202 and resp.json()["rail"] == "a2a", resp.text
        return
    assert resp.json() == {"handled_by": "reap"}
    assert stubs.reap_routing[0]["dropped"]["a2a"] != "agent_run_condition_unmet"


# ── the merchant list gives way to the run condition (owner decision 2026-12-11: any store that supports UCP) ──


@pytest.mark.parametrize("merchants", ["", "other.example:SG", f"{SHOP}:SG"])
@pytest.mark.parametrize("preferred", [None, "a2a"])
async def test_with_the_run_condition_on_a_merchant_off_the_list_opens_on_its_published_checkout(
        client, stubs, monkeypatch, merchants, preferred):
    """The hand-kept list is not read while the merchant's own published checkout is the gate: a merchant on
    no list, or listed for another market only, opens on the token rail when its fact holds."""
    monkeypatch.setenv(rail_router.PARTNER_AGENT_RUN_CONDITION_RAILS_ENV, "a2a")
    monkeypatch.setenv(rail_router.A2A_RAIL_MERCHANTS_ENV, merchants)
    reads = _RunConditionReads(monkeypatch)
    b = body(payment_preference={"rail": preferred}) if preferred else body()
    resp = await client.post(BASE, b)
    assert resp.status_code == 202 and resp.json()["rail"] == "a2a", resp.text
    assert reads.calls == [("fact", SHOP), ("clear", "a2a", SHOP)]
    parent = await database.fetch_one(
        "SELECT routing_plan FROM agent_purchases WHERE rail_purchase_id = :p", {"p": resp.json()["purchase_id"]})
    plan = json.loads(parent["routing_plan"]) if isinstance(parent["routing_plan"], str) else parent["routing_plan"]
    assert plan["policy"] == rail_router.POLICY_VERSION_RUN_CONDITION
    assert plan["basis"] == ("buyer_selected_rail" if preferred else "orchestrator_selected_rail")


@pytest.mark.parametrize("unmet", ["no_fact", "open_block", "fact_unreadable"])
async def test_with_the_run_condition_on_a_merchant_off_the_list_is_dropped_by_its_fact_not_the_list(
        client, stubs, monkeypatch, unmet):
    monkeypatch.setenv(rail_router.PARTNER_AGENT_RUN_CONDITION_RAILS_ENV, "a2a")
    monkeypatch.setenv(rail_router.A2A_RAIL_MERCHANTS_ENV, "")
    _RunConditionReads(monkeypatch, fact={"no_fact": False, "fact_unreadable": None}.get(unmet, True),
                       clear=False if unmet == "open_block" else True)
    resp = await client.post(BASE, body())
    assert resp.json() == {"handled_by": "reap"}
    assert stubs.reap_routing[0]["dropped"] == {"a2a": "agent_run_condition_unmet"}
    pinned = await client.post(BASE, body(idempotency_key="key-pinned", payment_preference={"rail": "a2a"}))
    assert pinned.status_code == 404 and "not_available_on_this_rail" in pinned.text
    assert stubs.catalog == []


@pytest.mark.parametrize("rails", [None, "reap", "all, A2A_RAIL"])
async def test_with_the_run_condition_off_for_the_token_rail_the_list_still_decides(client, stubs, monkeypatch, rails):
    """Off (today's prod): exactly as before, and nothing is read for the fact."""
    if rails is None:
        monkeypatch.delenv(rail_router.PARTNER_AGENT_RUN_CONDITION_RAILS_ENV, raising=False)
    else:
        monkeypatch.setenv(rail_router.PARTNER_AGENT_RUN_CONDITION_RAILS_ENV, rails)
    monkeypatch.setenv(rail_router.A2A_RAIL_MERCHANTS_ENV, f"{SHOP}:SG")
    reads = _RunConditionReads(monkeypatch)
    resp = await client.post(BASE, body())
    assert resp.json() == {"handled_by": "reap"}
    assert stubs.reap_routing[0]["dropped"] == {"a2a": "merchant_not_proven"}
    assert reads.calls == []


async def test_a_retry_of_an_open_token_rail_purchase_is_never_refused_by_the_run_condition(client, stubs, monkeypatch):
    first = await client.post(BASE, body())
    assert first.status_code == 202 and first.json()["rail"] == "a2a"
    monkeypatch.setenv(rail_router.PARTNER_AGENT_RUN_CONDITION_RAILS_ENV, "a2a")
    reads = _RunConditionReads(monkeypatch, fact=False, clear=False)
    again = await client.post(BASE, body())
    assert again.status_code == 202 and again.json()["purchase_id"] == first.json()["purchase_id"]
    assert reads.calls == [] and stubs.reap == []


async def test_the_token_rails_run_condition_is_read_by_the_host_the_request_names(client, stubs, monkeypatch):
    monkeypatch.setenv(rail_router.PARTNER_AGENT_RUN_CONDITION_RAILS_ENV, "a2a")
    reads = _RunConditionReads(monkeypatch)
    resp = await client.post(BASE, body(merchant_domain="WWW." + SHOP.upper()))
    assert resp.status_code == 202, resp.text
    assert reads.calls == [("fact", "www." + SHOP), ("clear", "a2a", "www." + SHOP)]


@pytest.mark.parametrize("unmet", ["no_fact", "open_block"])
async def test_with_both_rails_listed_a_merchant_failing_both_is_reaps_409(
        client, stubs, reap_door_open, monkeypatch, unmet):
    """No choice: the token rail is dropped, the request goes to Reap, and Reap's own filter refuses it
    with the lane's existing code. Both rails ask about the same host; nothing is written."""
    monkeypatch.setattr(reap_routes, "start_reap_purchase", _REAL_START_REAP)
    monkeypatch.setenv(rail_router.PARTNER_AGENT_RUN_CONDITION_RAILS_ENV, "reap,a2a")
    reads = _RunConditionReads(monkeypatch, fact=unmet != "no_fact", clear=unmet != "open_block")
    resp = await client.post(BASE, body())
    assert resp.status_code == 409 and "merchant_not_eligible" in resp.text, resp.text
    for word in ("fact", "block", "protocol", "run_condition"):
        assert word not in resp.text
    per_rail = {"no_fact": lambda rail: [("fact", SHOP)],
                "open_block": lambda rail: [("fact", SHOP), ("clear", rail, SHOP)]}[unmet]
    assert reads.calls == per_rail("a2a") + per_rail("reap")
    assert stubs.catalog == [] and await _count("reap_agentic_purchases") == 0
    await _nothing_written()


async def test_with_both_rails_listed_a_retry_of_an_open_reap_purchase_reads_nothing(
        client, stubs, reap_door_open, monkeypatch):
    """Create only, through the rail-neutral door: an rp_ key is replayed by the Reap route before either
    rail's filter could read."""
    await database.execute(
        "INSERT INTO reap_agentic_buyer_refs (buyer_id, reap_buyer_ref, consent_version, consented_at) "
        "VALUES ('buyer_replay', 'bref_replay', 'terms-2026-10', CURRENT_TIMESTAMP)")

    async def _buyer(**kwargs):
        return "buyer_replay"

    async def _bref(buyer_id, **kwargs):
        return "bref_replay"

    async def _click(click):
        return None

    # The buyer identity is the Reap route's own business (its tests own the minting and the link read).
    monkeypatch.setattr(reap_routes, "_buyer_id_for", _buyer)
    monkeypatch.setattr(reap_routes, "_linked_buyer_id", _buyer)
    monkeypatch.setattr(reap_routes, "_reap_buyer_ref", _bref)
    monkeypatch.setattr(reap_routes, "issue_click", _click)
    monkeypatch.setattr(reap_routes, "start_reap_purchase", _REAL_START_REAP)
    opened = await client.post("/agent/v2/commerce/reap/purchases", body())
    assert opened.status_code == 202 and opened.json()["purchase_id"].startswith("rp_"), opened.text
    monkeypatch.setenv(rail_router.PARTNER_AGENT_RUN_CONDITION_RAILS_ENV, "reap,a2a")
    reads = _RunConditionReads(monkeypatch, fact=False, clear=False)
    again = await client.post(BASE, body())
    assert again.status_code == 202 and again.json()["purchase_id"] == opened.json()["purchase_id"], again.text
    assert reads.calls == [] and await _count("a2a_rail_purchases") == 0


# ── a retry while the door is dark ───────────────────────────────────────────────────────────
# The door's own dials (the orchestrator and the ledger) are read first and answered AFTER the key
# lookup. A same-key same-body retry of the caller's own purchase replays it, read-only, with the
# answer it gets while the door is on; a changed body under the caller's own key is the same 409 that
# names it. Everything else is the dark door's one 404, so a dark door is still no probe.

#: The REAL Reap create, captured at import, before the autouse `stubs` fixture swaps the door's
#: hand-off for a recorder: a Reap replay with the door on is answered by it.
_REAL_REAP_CREATE = reap_routes.start_reap_purchase
_REAP_CREATE_PATH = "/agent/v2/commerce/reap/purchases"


def _wire(resp) -> tuple:
    """What a caller can tell apart: the status and the body, less the per-request envelope metadata."""
    out = resp.json()
    if isinstance(out, dict):
        out.pop("metadata", None)
    return resp.status_code, out


def _assert_dark(resp) -> None:
    """The dark door's one answer (`_dark()`, through the app's error envelope), and nothing more."""
    status, out = _wire(resp)
    assert status == 404, resp.text
    assert set(out) == {"status", "error", "detail"} and out["detail"] == {"error": "not_available"}, resp.text
    assert (out["error"]["code"], out["error"]["message"], out["error"]["details"]) == (
        "PRODUCT_NOT_FOUND", "not_available", {"error": "not_available"}), resp.text


def _door_dark(monkeypatch, dial: str) -> None:
    monkeypatch.delenv(
        rail_router.PAYMENT_ORCHESTRATOR_ENABLED_ENV if dial == "orchestrator" else purchases.AGENT_PURCHASE_LEDGER_ENABLED_ENV)


async def _every_row() -> Dict[str, Any]:
    """Every row of every table a create, a replay or a consent write could touch."""
    tables = _TABLES + ("reap_agentic_purchases",)
    return {t: sorted((sorted(dict(r).items()) for r in await database.fetch_all(f"SELECT * FROM {t}")), key=repr)
            for t in tables}


def _body_hash(b: Dict[str, Any]) -> str:
    """The door's fingerprint of `b` (the Reap route's, byte for byte)."""
    req = unified_routes.CreatePurchaseRequest.model_validate(b)
    return reap_routes._request_hash(
        merchant_domain=SHOP, product_key="pk_1", variant_key=None, quantity=int(req.quantity), email=EMAIL,
        shipping_address=reap_routes._buyer_address_for_client(req.buyer), return_url=reap_routes._default_return_url(),
        item_source="cart_link", expected_unit_price_minor=req.expected_unit_price_minor,
        expected_currency=req.expected_currency)


def _money_less(b: Dict[str, Any]) -> Dict[str, Any]:
    b.pop("expected_unit_price_minor"), b.pop("expected_currency")
    return b


async def _open_on(rail: str, client, monkeypatch) -> str:
    """Open the caller's purchase under `body()`'s key on `rail`, with the door on; returns its id."""
    if rail == "a2a":
        opened = await client.post(BASE, body())
    else:
        for name, value in (("REAP_AGENTIC_ENABLED", "1"), ("REAP_AGENTIC_CREATE_ENABLED", "1"),
                            ("REAP_AGENTIC_CART_LINK_ENABLED", "1"), ("REAP_AGENTIC_PILOT_SCOPE", "unrestricted"),
                            ("REAP_API_BASE_URL", "https://reap.test"), ("REAP_API_KEY", "reap_test_key")):
            monkeypatch.setenv(name, value)
        await database.execute(
            "INSERT INTO reap_agentic_buyer_refs (buyer_id, reap_buyer_ref, consent_version, consented_at) "
            "VALUES ('buyer_dark', 'bref_dark', 'terms-2026-10', CURRENT_TIMESTAMP)")

        async def _buyer(**kwargs):
            return "buyer_dark"

        async def _bref(buyer_id, **kwargs):
            return "bref_dark"

        async def _click(click):
            return None

        monkeypatch.setattr(reap_routes, "_buyer_id_for", _buyer)
        monkeypatch.setattr(reap_routes, "_linked_buyer_id", _buyer)  # a replay's read of the same buyer
        monkeypatch.setattr(reap_routes, "_reap_buyer_ref", _bref)
        monkeypatch.setattr(reap_routes, "issue_click", _click)
        # The door hands a Reap key to the REAL Reap route, which replays it while the door is on.
        monkeypatch.setattr(reap_routes, "start_reap_purchase", _REAL_REAP_CREATE)
        opened = await client.post(_REAP_CREATE_PATH, body())
    assert opened.status_code == 202, opened.text
    pid = opened.json()["purchase_id"]
    assert pid.startswith("ap_" if rail == "a2a" else "rp_")
    return pid


async def _post_raw(content: bytes):
    transport = httpx.ASGITransport(app=app)
    async with _REAL_ASYNC_CLIENT(transport=transport, base_url="http://test") as http:
        return await http.post(BASE, content=content, headers={"content-type": "application/json"})


@pytest.mark.parametrize("dial", ["orchestrator", "ledger"])
@pytest.mark.parametrize("rail", ["a2a", "reap"])
@pytest.mark.parametrize("money", ["shown", "money_less_legacy"])
async def test_a_retry_while_the_door_is_dark_replays_the_callers_purchase_and_writes_nothing(
        client, stubs, monkeypatch, dial, rail, money):
    pid = await _open_on(rail, client, monkeypatch)
    retry = body()
    if money == "money_less_legacy":
        # A key opened before the money pair was required: its fingerprint is the money-less one.
        retry = _money_less(retry)
        await database.execute("UPDATE reap_agentic_purchase_keys SET request_hash = :r WHERE purchase_id = :p",
                               {"r": _body_hash(retry), "p": pid})
    normal = await client.post(BASE, retry)
    assert normal.status_code == 202 and normal.json()["purchase_id"] == pid, normal.text
    seen = (len(stubs.catalog), len(stubs.clicks), len(stubs.reap))
    before = await _every_row()

    _door_dark(monkeypatch, dial)
    resp = await client.post(BASE, retry)

    assert resp.status_code == 202, resp.text
    assert _wire(resp) == _wire(normal), "the answer a retry gets with the door on"
    assert await _every_row() == before
    assert (len(stubs.catalog), len(stubs.clicks), len(stubs.reap)) == seen


@pytest.mark.parametrize("dial", ["orchestrator", "ledger"])
@pytest.mark.parametrize("reap", ["on", "create_off", "rail_off"])
async def test_a_reap_retry_while_the_door_is_dark_records_no_consent_whatever_reaps_dials(
        client, stubs, monkeypatch, dial, reap):
    """With the door on, a Reap replay rewrites the buyer's consent tag. Dark, it is a read: a newer
    consent version under the same key and fingerprint replays, and the tag is not touched."""
    pid = await _open_on("reap", client, monkeypatch)
    normal = await client.post(BASE, body())
    assert normal.status_code == 202 and normal.json()["purchase_id"] == pid, normal.text
    if reap == "create_off":
        monkeypatch.setenv("REAP_AGENTIC_CREATE_ENABLED", "0")
    elif reap == "rail_off":
        monkeypatch.setenv("REAP_AGENTIC_ENABLED", "0")
    before = await _every_row()

    _door_dark(monkeypatch, dial)
    retry = body()
    retry["buyer"]["consent_version"] = "terms-2026-11"
    resp = await client.post(BASE, retry)

    assert resp.status_code == 202 and _wire(resp) == _wire(normal), resp.text
    assert await _every_row() == before
    tag = await database.fetch_one("SELECT consent_version FROM reap_agentic_buyer_refs WHERE buyer_id = 'buyer_dark'")
    assert tag["consent_version"] == "terms-2026-10"


@pytest.mark.parametrize("dial", ["orchestrator", "ledger"])
@pytest.mark.parametrize("rail", ["a2a", "reap"])
async def test_a_changed_body_under_the_callers_key_while_the_door_is_dark_is_the_conflict_naming_it(
        client, stubs, monkeypatch, dial, rail):
    pid = await _open_on(rail, client, monkeypatch)
    normal = await client.post(BASE, body(quantity=2))
    assert normal.status_code == 409 and normal.json()["detail"] == {
        "error": "idempotency_conflict", "purchase_id": pid, "rail": rail}, normal.text
    before = await _every_row()

    _door_dark(monkeypatch, dial)
    resp = await client.post(BASE, body(quantity=2))

    assert _wire(resp) == _wire(normal), resp.text
    assert await _every_row() == before


_DARK_CASES = [
    "new_key", "new_key_explicit_rail", "money_less_new_key", "other_buyer_same_body", "other_buyer_changed_body",
    "not_json", "not_an_object", "invalid_body", "no_end_user", "no_consent", "tombstone_same_body",
    "tombstone_changed_body", "retirement_marker", "key_without_a_visible_purchase",
]


@pytest.mark.parametrize("dial", ["orchestrator", "ledger"])
@pytest.mark.parametrize("rail", ["a2a", "reap"])
@pytest.mark.parametrize("case", _DARK_CASES)
async def test_anything_but_the_callers_own_replay_or_conflict_is_the_dark_404_while_the_door_is_dark(
        client, stubs, monkeypatch, dial, rail, case):
    pid = await _open_on(rail, client, monkeypatch)
    owner = hash_agent_user_ref(USER_REF)
    b: Any = body()
    if case == "new_key":
        b = body(idempotency_key="key-new")
    elif case == "new_key_explicit_rail":
        b = body(idempotency_key="key-new", payment_preference={"rail": rail})
    elif case == "money_less_new_key":
        b = _money_less(body(idempotency_key="key-new"))
    elif case in ("other_buyer_same_body", "other_buyer_changed_body"):
        # Another end user's key with the same name: never this caller's purchase.
        CALLER.agent_user_ref = "user-grace"
        b = body() if case == "other_buyer_same_body" else body(quantity=2)
    elif case == "invalid_body":
        b = body(quantity=0)
    elif case == "no_end_user":
        CALLER.agent_user_ref = None
    elif case == "no_consent":
        b["buyer"].pop("consent_version")
    elif case in ("tombstone_same_body", "tombstone_changed_body", "retirement_marker"):
        marker = "refused:attempt_retired:" + "a" * 32 if case == "retirement_marker" else "refused:merchant_not_eligible"
        await database.execute(
            "UPDATE reap_agentic_purchase_keys SET purchase_id = :m WHERE purchase_id = :p", {"m": marker, "p": pid})
        if case == "tombstone_changed_body":
            b = body(quantity=2)
    elif case == "key_without_a_visible_purchase":
        await database.execute(
            "INSERT INTO reap_agentic_purchase_keys (agent_id, agent_user_ref_hash, idempotency_key, purchase_id, "
            "request_hash) VALUES (:a, :h, 'key-ghost', :g, :r)",
            {"a": AGENT, "h": owner, "g": ("ap_" if rail == "a2a" else "rp_") + "f" * 24, "r": _body_hash(body())})
        b = body(idempotency_key="key-ghost")
    seen = (len(stubs.catalog), len(stubs.clicks), len(stubs.reap))
    before = await _every_row()

    _door_dark(monkeypatch, dial)
    if case == "not_json":
        resp = await _post_raw(b"{not json")
    elif case == "not_an_object":
        resp = await _post_raw(b"[1]")
    else:
        resp = await client.post(BASE, b)

    _assert_dark(resp)
    assert await _every_row() == before
    assert (len(stubs.catalog), len(stubs.clicks), len(stubs.reap)) == seen


# ── the pilot list compares the AUTHENTICATED key's agent, never a forwarded one ───────────────────────────────
#
# The gateway's own agent (routes/agent_auth: the default issuing voucher, on the service-agent floor) may name a partner
# through a signed X-Pivota-Issuing-Agent on the routes that adopt it (routes/agent_forwarded_owner). This route is not
# one of them: the purchase is the caller's, and A2A_RAIL_PILOT_AGENT_IDS is matched against that caller.

SERVICE_AGENT = "agent_982b1ea2df866206"  # routes.agent_auth._ISSUING_VOUCHER_AGENT_IDS_DEFAULT
FORWARD_SECRET = "test_pilot_forwarding_secret"


def _forwarded_for(agent_id: str, raw: bytes) -> Dict[str, str]:
    """A VALID request-bound v2 assertion naming `agent_id`, for exactly this request."""
    import hashlib
    import secrets
    import time

    from services.bound_issuing_assertion import sign_bound_issuing_agent_assertion
    payload = {"v": 2, "kind": "agent", "sub": agent_id, "op": "purchase.create", "ts": int(time.time()),
               "jti": secrets.token_urlsafe(18), "m": "POST", "p": BASE, "rid": None,
               "bh": hashlib.sha256(raw).hexdigest()}
    return {"X-Pivota-Issuing-Agent": sign_bound_issuing_agent_assertion(payload, FORWARD_SECRET)}


def _assert_the_header_is_valid_for(headers: Dict[str, str], raw: bytes) -> None:
    """Positive control: the header verifies, for exactly this request. A wrong field, clock or secret would make the route
    ignore it anyway, and the tests below would then prove nothing."""
    import hashlib

    from services.bound_issuing_assertion import verify_bound_issuing_agent_assertion
    verdict = verify_bound_issuing_agent_assertion(
        headers["X-Pivota-Issuing-Agent"], ops={"purchase.create"}, method="POST", path=BASE, resource_id=None,
        body_hash=hashlib.sha256(raw).hexdigest(), secret=FORWARD_SECRET)
    assert verdict.reason == "ok" and verdict.subject is not None and verdict.subject.agent_id == AGENT, verdict


async def _an_adopting_route_would_name(headers: Dict[str, str], raw: bytes, monkeypatch) -> Optional[str]:
    """The same header through the forwarded-owner resolver a route that DOES adopt uses: it names AGENT."""
    from starlette.requests import Request

    import routes.agent_forwarded_owner as forwarded
    from services import assertion_replay_guard

    async def active(agent_id, excluded):
        return agent_id if agent_id == AGENT and agent_id not in excluded else None
    monkeypatch.setattr(forwarded.ia, "_active_agent_id", active)
    assertion_replay_guard.reset_local_store()
    sent = {"done": False}

    async def receive():
        if sent["done"]:
            return {"type": "http.disconnect"}
        sent["done"] = True
        return {"type": "http.request", "body": raw, "more_body": False}
    scope = {"type": "http", "method": "POST", "path": BASE, "raw_path": BASE.encode(), "query_string": b"",
             "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
    agent_id, _op, reason = await forwarded.verify_bound_forwarded_subject(Request(scope, receive), ops=["purchase.create"])
    assert reason == "ok", reason
    return agent_id


async def _post_with(headers: Dict[str, str], raw: bytes):
    transport = httpx.ASGITransport(app=app)
    async with _REAL_ASYNC_CLIENT(transport=transport, base_url="http://test") as http:
        return await http.post(BASE, content=raw, headers={"content-type": "application/json", **headers})


@pytest.fixture
def forwarding_on(monkeypatch):
    monkeypatch.setenv("PARTNER_IDENTITY_FORWARDING_ENABLED", "1")
    monkeypatch.setenv("ISSUING_AGENT_ASSERTION_SECRET", FORWARD_SECRET)


def test_the_purchase_routes_never_adopt_a_forwarded_agent():
    """No dependency or import of the forwarded-owner machinery: the context is get_agent_context's, the key's agent. The
    tests below override get_agent_context, so its OWN source is pinned too: a change that made it adopt a forwarded agent
    fails here."""
    from routes import agent_auth
    own = inspect.getsource(agent_auth.get_agent_context)
    assert not any(word in own.lower() for word in ("issuing", "forward", "assertion")), "get_agent_context reads a forwarded agent"
    source = inspect.getsource(unified_routes)
    assert "agent_forwarded_owner" not in source and "forwarded_owner_context" not in source
    assert "X-Pivota-Issuing-Agent" not in source and "issuing_agent_assertion" not in source
    for route in unified_routes.router.routes:
        deps = {getattr(d.call, "__name__", "") for d in route.dependant.dependencies}
        assert "get_agent_context" in deps, route.path
        assert not any("forward" in name for name in deps), (route.path, deps)


async def test_a_service_key_naming_a_pilot_agent_in_a_signed_header_is_not_that_pilot(client, stubs, monkeypatch, forwarding_on):
    """The caller is the service agent, NOT on the pilot list; a valid assertion names an agent that IS. The rail says no:
    an explicit A2A choice is a 404, and nothing is opened under either agent."""
    monkeypatch.setenv(rail_router.A2A_RAIL_PILOT_AGENT_IDS_ENV, AGENT)
    CALLER.agent_id = SERVICE_AGENT

    async def alive(**_):  # the heartbeat is read only for a pilot agent: here it says yes, so ONLY the pilot list can refuse
        return True
    monkeypatch.setattr(unified_routes, "_a2a_worker_alive", alive)
    raw = json.dumps(body(payment_preference={"rail": "a2a"}), separators=(",", ":")).encode()
    headers = _forwarded_for(AGENT, raw)
    _assert_the_header_is_valid_for(headers, raw)
    resp = await _post_with(headers, raw)
    assert resp.status_code == 404 and "not_available_on_this_rail" in resp.text, resp.text
    await _nothing_written()
    # The same request with the CALLER on the list opens: the 404 above was the pilot list's.
    monkeypatch.setenv(rail_router.A2A_RAIL_PILOT_AGENT_IDS_ENV, SERVICE_AGENT)
    raw = json.dumps(body(payment_preference={"rail": "a2a"}, idempotency_key="key-2"), separators=(",", ":")).encode()
    assert (await _post_with(_forwarded_for(AGENT, raw), raw)).status_code == 202


async def test_a_pilot_purchase_made_with_the_service_key_is_the_service_agent_s_whatever_the_header_says(
        client, stubs, monkeypatch, forwarding_on):
    """The reverse: the service agent IS the pilot; a valid assertion names another agent. The purchase opens on A2A,
    is stored under the KEY's agent, reads back for it, and is not the named agent's."""
    monkeypatch.setenv(rail_router.A2A_RAIL_PILOT_AGENT_IDS_ENV, SERVICE_AGENT)
    CALLER.agent_id = SERVICE_AGENT
    raw = json.dumps(body(payment_preference={"rail": "a2a"}), separators=(",", ":")).encode()
    headers = _forwarded_for(AGENT, raw)
    _assert_the_header_is_valid_for(headers, raw)
    # An adopting route would make this request AGENT's (a fresh nonce: the resolver claims it).
    assert await _an_adopting_route_would_name(_forwarded_for(AGENT, raw), raw, monkeypatch) == AGENT
    resp = await _post_with(headers, raw)
    assert resp.status_code == 202, resp.text
    pid = resp.json()["purchase_id"]
    assert (await a2a_ledger.get_purchase_internal(pid))["agent_id"] == SERVICE_AGENT
    assert (await client.get(f"{BASE}/{pid}")).status_code == 200
    CALLER.agent_id = AGENT
    assert (await client.get(f"{BASE}/{pid}")).status_code == 404


@pytest.mark.parametrize("rail", [None, "a2a", "reap"])
@pytest.mark.parametrize("program", ["vic", "mastercard_agent_pay"])
async def test_magento_prepared_cart_is_never_dispatched_as_a_shopify_link_or_reap_variant(
    client, stubs, monkeypatch, rail, program
):
    from services.payment_orchestration import magento_acceptance

    seen = []

    async def eligibility(scope, **facts):
        seen.append((scope.program, scope.store_id, facts["market"], facts["currency"]))
        return {r: magento_acceptance.transport_blocker(r, scope.program) for r in rail_router.RAILS}

    monkeypatch.setenv("MAGENTO_PARTNER_PREFLIGHT_ENABLED", "1")
    monkeypatch.setattr(magento_acceptance, "checkout_refusals", eligibility)
    req = body(item_source="magento_guest_cart", magento_checkout={
        "store_id": "store-test", "store_view_code": "default", "method": "card", "program": program,
    }, payment_preference={"rail": rail})
    resp = await client.post(BASE, req)
    assert resp.status_code == 404
    assert seen == [(program, "store-test", "US", "USD")]
    assert not stubs.reap and not stubs.clicks and not stubs.catalog
    await _nothing_written()


_MAGENTO_SCOPE = {"store_id": "store-test", "store_view_code": "default", "method": "card", "program": "vic"}


async def test_a_magento_cart_key_row_is_keyed_replays_its_body_and_conflicts_on_another_scope(
    client, stubs, monkeypatch
):
    """The Magento checkout scope is folded INTO the keyed fingerprint (routes/agent_commerce_reap._request_hash),
    so the key row holds an `h2:` value, the same body replays, and another scope under the key is a 409. No rail
    opens a Magento cart today, so the router is forced to the A2A rail here to land a key row at all."""
    from services.payment_orchestration import magento_acceptance
    from services.purchase_request_fingerprint import KEYED_RE

    async def eligibility(scope, **facts):
        return {}

    monkeypatch.setenv("MAGENTO_PARTNER_PREFLIGHT_ENABLED", "1")
    monkeypatch.setattr(magento_acceptance, "checkout_refusals", eligibility)
    monkeypatch.setattr(rail_router, "choose_rail", lambda **_: rail_router.RailChoice(
        rail="a2a", basis="orchestrator_selected_rail", dropped={"reap": "a2a_preferred"}))

    def magento(**scope):
        return body(item_source="magento_guest_cart", magento_checkout={**_MAGENTO_SCOPE, **scope})

    first = await client.post(BASE, magento())
    assert first.status_code == 202, first.text
    pid = first.json()["purchase_id"]
    stored = await _stored_request_hash()
    assert KEYED_RE.fullmatch(stored), stored
    req = unified_routes.CreatePurchaseRequest.model_validate(magento())
    expected = reap_routes._request_hash(
        merchant_domain=SHOP, product_key="pk_1", variant_key=None, quantity=1, email=EMAIL,
        shipping_address=reap_routes._buyer_address_for_client(req.buyer), return_url=reap_routes._default_return_url(),
        item_source="magento_guest_cart", expected_unit_price_minor=2820, expected_currency="USD",
        magento_checkout=_MAGENTO_SCOPE)
    assert stored == expected.keyed

    again = await client.post(BASE, magento())
    assert again.status_code == 202 and again.json()["purchase_id"] == pid, again.text
    for changed in (magento(method="other_card"), magento(store_view_code="second"),
                    magento(program="mastercard_agent_pay"), magento(store_id="store-other")):
        resp = await client.post(BASE, changed)
        assert resp.status_code == 409 and "idempotency_conflict" in resp.text, resp.text
        detail = resp.json().get("detail") or resp.json()
        assert detail["purchase_id"] == pid
    # The same key for the same item as a plain cart link is another body too.
    assert (await client.post(BASE, body())).status_code == 409
    assert await _stored_request_hash() == stored and await _count("a2a_rail_purchases") == 1


def test_a_non_magento_fingerprint_is_byte_for_byte_the_one_before_the_magento_scope(monkeypatch):
    """Pinned from main's `_request_hash` (before the Magento scope was a fact) under this test key: no
    stored key row of an existing request changes meaning. The scope is a fact only when present."""
    from services.purchase_request_fingerprint import KEY_ENV

    monkeypatch.setenv(KEY_ENV, "test-only-purchase-request-hash-key-not-a-secret")
    address = {"addressLine1": "1 Test St", "country": "US"}
    cart = reap_routes._request_hash(
        merchant_domain="shop.example", product_key="pk_1", variant_key=None, quantity=1, email="ada@example.test",
        shipping_address=address, return_url="https://return.example/done", item_source="cart_link",
        expected_unit_price_minor=2820, expected_currency="USD")
    assert (cart.keyed, cart.legacy_sha256) == (
        "h2:2c87a174bcc1119152c1ca54c1889fd17ac8d95e27877066dd39cab50b32a",
        "f06734dc1eb78f6a63d3f46ab457e747cd6569e16f94fb0d5d305fd354d6d2d0")
    variant = reap_routes._request_hash(
        merchant_domain="shop.example", product_key="pk_1", variant_key="pk_1::sku_1", quantity=2,
        email="ada@example.test", shipping_address=address, return_url="https://return.example/done",
        offer_code="SAVE10")
    assert (variant.keyed, variant.legacy_sha256) == (
        "h2:38cce629b4c429522cd7ac3af3fec3889091136d7889ccb04e0065a7f0243",
        "bc1f70faa64d151a9bd946a07adb2a3a7051c2a04544b3cf872690b6a834e700")
    assert reap_routes._request_hash(
        merchant_domain="shop.example", product_key="pk_1", variant_key=None, quantity=1, email="ada@example.test",
        shipping_address=address, return_url="https://return.example/done", item_source="cart_link",
        expected_unit_price_minor=2820, expected_currency="USD", magento_checkout=None) == cart


# THE SANDBOX'S LINK LANE (`unified_routes._link_rail`): a tagged start names the simulated Reap rail, and the door
# hands it to the Reap route with the policy, not the buyer, recorded as the decider. Every other spelling is dark.
def _sandbox_link_lane(monkeypatch):
    monkeypatch.setattr(unified_routes, "is_sandbox", lambda: True)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "pivota-sandbox")
    monkeypatch.setenv("REAP_AGENTIC_SIMULATE_CHECKOUT", "COMPLETED")
    monkeypatch.setenv("REAP_AGENTIC_ENABLED", "1")
    monkeypatch.setenv("AGENT_PURCHASE_LINK_PREPARE_ENABLED", "1")
    monkeypatch.setenv("AGENT_PURCHASE_LINK_PILOT_AGENT_IDS", AGENT)
    for name in ("A2A_RAIL_ENABLED", rail_router.A2A_RAIL_CREATE_ENABLED_ENV, rail_router.A2A_RAIL_PILOT_AGENT_IDS_ENV,
                 rail_router.A2A_RAIL_MERCHANTS_ENV, rail_router.A2A_RAIL_MAX_TOTAL_MINOR_ENV):
        monkeypatch.delenv(name, raising=False)


def _sandbox_policy_body():
    request = _policy_body()
    request["payment_preference"]["rail"] = "reap"
    return request


async def test_in_the_sandbox_a_tagged_link_start_goes_to_the_simulated_reap_rail(client, stubs, monkeypatch):
    _sandbox_link_lane(monkeypatch)
    response = await client.post(BASE, _sandbox_policy_body())
    assert response.status_code == 202 and response.json() == {"handled_by": "reap"}, response.text
    assert len(stubs.reap) == 1 and stubs.reap[0]["product_url"] == f"https://{SHOP}/products/gloss"
    routing = stubs.reap_routing[0]
    assert routing["basis"] == "orchestrator_selected_rail" and routing["dropped"] == {"a2a": "link_policy"}
    assert routing["market"] == "US"
    assert not stubs.clicks and not stubs.catalog


@pytest.mark.parametrize("case", [
    "a2a_named", "not_sandbox", "other_project", "not_simulated", "reap_off", "not_on_sandbox_pilot", "prepare_off",
    "country", "currency",
])
async def test_the_sandbox_link_lane_can_only_narrow(client, stubs, monkeypatch, case):
    _sandbox_link_lane(monkeypatch)
    request = _sandbox_policy_body()
    if case == "a2a_named":
        request["payment_preference"]["rail"] = "a2a"
    elif case == "not_sandbox":
        monkeypatch.setattr(unified_routes, "is_sandbox", lambda: False)
    elif case == "other_project":
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "pivota-prod")
    elif case == "not_simulated":
        monkeypatch.delenv("REAP_AGENTIC_SIMULATE_CHECKOUT")
    elif case == "reap_off":
        monkeypatch.setenv("REAP_AGENTIC_ENABLED", "0")
    elif case == "not_on_sandbox_pilot":
        monkeypatch.setenv("AGENT_PURCHASE_LINK_PILOT_AGENT_IDS", "agent_other")
    elif case == "prepare_off":
        monkeypatch.delenv("AGENT_PURCHASE_LINK_PREPARE_ENABLED")
    elif case == "country":
        request["buyer"]["shipping_address"]["country"] = "CA"
    else:
        request["expected_currency"] = "CAD"
    response = await client.post(BASE, request)
    if case == "country":
        # Named, as on the A2A lane: the sandbox's markets are the default (the US only).
        assert response.status_code == 400 and response.json()["detail"]["error"] == "market_not_supported", response.text
        assert response.json()["detail"]["supported_markets"] == ["US"]
    else:
        assert response.status_code == 404, response.text
    assert not stubs.reap and not stubs.clicks and not stubs.catalog
    await _nothing_written()


async def test_a_new_sandbox_agent_starts_a_url_purchase_only_while_its_checks_pass(client, stubs, monkeypatch):
    """No id list: migration 333's table alone opens the lane, for the sandbox's own rows only."""
    from db import agent_purchase_access as access
    from services.payment_orchestration import purchase_access
    from tests.agent_purchase_access_fixtures import reset_333

    async def start(status, *results, environment=access.SANDBOX):
        if results:
            assert await access.record_checks(AGENT, environment, [
                access.CheckResult(n, r) for n, r in zip(access.CHECKS[environment], results)]) == (
                    access.APPROVED if set(results) == {"ok"} else access.NOT_READY)
        purchase_access.reset_for_tests()  # the next refresh, without waiting 30 s
        before = len(stubs.reap)
        response = await client.post(BASE, _sandbox_policy_body())
        assert response.status_code == status, (results, response.text)
        assert len(stubs.reap) - before == (1 if status == 202 else 0)

    await reset_333()
    _sandbox_link_lane(monkeypatch)
    monkeypatch.setenv("PIVOTA_ENV", "sandbox")
    monkeypatch.delenv("AGENT_PURCHASE_LINK_PILOT_AGENT_IDS")
    monkeypatch.setenv(purchase_access.READ_ENABLED_ENV, "1")
    try:
        await start(404)  # not checked yet
        await start(404, "ok", "ok", "ok", "ok", "ok", environment=access.PRODUCTION)  # another environment's approval
        await start(404, "ok", "no_issuer")
        await start(404, "ok", "jwks_unreachable")
        await start(404, "no_live_key", "ok")
        await start(202, "ok", "ok")
        await start(404, "ok", "no_issuer")  # the issuer was removed: the approval goes with it
        await start(202, "ok", "ok")
        monkeypatch.setenv(purchase_access.READ_ENABLED_ENV, "0")  # the kill switch
        await start(404)
        monkeypatch.setenv(purchase_access.READ_ENABLED_ENV, "1")
        monkeypatch.setenv("PIVOTA_ENV", "production")  # a sandbox approval opens nothing in production
        monkeypatch.setattr(unified_routes, "is_sandbox", lambda: False)
        await access.suspend(AGENT, by="ops@pivota.test")  # leave only the sandbox's approval standing
        await start(404)
        assert AGENT not in rail_router.pilot_agents()
    finally:
        purchase_access.reset_for_tests()


def test_the_link_rail_is_a2a_everywhere_but_the_simulated_sandbox(monkeypatch):
    monkeypatch.setattr(unified_routes, "is_sandbox", lambda: True)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "pivota-sandbox")
    monkeypatch.setenv("REAP_AGENTIC_SIMULATE_CHECKOUT", "COMPLETED")
    assert unified_routes._link_rail() == "reap"
    for value in ("completed", "FAILED", ""):
        monkeypatch.setenv("REAP_AGENTIC_SIMULATE_CHECKOUT", value)
        assert unified_routes._link_rail() == "a2a"
    monkeypatch.setenv("REAP_AGENTIC_SIMULATE_CHECKOUT", "COMPLETED")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "pivota-prod")
    assert unified_routes._link_rail() == "a2a"
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "pivota-sandbox")
    monkeypatch.setattr(unified_routes, "is_sandbox", lambda: False)
    assert unified_routes._link_rail() == "a2a"


async def test_oauth_hosted_link_does_not_record_acceptance_and_replays(client, stubs, monkeypatch):
    _link_policy_stubs(monkeypatch)
    monkeypatch.setitem(app.dependency_overrides, unified_routes.purchase_buyer,
                        lambda: unified_routes.OAuthBuyer(pilot=True, checkout_scope=True, agent_user_ref=USER_REF))
    monkeypatch.setenv("MCP_PURCHASE_OAUTH_ENABLED", "1")
    await a2a_ledger.ensure_a2a_rail_schema()
    if IS_POSTGRES:
        # 329 is hand-applied (no boot heal on Postgres): apply its one part as the one-off runner does.
        from pathlib import Path

        from db.sql_migrations import split_parts
        up = Path(__file__).parents[1] / "db/migrations/329_a2a_hosted_terms_version.sql.disabled"
        [(_name, mode, statements)] = split_parts(up.read_text())
        assert mode == "transaction"
        async with database.transaction():
            for statement in statements:
                await database.execute(statement)
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", json.dumps([[AGENT, "chatgpt", "pilot", 30]]))
    monkeypatch.setattr(unified_routes, "hosted_terms", lambda: "current-v1")
    request = _policy_body()
    stale = await client.post(BASE, request)
    assert stale.status_code == 400 and not stubs.clicks
    request["buyer"]["consent_version"] = "current-v1"
    assert (await client.post(BASE, body())).status_code == 404
    opened = await client.post(BASE, request)
    assert opened.status_code == 202, opened.text
    pid = opened.json()["purchase_id"]
    row = await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id = :id", {"id": pid})
    assert row["consented_at"] is None and row["consent_version"] is None
    assert row["hosted_terms_version"] == "current-v1"
    monkeypatch.setitem(app.dependency_overrides, unified_routes.purchase_buyer,
                        lambda: unified_routes.OAuthBuyer(pilot=False, checkout_scope=True, agent_user_ref=USER_REF))
    assert (await client.post(BASE, dict(request, idempotency_key="key-no-grant"))).status_code == 404
    monkeypatch.setattr(unified_routes, "hosted_terms", lambda: None)
    assert (await client.post(BASE, request)).json()["purchase_id"] == pid
    assert (await client.post(BASE, dict(request, quantity=2))).status_code == 409
    assert len(stubs.clicks) == 1


async def _hosted_buyer(monkeypatch, **grant):
    """A signed-in buyer (any registered OAuth client) with the hosted terms on offer, and migration 329's column."""
    _link_policy_stubs(monkeypatch)
    grant = {"pilot": True, "checkout_scope": True, "agent_user_ref": USER_REF, **grant}
    monkeypatch.setitem(app.dependency_overrides, unified_routes.purchase_buyer,
                        lambda: unified_routes.OAuthBuyer(**grant))
    monkeypatch.setattr(unified_routes, "hosted_terms", lambda: "current-v1")
    await a2a_ledger.ensure_a2a_rail_schema()
    if IS_POSTGRES:
        # Hand-applied in production (no boot heal on Postgres); idempotent, as the one-off runner applies it.
        from pathlib import Path

        from db.sql_migrations import split_parts
        up = Path(__file__).parents[1] / "db/migrations/329_a2a_hosted_terms_version.sql.disabled"
        [(_name, _mode, statements)] = split_parts(up.read_text())
        async with database.transaction():
            for statement in statements:
                await database.execute(statement)


def _hosted_shipping_on(monkeypatch):
    from tests.test_agenpas_shipping_address import CAPTURE_ENV

    for name, value in {
        **CAPTURE_ENV, "AGENPAS_INTERNAL_READ_ENABLED": "1", "A2A_RAIL_CHECKOUT_STEP_ENABLED": "1",
        "A2A_RAIL_TOKEN_STEP_ENABLED": "1", "PIVOTA_ENV": "staging",
    }.items():
        monkeypatch.setenv(name, value)
    assert unified_routes.shipping_capture.capture_enabled()


def _hosted_shipping_body(**over):
    """What the gateway sends for `collect_shipping`: the terms version alone, no email and no address."""
    request = {**_policy_body(), **over}
    request["buyer"] = {"consent_version": "current-v1"}
    return request


async def test_a_signed_in_buyer_starts_without_a_contact_and_agenpas_asks_for_it(client, stubs, monkeypatch):
    _hosted_shipping_on(monkeypatch)
    await _hosted_buyer(monkeypatch)
    request = _hosted_shipping_body()
    opened = await client.post(BASE, request)
    assert opened.status_code == 202, opened.text
    pid = opened.json()["purchase_id"]
    assert pid.startswith("ap_")
    row = dict(await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id = :id", {"id": pid}))
    # Nothing the buyer did not give is stored, and the page's own acceptance is still the only one.
    assert row["buyer_email"] is None and row["shipping_address"] is None
    assert row["consented_at"] is None and row["consent_version"] is None
    assert row["hosted_terms_version"] == "current-v1" and row["currency"] == "USD"
    # The buyer's next step is the address page, its fields withheld until the terms are accepted there.
    read = await client.get(f"{BASE}/{pid}")
    assert read.status_code == 200, read.text
    action = read.json()["next_action"]
    assert action["kind"] == "shipping_address" and action["consent_required"] is True
    assert "fields_missing" not in action
    # The same key and body is the same purchase; a changed one is the conflict that names it.
    assert (await client.post(BASE, request)).json()["purchase_id"] == pid
    assert (await client.post(BASE, {**request, "quantity": 2})).status_code == 409
    # The terms on offer moved on: a retry still replays, a new start is refused.
    monkeypatch.setattr(unified_routes, "hosted_terms", lambda: "current-v2")
    assert (await client.post(BASE, request)).json()["purchase_id"] == pid
    assert (await client.post(BASE, {**request, "idempotency_key": "key-old-terms"})).status_code == 400
    assert len(stubs.clicks) == 1 and await _count("a2a_rail_purchases") == 1 and not stubs.reap


@pytest.mark.parametrize("capture", [True, False], ids=["form_on", "form_off"])
@pytest.mark.parametrize("missing", ["email", "shipping_address"])
async def test_a_signed_in_buyers_half_contact_is_the_dark_answer(client, stubs, monkeypatch, capture, missing):
    if capture:
        _hosted_shipping_on(monkeypatch)
    await _hosted_buyer(monkeypatch)
    request = _policy_body()
    request["buyer"]["consent_version"] = "current-v1"
    request["buyer"].pop(missing)
    _assert_dark(await client.post(BASE, request))
    assert not stubs.clicks and not stubs.catalog and not stubs.reap
    await _nothing_written()


@pytest.mark.parametrize("disabled", [
    "A2A_SHIPPING_CAPTURE_ENABLED", "AGENPAS_CONSENT_GATE", "AGENPAS_CONSENT_WRITE_ENABLED",
    "AGENPAS_INTERNAL_READ_ENABLED", "A2A_RAIL_CHECKOUT_STEP_ENABLED", "A2A_RAIL_TOKEN_STEP_ENABLED",
])
async def test_with_the_form_off_a_signed_in_start_without_a_contact_only_replays(
        client, stubs, monkeypatch, disabled):
    _hosted_shipping_on(monkeypatch)
    await _hosted_buyer(monkeypatch)
    request = _hosted_shipping_body()
    opened = await client.post(BASE, request)
    assert opened.status_code == 202, opened.text
    before = await _every_row()
    monkeypatch.setenv(disabled, "0")
    retry = await client.post(BASE, request)
    assert retry.status_code == 202 and retry.json() == opened.json()
    _assert_dark(await client.post(BASE, {**request, "idempotency_key": "fresh"}))
    # Another signed-in buyer (or the same person through another agent) never learns the purchase exists.
    monkeypatch.setitem(app.dependency_overrides, unified_routes.purchase_buyer, lambda: unified_routes.OAuthBuyer(
        pilot=True, checkout_scope=True, agent_user_ref="other-buyer"))
    _assert_dark(await client.post(BASE, request))
    assert await _every_row() == before and len(stubs.clicks) == 1 and not stubs.reap


@pytest.mark.parametrize("change", [
    {"payment_preference": None}, {"payment_preference": {"rail": "a2a"}},
    {"payment_preference": {"rail": "reap", "source": "link_policy"}},
    {"payment_preference": {"rail": "shop_pay", "source": "link_policy"}},
    {"product_url": None, "product_key": "pk_1"},
])
async def test_a_signed_in_start_without_a_contact_opens_only_a_product_link(client, stubs, monkeypatch, change):
    _hosted_shipping_on(monkeypatch)
    await _hosted_buyer(monkeypatch)
    _assert_dark(await client.post(BASE, _hosted_shipping_body(**change)))
    assert not stubs.clicks and not stubs.catalog and not stubs.reap
    await _nothing_written()


@pytest.mark.parametrize("grant", [{"pilot": False}, {"checkout_scope": False}])
async def test_a_signed_in_buyer_without_the_grant_cannot_start_without_a_contact(client, stubs, monkeypatch, grant):
    _hosted_shipping_on(monkeypatch)
    await _hosted_buyer(monkeypatch, **grant)
    _assert_dark(await client.post(BASE, _hosted_shipping_body()))
    assert not stubs.clicks and not stubs.catalog and not stubs.reap
    await _nothing_written()


async def test_a_signed_in_start_without_a_contact_takes_its_market_from_the_currency(client, stubs, monkeypatch):
    _hosted_shipping_on(monkeypatch)
    await _hosted_buyer(monkeypatch)
    for currency in ("CAD", "EUR"):  # a market not on; no one market of its own
        refused = await client.post(BASE, _hosted_shipping_body(expected_currency=currency))
        assert refused.status_code in (400, 404), refused.text
    assert not stubs.clicks and not stubs.reap
    await _nothing_written()


async def test_hosted_prepare_returns_only_offered_version(client, stubs, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    _link_policy_stubs(monkeypatch)
    monkeypatch.setitem(app.dependency_overrides, unified_routes.purchase_buyer,
                        lambda: unified_routes.OAuthBuyer(pilot=True, checkout_scope=True, agent_user_ref=USER_REF))
    monkeypatch.setattr(unified_routes, "hosted_terms", lambda: "terms-v3")
    live = SimpleNamespace(unit_minor=2820, quantity=1, product_key="pk_1", variant_id=VARIANT,
                           variant_key="sku", product_name="Lip Gloss", variant_title="01 Rose")
    monkeypatch.setattr(unified_routes, "_unseen_link", AsyncMock(return_value=live))
    payload = {k: v for k, v in _policy_body().items()
               if k in {"merchant_domain", "product_url", "quantity", "variant_id", "item_source"}}
    payload["market_country"] = "US"
    preview = await client.post(BASE + "/prepare", payload)
    assert preview.status_code == 200, preview.text
    result = preview.json()
    assert result["consent_version"] == "terms-v3" and result["consent_required"] is True
    assert result["consent_mode"] == "hosted" and result["selection"]["unit_price_minor"] == 2820
    monkeypatch.setattr(unified_routes, "hosted_terms", lambda: None)
    assert (await client.post(BASE + "/prepare", payload)).status_code == 404
    await _nothing_written()


@pytest.mark.parametrize("checkout,approved", [(True, False), (False, True), (False, False)])
async def test_nonpilot_or_discovery_cannot_prepare_or_create(client, stubs, monkeypatch, checkout, approved):
    _link_policy_stubs(monkeypatch)
    monkeypatch.setitem(app.dependency_overrides, unified_routes.purchase_buyer, lambda:
                        unified_routes.OAuthBuyer(pilot=approved, checkout_scope=checkout, agent_user_ref=USER_REF))
    request = _policy_body()
    args = {k: v for k, v in request.items()
            if k in {"merchant_domain", "product_url", "quantity", "variant_id", "item_source"}}
    assert (await client.post(BASE + "/prepare", {**args, "market_country": "US"})).status_code == 404
    assert (await client.post(BASE, request)).status_code == 404
    for path in (BASE, BASE + "/prepare"):
        assert (await client.post(path, {"wrong": "shape"})).status_code == 404
    assert not stubs.reap and not stubs.clicks and not stubs.catalog
    await _nothing_written()


@pytest.mark.parametrize("mode", [None, "pilot_open"])
async def test_open_direct_agent_still_needs_a_signed_buyer_and_rail_approval(stubs, monkeypatch, mode):
    import time
    import jwt
    from tests.test_agent_user_jwt import _mk_rsa_jwks

    _link_policy_stubs(monkeypatch)
    monkeypatch.setenv("PIVOTA_ENV", "production")
    monkeypatch.delenv("MCP_PILOT_BUYERS_JSON", raising=False)
    if mode is None:
        monkeypatch.delenv("MCP_AGENT_ROLLOUT_JSON", raising=False)
    else:
        monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", json.dumps([[AGENT, "custom", mode, 30]]))

    # Keep the real JWT and purchase dependencies. Only the calling agent is stubbed.
    monkeypatch.setitem(app.dependency_overrides, get_agent_context, _Caller)
    issuer = "https://buyer.example"
    key, jwks = _mk_rsa_jwks()
    monkeypatch.setenv("AGENT_USER_JWKS_JSON", json.dumps(jwks))
    monkeypatch.setenv("AGENT_USER_JWT_ISSUERS", issuer)
    monkeypatch.setenv("AGENT_USER_JWT_AUDIENCE", "pivota")

    def headers(sub):
        now = int(time.time())
        token = jwt.encode({"iss": issuer, "sub": sub, "aud": "pivota", "iat": now, "exp": now + 120},
                           key, algorithm="RS256", headers={"kid": "k1"})
        return {"X-Agent-User-JWT": token}

    request = _policy_body()
    async with _REAL_ASYNC_CLIENT(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        assert (await http.post(BASE, json=request)).status_code == (401 if mode is None else 404)
        invalid = {"X-Agent-User-JWT": headers("alice")["X-Agent-User-JWT"] + "broken"}
        assert (await http.post(BASE, json=request, headers=invalid)).status_code == 401
        if mode == "pilot_open":
            assert (await http.post(BASE, json=request, headers=headers("mcpguest_x"))).status_code == 404
        with monkeypatch.context() as removed:
            removed.setenv(rail_router.A2A_RAIL_PILOT_AGENT_IDS_ENV, "agent_other")
            assert (await http.post(BASE, json=request, headers=headers("alice"))).status_code == 404
        await _nothing_written()
        created = await http.post(BASE, json=request, headers=headers("alice"))
        assert created.status_code == 202, created.text
        pid = created.json()["purchase_id"]
        # Setting even an empty registry ends compatibility mode. Only the original
        # owner can recover a purchase made before the restriction.
        monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", "[]")
        replay = await http.post(BASE, json=request, headers=headers("alice"))
        assert replay.status_code == 202 and replay.json()["purchase_id"] == pid
        assert (await http.post(BASE, json=request, headers=headers("bob"))).status_code == 404
        assert len(stubs.clicks) == 1 and await _count("a2a_rail_purchases") == 1


async def test_pilot_revocation_preserves_owner_replay_and_conflict(client, stubs, monkeypatch):
    from routes.agent_user_auth import AgentUserContext
    from scripts.agent_access_grant import compile_grant
    import time

    _link_policy_stubs(monkeypatch)
    await a2a_ledger.ensure_a2a_rail_schema()
    buyer = AgentUserContext(agent_user_ref=USER_REF, issuer="https://buyer.example", subject="alice")
    monkeypatch.setitem(app.dependency_overrides, unified_routes.purchase_buyer, lambda: buyer)
    now = int(time.time())
    grant = compile_grant(["pilot", [AGENT, buyer.issuer, "direct", buyer.subject], now + 60, True], now)
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", json.dumps([[AGENT, "chance", "pilot", 30]]))
    monkeypatch.setenv("MCP_PILOT_BUYERS_JSON", json.dumps(grant["MCP_PILOT_BUYERS_JSON"]))
    request = _policy_body()
    first = await client.post(BASE, request)
    assert first.status_code == 202, first.text
    pid = first.json()["purchase_id"]
    monkeypatch.setenv("MCP_PILOT_BUYERS_JSON", "[]")
    for mode in ("pilot", "off"):
        monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", json.dumps([[AGENT, "chance", mode, 30]]))
        replay = await client.post(BASE, request)
        assert replay.status_code == 202 and replay.json()["purchase_id"] == pid
        assert (await client.post(BASE, dict(request, quantity=2))).status_code == 409
        assert (await client.post(BASE, dict(request, idempotency_key="other-key-00001"))).status_code == 404
    assert len(stubs.clicks) == 1


@pytest.mark.parametrize("mode", ["url_partner", "url_pilot"])
async def test_url_pilot_requires_exact_channel_and_grant_and_only_buyer_accepts(client, stubs, monkeypatch, mode):
    import time
    from unittest.mock import AsyncMock

    from scripts.agent_access_grant import compile_grant
    from services import agent_rollout as policy

    _hosted_shipping_on(monkeypatch)
    issuer = "https://issuer.example"
    identity = "direct" if mode == "url_partner" else "mcpc_test"
    monkeypatch.setenv("MCP_PURCHASE_CLIENT_ID", "mcpc_test")
    monkeypatch.setenv("MCP_PURCHASE_AGENT_ID", AGENT)
    monkeypatch.setenv(policy.ROLLOUT, json.dumps([[AGENT, "custom", mode, 20]]))
    monkeypatch.setattr(CALLER, "purchase_api_key_verified", True, raising=False)
    await _hosted_buyer(monkeypatch, client_id="mcpc_test", issuer=issuer, subject="alice", pilot=False)
    if mode == "url_partner":
        buyer = AgentUserContext(agent_user_ref=issuer + ":alice", issuer=issuer, subject="alice",
                                 federated_agent_id=AGENT)
        monkeypatch.setitem(app.dependency_overrides, unified_routes.purchase_buyer, lambda: buyer)
    proof = AsyncMock(return_value=True)
    monkeypatch.setattr(unified_routes.door_live_proof, "from_gateway", proof)
    headers = {unified_routes.agenpaz.HEADER: unified_routes.agenpaz.VERSION}
    request = _hosted_shipping_body(item_source=mode)
    now = int(time.time())
    grant = compile_grant(["url", [AGENT, issuer, identity, "alice"], now + 600, True], now)
    monkeypatch.setenv(policy.URL_BUYERS, "[]")
    assert (await client.post(BASE, request, headers)).status_code == 404
    monkeypatch.setenv(policy.URL_BUYERS, json.dumps(grant[policy.URL_BUYERS]))
    for bad in ({"quantity": 2}, {"item_source": "cart_link"}, {"expected_currency": "EUR"},
                {"buyer": _policy_body()["buyer"]}, {"payment_method": "card"}, {"offer_code": "SALE"}):
        assert (await client.post(BASE, {**request, **bad}, headers)).status_code == 404
    assert (await client.post(BASE, request)).status_code == 404
    proof.return_value = False
    assert (await client.post(BASE, request, headers)).status_code == 404
    proof.return_value = True
    await _nothing_written()
    preview = {k: request[k] for k in ("merchant_domain", "product_url", "variant_id", "quantity", "item_source")}
    preview["market_country"] = "US"
    with monkeypatch.context() as scoped:
        from fastapi.responses import JSONResponse
        verify = AsyncMock(return_value=JSONResponse({"ok": True}))
        scoped.setattr(unified_routes, "_prepare_link_selection", verify)
        assert (await client.post(BASE + "/prepare", preview, headers)).status_code == 200
        assert verify.await_args.kwargs["hosted"] is True
        assert (await client.post(BASE + "/prepare", {**preview, "market_country": "CA"}, headers)).status_code == 404
        assert (await client.post(BASE + "/prepare", {**preview, "item_source": "cart_link"}, headers)).status_code == 404

    opened = await client.post(BASE, request, headers)
    assert opened.status_code == 202, opened.text
    pid = opened.json()["purchase_id"]
    row = dict(await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id = :id", {"id": pid}))
    assert row["consented_at"] is None and row["consent_version"] is None
    assert row["buyer_email"] is None and row["shipping_address"] is None
    assert row["hosted_terms_version"] == "current-v1"
    monkeypatch.setenv(policy.URL_BUYERS, "[]")
    monkeypatch.setattr(unified_routes, "hosted_terms", lambda: None)
    assert (await client.post(BASE, request, headers)).json()["purchase_id"] == pid
    assert (await client.get(f"{BASE}/{pid}")).status_code == 200
    assert (await client.post(BASE, {**request, "idempotency_key": "different"}, headers)).status_code == 404
    assert (await client.post(BASE + "/prepare", preview, headers)).status_code == 404
    assert await _count("a2a_rail_purchases") == 1


async def test_unapproved_production_agent_gets_go_live_required_on_prepare_and_start_and_replays_survive(
        client, stubs, monkeypatch):
    from routes import agent_go_live

    _link_policy_stubs(monkeypatch)
    monkeypatch.setenv("PIVOTA_ENV", "production")
    monkeypatch.setenv(agent_go_live.ROUTES_ENABLED_ENV, "true")
    request = _policy_body()
    preview = {k: request[k] for k in ("merchant_domain", "product_url", "variant_id", "quantity", "item_source")}
    preview["market_country"] = "US"

    # Open a purchase while approved so we can verify replays survive unapproval.
    opened = await client.post(BASE, request)
    assert opened.status_code == 202, opened.text
    pid = opened.json()["purchase_id"]

    # Now take the agent off the production approval set (simulating an agent that hasn't finished /go-live).
    monkeypatch.setenv(rail_router.A2A_RAIL_PILOT_AGENT_IDS_ENV, "agent_other")
    expected = {"error": "agent_go_live_required", "go_live_url": "https://developer.pivota.cc/go-live"}

    # 1. prepare_purchase returns 409 agent_go_live_required (including with empty self-serve merchant scope,
    #    and when MCP_AGENT_ROLLOUT_JSON is set in production).
    for scope, rollout in [(None, None), ([], None), ([], "[]")]:
        monkeypatch.setattr(CALLER, "allowed_merchants", scope)
        if rollout is None:
            monkeypatch.delenv("MCP_AGENT_ROLLOUT_JSON", raising=False)
        else:
            monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", rollout)
        resp = await client.post(BASE + "/prepare", preview)
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"] == expected
        assert resp.json()["error"]["code"] == "CONFLICT"
        assert resp.json()["error"]["message"] == "agent_go_live_required"
        assert resp.json()["error"]["details"] == expected
    monkeypatch.setattr(CALLER, "allowed_merchants", None)
    monkeypatch.delenv("MCP_AGENT_ROLLOUT_JSON", raising=False)

    # 2. Same-key replay of the earlier purchase STILL succeeds (never refused as go-live).
    replay = await client.post(BASE, request)
    assert replay.status_code == 202 and replay.json()["purchase_id"] == pid

    # 3. A new product-link create and an explicit A2A catalog create both return 409 agent_go_live_required.
    fresh = {**request, "idempotency_key": "idem-unapproved-link-0001"}
    resp = await client.post(BASE, fresh)
    assert resp.status_code == 409 and resp.json()["detail"] == expected
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", "[]")
    resp_managed = await client.post(BASE, fresh)
    assert resp_managed.status_code == 409 and resp_managed.json()["detail"] == expected
    monkeypatch.delenv("MCP_AGENT_ROLLOUT_JSON", raising=False)
    explicit_a2a = body(payment_preference={"rail": "a2a"}, idempotency_key="idem-unapproved-a2a-0001")
    resp_a2a = await client.post(BASE, explicit_a2a)
    assert resp_a2a.status_code == 409 and resp_a2a.json()["detail"] == expected
    assert await _count("a2a_rail_purchases") == 1

    # 4. Negative / dark invariants: go-live flag off, sandbox, global dial off, OAuth buyer, guest buyer,
    #    explicitly 'off' rollout mode, or an approved agent with empty merchant scope all stay 404 not_available.
    with monkeypatch.context() as m:
        m.delenv(agent_go_live.ROUTES_ENABLED_ENV)
        assert (await client.post(BASE + "/prepare", preview)).status_code == 404
        assert (await client.post(BASE, fresh)).status_code == 404
    with monkeypatch.context() as m:
        m.setattr(unified_routes, "is_sandbox", lambda: True)
        assert (await client.post(BASE + "/prepare", preview)).status_code == 404
    with monkeypatch.context() as m:
        m.delenv("AGENT_PURCHASE_LINK_PREPARE_ENABLED")
        assert (await client.post(BASE + "/prepare", preview)).status_code == 404
    with monkeypatch.context() as m:
        m.setitem(app.dependency_overrides, unified_routes.purchase_buyer,
                  lambda: unified_routes.OAuthBuyer(pilot=False, checkout_scope=True, agent_user_ref=USER_REF))
        assert (await client.post(BASE + "/prepare", preview)).status_code == 404
    with monkeypatch.context() as m:
        m.setitem(app.dependency_overrides, unified_routes.purchase_buyer,
                  lambda: AgentUserContext(agent_user_ref="https://buyer.example:mcpguest_1",
                                           issuer="https://buyer.example", subject="mcpguest_1"))
        assert (await client.post(BASE + "/prepare", preview)).status_code == 404
    with monkeypatch.context() as m:
        m.setenv("MCP_AGENT_ROLLOUT_JSON", json.dumps([[AGENT, "custom", "off", 30]]))
        assert (await client.post(BASE + "/prepare", preview)).status_code == 404
    with monkeypatch.context() as m:
        m.setenv(rail_router.A2A_RAIL_PILOT_AGENT_IDS_ENV, AGENT)
        m.setattr(CALLER, "allowed_merchants", [])
        assert (await client.post(BASE + "/prepare", preview)).status_code == 404
    with monkeypatch.context() as m:
        m.setitem(app.dependency_overrides, unified_routes.purchase_buyer, lambda: None)
        assert (await client.post(BASE + "/prepare", preview)).status_code == 401


@pytest.mark.parametrize("flag", [None, "0", "1"])
async def test_unapproved_product_read_never_returns_purchase_onboarding(client, stubs, monkeypatch, flag):
    from routes import agent_go_live
    _link_policy_stubs(monkeypatch)
    monkeypatch.setenv("PIVOTA_ENV", "production")
    monkeypatch.setenv(agent_go_live.ROUTES_ENABLED_ENV, "true")
    monkeypatch.setenv(rail_router.A2A_RAIL_PILOT_AGENT_IDS_ENV, "agent_other")
    monkeypatch.setattr(CALLER, "allowed_merchants", [])
    if flag is None:
        monkeypatch.delenv(unified_routes.product_read.FLAG, raising=False)
    else:
        monkeypatch.setenv(unified_routes.product_read.FLAG, flag)
    request = _policy_body()
    preview = {k: request[k] for k in ("merchant_domain", "product_url", "variant_id", "quantity", "item_source")}
    preview.update(market_country="US", purpose="product_read")
    resp = await client.post(BASE + "/prepare", preview)
    assert resp.status_code == 404, resp.text

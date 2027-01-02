"""Shared ASGI tests. No merchant, aggregator, or provider is contacted."""
import asyncio
import email.utils
import gzip
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from db.database import database, IS_POSTGRES
from services.payment_orchestration import shopify_link_evidence as live
from services.payment_orchestration import a2a_rail_worker as worker
from test_agent_product_selections_db import isolated_db  # noqa: F401 - the item page's ledger
from reap_merchant_item_ref_cases import (
    DOMAIN, DOOR, LINK_PREPARE, add_seed, door_mounted, error, link_pilot, prepare_seed_cleanup,
    seed, unchanged_state, url_body, url_create_body,
)

CLIENT = httpx.AsyncClient
STORE = {"merchant_domain": DOMAIN, "shop_domain": "fixture.myshopify.com",
         "merchant_id": "merch_site", "store_id": "store_site"}
URL = f"https://{DOMAIN}/products/new-shade"
VID = "89001234567890"
TOKEN = "example_storefront_credential"
MIGRATION = Path(__file__).parents[1] / "db/migrations/318_a2a_shopify_link_evidence.sql.disabled"
DOWN = Path(__file__).parents[1] / "db/migrations/down/318_a2a_shopify_link_evidence_down.sql"


def _one_part(path):
    from db.sql_migrations import split_parts

    [(_name, mode, statements)] = split_parts(path.read_text())
    assert mode == "transaction"
    return statements


async def apply_318(path=MIGRATION):
    """As the one-off runner applies it on Postgres: the one part's statements in one transaction. SQLite (the
    route suite's engine) takes only the CREATE TABLE, unqualified: it has no schemas, SET or DO."""
    statements = _one_part(path)
    if IS_POSTGRES:
        async with database.transaction():
            for statement in statements:
                await database.execute(statement)
    else:
        [create] = [s for s in statements if "CREATE TABLE" in s]
        await database.execute(create.replace("public.", ""))


def preview():
    return url_body(URL, variant_id=VID, quantity=2)


def start():
    witness = {"merchant_domain": DOMAIN, "product_key": "unused", "variant_id": VID,
               "quantity": 2, "unit_price_minor": 1450, "currency": "USD"}
    request = url_create_body(witness, "cold-fixture-key", URL)
    request["payment_preference"] = {"rail": "a2a", "source": "link_policy"}
    return request


@pytest.fixture
async def connected(monkeypatch, link_pilot):
    from db.a2a_rail_ledger import ensure_a2a_rail_schema
    from db.agent_purchase_ledger import ensure_agent_purchase_schema

    await ensure_a2a_rail_schema()
    await ensure_agent_purchase_schema()
    await seed(monkeypatch)
    monkeypatch.setenv(live._SWITCH, "1")
    monkeypatch.setenv(live._STORES, json.dumps([STORE]))
    existing = await database.fetch_one(
        "SELECT 1 FROM information_schema.tables WHERE table_schema=current_schema() AND table_name='merchant_stores'"
        if IS_POSTGRES else "SELECT 1 FROM sqlite_master WHERE type='table' AND name='merchant_stores'"
    )
    previous = "live_fixture_" + uuid4().hex
    if existing:
        await database.execute(f"ALTER TABLE merchant_stores RENAME TO {previous}")
    await database.execute("CREATE TABLE merchant_stores (store_id TEXT, merchant_id TEXT, platform TEXT, "
                           "domain TEXT, status TEXT, api_key TEXT)")
    await apply_318()
    try:
        await database.execute(
            "INSERT INTO merchant_stores VALUES "
            "('store_site','merch_site','shopify','fixture.myshopify.com','active',:credentials)",
            {"credentials": json.dumps({"storefront_access_token": TOKEN})},
        )
        state = SimpleNamespace(
            previous_purchases=await database.fetch_val("SELECT COUNT(*) FROM a2a_rail_purchases"),
            calls=[], picture_calls=[], pictures=None, status=200, headers={"Date": email.utils.formatdate(usegmt=True), "X-Shopify-API-Version": "2026-04"},
            response={"data": {
                "shop": {"primaryDomain": {"host": DOMAIN}},
                "localization": {"country": {"isoCode": "US", "currency": {"isoCode": "USD"}}},
                "node": {"__typename": "ProductVariant", "id": "gid://shopify/ProductVariant/" + VID,
                         "title": "Blue", "availableForSale": True, "currentlyNotInStock": False,
                         "requiresShipping": True, "requiresComponents": False, "quantityAvailable": 4,
                         "quantityRule": {"minimum": 1, "maximum": None, "increment": 1},
                         "quantityPriceBreaks": {"nodes": []},
                         "price": {"currencyCode": "USD", "amount": "14.50"},
                         "product": {"id": "gid://shopify/Product/9001", "handle": "new-shade",
                                     "onlineStoreUrl": URL, "availableForSale": True, "requiresSellingPlan": False,
                                     "title": "New Shade", "vendor": "Brand A"}}}},
        )

        async def respond(request):
            if b"query LinkPictures" in request.content:  # the optional picture read, counted apart
                state.picture_calls.append(request)
                if isinstance(state.pictures, Exception):
                    raise state.pictures
                return httpx.Response(200 if state.pictures else 429, headers=state.headers,
                                      json={"data": {"product": state.pictures}})
            state.calls.append(request)
            if state.headers.get("Content-Encoding") == "gzip":
                # As a store or CDN sends it when it compresses anyway: the body really is gzip, so a client that
                # decodes transparently would read the same JSON.
                return httpx.Response(state.status, content=gzip.compress(json.dumps(state.response).encode()),
                                      headers={**state.headers, "Content-Type": "application/json"})
            return httpx.Response(state.status, headers=state.headers, json=state.response)

        def offline_client(**kw):
            state.transport = kw.pop("transport", None)
            return CLIENT(transport=httpx.MockTransport(respond), **kw)

        monkeypatch.setattr(httpx, "AsyncClient", offline_client)
        yield state
    finally:
        await database.execute("DROP TABLE IF EXISTS a2a_shopify_link_evidence")
        await database.execute("DROP TABLE merchant_stores")
        if existing:
            await database.execute(f"ALTER TABLE {previous} RENAME TO merchant_stores")


async def test_cold_preview_then_fresh_start_then_same_key_replay(client, connected, monkeypatch):
    before = await unchanged_state()
    response = await client.post(LINK_PREPARE, json=preview())
    assert response.status_code == 200, response.text
    assert await unchanged_state() == before
    assert await database.fetch_val("SELECT COUNT(*) FROM a2a_shopify_link_evidence") == 0
    assert TOKEN not in response.text
    selection = response.json()["selection"]
    assert selection["variant_id"] == VID and selection["merchant_domain"] == DOMAIN
    assert selection["unit_price_minor"] == 1450 and selection["quantity"] == 2
    assert selection["product_name"] == "New Shade" and selection["variant_title"] == "Blue"
    opened = await client.post(DOOR, json=start())
    assert opened.status_code == 202, opened.text
    pid = opened.json()["purchase_id"]
    row = dict(await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id=:id", {"id": pid}))
    evidence = dict(await database.fetch_one("SELECT * FROM a2a_shopify_link_evidence WHERE purchase_id=:id", {"id": pid}))
    assert evidence["merchant_id"] == STORE["merchant_id"] and evidence["vendor"] == "Brand A"
    assert evidence["quantity"] == row["quantity"] == 2 and evidence["variant_id"] == VID
    assert evidence["unit_minor"] == row["our_price_minor"] == 1450
    assert evidence["product_key"] == row["product_key"] == selection["product_key"]
    assert row["checkout_url"].startswith(f"https://{DOMAIN}/cart/{VID}:2?") and "pivota_click_id" in row["checkout_url"]
    assert await database.fetch_val("SELECT merchant_id FROM surface_click_events") == STORE["merchant_id"]
    assert await database.fetch_val("SELECT COUNT(*) FROM catalog_products") == 1
    assert await database.fetch_val("SELECT COUNT(*) FROM catalog_skus") == 1
    assert await database.fetch_val("SELECT COUNT(*) FROM external_product_seeds") == 1
    monkeypatch.delenv(live._SWITCH)
    replay = await client.post(DOOR, json=start())
    assert replay.status_code == 202 and replay.json()["purchase_id"] == pid
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 1
    assert len(connected.calls) == 2
    for call in connected.calls:
        assert str(call.url) == "https://fixture.myshopify.com/api/2026-04/graphql.json"
        assert call.headers["X-Shopify-Storefront-Access-Token"] == TOKEN
        body = json.loads(call.content)
        assert body["variables"] == {"id": "gid://shopify/ProductVariant/" + VID}
        assert "mutation" not in body["query"] and "@inContext(country: US)" in body["query"]
        assert "quantityAvailable" in body["query"]
    checks = []

    async def excluded(**kw):
        checks.append(kw)
        raise live.sx.SellerRefused("seller_excluded")

    monkeypatch.setattr(live.sx, "require_seller_not_excluded", excluded)
    step = SimpleNamespace(row=row)
    assert await worker._seller_cause(step) == "seller_excluded"
    assert checks == [{"domain": DOMAIN, "merchant_id": STORE["merchant_id"], "brand": "Brand A",
                       "market": "US", "worker": True, "surface": "a2a_rail", "require_live": False}]
    await database.execute("DELETE FROM a2a_shopify_link_evidence")
    assert await worker._seller_cause(step) == "seller_check_unavailable"



@pytest.mark.parametrize("path,value", [
    ("shop.primaryDomain.host", "other.example"), ("localization.country.isoCode", "CA"),
    ("localization.country.currency.isoCode", "CAD"), ("node.__typename", "Product"),
    ("node.id", "gid://shopify/ProductVariant/420"), ("node.product.handle", "another"),
    ("node.product.onlineStoreUrl", URL + "-another"), ("node.product.id", "gid://shopify/Page/123"),
    ("node.product.vendor", ""), ("node.product.availableForSale", False), ("node.availableForSale", False),
    ("node.currentlyNotInStock", True), ("node.requiresShipping", False), ("node.requiresComponents", True),
    ("node.product.requiresSellingPlan", True), ("node.quantityAvailable", 1), ("node.quantityAvailable", True),
    ("node.quantityAvailable", None), ("node.quantityRule.minimum", 3), ("node.quantityRule.maximum", 1),
    ("node.quantityRule.increment", 3), ("node.quantityPriceBreaks.nodes", [{"minimumQuantity": 2}]),
    ("node.price.amount", "14.505"), ("node.price.amount", 14.50), ("node.price.currencyCode", "EUR"),
])
async def test_cold_create_rechecks_identity_stock_and_money(client, connected, path, value):
    data = connected.response["data"]
    for part in path.split(".")[:-1]:
        data = data[part]
    data[path.split(".")[-1]] = value
    before = await unchanged_state()
    for route, body in [(LINK_PREPARE, preview()), (DOOR, start())]:
        response = await client.post(route, json=body)
        assert response.status_code == 409 and "selection" not in response.json(), response.text
    assert len(connected.calls) == 2
    assert await unchanged_state() == before
    assert await database.fetch_val("SELECT COUNT(*) FROM a2a_shopify_link_evidence") == 0
    assert await database.fetch_val("SELECT COUNT(*) FROM a2a_rail_purchases") == connected.previous_purchases


@pytest.mark.parametrize("case", ["dark", "missing", "bogus", "duplicate", "disabled", "wrong_owner",
                                  "token", "credential", "wrong_shop", "tierb", "migration", "scope"])
async def test_cold_fail_closed_before_any_store_request(
    client, connected, case, monkeypatch, prepare_auth_app,
):
    from routes.agent_auth import get_agent_context
    if case == "dark":
        monkeypatch.delenv(live._SWITCH)
    elif case == "missing":
        monkeypatch.delenv(live._STORES)
    elif case == "bogus":
        monkeypatch.setenv(live._STORES, json.dumps([{**STORE, "shop_domain": "other.example"}]))
    elif case == "duplicate":
        await database.execute("INSERT INTO merchant_stores SELECT 'second','other',platform,domain,status,api_key "
                               "FROM merchant_stores")
    elif case == "migration":
        await database.execute("DROP TABLE a2a_shopify_link_evidence")
    elif case == "tierb":
        await database.execute("DELETE FROM tierb_cart_link_eligibility")
    elif case == "scope":
        caller = await prepare_auth_app.dependency_overrides[get_agent_context]()
        monkeypatch.setattr(caller, "allowed_merchants", ["other"])
    else:
        stmt = {"disabled": "status='disabled'", "wrong_owner": "merchant_id='other'",
                "token": "api_key='{}'", "wrong_shop": "domain='malicious.example'",
                "credential": """api_key='{"storefront_access_token":"shpat_never_use_admin_here"}'"""}[case]
        monkeypatch.setenv("SHOPIFY_STOREFRONT_ALLOW_GLOBAL_TOKEN", "true")
        monkeypatch.setenv("SHOPIFY_STOREFRONT_ACCESS_TOKEN", TOKEN)
        await database.execute("UPDATE merchant_stores SET " + stmt)
    for route, body in [(LINK_PREPARE, preview()), (DOOR, start())]:
        refusal = await client.post(route, json=body)
        assert refusal.status_code in (404, 409), refusal.text
    assert not connected.calls
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 0


@pytest.mark.parametrize("case", ["expired", "redirect", "graphql", "currency", "reprice", "api_version",
                                  "unavailable", "limit", "seller_excluded", "stock", "revoked", "oversize"])
async def test_cold_selection_cannot_authorize_a_changed_purchase(client, connected, monkeypatch, case):
    response = await client.post(LINK_PREPARE, json=preview())
    assert response.status_code == 200, response.text
    node = connected.response["data"]["node"]
    if case == "expired":
        connected.headers["Date"] = email.utils.formatdate(100, usegmt=True)
    elif case == "redirect":
        connected.status = 302
        connected.headers["Location"] = "https://untrusted.example/"
    elif case == "graphql":
        connected.response["errors"] = [{"message": TOKEN}]
    elif case == "currency":
        node["price"]["currencyCode"] = "EUR"
    elif case == "reprice":
        node["price"]["amount"] = "15.00"
    elif case == "api_version":
        connected.headers["X-Shopify-API-Version"] = "unstable"
    elif case == "unavailable":
        connected.status = 503
    elif case == "limit":
        monkeypatch.setenv("A2A_RAIL_MAX_TOTAL_MINOR", "USD:2500")
    elif case == "seller_excluded":
        async def excluded(**kwargs):
            if kwargs.get("brand") == "Brand A":
                raise live.sx.SellerRefused("seller_excluded")
        monkeypatch.setattr(live.sx, "require_seller_not_excluded", excluded)
    elif case == "stock":
        node["quantityAvailable"] = 1
    elif case == "revoked":
        fetch = live._fetch

        async def revoke(*args):
            result = await fetch(*args)
            await database.execute("UPDATE merchant_stores SET status='disabled'")
            return result
        monkeypatch.setattr(live, "_fetch", revoke)
    elif case == "oversize":
        connected.response["noise"] = "x" * 33000
    refusal = await client.post(DOOR, json=start())
    assert refusal.status_code in (404, 409), refusal.text
    assert TOKEN not in refusal.text
    if case in {"seller_excluded", "reprice", "expired", "limit"}:
        assert error(refusal) == {"seller_excluded": "seller_excluded", "reprice": "price_changed",
                                  "expired": "row_price_stale", "limit": "amount_over_limit"}[case]
    assert len(connected.calls) == 2
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 0
    assert await database.fetch_val("SELECT COUNT(*) FROM a2a_rail_purchases") == connected.previous_purchases


async def test_cold_is_not_a_catalog_fallback(client, connected):
    known = await client.post(LINK_PREPARE, json=url_body())
    assert known.status_code == 200 and known.json()["selection"]["unit_price_minor"] == 1399
    await database.execute("UPDATE catalog_products SET suppression_reason='blocked'")
    for request in (url_body(), url_body(URL), url_body(variant_id=VID)):
        refused = await client.post(LINK_PREPARE, json=request)
        assert refused.status_code == 409, refused.text
    await add_seed("withdrawn", url=URL)
    await database.execute("UPDATE external_product_seeds SET status='inactive'")
    refused = await client.post(DOOR, json=start())
    assert refused.status_code == 409 and not connected.calls


async def test_cold_never_unmarked_or_noncanonical(client, connected):
    for change in ({"payment_preference": {"rail": "a2a"}}, {"product_url": URL + "?size=L"},
                   {"product_url": URL.replace("/products", "/collections/lip/products")}):
        response = await client.post(DOOR, json={**start(), **change})
        assert response.status_code in (400, 404, 409), response.text
    assert not connected.calls


async def test_evidence_fails_atomically_with_the_purchase(client, connected, monkeypatch):
    async def fail(*args):
        raise RuntimeError(TOKEN)

    monkeypatch.setattr(live, "save", fail)
    response = await client.post(DOOR, json=start())
    assert response.status_code == 503 and TOKEN not in response.text
    assert await database.fetch_val("SELECT COUNT(*) FROM a2a_rail_purchases") == connected.previous_purchases
    for table in ("a2a_shopify_link_evidence", "reap_agentic_purchase_keys"):
        assert await database.fetch_val(f"SELECT COUNT(*) FROM {table}") == 0



async def _open_step(client):
    opened = await client.post(DOOR, json=start())
    assert opened.status_code == 202, opened.text
    pid = opened.json()["purchase_id"]
    row = dict(await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id=:id", {"id": pid}))
    releases = []

    async def release(*args):
        releases.append(args)
        return True

    return SimpleNamespace(row=row, id=pid, worker="test-live", release=release, releases=releases)


async def test_worker_rechecks_live_item_at_token_relay_and_confirmation(client, connected, monkeypatch):
    step = await _open_step(client)
    # Disable new live starts without interrupting existing purchases. The allowlist still pins this shop.
    monkeypatch.delenv(live._SWITCH)
    step.row["state"] = "quoting"
    assert await worker._run_condition_refusal(step) is None
    step.row["state"] = "awaiting_authorization"
    assert await worker._run_condition_at_relay(step) is None
    assert len(connected.calls) == 3 and not step.releases
    step.row.update(state="paying", last_error_code=worker.CHECKOUT_CONFIRM_PENDING_CHECK, quoted_total_minor=4000)
    cards = SimpleNamespace(cards=[SimpleNamespace(data={"merchant": DOMAIN})])
    pending = []

    async def mark(pid, actor, operation):
        pending.append(operation)
        return None  # simulate a lost claim before the send

    monkeypatch.setattr(worker.ledger, "mark_pending_write", mark)
    assert await worker._checkout_confirm(step, cards) == "lost"
    assert pending == [worker.CHECKOUT_CONFIRM_ACTION] and len(connected.calls) == 4
    # The setup took long enough for the seller to change its price. No amount appears
    # on the confirm card, so the independent pre-confirm check must catch it.
    connected.response["data"]["node"]["price"]["amount"] = "14.51"
    assert await worker._checkout_confirm(step, cards) == "lost"
    assert pending == [worker.CHECKOUT_CONFIRM_ACTION, worker.CHECKOUT_CANCEL_ACTION]
    assert len(connected.calls) == 5
    for change in [{"pending_write": worker.CHECKOUT_CONFIRM_ACTION}, {"checkout_task_id": "task"},
                   {"last_error_code": worker.CHECKOUT_CONFIRM_NOT_SENT}]:
        earlier = step.row.copy()
        step.row.update(change)
        assert await worker._checkout_confirm(step, cards) == "lost"
        step.row = earlier
    assert len(connected.calls) == 5 and len(pending) == 2


@pytest.fixture
def fast_steps(monkeypatch):
    """The rail's quick pace (a2a_rail_pace): a buyer on the approval page is asked about every few seconds."""
    from services.payment_orchestration import a2a_rail_pace

    monkeypatch.setenv(a2a_rail_pace.FAST_STEPS_ENV, "1")
    live._KEPT_PROOFS.clear()
    yield
    live._KEPT_PROOFS.clear()


async def test_a_relay_asked_every_few_seconds_reads_the_store_once_and_the_confirm_reads_it_again(
        client, connected, monkeypatch, fast_steps):
    step = await _open_step(client)
    step.row["state"] = "awaiting_authorization"
    assert len(connected.calls) == 1
    for _ in range(3):
        assert await worker._run_condition_at_relay(step) is None
    assert len(connected.calls) == 2
    # The price moves. The read that stands does not know it; the check before the submission does.
    connected.response["data"]["node"]["price"]["amount"] = "14.51"
    assert await worker._run_condition_at_relay(step) is None and len(connected.calls) == 2
    step.row.update(state="paying", last_error_code=worker.CHECKOUT_CONFIRM_PENDING_CHECK, quoted_total_minor=4000)
    monkeypatch.setattr(worker.pace, "CONFIRM_CHECK_AGAIN_SECONDS", 0)
    pending = []

    async def mark(pid, actor, operation):
        pending.append(operation)

    monkeypatch.setattr(worker.ledger, "mark_pending_write", mark)
    assert await worker._checkout_confirm(step, SimpleNamespace(cards=[SimpleNamespace(data={"merchant": DOMAIN})])) == "lost"
    assert pending == [worker.CHECKOUT_CANCEL_ACTION]  # never the confirm
    assert len(connected.calls) == 4  # read at the confirm, and once more: an unmet check may be a store that was busy


@pytest.mark.parametrize("change", ["seller", "price", "cart", "address"])
async def test_what_is_ours_is_checked_every_time_the_stores_read_stands(client, connected, monkeypatch, fast_steps, change):
    step = await _open_step(client)
    step.row["state"] = "awaiting_authorization"
    assert await worker._run_condition_at_relay(step) is None and len(connected.calls) == 2
    expected = worker.SELLER_CHECK_UNAVAILABLE
    if change == "seller":
        async def excluded(**kw):
            raise live.sx.SellerRefused(worker.SELLER_EXCLUDED)

        monkeypatch.setattr(live.sx, "require_seller_not_excluded", excluded)
        expected = worker.SELLER_EXCLUDED
    elif change == "price":
        step.row["our_price_minor"] += 1
    elif change == "cart":
        step.row["checkout_url"] = step.row["checkout_url"].replace(":2?", ":1?")
    else:
        step.row["shipping_address"] = {"country": "CA"}
    assert await worker._seller_cause(step, kept=True) == expected
    assert len(connected.calls) == 2


@pytest.mark.parametrize("aged", ["started", "observed_at"])
async def test_a_read_that_is_no_longer_fresh_does_not_stand(client, connected, monkeypatch, fast_steps, aged):
    """By our clock and by the store's own: a few seconds short of what a read may be, for the requests that follow."""
    import dataclasses

    step = await _open_step(client)
    assert await worker._seller_cause(step, kept=True) is None and len(connected.calls) == 2
    proof = live._KEPT_PROOFS[step.id]
    live._KEPT_PROOFS[step.id] = dataclasses.replace(proof, **{aged: getattr(proof, aged) - 6})
    assert await worker._seller_cause(step, kept=True) is None and len(connected.calls) == 2
    assert live._KEPT_PROOFS[step.id].started <= proof.started  # used again is not read again: it gets no younger
    live._KEPT_PROOFS[step.id] = dataclasses.replace(proof, **{aged: getattr(proof, aged) - 14})
    assert await worker._seller_cause(step, kept=True) is None and len(connected.calls) == 3


async def test_only_a_check_that_passed_is_kept_and_only_for_its_own_purchase(client, connected, monkeypatch, fast_steps):
    step = await _open_step(client)
    node = connected.response["data"]["node"]
    node["price"]["amount"] = "14.51"
    for calls in (2, 3):
        assert await worker._seller_cause(step, kept=True) == worker.SELLER_CHECK_UNAVAILABLE
        assert len(connected.calls) == calls and not live._KEPT_PROOFS
    node["price"]["amount"] = "14.50"
    assert await worker._seller_cause(step, kept=True) is None and list(live._KEPT_PROOFS) == [step.id]
    assert live._kept_proof("ap_another") is None
    for n in range(600):
        live._keep_proof(f"ap_{n}", live._KEPT_PROOFS.get(step.id))
    assert len(live._KEPT_PROOFS) == 500


async def test_only_the_check_at_the_relay_is_kept(client, connected, fast_steps):
    """Not the one before the token is asked for: that one is minutes old by the time the buyer has approved."""
    step = await _open_step(client)
    assert await worker._pre_send_seller_cause(step, at_relay=False) is None and not live._KEPT_PROOFS
    assert await worker._pre_send_seller_cause(step, at_relay=True) is None and list(live._KEPT_PROOFS) == [step.id]
    assert len(connected.calls) == 3
    assert await worker._pre_send_seller_cause(step, at_relay=False) is None and len(connected.calls) == 4


async def test_with_the_quick_pace_off_every_relay_reads_the_store(client, connected, monkeypatch):
    step = await _open_step(client)
    step.row["state"] = "awaiting_authorization"
    for calls in (2, 3, 4):
        assert await worker._run_condition_at_relay(step) is None and len(connected.calls) == calls
    assert not live._KEPT_PROOFS


@pytest.mark.parametrize("case", [
    "price", "stock", "shipping", "shop", "vendor", "product_id", "variant_id", "country",
    "no_click", "different_click", "address", "quantity", "expired", "aged", "revoked",
    "rotated", "not_allowed", "error", "redirect",
])
async def test_worker_blocks_drift_before_token_and_relay(client, connected, case, monkeypatch):
    step = await _open_step(client)
    row = step.row
    data = connected.response["data"]
    node = data["node"]
    if case == "price":
        node["price"]["amount"] = "14.51"
    elif case == "stock":
        node["quantityAvailable"] = 1
    elif case == "shipping":
        node["requiresShipping"] = False
    elif case == "shop":
        data["shop"]["primaryDomain"]["host"] = "other.example"
    elif case == "vendor":
        node["product"]["vendor"] = "Different Vendor"
    elif case == "product_id":
        node["product"]["id"] = "gid://shopify/Product/9002"
    elif case == "variant_id":
        node["id"] = "gid://shopify/ProductVariant/123"
    elif case == "country":
        row["checkout_url"] = row["checkout_url"].replace("country=US", "country=GB")
    elif case == "no_click":
        row["checkout_url"] = row["checkout_url"].split("?")[0] + "?country=US"
    elif case == "different_click":
        click = live.reap_cart_link.cart_link_click_id(row["checkout_url"])
        row["checkout_url"] = row["checkout_url"].replace(click, "clk_" + "1" * 24)
    elif case == "address":
        row["shipping_address"] = {"country": "CA"}
    elif case == "quantity":
        row["checkout_url"] = row["checkout_url"].replace(":2?", ":1?")
    elif case == "expired":
        connected.headers["Date"] = email.utils.formatdate(100, usegmt=True)
    elif case == "aged":
        await database.execute("UPDATE a2a_shopify_link_evidence SET observed_at=1")
    elif case == "revoked":
        await database.execute("UPDATE merchant_stores SET status='disabled'")
    elif case == "rotated":
        await database.execute("UPDATE merchant_stores SET domain='reassigned.myshopify.com'")
        monkeypatch.setenv(live._STORES, json.dumps([{**STORE, "shop_domain": "reassigned.myshopify.com"}]))
    elif case == "not_allowed":
        monkeypatch.delenv(live._STORES)
    elif case == "error":
        connected.status = 503
    elif case == "redirect":
        connected.status = 307
        connected.headers["Location"] = "https://untrusted.example"
    row["state"] = "quoting"
    assert await worker._run_condition_refusal(step) == worker.SELLER_CHECK_UNAVAILABLE
    row["state"] = "awaiting_authorization"
    assert await worker._run_condition_at_relay(step) == worker.SELLER_CHECK_UNAVAILABLE
    assert step.releases == [(worker.POLL_RETRY, worker.SELLER_CHECK_UNAVAILABLE)] * 2
    if case in {"country", "no_click", "different_click", "address", "quantity", "aged", "revoked",
                "rotated", "not_allowed"}:
        assert len(connected.calls) == 1  # invalid local evidence blocks the remote request as well
    else:
        assert len(connected.calls) == 3
    assert all(call.url.host == STORE["shop_domain"] for call in connected.calls)
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 1


async def test_double_listed_store_never_invokes_the_live_shopify_adapter(client, connected, monkeypatch):
    from routes import agent_commerce_woo_cart as woo_cart

    monkeypatch.setenv(woo_cart.ENABLED_ENV, "1")
    monkeypatch.setenv(woo_cart.MERCHANTS_ENV, DOMAIN)
    for route, body in ((LINK_PREPARE, preview()), (DOOR, start())):
        response = await client.post(route, json=body)
        assert response.status_code == 404, response.text
    assert not connected.calls
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 0


def test_318_is_hand_applied_in_one_transaction_part_and_never_read_by_the_boot_runner():
    from db.sql_migrations import is_hand_applied_migration, list_migration_files

    assert is_hand_applied_migration(str(MIGRATION))
    assert MIGRATION.name not in {Path(p).name for p in list_migration_files(str(MIGRATION.parents[2]))}
    statements = _one_part(MIGRATION)
    assert [s.split()[0] for s in statements] == ["SET", "SET", "CREATE", "DO"]
    assert "public.a2a_rail_purchases" in statements[2] and "search_path = pg_catalog, pg_temp" in statements[1]
    [down] = _one_part(DOWN)
    assert down.startswith("DO $down$") and "RAISE EXCEPTION" in down


@pytest.mark.skipif(not IS_POSTGRES, reason="the shape check and the down refusal are PostgreSQL")
async def test_318_refuses_a_table_of_another_shape_and_reruns_cleanly_on_its_own():
    from db.a2a_rail_ledger import ensure_a2a_rail_schema

    await ensure_a2a_rail_schema()
    await database.execute("DROP TABLE IF EXISTS public.a2a_shopify_link_evidence")
    try:
        await database.execute("CREATE TABLE public.a2a_shopify_link_evidence (purchase_id VARCHAR(40) PRIMARY KEY, "
                               "click_id VARCHAR(64) NOT NULL UNIQUE)")
        with pytest.raises(Exception, match="318 refused"):
            await apply_318()
        columns = await database.fetch_val(
            "SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = 'public' "
            "AND table_name = 'a2a_shopify_link_evidence'")
        assert columns == 2  # rolled back whole: nothing was added to the partial table
        await database.execute("DROP TABLE public.a2a_shopify_link_evidence")
        await apply_318()
        await apply_318()  # a rerun on the right shape changes nothing and passes its own check
    finally:
        await database.execute("DROP TABLE IF EXISTS public.a2a_shopify_link_evidence")


@pytest.mark.skipif(not IS_POSTGRES, reason="the down file is PostgreSQL")
async def test_318_down_is_refused_while_evidence_exists_and_drops_the_empty_table(client, connected):
    step = await _open_step(client)
    assert await database.fetch_val("SELECT COUNT(*) FROM a2a_shopify_link_evidence") == 1
    with pytest.raises(Exception, match="318 down refused"):
        await apply_318(DOWN)
    assert await database.fetch_val("SELECT COUNT(*) FROM a2a_shopify_link_evidence") == 1
    await database.execute("DELETE FROM a2a_shopify_link_evidence WHERE purchase_id = :id", {"id": step.id})
    await apply_318(DOWN)
    assert await database.fetch_val("SELECT to_regclass('public.a2a_shopify_link_evidence') IS NULL")


from tests.store_check_fixtures import apply_331, reset_store_checks, verdict_rows  # noqa: E402,F401


@pytest.fixture
async def public_shop(connected, monkeypatch):
    """Same real routes with no installed merchant or Storefront credential."""
    await reset_store_checks()
    await database.execute("DELETE FROM merchant_stores")
    monkeypatch.delenv(live._STORES)
    monkeypatch.delenv(live._SWITCH)
    monkeypatch.setenv(live._PUBLIC_SWITCH, "1")
    monkeypatch.setattr(live.tierb_cart_link_merchants, "load_merchants",
                        lambda: [live.tierb_cart_link_merchants.Merchant(DOMAIN, "US")])

    async def resolve(host):
        assert host == DOMAIN
        return ["93.184.215.14"]

    monkeypatch.setattr(live.pinned_fetch, "_resolve", resolve)
    data = connected.response["data"]
    data["shop"].update(id="gid://shopify/Shop/987654", name="Brand A")
    del data["node"]["quantityAvailable"]
    data["node"]["product"]["vendor"] = "Different Vendor"
    return connected


async def test_tokenless_hosted_prepare_create_replay_and_worker(
    client, public_shop, monkeypatch, prepare_auth_app,
):
    import routes.agent_commerce_purchases as routes
    from reap_selection_prepare_cases import SELLER
    from routes.agent_auth import get_agent_context

    if IS_POSTGRES:
        async with database.transaction():
            for statement in _one_part(MIGRATION.with_name("329_a2a_hosted_terms_version.sql.disabled")):
                await database.execute(statement)
    caller = await prepare_auth_app.dependency_overrides[get_agent_context]()
    monkeypatch.setattr(caller, "allowed_merchants", [SELLER])
    monkeypatch.setitem(prepare_auth_app.dependency_overrides, routes.purchase_buyer,
                        lambda: routes.OAuthBuyer(pilot=True, checkout_scope=True, agent_user_ref=caller.agent_user_ref))
    monkeypatch.setattr(routes, "hosted_terms", lambda: "terms-v1")
    monkeypatch.setenv("MCP_PURCHASE_OAUTH_ENABLED", "1")
    before = await unchanged_state()
    result = await client.post(LINK_PREPARE, json=dict(preview(), quantity=1))
    assert result.status_code == 200, result.text
    assert await unchanged_state() == before
    body = result.json()
    assert body["consent_version"] == "terms-v1" and body["consent_mode"] == "hosted"
    assert body["consent_required"] is True
    assert body["selection"]["unit_price_minor"] == 1450
    assert body["selection"]["variant_id"] == VID
    assert body["selection"]["variant_title"] == "Blue"
    assert await database.fetch_val("SELECT COUNT(*) FROM a2a_shopify_link_evidence") == 0
    request = dict(start(), quantity=1)
    request["buyer"]["consent_version"] = body["consent_version"]
    opened = await client.post(DOOR, json=request)
    assert opened.status_code == 202, opened.text
    pid = opened.json()["purchase_id"]
    row = dict(await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id=:id", {"id": pid}))
    assert row["hosted_terms_version"] == "terms-v1"
    assert row["consented_at"] is None and row["consent_version"] is None
    assert row["checkout_url"].startswith(f"https://{DOMAIN}/cart/{VID}:1?")
    evidence = await database.fetch_one("SELECT * FROM a2a_shopify_link_evidence WHERE purchase_id=:id", {"id": pid})
    assert evidence["merchant_id"] == SELLER and evidence["vendor"] == "Different Vendor"
    assert evidence["store_id"] == "sf.987654" and evidence["shop_domain"] == DOMAIN
    assert evidence["product_key"] == body["selection"]["product_key"] == row["product_key"]
    assert evidence["unit_minor"] == 1450 and evidence["available"] == 1
    assert await database.fetch_val("SELECT merchant_id FROM surface_click_events") == SELLER
    after = await unchanged_state()
    for table in ("catalog_products", "catalog_skus", "catalog_offers", "external_product_seeds"):
        assert before[table] == after[table]
    assert await database.fetch_val("SELECT COUNT(*) FROM merchant_stores") == 0
    monkeypatch.delenv(live._PUBLIC_SWITCH)
    replay = await client.post(DOOR, json=request)
    assert replay.status_code == 202 and replay.json()["purchase_id"] == pid
    assert (await client.post(DOOR, json=dict(request, quantity=2))).status_code == 409
    assert len(public_shop.calls) == 2
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 1
    step = SimpleNamespace(row=row)
    assert await worker._seller_cause(step) is None
    assert len(public_shop.calls) == 3
    assert public_shop.transport._pool._network_backend._pins == {DOMAIN: ["93.184.215.14"]}
    for call in public_shop.calls:
        assert str(call.url) == f"https://{DOMAIN}/api/2026-04/graphql.json"
        assert not {"authorization", "cookie", "x-shopify-storefront-access-token"} & set(call.headers)
        query = json.loads(call.content)
        assert query["variables"] == {"id": "gid://shopify/ProductVariant/" + VID}
        assert "quantityAvailable" not in query["query"] and "mutation" not in query["query"]
        assert "id name primaryDomain" in query["query"]
        assert "$inventory" not in query["query"] and "$shopIdentity" not in query["query"]
        assert "@inContext(country: US)" in query["query"]
    data = public_shop.response["data"]
    for obj, key, changed in [(data["shop"], "id", "gid://shopify/Shop/123"),
                              (data["shop"], "name", "Different Seller"),
                              (data["node"], "availableForSale", False),
                              (data["node"]["price"], "amount", "14.51")]:
        original = obj[key]
        obj[key] = changed
        assert await worker._seller_cause(step) == "seller_check_unavailable"
        obj[key] = original


@pytest.mark.parametrize("case", ["off", "foreign", "installed", "malformed", "dns", "scope", "migration",
                                  "units", "shop", "host", "variant", "url", "market", "sold_out",
                                  "backorder", "minimum", "currency", "stale", "redirect", "seller_excluded",
                                  "cached", "compressed"])
async def test_tokenless_rejects_unverified_selection(
    client, public_shop, case, monkeypatch, prepare_auth_app,
):
    from routes.agent_auth import get_agent_context
    data = public_shop.response["data"]
    node = data["node"]
    if case == "off":
        monkeypatch.delenv(live._PUBLIC_SWITCH)
    elif case == "foreign":
        monkeypatch.setattr(live.tierb_cart_link_merchants, "load_merchants", lambda: [])
    elif case == "installed":
        monkeypatch.setenv(live._STORES, json.dumps([STORE]))
    elif case == "malformed":
        monkeypatch.setenv(live._STORES, "invalid")
    elif case == "dns":
        async def mixed_answer(host):
            return ["93.184.215.14", "127.0.0.1"]
        monkeypatch.setattr(live.pinned_fetch, "_resolve", mixed_answer)
    elif case == "scope":
        caller = await prepare_auth_app.dependency_overrides[get_agent_context]()
        monkeypatch.setattr(caller, "allowed_merchants", ["unrelated_seller"])
    elif case == "migration":
        await database.execute("DROP TABLE a2a_shopify_link_evidence")
    elif case == "shop":
        data["shop"]["id"] = "gid://shopify/Product/123"
    elif case == "host":
        data["shop"]["primaryDomain"]["host"] = "other.example"
    elif case == "variant":
        node["id"] = "gid://shopify/ProductVariant/123"
    elif case == "url":
        node["product"]["onlineStoreUrl"] = URL + "-similar"
    elif case == "market":
        data["localization"]["country"]["isoCode"] = "CA"
    elif case == "sold_out":
        node["availableForSale"] = False
    elif case == "backorder":
        node["currentlyNotInStock"] = True
    elif case == "minimum":
        node["quantityRule"]["minimum"] = 2
    elif case == "currency":
        node["price"]["currencyCode"] = "CAD"
    elif case == "stale":
        public_shop.headers["Date"] = email.utils.formatdate(100, usegmt=True)
    elif case == "cached":
        public_shop.headers["Age"] = "38"
    elif case == "compressed":
        public_shop.headers["Content-Encoding"] = "gzip"
    elif case == "redirect":
        public_shop.status = 302
        public_shop.headers["Location"] = "https://other.example"
    elif case == "seller_excluded":
        async def deny_vendor(**kwargs):
            if kwargs.get("brand") == "Different Vendor":
                raise live.sx.SellerRefused("seller_excluded")
        monkeypatch.setattr(live.sx, "require_seller_not_excluded", deny_vendor)
    before = await unchanged_state()
    for route, payload in [(LINK_PREPARE, preview()), (DOOR, start())]:
        result = await client.post(route, json=dict(payload, quantity=2 if case == "units" else 1))
        assert result.status_code in (404, 409), result.text
    assert await unchanged_state() == before
    assert await database.fetch_val("SELECT COUNT(*) FROM a2a_rail_purchases") == public_shop.previous_purchases
    if case in ("off", "foreign", "installed", "malformed", "dns", "units", "migration"):
        assert not public_shop.calls


async def test_tokenless_read_never_carries_a_storefront_credential(public_shop):
    gid = "gid://shopify/ProductVariant/" + VID
    data, _ = await live._fetch(live.PublicHost(DOMAIN), None, gid)
    assert data["node"]["id"] == gid and len(public_shop.calls) == 1
    with pytest.raises(live.PurchaseRefused):
        await live._fetch(live.PublicHost(DOMAIN), TOKEN, gid)
    assert len(public_shop.calls) == 1


async def test_tokenless_does_not_override_indexed_rows_or_reuse_preview_price(client, public_shop):
    from reap_merchant_item_ref_cases import url_body as known_request
    original = await client.post(LINK_PREPARE, json=known_request())
    assert original.status_code == 200, original.text
    assert not public_shop.calls
    assert (await client.post(LINK_PREPARE, json=dict(preview(), quantity=1))).status_code == 200
    public_shop.response["data"]["node"]["price"]["amount"] = "14.51"
    changed = await client.post(DOOR, json=dict(start(), quantity=1))
    assert changed.status_code == 409, changed.text
    assert len(public_shop.calls) == 2
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 0


async def _one_read_for_two_kept_checks(step, requests, exclusions):
    """`worker_seller_cause(kept=True)` twice: the store is read for the first, the seller's exclusions for both."""
    await reset_store_checks()  # a rendered page costs a large part of the small budget the tests run with
    live._KEPT_PROOFS.clear()
    counts = []
    for _ in range(2):
        seen, asked = len(requests), exclusions.await_count
        assert await worker._seller_cause(step, kept=True) is None
        counts.append((len(requests) - seen, exclusions.await_count - asked))
    live._KEPT_PROOFS.clear()
    assert counts[0][0] >= 1 and counts[1][0] == 0 and counts[1][1] >= 1, counts


async def _the_check_starts_once_the_store_is_free(step, monkeypatch):
    """Another buyer's purchase is at the store, one request at a time. This check waits for it before its first read, and
    before the time it gives that read: the wait must not make it fail, right before a confirm of all moments."""
    from services.payment_orchestration import store_fetch_budget as budget, storefront_links

    await reset_store_checks()
    began, gone, there = [], [], asyncio.Event()

    def seen(owner, name):
        real = getattr(owner, name)

        async def read(*args, **kw):
            began.append(bool(gone))
            return await real(*args, **kw)

        patch.setattr(owner, name, read)

    async def another_purchase():
        token = budget.enter("agent_other", worker=True, one_at_a_time=True)
        try:
            async with budget.turn(DOMAIN):
                there.set()
                await asyncio.sleep(0.1)
                gone.append(True)
        finally:
            budget.leave(token)

    async def check():
        await there.wait()
        token = budget.enter("agent_this", worker=True, one_at_a_time=True)
        try:
            return await worker._seller_cause(step)
        finally:
            budget.leave(token)

    with monkeypatch.context() as patch:
        seen(live, "_public_proof")
        seen(storefront_links, "select")
        _, cause = await asyncio.gather(another_purchase(), check())
    assert cause is None and began == [True]


@pytest.fixture
async def dynamic_shop(client, public_shop, monkeypatch, prepare_auth_app, prepare_auth_agent):
    from unittest.mock import AsyncMock
    from routes import agent_commerce_purchases as routes
    from routes.agent_auth import get_agent_context
    from services.payment_orchestration import agenpaz_eligibility as policy

    caller = await prepare_auth_app.dependency_overrides[get_agent_context]()
    monkeypatch.setattr(caller, "allowed_merchants", ["merch_elsewhere"])
    monkeypatch.setattr(caller, "purchase_api_key_verified", True, raising=False)
    monkeypatch.setattr(caller, "can_access_merchant", lambda seller: seller in caller.allowed_merchants)
    monkeypatch.setenv(policy.AGENTS, f"agent_another,{prepare_auth_agent}")
    monkeypatch.delenv(policy.router.A2A_RAIL_MERCHANTS_ENV)
    monkeypatch.setattr(live.tierb_cart_link_merchants, "load_merchants", lambda: [])
    monkeypatch.setattr(routes.door_live_proof, "from_gateway", AsyncMock(return_value=True))
    real_condition = policy.agent_run_condition.agent_blocks.clear_answer
    monkeypatch.setattr(policy.agent_run_condition.agent_blocks, "clear_answer", AsyncMock(return_value=True))
    # A real buyer may arrive before any protocol census has run. This path
    # must not consult it, even when legacy enforcement is on.
    monkeypatch.setattr(policy.agent_run_condition.checkout_facts, "run_condition_answer",
                        AsyncMock(side_effect=AssertionError("protocol gate reached")))
    monkeypatch.setenv("PARTNER_AGENT_RUN_CONDITION_RAILS", "a2a")
    monkeypatch.setattr(routes.purchasability, "is_enforcement_enabled", lambda: True)
    store = SimpleNamespace(
        standing=AsyncMock(return_value=policy.admission.Standing(False, False)),
        may_show=AsyncMock(return_value=policy.admission.MayShow(False, "unverified", "no_served_tier")),
    )
    monkeypatch.setattr(policy.admission, "default_store", lambda: store)
    # Run the real checkout guard with the shared rollout unset. Only stub the live DB read.
    monkeypatch.delenv(policy.sx.FLAG_ENV, raising=False)
    monkeypatch.setattr(policy.sx, "_checkout_live_record", AsyncMock(return_value=None))
    if IS_POSTGRES:
        for name in ("329_a2a_hosted_terms_version.sql.disabled", "330_agenpaz_seller.sql.disabled"):
            async with database.transaction():
                for statement in _one_part(MIGRATION.with_name(name)):
                    await database.execute(statement)
    await database.execute("DELETE FROM tierb_cart_link_eligibility")
    await database.execute("""CREATE TABLE IF NOT EXISTS merchant_purchasability (
        merchant_domain TEXT, market_country TEXT, vantage TEXT, verdict TEXT, card_available BOOLEAN,
        landed_currency TEXT, positive_until TIMESTAMP, checked_at TIMESTAMP)""")
    await database.execute("DELETE FROM merchant_purchasability WHERE merchant_domain=:h", {"h": DOMAIN})
    try:
        yield SimpleNamespace(caller=caller, headers={policy.HEADER: policy.VERSION}, calls=public_shop.calls,
                              routes=routes, policy=policy, real_condition=real_condition, shop=public_shop)
    finally:
        await database.execute("DELETE FROM merchant_purchasability WHERE merchant_domain=:h", {"h": DOMAIN})


@pytest.mark.parametrize("buyer", ["hosted", "partner", "future", "indexed"])
async def test_dynamic_link_separate_agent_grant(client, dynamic_shop, buyer, prepare_auth_app, monkeypatch):
    from reap_selection_prepare_cases import SELLER
    d = dynamic_shop
    if buyer == "hosted":
        monkeypatch.setitem(prepare_auth_app.dependency_overrides, d.routes.purchase_buyer,
                            lambda: d.routes.OAuthBuyer(pilot=True, checkout_scope=True, agent_user_ref=d.caller.agent_user_ref))
        monkeypatch.setattr(d.routes, "hosted_terms", lambda: "terms-v1")
        monkeypatch.setenv("MCP_PURCHASE_OAUTH_ENABLED", "1")
    if buyer == "future":
        monkeypatch.setattr(d.caller, "agent_id", "agent_another")
        monkeypatch.setenv(d.policy.router.A2A_RAIL_PILOT_AGENT_IDS_ENV, "agent_another")
    before = await unchanged_state()
    read = d.policy.sx._checkout_live_record
    payload = url_body() if buyer == "indexed" else dict(preview(), quantity=1)
    res = await client.post(LINK_PREPARE, headers=d.headers, json=payload)
    assert res.status_code == 200, res.text
    assert await unchanged_state() == before
    selection = res.json()["selection"]
    assert selection["unit_price_minor"] == (1399 if buyer == "indexed" else 1450)
    assert any(call.args[0].merchant_id == SELLER for call in read.await_args_list)
    read.reset_mock()
    body = url_create_body(selection, "dynamic-link", payload["product_url"])
    body["payment_preference"] = {"rail": "a2a", "source": "link_policy"}
    if buyer == "hosted":
        assert res.json()["consent_mode"] == "hosted"
        body["buyer"]["consent_version"] = res.json()["consent_version"]
    result = await client.post(DOOR, headers=d.headers, json=body)
    assert result.status_code == 202, result.text
    pid = result.json()["purchase_id"]
    row = dict(await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id=:id", {"id": pid}))
    assert any(call.args[0].merchant_id == SELLER for call in read.await_args_list)
    read.reset_mock()
    assert row["agenpaz_seller_id"] == SELLER
    if buyer == "hosted":
        assert row["hosted_terms_version"] == "terms-v1" and row["consented_at"] is None
    assert d.caller.allowed_merchants == ["merch_elsewhere"] and not d.caller.can_access_merchant(SELLER)
    assert await database.fetch_val("SELECT COUNT(*) FROM merchant_stores") == 0
    assert len(d.calls) == (0 if buyer == "indexed" else 2)
    monkeypatch.delenv(d.policy.AGENTS)
    monkeypatch.delenv(live._PUBLIC_SWITCH)
    replay = await client.post(DOOR, json=body)
    assert replay.status_code == 202 and replay.json()["purchase_id"] == pid
    from unittest.mock import AsyncMock
    step = SimpleNamespace(row=row, id=pid, worker="worker")
    assert await worker._seller_cause(step) is None
    assert any(call.args[0].merchant_id == SELLER for call in read.await_args_list)
    if buyer != "indexed":  # a catalog item is proven from the catalog: no store read to keep
        await _one_read_for_two_kept_checks(step, d.calls, read)
        await _the_check_starts_once_the_store_is_free(step, monkeypatch)
    read.reset_mock()
    record = AsyncMock(return_value="recorded")
    monkeypatch.setattr(worker.agent_blocks, "record_block", record)
    await worker._record_challenge(step, "captcha-failed")
    record.assert_awaited_once_with("a2a", DOMAIN, "captcha",
                                    source=worker.agent_blocks.SOURCE_WORKER, purchase_id=pid)
    n = len(d.calls)
    d.policy.agent_run_condition.agent_blocks.clear_answer.return_value = False
    assert await worker._seller_cause(step) == "seller_check_unavailable"
    row.update(state="paying", last_error_code=worker.CHECKOUT_CONFIRM_PENDING_CHECK, quoted_total_minor=4000)
    cards = SimpleNamespace(cards=[_guest_card()])
    mark = AsyncMock(return_value=None)
    monkeypatch.setattr(worker.ledger, "mark_pending_write", mark)
    assert await worker._checkout_confirm(step, cards) == "lost"
    mark.assert_awaited_once_with(pid, "worker", worker.CHECKOUT_CANCEL_ACTION)
    assert len(d.calls) == n


async def test_dynamic_indexed_create_never_takes_a_gateway_door_read(client, dynamic_shop, monkeypatch):
    """A dynamic AgenPaz attempt is admitted and priced by its own checks. A store read the gateway proved belongs to
    the door_live lane and to a product selection's approve (tests/test_agent_product_selections_door_read.py):
    it never reaches this attempt's loader, even with the proof on and the gateway identity verified."""
    from a2a_door_live_proof_cases import found
    from routes import agent_commerce_reap as reap_routes

    d = dynamic_shop
    monkeypatch.setenv(d.routes.door_live_proof.A2A_DOOR_LIVE_PROOF_ENABLED_ENV, "1")
    res = await client.post(LINK_PREPARE, headers=d.headers, json=url_body())
    assert res.status_code == 200, res.text
    body = url_create_body(res.json()["selection"], "dynamic-door-read", url_body()["product_url"])
    body["payment_preference"] = {"rail": "a2a", "source": "link_policy"}
    body["door_read"] = found()
    real, seen = reap_routes._load_cart_link_item, []

    async def load(**kwargs):
        seen.append(set(kwargs))
        return await real(**kwargs)

    monkeypatch.setattr(reap_routes, "_load_cart_link_item", load)
    result = await client.post(DOOR, headers=d.headers, json=body)
    assert result.status_code == 202, result.text
    assert len(seen) == 1 and "door_read" not in seen[0]


@pytest.mark.parametrize("case", [
    "other", "wildcard", "checkout_token", "empty_scope", "unverified", "no_header", "version",
    "block", "unreadable", "store_negative", "checkout_negative",
    "seller_excluded", "disabled", "untagged",
])
async def test_dynamic_link_fails_closed_after_prepare(client, dynamic_shop, monkeypatch, case):
    d = dynamic_shop
    payload = dict(preview(), quantity=1)
    assert (await client.post(LINK_PREPARE, headers=d.headers, json=payload)).status_code == 200
    body = dict(start(), quantity=1)
    if case in ("other", "wildcard"):
        monkeypatch.setenv(d.policy.AGENTS, "*" if case == "wildcard" else "other")
    elif case == "checkout_token":
        monkeypatch.setattr(d.caller, "purchase_api_key_verified", False)
    elif case == "empty_scope":
        monkeypatch.setattr(d.caller, "allowed_merchants", [])
    elif case == "unverified":
        d.routes.door_live_proof.from_gateway.return_value = False
    elif case == "no_header":
        d.headers.clear()
    elif case == "version":
        d.headers[d.policy.HEADER] = "no"
    elif case in ("block", "unreadable"):
        d.policy.agent_run_condition.agent_blocks.clear_answer.return_value = False if case == "block" else None
    elif case == "seller_excluded":
        d.policy.sx._checkout_live_record.return_value = 123
    elif case == "disabled":
        await database.execute("""INSERT INTO reap_agentic_eligibility
            (merchant_domain,product_key,variant_key,market_country,enabled)
            VALUES (:h,'','','US',FALSE)""", {"h": "www." + DOMAIN})
    elif case == "untagged":
        body["payment_preference"].pop("source")
    else:
        # A store-side negative from a live read (the prepare above recorded the first-sight positive it replaces).
        from db import agenpaz_store_verdicts as verdicts

        for item in ("/products/one#1", "/products/two#2"):  # an item's signal is the store's on a second item
            assert await verdicts.record_negative(
                "www." + DOMAIN, "US", "card_not_accepted" if case == "store_negative" else "no_guest_checkout",
                source="first_sight" if case == "store_negative" else "checkout", product=item)
    if case != "untagged":
        res = await client.post(LINK_PREPARE, headers=d.headers, json=payload)
        assert res.status_code in (403, 404, 409), res.text
    res = await client.post(DOOR, json=body, headers=d.headers)
    assert res.status_code in (400, 403, 404, 409), res.text
    assert len(d.calls) == 1
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 0


@pytest.mark.parametrize("signal", ["shop", "vendor", "unavailable"])
async def test_dynamic_start_rechecks_live_exclusions_after_preview(client, dynamic_shop, signal):
    d = dynamic_shop
    res = await client.post(LINK_PREPARE, headers=d.headers, json=dict(preview(), quantity=1))
    assert res.status_code == 200, res.text
    before = await unchanged_state()

    async def changed(ref, brands, db):
        if signal == "unavailable":
            raise TimeoutError()
        return 123 if ref.brand == ("Brand A" if signal == "shop" else "Different Vendor") else None

    d.policy.sx._checkout_live_record.side_effect = changed
    res = await client.post(DOOR, headers=d.headers, json=dict(start(), quantity=1))
    expected = (503, "seller_check_unavailable") if signal == "unavailable" else (409, "seller_excluded")
    assert (res.status_code, error(res)) == expected, res.text
    assert await unchanged_state() == before
    assert await database.fetch_val("SELECT COUNT(*) FROM a2a_rail_purchases") == d.shop.previous_purchases


@pytest.mark.parametrize("case", ["excluded", "held", "withdrawn", "unknown", "marketplace", "quarantine", "test"])
async def test_dynamic_standing_vetoes(client, dynamic_shop, case, monkeypatch):
    d = dynamic_shop
    admission = d.policy.admission
    store = admission.default_store()
    if case == "marketplace":
        monkeypatch.setattr(admission, "is_marketplace_stand_in", lambda *args: True)
    elif case in ("quarantine", "test"):
        store.standing.return_value = admission.Standing(case == "quarantine", case == "test")
    else:
        store.may_show.return_value = admission.MayShow(False, "unverified", case)
    for path, body in [(LINK_PREPARE, preview()), (DOOR, start())]:
        await forget_first_sights()  # each call is judged on the veto, not on the first sight the last one spent
        res = await client.post(path, json=dict(body, quantity=1), headers=d.headers)
        assert res.status_code in (404, 409), res.text
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 0


async def test_dynamic_protocol_and_challenge_records(client, dynamic_shop, monkeypatch):
    """Use the production condition reader and writers, including the rails' separate blocks."""
    from tests.test_merchant_agent_checkout_facts import NEGATIVE, _create_table as create_facts
    from tests.test_partner_agent_merchant_blocks import _create_table as create_blocks
    from db import partner_agent_merchant_blocks as blocks

    d = dynamic_shop
    monkeypatch.setattr(d.policy.agent_run_condition.agent_blocks, "clear_answer", d.real_condition)
    await create_facts()
    await create_blocks()
    payload = dict(preview(), quantity=1)

    async def clear():
        await database.execute("DELETE FROM merchant_agent_checkout_facts WHERE merchant_domain=:h", {"h": DOMAIN})
        await database.execute("DELETE FROM partner_agent_merchant_blocks WHERE merchant_domain=:h", {"h": DOMAIN})

    await clear()
    try:
        assert await d.policy.agent_run_condition.checkout_facts.record_check(DOMAIN, NEGATIVE)
        assert (await client.post(LINK_PREPARE, headers=d.headers, json=payload)).status_code == 200
        assert await blocks.record_block("a2a", DOMAIN, "captcha", source=blocks.SOURCE_WORKER,
                                         purchase_id="ap_test_dynamic") == "recorded"
        assert (await client.post(DOOR, headers=d.headers, json=dict(start(), quantity=1))).status_code == 404
        assert len(d.calls) == 1
    finally:
        await clear()


@pytest.mark.parametrize("platform", ["woocommerce", "bigcommerce", "structured", "formget", "formpost",
                                      "browserlink", "browsersession"])
@pytest.mark.parametrize("compatibility_preview", [False, True])
async def test_first_sight_storefront(client, dynamic_shop, platform, monkeypatch, compatibility_preview):
    d = dynamic_shop
    woo = platform == "woocommerce"
    generic = platform not in ("woocommerce", "bigcommerce")
    form = platform.startswith("form")
    browser = platform.startswith("browser")
    rpc = []
    if browser:
        from services.payment_orchestration import browser_cart
        monkeypatch.setenv("AGENPAZ_BROWSER_CART_MODE", "partner" if platform == "browsersession" else "portable")
        monkeypatch.setenv("AGENPAZ_PARTNER_SESSION_VERIFIED", "1")

        async def exchange(action, body):
            rpc.append(action)
            if action == "inspect":
                return dict(name="New Shade", brand="Brand A", unit=int(product["prices"]["price"]),
                            variant=VID, currency="USD", quantity=1, control="a" * 64, observed=int(live.time.time()))
            assert body["unit"] == 1450 and body["store"].startswith(platform + ".")
            assert set(body) == {"host", "path", "variant", "store", "unit", "strategy", "binding"}
            if platform == "browsersession":
                return dict(url="https://" + DOMAIN + "/checkout", receipt="gc" + "-0123abcd" * 4)
            return dict(url="https://" + DOMAIN + "/checkout/fixturecheckout")

        monkeypatch.setattr(browser_cart, "_call", exchange)
    monkeypatch.setenv("AGENPAZ_GUEST_CART_ENABLED", "1")
    path = "/product/new-shade/" if woo else ("/item/new-shade" if generic else "/new-shade/")
    if form:
        path = "/catalog/product/new-shade.html"
    url = f"https://{DOMAIN}{path}"
    monkeypatch.delenv(live._PUBLIC_SWITCH)
    monkeypatch.setenv("A2A_WOO_CHECKOUT_LINK_ENABLED", "1")
    monkeypatch.setenv("AGENPAZ_BIGCOMMERCE_LINK_ENABLED", "1")
    monkeypatch.setenv("AGENPAZ_STRUCTURED_LINK_ENABLED", "1")
    monkeypatch.delenv("A2A_WOO_MERCHANTS", raising=False)
    requests = []
    product = {"id": int(VID), "permalink": url, "name": "New Shade", "brands": [{"name": "Brand A"}],
               "is_in_stock": True, "is_purchasable": True, "type": "simple",
               "is_on_backorder": False, "has_options": False,
               "prices": {"price": "1450", "currency_code": "USD", "currency_minor_unit": 2},
               "add_to_cart": {"minimum": 1, "maximum": 3},
               "images": [{"id": 1, "src": SHADE}, {"id": 2, "src": HERO}]}
    monkeypatch.setenv(live.PRODUCT_IMAGE, "1")
    ld = {"@type": "Product", "name": "New Shade", "brand": {"name": "Brand A"}, "sku": "BLUE-1", "image": [SHADE, HERO],
          "offers": {"@type": "Offer", "priceCurrency": "USD", "price": "14.50",
                     "availability": "https://schema.org/InStock"}}

    if generic:
        ld.update({"@context": "https://schema.org", "sku": VID})
    if platform == "structured":
        ld["offers"]["checkoutPageURLTemplate"] = "https://" + DOMAIN + "/checkout?items={VARIANT_ID_1}:{Quantity_1}"

    async def respond(request):
        requests.append(request)
        headers = {"Date": email.utils.formatdate(usegmt=True)}
        if woo:
            if request.url.query:
                assert request.url.query == b"slug=new-shade"
                return httpx.Response(200, headers=headers, json=[product])
            return httpx.Response(200, headers=headers, json=product)
        html = f'''<link rel="canonical" href="{url}"><meta name="generator" content="BigCommerce">
          <form action="/cart.php" method="post"><input name="product_id" value="{VID}"></form>
          <script type="application/ld+json">{json.dumps(ld)}</script>'''
        if generic:
            html = f'<link rel="canonical" href="{url}"><script type="application/ld+json">{json.dumps(ld)}</script>'
        if browser:
            html = '<div id="app"></div><script src="/app.js"></script>'
        if form:
            html += f'<form method="{platform[4:]}" action="/basket/add"><input name="id" value="{VID}"></form>'
        return httpx.Response(200, headers={**headers, "Content-Type": "text/html"}, text=html)

    def offline(**kw):
        assert kw["transport"]._pool._network_backend._pins == {DOMAIN: ["93.184.215.14"]}
        return CLIENT(transport=httpx.MockTransport(respond))

    monkeypatch.setattr(httpx, "AsyncClient", offline)
    before = await unchanged_state()
    payload = dict(preview(), product_url=url, quantity=1)
    with monkeypatch.context() as patch:
        patch.delenv(d.policy.AGENTS)
        closed = await client.post(LINK_PREPARE, json=payload, headers=d.headers)
        assert closed.status_code == 404
        assert not requests
    if not browser:
        with monkeypatch.context() as patch:
            patch.setenv(live.ANY_ITEM, "1")
            plain = {k: v for k, v in payload.items() if k != "variant_id"}
            refused = await client.post(LINK_PREPARE, json=dict(plain, market_country="CA"), headers=d.headers)
            assert refused.status_code != 200 and not requests
            options = await client.post(LINK_PREPARE, json=plain, headers=d.headers)
            assert options.status_code == 200, options.text
            assert set(options.json()) == {"execution_rail", "options"}
            candidate, = options.json()["options"]["variants"]
            assert candidate["variant_id"] == VID and candidate["unit_price_minor"] == 1450
            assert await unchanged_state() == before
            payload["variant_id"] = candidate["variant_id"]
            requests.clear()
    if compatibility_preview:
        from services.payment_orchestration import ucp_catalog_first as ucp
        monkeypatch.setenv(live.ANY_ITEM, "1")
        monkeypatch.delenv(ucp.FLAG, raising=False)
        headers = {**d.headers, ucp.COMPATIBILITY_HEADER: "v1"}
        response = await client.post(LINK_PREPARE, json=payload, headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["checkout_compatibility"] == {
            "native_evidence": "form" if form else "browser" if browser else platform,
            "ucp_catalog": "not_checked", "ucp_checkout": "not_checked",
            "guest_checkout": "unverified", "payment": "unverified"}
        assert await unchanged_state() == before
        assert len(requests) == 1 and requests[0].method == "GET"
        assert rpc == (["inspect"] if browser else [])
        return
    res = await client.post(LINK_PREPARE, json=payload, headers=d.headers)
    assert res.status_code == 200, res.text
    assert res.json()["selection"]["unit_price_minor"] == 1450
    assert await unchanged_state() == before
    d.policy.agent_run_condition.checkout_facts.run_condition_answer.assert_not_awaited()
    body = dict(start(), product_url=url, quantity=1)
    drift = await client.post(DOOR, json=dict(body, expected_unit_price_minor=1451), headers=d.headers)
    assert drift.status_code == 409, drift.text
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 0
    res = await client.post(DOOR, json=body, headers=d.headers)
    assert res.status_code == 202, res.text
    d.policy.agent_run_condition.checkout_facts.run_condition_answer.assert_not_awaited()
    pid = res.json()["purchase_id"]
    row = dict(await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id=:id", {"id": pid}))
    assert row["product_key"].startswith(live.OTHER_PREFIX)
    # The picture the store's own answer named, from the read already made (a rendered shell names none).
    assert await _picture_of(pid) == (None if browser else SHADE)
    expected = {"browserlink": path, "browsersession": path, "formget": path, "formpost": path, "woocommerce": "/checkout-link/", "bigcommerce": "/cart.php?action=buy&sku=BLUE-1",
                "structured": f"/checkout?items={VID}:1&pvt_click_id=clk_"}
    assert row["checkout_url"].startswith("https://" + DOMAIN + expected[platform])
    assert len(requests) == 3
    monkeypatch.delenv(d.policy.AGENTS)
    replay = await client.post(DOOR, json=body)
    assert replay.status_code == 202 and replay.json()["purchase_id"] == pid
    assert len(requests) == 3
    step = SimpleNamespace(row=row, id=pid, worker="worker")
    assert await worker._seller_cause(step) is None
    await _one_read_for_two_kept_checks(step, requests, d.policy.sx._checkout_live_record)
    await _the_check_starts_once_the_store_is_free(step, monkeypatch)
    assert await worker._run_condition_unmet(step) is None
    # The purchase itself still requires live enforcement after the agent leaves the rollout.
    read = d.policy.sx._checkout_live_record
    read.return_value = 123
    assert await worker._seller_cause(step) == "seller_excluded"
    read.return_value = None
    read.side_effect = TimeoutError()
    assert await worker._seller_cause(step) == "seller_check_unavailable"
    read.side_effect = None
    cart = row["checkout_url"]
    row["checkout_url"] += "&sku=wrong"
    assert await worker._seller_cause(step) == "seller_check_unavailable"
    row["checkout_url"] = cart
    if form or browser:
        from services.payment_orchestration import guest_cart
        req = guest_cart.CartRequest(pid, "holder", row["product_key"], DOMAIN, cart)
        built = []

        async def build(session, item):
            built.append(item["variant_id"])
            return session.origin + "/checkout/fixturecheckout"

        monkeypatch.setattr(guest_cart, "_form", build)
        with pytest.raises(ValueError):
            await guest_cart.resolve(req)
        await database.execute("""UPDATE a2a_rail_purchases SET state='awaiting_authorization',
            payment_token_id='ptk_fixture', claimed_by='holder', pending_write='checkout.relay#paid'
            WHERE id=:pid""", {"pid": pid})
        with pytest.raises(ValueError):
            await guest_cart.resolve(guest_cart.CartRequest(pid, "other", row["product_key"], DOMAIN, cart))
        assert not built and "open" not in rpc
        result = await guest_cart.resolve(req)
        if platform == "browsersession":
            assert result.url == "https://" + DOMAIN + "/checkout" and result.receipt.startswith("gc-")
        else:
            assert result == "https://" + DOMAIN + "/checkout/fixturecheckout"
        assert built == ([] if browser else [VID])
        assert rpc.count("open") == int(browser)
    product["prices"]["price"] = "1475"
    if generic:
        ld["offers"]["checkoutPageURLTemplate"] = "https://" + DOMAIN + "/cart/{id}"
    else:
        ld["sku"] = "BLUE-2"
    assert await worker._seller_cause(step) == "seller_check_unavailable"
    product["type"] = "variable"
    ld["offers"] = [ld["offers"], ld["offers"]]
    assert await worker._seller_cause(step) == "seller_check_unavailable"
    for req in requests:
        assert req.method == "GET" and not req.content and "authorization" not in req.headers
        assert req.url.path == ("/wp-json/wc/store/v1/products/" + VID if woo else path)
    assert await database.fetch_val("SELECT COUNT(*) FROM merchant_stores") == 0


async def test_a_woocommerce_product_with_options_is_listed_picked_and_rechecked(client, dynamic_shop, monkeypatch):
    """Link, list, the buyer's pick, purchase, and the worker's check before payment, against one shop."""
    from services.payment_orchestration import purchase_item
    from tests.woo_shop import Shop

    d = dynamic_shop
    shop = Shop(DOMAIN)
    shop.product["brands"] = [{"id": 5, "name": "Brand A", "slug": "a", "link": f"https://{DOMAIN}/brand/a/"}]
    own = f"https://{DOMAIN}/large.jpg"
    shop.rows[1] = (*shop.rows[1][:3], {"images": [{"id": 902, "src": own}]})
    monkeypatch.setenv("A2A_WOO_CHECKOUT_LINK_ENABLED", "1")
    monkeypatch.delenv("A2A_WOO_MERCHANTS", raising=False)
    monkeypatch.setenv(live.PRODUCT_IMAGE, "1")
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: CLIENT(transport=httpx.MockTransport(shop.answer)))
    before = await unchanged_state()
    link = {k: v for k, v in dict(preview(), product_url=shop.url, quantity=1).items() if k != "variant_id"}
    closed = await client.post(LINK_PREPARE, json=link, headers=d.headers)
    assert closed.status_code != 200 and not shop.requests  # Listing needs the live reading of any item.
    monkeypatch.setenv(live.ANY_ITEM, "1")
    listed = await client.post(LINK_PREPARE, json=link, headers=d.headers)
    assert listed.status_code == 200, listed.text
    assert set(listed.json()) == {"execution_rail", "options"} and "selection" not in listed.text
    options = listed.json()["options"]
    assert set(options) == {"merchant_domain", "market", "currency", "product_name", "quantity", "variants"}
    assert [(v["variant_id"], v["available"]) for v in options["variants"]] == [
        ("11", True), ("12", True), ("13", False), ("14", False)]
    res = await client.post(LINK_PREPARE, json=dict(link, variant_id="12"), headers=d.headers)
    assert res.status_code == 200, res.text
    chosen = res.json()["selection"]
    assert (chosen["variant_id"], chosen["variant_title"], chosen["unit_price_minor"]) == ("12", "Deep Blue / Large", 2950)
    assert await unchanged_state() == before

    body = _live_create(chosen, shop.url, "woo-option")
    created = await client.post(DOOR, json=body, headers=d.headers)
    assert created.status_code == 202, created.text
    # The product, its options, then the pick and its product again for the preview and for the purchase.
    assert [r.partition("&")[0].removeprefix("/wp-json/wc/store/v1/products") for r in shop.requests] == [
        "?slug=canvas-tote", "?type=variation", "/12", "/10", "/12", "/10"]
    pid = created.json()["purchase_id"]
    row = dict(await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id=:id", {"id": pid}))
    assert (row["product_name"], row["variant_title"], row["our_price_minor"]) == ("Canvas Tote", "Deep Blue / Large", 2950)
    assert row["checkout_url"].startswith(f"https://{DOMAIN}/checkout-link/?products=12:1&")
    assert purchase_item.item_of(row) == ("woocommerce", purchase_item.store_host(DOMAIN), "12")
    assert await _picture_of(pid) == own

    step = SimpleNamespace(row=row, id=pid, worker="worker")
    assert await worker._seller_cause(step) is None

    async def unpaced():
        await database.execute("DELETE FROM crawl_egress_pacer WHERE bucket LIKE 'store_check:%'")

    approved = shop.rows[1]
    for change in ((approved[0], approved[1], "3000", {}),  # Another price.
                   (approved[0], {**approved[1], "attribute_pa_size": "small"}, "2950", {}),  # Another size, same price.
                   (*approved[:3], {"is_in_stock": False}), (*approved[:3], {"is_on_backorder": True})):
        shop.rows[1] = change
        await unpaced()
        assert await worker._seller_cause(step) == "seller_check_unavailable", change
    shop.rows[1] = approved
    await unpaced()
    assert await worker._seller_cause(step) is None

    wrong = await client.post(DOOR, headers=d.headers, json=dict(
        body, idempotency_key="woo-option-other-price", expected_unit_price_minor=2400))
    assert wrong.status_code == 409, wrong.text  # Another option's price.
    for sold_out in ("13", "14"):
        res = await client.post(LINK_PREPARE, json=dict(link, variant_id=sold_out), headers=d.headers)
        assert res.status_code == 409 and res.json()["detail"]["verification_reason"] == "out_of_stock", res.text
    await unpaced()
    for row in shop.rows:
        row[3].update(is_in_stock=False)
    gone = await client.post(LINK_PREPARE, json=link, headers=d.headers)
    assert gone.status_code == 409 and gone.json()["detail"]["verification_reason"] == "out_of_stock", gone.text
    assert "options" not in gone.text
    # The product's own ID never buys an option for the buyer.
    parent = await client.post(LINK_PREPARE, json=dict(link, variant_id="10"), headers=d.headers)
    assert parent.status_code == 409 and parent.json()["detail"]["verification_reason"] == "variant_mismatch", parent.text


async def test_the_read_tool_answers_the_same_woocommerce_options_as_prepare(client, dynamic_shop, monkeypatch):
    from tests.woo_shop import Shop

    d = dynamic_shop
    shop = Shop(DOMAIN)
    shop.product["brands"] = [{"id": 5, "name": "Brand A", "slug": "a", "link": f"https://{DOMAIN}/brand/a/"}]
    for name in ("A2A_WOO_CHECKOUT_LINK_ENABLED", live.ANY_ITEM, "AGENPAZ_PRODUCT_READ_ENABLED"):
        monkeypatch.setenv(name, "1")
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: CLIENT(transport=httpx.MockTransport(shop.answer)))
    before = await unchanged_state()
    link = {k: v for k, v in dict(preview(), product_url=shop.url, quantity=1).items() if k != "variant_id"}
    read = await client.post(LINK_PREPARE, json=dict(link, purpose="product_read"), headers=d.headers)
    assert read.status_code == 200, read.text
    listed = read.json()["product_options"]
    assert (listed["source"], listed["product_name"], listed["product_url"]) == ("woocommerce", "Canvas Tote", shop.url)
    prepared = await client.post(LINK_PREPARE, json=link, headers=d.headers)
    assert prepared.status_code == 200, prepared.text
    assert listed["variants"] == prepared.json()["options"]["variants"]
    await database.execute("DELETE FROM crawl_egress_pacer WHERE bucket LIKE 'store_check:%'")
    for option in listed["variants"][1:3]:
        exact = await client.post(LINK_PREPARE, headers=d.headers,
                                  json=dict(link, purpose="product_read", variant_id=option["variant_id"]))
        one = exact.json()["product_read"]
        assert (one["variant_id"], one["observed_price_minor"], one["available"]) == (
            option["variant_id"], option["unit_price_minor"], option["available"])
    assert await unchanged_state() == before


WIDE_IDS = MIGRATION.with_name("334_storefront_item_ids.sql.disabled")
NARROW_IDS = DOWN.with_name("334_storefront_item_ids_down.sql")


@pytest.fixture
async def outcome_storage(dynamic_shop, sku):
    """Exercise the actual 332 schema and writer before and after widening IDs."""
    if not IS_POSTGRES or len(sku) <= 20:
        yield
        return
    from tests.store_check_fixtures import apply_332

    assert not await database.fetch_val("SELECT to_regclass('public.agenpaz_order_outcomes') IS NOT NULL")
    try:
        await apply_332()
        yield
    finally:
        await database.execute("DROP TABLE IF EXISTS public.agenpaz_order_outcomes")


@pytest.mark.parametrize("buyer,sku", [
    ("hosted", "188ad7e4-2424-f0d0-9e49-dbe57a2c786c"),
    ("partner", "PRT-12043"),
    ("future", "000135"),
    ("partner", "x" * 21),
    ("partner", "A_B-" * 16),
])
async def test_dynamic_storefront_exact_selector(client, dynamic_shop, prepare_auth_app, monkeypatch,
                                                buyer, sku, outcome_storage):
    """Same approved-agent contract end to end, including the durable worker proof."""
    from services.payment_orchestration import storefront_links as links

    d = dynamic_shop
    monkeypatch.setenv("AGENPAZ_STRUCTURED_LINK_ENABLED", "1")
    monkeypatch.setenv(live.ANY_ITEM, "1")
    if buyer == "hosted":
        monkeypatch.setitem(prepare_auth_app.dependency_overrides, d.routes.purchase_buyer,
                            lambda: d.routes.OAuthBuyer(pilot=True, checkout_scope=True, agent_user_ref=d.caller.agent_user_ref))
        monkeypatch.setattr(d.routes, "hosted_terms", lambda: "terms-v1")
        monkeypatch.setenv("MCP_PURCHASE_OAUTH_ENABLED", "1")
    if buyer == "future":
        monkeypatch.setattr(d.caller, "agent_id", "agent_another")
        monkeypatch.setenv(d.policy.router.A2A_RAIL_PILOT_AGENT_IDS_ENV, "agent_another")
    url = f"https://{DOMAIN}/product-page/example"
    payload = dict(preview(), product_url=url, variant_id=sku, quantity=1)
    product = {"@type": "Product", "sku": sku, "name": "Exact product", "brand": {"name": "Brand A"},
               "offers": {"@type": "Offer", "price": "14.50", "priceCurrency": "USD",
                          "availability": "https://schema.org/InStock",
                          "checkoutPageURLTemplate": "https://" + DOMAIN + "/cart/{id}"}}
    seen = []

    async def read(host, path, mime):
        seen.append((host, path, mime))
        doc = {"@context": "https://schema.org", "@graph": [product]}
        page = f'<link rel="canonical" href="{url}"><script type="application/ld+json">{json.dumps(doc)}</script>'
        return page.encode(), int(live.time.time())

    monkeypatch.setattr(links, "_read", read)
    before = await unchanged_state()
    with monkeypatch.context() as off:
        off.delenv(d.policy.AGENTS)
        assert (await client.post(LINK_PREPARE, headers=d.headers, json=payload)).status_code == 404
    if IS_POSTGRES and len(sku) > 20:
        res = await client.post(LINK_PREPARE, headers=d.headers, json=payload)
        assert res.status_code == 409 and res.json()["detail"]["verification_reason"] == "checkout_disabled"
        # The old, evidence-only upgrade would permanently skip long-ID outcome writeback.
        await database.execute("ALTER TABLE public.a2a_shopify_link_evidence "
                               "ALTER COLUMN product_id TYPE varchar(64), ALTER COLUMN variant_id TYPE varchar(64)")
        res = await client.post(LINK_PREPARE, headers=d.headers, json=payload)
        assert res.status_code == 409 and res.json()["detail"]["verification_reason"] == "checkout_disabled"
        await apply_318(WIDE_IDS)
        await apply_318(WIDE_IDS)
        await apply_318(NARROW_IDS)
        await apply_318(NARROW_IDS)
        assert await database.fetch_val("""SELECT COUNT(*) FROM information_schema.columns
            WHERE table_schema='public' AND table_name IN ('a2a_shopify_link_evidence', 'agenpaz_order_outcomes')
            AND column_name IN ('product_id', 'variant_id') AND character_maximum_length=20""") == 4
        await apply_318(WIDE_IDS)
    assert not seen
    res = await client.post(LINK_PREPARE, headers=d.headers, json=payload)
    assert res.status_code == 200, res.text
    assert await unchanged_state() == before
    selection = res.json()["selection"]
    assert selection["variant_id"] == sku and selection["variant_key"].endswith(":" + sku + ":" + sku)
    body = url_create_body(selection, "exact-selector", url)
    body["payment_preference"] = {"rail": "a2a", "source": "link_policy"}
    if buyer == "hosted":
        body["buyer"]["consent_version"] = res.json()["consent_version"]
    wrong = await client.post(DOOR, headers=d.headers, json=dict(body, expected_unit_price_minor=1))
    assert wrong.status_code == 409 and await unchanged_state() == before
    res = await client.post(DOOR, headers=d.headers, json=body)
    assert res.status_code == 202, res.text
    pid = res.json()["purchase_id"]
    row = dict(await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id=:id", {"id": pid}))
    assert row["checkout_url"].startswith(f"https://{DOMAIN}/cart/{sku}?pvt_click_id=")
    data = await database.fetch_one("SELECT product_id,variant_id FROM a2a_shopify_link_evidence "
                                    "WHERE purchase_id=:id", {"id": pid})
    assert data["product_id"] == data["variant_id"] == sku
    if IS_POSTGRES and len(sku) > 20:
        with pytest.raises(Exception, match="334 down refused: retained storefront evidence"):
            await apply_318(NARROW_IDS)
    if buyer == "hosted":
        assert row["hosted_terms_version"] == "terms-v1" and row["consented_at"] is None
    monkeypatch.delenv(d.policy.AGENTS)
    replay = await client.post(DOOR, json=body)
    assert replay.status_code == 202 and replay.json()["purchase_id"] == pid
    conflict = await client.post(DOOR, json=dict(body, variant_id="different_SKU"))
    assert conflict.status_code == 409 and error(conflict) == "idempotency_conflict", conflict.text
    wrong_path = await client.post(DOOR, json=dict(body, product_url=url.replace("/example", "/Example")))
    assert wrong_path.status_code == 409 and error(wrong_path) == "idempotency_conflict", wrong_path.text
    assert seen == [(DOMAIN, "/product-page/example", "text/html")] * 3
    step = SimpleNamespace(row=row, id=pid, worker="worker")
    assert await worker._seller_cause(step) is None
    product["sku"] = "different_SKU"
    assert await worker._seller_cause(step) == "seller_check_unavailable"
    if IS_POSTGRES and len(sku) > 20:
        from db import agenpaz_order_outcomes as outcomes
        monkeypatch.setenv(outcomes.SWITCH, "1")
        await database.execute("UPDATE a2a_rail_purchases SET state='completed', terminal_at=now(), "
                               "final_total_minor=1450 WHERE id=:id", {"id": pid})
        assert await outcomes.sweep() == {"written_back": 1}
        assert await outcomes.sweep() == {}
        result = await database.fetch_one("SELECT product_id, variant_id, skip_reason FROM agenpaz_order_outcomes "
                                          "WHERE purchase_id=:id", {"id": pid})
        assert dict(result) == {"product_id": sku, "variant_id": sku, "skip_reason": None}
        # The outcome may be retained independently of the originating evidence.
        await database.execute("DELETE FROM a2a_shopify_link_evidence WHERE purchase_id=:id", {"id": pid})
        with pytest.raises(Exception, match="334 down refused: retained order outcomes"):
            await apply_318(NARROW_IDS)


@pytest.mark.parametrize("error_type,code", [
    (httpx.ReadTimeout, "store_timeout"), (ValueError, "store_response_invalid"),
])
async def test_storefront_diagnostics_do_not_echo_remote_data(client, dynamic_shop, monkeypatch, error_type, code):
    from services.payment_orchestration import storefront_links as links

    async def read(*args):
        raise error_type("private response details")

    monkeypatch.setattr(links, "_read", read)
    monkeypatch.setenv("AGENPAZ_STRUCTURED_LINK_ENABLED", "1")
    payload = dict(preview(), product_url=f"https://{DOMAIN}/dp/example", variant_id="a_B", quantity=1)
    res = await client.post(LINK_PREPARE, headers=dynamic_shop.headers, json=payload)
    assert res.status_code == 409
    assert res.json()["detail"] == {"error": "row_variant_unverified", "verification_reason": code}, res.text
    assert "private response details" not in res.text


def _guest_card(**changes):
    return SimpleNamespace(component="checkout.confirm", action_ids=lambda: ["confirm", "cancel"],
                           data=dict({"merchant": DOMAIN, "cardBrand": "visa", "cardLast4": "1234"}, **changes))


def test_first_sight_partner_card_before_confirm():
    def ready(*cards):
        return worker._guest_card_ready(SimpleNamespace(cards=cards), DOMAIN)

    assert ready(_guest_card())
    for merchant in (DOMAIN, "www." + DOMAIN, "WWW." + DOMAIN.upper()):
        setup = SimpleNamespace(cards=[_guest_card(merchant=merchant)])
        assert worker._guest_card_ready(setup, "www." + DOMAIN)
    for merchant in ("other." + DOMAIN, "www.www." + DOMAIN, DOMAIN + ".example", DOMAIN + " "):
        setup = SimpleNamespace(cards=[_guest_card(merchant=merchant)])
        assert not worker._guest_card_ready(setup, "www." + DOMAIN)
    assert not ready()
    assert not ready(_guest_card(), _guest_card())
    for delta in ({"cardBrand": ""}, {"cardLast4": None}, {"merchant": "other.example"},
                  {"guest_checkout": False}, {"login_required": True}, {"card_available": False},
                  {"missing_required": ["account"]}, {"errors": ["challenge"]}):
        assert not ready(_guest_card(**delta))


def test_first_sight_template_must_bind_one_exact_item():
    from services.payment_orchestration import storefront_links as links
    origin = "https://" + DOMAIN
    assert links._checkout_path(DOMAIN, origin + "/cart/{id}", VID) == "/cart/" + VID
    for path in ("/checkout", "/checkout?items=123:1", "/cart/{id}:2", "/checkout?items={id}:1,{id}:1",
                 "/checkout?id={id}&next=evil", "/checkout?id={id}#pay", "/cart/../pay/{id}",
                 ".attacker.example/cart/{id}", "@attacker.example/cart/{id}", "/checkout?id=%31"):
        with pytest.raises(ValueError):
            links._checkout_path(DOMAIN, origin + path, VID)
    assert not links._accepts_cards({"acceptedPaymentMethod": ["Cash"]})
    assert links._accepts_cards({"acceptedPaymentMethod": "https://schema.org/CreditCard"})


@pytest.mark.parametrize("path", ["/products/new-shade", "/product/new-shade/"])
async def test_first_sight_structured_page_requires_absent_native_api(
        client, dynamic_shop, public_shop, monkeypatch, path):
    from services.payment_orchestration import storefront_links as links

    d = dynamic_shop
    monkeypatch.setenv("AGENPAZ_STRUCTURED_LINK_ENABLED", "1")
    monkeypatch.setenv("A2A_WOO_CHECKOUT_LINK_ENABLED", "1")
    monkeypatch.delenv("A2A_WOO_MERCHANTS", raising=False)
    url = "https://" + DOMAIN + path
    payload = dict(preview(), product_url=url, quantity=1)
    reads = []
    public_shop.status = 403
    public_shop.headers.pop("X-Shopify-API-Version", None)
    offer = {"@type": "Offer", "price": "14.50", "priceCurrency": "USD",
             "availability": "https://schema.org/InStock", "checkoutPageURLTemplate": "https://" + DOMAIN + "/cart/{id}"}
    ld = {"@context": "https://schema.org", "@type": "Product", "name": "New Shade",
          "brand": {"name": "Brand A"}, "sku": VID, "offers": offer}

    async def read(host, target, mime):
        if mime == "application/json":
            if public_shop.status == 404:
                raise links._NoStoreApi()
            raise ValueError()
        reads.append((host, target))
        page = "https://" + host + target
        html = f'<link rel="canonical" href="{page}"><script type="application/ld+json">{json.dumps(ld)}</script>'
        return html.encode(), int(live.time.time())

    monkeypatch.setattr(links, "_read", read)
    assert (await client.post(LINK_PREPARE, json=payload, headers=d.headers)).status_code != 200
    assert not reads
    assert await verdict_rows() == []  # a 403 from the API route is not the store's verdict on checkout
    await forget_first_sights()  # that read spent the host's first sight (test_store_check_own_error_...)
    public_shop.status = 404
    res = await client.post(LINK_PREPARE, json=payload, headers=d.headers)
    assert res.status_code == 200, res.text
    assert reads == [(DOMAIN, path)]
    from tests.store_check_fixtures import product_rows

    offer["acceptedPaymentMethod"] = ["Cash"]
    assert (await client.post(LINK_PREPARE, json=payload, headers=d.headers)).status_code != 200
    # This item's own Offer names no card: the item's signal, not yet the store's.
    rows = await verdict_rows(), await product_rows()
    assert all(row[2] == "positive" for row in rows[0]) and rows[1] == [(DOMAIN, "US", "card_not_accepted")], rows
    from db import agenpaz_store_verdicts as verdicts

    # Named as the worker names it (verdicts.item_ref): the host, the page's path and the variant.
    assert await database.fetch_val("SELECT product_ref FROM agenpaz_store_verdicts WHERE product_ref <> ''") == (
        verdicts.product_ref(verdicts.item_ref(DOMAIN, path, VID)))
    assert (await client.post(LINK_PREPARE, json=payload, headers=d.headers)).status_code != 200
    assert await product_rows() == [(DOMAIN, "US", "card_not_accepted")]  # the same item again: still one
    assert len(reads) == 3
    # A second item says it too: the store's negative, and the next try is refused before any read.
    other = dict(payload, product_url=url.replace("new-shade", "other-shade"))
    assert (await client.post(LINK_PREPARE, json=other, headers=d.headers)).status_code != 200
    assert await verdict_rows() == [(DOMAIN, "US", "negative", "first_sight", "card_not_accepted")]
    assert (await client.post(LINK_PREPARE, json=payload, headers=d.headers)).status_code == 404
    assert len(reads) == 4


# ── the shared store budget and the live store verdicts (store_fetch_budget, agenpaz_store_verdicts) ──────────────

async def forget_first_sights():
    await database.execute("DELETE FROM crawl_egress_pacer WHERE bucket LIKE 'store_check:first:%'")


async def _buckets():
    return {r[0]: int(r[1]) for r in await database.fetch_all(
        "SELECT bucket, leases FROM crawl_egress_pacer WHERE bucket LIKE 'store_check:%'")}


async def test_store_check_first_sight_records_a_positive_and_is_not_taken_again(client, dynamic_shop):
    """The real route reads the store once as a first sight, records the positive, and the create that follows
    (a positive inside its TTL) reads the store again without a second first sight."""
    d = dynamic_shop
    payload = dict(preview(), quantity=1)
    res = await client.post(LINK_PREPARE, headers=d.headers, json=payload)
    assert res.status_code == 200, res.text
    assert len(d.calls) == 1
    assert await verdict_rows() == [(DOMAIN, "US", "positive", "first_sight", "first_sight_passed")]
    buckets = await _buckets()
    assert buckets["store_check:first:" + DOMAIN] == 1 and buckets["store_check:host:" + DOMAIN] == 1
    assert [b for b in buckets if b.startswith("store_check:agent:")] != []
    # The first-sight bucket is spent for ten minutes, and the positive needs none.
    res = await client.post(DOOR, headers=d.headers, json=dict(start(), quantity=1))
    assert res.status_code == 202, res.text
    assert (await _buckets())["store_check:first:" + DOMAIN] == 1
    assert len(d.calls) == 2


async def test_store_check_own_error_is_no_negative_and_the_next_first_sight_waits(client, dynamic_shop):
    """A store 5xx is not the store's verdict: nothing is recorded. The host's first sight is spent all the same,
    so the next try inside ten minutes is refused before any store request, with a Retry-After."""
    d = dynamic_shop
    payload = dict(preview(), quantity=1)
    mock = d.shop
    mock.status = 503
    res = await client.post(LINK_PREPARE, headers=d.headers, json=payload)
    assert res.status_code != 200, res.text
    assert len(d.calls) == 1
    assert await verdict_rows() == []
    mock.status = 200
    res = await client.post(LINK_PREPARE, headers=d.headers, json=payload)
    assert res.status_code == 429, res.text
    retry = int(res.headers["Retry-After"])
    assert 500 <= retry <= 600
    assert "store_check_rate_limited" in res.text
    assert len(d.calls) == 1, "refused before any store request"
    assert await verdict_rows() == []


@pytest.mark.parametrize("age_seconds,refused", [(0, True), (7 * 86400 - 120, True), (7 * 86400 + 120, False)])
async def test_store_check_a_store_negative_refuses_until_it_expires(client, dynamic_shop, age_seconds, refused):
    from db import agenpaz_store_verdicts as verdicts

    d = dynamic_shop
    assert await verdicts.record_negative("www." + DOMAIN, "US", "no_guest_checkout", source="checkout")
    shift = f"now() - interval '{age_seconds} seconds'" if IS_POSTGRES else f"datetime('now', '-{age_seconds} seconds')"
    await database.execute(f"UPDATE agenpaz_store_verdicts SET checked_at = {shift}")
    res = await client.post(LINK_PREPARE, headers=d.headers, json=dict(preview(), quantity=1))
    if refused:
        assert res.status_code == 404, res.text
        assert len(d.calls) == 0, "an unexpired negative refuses before any store request"
        assert await verdict_rows() == [(DOMAIN, "US", "negative", "checkout", "no_guest_checkout")]
    else:
        assert res.status_code == 200, res.text
        assert await verdict_rows() == [(DOMAIN, "US", "positive", "first_sight", "first_sight_passed")]


async def test_store_check_legacy_index_vetoes_are_not_read(client, dynamic_shop):
    """Tier B and merchant_purchasability negatives (the legacy index) no longer refuse: only live verdicts do."""
    d = dynamic_shop
    await database.execute("""INSERT INTO tierb_cart_link_eligibility (shop_domain,market,verdict,checked_at)
                              VALUES (:h,'US','LOGIN_REQUIRED',CURRENT_TIMESTAMP)""", {"h": DOMAIN})
    await database.execute("""INSERT INTO merchant_purchasability
        (merchant_domain, market_country, vantage, verdict, checked_at, card_available, landed_currency)
        VALUES (:h, 'US', 'worker', 'NO_CARD_PAYMENT', CURRENT_TIMESTAMP, FALSE, 'CAD')""", {"h": DOMAIN})
    res = await client.post(LINK_PREPARE, headers=d.headers, json=dict(preview(), quantity=1))
    assert res.status_code == 200, res.text


async def test_store_check_agent_hourly_budget_refuses_with_retry_after(client, dynamic_shop, monkeypatch):
    from services.payment_orchestration import store_fetch_budget as budget

    d = dynamic_shop
    monkeypatch.setenv(budget.AGENT_PER_HOUR, "1")
    payload = dict(preview(), quantity=1)
    assert (await client.post(LINK_PREPARE, headers=d.headers, json=payload)).status_code == 200
    res = await client.post(LINK_PREPARE, headers=d.headers, json=payload)
    assert res.status_code == 429, res.text
    assert 3500 <= int(res.headers["Retry-After"]) <= 3600
    assert res.json()["detail"]["retry_after_seconds"] == int(res.headers["Retry-After"])
    assert len(d.calls) == 1
    # The host's own bucket was not charged by the refused take (all or none).
    assert (await _buckets())["store_check:host:" + DOMAIN] == 1


async def test_store_check_flags_off_writes_no_budget_or_verdict(client, connected):
    """An installed store's credentialed read (the path that predates the AgenPaz lanes) spends no store budget and
    records no verdict: with the AgenPaz flags off nothing here is touched."""
    await reset_store_checks()
    res = await client.post(LINK_PREPARE, json=preview())
    assert res.status_code == 200, res.text
    assert len(connected.calls) == 1
    assert await _buckets() == {}
    assert await verdict_rows() == []


# ── any item, any market (live.ANY_ITEM): the live read is the only price, variant, stock and currency source ─────

VID_B = "89001234567891"


def _market_response(shop, *, country="US", currency="USD", amount="14.50", variant=VID, handle="new-shade",
                     url=URL, variants=None):
    """The fake store's answer in `country`'s context: the asked variant, and every variant of the product."""
    data = shop.response["data"]
    data["localization"]["country"] = {"isoCode": country, "currency": {"isoCode": currency}}
    node = data["node"]
    node["id"] = "gid://shopify/ProductVariant/" + variant
    node["price"] = {"currencyCode": currency, "amount": amount}
    node["product"].update(handle=handle, onlineStoreUrl=url)
    node["product"]["variants"] = {"nodes": variants if variants is not None else [
        {"id": "gid://shopify/ProductVariant/" + VID, "title": "Blue", "availableForSale": True,
         "currentlyNotInStock": False,
         "price": {"amount": amount if variant == VID else "16.00", "currencyCode": currency},
         "selectedOptions": [{"name": "Shade", "value": "Blue"}]},
        {"id": "gid://shopify/ProductVariant/" + VID_B, "title": "Red", "availableForSale": False,
         "currentlyNotInStock": False,
         "price": {"amount": amount if variant == VID_B else "16.00", "currencyCode": currency},
         "selectedOptions": [{"name": "Shade", "value": "Red"}]},
    ], "pageInfo": {"hasNextPage": False}}


def _live_create(selection, url, key, *, country="US"):
    body = url_create_body(selection, key, url)
    body["payment_preference"] = {"rail": "a2a", "source": "link_policy"}
    body["buyer"]["shipping_address"]["country"] = country
    return body


async def test_ucp_skips_discovery_and_only_compares_selected_preview_and_new_order(client, dynamic_shop, monkeypatch):
    from services.payment_orchestration import ucp_catalog_first as ucp
    monkeypatch.setenv(ucp.FLAG, "1")
    monkeypatch.setenv(live.ANY_ITEM, "1")
    d = dynamic_shop
    events = []

    async def observe(host, url, variant, market, *, compatibility=None):
        assert compatibility is None
        events.append((len(d.calls), variant))
        return {}

    monkeypatch.setattr(ucp, "_probe", observe)
    _market_response(d.shop)
    data = d.shop.response["data"]
    data["product"] = data["node"]["product"]
    req = dict(preview(), quantity=1)
    req.pop("variant_id")
    res = await client.post(LINK_PREPARE, headers=d.headers, json=req)
    assert res.status_code == 200, res.text
    res = await client.post(LINK_PREPARE, headers=d.headers, json=dict(req, variant_id=VID))
    assert res.status_code == 200, res.text
    body = _live_create(res.json()["selection"], URL, "catalog-checked")
    for _ in range(2):
        res = await client.post(DOOR, headers=d.headers, json=body)
        assert res.status_code in (200, 202), res.text
    assert events == [(1, VID), (2, VID)]
    assert len(d.calls) == 3


async def test_checkout_compatibility_negotiated_only_for_an_exact_preview(client, dynamic_shop, monkeypatch):
    from services.payment_orchestration import ucp_catalog_first as ucp
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.delenv(ucp.FLAG, raising=False)
    shop = dynamic_shop
    _market_response(shop.shop)
    data = shop.shop.response["data"]
    data["product"] = data["node"]["product"]
    req = dict(preview(), quantity=1)
    opted = {**shop.headers, ucp.COMPATIBILITY_HEADER: "v1"}
    baseline = await client.post(LINK_PREPARE, headers=shop.headers, json=req)
    assert baseline.status_code == 200 and "checkout_compatibility" not in baseline.json()
    answer = await client.post(LINK_PREPARE, headers=opted, json=req)
    assert answer.headers["cache-control"] == "no-store"
    assert answer.json() == {**baseline.json(), "checkout_compatibility": {
        "native_evidence": "shopify", "ucp_catalog": "not_checked", "ucp_checkout": "not_checked",
        "guest_checkout": "unverified", "payment": "unverified"}}
    # A duplicate opt-in is invalid. A response to a bare URL is a picker, never proof of one option.
    duplicate = [*opted.items(), (ucp.COMPATIBILITY_HEADER, "v1")]
    assert (await client.post(LINK_PREPARE, headers=duplicate, json=req)).json() == baseline.json()
    req.pop("variant_id")
    options = await client.post(LINK_PREPARE, headers=opted, json=req)
    assert "options" in options.json() and "checkout_compatibility" not in options.json()
    assert len(shop.calls) == 4


async def test_ucp_advisory_never_changes_native_selection_or_overrides_a_refusal(client, dynamic_shop, monkeypatch):
    from services.payment_orchestration import ucp_catalog_first as ucp
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv(ucp.FLAG, "1")
    monkeypatch.setattr(ucp, "_routes", ucp.OrderedDict())
    _market_response(dynamic_shop.shop)
    headers = {**dynamic_shop.headers, ucp.COMPATIBILITY_HEADER: "v1"}
    req = dict(preview(), quantity=1)
    calls = []
    version = {"version": ucp.VERSION}
    profile = {**version, "capabilities": {f"{ucp.SHOP}.{name}": [version]
                                           for name in ("catalog.lookup", "checkout")}}

    async def request(host, target, payload=None):
        calls.append(target)
        endpoint = f"https://{host}/api/ucp/mcp"
        if target == f"https://{host}/.well-known/ucp":
            assert payload is None
            return {"ucp": {**profile, "services": {ucp.SHOP: [
                {**version, "endpoint": endpoint, "transport": "mcp"}]}}}
        assert target == endpoint and payload["params"]["name"] == "lookup_catalog"
        assert payload["params"]["arguments"]["catalog"] == {"ids": [VID], "context": {"address_country": "US"}}
        variant = {"id": VID, "price": {"amount": 1450 if len(calls) == 2 else 500, "currency": "USD"},
                   "availability": {"available": True}}
        return {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {
            "ucp": {**profile, "status": "success"}, "products": [{"url": URL, "variants": [variant]}]}}}

    monkeypatch.setattr(ucp, "_request", request)
    for status in ("match", "conflict"):
        response = await client.post(LINK_PREPARE, headers=headers, json=req)
        assert response.status_code == 200, response.text
        assert response.json()["checkout_compatibility"] == {
            "native_evidence": "shopify", "ucp_catalog": status, "ucp_checkout": "advertised",
            "guest_checkout": "unverified", "payment": "unverified"}
        assert response.json()["selection"]["unit_price_minor"] == 1450
    dynamic_shop.shop.response["data"]["node"]["availableForSale"] = False
    refused = await client.post(LINK_PREPARE, headers=headers, json=req)
    assert refused.status_code != 200 and "checkout_compatibility" not in refused.json()
    assert len(calls) == 4 and len(dynamic_shop.calls) == 3


async def test_any_item_off_keeps_the_indexed_path_and_the_us_read(client, dynamic_shop):
    """Default off: an indexed item is priced by the index with no store read, and the store read is the US one."""
    d = dynamic_shop
    from reap_merchant_item_ref_cases import url_body as known_request

    res = await client.post(LINK_PREPARE, headers=d.headers, json=known_request())
    assert res.status_code == 200, res.text
    assert res.json()["selection"]["unit_price_minor"] == 1399 and len(d.calls) == 0
    res = await client.post(LINK_PREPARE, headers=d.headers, json=dict(preview(), quantity=1))
    assert res.status_code == 200, res.text
    assert "variants" not in res.json()["selection"]
    sent = json.loads(d.calls[-1].content)
    assert sent["variables"] == {"id": "gid://shopify/ProductVariant/" + VID}
    assert "@inContext(country: US)" in sent["query"] and "variants(" not in sent["query"]


async def test_read_flag_off_keeps_preview_extra_field_rejection(client, dynamic_shop, monkeypatch):
    d = dynamic_shop
    monkeypatch.delenv("AGENPAZ_PRODUCT_READ_ENABLED", raising=False)
    body = dict(preview(), purpose="product_read", quantity=1)
    assert (await client.post(LINK_PREPARE, headers=d.headers, json=body)).status_code == 400
    assert not d.calls


async def test_product_read_is_independent_and_cannot_attest_checkout(client, dynamic_shop, monkeypatch):
    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setattr(d.routes, "_link_prepare_enabled", lambda agent: False)
    _market_response(d.shop)
    data = d.shop.response["data"]
    data["product"] = data["node"]["product"]
    body = dict(preview(), purpose="product_read", variant_id=VID_B, quantity=1)
    before = await unchanged_state()
    assert (await client.post(LINK_PREPARE, headers=d.headers, json=body)).status_code == 404
    monkeypatch.setenv("AGENPAZ_PRODUCT_READ_ENABLED", "1")
    assert (await client.post(LINK_PREPARE, headers=d.headers, json=preview())).status_code == 404
    assert (await client.post(LINK_PREPARE, json=body)).status_code == 404
    for bad in ({"variant_id": None}, {"quantity": 2}, {"product_url": f"https://{DOMAIN}/cart/add"},
                {"product_url": URL + "?session=private"}, {"payment_preference": {}}):
        response = await client.post(LINK_PREPARE, headers=d.headers, json={**body, **bad})
        assert response.status_code == 400, response.text
    assert not d.calls
    response = await client.post(LINK_PREPARE, headers=d.headers, json=body)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"product_read": {
        "merchant_domain": DOMAIN, "market": "US", "currency": "USD", "product_url": URL, "variant_id": VID_B,
        "product_name": data["product"]["title"], "observed_price_minor": 1600, "available": False,
        "source": "shopify"}}
    assert len(d.calls) == 1 and await unchanged_state() == before
    d.policy.sx._checkout_live_record.return_value = 12
    assert (await client.post(LINK_PREPARE, headers=d.headers, json=body)).status_code != 200
    assert len(d.calls) == 1


async def test_product_read_without_an_id_lists_every_option_and_picks_none(client, dynamic_shop, monkeypatch):
    from services.payment_orchestration import promotion_preview as promo

    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv(promo.FLAG, "1")
    monkeypatch.setattr(d.routes, "_link_prepare_enabled", lambda agent: False)
    _market_response(d.shop)
    data = d.shop.response["data"]
    data["product"] = data["node"]["product"]
    body = dict(preview(), purpose="product_read", quantity=1)
    body.pop("variant_id")
    before = await unchanged_state()
    monkeypatch.delenv("AGENPAZ_PRODUCT_READ_ENABLED", raising=False)
    assert (await client.post(LINK_PREPARE, headers=d.headers, json=body)).status_code == 404
    assert not d.calls
    monkeypatch.setenv("AGENPAZ_PRODUCT_READ_ENABLED", "1")
    listed = await client.post(LINK_PREPARE, headers=d.headers, json=body)
    assert listed.status_code == 200, listed.text
    assert listed.headers["cache-control"] == "no-store"
    assert listed.json() == {"product_options": {
        "merchant_domain": DOMAIN, "market": "US", "currency": "USD", "product_url": URL, "source": "shopify",
        "product_name": data["product"]["title"], "variants": [
            {"variant_id": VID, "variant_title": "Blue", "options": [{"name": "Shade", "value": "Blue"}],
             "unit_price_minor": 1450, "currency": "USD", "available": True},
            {"variant_id": VID_B, "variant_title": "Red", "options": [{"name": "Shade", "value": "Red"}],
             "unit_price_minor": 1600, "currency": "USD", "available": False}]}}
    # One store request: a list has no item for a promotion to apply to.
    assert len(d.calls) == 1 and await unchanged_state() == before
    for option in listed.json()["product_options"]["variants"]:
        exact = await client.post(LINK_PREPARE, headers=d.headers, json=dict(body, variant_id=option["variant_id"]))
        read = exact.json()["product_read"]
        assert (read["variant_id"], read["observed_price_minor"], read["available"]) == (
            option["variant_id"], option["unit_price_minor"], option["available"])
    # Listing costs what any read costs: the ordinary per-caller store check limit still applies to all of them.
    await database.execute("DELETE FROM crawl_egress_pacer WHERE bucket LIKE 'store_check:%'")
    wrong = await client.post(LINK_PREPARE, headers=d.headers, json=dict(body, variant_id="99999999999"))
    assert wrong.status_code == 409 and "variant_mismatch" in wrong.text, wrong.text
    data["product"]["variants"]["nodes"].pop()
    single = (await client.post(LINK_PREPARE, headers=d.headers, json=body)).json()
    assert single["product_read"]["variant_id"] == VID and "product_options" not in single


async def test_a_signed_in_hosted_buyer_can_list_options_and_consent_comes_with_the_pick(
        client, dynamic_shop, prepare_auth_app, monkeypatch):
    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setitem(prepare_auth_app.dependency_overrides, d.routes.purchase_buyer,
                        lambda: d.routes.OAuthBuyer(pilot=True, checkout_scope=True, agent_user_ref=d.caller.agent_user_ref))
    monkeypatch.setattr(d.routes, "hosted_terms", lambda: "terms-v1")
    _market_response(d.shop)
    data = d.shop.response["data"]
    data["product"] = data["node"]["product"]
    body = dict(preview(), quantity=1)
    body.pop("variant_id")
    before = await unchanged_state()
    listed = await client.post(LINK_PREPARE, headers=d.headers, json=body)
    assert listed.status_code == 200, listed.text
    assert set(listed.json()) == {"execution_rail", "options"}
    assert [v["variant_id"] for v in listed.json()["options"]["variants"]] == [VID, VID_B]
    chosen = await client.post(LINK_PREPARE, headers=d.headers, json=dict(body, variant_id=VID))
    assert chosen.json()["consent_version"] == "terms-v1" and chosen.json()["selection"]["variant_id"] == VID
    assert await unchanged_state() == before


async def test_product_read_needs_approved_verified_agent(client, dynamic_shop, monkeypatch):
    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv("AGENPAZ_PRODUCT_READ_ENABLED", "1")
    body = dict(preview(), purpose="product_read", quantity=1)
    for target, attr in ((d.caller, "purchase_api_key_verified"), (d.routes.door_live_proof.from_gateway, "return_value")):
        with monkeypatch.context() as patch:
            patch.setattr(target, attr, False)
            assert (await client.post(LINK_PREPARE, headers=d.headers, json=body)).status_code == 404
    monkeypatch.setenv(d.policy.AGENTS, "agent_elsewhere")
    assert (await client.post(LINK_PREPARE, headers=d.headers, json=body)).status_code == 404
    assert not d.calls


async def test_any_item_an_indexed_item_is_priced_by_the_live_read_only(client, dynamic_shop, monkeypatch):
    """On: the indexed item takes the live proof. The price is the store's (15.25), never the index's (13.99); the
    catalog is untouched; the worker re-proves it live."""
    from reap_merchant_item_ref_cases import URL as INDEXED_URL, VARIANT, url_body as known_request
    from reap_selection_prepare_cases import SELLER

    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    _market_response(d.shop, amount="15.25", variant=VARIANT, handle="lip-ink", url=INDEXED_URL, variants=[])
    before = await unchanged_state()
    res = await client.post(LINK_PREPARE, headers=d.headers, json=known_request())
    assert res.status_code == 200, res.text
    selection = res.json()["selection"]
    assert selection["unit_price_minor"] == 1525 and selection["currency"] == "USD"
    assert selection["product_key"].startswith(live.PREFIX + "sf.")
    assert len(d.calls) == 1
    sent = json.loads(d.calls[0].content)
    assert sent["variables"] == {"id": "gid://shopify/ProductVariant/" + VARIANT, "country": "US"}
    assert "@inContext(country: $country)" in sent["query"]
    # The index's price is not an answer.
    stale = _live_create(dict(selection, unit_price_minor=1399), INDEXED_URL, "any-item-index-price")
    assert (await client.post(DOOR, headers=d.headers, json=stale)).status_code == 409
    opened = await client.post(DOOR, headers=d.headers, json=_live_create(selection, INDEXED_URL, "any-item-live"))
    assert opened.status_code == 202, opened.text
    pid = opened.json()["purchase_id"]
    row = dict(await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id=:id", {"id": pid}))
    assert row["our_price_minor"] == 1525 and row["product_key"] == selection["product_key"]
    assert row["agenpaz_seller_id"] == SELLER
    evidence = await database.fetch_one("SELECT * FROM a2a_shopify_link_evidence WHERE purchase_id=:id", {"id": pid})
    assert evidence["variant_id"] == VARIANT and evidence["unit_minor"] == 1525
    after = await unchanged_state()
    for table in ("catalog_products", "catalog_skus", "catalog_offers", "external_product_seeds"):
        assert before[table] == after[table]
    # The same key replays the same purchase; a second key is a second purchase (as on every path).
    replay = await client.post(DOOR, headers=d.headers, json=_live_create(selection, INDEXED_URL, "any-item-live"))
    assert replay.status_code == 202 and replay.json()["purchase_id"] == pid
    n = len(d.calls)
    step = SimpleNamespace(row=row, id=pid, worker="worker")
    assert await worker._seller_cause(step) is None
    assert len(d.calls) == n + 1
    assert json.loads(d.calls[-1].content)["variables"]["country"] == "US"
    # Off again: the purchase is held, never re-proved the old way (an indexed item is "known" there).
    monkeypatch.delenv(live.ANY_ITEM)
    assert await worker._seller_cause(step) == "seller_check_unavailable"


async def test_any_item_off_an_indexed_item_never_reaches_the_live_proof(client, dynamic_shop):
    """The same request with the switch off: the index prices it, and no store is read."""
    from reap_merchant_item_ref_cases import URL as INDEXED_URL, VARIANT, url_body as known_request

    d = dynamic_shop
    _market_response(d.shop, amount="15.25", variant=VARIANT, handle="lip-ink", url=INDEXED_URL, variants=[])
    res = await client.post(LINK_PREPARE, headers=d.headers, json=known_request())
    assert res.status_code == 200 and res.json()["selection"]["unit_price_minor"] == 1399
    assert len(d.calls) == 0


@pytest.mark.parametrize("signal", ["catalog_brand", "catalog_seller", "none"])
async def test_any_item_an_index_exclusion_still_refuses(client, dynamic_shop, monkeypatch, signal):
    """The index is read for exclusions only: an exclusion covering the indexed product's brand or seller refuses,
    before anything is written. An indexed match alone refuses nothing."""
    from reap_merchant_item_ref_cases import URL as INDEXED_URL, VARIANT, url_body as known_request

    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    _market_response(d.shop, amount="15.25", variant=VARIANT, handle="lip-ink", url=INDEXED_URL, variants=[])
    await database.execute("UPDATE catalog_products SET brand='Index Only Brand', merchant_id='merch_index_only' "
                           "WHERE source_domain=:h", {"h": DOMAIN})

    async def exclusion(ref, brands, db):
        if ((signal == "catalog_brand" and ref.brand == "Index Only Brand")
                or (signal == "catalog_seller" and ref.merchant_id == "merch_index_only")):
            return 123
        return None

    d.policy.sx._checkout_live_record.side_effect = exclusion
    before = await unchanged_state()
    res = await client.post(LINK_PREPARE, headers=d.headers, json=known_request())
    if signal == "none":
        assert res.status_code == 200, res.text
        return
    assert res.status_code == 409, res.text
    assert error(res) == "seller_excluded"
    selection = {"merchant_domain": DOMAIN, "product_key": "unused", "variant_id": VARIANT, "quantity": 1,
                 "unit_price_minor": 1525, "currency": "USD"}
    await forget_first_sights()  # the refused preview spent this host's first sight (store_fetch_budget)
    res = await client.post(DOOR, headers=d.headers, json=_live_create(selection, INDEXED_URL, "any-item-excluded"))
    assert res.status_code == 409 and error(res) == "seller_excluded", res.text
    assert await unchanged_state() == before
    assert await database.fetch_val("SELECT COUNT(*) FROM a2a_rail_purchases") == d.shop.previous_purchases


async def _index_rows_around(item_url, count, *, same_page=False):
    """`count` more catalog_products rows of this store, each its own brand and seller, on pages whose path merely
    CONTAINS the item's (or, with `same_page`, on the item's own page). Inserted before the item's own row."""
    from urllib.parse import urlsplit

    host = urlsplit(item_url).hostname
    items = [dict(r) for r in await database.fetch_all("SELECT * FROM catalog_products WHERE source_domain=:h",
                                                       {"h": host})]
    assert items
    await database.execute("DELETE FROM catalog_products WHERE source_domain=:h", {"h": host})
    columns = list(items[0])
    sql = (f"INSERT INTO catalog_products ({', '.join(columns)}) VALUES ({', '.join(':' + c for c in columns)})")
    for n in range(count):
        await database.execute(sql, dict(items[0], product_key=f"{items[0]['product_key']}_other{n:03d}",
                                         brand=f"Other Brand {n:03d}", merchant_id=f"merch_other_{n:03d}",
                                         canonical_url=item_url if same_page else f"{item_url}-shade-{n:03d}",
                                         source_product_id=f"9{n:05d}"))
    for item in items:
        await database.execute(sql, item)


async def test_any_item_thirty_other_brands_never_hide_the_items_own_excluded_brand(client, dynamic_shop,
                                                                                  monkeypatch):
    from unittest.mock import AsyncMock
    from reap_merchant_item_ref_cases import URL as INDEXED_URL, VARIANT, url_body as known_request

    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    _market_response(d.shop, amount="15.25", variant=VARIANT, handle="lip-ink", url=INDEXED_URL, variants=[])
    await database.execute("UPDATE catalog_products SET brand='Index Only Brand' WHERE source_domain=:h", {"h": DOMAIN})
    await _index_rows_around(INDEXED_URL, 30)
    seen = []

    async def exclusion(**kwargs):
        seen.append(kwargs.get("brand"))
        if kwargs.get("brand") == "Index Only Brand":
            raise live.sx.SellerRefused("seller_excluded")

    monkeypatch.setattr(live.sx, "require_seller_not_excluded", AsyncMock(side_effect=exclusion))
    monkeypatch.setattr(d.policy.sx, "require_seller_not_excluded", AsyncMock(side_effect=exclusion))
    res = await client.post(LINK_PREPARE, headers=d.headers, json=known_request())
    assert res.status_code == 409 and error(res) == "seller_excluded", res.text
    # Only the item's own page was read: no "other shade" page merely containing its path.
    assert not any(str(b).startswith("Other Brand") for b in seen), seen


@pytest.mark.parametrize("stored", [
    "https://store.example/products/lip-ink/", "http://store.example/products/lip-ink",
    "https://WWW.Store.Example/products/Lip-Ink#reviews", "https://store.example/en-ca/products/lip-ink",
    "https://store.example/collections/lips/products/lip-ink?variant=40000000000001"])
async def test_any_item_an_excluded_brand_on_any_stored_spelling_of_the_page_refuses(client, dynamic_shop, monkeypatch,
                                                                                   stored):
    """Stored URLs are not normalized: a row for the item's own page with none of its product or variant IDs, in
    any of these spellings, is read, and its excluded brand refuses."""
    from unittest.mock import AsyncMock
    from reap_merchant_item_ref_cases import URL as INDEXED_URL, VARIANT, url_body as known_request

    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    _market_response(d.shop, amount="15.25", variant=VARIANT, handle="lip-ink", url=INDEXED_URL, variants=[])
    item = dict(await database.fetch_one("SELECT * FROM catalog_products WHERE source_domain=:h LIMIT 1",
                                         {"h": DOMAIN}))
    columns = list(item)
    await database.execute(
        f"INSERT INTO catalog_products ({', '.join(columns)}) VALUES ({', '.join(':' + c for c in columns)})",
        dict(item, product_key=item["product_key"] + "_page_only", brand="Page Only Brand",
             merchant_id="merch_page_only", canonical_url=stored, source_product_id="888001"))  # no id of the item

    async def exclusion(**kwargs):
        if kwargs.get("brand") == "Page Only Brand":
            raise live.sx.SellerRefused("seller_excluded")

    monkeypatch.setattr(live.sx, "require_seller_not_excluded", AsyncMock(side_effect=exclusion))
    monkeypatch.setattr(d.policy.sx, "require_seller_not_excluded", AsyncMock(side_effect=exclusion))
    res = await client.post(LINK_PREPARE, headers=d.headers, json=known_request())
    assert res.status_code == 409 and error(res) == "seller_excluded", res.text


async def test_any_item_like_metacharacters_in_a_page_path_match_only_themselves(monkeypatch):
    """A page path's own %, _ and \\ are literal in the index read: a row on another page that a wildcard would
    match is never read."""
    from unittest.mock import AsyncMock

    host = "meta.example"
    rows = {"lit": "/item/50%_off\\x", "pct": "/item/50Xoff\\x", "und": "/item/50%Zoff\\x", "bsl": "/item/50%_offYx"}
    for key, page in rows.items():
        await database.execute(
            "INSERT INTO catalog_products (product_key,merchant_id,platform,source_product_id,title,brand,"
            "source_domain,canonical_url) VALUES (:k,:m,'other',:k,'T',:b,:h,:u)",
            {"k": "meta_" + key, "m": "merch_meta_" + key, "b": "Brand " + key, "h": host,
             "u": f"https://{host}{page}"})
    seen = []

    async def exclusion(**kwargs):
        seen.append(kwargs.get("brand"))

    monkeypatch.setattr(live.sx, "require_seller_not_excluded", AsyncMock(side_effect=exclusion))
    await live._index_exclusion(live.PublicHost(host, True), "unused", "1", path=rows["lit"], market="US")
    assert seen == ["Brand lit"], seen


@pytest.mark.parametrize("item_path", ["/products/lip-ink", "/en-ca/products/lip-ink/",
                                       "/collections/lips/products/Lip-Ink"])
async def test_any_item_the_index_read_takes_the_items_page_only(monkeypatch, item_path):
    """Whatever prefix the buyer's link carries, the item is its /products/<handle>: every stored spelling of that
    page is read, and never a page whose handle merely starts with it."""
    from unittest.mock import AsyncMock

    host = "spell.example"
    stored = {"plain": "/products/lip-ink", "locale": "/fr-ca/products/lip-ink/", "query": "/products/lip-ink?v=1",
              "longer": "/products/lip-ink-shade", "longer2": "/products/lip-inkwell", "other": "/products/gloss"}
    for key, page in stored.items():
        await database.execute(
            "INSERT INTO catalog_products (product_key,merchant_id,platform,source_product_id,title,brand,"
            "source_domain,canonical_url) VALUES (:k,:m,'other',:k,'T',:b,:h,:u)",
            {"k": "spell_" + key, "m": "merch_spell_" + key, "b": "Brand " + key, "h": host,
             "u": f"https://{host}{page}"})
    seen = []

    async def exclusion(**kwargs):
        seen.append(kwargs.get("brand"))

    monkeypatch.setattr(live.sx, "require_seller_not_excluded", AsyncMock(side_effect=exclusion))
    await live._index_exclusion(live.PublicHost(host, True), "unused", "1", path=item_path, market="US")
    assert sorted(seen) == ["Brand locale", "Brand plain", "Brand query"], seen


async def test_an_option_list_is_checked_against_the_index_for_every_option_it_shows(monkeypatch):
    """A row that names only one option's SKU, under another page and product, excludes the list as it excludes a read of
    that option. Every stored form of the ID counts, and never a longer one."""
    from unittest.mock import AsyncMock

    host = "options.example"
    for key, sku in (("plain", "71"), ("gid", "gid://shopify/ProductVariant/72"), ("scoped", "shop:73"), ("longer", "740")):
        await database.execute(
            "INSERT INTO catalog_products (product_key,merchant_id,platform,source_product_id,title,brand,"
            "source_domain,canonical_url) VALUES (:k,:m,'other',:k,'T',:b,:h,:u)",
            {"k": "opt_" + key, "m": "merch_opt_" + key, "b": "Brand " + key, "h": host, "u": f"https://{host}/item/{key}"})
        await database.execute(
            "INSERT INTO catalog_skus (sku_key,product_key,merchant_id,platform,source_product_id,source_variant_id,title,"
            "currency) VALUES (:s,:k,:m,'other',:k,:v,'T','USD')", {"s": "sku_opt_" + key, "k": "opt_" + key, "m": "merch_opt_" + key, "v": sku})
    seen = []

    async def exclusion(**kwargs):
        seen.append(kwargs.get("brand"))

    monkeypatch.setattr(live.sx, "require_seller_not_excluded", AsyncMock(side_effect=exclusion))

    async def brands(variant, product=None):
        seen.clear()
        await live._index_exclusion(live.PublicHost(host, True), "unused", variant, product, path="/item/new", market="US")
        return sorted(seen)

    listed = tuple(str(i) for i in range(50, 100))
    assert await brands(listed) == ["Brand gid", "Brand plain", "Brand scoped"]
    assert [await brands(v) for v in ("71", "72", "73", "74")] == [["Brand plain"], ["Brand gid"], ["Brand scoped"], []]
    assert await brands(None) == [] and await brands(("74", "75")) == []
    # Product IDs work the same way: every one is asked about, and one names only itself.
    products = tuple("opt_" + key for key in ("none", "gid", "scoped"))
    assert await brands("0", products) == ["Brand gid", "Brand scoped"] and await brands("0", "opt_gid") == ["Brand gid"]
    assert await brands("0", ("opt_gi", None)) == [] and await brands(("71", "0"), products) == ["Brand gid", "Brand plain", "Brand scoped"]


async def test_any_item_more_index_matches_than_it_reads_refuses_as_unreadable(client, dynamic_shop, monkeypatch):
    from reap_merchant_item_ref_cases import URL as INDEXED_URL, VARIANT, url_body as known_request

    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    _market_response(d.shop, amount="15.25", variant=VARIANT, handle="lip-ink", url=INDEXED_URL, variants=[])
    await _index_rows_around(INDEXED_URL, live._INDEX_EXCLUSION_ROWS, same_page=True)
    res = await client.post(LINK_PREPARE, headers=d.headers, json=known_request())
    assert res.status_code == 503 and error(res) == "seller_check_unavailable", res.text


async def test_any_item_another_market_reads_in_its_country_and_currency(client, dynamic_shop, monkeypatch):
    """CA on (A2A_RAIL_MARKETS) and CAD in the provider's list (a2a_rail.TOKEN_CURRENCY_FIELD): the store is read
    in CA, priced in its presentment currency, the cart link pins CA, and the worker re-proves it in CA."""
    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv(live.a2a_markets.MARKETS_ENV, "US,CA")
    _market_response(d.shop, country="CA", currency="CAD", amount="19.00")
    res = await client.post(LINK_PREPARE, headers=d.headers, json=dict(preview(), quantity=1, market_country="CA"))
    assert res.status_code == 200, res.text
    selection = res.json()["selection"]
    assert (selection["market"], selection["currency"], selection["unit_price_minor"]) == ("CA", "CAD", 1900)
    assert selection["variants"] == [
        {"variant_id": VID, "variant_title": "Blue", "options": [{"name": "Shade", "value": "Blue"}],
         "unit_price_minor": 1900, "currency": "CAD", "available": True},
        {"variant_id": VID_B, "variant_title": "Red", "options": [{"name": "Shade", "value": "Red"}],
         "unit_price_minor": 1600, "currency": "CAD", "available": False}]
    assert json.loads(d.calls[0].content)["variables"]["country"] == "CA"
    opened = await client.post(DOOR, headers=d.headers, json=_live_create(selection, URL, "any-market-ca", country="CA"))
    assert opened.status_code == 202, opened.text
    pid = opened.json()["purchase_id"]
    row = dict(await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id=:id", {"id": pid}))
    assert (row["currency"], row["our_price_minor"]) == ("CAD", 1900)
    assert "country=CA" in row["checkout_url"]
    n = len(d.calls)
    step = SimpleNamespace(row=row, id=pid, worker="worker")
    assert await worker._seller_cause(step) is None
    assert json.loads(d.calls[n].content)["variables"]["country"] == "CA"
    # The store now presents another currency in CA: held, never paid in a currency the buyer did not see.
    _market_response(d.shop, country="CA", currency="USD", amount="19.00")
    assert await worker._seller_cause(step) == "seller_check_unavailable"


async def test_any_item_the_order_reproves_the_buyers_chosen_variant(client, dynamic_shop, monkeypatch):
    """The preview lists every variant; the buyer picks another one; the create reads THAT variant live (its own
    price), and the worker re-proves that variant again before money moves."""
    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    _market_response(d.shop)
    res = await client.post(LINK_PREPARE, headers=d.headers, json=dict(preview(), quantity=1))
    assert res.status_code == 200, res.text
    listed = {v["variant_id"]: v for v in res.json()["selection"]["variants"]}
    picked = listed[VID_B]
    assert picked["unit_price_minor"] == 1600
    _market_response(d.shop, variant=VID_B, amount="16.00")
    chosen = dict(res.json()["selection"], variant_id=VID_B, unit_price_minor=picked["unit_price_minor"])
    opened = await client.post(DOOR, headers=d.headers, json=_live_create(chosen, URL, "any-item-pick"))
    assert opened.status_code == 202, opened.text
    assert json.loads(d.calls[-1].content)["variables"]["id"] == "gid://shopify/ProductVariant/" + VID_B
    pid = opened.json()["purchase_id"]
    row = dict(await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id=:id", {"id": pid}))
    assert row["our_price_minor"] == 1600 and row["checkout_url"].startswith(f"https://{DOMAIN}/cart/{VID_B}:1?")
    step = SimpleNamespace(row=row, id=pid, worker="worker")
    assert await worker._seller_cause(step) is None
    assert json.loads(d.calls[-1].content)["variables"]["id"] == "gid://shopify/ProductVariant/" + VID_B
    # The picked variant's live price moved after the order: held, not paid.
    d.shop.response["data"]["node"]["price"]["amount"] = "16.01"
    assert await worker._seller_cause(step) == "seller_check_unavailable"


@pytest.mark.parametrize("market,on,fields", [
    ("NZ", "US,NZ", None),       # on, but NZD is not a currency the provider's token step reads
    ("SG", "US", None),          # not on
    ("GB", "US", None),          # not a market of the rail at all
    ("NZ", "US,NZ", "NZD"),      # the provider's list read live: NZD listed, NZ is served
])
async def test_any_item_a_market_not_served_is_refused_by_name(client, dynamic_shop, monkeypatch, market, on, fields):
    from services.payment_orchestration import a2a_rail

    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv(live.a2a_markets.MARKETS_ENV, on)
    if fields:
        monkeypatch.setattr(a2a_rail, "TOKEN_CURRENCY_FIELD", a2a_rail.TOKEN_CURRENCY_FIELD | {fields})
    currency = live.a2a_markets.currency_for(market)
    _market_response(d.shop, country=market, currency=currency or "USD", amount="21.00")
    before = await unchanged_state()
    res = await client.post(LINK_PREPARE, headers=d.headers, json=dict(preview(), quantity=1, market_country=market))
    if fields:
        assert res.status_code == 200, res.text
        assert res.json()["selection"]["currency"] == "NZD"
        return
    assert res.status_code == 400, res.text
    assert error(res) == "market_not_supported"
    payload = res.json()
    details = payload.get("details") or payload.get("error", {}).get("details") or payload
    # main's one builder (a2a_markets.market_not_supported_refusal, #3168): error, field, value, supported_markets;
    # `code` and `problems` are the gateway's to add, never the backend's.
    assert {k: details[k] for k in ("error", "field", "value", "supported_markets")} == {
        "error": "market_not_supported", "field": "market_country", "value": market, "supported_markets": ["US"]}
    assert not {"supported_currencies", "code", "problems"} & set(details), details
    selection = {"merchant_domain": DOMAIN, "product_key": "unused", "variant_id": VID, "quantity": 1,
                 "unit_price_minor": 2100, "currency": currency or "USD"}
    res = await client.post(DOOR, headers=d.headers, json=_live_create(selection, URL, "any-market-no", country=market))
    assert res.status_code == 400 and error(res) == "market_not_supported", res.text
    created = res.json().get("details") or res.json().get("error", {}).get("details") or res.json()
    assert {k: created[k] for k in ("field", "value", "supported_markets")} == {
        "field": "buyer.shipping_address.country", "value": market, "supported_markets": ["US"]}
    assert not {"supported_currencies", "code", "problems"} & set(created), created
    assert len(d.calls) == 0, "refused from our configuration alone, before any store read"
    assert await unchanged_state() == before


@pytest.mark.parametrize("named_by", ["address", "currency"])
async def test_any_item_a_create_in_a_market_on_but_not_served_is_refused_by_name(client, dynamic_shop, monkeypatch,
                                                                                named_by):
    """The create's order: under live_link.ANY_ITEM a market switched on whose currency the token step does not read
    (NZ, NZD unmeasured) is refused by name at this path's own call site, never the dark answer the enabled check
    below it would leave. Named by the address (shown USD): the address field; named by the currency alone (no
    address): the currency field, with the served currencies."""
    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv(live.a2a_markets.MARKETS_ENV, "US,NZ")
    before = await unchanged_state()
    currency = "USD" if named_by == "address" else "NZD"
    selection = {"merchant_domain": DOMAIN, "product_key": "unused", "variant_id": VID, "quantity": 1,
                 "unit_price_minor": 2100, "currency": currency}
    body = _live_create(selection, URL, "nz-on-unserved-" + named_by, country="NZ")
    if named_by == "currency":
        # No address (the buyer page collects it, shipping capture on): the market is the currency's own.
        import routes.agent_commerce_purchases as unified

        monkeypatch.setattr(unified.shipping_capture, "capture_enabled", lambda: True)
        body["buyer"].pop("shipping_address")
    res = await client.post(DOOR, headers=d.headers, json=body)
    assert res.status_code == 400 and error(res) == "market_not_supported", res.text
    details = res.json().get("details") or res.json().get("error", {}).get("details") or res.json()
    if named_by == "address":
        assert {k: details[k] for k in ("field", "value", "supported_markets")} == {
            "field": "buyer.shipping_address.country", "value": "NZ", "supported_markets": ["US"]}
        assert "supported_currencies" not in details
    else:
        assert {k: details[k] for k in ("field", "value", "supported_markets", "supported_currencies")} == {
            "field": "expected_currency", "value": "NZD", "supported_markets": ["US"], "supported_currencies": ["USD"]}
    assert not {"code", "problems"} & set(details), details
    assert len(d.calls) == 0 and await unchanged_state() == before


async def test_any_item_off_another_market_stays_dark(client, dynamic_shop, monkeypatch):
    d = dynamic_shop
    monkeypatch.setenv(live.a2a_markets.MARKETS_ENV, "US,CA")
    _market_response(d.shop, country="CA", currency="CAD", amount="19.00")
    res = await client.post(LINK_PREPARE, headers=d.headers, json=dict(preview(), quantity=1, market_country="CA"))
    assert res.status_code == 404, res.text
    assert len(d.calls) == 0
    # A market not switched on is main's refusal by name (#3168), for every agent, dial or not; never a store read.
    monkeypatch.setenv(live.a2a_markets.MARKETS_ENV, "US")
    res = await client.post(LINK_PREPARE, headers=d.headers, json=dict(preview(), quantity=1, market_country="SG"))
    assert res.status_code == 400 and error(res) == "market_not_supported", res.text
    assert len(d.calls) == 0


# ── a `www.` page host: every policy check on the canonical host, the page host only to bind and fetch ────────────

WWW = "www." + DOMAIN


def _on_page_host(d, monkeypatch, page):
    """The fake store answers as the store at `page` (its primary domain), and both spellings resolve to it."""
    async def resolve(host):
        assert host in (DOMAIN, WWW), host
        return ["93.184.215.14"]

    monkeypatch.setattr(live.pinned_fetch, "_resolve", resolve)
    data = d.shop.response["data"]
    data["shop"]["primaryDomain"]["host"] = page
    data["node"]["product"]["onlineStoreUrl"] = f"https://{page}/products/new-shade"


@pytest.mark.parametrize("page", [DOMAIN, WWW])
@pytest.mark.parametrize("named", [DOMAIN, WWW])
async def test_www_page_and_merchant_domain_matrix(client, dynamic_shop, monkeypatch, page, named):
    """Either spelling of the page under either spelling of merchant_domain: the page host is read and bound (the
    cart link, the purchase row); policy facts are written under the canonical host."""
    d = dynamic_shop
    _on_page_host(d, monkeypatch, page)
    url = f"https://{page}/products/new-shade"
    payload = dict(preview(), quantity=1, merchant_domain=named, product_url=url)
    res = await client.post(LINK_PREPARE, headers=d.headers, json=payload)
    assert res.status_code == 200, res.text
    assert res.json()["selection"]["merchant_domain"] == page
    assert str(d.calls[0].url) == f"https://{page}/api/2026-04/graphql.json"
    assert await verdict_rows() == [(DOMAIN, "US", "positive", "first_sight", "first_sight_passed")]
    body = dict(start(), quantity=1, merchant_domain=named, product_url=url)
    opened = await client.post(DOOR, headers=d.headers, json=body)
    assert opened.status_code == 202, opened.text
    row = await database.fetch_one("SELECT merchant_domain, checkout_url FROM a2a_rail_purchases WHERE id=:id",
                                   {"id": opened.json()["purchase_id"]})
    assert row["merchant_domain"] == page and row["checkout_url"].startswith(f"https://{page}/cart/{VID}:1?")
    assert {str(c.url).split("/")[2] for c in d.calls} == {page}
    buckets = await _buckets()
    assert "store_check:host:" + DOMAIN in buckets and not any(WWW in b for b in buckets)


CHECKOUT = "checkout." + DOMAIN  # the address many brands give Shopify beside a site they build themselves


def _asked_at(d, monkeypatch, main):
    """The fake shop answers at every address of its site and knows itself at `main` only. Returns the requests."""
    async def resolve(host):
        assert host in (DOMAIN, WWW, CHECKOUT), host
        return ["93.184.215.14"]

    monkeypatch.setattr(live.pinned_fetch, "_resolve", resolve)
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv("AGENPAZ_PRODUCT_READ_ENABLED", "1")
    _market_response(d.shop, url=f"https://{main}/products/new-shade")
    data = d.shop.response["data"]
    data["product"] = data["node"]["product"]
    data["shop"]["primaryDomain"]["host"] = main

    def ask(host, step):
        body = dict(preview(), quantity=1, merchant_domain=host, product_url=f"https://{host}/products/new-shade")
        if step != "exact":
            del body["variant_id"]
        return dict(body, purpose="product_read") if step == "read" else body
    return ask


def _main_host(res):
    body = res.json()
    return (body.get("detail") or body).get("main_host")


@pytest.mark.parametrize("step", ["options", "exact", "read"])
@pytest.mark.parametrize("asked,main", [(DOMAIN, WWW), (WWW, DOMAIN), (DOMAIN, CHECKOUT), (CHECKOUT, WWW)])
async def test_a_shop_asked_elsewhere_on_its_site_says_where_and_is_looked_at_there(
        client, dynamic_shop, monkeypatch, asked, main, step):
    """The question at the wrong address is no look at the store, however often it is asked: the first look (one in ten
    minutes) is still there for the question at the right one. Nothing is accepted before the shop confirms itself."""
    d = dynamic_shop
    ask = _asked_at(d, monkeypatch, main)
    before = await unchanged_state()
    for tries in range(1, 5):
        res = await client.post(LINK_PREPARE, headers=d.headers, json=ask(asked, step))
        assert res.status_code == 409 and error(res) == "seller_identity_unverified", res.text
        assert _main_host(res) == main and len(d.calls) == tries
    assert await verdict_rows() == []
    res = await client.post(LINK_PREPARE, headers=d.headers, json=ask(main, step))
    assert res.status_code == 200, res.text
    answer = res.json()
    [found] = [answer[key] for key in ("options", "selection", "product_options") if key in answer]
    assert found["merchant_domain"] == main
    if step == "read":
        return
    assert await unchanged_state() == before
    assert await verdict_rows() == [(d.policy.policy_host(main), "US", "positive", "first_sight", "first_sight_passed")]
    if step == "exact":
        url = f"https://{main}/products/new-shade"
        opened = await client.post(DOOR, headers=d.headers, json=_live_create(found, url, "own-address"))
        assert opened.status_code == 202, opened.text
        row = await database.fetch_one("SELECT merchant_domain, checkout_url FROM a2a_rail_purchases WHERE id=:id",
                                       {"id": opened.json()["purchase_id"]})
        assert row["merchant_domain"] == main and row["checkout_url"].startswith(f"https://{main}/cart/{VID}:1?")


@pytest.mark.parametrize("step", ["options", "exact"])
async def test_a_purchase_started_at_the_wrong_address_opens_nothing_and_says_where(client, dynamic_shop, monkeypatch, step):
    d = dynamic_shop
    ask = _asked_at(d, monkeypatch, CHECKOUT)
    witness = {"merchant_domain": DOMAIN, "product_key": "unused", "variant_id": VID, "quantity": 1,
               "unit_price_minor": 1450, "currency": "USD"}
    res = await client.post(DOOR, headers=d.headers, json=_live_create(witness, URL, "wrong-address-" + step))
    assert res.status_code == 409 and error(res) == "seller_identity_unverified", res.text
    assert _main_host(res) == CHECKOUT
    assert await _purchases() == d.shop.previous_purchases
    assert (await client.post(LINK_PREPARE, headers=d.headers, json=ask(CHECKOUT, step))).status_code == 200


@pytest.mark.parametrize("main", ["other.example", "checkout.other.example", "fixture-shop.myshopify.com"])
async def test_a_shop_of_another_site_is_refused_without_a_hint_and_keeps_its_first_look(
        client, dynamic_shop, monkeypatch, main):
    """A copy of a store can pass the real store's answers on. That proves nothing about the address in the link."""
    d = dynamic_shop
    ask = _asked_at(d, monkeypatch, main)
    res = await client.post(LINK_PREPARE, headers=d.headers, json=ask(DOMAIN, "exact"))
    assert res.status_code == 409 and error(res) == "seller_identity_unverified", res.text
    assert "main_host" not in res.text and main not in res.text
    again = await client.post(LINK_PREPARE, headers=d.headers, json=ask(DOMAIN, "exact"))
    assert again.status_code == 429 and len(d.calls) == 1, again.text


@pytest.mark.parametrize("name", ["", "  ", "Shop\x07", None])
async def test_a_shop_that_says_nothing_usable_about_itself_gets_no_hint(client, dynamic_shop, monkeypatch, name):
    d = dynamic_shop
    ask = _asked_at(d, monkeypatch, CHECKOUT)
    d.shop.response["data"]["shop"]["name"] = name
    res = await client.post(LINK_PREPARE, headers=d.headers, json=ask(DOMAIN, "exact"))
    assert res.status_code == 409 and error(res) == "seller_identity_unverified", res.text
    assert _main_host(res) is None


@pytest.mark.parametrize("step", ["options", "exact", "read"])
@pytest.mark.parametrize("main", [DOMAIN, WWW, CHECKOUT])
async def test_an_exclusion_on_the_sites_listing_binds_every_address_of_the_shop(
        client, dynamic_shop, monkeypatch, main, step):
    """Our row of the page names the site, and its brand is excluded. The live vendor has another name. Whatever the
    shop calls its own address, the item is refused, for a check and for a purchase."""
    from unittest.mock import AsyncMock

    d = dynamic_shop
    ask = _asked_at(d, monkeypatch, main)
    row = dict(await database.fetch_one("SELECT * FROM catalog_products WHERE source_domain=:h LIMIT 1", {"h": DOMAIN}))
    await database.execute(
        f"INSERT INTO catalog_products ({', '.join(row)}) VALUES ({', '.join(':' + c for c in row)})",
        dict(row, product_key=row["product_key"] + "_site_row", brand="Excluded Brand", merchant_id="merch_site_row",
             canonical_url=URL, source_product_id="888002"))

    async def exclusion(**kwargs):
        if kwargs.get("brand") == "Excluded Brand":
            raise live.sx.SellerRefused("seller_excluded")

    monkeypatch.setattr(live.sx, "require_seller_not_excluded", AsyncMock(side_effect=exclusion))
    monkeypatch.setattr(d.policy.sx, "require_seller_not_excluded", AsyncMock(side_effect=exclusion))
    res = await client.post(LINK_PREPARE, headers=d.headers, json=ask(main, step))
    assert res.status_code == 409 and error(res) == "seller_excluded", res.text
    await forget_first_sights()  # that read spent the store's first look
    witness = {"merchant_domain": main, "product_key": "unused", "variant_id": VID, "quantity": 1,
               "unit_price_minor": 1450, "currency": "USD"}
    res = await client.post(DOOR, headers=d.headers,
                            json=_live_create(witness, f"https://{main}/products/new-shade", "excluded-" + step))
    assert res.status_code == 409 and error(res) == "seller_excluded", res.text
    assert await _purchases() == d.shop.previous_purchases


@pytest.mark.parametrize("recorded", [DOMAIN, CHECKOUT])
@pytest.mark.parametrize("signal", ["negative", "block", "disabled"])
async def test_a_fact_under_either_address_stops_the_way_from_the_link_to_the_shop(
        client, dynamic_shop, monkeypatch, recorded, signal):
    """The link names the site, and the shop calls itself `checkout.`: what is recorded under one of them is enough."""
    from db import agenpaz_store_verdicts as verdicts

    d = dynamic_shop
    ask = _asked_at(d, monkeypatch, CHECKOUT)
    if signal == "negative":
        assert await verdicts.record_negative(recorded, "US", "login_required", source="checkout")
    elif signal == "block":
        d.policy.agent_run_condition.agent_blocks.clear_answer.side_effect = lambda rail, domain: domain != recorded
    else:
        async def disabled(host, market):
            return host == recorded
        monkeypatch.setattr(d.policy, "merchant_disabled", disabled)
    first = await client.post(LINK_PREPARE, headers=d.headers, json=ask(DOMAIN, "exact"))
    if recorded == DOMAIN:
        assert first.status_code in (404, 409) and _main_host(first) is None and not d.calls, first.text
        return
    assert _main_host(first) == CHECKOUT
    second = await client.post(LINK_PREPARE, headers=d.headers, json=ask(CHECKOUT, "exact"))
    assert second.status_code in (404, 409) and _main_host(second) is None and len(d.calls) == 1, second.text


@pytest.mark.parametrize("host,other,same", [
    ("shop.example", "www.shop.example", True), ("shop.example", "checkout.shop.example", True),
    ("checkout.shop.example", "www.shop.example", True), ("us.shop.co.uk", "shop.co.uk", True),
    ("shop.example", "shop.example", False), ("shop.example", "shop.other.example", False),
    ("us.shop.example", "checkout.shop.example", False), ("www.us.shop.example", "us.shop.example", True),
    ("shop.example", "notshop.example", False), ("shop.co.uk", "other.co.uk", False),
    ("shop-a.myshopify.com", "shop-b.myshopify.com", False), ("shop-a.myshopify.com", "myshopify.com", False), ("shop.co.uk", "co.uk", False),
    ("shop.example", "shop.myshopify.com", False),
    ("shop.example", "www.www.shop.example", False), ("shop.example", "checkout.shop.example:8443", False),
    ("shop.example", "", False), ("shop.example", None, False), ("localhost", "www.localhost", False)])
def test_one_site_is_a_host_its_www_and_its_subdomains(host, other, same):
    from services.payment_orchestration import agenpaz_eligibility as policy

    assert policy.same_site(host, other) is same and policy.same_site(other, host) is same


@pytest.mark.parametrize("recorded,page", [(DOMAIN, WWW), (WWW, DOMAIN), (WWW, WWW), (DOMAIN, DOMAIN)])
@pytest.mark.parametrize("signal", ["negative", "block", "exclusion", "disabled"])
async def test_www_a_fact_under_either_spelling_binds_both(client, dynamic_shop, monkeypatch, recorded, page, signal):
    from unittest.mock import AsyncMock
    from db import agenpaz_store_verdicts as verdicts
    from db.merchant_purchasability import normalize_domain

    d = dynamic_shop
    _on_page_host(d, monkeypatch, page)
    if signal == "negative":
        assert await verdicts.record_negative(recorded, "US", "login_required", source="checkout")
    elif signal == "block":
        # The block store keys every row by its folded domain (db/partner_agent_merchant_blocks): what reaches it
        # must be the canonical host whatever the page's spelling.
        blocked = normalize_domain(recorded)
        d.policy.agent_run_condition.agent_blocks.clear_answer.side_effect = (
            lambda rail, domain: domain != blocked)
    elif signal == "exclusion":
        async def exclusion(**kwargs):
            if kwargs.get("domain") == normalize_domain(recorded):
                raise live.sx.SellerRefused("seller_excluded")
        monkeypatch.setattr(d.policy.sx, "require_seller_not_excluded", AsyncMock(side_effect=exclusion))
        monkeypatch.setattr(live.sx, "require_seller_not_excluded", AsyncMock(side_effect=exclusion))
    elif signal == "disabled":
        async def disabled(host, market):
            return host == normalize_domain(recorded)
        monkeypatch.setattr(d.policy, "merchant_disabled", disabled)
    url = f"https://{page}/products/new-shade"
    res = await client.post(LINK_PREPARE, headers=d.headers,
                            json=dict(preview(), quantity=1, merchant_domain=page, product_url=url))
    assert res.status_code in (404, 409), res.text
    assert len(d.calls) == 0, "refused before any store read"


@pytest.mark.parametrize("page,named,status", [
    ("www.www." + DOMAIN, "www.www." + DOMAIN, 404),   # folds to a www. host, which is not canonical
    ("www.www." + DOMAIN, WWW, 400),                    # does not fold to the named merchant
    ("other.example", DOMAIN, 400),                     # a foreign host
    ("shop." + DOMAIN, DOMAIN, 400),                    # a subdomain is another store
])
async def test_www_hosts_that_do_not_fold_to_one_store_are_refused(client, dynamic_shop, monkeypatch, page, named,
                                                                    status):
    d = dynamic_shop
    url = f"https://{page}/products/new-shade"
    res = await client.post(LINK_PREPARE, headers=d.headers,
                            json=dict(preview(), quantity=1, merchant_domain=named, product_url=url))
    assert res.status_code == status, res.text
    assert len(d.calls) == 0


def test_www_policy_host_and_page_host_rules():
    from services.payment_orchestration import agenpaz_eligibility as policy

    assert policy.policy_host("WWW." + DOMAIN) == DOMAIN and policy.policy_host(DOMAIN) == DOMAIN
    assert policy.policy_host("www.www." + DOMAIN) == WWW
    assert policy.policy_host("not a host") is None
    assert policy.page_host_ok(DOMAIN) is policy.safe_host(DOMAIN) is True
    assert policy.page_host_ok(WWW) is True
    for host in ("www.www." + DOMAIN, "shop." + DOMAIN + ".", "WWW." + DOMAIN, "127.0.0.1"):
        assert policy.page_host_ok(host) is False, host


@pytest.mark.parametrize("answer", ["refused", "private", "other_host"])
def test_www_a_page_host_must_resolve_publicly_on_its_own(monkeypatch, answer):
    """The canonical host passing is not enough for its www twin: the www host's own address check runs, and a
    refusal (no public address, a private one, a prod target) refuses the page host. The canonical host needs no
    second check."""
    from services.payment_orchestration import agenpaz_eligibility as policy

    asked = []

    def check_url(url, *, refuse_prod_targets):
        asked.append((url, refuse_prod_targets))
        if "www." not in url:
            return (DOMAIN, ["203.0.113.8"])
        if answer == "other_host":
            return ("elsewhere.example", ["203.0.113.9"])
        raise (ValueError if answer == "private" else policy.pinned_fetch.PinnedFetchRefused)("refused")

    monkeypatch.setattr(policy.pinned_fetch, "check_url", check_url)
    assert policy.page_host_ok(WWW) is False
    assert (f"https://{WWW}/", True) in asked
    asked.clear()
    assert policy.page_host_ok(DOMAIN) is True and asked == [(f"https://{DOMAIN}/", True)]


@pytest.mark.parametrize("spelling", ["trailing_slash", "upper_case_handle"])
async def test_any_item_a_link_the_live_read_cannot_take_is_refused_not_priced_by_the_index(client, dynamic_shop,
                                                                                          monkeypatch, spelling):
    """An indexed item's link in a spelling the live read refuses to bind (a trailing slash, an upper-case handle)
    is refused: the index resolves it, but the index never prices this path."""
    from reap_merchant_item_ref_cases import URL as INDEXED_URL, VARIANT, url_body as known_request

    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    _market_response(d.shop, amount="15.25", variant=VARIANT, handle="lip-ink", url=INDEXED_URL, variants=[])
    url = INDEXED_URL + "/" if spelling == "trailing_slash" else INDEXED_URL.replace("lip-ink", "Lip-Ink")
    on = await client.post(LINK_PREPARE, headers=d.headers, json=known_request(url))
    monkeypatch.delenv(live.ANY_ITEM)
    indexed = await client.post(LINK_PREPARE, headers=d.headers, json=known_request(url))
    assert indexed.status_code == 200 and indexed.json()["selection"]["unit_price_minor"] == 1399, indexed.text
    assert on.status_code in (404, 409) and "selection" not in on.text, on.text


# ── known items enter the live path (live.KNOWN_ITEM): the catalog row is a pointer, the live read prices ──────────

import hashlib  # noqa: E402

KNOWN_CONTRACT = Path(__file__).parent / "fixtures" / "start_purchase_known_item"
#: The gateway's own bytes: PIVOTA-Agent tests/start_purchase_known_item_contract.node.test.cjs runs the REAL
#: start_purchase (commerceToolSurface -> orchestratedPurchaseTool -> the REAL create client) and pins the same sha256s.
KNOWN_SHA256 = {
    "create_body.json": "87247278ef9cbd9d71d1e59688232ce96f654e474aed734b9b99fa7127c64e93",
    "create_header_names.json": "6b81bab558182b6013b83416153f652f6a0fde78900c9449dc2f16814117d6e0",
}


def _contract(name):
    raw = (KNOWN_CONTRACT / name).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == KNOWN_SHA256[name], f"{name} drifted from the gateway's bytes"
    return json.loads(raw)


def _gateway_create(**changes):
    """The gateway's known-item create body, byte for byte (only `changes` differ, each named by its test)."""
    return {**_contract("create_body.json"), **changes}


def _gateway_headers():
    """The headers the gateway sends with it: its identity token and no AgenPaz policy header (auth is the suite's)."""
    import services.a2a_door_live_proof as door_live

    names = _contract("create_header_names.json")
    assert door_live.GATEWAY_IDENTITY_HEADER.lower() in names
    assert "x-pivota-agenpaz-policy" not in names
    return {door_live.GATEWAY_IDENTITY_HEADER: "gateway-identity-token-shaped"}


@pytest.fixture
def known_item(dynamic_shop, monkeypatch):
    from reap_merchant_item_ref_cases import URL as INDEXED_URL, VARIANT

    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv(live.KNOWN_ITEM, "1")
    # The store's live answer for the indexed item: 15.25 (the index says 13.99).
    _market_response(dynamic_shop.shop, amount="15.25", variant=VARIANT, handle="lip-ink", url=INDEXED_URL,
                     variants=[])
    return dynamic_shop


def _stored_price_loader_forbidden(monkeypatch):
    from unittest.mock import AsyncMock
    import routes.agent_commerce_reap as reap_routes

    loader = AsyncMock(side_effect=AssertionError("the stored-price loader ran"))
    monkeypatch.setattr(reap_routes, "_load_cart_link_item", loader)
    return loader


async def _click_context(checkout_url):
    raw = await database.fetch_val("SELECT context FROM surface_click_events WHERE destination_url=:u",
                                   {"u": checkout_url})
    return raw if isinstance(raw, dict) else json.loads(raw)


async def _purchases():
    return await database.fetch_val("SELECT COUNT(*) FROM a2a_rail_purchases")


async def test_known_item_the_gateways_create_is_priced_by_the_live_read(client, known_item, monkeypatch):
    """The gateway's real start_purchase bytes: the product_key points at our row's page; the store's live read
    prices it (15.25, never the index's 13.99), it is admitted without the policy header, and the worker re-proves
    it."""
    from reap_merchant_item_ref_cases import VARIANT
    from reap_selection_prepare_cases import PRODUCT, SELLER

    d = known_item
    loader = _stored_price_loader_forbidden(monkeypatch)
    before = await unchanged_state()
    opened = await client.post(DOOR, headers=_gateway_headers(), json=_gateway_create())
    assert opened.status_code == 202, opened.text
    pid = opened.json()["purchase_id"]
    row = dict(await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id=:id", {"id": pid}))
    assert row["our_price_minor"] == 1525 and row["currency"] == "USD" and row["merchant_domain"] == DOMAIN
    assert row["product_key"].startswith(live.PREFIX + "sf.") and row["agenpaz_seller_id"] == SELLER
    assert row["checkout_url"].startswith(f"https://{DOMAIN}/cart/{VARIANT}:1?")
    context = await _click_context(row["checkout_url"])
    assert context["catalog_product_key"] == PRODUCT and context["price_source"] == "live_read"
    assert "catalog_unit_minor" not in context and "door_quote" not in context
    assert len(d.calls) == 1 and loader.await_count == 0
    sent = json.loads(d.calls[0].content)
    assert sent["variables"] == {"id": "gid://shopify/ProductVariant/" + VARIANT, "country": "US"}
    [call] = d.routes.door_live_proof.from_gateway.await_args_list
    assert call.args[0].get("x-pivota-gateway-identity") == "gateway-identity-token-shaped"
    after = await unchanged_state()
    for table in ("catalog_products", "catalog_skus", "catalog_offers", "external_product_seeds"):
        assert before[table] == after[table]
    step = SimpleNamespace(row=row, id=pid, worker="worker")
    assert await worker._seller_cause(step) is None and len(d.calls) == 2


async def test_known_item_the_buyers_variant_is_the_one_read_even_one_the_index_does_not_hold(client, known_item):
    """The buyer named a variant (`variant_id`) our catalog row does not hold: the live read asks the store for THAT
    variant (never the row's only one), and the store's answer for it prices it."""
    from reap_merchant_item_ref_cases import URL as INDEXED_URL

    d = known_item
    chosen = "40000000000009"
    _market_response(d.shop, amount="17.40", variant=chosen, handle="lip-ink", url=INDEXED_URL, variants=[])
    opened = await client.post(DOOR, headers=_gateway_headers(),
                               json=_gateway_create(variant_id=chosen, expected_unit_price_minor=1740))
    assert opened.status_code == 202, opened.text
    sent = json.loads(d.calls[0].content)
    assert sent["variables"]["id"] == "gid://shopify/ProductVariant/" + chosen
    row = await database.fetch_one("SELECT our_price_minor, checkout_url FROM a2a_rail_purchases WHERE id=:id",
                                   {"id": opened.json()["purchase_id"]})
    assert row["our_price_minor"] == 1740 and row["checkout_url"].startswith(f"https://{DOMAIN}/cart/{chosen}:1?")


@pytest.mark.parametrize("dials", ["off", "any_item_only", "known_item_only"])
async def test_known_item_off_the_gateways_create_is_priced_from_the_index(client, dynamic_shop, monkeypatch, dials):
    """Off (either dial missing): exactly as before -- the indexed row takes the legacy path (it asks the legacy
    protocol gate, which this fixture makes unreadable, so it refuses as before), and no store is read."""
    from reap_merchant_item_ref_cases import URL as INDEXED_URL, VARIANT

    d = dynamic_shop
    if dials == "any_item_only":
        monkeypatch.setenv(live.ANY_ITEM, "1")
    if dials == "known_item_only":
        monkeypatch.setenv(live.KNOWN_ITEM, "1")
    _market_response(d.shop, amount="15.25", variant=VARIANT, handle="lip-ink", url=INDEXED_URL, variants=[])
    res = await client.post(DOOR, headers=_gateway_headers(), json=_gateway_create())
    # The same answer the code before this change gives (checked on the PR2 base): the legacy gate was asked.
    assert res.status_code == 404 and error(res) == "not_available_on_this_rail", res.text
    assert d.policy.agent_run_condition.checkout_facts.run_condition_answer.await_count == 1
    assert len(d.calls) == 0 and await _purchases() == d.shop.previous_purchases


@pytest.mark.parametrize("failure", ["store_error", "no_such_variant", "unavailable"])
async def test_known_item_no_store_answer_refuses_and_never_falls_back(client, known_item, monkeypatch, failure):
    d = known_item
    loader = _stored_price_loader_forbidden(monkeypatch)
    if failure == "store_error":
        d.shop.status = 500
    elif failure == "no_such_variant":
        d.shop.response["data"]["node"] = None
    else:
        d.shop.response["data"]["node"]["availableForSale"] = False
    before = await unchanged_state()
    res = await client.post(DOOR, headers=_gateway_headers(), json=_gateway_create())
    assert res.status_code == 409 and error(res) == "row_variant_unverified", res.text
    assert loader.await_count == 0 and await unchanged_state() == before
    assert await _purchases() == d.shop.previous_purchases


async def test_known_item_a_store_that_does_not_answer_in_time_says_so(client, known_item, monkeypatch):
    """The gateway tells the agent to try again by this reason (PIVOTA-Agent orchestratedPurchaseTool.js)."""
    loader = _stored_price_loader_forbidden(monkeypatch)

    async def slow(*args, **kwargs):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(live, "_post", slow)
    before = await unchanged_state()
    res = await client.post(DOOR, headers=_gateway_headers(), json=_gateway_create())
    assert res.status_code == 409 and error(res) == "row_variant_unverified", res.text
    assert "store_timeout" in res.text and loader.await_count == 0 and await unchanged_state() == before


async def test_known_item_the_index_price_is_never_the_answer(client, known_item, monkeypatch):
    """Shown the index's 13.99, the live 15.25 refuses (price_changed): the stored price is never charged."""
    d = known_item
    loader = _stored_price_loader_forbidden(monkeypatch)
    res = await client.post(DOOR, headers=_gateway_headers(), json=_gateway_create(expected_unit_price_minor=1399))
    assert res.status_code == 409 and error(res) == "price_changed", res.text
    assert len(d.calls) == 1 and loader.await_count == 0 and await _purchases() == d.shop.previous_purchases


async def test_known_item_the_same_key_replays_the_same_purchase(client, known_item, monkeypatch):
    d = known_item
    first = await client.post(DOOR, headers=_gateway_headers(), json=_gateway_create())
    assert first.status_code == 202, first.text
    pid = first.json()["purchase_id"]
    again = await client.post(DOOR, headers=_gateway_headers(), json=_gateway_create())
    assert again.status_code == 202 and again.json()["purchase_id"] == pid
    assert len(d.calls) == 1, "a replay reads no store"
    monkeypatch.delenv(live.KNOWN_ITEM)
    off = await client.post(DOOR, headers=_gateway_headers(), json=_gateway_create())
    assert off.status_code == 202 and off.json()["purchase_id"] == pid
    other = await client.post(DOOR, headers=_gateway_headers(), json=_gateway_create(quantity=2))
    assert other.status_code == 409 and error(other) == "idempotency_conflict"
    assert await _purchases() == d.shop.previous_purchases + 1


@pytest.mark.parametrize("signal", ["block", "exclusion", "negative_verdict", "no_page", "market", "not_approved"])
async def test_known_item_every_store_check_still_holds(client, known_item, monkeypatch, signal):
    from unittest.mock import AsyncMock
    from db import agenpaz_store_verdicts as verdicts

    d = known_item
    loader = _stored_price_loader_forbidden(monkeypatch)
    body = _gateway_create()
    if signal == "block":
        d.policy.agent_run_condition.agent_blocks.clear_answer.return_value = False
    elif signal == "exclusion":
        excluded = AsyncMock(side_effect=live.sx.SellerRefused("seller_excluded"))
        monkeypatch.setattr(d.policy.sx, "require_seller_not_excluded", excluded)
        monkeypatch.setattr(live.sx, "require_seller_not_excluded", excluded)
    elif signal == "negative_verdict":
        assert await verdicts.record_negative("www." + DOMAIN, "US", "login_required", source="checkout")
    elif signal == "no_page":
        await database.execute("UPDATE external_product_seeds SET destination_url=NULL")
    elif signal == "market":
        body["buyer"] = dict(body["buyer"], shipping_address=dict(body["buyer"]["shipping_address"], country="NZ"))
    elif signal == "not_approved":
        monkeypatch.setenv(d.policy.AGENTS, "agent_another")
    before = await unchanged_state()
    res = await client.post(DOOR, headers=_gateway_headers(), json=body)
    expected = {"block": (404, None), "exclusion": (404, None), "negative_verdict": (404, None),
                "no_page": (409, "row_not_found"), "market": (400, "market_not_supported"),
                "not_approved": (404, "not_available_on_this_rail")}[signal]
    assert res.status_code == expected[0], res.text
    if expected[1]:
        assert error(res) == expected[1]
    if signal == "market":
        # main's one builder (a2a_markets.market_not_supported_refusal, #3168), its canonical keys only.
        details = res.json().get("details") or res.json().get("error", {}).get("details") or res.json()
        assert {k: details[k] for k in ("error", "field", "value", "supported_markets")} == {
            "error": "market_not_supported", "field": "buyer.shipping_address.country", "value": "NZ",
            "supported_markets": ["US"]}
        assert not {"supported_currencies", "code", "problems"} & set(details), details
    assert len(d.calls) == 0 and await unchanged_state() == before
    # Only the agent without the grant reaches the old path (the legacy gate, unreadable here, refuses it).
    # Not approved: the create is exactly the legacy one (its protocol gate, unreadable here, refuses before any
    # loader); every other signal refuses on the live path. Neither reads a stored price.
    assert loader.await_count == 0


# ── one proof: a door_read riding along (the gateway's or the picker's) is checked, never a second proof ───────────

def _rider(**changes):
    from datetime import datetime, timezone
    from reap_merchant_item_ref_cases import VARIANT

    read = {"source": "ucp_lookup_catalog", "host": DOMAIN, "market": "US", "variant_id": VARIANT,
            "outcome": "found", "product_handle": "lip-ink", "available": True, "price_minor": 1399,
            "currency": "USD", "read_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")}
    read.update(changes)
    return read


def _prove_spy(monkeypatch):
    import services.a2a_door_live_proof as door_live

    seen = []
    real = door_live.prove

    def prove(*args, **kwargs):
        seen.append(kwargs.get("seed_host"))
        return real(*args, **kwargs)

    monkeypatch.setattr(door_live, "prove", prove)
    return seen


@pytest.mark.parametrize("case", ["fresh", "stale", "another_variant", "flag_off", "unadmitted"])
async def test_known_item_a_gateway_door_read_is_checked_not_a_second_proof(client, known_item, monkeypatch, case):
    """A fresh door_read the gateway sent (its identity admitted it, on THIS path: the door_live flag does not matter
    here) passes the check and prices nothing: the live read's 15.25 is charged, not the read's 13.99. Stale, about
    another variant, or not admitted (the identity does not verify): refused before any store read."""
    import services.a2a_door_live_proof as door_live

    d = known_item
    loader = _stored_price_loader_forbidden(monkeypatch)
    seen = _prove_spy(monkeypatch)
    if case != "flag_off":
        monkeypatch.setenv(door_live.A2A_DOOR_LIVE_PROOF_ENABLED_ENV, "1")
    read = {"fresh": _rider(), "stale": _rider(read_at="2026-01-01T00:00:00Z"),
            "another_variant": _rider(variant_id="40000000000002"), "flag_off": _rider(), "unadmitted": _rider()}[case]
    if case == "unadmitted":
        from unittest.mock import AsyncMock

        # The entry's own admission verified the identity; the rider's re-check (its own) does not.
        monkeypatch.setattr(d.routes.door_live_proof, "from_gateway", AsyncMock(side_effect=[True, False, False]))
    res = await client.post(DOOR, headers=_gateway_headers(), json=_gateway_create(door_read=read))
    if case in ("fresh", "flag_off"):
        assert res.status_code == 202, res.text
        row = await database.fetch_one("SELECT our_price_minor FROM a2a_rail_purchases WHERE id=:id",
                                       {"id": res.json()["purchase_id"]})
        assert row["our_price_minor"] == 1525 and len(d.calls) == 1 and seen == [DOMAIN]
    else:
        assert res.status_code == 409 and error(res) == "row_variant_unverified", res.text
        assert len(d.calls) == 0 and await _purchases() == d.shop.previous_purchases
        assert seen == ([] if case == "unadmitted" else [DOMAIN])
    assert loader.await_count == 0


def _selection_request():
    from starlette.requests import Request

    return Request({"type": "http", "method": "POST", "path": "/internal", "headers": [], "query_string": b""})


@pytest.mark.parametrize("read", ["fresh", "none", "stale", "unadmitted"])
async def test_known_item_a_picker_pick_is_proven_once_on_the_dynamic_path(client, known_item, monkeypatch, read):
    """A product selection's quote and approve (routes/agent_product_selections.py) enter the dynamic path as
    `selection`: each is proven by ONE live read (the stored-price loader never runs); the picker's door_read is
    checked (fresh, admitted by the selection's caller) and never prices; stale or unadmitted is refused."""
    from unittest.mock import AsyncMock
    import routes.agent_commerce_purchases as door
    import routes.agent_commerce_reap as reap_routes
    import services.a2a_door_live_proof as door_live
    import services.reap_agentic_purchase as reap_svc
    from reap_merchant_item_ref_cases import URL as INDEXED_URL, VARIANT

    d = known_item
    loader = _stored_price_loader_forbidden(monkeypatch)
    seen = _prove_spy(monkeypatch)
    monkeypatch.setenv(door_live.A2A_DOOR_LIVE_PROOF_ENABLED_ENV, "1")
    rider = {"fresh": _rider(), "none": None, "stale": _rider(read_at="2026-01-01T00:00:00Z"),
             "unadmitted": _rider()}[read]
    pick = reap_routes.PreparePurchaseSelectionRequest(
        item_source="cart_link", merchant_domain=DOMAIN, product_url=INDEXED_URL, variant_id=VARIANT, quantity=1,
        market_country="US")
    quote = {} if rider is None else {"door_read": rider}
    if read == "stale":
        with pytest.raises(reap_svc.PurchaseRefused) as refused:
            await door._prepare_link_selection(d.caller, pick, request=_selection_request(), selection=True, **quote)
        assert refused.value.reason == "row_variant_unverified" and len(d.calls) == 0
        return
    if read != "unadmitted":
        prepared = await door._prepare_link_selection(d.caller, pick, request=_selection_request(), selection=True,
                                                      **quote)
        assert prepared.status_code == 200
        assert json.loads(prepared.body)["selection"]["unit_price_minor"] == 1525
        assert len(d.calls) == 1
    calls = len(d.calls)
    payload = _live_create({"merchant_domain": DOMAIN, "product_key": None, "variant_id": VARIANT, "quantity": 1,
                            "unit_price_minor": 1525, "currency": "USD"}, INDEXED_URL, "picker-" + read)
    payload["payment_preference"] = {"rail": "a2a", "source": "link_policy"}
    if rider is not None:
        payload["door_read"] = rider
    req = door.CreatePurchaseRequest.model_validate(payload)

    async def owner_of(agent_id):
        return "owner-hash-fixture"

    async def reap_handoff():
        raise reap_svc.PurchaseRefused("not_available_on_this_rail")

    attempt = door._create_attempt(
        request=_selection_request(), context=d.caller, req=req, link_policy=True, preferred="a2a", capture=False,
        capture_replay_only=False, door_dark=False, owner_of=owner_of, reap_handoff=reap_handoff,
        door_read_admitted=read != "unadmitted", selection=True)
    if read == "unadmitted":
        # Neither the selection's caller nor the gateway admitted it.
        monkeypatch.setattr(d.routes.door_live_proof, "from_gateway", AsyncMock(return_value=False))
        with pytest.raises(reap_svc.PurchaseRefused) as refused:
            await attempt
        assert refused.value.reason == "row_variant_unverified" and len(d.calls) == calls
        assert await _purchases() == d.shop.previous_purchases
    else:
        opened = await attempt
        assert opened.status_code == 202, opened.body
        pid = json.loads(opened.body)["purchase_id"]
        row = await database.fetch_one("SELECT our_price_minor FROM a2a_rail_purchases WHERE id=:id", {"id": pid})
        assert row["our_price_minor"] == 1525
        assert len(d.calls) == calls + 1, "the approve is proven by one live read"
        assert seen == ([DOMAIN, DOMAIN] if rider is not None else [])
    assert loader.await_count == 0


@pytest.fixture
async def item_page(request, known_item, monkeypatch, isolated_db):
    """The item page's own routes (routes/agent_product_selections.py, server to server) over the live path, for a
    selection of the indexed item (or of the page an indirect parameter names). The store sells two variants; our
    catalog names one (OTHER_VARIANT is unknown)."""
    from fastapi import FastAPI
    import db.agents as agents_db
    import routes.agent_product_selections as route
    from db import agent_product_selections as ledger
    from reap_merchant_item_ref_cases import URL as INDEXED_URL, VARIANT

    d = known_item
    item_url = getattr(request, "param", INDEXED_URL)
    key, agent_id = "k" * 40, str(d.caller.agent_id)
    monkeypatch.setenv(route.ENABLED_ENV, "1")
    monkeypatch.setenv(route.INTERNAL_KEY_ENV, key)
    d.agent = {"agent_id": agent_id, "agent_name": "Item page", "allowed_merchants": ["merch_elsewhere"],
               "is_active": True}

    async def get_agent(asked):
        return dict(d.agent) if asked == agent_id else None

    monkeypatch.setattr(agents_db, "get_agent", get_agent)
    now = route._now()
    kind, row = await ledger.open_or_get(
        agent_id=agent_id, agent_user_ref_hash="d" * 64, client_reference="chat-1",
        gateway_user_ref="usr_fixtureFixture01", merchant_domain=DOMAIN, product_url=item_url,
        suggested_variant_id=None, now=now, expires_at=now + 86_400)
    assert kind == "created"
    page = FastAPI()
    page.include_router(route.internal_router)

    async def ask(action, body):
        async with CLIENT(transport=httpx.ASGITransport(app=page), base_url="https://backend.example") as http:
            return await http.post(
                f"/agent/internal/commerce/product-selections/{row['selection_id']}/{action}", json=body,
                headers={"X-Internal-Key": key, "X-Agenpas-Agent-Id": agent_id})

    async def options(**body):
        res = await ask("eligibility", {"variant_ids": [VARIANT, OTHER_VARIANT], **body})
        return res.status_code, {k: v for k, v in res.json().items() if k != "selection_id"}

    async def quote(variant, **body):
        _market_response(d.shop, amount="15.25", variant=variant, handle=item_url.rsplit("/", 1)[1], url=item_url,
                         variants=[_store_variant(VARIANT), _store_variant(OTHER_VARIANT)])
        current = await ledger.read(selection_id=row["selection_id"], agent_id=agent_id)
        res = await ask("quote", {"version": current["version"], "variant_id": variant, **body})
        return res.status_code, res.json()

    d.options, d.quote, d.VARIANT = options, quote, VARIANT
    return d


async def _item_page_state():
    """Every table the option check could touch: the purchase lane's, the store verdicts and store budget, the ledger."""
    from db import agent_product_selections as ledger

    more = [sorted(str(sorted(dict(r).items())) for r in await base.fetch_all("SELECT * FROM " + table))
            for base, table in ((database, "agenpaz_store_verdicts"), (database, "crawl_egress_pacer"),
                                (ledger.database, "agent_product_selections"))]
    return await unchanged_state(), more


@pytest.mark.parametrize("catalog", ["names_one_variant", "names_no_variant", "holds_no_product"])
async def test_item_page_offers_every_option_the_quote_sells(client, item_page, monkeypatch, catalog):
    """On the live path the quote does not ask our catalog, so the option check must not either: an option our catalog
    does not name stays choosable (with the dial off the catalog refuses it), and the quote sells it at the store's
    price. The check reads no store and writes nothing."""
    import routes.agent_commerce_purchases as door
    import routes.agent_commerce_reap as reap_routes
    from reap_selection_prepare_cases import PRODUCT

    d = item_page
    d.agent["allowed_merchants"] = None
    if catalog == "names_no_variant":
        await database.execute("UPDATE catalog_skus SET source_variant_id='default' WHERE product_key=:p",
                               {"p": PRODUCT})
    elif catalog == "holds_no_product":
        await database.execute("UPDATE catalog_products SET canonical_url=NULL WHERE product_key=:p", {"p": PRODUCT})
        await database.execute("DELETE FROM external_product_seeds")

    async def store_ok(*args):
        return None

    # What the catalog says of the same page, the dial off: the options it would have greyed out.
    with monkeypatch.context() as off:
        off.delenv(live.KNOWN_ITEM)
        off.setattr(door, "_eligible_link_store", store_ok)
        status, said = await d.options()
        assert (status, said.get("eligible"), said.get("error")) == {
            "names_one_variant": (200, [d.VARIANT], None), "names_no_variant": (200, [], None),
            "holds_no_product": (409, None, "row_not_found")}[catalog]
    _stored_price_loader_forbidden(monkeypatch)
    monkeypatch.setattr(reap_routes, "_resolve_link_for_agent", None)  # calling it is an error (503)
    before = await _item_page_state()
    assert await d.options() == (200, {"eligible": [d.VARIANT, OTHER_VARIANT], "refused": {}})
    assert len(d.calls) == 0 and await _item_page_state() == before
    for variant in (d.VARIANT, OTHER_VARIANT):
        status, quoted = await d.quote(variant)
        assert status == 200, quoted
        assert (quoted["quote"]["variant_id"], quoted["quote"]["unit_minor"]) == (variant, 1525)


@pytest.mark.parametrize("said", ["found", "not_found", "sold_out", "stale", "another_product"])
@pytest.mark.parametrize("proof", ["on", "off"])
async def test_item_page_rules_out_only_what_the_stores_own_read_refuses(client, item_page, monkeypatch, said, proof):
    """A `door_read` the quote would refuse rules its option out by the same reason, with no store read; an option
    whose own read passes stays. With the door proof off neither route looks at it."""
    import services.a2a_door_live_proof as door_live

    d = item_page
    monkeypatch.setenv(door_live.A2A_DOOR_LIVE_PROOF_ENABLED_ENV, "1" if proof == "on" else "0")
    read = _rider(variant_id=OTHER_VARIANT, **{
        "found": {}, "not_found": {"outcome": "not_found"}, "sold_out": {"available": False},
        "stale": {"read_at": "2026-01-01T00:00:00Z"}, "another_product": {"product_handle": "lip-balm"}}[said])
    answer = await d.options(door_reads={d.VARIANT: _rider(), OTHER_VARIANT: read})
    status, quoted = await d.quote(OTHER_VARIANT, door_read=read)
    if proof == "off" or said == "found":
        assert answer == (200, {"eligible": [d.VARIANT, OTHER_VARIANT], "refused": {}}) and status == 200, quoted
        return
    assert answer == (200, {"eligible": [d.VARIANT], "refused": {OTHER_VARIANT: "row_variant_unverified"}})
    assert (status, quoted["error"]) == (409, "row_variant_unverified") and len(d.calls) == 0


@pytest.mark.parametrize("read", ["over", "at_the_limit", "none"])
async def test_item_page_an_option_over_the_price_limit(client, item_page, monkeypatch, caplog, read):
    """The store's own read names a price above what this rail may take: greyed out from the start. With no read the
    option check has no price, so the option stays and the quote refuses it by name, which is logged by its code."""
    import services.a2a_door_live_proof as door_live
    from services.payment_orchestration import router as rail_router

    d = item_page
    monkeypatch.setenv(door_live.A2A_DOOR_LIVE_PROOF_ENABLED_ENV, "1")
    monkeypatch.setenv(rail_router.A2A_RAIL_MAX_TOTAL_MINOR_ENV, "USD:" + ("1525" if read == "at_the_limit" else "1524"))
    reads = {} if read == "none" else {OTHER_VARIANT: _rider(variant_id=OTHER_VARIANT, price_minor=1525)}
    _, answer = await d.options(**({"door_reads": reads} if reads else {}))
    status, quoted = await d.quote(OTHER_VARIANT, **({"door_read": reads[OTHER_VARIANT]} if reads else {}))
    logged = [r.getMessage() for r in caplog.records if "quote refused" in r.getMessage()]
    if read == "at_the_limit":
        assert answer == {"eligible": [d.VARIANT, OTHER_VARIANT], "refused": {}} and status == 200 and logged == []
        return
    assert answer["refused"] == ({OTHER_VARIANT: "amount_over_limit"} if read == "over" else {})
    assert (status, quoted) == (409, {"error": "amount_over_limit"})
    assert logged == ["product_selections: quote refused reason=amount_over_limit check=None"]


@pytest.mark.parametrize("signal", ["block", "negative_verdict", "excluded", "exclusion_unreadable"])
async def test_item_page_a_store_the_quote_refuses_is_refused_here_too(client, item_page, signal):
    """The option check asks the quote's own admission: a store it refuses answers the quote's answer, with no read."""
    from db import agenpaz_store_verdicts as verdicts

    d = item_page
    refused = (404, {"error": "not_available"})
    if signal == "block":
        d.policy.agent_run_condition.agent_blocks.clear_answer.return_value = False
    elif signal == "negative_verdict":
        assert await verdicts.record_negative(DOMAIN, "US", "login_required", source="checkout")
    elif signal == "excluded":
        d.policy.sx._checkout_live_record.return_value = 12
    else:
        d.policy.sx._checkout_live_record.side_effect = RuntimeError("no answer")
        refused = (503, {"error": "seller_check_unavailable"})
    assert await d.options() == refused and await d.quote(d.VARIANT) == refused and len(d.calls) == 0


@pytest.mark.parametrize("why", ["dial_off", "agent_without_the_grant", "another_rail"])
async def test_item_page_off_the_live_path_the_catalog_still_decides(client, item_page, monkeypatch, why):
    """Where the quote prices from our catalog, the option check asks our catalog, exactly as before."""
    import routes.agent_commerce_purchases as door

    d = item_page
    d.agent["allowed_merchants"] = None

    async def store_ok(*args):
        return None

    monkeypatch.setattr(door, "_eligible_link_store", store_ok)
    if why == "dial_off":
        monkeypatch.delenv(live.KNOWN_ITEM)
    elif why == "agent_without_the_grant":
        monkeypatch.setenv(d.policy.AGENTS, "agent_another")
    else:
        monkeypatch.setattr(door, "_link_rail", lambda: "reap")
        monkeypatch.setattr(door, "_link_prepare_enabled", lambda agent_id: True)  # that rail's lane, open
    status, answer = await d.options()
    assert status == 200 and answer["eligible"] == [d.VARIANT] and list(answer["refused"]) == [OTHER_VARIANT], answer
    assert len(d.calls) == 0


async def test_known_item_in_canada_with_no_stored_cad_offer_is_priced_live_in_cad(client, known_item, monkeypatch):
    """THE CA ACCEPTANCE: an indexed product_key in CA whose catalog has no CAD offer (only the USD 13.99) -- the old
    loader refuses it row_unpriced -- is read live in CA and priced in CAD (the store's localized 20.75); the buyer's
    variant is the one read, the worker re-proves it in CA, and the stored row is only the pointer."""
    from reap_merchant_item_ref_cases import URL as INDEXED_URL, VARIANT
    from reap_selection_prepare_cases import PRODUCT

    d = known_item
    loader = _stored_price_loader_forbidden(monkeypatch)
    monkeypatch.setenv(live.a2a_markets.MARKETS_ENV, "US,CA")
    assert await database.fetch_val("SELECT COUNT(*) FROM catalog_offers WHERE currency='CAD'") == 0
    _market_response(d.shop, country="CA", currency="CAD", amount="20.75", variant=VARIANT, handle="lip-ink",
                     url=INDEXED_URL, variants=[])
    body = _gateway_create(expected_unit_price_minor=2075, expected_currency="CAD")
    body["buyer"] = dict(body["buyer"], shipping_address=dict(body["buyer"]["shipping_address"], country="CA",
                                                              region="ON", postalCode="M5V 2T6"))
    before = await unchanged_state()
    opened = await client.post(DOOR, headers=_gateway_headers(), json=body)
    assert opened.status_code == 202, opened.text
    pid = opened.json()["purchase_id"]
    row = dict(await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id=:id", {"id": pid}))
    assert (row["currency"], row["our_price_minor"]) == ("CAD", 2075)
    assert row["checkout_url"].startswith(f"https://{DOMAIN}/cart/{VARIANT}:1?") and "country=CA" in row["checkout_url"]
    sent = json.loads(d.calls[0].content)
    assert sent["variables"] == {"id": "gid://shopify/ProductVariant/" + VARIANT, "country": "CA"}
    assert (await _click_context(row["checkout_url"]))["catalog_product_key"] == PRODUCT
    after = await unchanged_state()
    for table in ("catalog_products", "catalog_skus", "catalog_offers", "external_product_seeds"):
        assert before[table] == after[table]
    n = len(d.calls)
    step = SimpleNamespace(row=row, id=pid, worker="worker")
    assert await worker._seller_cause(step) is None
    assert json.loads(d.calls[n].content)["variables"] == {"id": "gid://shopify/ProductVariant/" + VARIANT,
                                                          "country": "CA"}
    assert loader.await_count == 0
    # Shown a USD price for a CA buyer: refused, never converted or re-priced. The A2A rail does not take USD in
    # CA, and no other rail may price a known item instead (not_available_on_this_rail).
    opened_before = await _purchases()
    usd = await client.post(DOOR, headers=_gateway_headers(), json=dict(body, idempotency_key="ca-usd-shown",
                                                                         expected_currency="USD"))
    assert usd.status_code == 404 and error(usd) == "not_available_on_this_rail", usd.text
    assert await _purchases() == opened_before and len(d.calls) == n + 1


# ── the buyer picks the variant; the page pointer binds to the store; the header exemption is the known item's ─────

OTHER_VARIANT = "40000000000009"


def _store_variant(variant, *, available=True, amount="15.25"):
    return {"id": "gid://shopify/ProductVariant/" + variant, "title": "Size " + variant[-1],
            "availableForSale": available, "price": {"amount": amount, "currencyCode": "USD"},
            "selectedOptions": [{"name": "Size", "value": variant[-1]}]}


def _no_buyer_variant(**changes):
    return {**{k: v for k, v in _gateway_create().items() if k != "variant_id"}, **changes}


async def _add_known_sku(suffix, variant):
    from reap_selection_prepare_cases import EXT, PRODUCT, SELLER

    await database.execute(
        "INSERT INTO catalog_skus (sku_key,product_key,merchant_id,platform,source_product_id,source_variant_id,title,"
        "currency) VALUES (:sku,:pk,:seller,'external_seed',:ext,:variant,'Other','USD')",
        {"sku": PRODUCT + "::" + suffix, "pk": PRODUCT, "seller": SELLER, "ext": EXT + suffix[-3:], "variant": variant})


@pytest.mark.parametrize("store_sells", ["two_buyable", "one_buyable_other_sold_out", "none_listed"])
async def test_known_item_with_no_buyer_variant_the_store_must_sell_exactly_one(client, known_item, store_sells):
    """The buyer picks the variant (owner rule): a create naming none is bought only when the store's live answer
    lists exactly one buyable variant, the one read. Two buyable variants (our catalog holds one) refuse
    row_variant_ambiguous after that one read, with nothing written: the catalog never chooses for the buyer."""
    from reap_merchant_item_ref_cases import URL as INDEXED_URL, VARIANT

    d = known_item
    variants = {"two_buyable": [_store_variant(VARIANT), _store_variant(OTHER_VARIANT)],
                "one_buyable_other_sold_out": [_store_variant(VARIANT), _store_variant(OTHER_VARIANT, available=False)],
                "none_listed": []}[store_sells]
    _market_response(d.shop, amount="15.25", variant=VARIANT, handle="lip-ink", url=INDEXED_URL, variants=variants)
    before = await unchanged_state()
    res = await client.post(DOOR, headers=_gateway_headers(), json=_no_buyer_variant(idempotency_key="no-buyer-v"))
    assert len(d.calls) == 1
    if store_sells == "one_buyable_other_sold_out":
        assert res.status_code == 202, res.text
        row = await database.fetch_one("SELECT checkout_url FROM a2a_rail_purchases WHERE id=:id",
                                       {"id": res.json()["purchase_id"]})
        assert f"/cart/{VARIANT}:1?" in row["checkout_url"]
        return
    assert res.status_code == 409 and error(res) == "row_variant_ambiguous", res.text
    assert await _purchases() == d.shop.previous_purchases and await unchanged_state() == before


async def test_known_item_spellings_of_one_stored_variant_never_hide_a_second(client, known_item):
    """Three spellings of one stored variant (as a mirror writes them) and a second variant: every row is folded
    before any is judged, so the catalog names two variants and refuses, before any store read."""
    from reap_merchant_item_ref_cases import VARIANT
    from reap_selection_prepare_cases import EXT

    d = known_item
    await _add_known_sku("sku_sp_a", VARIANT)
    await _add_known_sku("sku_sp_b", "mirror:" + VARIANT)
    await _add_known_sku("sku_sp_c", EXT + ":" + OTHER_VARIANT)
    res = await client.post(DOOR, headers=_gateway_headers(), json=_no_buyer_variant(idempotency_key="spellings"))
    assert res.status_code == 409 and error(res) == "row_variant_ambiguous", res.text
    assert len(d.calls) == 0


async def test_known_item_more_stored_variants_than_it_reads_refuses(client, known_item, monkeypatch):
    """More stored rows than the cap refuses (never judged on the rows it happened to read)."""
    import routes.agent_commerce_purchases as door
    from reap_merchant_item_ref_cases import VARIANT

    d = known_item
    monkeypatch.setattr(door, "_KNOWN_ITEM_VARIANTS_CAP", 2)
    for n in range(3):
        # Three spellings of the one variant the catalog already holds: one folded variant, but the cap is reached.
        await _add_known_sku(f"sku_cap_{n}", f"mirror{n}:" + VARIANT)
    res = await client.post(DOOR, headers=_gateway_headers(), json=_no_buyer_variant(idempotency_key="cap"))
    assert res.status_code == 409 and error(res) == "row_variant_ambiguous", res.text
    assert len(d.calls) == 0


@pytest.mark.parametrize("page", ["other_host", "suffix_host", "www_twin", "http", "locale", "port_userinfo"])
async def test_known_item_the_page_pointer_binds_to_the_store(client, known_item, monkeypatch, page):
    """Only an https /products/<handle> page on the store's canonical host is a pointer: another host, a host that
    merely starts with the store's, the store's `www.` twin (the live read proves the canonical host's page only),
    http or a locale path refuse row_not_found before any read; a port or userinfo is dropped (the read goes to the
    store's own origin)."""
    from reap_selection_prepare_cases import PRODUCT

    d = known_item
    _stored_price_loader_forbidden(monkeypatch)
    url = {"other_host": "https://elsewhere.example/products/lip-ink",
           "suffix_host": f"https://{DOMAIN}.elsewhere.example/products/lip-ink",
           "www_twin": f"https://www.{DOMAIN}/products/lip-ink",
           "http": f"http://{DOMAIN}/products/lip-ink",
           "locale": f"https://{DOMAIN}/en-ca/products/lip-ink",
           "port_userinfo": f"https://u@{DOMAIN}:8443/products/lip-ink"}[page]
    await database.execute("UPDATE catalog_products SET canonical_url=NULL WHERE product_key=:p", {"p": PRODUCT})
    await database.execute("UPDATE external_product_seeds SET destination_url=:u", {"u": url})
    res = await client.post(DOOR, headers=_gateway_headers(), json=_gateway_create(idempotency_key="page-" + page))
    if page == "port_userinfo":
        assert res.status_code == 202 and str(d.calls[0].url).startswith(f"https://{DOMAIN}/"), res.text
    else:
        assert res.status_code == 409 and error(res) == "row_not_found" and not d.calls, res.text


async def test_known_item_the_policy_header_exemption_is_the_known_items_only(client, known_item):
    """Under the dial, a product link with the gateway's identity but no AgenPaz policy header is refused, preview
    and create, with no store read: only a create naming our catalog's product_key goes without it."""
    d = known_item
    _market_response(d.shop, amount="14.50")
    prepared = await client.post(LINK_PREPARE, headers=_gateway_headers(), json=dict(preview(), quantity=1))
    selection = {"merchant_domain": DOMAIN, "product_key": None, "variant_id": VID, "quantity": 1,
                 "unit_price_minor": 1450, "currency": "USD"}
    started = await client.post(DOOR, headers=_gateway_headers(), json=_live_create(selection, URL, "no-header"))
    assert prepared.status_code == 404 and started.status_code == 404, (prepared.text, started.text)
    assert len(d.calls) == 0 and await _purchases() == d.shop.previous_purchases


@pytest.mark.parametrize("signal", ["block", "negative_verdict"])
async def test_known_item_a_selection_entry_checks_the_store_before_any_read(known_item, signal):
    """A product selection's quote (the `selection` entry) asks the store's eligibility (its block, its verdict)
    before any store read: a store that is not eligible is refused with no read."""
    import routes.agent_commerce_purchases as door
    import routes.agent_commerce_reap as reap_routes
    import services.reap_agentic_purchase as reap_svc
    from db import agenpaz_store_verdicts as verdicts
    from reap_merchant_item_ref_cases import URL as INDEXED_URL, VARIANT

    d = known_item
    if signal == "block":
        d.policy.agent_run_condition.agent_blocks.clear_answer.return_value = False
    else:
        assert await verdicts.record_negative(DOMAIN, "US", "login_required", source="checkout")
    pick = reap_routes.PreparePurchaseSelectionRequest(
        item_source="cart_link", merchant_domain=DOMAIN, product_url=INDEXED_URL, variant_id=VARIANT, quantity=1,
        market_country="US")
    with pytest.raises(reap_svc.PurchaseRefused) as refused:
        await door._prepare_link_selection(d.caller, pick, request=_selection_request(), selection=True)
    assert refused.value.reason == "not_available_on_this_rail" and len(d.calls) == 0


@pytest.mark.parametrize("rail", ["reap", "shop_pay", "router_picks_reap"])
async def test_known_item_is_never_opened_by_another_rail(client, known_item, monkeypatch, rail):
    """A known item asking for another rail is refused (not_available_on_this_rail) with no store read: no other rail
    may price it from the catalog. The buyer's ask is refused before the router; `router_picks_reap` (the router
    itself choosing another rail, which today's routing never does for a known item) reaches the backstop guard
    after the router (`known_item and choice.rail != "a2a"`)."""
    import routes.agent_commerce_purchases as door

    d = known_item
    monkeypatch.setenv("REAP_RAIL_ENABLED", "1")
    handed = []
    if rail == "router_picks_reap":
        monkeypatch.setattr(door.rail_router, "choose_rail", lambda **kwargs: door.rail_router.RailChoice(
            rail="reap", basis="orchestrator_selected_rail", dropped={"a2a": "test"}))

        async def reap_route(*args, **kwargs):
            handed.append(args)
            raise AssertionError("a known item was handed to the Reap route")

        monkeypatch.setattr(door.reap_routes, "start_reap_purchase", reap_route)
    preference = {} if rail == "router_picks_reap" else {"payment_preference": {"rail": rail}}
    res = await client.post(DOOR, headers=_gateway_headers(),
                            json=_gateway_create(idempotency_key="rail-" + rail, **preference))
    assert res.status_code == 404 and error(res) == "not_available_on_this_rail", res.text
    assert handed == [], "never handed to the Reap route (which prices from our catalog)"
    assert len(d.calls) == 0 and await _purchases() == d.shop.previous_purchases


@pytest.mark.parametrize("other", ["free", "three_decimals", "other_currency", "odd_id", "availability_unstated"])
async def test_known_item_with_no_buyer_variant_every_variant_for_sale_counts(client, known_item, other):
    """The one-variant rule counts what the store sells, not the buyer's pick list: a second variant for sale that
    the list leaves out (priced 0.00, a malformed amount, another currency, an id of another shape) or whose
    availability is not stated false still makes two, so a create naming none refuses row_variant_ambiguous after
    the one read, with nothing written."""
    from reap_merchant_item_ref_cases import URL as INDEXED_URL, VARIANT

    d = known_item
    second = _store_variant(OTHER_VARIANT, amount={"free": "0.00", "three_decimals": "15.255"}.get(other, "15.25"))
    if other == "other_currency":
        second["price"]["currencyCode"] = "CAD"
    elif other == "odd_id":
        second["id"] = OTHER_VARIANT
    elif other == "availability_unstated":
        del second["availableForSale"]
    _market_response(d.shop, amount="15.25", variant=VARIANT, handle="lip-ink", url=INDEXED_URL,
                     variants=[_store_variant(VARIANT), second])
    before = await unchanged_state()
    res = await client.post(DOOR, headers=_gateway_headers(), json=_no_buyer_variant(idempotency_key="count-" + other))
    assert res.status_code == 409 and error(res) == "row_variant_ambiguous", res.text
    assert len(d.calls) == 1
    assert await _purchases() == d.shop.previous_purchases and await unchanged_state() == before


@pytest.mark.parametrize("listing", ["next_page", "full_page", "no_page_info"])
async def test_known_item_with_no_buyer_variant_the_store_list_must_be_whole(client, known_item, listing):
    """A list that may not be whole cannot show the store sells one variant: another page follows, the page is full
    (every other variant sold out), or the answer does not say: refused row_variant_ambiguous."""
    from reap_merchant_item_ref_cases import URL as INDEXED_URL, VARIANT

    d = known_item
    variants = [_store_variant(VARIANT)]
    if listing == "full_page":
        variants += [_store_variant(str(41000000000000 + n), available=False)
                     for n in range(live._VARIANTS_PAGE - 1)]
    _market_response(d.shop, amount="15.25", variant=VARIANT, handle="lip-ink", url=INDEXED_URL, variants=variants)
    listed = d.shop.response["data"]["node"]["product"]["variants"]
    if listing == "next_page":
        listed["pageInfo"] = {"hasNextPage": True}
    elif listing == "no_page_info":
        del listed["pageInfo"]
    res = await client.post(DOOR, headers=_gateway_headers(), json=_no_buyer_variant(idempotency_key="list-" + listing))
    assert res.status_code == 409 and error(res) == "row_variant_ambiguous", res.text
    assert await _purchases() == d.shop.previous_purchases


@pytest.mark.parametrize("rows", ["at_the_cap", "one_past_the_cap"])
async def test_known_item_the_stored_variants_read_judges_up_to_its_cap(client, known_item, monkeypatch, rows):
    """The boundary: exactly the cap of stored rows is judged (one folded variant, the store sells it: bought); one
    row more refuses before any store read."""
    import routes.agent_commerce_purchases as door
    from reap_merchant_item_ref_cases import URL as INDEXED_URL, VARIANT
    from reap_selection_prepare_cases import PRODUCT

    d = known_item
    await _add_known_sku("sku_cap_edge", "mirror:" + VARIANT)
    n = await database.fetch_val("SELECT COUNT(*) FROM catalog_skus WHERE product_key=:p AND suppression_reason IS NULL"
                                 " AND suppressed_at IS NULL", {"p": PRODUCT})
    monkeypatch.setattr(door, "_KNOWN_ITEM_VARIANTS_CAP", n if rows == "at_the_cap" else n - 1)
    _market_response(d.shop, amount="15.25", variant=VARIANT, handle="lip-ink", url=INDEXED_URL,
                     variants=[_store_variant(VARIANT)])
    res = await client.post(DOOR, headers=_gateway_headers(), json=_no_buyer_variant(idempotency_key="edge-" + rows))
    if rows == "at_the_cap":
        assert res.status_code == 202, res.text
    else:
        assert res.status_code == 409 and error(res) == "row_variant_ambiguous" and not d.calls, res.text


async def test_known_item_with_no_buyer_variant_the_catalogs_sold_out_variant_never_becomes_another(client,
                                                                                                    known_item):
    """The catalog's variant is sold out and the store sells one other: refused (the variant read is not for sale:
    row_variant_unverified), never the other and never the stored one."""
    from reap_merchant_item_ref_cases import URL as INDEXED_URL, VARIANT

    d = known_item
    _market_response(d.shop, amount="15.25", variant=VARIANT, handle="lip-ink", url=INDEXED_URL,
                     variants=[_store_variant(VARIANT, available=False), _store_variant(OTHER_VARIANT)])
    d.shop.response["data"]["node"]["availableForSale"] = False
    res = await client.post(DOOR, headers=_gateway_headers(), json=_no_buyer_variant(idempotency_key="sold-out"))
    assert res.status_code == 409 and error(res) == "row_variant_unverified", res.text
    assert await _purchases() == d.shop.previous_purchases


async def test_known_item_a_buyer_named_variant_is_bought_when_the_store_sells_several(client, known_item):
    """The one-variant rule is for a create naming none: the buyer's own pick is bought among several."""
    from reap_merchant_item_ref_cases import URL as INDEXED_URL, VARIANT

    d = known_item
    _market_response(d.shop, amount="15.25", variant=VARIANT, handle="lip-ink", url=INDEXED_URL,
                     variants=[_store_variant(VARIANT), _store_variant(OTHER_VARIANT)])
    res = await client.post(DOOR, headers=_gateway_headers(), json=_gateway_create(idempotency_key="named-of-two"))
    assert res.status_code == 202, res.text


async def test_known_item_a_replay_of_a_create_naming_no_variant_reads_nothing(client, known_item):
    """A key that opened a purchase replays it, with no store read, even if the store now sells a second variant."""
    from reap_merchant_item_ref_cases import URL as INDEXED_URL, VARIANT

    d = known_item
    _market_response(d.shop, amount="15.25", variant=VARIANT, handle="lip-ink", url=INDEXED_URL,
                     variants=[_store_variant(VARIANT)])
    first = await client.post(DOOR, headers=_gateway_headers(), json=_no_buyer_variant(idempotency_key="replay-nv"))
    assert first.status_code == 202, first.text
    n = len(d.calls)
    _market_response(d.shop, amount="15.25", variant=VARIANT, handle="lip-ink", url=INDEXED_URL,
                     variants=[_store_variant(VARIANT), _store_variant(OTHER_VARIANT)])
    again = await client.post(DOOR, headers=_gateway_headers(), json=_no_buyer_variant(idempotency_key="replay-nv"))
    assert again.status_code == 202 and again.json()["purchase_id"] == first.json()["purchase_id"], again.text
    assert len(d.calls) == n


@pytest.mark.parametrize("offers", ["one", "two"])
async def test_known_item_with_no_buyer_variant_a_page_read_is_never_taken(client, known_item, monkeypatch, offers):
    """No Storefront API at the store (404, no API-version header) with the structured-page dial on: a page lists
    what it chooses to, so it cannot show the store sells one variant. A create naming none is refused
    row_variant_ambiguous before the page is read, even when the page shows one offer."""
    from services.payment_orchestration import storefront_links as links
    from reap_merchant_item_ref_cases import VARIANT

    d = known_item
    monkeypatch.setenv("AGENPAZ_STRUCTURED_LINK_ENABLED", "1")
    d.shop.status = 404
    d.shop.headers.pop("X-Shopify-API-Version", None)

    def offer(sku):
        return {"@type": "Offer", "price": "15.25", "priceCurrency": "USD", "sku": sku,
                "availability": "https://schema.org/InStock",
                "checkoutPageURLTemplate": "https://" + DOMAIN + "/cart/{id}"}

    ld = {"@context": "https://schema.org", "@type": "Product", "name": "Lip Ink", "brand": {"name": "Brand A"},
          "sku": VARIANT, "offers": offer(VARIANT) if offers == "one" else [offer(VARIANT), offer(OTHER_VARIANT)]}
    reads = []

    async def read(host, target, mime):
        if mime == "application/json":
            raise links._NoStoreApi()
        reads.append((host, target))
        page = "https://" + host + target
        html = f'<link rel="canonical" href="{page}"><script type="application/ld+json">{json.dumps(ld)}</script>'
        return html.encode(), int(live.time.time())

    monkeypatch.setattr(links, "_read", read)
    res = await client.post(DOOR, headers=_gateway_headers(), json=_no_buyer_variant(idempotency_key="page-" + offers))
    assert res.status_code == 409 and error(res) == "row_variant_ambiguous", res.text
    assert reads == [] and await _purchases() == d.shop.previous_purchases


# Storefront shapes of the six 2026-12-17 preview refusals (hosts and handles renamed). The test
# store, catalog rows, responses and clock are local. No buyer details or live calls.
@pytest.mark.parametrize("host,handle,variant,minor,reason", [
    ("www.store-a.example", "lip-balm", "46731566088437", 1600, None),
    ("www.store-b.example", "liquid-blush", "43734829629575", 2500, None),
    ("us.store-c.example", "powder-keychain", "47685015470132", 3500, None),
    ("store-d.example", "bundle", "14625453867075", 5000, None),
    ("www.store-e.example", "face-set", "67590155173943", 7500, "row_variant_unverified"),
    ("store-f.example", "quilted-quarter-zip-1", "54559724568649", 4000,
     "seller_identity_unverified"),
])
async def test_dynamic_sampled_product_pages(client, dynamic_shop, monkeypatch, caplog,
                                             host, handle, variant, minor, reason):
    d = dynamic_shop
    url = f"https://{host}/products/{handle}"
    primary = "checkout.store-f.example" if host == "store-f.example" else host

    async def resolve(name):
        assert name == host
        return ["93.184.215.14"]

    monkeypatch.setattr(live.pinned_fetch, "_resolve", resolve)
    data = d.shop.response["data"]
    data["shop"]["primaryDomain"]["host"] = primary
    node = data["node"]
    node["id"] = "gid://shopify/ProductVariant/" + variant
    node["price"]["amount"] = f"{minor / 100:.2f}"
    node["currentlyNotInStock"] = host == "www.store-e.example"
    node["product"].update(handle=handle, onlineStoreUrl=f"https://{primary}/products/{handle}")
    payload = dict(preview(), merchant_domain=host.removeprefix("www."), product_url=url,
                   variant_id=variant, quantity=1)
    # A similarly named seed is a different product. It must not divert the request
    # to an indexed lookup, either before or after the store returns its product ID.
    await add_seed("sample-neighbour", domain=payload["merchant_domain"], url=url + "-sale")
    before = await unchanged_state()
    res = await client.post(LINK_PREPARE, headers=d.headers, json=payload)
    assert len(d.calls) == 1, res.text
    if reason:
        assert res.status_code == 409 and error(res) == reason, res.text
        assert f"dynamic preview refused source=live reason={reason}" in caplog.text
    else:
        assert res.status_code == 200, res.text
        selected = res.json()["selection"]
        assert (selected["merchant_domain"], selected["variant_id"], selected["unit_price_minor"]) == (
            host, variant, minor)
    assert await unchanged_state() == before


@pytest.mark.parametrize("target", ["seed", "destination", "product"])
async def test_dynamic_known_checks_page_boundaries_and_keeps_id_matches(client, dynamic_shop, target):
    url = f"https://www.{DOMAIN}/en/collections/sale/products/bundle"
    await add_seed("sample-boundary", domain=DOMAIN, url="https://elsewhere.example/different")
    statement = {
        "seed": "UPDATE external_product_seeds SET canonical_url=:url WHERE id='sample-boundary'",
        "destination": "UPDATE external_product_seeds SET destination_url=:url WHERE id='sample-boundary'",
        "product": "UPDATE catalog_products SET canonical_url=:url WHERE source_domain=:domain",
    }[target]
    for suffix, expected in [("-sale", False), ("s", False), ("", True), ("/", True),
                             ("?variant=1", True), ("#detail", True), ("/extra", True)]:
        values = {"url": (url + suffix).upper()}
        if target == "product":
            values["domain"] = DOMAIN
        await database.execute(statement, values)
        assert await live._known(live.PublicHost(DOMAIN, True), "bundle", VID) is expected
    await database.execute("UPDATE external_product_seeds SET attached_variant_id=:v WHERE id='sample-boundary'",
                           {"v": VID})
    assert await live._known(live.PublicHost(DOMAIN, True), "different-handle", VID)
    await database.execute("UPDATE catalog_products SET source_product_id='9001' WHERE source_domain=:d",
                           {"d": DOMAIN})
    assert await live._known(live.PublicHost(DOMAIN, True), "unrelated", "9999", "9001")


async def test_dynamic_exact_seed_still_requires_catalog_proof_until_live_rollout(
    client, dynamic_shop, monkeypatch, caplog,
):
    d = dynamic_shop
    await add_seed("exact-seed", url=URL)
    payload = dict(preview(), quantity=1)
    refused = await client.post(LINK_PREPARE, headers=d.headers, json=payload)
    assert refused.status_code == 409 and error(refused) == "row_not_found"
    assert not d.calls
    assert "dynamic preview refused source=catalog reason=row_not_found" in caplog.text

    monkeypatch.setenv(live.ANY_ITEM, "1")
    _market_response(d.shop)
    verified = await client.post(LINK_PREPARE, headers=d.headers, json=payload)
    assert verified.status_code == 200, verified.text
    assert verified.json()["selection"]["unit_price_minor"] == 1450
    assert verified.json()["selection"]["variants"][0]["variant_id"] == VID
    assert len(d.calls) == 1


async def test_url_only_preview_then_buyer_selection(client, dynamic_shop, monkeypatch):
    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    _market_response(d.shop)
    data = d.shop.response["data"]
    data["product"] = data["node"]["product"]
    data["product"]["variants"]["nodes"][1]["availableForSale"] = True
    req = dict(preview(), quantity=1)
    req.pop("variant_id")
    before = await unchanged_state()
    res = await client.post(LINK_PREPARE, headers=d.headers, json=req)
    assert res.status_code == 200, res.text
    assert set(res.json()) == {"execution_rail", "options"}
    assert [v["variant_id"] for v in res.json()["options"]["variants"]] == [VID, VID_B]
    assert json.loads(d.calls[0].content)["variables"] == {"handle": "new-shade", "country": "US"}
    assert await unchanged_state() == before
    _market_response(d.shop, variant=VID_B, amount="16.00")
    res = await client.post(LINK_PREPARE, headers=d.headers, json=dict(req, variant_id=VID_B))
    assert res.status_code == 200, res.text
    assert res.json()["selection"]["variant_id"] == VID_B
    chosen = res.json()["selection"]
    opened = await client.post(DOOR, headers=d.headers, json=_live_create(chosen, URL, "url-only-pick"))
    assert opened.status_code == 202, opened.text
    assert json.loads(d.calls[-1].content)["variables"]["id"] == "gid://shopify/ProductVariant/" + VID_B


@pytest.mark.parametrize("problem", ["sold_out", "backorder", "sold_out_over_cap", "amount_cap", "wrong_currency"])
async def test_url_only_discovery_requires_buyable_market_options(client, dynamic_shop, monkeypatch, problem):
    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    req = dict(preview(), quantity=1)
    req.pop("variant_id")
    if problem == "wrong_currency":
        from services.payment_orchestration import storefront_links
        from types import SimpleNamespace

        async def wrong(*args, **kwargs):
            return SimpleNamespace(currency="CAD", platform="structured", unit_minor=1450)

        monkeypatch.setenv("AGENPAZ_STRUCTURED_LINK_ENABLED", "1")
        monkeypatch.setattr(storefront_links, "select", wrong)
        req["product_url"] = "https://" + DOMAIN + "/item/new-shade"
    else:
        _market_response(d.shop)
        data = d.shop.response["data"]
        data["product"] = data["node"]["product"]
        for node in data["product"]["variants"]["nodes"]:
            node["availableForSale"] = "sold_out" not in problem
            node["currentlyNotInStock"] = problem == "backorder"
        if problem.endswith("cap"):
            monkeypatch.setenv("A2A_RAIL_MAX_TOTAL_MINOR", "1")
    before = await unchanged_state()
    res = await client.post(LINK_PREPARE, headers=d.headers, json=req)
    if problem in ("sold_out", "backorder"):
        # The agent can say why and look for other sellers, as when it names a sold-out option itself.
        assert res.status_code == 409 and res.json()["detail"]["verification_reason"] == "out_of_stock", res.text
        assert "options" not in res.text
    else:
        assert res.status_code == 404, res.text
    assert await unchanged_state() == before


@pytest.mark.parametrize("native", ["absent", "shopify", "versioned_404", "denied", "unavailable"])
async def test_shared_products_slug_requires_definitive_absence(client, dynamic_shop, monkeypatch, native):
    from services.payment_orchestration import storefront_links as links

    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv("AGENPAZ_STRUCTURED_LINK_ENABLED", "1")
    monkeypatch.delenv("A2A_WOO_MERCHANTS", raising=False)
    monkeypatch.delenv("AGENPAZ_BROWSER_CART_MODE", raising=False)
    _market_response(d.shop)
    d.shop.response["data"]["product"] = d.shop.response["data"]["node"]["product"]
    d.shop.status = {"absent": 404, "versioned_404": 404, "denied": 403, "unavailable": 503, "shopify": 200}[native]
    if native not in ("versioned_404", "shopify"):
        d.shop.headers.pop("X-Shopify-API-Version", None)
    reads = []
    sku = "000135"
    offer = {"@type": "Offer", "price": "14.50", "priceCurrency": "USD", "availability": "InStock",
             "checkoutPageURLTemplate": "https://" + DOMAIN + "/checkout?sku={id}&quantity=1"}
    product = {"@context": "https://schema.org", "@type": "Product", "name": "New Shade",
               "brand": "Brand A", "sku": sku, "offers": offer}

    async def read(host, target, mime):
        reads.append((host, target, mime))
        assert (host, target, mime) == (DOMAIN, "/products/new-shade", "text/html")
        doc = f'<link rel="canonical" href="{URL}"><script type="application/ld+json">{json.dumps(product)}</script>'
        return doc.encode(), int(live.time.time())

    monkeypatch.setattr(links, "_read", read)
    payload = dict(preview(), quantity=1)
    payload.pop("variant_id")
    before = await unchanged_state()
    options = await client.post(LINK_PREPARE, headers=d.headers, json=payload)
    assert await unchanged_state() == before
    if native == "absent":
        assert options.status_code == 200, options.text
        page = options.json()["options"]
        assert page["storefront_page"] is True and page["variants"][0]["variant_id"] == sku
        assert len(reads) == 1
    elif native == "shopify":
        assert options.status_code == 200 and "storefront_page" not in options.json()["options"], options.text
    else:
        assert options.status_code != 200
    await forget_first_sights()
    exact = await client.post(LINK_PREPARE, headers=d.headers, json=dict(payload, variant_id=sku))
    assert await unchanged_state() == before
    if native != "absent":
        assert exact.status_code != 200 and not reads, exact.text
        return
    assert exact.status_code == 200, exact.text
    selected = exact.json()["selection"]
    assert selected["variant_id"] == sku and selected["unit_price_minor"] == 1450
    assert len(reads) == 2
    start_body = _live_create(selected, URL, "same-slug-other-platform")
    created = await client.post(DOOR, headers=d.headers, json=start_body)
    assert created.status_code == 202, created.text
    assert len(reads) == 3
    replay = await client.post(DOOR, headers=d.headers, json=start_body)
    assert replay.status_code in (200, 202) and len(reads) == 3


async def test_dynamic_key_only_refuses_without_a_variant_read(client, dynamic_shop, monkeypatch):
    monkeypatch.setenv(live.ANY_ITEM, "1")
    d = dynamic_shop
    req = SimpleNamespace(product_url=URL, variant_key="sku", variant_id=None, quantity=1)
    with pytest.raises(live.PurchaseRefused, match="row_variant_unverified"):
        await d.routes._unseen_link(req, d.caller, DOMAIN, DOMAIN, "US", dynamic=True)
    assert not d.calls
    assert await live.select_unseen(store=live.PublicHost(DOMAIN, True), url=URL, variant=None,
                                    quantity=1, require_seller=lambda _: None, market="US") is None


async def test_a_cart_check_is_beside_the_exact_preview_only_and_only_for_a_gateway_that_reads_it(
        client, dynamic_shop, monkeypatch):
    from services.payment_orchestration import cart_check, promotion_preview as promo, shopify_cart, storefront_links

    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv("AGENPAZ_PRODUCT_READ_ENABLED", "1")
    monkeypatch.setenv(promo.FLAG, "1")
    monkeypatch.delenv(cart_check.FLAG, raising=False)
    _market_response(d.shop)
    data = d.shop.response["data"]
    data["product"] = data["node"]["product"]
    asked = []

    async def page(host, path, mime):
        return b"<p>Buy 4, Get 10% Off</p>", 1

    async def cart(selection, market, agent_id, seconds):
        assert agent_id == d.caller.agent_id
        asked.append((selection.variant_id, selection.quantity, selection.unit_minor, market))
        if len(asked) > 1:
            raise ValueError("cart_unverified")
        return shopify_cart.Cart("https://store.example.org/cart/c/secret", 1450, 0, 1450, False)

    monkeypatch.setattr(storefront_links, "_read", page)
    monkeypatch.setattr(cart_check, "_cart", cart)
    exact = dict(preview(), variant_id=VID, quantity=1)
    reads = {**d.headers, cart_check.HEADER: cart_check.VERSION}

    async def send(body, headers=reads):
        return await client.post(LINK_PREPARE, headers=headers, json=body)

    before = await unchanged_state()
    plain = (await send(exact)).json()  # dial off: the header changes nothing
    assert plain["promotion"]["checkout_verified"] is False and "cart_check" not in plain
    monkeypatch.setenv(cart_check.FLAG, "1")
    assert (await send(exact, d.headers)).json() == plain and not asked  # a gateway that would refuse the field
    checked = await send(exact)
    body = checked.json()
    result = body.pop("cart_check")
    assert body == plain and checked.headers["cache-control"] == "no-store" and "secret" not in checked.text
    assert result.pop("checked_at") and result == {
        "status": "checked", "source": "shopify_cart", "variant_id": VID, "quantity": 1, "currency": "USD",
        "items_minor": 1450, "discount_minor": 0, "subtotal_minor": 1450}
    assert asked == [(VID, 1, 1450, "US")]
    # An unreadable cart leaves the same preview, and says it is unknown.
    assert (await send(exact)).json() == {**plain, "cart_check": {"status": "not_checked"}}
    # Neither a list of options nor a product read opens a cart.
    assert "cart_check" not in (await send({k: v for k, v in exact.items() if k != "variant_id"})).json()
    assert "cart_check" not in (await send({**exact, "purpose": "product_read"})).json()
    assert len(asked) == 2 and await unchanged_state() == before


async def test_the_cart_is_read_after_the_page_offers_on_the_real_budget_and_costs_no_preview(
        client, dynamic_shop, monkeypatch):
    """Only the two transports and the budget's clock are fake. The store refuses its page while it is asked for a cart
    (production, 2026-12-24: 5 of 5 previews lost their offers), so reading both at once loses the promotion here too."""
    from services.payment_orchestration import cart_check, promotion_preview as promo, store_fetch_budget, storefront_links

    # Nothing refills while the test runs, however slow the machine is.
    monkeypatch.setattr(store_fetch_budget, "_NOW_PG", "CAST(1800000000 AS DOUBLE PRECISION)")
    monkeypatch.setattr(store_fetch_budget, "_NOW_SQLITE", "1800000000.0")

    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv(promo.FLAG, "1")
    _market_response(d.shop)
    data = d.shop.response["data"]
    data["product"] = data["node"]["product"]
    asked, open_now = [], set()

    async def store(name):
        asked.append(name)
        open_now.add(name)
        try:
            for _ in range(4):
                await asyncio.sleep(0.005)
                if name == "page" and "cart" in open_now:
                    raise ValueError("store_response_invalid")
        finally:
            open_now.discard(name)

    async def page(host, path, mime, answered, *args, **kwargs):
        answered()
        await store("page")
        return b"<p>Buy 4, Get 10% Off</p>", 1

    async def cart(session, path, *, graphql):
        assert not open_now, "the cart was asked for while the page was still being read"
        await store("cart")
        line = graphql["variables"]["input"]["lines"][0]
        paid = {"amount": "13.05", "currencyCode": "USD"}
        full = {"amount": "14.50", "currencyCode": "USD"}
        return None, json.dumps({"data": {"cartCreate": {"userErrors": [], "warnings": [], "cart": {
            "checkoutUrl": "https://store.example.org/cart/c/secret", "totalQuantity": 1,
            "buyerIdentity": {"countryCode": "US"}, "attribute": None, "discountAllocations": [],
            "cost": {"subtotalAmount": paid, "totalAmount": paid},
            "lines": {"nodes": [{"quantity": line["quantity"], "merchandise": {"id": line["merchandiseId"]},
                                 "cost": {"amountPerQuantity": full, "subtotalAmount": full, "totalAmount": paid},
                                 "discountAllocations": [{
                                     "__typename": "CartAutomaticDiscountAllocation", "targetType": "LINE_ITEM",
                                     "discountedAmount": {"amount": "1.45", "currencyCode": "USD"}}]}]}}}}}).encode()

    async def addresses(host):
        return ["93.184.215.14"]

    monkeypatch.setattr(storefront_links, "_get", page)
    monkeypatch.setattr(cart_check.guest_cart._Session, "read", cart)
    monkeypatch.setattr(cart_check.pinned_fetch, "resolve_public_addresses", addresses)
    exact = dict(preview(), variant_id=VID, quantity=1)
    headers = {**d.headers, cart_check.HEADER: cart_check.VERSION}
    answers = {}
    for flag in ("0", "1"):
        monkeypatch.setenv(cart_check.FLAG, flag)
        await database.execute("DELETE FROM crawl_egress_pacer WHERE bucket LIKE 'store_check:%'")
        asked.clear()
        got = [await client.post(LINK_PREPARE, headers=headers, json=exact) for _ in range(8)]
        answers[flag] = [r.status_code for r in got]
        first = got[0].json()
        assert "promotion" in first, first
        if flag == "1":
            assert asked[:2] == ["page", "cart"]
            assert (first["cart_check"]["status"], first["cart_check"]["discount_minor"]) == ("checked", 145)
            assert first["selection"]["unit_price_minor"] == 1450
            assert got[3].json()["cart_check"]["status"] == "not_checked"
    assert answers["1"] == answers["0"] and set(answers["0"]) == {200, 429}
    # The ordinary way in: the options are listed first, then the picked one is previewed at once.
    await database.execute("DELETE FROM crawl_egress_pacer WHERE bucket LIKE 'store_check:%'")
    listed = await client.post(LINK_PREPARE, headers=headers, json={k: v for k, v in exact.items() if k != "variant_id"})
    assert listed.status_code == 200 and "options" in listed.json(), listed.text
    picked = (await client.post(LINK_PREPARE, headers=headers, json=exact)).json()
    assert "promotion" in picked and picked["cart_check"]["status"] == "checked", picked


async def test_a_refused_page_costs_the_offers_only_and_the_cart_is_still_checked(
        client, dynamic_shop, monkeypatch, caplog):
    from services.payment_orchestration import cart_check, promotion_preview as promo, shopify_cart, storefront_links

    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv(promo.FLAG, "1")
    monkeypatch.setenv(cart_check.FLAG, "1")
    _market_response(d.shop)
    data = d.shop.response["data"]
    data["product"] = data["node"]["product"]

    async def refused(host, path, mime):
        raise live.unverified("store_response_invalid")

    async def cart(selection, market, agent_id, seconds):
        return shopify_cart.Cart("https://store.example.org/cart/c/secret", 1450, 0, 1450, False)

    monkeypatch.setattr(storefront_links, "_read", refused)
    monkeypatch.setattr(cart_check, "_cart", cart)
    got = await client.post(LINK_PREPARE, headers={**d.headers, cart_check.HEADER: cart_check.VERSION},
                            json=dict(preview(), variant_id=VID, quantity=1))
    assert got.status_code == 200, got.text
    assert "promotion" not in got.json() and got.json()["cart_check"]["status"] == "checked"
    said = [r.getMessage() for r in caplog.records if r.levelname == "WARNING" and "promotion source=" in r.getMessage()]
    assert len(said) == 1 and "source=probe outcome=unavailable" in said[0] and DOMAIN not in said[0]


async def test_conditional_promotions_follow_authorized_read_and_exact_prepare_only(client, dynamic_shop, monkeypatch):
    from services.payment_orchestration import promotion_preview as promo, store_fetch_budget, storefront_links

    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv("AGENPAZ_PRODUCT_READ_ENABLED", "1")
    monkeypatch.delenv(promo.FLAG, raising=False)
    _market_response(d.shop)
    data = d.shop.response["data"]
    data["product"] = data["node"]["product"]
    reads = []

    async def page(host, path, mime):
        scope = store_fetch_budget.scope.get()
        reads.append((host, path, mime, scope.agent_id, scope.diagnostic))
        return (b"<p>Free Shipping On $59+</p><p>Buy 4, Get 10% Off</p><p>Buy 6, Get 15% Off</p>", 1)

    monkeypatch.setattr(storefront_links, "_read", page)
    before = await unchanged_state()

    async def send(body):
        return await client.post(LINK_PREPARE, headers=d.headers, json=body)

    exact = dict(preview(), variant_id=VID, quantity=1)
    previous = await send(exact)
    assert previous.status_code == 200 and "promotion" not in previous.json()
    monkeypatch.setenv(promo.FLAG, "1")
    options = await send({k: v for k, v in exact.items() if k != "variant_id"})
    assert "options" in options.json() and "promotion" not in options.json()
    assert (await send({**exact, "promotion": {"checkout_verified": True}})).status_code == 400
    assert not reads
    expected = json.loads((Path(__file__).parents[1] / "contracts/agenpaz-promotion-v1.json").read_text())
    prepared = (await send(exact)).json()
    assert prepared == {**previous.json(), "promotion": expected}
    product = await send({**exact, "purpose": "product_read"})
    assert product.json()["promotion"] == expected and "selection" not in product.json()
    assert product.headers["cache-control"] == "no-store"
    assert reads == [(DOMAIN, "/products/new-shade", "text/html", d.caller.agent_id, True)] * 2
    # A secondary probe cannot revoke already verified product evidence. The
    # primary request still traverses all the normal access and seller gates.
    async def optional_unavailable(*_):
        assert store_fetch_budget.scope.get().diagnostic
        raise store_fetch_budget.StoreCheckRateLimited(5, "budget_unreadable")

    monkeypatch.setattr(storefront_links, "_read", optional_unavailable)
    assert (await send(exact)).json() == previous.json()
    without_hint = (await send({**exact, "purpose": "product_read"})).json()
    assert without_hint == {"product_read": product.json()["product_read"]}
    assert await unchanged_state() == before
    monkeypatch.setenv(d.policy.AGENTS, "agent_other")
    assert (await send({**exact, "purpose": "product_read"})).status_code == 404
    assert len(reads) == 2


# ── the picture of the variant sold (live.PRODUCT_IMAGE): decoration, kept on the purchase's click row ─────────────

HERO = "https://cdn.shopify.com/s/files/1/hero_640x640.webp?v=1"
SHADE = "https://cdn.shopify.com/s/files/1/blue_640x640.webp?v=2"


def _pictures(shop, own, main, *, title=None, one_variant=False):
    node = shop.response["data"]["node"]
    node["image"], node["product"]["featuredImage"] = own, main
    if title is not None:
        node["title"] = title
    if one_variant:
        node["product"]["variants"]["nodes"] = node["product"]["variants"]["nodes"][:1]


async def _picture_of(pid):
    from services.payment_orchestration.purchase_product_image import product_image_for_owner

    row = dict(await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id=:id", {"id": pid}))
    found = await product_image_for_owner("a2a", pid, row["agent_id"], row["agent_user_ref_hash"])
    # Another owner's or agent's read names nothing.
    assert await product_image_for_owner("a2a", pid, row["agent_id"], "someone-else") is None
    assert await product_image_for_owner("a2a", pid, "agent_other", row["agent_user_ref_hash"]) is None
    return found


async def _kept_context(pid):
    raw = await database.fetch_val(
        "SELECT c.context FROM a2a_shopify_link_evidence e JOIN surface_click_events c ON c.click_id = e.click_id "
        "WHERE e.purchase_id = :id", {"id": pid})
    return json.loads(raw) if isinstance(raw, str) else raw


async def _buy_live(client, d, key):
    prepared = await client.post(LINK_PREPARE, headers=d.headers, json=url_body(URL, variant_id=VID, quantity=1))
    assert prepared.status_code == 200, prepared.text
    selection = prepared.json()["selection"]
    assert "image" not in prepared.text
    opened = await client.post(DOOR, headers=d.headers, json=_live_create(selection, URL, key))
    assert opened.status_code == 202, opened.text
    return opened.json()["purchase_id"]


@pytest.mark.parametrize("own, main, title, one_variant, expected", [
    ({"url": SHADE}, {"url": HERO}, None, False, SHADE),              # the shade's own picture
    ({"url": HERO}, {"url": HERO}, None, False, None),                # the store's fallback: could be another shade
    ({"url": HERO}, {"url": HERO}, "Default Title", True, HERO),      # a one-variant product's only picture
    ({"url": HERO}, {"url": HERO}, "Blue", True, HERO),               # the only shade the store sells
    (None, None, None, False, None),                                  # a store with no pictures
    ("not a picture", ["x"], None, False, None),                      # a malformed answer still sells the item
    ({"url": "http://10.0.0.1/x.png"}, {"url": HERO}, None, False, None),
])
async def test_a_live_purchase_shows_the_picture_of_the_variant_sold(
        client, dynamic_shop, monkeypatch, own, main, title, one_variant, expected):
    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv(live.PRODUCT_IMAGE, "1")
    _market_response(d.shop)
    _pictures(d.shop, own, main, title=title, one_variant=one_variant)
    pid = await _buy_live(client, d, "live-picture")
    assert await _picture_of(pid) == expected
    assert (await _kept_context(pid)).get("product_image_url") == expected
    assert all(json.loads(c.content)["query"].count(live._PICTURE) == 2 for c in d.calls)
    # Only an answer that could be the store's fallback is worth the extra read, and only the purchase makes it.
    assert len(d.shop.picture_calls) == int(own == main == {"url": HERO} and not one_variant)
    if expected:
        # A click row that says it sold something else is not this purchase's picture.
        await database.execute("UPDATE a2a_shopify_link_evidence SET product_key = 'shopify_live:v1:sf.1:2'")
        assert await _picture_of(pid) is None


async def test_the_picture_switch_off_changes_no_read_and_keeps_nothing(client, dynamic_shop, monkeypatch):
    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.delenv(live.PRODUCT_IMAGE, raising=False)
    _market_response(d.shop)
    _pictures(d.shop, {"url": SHADE}, {"url": HERO})  # even if a store volunteered them
    pid = await _buy_live(client, d, "live-no-picture")
    assert {json.loads(c.content)["query"] for c in d.calls} == {live._MARKET_QUERY}
    assert "product_image_url" not in await _kept_context(pid)
    assert await _picture_of(pid) is None


def test_every_variant_query_can_ask_for_the_pictures():
    from services.payment_orchestration import purchase_product_image

    for query in (live._QUERY, live._PUBLIC_QUERY, live._MARKET_QUERY):
        asked = live._with_pictures(query)
        assert asked.count("image " + live._PICTURE) == 1 and asked.count("featuredImage " + live._PICTURE) == 1
        assert asked.count("{") == asked.count("}")
    assert purchase_product_image._LIVE_PREFIXES == (live.PREFIX, live.OTHER_PREFIX)


@pytest.mark.parametrize("listed", [
    None, {}, {"nodes": [{}]}, {"nodes": [{}], "pageInfo": {"hasNextPage": True}},
    {"nodes": [{}, {}], "pageInfo": {"hasNextPage": False}},
])
def test_the_main_picture_needs_a_list_read_whole_with_one_variant(listed):
    node = {"title": "Default Title", "image": {"url": HERO}}
    assert live._picture(node, {"featuredImage": {"url": HERO}, "variants": listed}) is None


_IMAGE_ERROR = {"message": "Internal error", "path": ["node", "image", "url"]}
_MAIN_ERROR = {"message": "Internal error", "path": ["node", "product", "featuredImage"]}
_PRICE_ERROR = {"message": "Internal error", "path": ["node", "price"]}


@pytest.mark.parametrize("errors, switch, sells", [
    ([_IMAGE_ERROR], "1", True),
    ([_IMAGE_ERROR, _MAIN_ERROR], "1", True),
    ([_IMAGE_ERROR, _PRICE_ERROR], "1", False),                                  # another field failed too
    ([{"message": "Throttled"}], "1", False),                                    # no path
    ([{"message": "x", "path": ["node", "product", "variants", "image"]}], "1", False),  # not a picture we asked for
    ([{"message": "x", "path": "node.image"}], "1", False),
    ([], "1", False),                                                            # an empty list is refused as before
    ({"message": "x"}, "1", False),
    ([_IMAGE_ERROR], None, False),                                               # off: refused as before
])
async def test_an_error_about_the_picture_alone_never_refuses_the_purchase(
        client, dynamic_shop, monkeypatch, errors, switch, sells):
    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.delenv(live.PRODUCT_IMAGE, raising=False)
    if switch:
        monkeypatch.setenv(live.PRODUCT_IMAGE, switch)
    _market_response(d.shop)
    _pictures(d.shop, None, None)
    d.shop.response["errors"] = errors
    if sells:
        pid = await _buy_live(client, d, "live-picture-error")
        assert await _picture_of(pid) is None
        assert "product_image_url" not in await _kept_context(pid)
        return
    refused = await client.post(LINK_PREPARE, headers=d.headers, json=url_body(URL, variant_id=VID, quantity=1))
    assert refused.status_code == 409, refused.text
    assert await database.fetch_val("SELECT COUNT(*) FROM a2a_shopify_link_evidence") == 0


async def test_a_picture_error_with_no_data_is_refused(client, dynamic_shop, monkeypatch):
    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv(live.PRODUCT_IMAGE, "1")
    _market_response(d.shop)
    d.shop.response = {"data": None, "errors": [_IMAGE_ERROR]}
    refused = await client.post(LINK_PREPARE, headers=d.headers, json=url_body(URL, variant_id=VID, quantity=1))
    assert refused.status_code == 409, refused.text


def _answers(own, sibling, *, option="Shade", values=("Blue", "Red"), **changes):
    """What the store answers when asked which picture each variant shows (by id): `own` for the one bought."""
    gid = "gid://shopify/ProductImage/"
    return {"id": "gid://shopify/Product/9001", "handle": "new-shade", "featuredImage": {"id": gid + "main"},
            "variants": {"pageInfo": {"hasNextPage": False}, "nodes": [
                {"id": "gid://shopify/ProductVariant/" + vid, "image": {"id": gid + image},
                 "selectedOptions": [{"name": option, "value": value}]}
                for vid, image, value in zip((VID, VID_B), (own, sibling), values)]}, **changes}


@pytest.mark.parametrize("answer, expected", [
    (_answers("main", "red"), HERO),                               # only this shade answers the main picture
    (_answers("main", "main"), None),                              # so does another shade: maybe neither's
    (_answers("main", "main", option="Size", values=("30 ml", "50 ml")), HERO),  # only the size differs
    (_answers("main", "red", id="gid://shopify/Product/9002"), None),            # another product answered
    (None, None),                                                  # throttled
    (httpx.ReadTimeout("slow"), None),
    ({"id": "gid://shopify/Product/9001"}, None),
], ids=["own", "shared", "size", "other-product", "throttled", "timeout", "malformed"])
async def test_the_main_picture_is_shown_only_when_it_shows_the_variant_sold(
        client, dynamic_shop, monkeypatch, answer, expected):
    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv(live.PRODUCT_IMAGE, "1")
    _market_response(d.shop)
    _pictures(d.shop, {"url": HERO}, {"url": HERO})
    d.shop.pictures = answer
    pid = await _buy_live(client, d, "live-main-picture")  # sold whatever the picture read says
    assert await _picture_of(pid) == expected
    read, = d.shop.picture_calls  # the preview made none
    assert json.loads(read.content) == {"query": live._PICTURES_QUERY, "variables": {"handle": "new-shade", "country": "US"}}
    assert not {"authorization", "cookie", "x-shopify-storefront-access-token"} & set(read.headers)


async def test_a_spent_optional_budget_costs_the_picture_never_the_purchase(client, dynamic_shop, monkeypatch):
    from services.payment_orchestration import store_fetch_budget as budget

    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv(live.PRODUCT_IMAGE, "1")
    _market_response(d.shop)
    _pictures(d.shop, {"url": HERO}, {"url": HERO})
    d.shop.pictures = _answers("main", "red")
    take, lanes = budget._take, []

    async def spent(charges, db=None):
        lanes.append(budget._lane())
        if budget._lane() == "ucp_":
            raise budget.DiagnosticCapacity(1)
        await take(charges, db)

    monkeypatch.setattr(budget, "_take", spent)
    pid = await _buy_live(client, d, "live-picture-budget")
    assert lanes == ["", "", "ucp_"] and not d.shop.picture_calls
    assert await _picture_of(pid) is None


async def test_the_pictures_time_limit_never_covers_its_budget_write(client, dynamic_shop, monkeypatch):
    import asyncio

    from services.payment_orchestration import live_product_picture, store_fetch_budget as budget

    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv(live.PRODUCT_IMAGE, "1")
    monkeypatch.setattr(live_product_picture, "_READ_SECONDS", 0.4)
    _market_response(d.shop)
    _pictures(d.shop, {"url": HERO}, {"url": HERO})
    d.shop.pictures = _answers("main", "red")
    take, charged = budget._take, []

    async def slow(charges, db=None):
        await take(charges, db)
        if budget._lane() == "ucp_":
            await asyncio.sleep(0.7)  # longer than the read's whole limit, shorter than the budget's
            charged.append(True)

    monkeypatch.setattr(budget, "_take", slow)
    pid = await _buy_live(client, d, "live-picture-slow-budget")
    assert charged == [True] and await _picture_of(pid) == HERO


async def test_the_switch_off_makes_no_extra_picture_read(client, dynamic_shop, monkeypatch):
    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.delenv(live.PRODUCT_IMAGE, raising=False)
    _market_response(d.shop)
    _pictures(d.shop, {"url": HERO}, {"url": HERO})
    d.shop.pictures = _answers("main", "red")
    pid = await _buy_live(client, d, "live-picture-off")
    assert not d.shop.picture_calls and await _picture_of(pid) is None


# ── one rule for a product page's name: what the item page takes, the live read takes ─────────────────────────────

#: Names a store can give a product's page, all taken by the item page's own ledger. The longest is what a purchase's
#: evidence row can hold.
PAGE_NAMES = ["lip_ink", "lip-ink-", "-lip-ink", "_lip-ink", "lip--ink", "x" * 200]
NOT_PAGE_NAMES = ["", "Lip-Ink", "lip.ink", "lip/ink", "lip%20ink", "lip ink", "lip-ink?a=1", "lip-ink#a", "caf\u00e9",
                  "lip-ink\n", "x" * 256]


def test_a_page_name_is_judged_alike_by_the_item_page_and_the_live_read():
    """The gateway sends the item page a link by the ledger's rule. The live read must take the same names, or the page
    opens for an item that no option can be read for. The one difference is the length: the evidence column's."""
    import re

    from db import agent_product_selections as ledger

    def page_takes(name):
        return ledger._PRODUCT_URL.fullmatch(f"https://{DOMAIN}/products/{name}") is not None

    for name in PAGE_NAMES + ["lip-ink", "a", "0", "-", "_"]:
        assert page_takes(name) and live._HANDLE.fullmatch(name), name
    for name in NOT_PAGE_NAMES:
        assert not page_takes(name) and not live._HANDLE.fullmatch(name), name
    [width] = re.findall(r"^    handle VARCHAR\((\d+)\) NOT NULL,$", MIGRATION.read_text(), re.M)
    assert live._HANDLE.fullmatch("x" * int(width)) and not live._HANDLE.fullmatch("x" * (int(width) + 1))


@pytest.mark.parametrize("name", PAGE_NAMES)
async def test_an_unusual_page_name_is_listed_quoted_and_bought_live(client, dynamic_shop, monkeypatch, name):
    """Its options, the quote, the purchase with its saved evidence, and the worker's own check before paying."""
    d = dynamic_shop
    url = f"https://{DOMAIN}/products/{name}"
    monkeypatch.setenv(live.ANY_ITEM, "1")
    _market_response(d.shop, handle=name, url=url)
    data = d.shop.response["data"]
    data["product"] = data["node"]["product"]
    data["product"]["variants"]["nodes"][1]["availableForSale"] = True
    request = url_body(url, variant_id=VID, quantity=1)
    listed = await client.post(LINK_PREPARE, headers=d.headers,
                               json={k: v for k, v in request.items() if k != "variant_id"})
    assert listed.status_code == 200, listed.text
    assert [v["variant_id"] for v in listed.json()["options"]["variants"]] == [VID, VID_B]
    assert json.loads(d.calls[0].content)["variables"] == {"handle": name, "country": "US"}
    quoted = await client.post(LINK_PREPARE, headers=d.headers, json=request)
    assert quoted.status_code == 200, quoted.text
    opened = await client.post(DOOR, headers=d.headers,
                               json=_live_create(quoted.json()["selection"], url, "unusual-page-name"))
    assert opened.status_code == 202, opened.text
    pid = opened.json()["purchase_id"]
    assert await database.fetch_val("SELECT handle FROM a2a_shopify_link_evidence WHERE purchase_id=:id",
                                    {"id": pid}) == name
    row = dict(await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id=:id", {"id": pid}))
    step, calls = SimpleNamespace(row=row, id=pid, worker="worker"), len(d.calls)
    assert await worker._seller_cause(step) is None and len(d.calls) == calls + 1
    data["node"]["product"]["handle"] = "lip-ink"  # the store's answer is for another page: never paid
    assert await worker._seller_cause(step) is not None


@pytest.mark.parametrize("item_page", [f"https://{DOMAIN}/products/{n}" for n in PAGE_NAMES], indirect=True)
async def test_item_page_quotes_an_item_with_an_unusual_page_name(client, item_page):
    d = item_page
    d.agent["allowed_merchants"] = None
    assert await d.options() == (200, {"eligible": [d.VARIANT, OTHER_VARIANT], "refused": {}})
    status, quoted = await d.quote(OTHER_VARIANT)
    assert status == 200 and "1525" in json.dumps(quoted), quoted


@pytest.mark.parametrize("name", PAGE_NAMES)
async def test_known_item_with_an_unusual_page_name_is_pointed_at(client, known_item, name):
    from reap_merchant_item_ref_cases import VARIANT

    d = known_item
    url = f"https://{DOMAIN}/products/{name}"
    await database.execute("UPDATE external_product_seeds SET destination_url=:u", {"u": url})
    _market_response(d.shop, amount="15.25", variant=VARIANT, handle=name, url=url, variants=[])
    opened = await client.post(DOOR, headers=_gateway_headers(), json=_gateway_create())
    assert opened.status_code == 202, opened.text
    assert await database.fetch_val("SELECT handle FROM a2a_shopify_link_evidence WHERE purchase_id=:id",
                                    {"id": opened.json()["purchase_id"]}) == name


@pytest.mark.parametrize("name", PAGE_NAMES)
async def test_the_read_tool_reads_an_unusual_page_name_from_the_stores_own_answer(client, dynamic_shop, monkeypatch,
                                                                                  name):
    from services.payment_orchestration import storefront_links as links

    d = dynamic_shop
    url = f"https://{DOMAIN}/products/{name}"
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv("AGENPAZ_PRODUCT_READ_ENABLED", "1")
    _market_response(d.shop, handle=name, url=url)
    data = d.shop.response["data"]
    data["product"] = data["node"]["product"]
    body = dict(url_body(url, variant_id=VID, quantity=1), purpose="product_read")
    read = await client.post(LINK_PREPARE, headers=d.headers, json=body)
    if not (links.product_page("/products/" + name) or links.product_handle("/products/" + name)):
        # The read tool's own, shorter limit on a path: unchanged.
        assert len(name) == 200 and read.status_code == 400 and not d.calls, read.text
        return
    assert read.status_code == 200, read.text
    assert read.json()["product_read"]["source"] == "shopify"
    assert read.json()["product_read"]["observed_price_minor"] == 1450


def test_what_a_store_on_another_platform_may_name_an_item_by_is_unchanged():
    """The gateway refuses such a store's own item id on these pages (isSharedProductPage), so none is listed here."""
    from services.payment_orchestration import storefront_links as links

    assert links.shared_product_path("/products/lip-ink") and links.shared_product_path("/products/lip--ink")
    for name in ("lip_ink", "-lip-ink", "lip-ink-"):
        assert not links.shared_product_path("/products/" + name) and links.product_page("/products/" + name), name


async def test_an_underscore_never_matches_another_page_in_the_index(monkeypatch):
    """In SQL `_` stands for any one character. A page's own underscore must match itself only."""
    from unittest.mock import AsyncMock

    host, seen = "underscore.example", []
    for key, page in {"own": "lip_ink", "other": "lip-ink", "longer": "lip_ink_shade"}.items():
        await database.execute(
            "INSERT INTO catalog_products (product_key,merchant_id,platform,source_product_id,title,brand,"
            "source_domain,canonical_url) VALUES (:k,:m,'other',:k,'T',:b,:h,:u)",
            {"k": "underscore_" + key, "m": "merch_underscore_" + key, "b": "Brand " + key, "h": host,
             "u": f"https://{host}/products/{page}"})

    async def exclusion(**kwargs):
        seen.append(kwargs.get("brand"))

    monkeypatch.setattr(live.sx, "require_seller_not_excluded", AsyncMock(side_effect=exclusion))
    store = live.PublicHost(host, True)
    await live._index_exclusion(store, "lip_ink", "1", market="US")
    assert seen == ["Brand own"], seen
    assert await live._known(store, "lip_ink", "1") and not await live._known(store, "lip_in_", "1")


@pytest.mark.parametrize("name", ["new-shade", "new_shade", "-new-shade"])
@pytest.mark.parametrize("answer", ["absent", "denied"])
async def test_an_unusual_page_name_on_another_platform_is_read_from_its_page_as_any_other(
        client, dynamic_shop, monkeypatch, name, answer):
    """A store without Shopify's API: every name takes the same way. The API is asked first, and only its definite
    absence leads to the page."""
    from services.payment_orchestration import storefront_links as links

    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv("AGENPAZ_STRUCTURED_LINK_ENABLED", "1")
    d.shop.status = {"absent": 404, "denied": 403}[answer]
    d.shop.headers.pop("X-Shopify-API-Version", None)
    reads, path = [], "/products/" + name
    offer = {"@type": "Offer", "price": "14.50", "priceCurrency": "USD",
             "availability": "https://schema.org/InStock", "checkoutPageURLTemplate": "https://" + DOMAIN + "/cart/{id}"}
    ld = {"@context": "https://schema.org", "@type": "Product", "name": "New Shade",
          "brand": {"name": "Brand A"}, "sku": VID, "offers": offer}

    async def read(host, target, mime):
        reads.append((host, target, mime))
        html = (f'<link rel="canonical" href="https://{host}{target}">'
                f'<script type="application/ld+json">{json.dumps(ld)}</script>')
        return html.encode(), int(live.time.time())

    monkeypatch.setattr(links, "_read", read)
    res = await client.post(LINK_PREPARE, headers=d.headers,
                            json=url_body(f"https://{DOMAIN}{path}", variant_id=VID, quantity=1))
    assert len(d.calls) == 1, "the store's API is asked once"
    if answer == "absent":
        assert res.status_code == 200 and reads == [(DOMAIN, path, "text/html")], res.text
        assert res.json()["selection"]["unit_price_minor"] == 1450
    else:
        assert res.status_code == 409 and reads == [], res.text


async def test_each_price_check_logs_how_it_ended_and_the_stores_system_and_nothing_else(
    client, dynamic_shop, monkeypatch, caplog, prepare_auth_agent,
):
    """One line for each check, refused ones too, so that links can be counted by shop system."""
    from tests.woo_shop import Shop

    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv("A2A_WOO_CHECKOUT_LINK_ENABLED", "1")
    monkeypatch.setenv("AGENPAZ_STRUCTURED_LINK_ENABLED", "1")
    monkeypatch.delenv("A2A_WOO_MERCHANTS", raising=False)
    caplog.set_level(logging.WARNING)

    async def check(payload, expected, *, headers=d.headers):
        caplog.clear()
        res = await client.post(LINK_PREPARE, json=payload, headers=headers)
        said = [r.getMessage() for r in caplog.records if "price_check" in r.getMessage()]
        assert said == [f"agent_purchases: price_check {expected} agent={prepare_auth_agent}"], res.text
        return res

    pick = dict(preview(), quantity=1)
    _market_response(d.shop)
    assert (await check(pick, "outcome=confirmed reason=none system=shopify")).status_code == 200
    d.shop.response["data"]["node"]["availableForSale"] = False
    assert (await check(pick, "outcome=refused reason=out_of_stock system=shopify")).status_code == 409

    # The market is refused, and the agent is not on the list: no store was asked.
    asked = len(d.calls)
    res = await check(dict(pick, market_country="ZZ"), "outcome=refused reason=market_not_supported system=unknown")
    assert res.status_code != 200
    with monkeypatch.context() as patch:
        patch.delenv(d.policy.AGENTS)
        assert (await check(pick, "outcome=not_available reason=none system=unknown")).status_code == 404
    assert len(d.calls) == asked

    shop = Shop(DOMAIN)
    shop.product["brands"] = [{"id": 5, "name": "Brand A", "slug": "a", "link": f"https://{DOMAIN}/brand/a/"}]
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: CLIENT(transport=httpx.MockTransport(shop.answer)))
    link = {k: v for k, v in dict(pick, product_url=shop.url).items() if k != "variant_id"}
    await check(link, "outcome=options reason=none system=woocommerce")
    await check(dict(link, variant_id="12"), "outcome=confirmed reason=none system=woocommerce")
    await check(dict(link, variant_id="13"), "outcome=refused reason=out_of_stock system=woocommerce")

    # A system that we cannot buy from yet: its page is read, and the refusal says which one it was.
    async def magento(request):
        if request.url.path.startswith("/wp-json/"):
            return httpx.Response(404, headers={"Content-Type": "text/html"}, text="")
        return httpx.Response(200, headers={"Date": email.utils.formatdate(usegmt=True), "Content-Type": "text/html"},
                              text='<script type="text/x-magento-init">{}</script>')

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: CLIENT(transport=httpx.MockTransport(magento)))
    await database.execute("DELETE FROM crawl_egress_pacer WHERE bucket LIKE 'store_check:%'")
    res = await check(dict(pick, product_url=f"https://{DOMAIN}/item-{VID}.html"),
                      "outcome=refused reason=product_metadata_invalid system=magento")
    assert res.status_code == 409 and "magento" not in res.text


@pytest.mark.parametrize("sku", ["18074622181712579854172275"])
async def test_shopline_control_preview_and_recheck(client, dynamic_shop, sku, outcome_storage, monkeypatch):
    """Real ASGI + local ledger, no merchant cart, worker dispatch or payment."""
    from unittest.mock import AsyncMock
    from tests import test_agenpaz_merchant_controls as fixture
    from services.payment_orchestration import merchant_controls, storefront_links, ucp_catalog_first as ucp

    if IS_POSTGRES:
        await apply_318(WIDE_IDS)
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv("AGENPAZ_STRUCTURED_LINK_ENABLED", "1")
    monkeypatch.setenv(merchant_controls.HOSTS, fixture.HOST)
    monkeypatch.delenv(ucp.FLAG, raising=False)
    monkeypatch.setattr(live.pinned_fetch, "_resolve", AsyncMock(return_value=["93.184.215.14"]))
    probe = AsyncMock(side_effect=live.StorefrontApiAbsent("row_variant_unverified"))
    monkeypatch.setattr(live, "discover_options", probe)
    read = AsyncMock(return_value=(fixture.shopline().encode(), int(live.time.time())))
    monkeypatch.setattr(storefront_links, "_read", read)
    payload = dict(preview(), merchant_domain=fixture.HOST, product_url=fixture.URL, variant_id=sku, quantity=1)
    headers = {**dynamic_shop.headers, ucp.COMPATIBILITY_HEADER: "v2"}
    before = await unchanged_state()
    res = await client.post(LINK_PREPARE, headers=headers, json=payload)
    assert res.status_code == 200, res.text
    assert res.json()["checkout_compatibility"] == {
        "native_evidence": "shopline", "ucp_catalog": "not_checked", "ucp_checkout": "not_checked",
        "guest_checkout": "unverified", "payment": "unverified"}
    probe.assert_awaited_once_with(fixture.HOST, fixture.URL, "US")
    read.assert_awaited_once_with(fixture.HOST, fixture.PATH, "text/html")
    assert await unchanged_state() == before
    selected = res.json()["selection"]
    assert selected["unit_price_minor"] == 1250 and selected["variant_id"] == sku
    body = url_create_body(selected, "shopline-control", fixture.URL)
    body["merchant_domain"] = fixture.HOST
    body["payment_preference"] = {"rail": "a2a", "source": "link_policy"}
    opened = await client.post(DOOR, headers=headers, json=body)
    assert opened.status_code == 202, opened.text
    assert "checkout_compatibility" not in opened.json()
    pid = opened.json()["purchase_id"]
    again = await client.post(DOOR, headers=headers, json=body)
    assert again.status_code == 202 and again.json()["purchase_id"] == pid
    assert read.await_count == 2
    row = dict(await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id=:id", {"id": pid}))
    assert row["checkout_url"].startswith(f"https://{fixture.HOST}/cart/{sku}:1?pvt_click_id=clk_")
    step = SimpleNamespace(row=row, id=pid, worker="worker")
    assert await worker._seller_cause(step) is None
    read.return_value = fixture.shopline().replace(fixture.PID, "9" * 26).encode(), int(live.time.time())
    assert await worker._seller_cause(step) == "seller_check_unavailable"


async def test_checkout_root_only_preview(client, dynamic_shop, monkeypatch):
    """A store's unsupported checkout profile gives no route or extra call."""
    from unittest.mock import AsyncMock
    from services.payment_orchestration import ucp_catalog_first as ucp
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv(ucp.FLAG, "1")
    monkeypatch.setattr(ucp, "_routes", ucp.OrderedDict())
    _market_response(dynamic_shop.shop)
    v = {"version": "2026-08-25"}
    read = AsyncMock(return_value={"ucp": {**v, "capabilities": {ucp.SHOP + ".checkout": [v]},
        "services": {ucp.SHOP: [{**v, "transport": "mcp", "endpoint": f"https://{DOMAIN}/api/ucp/mcp"}]}}})
    monkeypatch.setattr(ucp, "_request", read)
    before = await unchanged_state()
    response = await client.post(LINK_PREPARE, json=dict(preview(), quantity=1),
                                 headers={**dynamic_shop.headers, ucp.COMPATIBILITY_HEADER: "v2"})
    assert response.status_code == 200, response.text
    assert response.json()["checkout_compatibility"] == {
        "native_evidence": "shopify", "ucp_catalog": "unverified", "ucp_checkout": "profile_only",
        "guest_checkout": "unverified", "payment": "unverified"}
    assert await unchanged_state() == before
    read.assert_awaited_once_with(DOMAIN, f"https://{DOMAIN}/.well-known/ucp")


@pytest.mark.parametrize("sample,sku", [(0, "22222222-0000-0000-0000-000000000002"), (1, "123"),
                                       (2, "18074622181712579854172275"), (3, "18074622181712579854172275"),
                                       (4, "22222222-0000-0000-0000-000000000002")])
async def test_merchant_action_preview(client, dynamic_shop, outcome_storage, monkeypatch, sample, sku):
    """Real signed preview against locally supplied merchant HTML, without touching a cart."""
    from unittest.mock import AsyncMock
    from tests.test_merchant_actions import SAMPLES, TOKEN as FORM_TOKEN
    from services.payment_orchestration import merchant_actions, merchant_controls, storefront_links, ucp_catalog_first as ucp

    from tests import test_agenpaz_store_identity as stores
    if sample >= 3:
        stores.enable(monkeypatch)
    url, variant, build, evidence = (SAMPLES + [
        (stores.CUSTOM, stores.VID, stores.custom, "shopline_domain"),
        (stores.SHOP, stores.OPTION, stores.blank, "shoplazza_store_ajax"),
    ])[sample]
    assert sku == variant
    host = storefront_links.urlsplit(url).hostname
    if IS_POSTGRES and len(sku) > 20:
        await apply_318(WIDE_IDS)
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv("AGENPAZ_STRUCTURED_LINK_ENABLED", "1")
    monkeypatch.setenv("AGENPAZ_GUEST_CART_ENABLED", "1")
    monkeypatch.delenv("A2A_WOO_CHECKOUT_LINK_ENABLED", raising=False)
    monkeypatch.setenv(merchant_controls.HOSTS, host)
    monkeypatch.setenv(merchant_actions.HOSTS, host)
    monkeypatch.delenv(ucp.FLAG, raising=False)
    monkeypatch.setattr(live.pinned_fetch, "_resolve", AsyncMock(return_value=["93.184.215.14"]))
    monkeypatch.setattr(live, "discover_options", AsyncMock(side_effect=live.StorefrontApiAbsent("row_variant_unverified")))
    read = AsyncMock(return_value=(build().encode(), int(live.time.time())))
    monkeypatch.setattr(storefront_links, "_read", read)
    payload = dict(preview(), merchant_domain=host, product_url=url, variant_id=variant, quantity=1)
    headers = {**dynamic_shop.headers, ucp.COMPATIBILITY_HEADER: "v2"}
    before = await unchanged_state()
    res = await client.post(LINK_PREPARE, headers=headers, json=payload)
    assert res.status_code == 200, res.text
    assert res.json()["checkout_compatibility"] == {
        "native_evidence": evidence, "ucp_catalog": "not_checked", "ucp_checkout": "not_checked",
        "guest_checkout": "unverified", "payment": "unverified"}
    assert res.json()["selection"]["variant_id"] == variant
    assert not any(secret in res.text for secret in (FORM_TOKEN, "session_id", "/api/cart", "/cart/add"))
    path = storefront_links.urlsplit(url).path
    if evidence == "shoplazza_store_ajax":
        path += "?variant=" + variant
    read.assert_awaited_once_with(host, path, "text/html")
    assert "?variant=" not in res.text
    assert await unchanged_state() == before


@pytest.mark.parametrize("kind,sku", [("shopline", "18074622181712579854172275"),
                                     ("preload", "18074622181712579854172275"),
                                     ("shoplazza", "22222222-0000-0000-0000-000000000002")])
async def test_merchant_picker_preview_then_exact_read(client, dynamic_shop, outcome_storage, monkeypatch, kind, sku):
    from unittest.mock import AsyncMock
    from services.payment_orchestration import merchant_actions, merchant_controls, storefront_links, ucp_catalog_first as ucp
    from tests import test_agenpaz_store_identity as stores

    if IS_POSTGRES:
        await apply_318(WIDE_IDS)
    stores.enable(monkeypatch)
    multiple = kind == "shoplazza"
    url, vid = (stores.SHOP, stores.OPTION) if multiple else (stores.URL, stores.VID)
    assert sku == vid
    host = storefront_links.urlsplit(url).hostname
    html = {"shopline": stores.shopline, "preload": stores.preload, "shoplazza": stores.picker}[kind]()
    for flag in (live.ANY_ITEM, "AGENPAZ_STRUCTURED_LINK_ENABLED", "AGENPAZ_GUEST_CART_ENABLED"):
        monkeypatch.setenv(flag, "1")
    for flag in (merchant_controls.HOSTS, merchant_actions.HOSTS):
        monkeypatch.setenv(flag, host)
    monkeypatch.delenv(ucp.FLAG, raising=False)
    monkeypatch.setattr(live.pinned_fetch, "_resolve", AsyncMock(return_value=["93.184.215.14"]))
    monkeypatch.setattr(live, "discover_options", AsyncMock(side_effect=live.StorefrontApiAbsent("row_variant_unverified")))
    read = AsyncMock(return_value=(html.encode(), int(live.time.time())))
    monkeypatch.setattr(storefront_links, "_read", read)
    payload = dict(preview(), merchant_domain=host, product_url=url, quantity=1)
    payload.pop("variant_id", None)
    headers = {**dynamic_shop.headers, ucp.COMPATIBILITY_HEADER: "v2"}
    before = await unchanged_state()
    res = await client.post(LINK_PREPARE, headers=headers, json=payload)
    assert res.status_code == 200, res.text
    assert set(res.json()) == {"execution_rail", "options"}
    options = res.json()["options"]
    assert options["storefront_page"] is True
    assert options.get("option_source") == ("shoplazza_store_ajax" if multiple else None)
    assert len(options["variants"]) == (2 if multiple else 1)
    assert options["variants"][-1]["variant_id"] == vid
    assert all(key not in res.text for key in ("TRAY-B", "TRAY-R", "Florist", "12543", "product_key"))
    res = await client.post(LINK_PREPARE, headers=headers, json=dict(payload, variant_id=vid))
    assert res.status_code == 200, res.text
    assert res.json()["selection"]["variant_id"] == vid
    assert read.await_count == 2
    assert await unchanged_state() == before

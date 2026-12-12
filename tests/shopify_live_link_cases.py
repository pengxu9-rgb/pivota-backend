"""Shared ASGI tests. No merchant, aggregator, or provider is contacted."""
import email.utils
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from db.database import database, IS_POSTGRES
from services.payment_orchestration import shopify_link_evidence as live
from services.payment_orchestration import a2a_rail_worker as worker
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
            calls=[], status=200, headers={"Date": email.utils.formatdate(usegmt=True), "X-Shopify-API-Version": "2026-04"},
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
            state.calls.append(request)
            return httpx.Response(state.status, headers=state.headers, json=state.response)

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: CLIENT(transport=httpx.MockTransport(respond), **kw))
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
    checks = []

    async def excluded(**kw):
        checks.append(kw)
        raise live.sx.SellerRefused("seller_excluded")

    monkeypatch.setattr(live.sx, "require_seller_not_excluded", excluded)
    step = SimpleNamespace(row=row)
    assert await worker._seller_cause(step) == "seller_excluded"
    assert checks == [{"domain": DOMAIN, "merchant_id": STORE["merchant_id"], "brand": "Brand A",
                       "market": "US", "worker": True, "surface": "a2a_rail"}]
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

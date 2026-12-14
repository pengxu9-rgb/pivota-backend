import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from services import live_offer_verification as live, magento_catalog


def test_resolve_magento_prices_exact_child_as_scoped_referral(monkeypatch):
    from main import app
    from routes import agent_shop_gateway as gateway

    scope = magento_catalog.MagentoScope("storeA", "https://shop.example", "us", "US", "USD", "durable", matching=True, live=True, discovery=True)
    pid = scope.identity_prefix + "-100"
    destination = scope.store_url + "/products/towel"
    product = {"id": pid, "title": "Towel", "sku": "TOWEL", "currency": "USD", "price": 20.0,
               "inventory_quantity": 3, "online_store_url": destination,
               "platform_metadata": {"magento_store_id": "storeA", "store_view_code": "us",
                                     "magento_entity_id": "100", "market": "US", "store_url": scope.store_url,
                                     "canonical_url": destination},
               "variants": [{"id": "11", "sku": "TOWEL-RED", "price": 25.0, "inventory_quantity": 9},
                            {"id": "12", "sku": "TOWEL-BLUE", "price": 20.0, "inventory_quantity": 3}]}

    async def fetch_all(sql, values=None):
        if "FROM products_cache" in str(sql):
            return [{"merchant_id": "merchant", "platform": "magento", "product_data": product}]
        return []

    async def fetch_one(sql, values=None):
        if "FROM merchant_stores" in str(sql) and "catalog_policy" in str(sql):
            assert values == {"merchant": "merchant", "store": "storeA"}
            return {"merchant_id": "merchant", "store_id": "storeA", "domain": scope.store_url}
        return None

    for flag in ["MAGENTO_MERCHANT_CATALOG_ENABLED", "LIVE_OFFER_VERIFICATION_ENABLED", "LIVE_OFFER_VERIFICATION_ALLOW_REQUEST_PATH_EGRESS"]:
        monkeypatch.setenv(flag, "true")
    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setattr(gateway.database, "fetch_all", fetch_all)
    monkeypatch.setattr(gateway.database, "fetch_one", fetch_one)
    resolve = AsyncMock(return_value=scope)
    monkeypatch.setattr(magento_catalog, "resolve_magento_scope", resolve)
    monkeypatch.setattr(live.crawl_politeness, "before_request", AsyncMock())
    redirect = AsyncMock(return_value="https://example.com/r?token=fixture")
    monkeypatch.setattr(gateway, "_make_external_redirect_url", redirect)
    graphql = AsyncMock(return_value={
        "products": {"items": [{"__typename": "ConfigurableProduct", "sku": "TOWEL", "stock_status": "IN_STOCK",
                                "variants": [{"product": {"sku": "TOWEL-BLUE", "stock_status": "IN_STOCK",
                                "price_range": {"minimum_price": {"final_price": {"value": 17.25, "currency": "USD"}}}}}]}]},
    })
    monkeypatch.setattr(magento_catalog, "graphql", graphql)

    with TestClient(app) as client:
        def request(market, sku_id="12", **kwargs):
            reply = client.post("/agent/shop/v1/invoke", json={"operation": "offers.resolve",
                                "payload": {"product": {"product_id": pid, "sku_id": sku_id},
                                            "market": market, **kwargs},
                                "metadata": {"source": "creator-agent-ui"}})
            assert reply.status_code == 200, reply.text
            return [o for o in reply.json().get("offers", []) if o["source"].get("platform") == "magento"]

        offer, = request("US")
        assert offer["merchant_price_verified"] is True and offer["price"] == 17.25
        assert offer["stock_verified"] is True and offer["source"]["variant_id"] == "12"
        assert offer["affiliate_url"] and offer["url"] == destination
        assert offer["purchase_route"] == "affiliate_outbound" and not offer["internal_checkout_items"]
        assert redirect.await_args.kwargs["cart_variant_id"] is None
        # The buyer's request named US, the grant's market: the token may say market_observed.
        assert redirect.await_args.kwargs["market"] == "US" and redirect.await_args.kwargs["market_observed"] is True
        assert graphql.await_args.args[0] == scope and graphql.await_args.args[2] == {"sku": "TOWEL"}
        assert request("US", "TOWEL-BLUE")[0]["source"]["variant_id"] == "12"
        assert request("US", "unknown-child") == []
        product["platform_metadata"]["canonical_url"] = "https://other.invalid/products/towel"
        assert request("US") == []
        product["platform_metadata"]["canonical_url"] = destination
        graphql.return_value["products"]["items"][0]["variants"][0]["product"]["stock_status"] = "OUT_OF_STOCK"
        assert request("US") == []
        graphql.reset_mock()
        for other in ["SG", None]:
            assert request(other) == []
        assert request("US", market_assumed=True) == []
        resolve.side_effect = magento_catalog.MagentoGrantError("revoked")
        assert request("US") == []
        resolve.side_effect = None
        resolve.return_value = replace(scope, discovery=False)
        assert request("US") == []
        resolve.return_value = scope
        monkeypatch.setenv("LIVE_OFFER_VERIFICATION_ALLOW_REQUEST_PATH_EGRESS", "false")
        cached, = request("US")
        assert not cached.get("merchant_price_verified")
        assert not graphql.called


def test_legacy_magento_offer_never_probes_shopify_pdp(monkeypatch):
    monkeypatch.setenv("LIVE_OFFER_VERIFICATION_ENABLED", "true")
    monkeypatch.setenv("LIVE_OFFER_VERIFICATION_ALLOW_REQUEST_PATH_EGRESS", "true")
    probe = AsyncMock(side_effect=AssertionError("no egress"))
    monkeypatch.setattr(live.crawl_politeness, "before_request", probe)
    verdict = asyncio.run(live.verify_offers([{
        "source": {"platform": "magento", "canonical_url": "https://store.invalid/products/towel"},
    }]))[0]
    assert verdict.status == live.UNVERIFIED and verdict.source == "magento_storefront_graphql"
    probe.assert_not_called()


def test_sqlite_serving_binding_matches_scoped_store_without_reading_credentials():
    import sqlite3
    from services.magento_serving_offer import _SCOPED_STORE_SQLITE
    db = sqlite3.connect(":memory:")
    try:
        db.execute("CREATE TABLE merchant_stores (store_id, merchant_id, domain, platform, status, api_key)")
        db.execute("""INSERT INTO merchant_stores VALUES
                      ('s', 'm', 'shop.example', 'magento', 'active', '{"catalog_policy":"source_contract"}')""")
        params = {"store": "s", "merchant": "m"}
        assert db.execute(_SCOPED_STORE_SQLITE, params).fetchone() == ("s", "m", "shop.example")
        db.execute("UPDATE merchant_stores SET api_key = 'invalid'")
        assert db.execute(_SCOPED_STORE_SQLITE, params).fetchone() is None
    finally:
        db.close()

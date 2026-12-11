from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from adapters import magento_adapter as adapter
from routes import magento_integration as route
from routes.universal_product_sync import prepare_platform_credentials
from services import magento_catalog as catalog

STORE = {"store_id": "store1", "merchant_id": "m1", "domain": "https://example.test",
         "api_key": {"catalog_policy": "source_contract", "access_token": "fixture"}}
AUTH = {"role": "merchant", "merchant_id": "m1"}
GRANT = {"store_url": "https://example.test", "market": "CA", "currency": "CAD",
         "catalog_storage": "durable", "retained_use": "ongoing_publication_and_derivatives", "allow_matching": True, "allow_live_quote": True, "allow_discovery": True}


@pytest.fixture
def configure(monkeypatch):
    def apply(**overrides):
        grant = {**GRANT, **overrides}
        monkeypatch.setenv("MAGENTO_MERCHANT_CATALOG_ENABLED", "true")
        monkeypatch.setattr(catalog, "resolve_active_catalog_source", AsyncMock(return_value={
            "source_config_json": {"magento_views": {"store1": {"ca_en": grant}}},
        }))
        monkeypatch.setattr(route.database, "fetch_one", AsyncMock(return_value=STORE))
    apply()
    return apply


@pytest.mark.asyncio
async def test_scope_requires_active_grant_flag_and_view(configure, monkeypatch):
    s = await catalog.resolve_magento_scope(STORE, "ca_en")
    assert (s.market, s.view, s.currency) == ("CA", "ca_en", "CAD")
    with pytest.raises(catalog.MagentoGrantError):
        await catalog.resolve_magento_scope(STORE, "uk")
    with pytest.raises(catalog.MagentoGrantError):
        await catalog.resolve_magento_scope({**STORE, "domain": "https://other.test"}, "ca_en")
    monkeypatch.delenv("MAGENTO_MERCHANT_CATALOG_ENABLED")
    with pytest.raises(catalog.MagentoGrantError):
        await catalog.resolve_magento_scope(STORE, "ca_en")


@pytest.mark.asyncio
async def test_policy_denies_cross_tenant_and_request_only_cache(configure):
    body = route.MagentoCatalogPageRequest(store_view_code="ca_en")
    with pytest.raises(HTTPException) as e:
        await route.magento_sync_page("store1", body, {**AUTH, "merchant_id": "foreign"})
    assert e.value.status_code == 403
    configure(catalog_storage="request_only")
    with pytest.raises(HTTPException) as e:
        await route.magento_sync_page("store1", body, AUTH)
    assert e.value.status_code == 403
    assert prepare_platform_credentials("magento", STORE) is None


def item(sku, price=12, currency="CAD", stock="IN_STOCK"):
    return {"sku": sku, "stock_status": stock, "price_range": {"minimum_price": {"final_price": {
        "value": price, "currency": currency,
    }}}}


@pytest.mark.asyncio
@pytest.mark.parametrize("sku,stock,currency,expected", [
    ("RED", "IN_STOCK", "CAD", True), ("RED", "OUT_OF_STOCK", "CAD", False),
    ("BLUE", "IN_STOCK", "CAD", None), ("RED", "UNKNOWN", "CAD", None),
    ("RED", "IN_STOCK", "USD", None),
])
async def test_live_offer_checks_child_parent_market_and_price(configure, monkeypatch, sku, stock, currency, expected):
    parent = {**item("PARENT", price=1), "__typename": "ConfigurableProduct",
              "variants": [{"product": item("RED", price=25, currency=currency, stock=stock)}]}
    monkeypatch.setattr(catalog, "graphql", AsyncMock(return_value={"products": {"items": [parent]}}))
    body = route.MagentoLiveOfferRequest(store_view_code="ca_en", parent_sku="PARENT", variant_sku=sku,
                                         market="CA", currency="CAD")
    if expected is None:
        with pytest.raises(HTTPException) as e:
            await route.magento_live_offer("store1", body, AUTH)
        assert e.value.status_code == 409
    else:
        data = await route.magento_live_offer("store1", body, AUTH)
        assert (data["amount"], data["available"], data["variant_sku"]) == (25, expected, "RED")


@pytest.mark.asyncio
async def test_scoped_page_orders_cursor_and_forwards_typed_variants(configure, monkeypatch):
    calls = []
    from tests.test_magento_adapter import _configurable_child, _configurable_parent

    parent, child = _configurable_parent(), _configurable_child()
    child["custom_attributes"].append({"attribute_code": "upc", "value": "036000291452"})

    class Client:
        def __init__(self, **kwargs):
            assert kwargs["follow_redirects"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, **kwargs):
            calls.append(kwargs)
            from httpx import Response
            return Response(200, json=({"items": [parent], "total_count": 2} if url.endswith("/products") else [child]))

    monkeypatch.setattr(adapter, "_validate_public_https_target", AsyncMock(return_value=("example.test", "8.8.8.8")))
    monkeypatch.setattr(adapter.httpx, "AsyncClient", Client)
    monkeypatch.setattr(catalog, "catalog_store_config", AsyncMock(return_value={
        "website_id": 2, "secure_base_link_url": "https://example.test/ca/", "product_url_suffix": ".html",
    }))
    salable = AsyncMock(return_value={"TEE": True, "TEE-BLUE": True})
    monkeypatch.setattr(catalog, "storefront_salable", salable)
    ingest = AsyncMock(return_value={"products_ingested": 1})
    monkeypatch.setattr(route, "ingest_standard_products", ingest)
    monkeypatch.setattr(route, "upsert_product_cache", AsyncMock())
    monkeypatch.setattr(route, "prune_missing_catalog_products_for_source", AsyncMock(return_value={}))
    r = await route.magento_sync_page("store1", route.MagentoCatalogPageRequest(
        store_view_code="ca_en", after_entity_id=30, limit=1, updated_since=datetime(2026, 1, 1, tzinfo=timezone.utc),
    ), AUTH)
    assert r["next_after_entity_id"] == 100
    params = calls[0]["params"]
    assert params["searchCriteria[filter_groups][0][filters][0][value]"] == 30
    assert params["searchCriteria[filter_groups][1][filters][0][value]"] == "2026-01-01 00:00:00"
    assert params["searchCriteria[filter_groups][1][filters][1][value]"] == "configurable"
    assert params["searchCriteria[sortOrders][0][direction]"] == "ASC"
    assert params["searchCriteria[filter_groups][2][filters][0][value]"] == 2
    payload = ingest.await_args.kwargs["product_payloads"][0]
    assert payload["id"].endswith("-100")
    assert payload["platform_metadata"]["market"] == "CA"
    assert payload["variants"][0]["barcode"] == "00036000291452"
    assert payload["online_store_url"] == "https://example.test/ca/configurable-tee.html"
    # One storefront stock read per page, by parent SKU; its verdict decides availability.
    assert salable.await_args.args[1] == ["TEE"]
    assert payload["variants"][0]["available"] is True and payload["orderable"] is True


@pytest.mark.asyncio
async def test_scoped_replay_rejects_revoked_rights_before_writes(configure):
    from services.catalog_sync_service import ingest_standard_products
    configure(allow_matching=False)
    result = await ingest_standard_products(
        merchant_id="m1", platform="magento", source_system="universal_product_sync",
        product_payloads=[{"platform_metadata": {"magento_store_id": "store1", "store_view_code": "ca_en",
                                                "store_url": STORE["domain"]}}],
    )
    assert result["commerce_index_v2_withheld"] is True
    assert result["products_ingested"] == 0


@pytest.mark.asyncio
async def test_feed_and_revocable_publishing_rights_remain_blocked(configure):
    from services.commerce_index_source_service import register_commerce_index_source
    from services.commerce_source_registry import catalog_sync_blocker

    configure(retained_use="until_revoked")
    with pytest.raises(catalog.MagentoGrantError):
        await catalog.resolve_magento_scope(STORE, "ca_en")
    assert catalog_sync_blocker("adobe_platform_feed")
    with pytest.raises(ValueError, match="cannot be activated"):
        await register_commerce_index_source(merchant_id="m1", provider="adobe_platform_feed",
                                             status="active", consent_ref="fixture")


def test_checkpoint_only_moves_after_success_and_binds_source(tmp_path):
    import json
    from types import SimpleNamespace
    import httpx
    from scripts.sync_magento_catalog import sync

    calls = []
    def mock(request):
        data = json.loads(request.content)
        calls.append(data)
        if len(calls) == 2:
            return httpx.Response(503)
        return httpx.Response(200, json={"store_id": "s", "store_view_code": "ca",
                                         "next_after_entity_id": 5 if len(calls) == 1 else None})
    args = SimpleNamespace(base_url="https://pivota.test", store_id="s", store_view_code="ca",
                           checkpoint=tmp_path / "cursor.json", page_size=1, full=False)
    with httpx.Client(transport=httpx.MockTransport(mock)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            sync(args, client)
        sync(args, client)
        sync(args, client)
        assert [i["after_entity_id"] for i in calls] == [0, 5, 5, 0]
        assert calls[-1]["updated_since"]
        assert calls[1]["updated_since"] is None
        args.store_id = "other"
        with pytest.raises(ValueError):
            sync(args, client)


@pytest.mark.asyncio
async def test_expiring_read_only_discovery_never_ingests(configure, monkeypatch):
    from fastapi import Response
    configure(catalog_storage="request_only", allow_discovery=True, expires_at="2000-01-01T00:00:00Z")
    body = route.MagentoCatalogPageRequest(store_view_code="ca_en")
    with pytest.raises(HTTPException) as expired:
        await route.magento_read_page("store1", body, Response(), AUTH)
    assert expired.value.status_code == 403
    configure(catalog_storage="request_only", allow_discovery=True)
    monkeypatch.setattr(route, "_catalog_page", AsyncMock(return_value=([{"sku": "exact"}], None, [])))
    ingest = AsyncMock()
    monkeypatch.setattr(route, "ingest_standard_products", ingest)
    response = Response()
    result = await route.magento_read_page("store1", body, response, AUTH)
    assert result["products"] == [{"sku": "exact"}]
    assert "no-store" in response.headers["Cache-Control"]
    ingest.assert_not_awaited()


SCOPE = catalog.MagentoScope("s1", "https://shop.example", "us", "US", "USD", "durable",
                             matching=True, live=False, discovery=True)


@pytest.mark.asyncio
async def test_storefront_salable_reads_parent_and_children_and_ignores_strangers(monkeypatch):
    graphql = AsyncMock(return_value={"products": {"total_count": 3, "items": [
        {"sku": "TEE", "stock_status": "IN_STOCK", "variants": [
            {"product": {"sku": "TEE-S", "stock_status": "IN_STOCK"}},
            {"product": {"sku": "TEE-M", "stock_status": "OUT_OF_STOCK"}}]},
        {"sku": "HAT", "stock_status": "OUT_OF_STOCK", "variants": [
            {"product": {"sku": "HAT-ONE", "stock_status": "IN_STOCK"}}]},
        {"sku": "NOT-ASKED", "stock_status": "IN_STOCK"},
    ]}})
    monkeypatch.setattr(catalog, "graphql", graphql)
    result = await catalog.storefront_salable(SCOPE, ["TEE", "HAT", "BAG", "TEE"])
    assert graphql.await_args.args[2] == {"skus": ["TEE", "HAT", "BAG"]}
    # A child sells only with its parent; a SKU the storefront did not return is absent (= not salable).
    assert result == {"TEE": True, "TEE-S": True, "TEE-M": False, "HAT": False, "HAT-ONE": False}
    assert await catalog.storefront_salable(SCOPE, []) == {}
    with pytest.raises(catalog.MagentoReadError):
        await catalog.storefront_salable(SCOPE, [f"S{i}" for i in range(101)])
    graphql.return_value = {"products": {"total_count": 101, "items": []}}
    with pytest.raises(catalog.MagentoReadError):
        await catalog.storefront_salable(SCOPE, ["TEE"])


def _stockless(raw):
    """Magento 2.4.8 REST: neither /products nor /children carries stock_item."""
    raw = dict(raw)
    raw["extension_attributes"] = {k: v for k, v in (raw.get("extension_attributes") or {}).items() if k != "stock_item"}
    return raw


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup, available, orderable, error", [
    (AsyncMock(return_value={"TEE": True, "TEE-BLUE": True}), True, True, None),
    (AsyncMock(return_value={"TEE": True, "TEE-BLUE": False}), False, False, None),
    (AsyncMock(return_value={}), False, False, None),
    (AsyncMock(side_effect=catalog.MagentoReadError("down")), None, None, "Storefront stock unavailable"),
])
async def test_scoped_page_takes_availability_from_the_storefront(monkeypatch, lookup, available, orderable, error):
    from tests.test_magento_adapter import _configurable_child, _configurable_parent

    parent = _stockless({**_configurable_parent(), "extension_attributes": {
        **_configurable_parent()["extension_attributes"], "website_ids": [1]}})
    child = _stockless(_configurable_child())

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, **kwargs):
            from httpx import Response
            return Response(200, json=({"items": [parent], "total_count": 1} if url.endswith("/products") else [child]))

    monkeypatch.setattr(adapter, "_validate_public_https_target", AsyncMock(return_value=("example.test", "8.8.8.8")))
    monkeypatch.setattr(adapter.httpx, "AsyncClient", Client)
    products, _, err = await adapter.MagentoProductAdapter.fetch_products(
        store_url="shop.example", access_token="t", merchant_id="m", after_entity_id=0, website_id=1,
        salable_lookup=lookup)
    assert lookup.await_args.args[0] == ["TEE"]
    assert err == error
    if error:
        assert products == []
    else:
        product, = products
        assert product.variants[0].available is available and product.variants[0].inventory_quantity == 0
        assert product.orderable is orderable and product.in_stock is orderable

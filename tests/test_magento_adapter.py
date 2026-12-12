import json

import pytest


def _configurable_parent():
    return {
        "id": 100,
        "sku": "TEE",
        "name": "Configurable Tee",
        "price": 0,
        "status": 1,
        "visibility": 4,
        "type_id": "configurable",
        "created_at": "2026-01-01 10:00:00",
        "updated_at": "2026-01-02 10:00:00",
        "custom_attributes": [
            {"attribute_code": "description", "value": "A useful tee"},
            {"attribute_code": "url_key", "value": "configurable-tee"},
            {"attribute_code": "image", "value": "/t/e/tee.jpg"},
        ],
        "extension_attributes": {
            "configurable_product_options": [
                {
                    "attribute_code": "color",
                    "values": [{"value_index": 52, "label": "Blue"}],
                }
            ]
        },
    }


def _configurable_child():
    return {
        "id": 101,
        "sku": "TEE-BLUE",
        "name": "Blue Tee",
        "price": 25,
        "status": 1,
        "visibility": 1,
        "type_id": "simple",
        "custom_attributes": [{"attribute_code": "color", "value": "52"}],
        "extension_attributes": {
            "stock_item": {"qty": 3, "is_in_stock": True, "manage_stock": True}
        },
    }


def test_magento_product_adapter_maps_configurable_children_conservatively():
    from adapters.magento_adapter import MagentoProductAdapter

    product = MagentoProductAdapter.convert_product(
        _configurable_parent(),
        merchant_id="merchant-1",
        store_url="https://shop.example",
        currency="usd",
        children=[_configurable_child()],
        product_url_suffix=".html",
    )

    assert product.platform == "magento"
    assert product.id == "100"
    assert product.price == 25
    assert product.currency == "USD"
    assert product.inventory_quantity == 3
    assert product.orderable is True
    assert product.handle == "configurable-tee"
    assert product.online_store_url == "https://shop.example/configurable-tee.html"
    assert product.image_url == "https://shop.example/media/catalog/product/t/e/tee.jpg"
    assert product.variants[0].sku == "TEE-BLUE"
    assert product.variants[0].options == {"Color": "Blue"}


def test_magento_product_without_stock_state_is_not_claimed_orderable():
    from adapters.magento_adapter import MagentoProductAdapter

    product = MagentoProductAdapter.convert_product(
        {
            "id": 5,
            "sku": "NO-STOCK-FACT",
            "name": "Unknown inventory",
            "price": 10,
            "status": 1,
            "visibility": 4,
            "type_id": "simple",
        },
        merchant_id="merchant-1",
        store_url="https://shop.example",
    )

    assert product.inventory_quantity == 0
    assert product.orderable is False
    assert product.in_stock is False


@pytest.mark.asyncio
async def test_magento_connection_test_reads_catalog_and_store_configuration(monkeypatch):
    from adapters import magento_adapter as module

    class FakeResponse:
        def __init__(self, payload):
            self.status_code = 200
            self._payload = payload
            self.text = json.dumps(payload)

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url, **kwargs):
            if url.endswith("/products"):
                return FakeResponse({"items": [], "total_count": 12})
            return FakeResponse(
                [
                    {
                        "code": "default",
                        "name": "Primary Store",
                        "base_currency_code": "CAD",
                        "product_url_suffix": ".htm",
                    }
                ]
            )

    monkeypatch.setattr(module.httpx, "AsyncClient", FakeClient)

    async def public_target(_url):
        return "shop.example", "8.8.8.8"

    monkeypatch.setattr(module, "_validate_public_https_target", public_target)

    result = await module.MagentoAdapter(
        {
            "store_url": "shop.example",
            "access_token": "integration-token",
            "store_view_code": "default",
        }
    ).test_connection()

    assert result == {
        "success": True,
        "store_name": "Primary Store",
        "product_count": 12,
        "currency": "CAD",
        "product_url_suffix": ".htm",
    }


@pytest.mark.asyncio
async def test_magento_fetch_products_uses_search_pagination_and_children(monkeypatch):
    from adapters import magento_adapter as module

    requests = []

    class FakeResponse:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload
            self.text = json.dumps(payload)

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url, **kwargs):
            requests.append((url, kwargs))
            if url.endswith("/products"):
                return FakeResponse(
                    200,
                    {"items": [_configurable_parent()], "total_count": 3},
                )
            return FakeResponse(200, [_configurable_child()])

    monkeypatch.setattr(module.httpx, "AsyncClient", FakeClient)

    async def public_target(_url):
        return "shop.example", "8.8.8.8"

    monkeypatch.setattr(module, "_validate_public_https_target", public_target)

    products, next_page, error = await module.MagentoProductAdapter.fetch_products(
        store_url="shop.example/",
        access_token="secret-token",
        merchant_id="merchant-1",
        limit=1,
        page_token="1",
        store_view_code="default",
        currency="USD",
    )

    assert error is None
    assert next_page == "2"
    assert len(products) == 1
    assert requests[0][0] == "https://8.8.8.8/rest/default/V1/products"
    assert requests[0][1]["params"]["searchCriteria[pageSize]"] == 1
    assert requests[0][1]["headers"]["Authorization"] == "Bearer secret-token"
    assert requests[0][1]["headers"]["Host"] == "shop.example"
    assert requests[0][1]["extensions"] == {"sni_hostname": "shop.example"}
    assert requests[1][0].endswith("/configurable-products/TEE/children")



def _legacy_client(module, monkeypatch, products_payload, child_status=200, child_payload=None, store_configs=None):
    class FakeResponse:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url, **kwargs):
            if url.endswith("/products"):
                return FakeResponse(200, products_payload)
            if url.endswith("/store/storeConfigs"):
                return FakeResponse(200, store_configs or [])
            return FakeResponse(child_status, child_payload)

    async def public_target(_url):
        return "shop.example", "8.8.8.8"

    monkeypatch.setattr(module.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(module, "_validate_public_https_target", public_target)


@pytest.mark.asyncio
async def test_legacy_page_keeps_parent_when_children_read_fails(monkeypatch):
    # Connections made before scoped grants keep the deployed behavior: a failed
    # child read is logged and the parent is still returned, without variants.
    from adapters import magento_adapter as module

    _legacy_client(module, monkeypatch, {"items": [_configurable_parent()], "total_count": 1},
                   child_status=500, child_payload={"message": "down"})
    products, _, error = await module.MagentoProductAdapter.fetch_products(
        store_url="shop.example", access_token="t", merchant_id="m", page_token="1")
    assert error is None
    assert [p.sku for p in products] == ["TEE"]
    assert products[0].orderable is False


@pytest.mark.asyncio
async def test_legacy_page_skips_one_invalid_product_and_keeps_the_rest(monkeypatch):
    from adapters import magento_adapter as module

    _legacy_client(module, monkeypatch, {"items": [{"name": "no id or sku"}, _configurable_child()], "total_count": 2})
    products, _, error = await module.MagentoProductAdapter.fetch_products(
        store_url="shop.example", access_token="t", merchant_id="m", page_token="1")
    assert error is None
    assert [p.sku for p in products] == ["TEE-BLUE"]
    # Legacy reads add no scoped-only fields.
    assert products[0].barcode is None and "canonical_url" not in products[0].platform_metadata
    assert products[0].variants[0].available is None


@pytest.mark.asyncio
async def test_legacy_connection_falls_back_to_first_store_view_but_scoped_probe_does_not(monkeypatch):
    from adapters import magento_adapter as module

    _legacy_client(module, monkeypatch, {"items": [], "total_count": 0},
                   store_configs=[{"code": "other", "name": "Other Store", "base_currency_code": "EUR"}])
    adapter = module.MagentoAdapter({"store_url": "shop.example", "access_token": "t", "store_view_code": "default"})
    legacy = await adapter.test_connection()
    assert legacy["store_name"] == "Other Store" and legacy["currency"] == "EUR"
    scoped = await adapter.test_connection(strict=True)
    assert scoped["store_name"] == "shop.example" and scoped["currency"] is None


def test_prepare_platform_credentials_parses_magento_blob():
    from routes.universal_product_sync import prepare_platform_credentials

    credentials = prepare_platform_credentials(
        "magento",
        {
            "domain": "commerce.example/",
            "api_key": json.dumps(
                {
                    "access_token": "integration-token",
                    "store_view_code": "us_en",
                    "currency": "eur",
                }
            ),
        },
    )

    assert credentials == {
        "store_url": "https://commerce.example",
        "access_token": "integration-token",
        "store_view_code": "us_en",
        "currency": "EUR",
        "product_url_suffix": None,
    }


@pytest.mark.asyncio
async def test_magento_connect_persists_secret_but_does_not_return_it(monkeypatch):
    from routes import magento_integration as route

    writes = []

    class FakeDB:
        async def fetch_one(self, *args, **kwargs):
            return None

        async def execute(self, query, values):
            writes.append((query, values))

    class FakeAdapter:
        def __init__(self, config):
            self.store_url = "https://shop.example"

        def validate_config(self):
            return True, None

        async def test_connection(self):
            return {"success": True, "store_name": "Example", "product_count": 8}

    lifecycle_calls = []

    async def fake_sync(merchant_id, reason):
        lifecycle_calls.append((merchant_id, reason))

    monkeypatch.setattr(route, "database", FakeDB())
    monkeypatch.setattr(route, "MagentoAdapter", FakeAdapter)
    monkeypatch.setattr(route, "sync_catalog_merchant_status", fake_sync)

    result = await route.connect_magento(
        route.MagentoConnectRequest(
            merchant_id="merchant-1",
            store_url="shop.example",
            access_token="top-secret",
            store_view_code="default",
            currency="USD",
        ),
        current_user={"role": "merchant", "merchant_id": "merchant-1"},
    )

    persisted = json.loads(writes[0][1]["api_key"])
    assert persisted["access_token"] == "top-secret"
    assert "top-secret" not in json.dumps(result)
    assert result["platform"] == "magento"
    assert result["product_count"] == 8
    assert lifecycle_calls == [("merchant-1", "magento_connect")]


def test_magento_is_registered_as_native_catalog_source():
    from adapters.product_adapters import PLATFORM_ADAPTERS
    from services.commerce_source_registry import get_commerce_source

    assert "magento" in PLATFORM_ADAPTERS
    source = get_commerce_source("magento")
    assert source is not None
    assert source.capabilities.catalog_pull is True
    assert source.capabilities.catalog_events is False
    assert source.capabilities.live_quote is False
    assert source.capabilities.checkout is False


@pytest.mark.parametrize(
    "store_url",
    [
        "http://shop.example",
        "https://user:password@shop.example",
        "https://127.0.0.1",
        "https://169.254.169.254/latest/meta-data",
        "https://10.0.0.8",
        "https://localhost",
        "https://shop.local",
        "https://shop.example?redirect=https://attacker.example",
    ],
)
def test_magento_rejects_unsafe_authenticated_targets(store_url):
    from adapters.magento_adapter import MagentoAdapter

    adapter = MagentoAdapter({"store_url": store_url, "access_token": "secret"})
    valid, error = adapter.validate_config()
    assert valid is False
    assert "HTTPS" in error


@pytest.mark.asyncio
async def test_magento_rejects_hostname_resolving_to_private_address(monkeypatch):
    from adapters import magento_adapter as module

    class FakeLoop:
        async def getaddrinfo(self, *args, **kwargs):
            return [(None, None, None, None, ("10.0.0.8", 443))]

    monkeypatch.setattr(module.asyncio, "get_running_loop", lambda: FakeLoop())
    with pytest.raises(ValueError, match="public IP"):
        await module._validate_public_https_target("https://shop.example")


def test_magento_pins_validated_address_without_changing_tls_hostname():
    from adapters.magento_adapter import _pinned_https_url

    assert (
        _pinned_https_url(
            "https://shop.example:8443/base/rest/default/V1",
            "2001:4860:4860::8888",
        )
        == "https://[2001:4860:4860::8888]:8443/base/rest/default/V1"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("changed, expect_reread", [
    ({"items": [], "total_count": 0}, False),               # nothing changed: parent not re-read
    ({"items": None, "total_count": 0}, False),             # Magento 2.4.8's actual empty answer
    ({"items": [{"id": 101}], "total_count": 1}, True),     # its child changed
    ({"items": [{"id": 5}], "total_count": 5000}, True),    # too many to list: re-read to be safe
    (None, True),                                            # change query unreadable: re-read
])
async def test_scoped_delta_rereads_a_configurable_only_when_it_or_a_child_changed(monkeypatch, changed, expect_reread):
    from datetime import datetime, timezone

    from adapters import magento_adapter as module

    parent = {**_configurable_parent(), "updated_at": "2026-01-02 10:00:00",
              "extension_attributes": {**_configurable_parent()["extension_attributes"],
                                       "configurable_product_links": [101], "website_ids": [1]}}
    child = {**_configurable_child(), "extension_attributes": {
        **_configurable_child()["extension_attributes"], "website_ids": [1]}}
    calls = []

    class FakeResponse:
        def __init__(self, status_code, payload):
            self.status_code, self._payload = status_code, payload

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url, **kwargs):
            params = kwargs.get("params") or {}
            if url.endswith("/products") and "fields" in params:
                calls.append("changed_ids")
                assert params["searchCriteria[filter_groups][0][filters][0][value]"] == "2026-02-01 00:00:00"
                return FakeResponse(500, None) if changed is None else FakeResponse(200, changed)
            if url.endswith("/products"):
                calls.append("list")
                return FakeResponse(200, {"items": [parent], "total_count": 1})
            calls.append("children")
            return FakeResponse(200, [child])

    async def public_target(_url):
        return "shop.example", "8.8.8.8"

    monkeypatch.setattr(module.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(module, "_validate_public_https_target", public_target)
    products, cursor, error = await module.MagentoProductAdapter.fetch_products(
        store_url="shop.example", access_token="t", merchant_id="m", after_entity_id=0, website_id=1,
        updated_since=datetime(2026, 2, 1, tzinfo=timezone.utc))
    assert error is None and cursor is None
    assert calls[:2] == ["list", "changed_ids"]
    assert ("children" in calls) is expect_reread
    assert [p.sku for p in products] == (["TEE"] if expect_reread else [])

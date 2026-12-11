"""Read-only acceptance against the separate loopback Magento Open Source fixture.

Start integrations/magento-sandbox in PIVOTA-Agent before setting MAGENTO_OSS_SANDBOX=1.
The application transport retains its public-HTTPS rules. Only this test substitutes a
fixed loopback target. The optional REST test provisions and revokes a local catalog integration.
"""
import os

import httpx
import pytest

from services import magento_catalog

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(os.getenv("MAGENTO_OSS_SANDBOX") != "1", reason="requires local Luma sample store"),
]


class LocalLumaTransport(httpx.AsyncHTTPTransport):
    async def handle_async_request(self, request):
        assert request.url == httpx.URL("https://luma.invalid/graphql")
        assert "authorization" not in request.headers
        request.url = httpx.URL("http://127.0.0.1:18080/graphql")
        request.headers["host"] = "127.0.0.1:18080"
        return await super().handle_async_request(request)


async def test_local_store_view_and_exact_configurable_child(monkeypatch):
    monkeypatch.setattr(magento_catalog, "PublicHTTPSTransport", LocalLumaTransport)
    scope = magento_catalog.MagentoScope(store_id="local", store_url="https://luma.invalid",
                                         view="default", market="US", currency="USD",
                                         storage="request_only", matching=False, live=True)
    config = await magento_catalog.catalog_store_config(scope)
    assert config["store_code"] == "default" and config["base_currency_code"] == "USD"
    result = await magento_catalog.verify_live_offer(scope, parent_sku="WS12", variant_sku="WS12-M-Orange")
    assert result["amount"] > 0 and result["currency"] == "USD" and result["available"] is True
    with pytest.raises(magento_catalog.MagentoReadError):
        await magento_catalog.verify_live_offer(scope, parent_sku="WS12", variant_sku="24-MB01")


@pytest.mark.skipif(not os.getenv("MAGENTO_FIXTURE_COMPOSE_DIR"), reason="requires sibling sandbox Compose project")
async def test_local_authorized_repository_full_and_delta(monkeypatch):
    import subprocess
    from datetime import datetime, timedelta, timezone
    from pathlib import Path

    from adapters import magento_adapter

    directory = Path(os.environ["MAGENTO_FIXTURE_COMPOSE_DIR"])
    compose = ["docker", "compose"] if not os.getenv("MAGENTO_SANDBOX_COMPOSE_BIN") else [
        os.environ["MAGENTO_SANDBOX_COMPOSE_BIN"]
    ]

    def cli(*args):
        return subprocess.run(compose + list(args), cwd=directory, check=True,
                              capture_output=True, timeout=60).stdout.decode().strip()

    def set_stock(sku, status):
        # Piped from this checkout, whichever checkout the running container mounts at /sandbox.
        script = (directory / "stock-status.php").read_bytes()
        subprocess.run(compose + ["exec", "-T", "app", "php", "--", sku, status], cwd=directory, check=True,
                       input=script, capture_output=True, timeout=120)

    assert cli("port", "app", "8080") == "127.0.0.1:18080"
    cli("exec", "-T", "app", "test", "-f", "var/pivota-sample-ready")
    php = ["exec", "-T", "app", "php"]
    setting = "oauth/consumer/enable_integration_as_bearer"
    previous = cli(*php, "bin/magento", "config:show", setting)
    assert previous in {"0", "1", ""}
    token = cli(*php, "/sandbox/catalog-token.php", "issue")
    try:
        # Enable the legacy connector's auth mode only in this disposable installation.
        cli(*php, "bin/magento", "config:set", setting, "1")
        cli(*php, "bin/magento", "cache:clean", "config")

        real_client = httpx.AsyncClient
        class RestLoopback(httpx.AsyncHTTPTransport):
            async def handle_async_request(self, request):
                assert request.url.host == "192.0.2.1" and request.url.path.startswith("/rest/default/V1/")
                request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=18080)
                request.headers["host"] = "127.0.0.1:18080"
                return await super().handle_async_request(request)

        async def target(url):
            assert url == "https://luma.invalid"
            return "luma.invalid", "192.0.2.1"

        async with real_client(base_url="http://127.0.0.1:18080", trust_env=False, timeout=45) as client:
            response = await client.get("/rest/default/V1/products/WS12",
                                        headers={"Authorization": "Bearer " + token})
            response.raise_for_status()
            parent = response.json()
        monkeypatch.setattr(magento_adapter, "_validate_public_https_target", target)
        # httpx is one module: keep a caller's own transport (the storefront read brings LocalLumaTransport).
        monkeypatch.setattr(magento_adapter.httpx, "AsyncClient",
                            lambda **kw: real_client(**{"transport": RestLoopback(), **kw}))
        options = dict(store_url="https://luma.invalid", access_token=token, merchant_id="local-test", limit=1,
                       website_id=1, after_entity_id=parent["id"] - 1)
        # Full read, and a delta from before the install: WS12 and its exact child are read.
        for since in (None, datetime(2000, 1, 1, tzinfo=timezone.utc)):
            products, cursor, error = await magento_adapter.MagentoProductAdapter.fetch_products(
                **options, updated_since=since)
            assert error is None and len(products) == 1, error
            assert cursor == str(parent["id"])
            assert products[0].sku == "WS12"
            assert "WS12-M-Orange" in {child.sku for child in products[0].variants}
        # Nothing changed since tomorrow: the cursor still advances past WS12, which is not re-read.
        products, cursor, error = await magento_adapter.MagentoProductAdapter.fetch_products(
            **options, updated_since=datetime.now(timezone.utc) + timedelta(days=1))
        assert error is None and products == [] and cursor == str(parent["id"]), error

        # REST carries no stock_item, so without the storefront read nothing is servable.
        from services.product_exposure_service import pick_first_eligible_variant_from_standard_product
        monkeypatch.setattr(magento_catalog, "PublicHTTPSTransport", LocalLumaTransport)
        scope = magento_catalog.MagentoScope(store_id="local", store_url="https://luma.invalid", view="default",
                                             market="US", currency="USD", storage="durable", matching=True,
                                             live=False, discovery=True)

        async def read_ws12(lookup):
            batch, _, error = await magento_adapter.MagentoProductAdapter.fetch_products(
                **options, updated_since=None, salable_lookup=lookup)
            assert error is None and [p.sku for p in batch] == ["WS12"], error
            return batch[0]

        stockless = await read_ws12(None)
        assert stockless.orderable is False
        assert pick_first_eligible_variant_from_standard_product(stockless.model_dump(mode="json")) is None

        def lookup(skus):
            return magento_catalog.storefront_salable(scope, skus)

        servable = await read_ws12(lookup)
        assert servable.orderable is True and all(v.available for v in servable.variants)
        assert pick_first_eligible_variant_from_standard_product(servable.model_dump(mode="json")) is not None

        # One variant out of stock in Magento (MSI source item) reads as not available; restored after.
        try:
            set_stock("WS12-M-Orange", "0")
            partial = await read_ws12(lookup)
            by_sku = {v.sku: v.available for v in partial.variants}
            assert by_sku.pop("WS12-M-Orange") is False and all(by_sku.values())
            assert partial.orderable is True
        finally:
            set_stock("WS12-M-Orange", "1")
        assert all(v.available for v in (await read_ws12(lookup)).variants)

        if os.getenv("MAGENTO_OSS_FULL_SCAN") == "1":
            scopes = []
            for since in (None, datetime.now(timezone.utc) + timedelta(days=1)):
                seen = {}
                cursor = 0
                for _ in range(100):
                    batch, next_id, error = await magento_adapter.MagentoProductAdapter.fetch_products(
                        **{**options, "after_entity_id": cursor, "limit": 100}, updated_since=since)
                    assert error is None, error
                    for product in batch:
                        assert product.id not in seen
                        seen[product.id] = product.platform_metadata["type_id"]
                    if next_id is None:
                        break
                    assert int(next_id) > cursor
                    cursor = int(next_id)
                else:
                    pytest.fail("Luma fixture exceeded expected pagination bound")
                scopes.append(seen)
            full, delta = scopes
            assert any(kind == "configurable" for kind in full.values())
            # Nothing changed after `since`: no configurable parent is re-read.
            assert delta == {}

            # One child edit re-reads exactly its parent. Only this disposable fixture's row moves.
            sql = ["exec", "-T", "db", "mariadb", "-umagento", "-plocal-only", "magento", "-N", "-e"]
            child_at = cli(*sql, "SELECT updated_at FROM catalog_product_entity WHERE sku = 'WS12-M-Orange'")
            try:
                cli(*sql, "UPDATE catalog_product_entity SET updated_at = UTC_TIMESTAMP() + INTERVAL 2 DAY "
                          "WHERE sku = 'WS12-M-Orange'")
                touched, cursor = {}, 0
                for _ in range(100):
                    batch, next_id, error = await magento_adapter.MagentoProductAdapter.fetch_products(
                        **{**options, "after_entity_id": cursor, "limit": 100},
                        updated_since=datetime.now(timezone.utc) + timedelta(days=1))
                    assert error is None, error
                    touched.update({product.sku: product for product in batch})
                    if next_id is None:
                        break
                    cursor = int(next_id)
                assert set(touched) == {"WS12"}
                assert "WS12-M-Orange" in {child.sku for child in touched["WS12"].variants}
            finally:
                cli(*sql, f"UPDATE catalog_product_entity SET updated_at = '{child_at}' WHERE sku = 'WS12-M-Orange'")
            print(f"Luma full visible products={len(full)} unchanged delta parents={len(delta)} "
                  f"after one child edit={sorted(touched)}")
    finally:
        try:
            cli(*php, "/sandbox/catalog-token.php", "revoke")
        finally:
            cli(*php, "bin/magento", "config:set", setting, previous or "0")
            cli(*php, "bin/magento", "cache:clean", "config")

from copy import deepcopy
import json

import pytest


def seed():
    return {"external_product_id": "item", "title": "Tee", "price_currency": "USD",
            "price_amount": 12, "variant_count": 2, "snapshot_id": "private-obs-1",
            "variants": [
                {"variant_id": "a", "options": {"Color": "Blue"}, "snapshot_id": "private-obs-1"},
                {"variant_id": "b", "options": [{"name": "Color", "value": "Red"}],
                 "snapshot_id": "private-obs-1"},
            ]}


def render(data):
    from routes.agent_shop_gateway import _external_seed_to_shop_product

    original = deepcopy(data)
    result = _external_seed_to_shop_product(row={"id": "s1", "destination_url": "https://example.com/item"},
                                            seed_data=data, redirect_url=None)
    assert original == data
    assert "private-obs" not in json.dumps(result)
    return result


def test_source_count_or_complete_connection_survives_across_both_stored_option_formats():
    data = seed()
    result = render(data)
    assert result["variant_count"] == 2
    assert len(result["snapshot_id"]) == 64
    assert [v["snapshot_id"] for v in result["variants"]] == [result["snapshot_id"]] * 2
    data.pop("variant_count")
    data["variants_page_info"] = {"has_previous_page": False, "has_next_page": False}
    data["variants"].reverse()
    assert render(data)["snapshot_id"] == result["snapshot_id"]
    data["external_product_id"] = "other"
    assert render(data)["snapshot_id"] != result["snapshot_id"]


@pytest.mark.parametrize("patch", [
    {"variant_count": None}, {"variant_count": False}, {"variant_count": 3}, {"variant_count": "2"},
    {"variants_page_info": {"has_next_page": False, "has_previous_page": True}},
    {"variants_page_info": {"has_next_page": False, "has_previous_page": False, "next_cursor": "x"}},
    {"complete": False}, {"coherent": False}, {"snapshot_id": "other"},
])
def test_bad_or_mixed_observations_do_not_create_exact_evidence(patch):
    out = render({**seed(), **patch})
    assert out["variants_incomplete"] is True
    assert "snapshot_id" not in out and "variant_count" not in out
    assert len(out["variants"]) == 2


@pytest.mark.parametrize("patch", [
    {"variant_id": "b"}, {"id": "conflict"}, {"variant_id": None}, {"snapshot_id": None},
    {"product_id": "other"}, {"merchant_id": "other"}, {"url_source": "folded"},
    {"options": [{"name": "Color", "value": "Blue"}, {"name": "Color", "value": "Red"}]},
])
def test_identity_and_normalization_loss(patch):
    data = seed()
    data["variants"][0].update(patch)
    assert render(data)["variants_incomplete"] is True


def test_seed_display_cap_does_not_affirm_a_complete_set():
    data = seed()
    data["variants"] = [dict(data["variants"][0], variant_id=str(i)) for i in range(31)]
    data["variant_count"] = 31
    out = render(data)
    assert len(out["variants"]) == 30
    assert out["variants_incomplete"] is True and "snapshot_id" not in out


def test_legacy_seed_untouched_without_evidence():
    data = seed()
    data.pop("variant_count")
    result = render(data)
    assert not {"variants_incomplete", "snapshot_id", "variant_count"}.intersection(result)
    assert not any("snapshot_id" in v for v in result["variants"])


def test_connected_merchant_requires_one_snapshot_across_metadata_and_options():
    from models.standard_product import StandardProduct
    from routes.agent_shop_gateway import _standard_to_shop_product

    row = StandardProduct(id="item", merchant_id="m", platform="shopify", title="Tee", price=12, currency="USD",
                          platform_metadata={"snapshot_id": "private-obs-2", "variant_count": 1},
                          variants=[dict(id="v1", title="L", price=12, options={"Size": "L"},
                                         platform_metadata={"snapshot_id": "private-obs-2"})])
    out = _standard_to_shop_product(row)
    assert "private-obs" not in json.dumps(out)
    assert out["variant_count"] == 1
    assert out["snapshot_id"] == out["variants"][0]["snapshot_id"]
    row.variants[0].platform_metadata.clear()
    assert _standard_to_shop_product(row)["variants_incomplete"] is True


@pytest.mark.asyncio
async def test_search_v1_to_v2_keeps_coverage_without_bypassing_suppression(monkeypatch):
    from routes import agent_api
    from routes.agent_v2 import _canonicalize_search_product

    async def allowed(row, **kwargs):
        return False, None

    monkeypatch.setattr(agent_api, "should_block_external_referral_runtime", allowed)
    data = seed()
    for v in data["variants"]:
        v.update(price=12, price_currency="USD", currency="USD", availability="in_stock")
    url = "https://brand.example/products/tee"
    source = dict(id="seed:example:tee", domain="brand.example", external_product_id="item",
                  price_currency="USD", price_amount=12, availability="in_stock", market="US",
                  title="Tee", status="active", canonical_url=url, destination_url=url, seed_data=data)
    req = type("FakeRequest", (), {"base_url": "https://api.example/"})()
    row = await agent_api._build_external_seed_product(req=req, seed_row=source, allowed_domains=["brand.example"])
    assert row["variant_count"] == 2
    out = _canonicalize_search_product(row)
    assert out["variant_count"] == 2
    assert "private-obs" not in json.dumps(out)
    assert all(v["snapshot_id"] == out["snapshot_id"] for v in out["variants"])
    assert out["variants"][1]["variant_attributes"]["selected_options"] == [{"name": "Color", "value": "Red"}]
    for other in [dict(row, variants=row["variants"][1:]),
                  dict(row, variants=[row["variants"][0], dict(row["variants"][1], snapshot_id="other")])]:
        assert _canonicalize_search_product(other)["variants_incomplete"] is True
    withheld = _canonicalize_search_product(dict(row, commerce_verification={"required": True}))
    assert "snapshot_id" not in withheld
    assert all(v["price"] is None for v in withheld["offers"])


def test_v2_connected_product_also_requires_consistent_option_names():
    from routes.agent_v2 import _canonicalize_search_product

    data = seed()
    data.update(product_id="shirt", platform="shopify", merchant_id="merchant", currency="USD",
                platform_metadata={"variant_count": 2, "snapshot_id": data.pop("snapshot_id")})
    for row in data["variants"]:
        row["platform_metadata"] = {"snapshot_id": row.pop("snapshot_id")}
    out = _canonicalize_search_product(data)
    assert out["variant_count"] == 2
    assert out["snapshot_id"] == out["variants"][0]["snapshot_id"]
    data["variants"][0]["selected_options"] = [{"name": "Color", "value": "Other"}]
    assert _canonicalize_search_product(data)["variants_incomplete"] is True


def test_connected_counted_response_survives_cache_and_mixed_revision_does_not():
    from adapters.product_adapters import ShopifyProductAdapter
    from models.standard_product import StandardProduct
    from routes.agent_shop_gateway import _standard_to_shop_product

    raw = {"id": 4, "title": "Tee", "options": [{"name": "Color"}], "variant_count": 2,
           "variants": [{"id": 11, "option1": "Red", "price": "10"},
                        {"id": 12, "option1": "Blue", "price": "10"}]}

    def read(data):
        model = ShopifyProductAdapter.convert_to_standard(data, "m")
        return StandardProduct.model_validate_json(model.model_dump_json())

    model = read(raw)
    card = _standard_to_shop_product(model)
    assert card["variant_count"] == 2
    assert all(v["snapshot_id"] == card["snapshot_id"] for v in card["variants"])
    changed = deepcopy(raw)
    changed["variants"][0]["option1"] = "Green"
    model.variants[1] = read(changed).variants[1]
    assert _standard_to_shop_product(model)["variants_incomplete"] is True
    for bad in [dict(raw, variant_count=3), dict(raw, variants_incomplete=True),
                dict(raw, variants=[raw["variants"][0]] * 2),
                dict(raw, variants=[dict(raw["variants"][0], product_id=7), raw["variants"][1]]),
                dict(raw, snapshot_id="incomplete"), dict(raw, variant_count=False),
                dict(raw, variants_page_info={"has_next_page": True}),
                {k: v for k, v in raw.items() if k != "variant_count"}]:
        assert "snapshot_id" not in _standard_to_shop_product(read(bad))


@pytest.mark.parametrize("size,visible", [(101, 101), (101, 100), (2, 1)])
def test_connected_loss_needs_a_declared_observation(size, visible):
    from services.catalog_variant_observation import canonical_observation

    product = {"variants": [{"id": str(i)} for i in range(size)]}
    normalized = [{} for _ in range(visible)]
    for metadata in [None, {}, {"type": "variable"}, {"snapshot_id": "only"}]:
        assert canonical_observation(dict(product, platform_metadata=metadata), normalized) == {}
    for metadata in [{"variant_count": size}, {"variants_page_info": {"has_next_page": False}}]:
        assert canonical_observation(dict(product, platform_metadata=metadata), normalized) == {"variants_incomplete": True}
    assert canonical_observation(dict(product, variants_incomplete=True), normalized) == {"variants_incomplete": True}
    assert normalized == [{} for _ in range(visible)]


@pytest.mark.asyncio
async def test_woo_observation_default_off_and_rechecked_at_conversion(monkeypatch):
    import httpx
    from adapters.product_adapters import WooCommerceProductAdapter as adapter
    from models.standard_product import StandardProduct
    from routes.agent_shop_gateway import _standard_to_shop_product

    flag = "WOOCOMMERCE_VARIANT_OBSERVATION_ENABLED"
    parent = {"id": 4, "name": "Tee", "type": "variable", "variations": [11, 12], "slug": "tee"}
    batch = [{"id": i, "price": "5", "parent_id": 4, "attributes": [{"name": "Size", "option": str(i)}]}
             for i in parent["variations"]]
    headers = {"X-WP-Total": "2", "X-WP-TotalPages": "1"}
    calls = []

    def response(request):
        calls.append(request.url.params["page"])
        return httpx.Response(200, json=batch, headers=headers)

    async def fetch():
        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            return await adapter._fetch_variations(client=client, store_url="https://store.example",
                                                   consumer_key="fixture", consumer_secret="fixture", product_id="4")

    def cached(rows):
        model = adapter._convert_product(parent, "m", rows)
        return StandardProduct.model_validate_json(model.model_dump_json())

    def metadata(product):
        return [product.platform_metadata, *(v.platform_metadata for v in product.variants)]

    monkeypatch.delenv(flag, raising=False)
    legacy = cached(batch)
    for value in [None, "", "0", "true", "on", "01", "1 ", " 1"]:
        if value is not None:
            monkeypatch.setenv(flag, value)
        rows = await fetch()
        assert type(rows) is list and rows == batch
        product = cached(rows)
        assert metadata(product) == metadata(legacy)
        assert all(not {"snapshot_id", "variant_count"}.intersection(m or {}) for m in metadata(product))
        assert "snapshot_id" not in _standard_to_shop_product(product)
    monkeypatch.setenv(flag, "1")
    assert metadata(cached(rows)) == metadata(legacy)  # enabling cannot promote an older plain list
    counted = await fetch()
    opted_in = cached(counted)
    assert opted_in.platform_metadata["variant_count"] == 2
    assert all(m["snapshot_id"] == opted_in.platform_metadata["snapshot_id"] for m in metadata(opted_in))
    monkeypatch.setenv(flag, "0")
    assert metadata(cached(counted)) == metadata(legacy)
    assert _standard_to_shop_product(opted_in)["variant_count"] == 2  # persisted observations stay readable
    assert calls == ["1"] * 9


@pytest.mark.asyncio
async def test_woo_single_page_requires_total_parent_membership_and_every_option(monkeypatch):
    monkeypatch.setenv("WOOCOMMERCE_VARIANT_OBSERVATION_ENABLED", "1")
    import httpx
    from adapters.product_adapters import WooCommerceProductAdapter as adapter
    from routes.agent_shop_gateway import _standard_to_shop_product

    raw = {"id": 4, "name": "Tee", "type": "variable", "variations": [11, 12]}
    batch = [{"id": i, "parent_id": 4, "price": "5", "attributes": [{"name": "Size", "option": str(i)}]}
             for i in raw["variations"]]

    async def run(data, headers, parent=raw):
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda req: httpx.Response(200, json=data, headers=headers))) as client:
            rows = await adapter._fetch_variations(client=client, store_url="https://store.example",
                                                   consumer_key="fixture", consumer_secret="fixture", product_id="4")
        return _standard_to_shop_product(adapter._convert_product(parent, "m", rows))

    counts = {"X-WP-Total": "2", "X-WP-TotalPages": "1"}
    card = await run(batch, counts)
    assert card["variant_count"] == 2
    assert all(v["snapshot_id"] == card["snapshot_id"] for v in card["variants"])
    for headers in [{}, {**counts, "X-WP-Total": "3"}, {**counts, "X-WP-TotalPages": "2"}]:
        assert "snapshot_id" not in await run(batch, headers)
    for patch in [dict(parent_id=8), dict(id=12), dict(attributes=[])]:
        assert "snapshot_id" not in await run([dict(batch[0], **patch), batch[1]], counts)
    assert "snapshot_id" not in await run(batch, counts, dict(raw, variations=[11, 13]))


@pytest.mark.asyncio
@pytest.mark.parametrize("route_name", ["agent_sdk_fixed", "agent_api"])
async def test_all_seed_builders_do_not_leak_revisions_or_mark_unreported_loss(monkeypatch, route_name):
    import importlib
    from routes.agent_v2 import _canonicalize_search_product

    route = importlib.import_module("routes." + route_name)

    async def allowed(row, **kwargs):
        return False, None

    monkeypatch.setattr(route, "should_block_external_referral_runtime", allowed)
    req = type("FakeRequest", (), {"base_url": "https://api.example/"})()
    url = "https://brand.example/products/tee"

    async def build(data):
        source = dict(id="seed:example:tee", domain="brand.example", external_product_id="item",
                      price_currency="USD", price_amount=12, availability="in_stock", market="US",
                      title="Tee", status="active", canonical_url=url, destination_url=url, seed_data=data)
        return await route._build_external_seed_product(req=req, seed_row=source, allowed_domains=["brand.example"])

    data = seed()
    data["snapshot"] = {"snapshot_id": "private-obs-nested"}
    for v in data["variants"]:
        v.update(price=12, price_currency="USD", currency="USD", availability="in_stock")
    row = await build(data)
    assert row["variant_count"] == 2
    assert "private-obs" not in json.dumps(row)
    assert data["variants"][0]["snapshot_id"] == data["snapshot_id"]
    gid = "gid://shopify/ProductVariant/123"
    v = dict(data["variants"][0], variant_id=gid)
    v.pop("options")
    single = await build(dict(data, variants=[v], variant_count=1))
    assert single["variant_count"] == 1
    out = _canonicalize_search_product(single)
    assert out["variant_count"] == 1
    assert out["variants"][0]["variant_id"] == gid
    for entries in [[v, v], [v, None], [dict(v, variant_id=str(i)) for i in range(31)]]:
        legacy = await build({"variants": entries})
        assert "variants_incomplete" not in legacy
        assert "variant_count" not in legacy
        assert len(legacy["variants"]) == (30 if len(entries) == 31 else 1)

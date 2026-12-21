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

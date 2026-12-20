"""Only gated public product-page identities may survive the v2 projection."""
import pytest
from routes.agent_v2 import _canonicalize_search_product as project
from services.seller_admission import exclusion_check
from services.outbound_warm_handoff import AFFILIATE_HOST_SUFFIXES


def seed(host="shop.example", path="/products/mixer", **overrides):
    url = "https://" + host + path
    return dict({
        "product_id": "ext_1", "source": "external_seed", "platform": "external",
        "external_seed_id": "s1", "external_domain": host, "title": "Mixer",
        "external_referral_status": {"status": "healthy"},
        "commerce_verification": {"required": True},
        "canonical_url": url, "destination_url": url + "?utm_content=private",
        "external_redirect_url": "https://redirect.example/r?token=private",
    }, **overrides)


@pytest.mark.parametrize("path", ["/products/mixer", "/en/product/mixer-2/", "/p/1234", "/goods/mixer.html"])
def test_named_public_listing_without_referral_or_offer_authority(path):
    row = seed(path=path)
    out = project(row)
    assert out["canonical_url"] == row["canonical_url"]
    assert out["merchant_domain"] == row["external_domain"]
    assert "private" not in str(out)
    assert "destination_url" not in out and "external_redirect_url" not in out
    assert out["commerce_verification"]["required"] is True
    assert all(offer.get("price") is None for offer in out["offers"])


@pytest.mark.parametrize("changes", [
    {"external_domain": "other.example"}, {"external_domain": ""}, {"source": "catalog_cache"},
    {"platform": "other"}, {"external_seed_id": None}, {"external_referral_status": {"status": "blocked"}},
    {"host": "127.0.0.1"}, {"host": "shop.internal"}, {"host": "buyer@shop.example"},
    {"host": "shop.example:444"}, {"host": next(iter(AFFILIATE_HOST_SUFFIXES))},
    {"destination_url": "https://other.example/products/mixer"},
    {"destination_url": "https://shop.example/products/another"},
    {"path": "/products/mixer?key=private"}, {"path": "/products/mixer#private"},
    {"path": "/orders/products/mixer"}, {"path": "/account/status"}, {"path": "/"},
    {"path": "/products/%2fsecret"}, {"path": "/products/.."}, {"path": "/products/mix\ner"},
])
def test_ambiguous_or_private_listing_has_no_lookup_identity(changes):
    out = project(seed(**changes))
    assert "canonical_url" not in out and "merchant_domain" not in out


def test_snapshot_exclusion_cannot_be_reintroduced_by_a_cached_card(monkeypatch):
    monkeypatch.setattr(exclusion_check, "snapshot_excludes_card", lambda *args, **kwargs: True)
    assert "canonical_url" not in project(seed())

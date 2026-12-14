"""The item get_product identifies must survive offers.resolve, including stale listings."""

import json
import time
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from main import app
from services import offer_live_verification as olv
import routes.agent_shop_gateway as gateway


VID = "49819267301653"
BARCODE = "6978647800885"
PRODUCT = "ext_0f95730ee5ba05a6b7957ada"
SEED = Path(__file__).parent / "fixtures/judydoll_silky_matte_lip_ink_seed_2026_09_29.json"


def _listing():
    row = json.loads(SEED.read_text())
    row.update(external_product_id=PRODUCT, tool="*", title="Silky Matte Lip Ink",
               price_amount=13.99, price_currency="USD", availability="in_stock")
    row["canonical_url"] += "?variant=" + VID
    doc = row["seed_data"]
    doc["parent_external_product_id"] = "ext_d5a818c5447b62e0ed8f8f61"
    snap = doc["snapshot"]
    snap["storefront_platform"] = "shopify"
    snap["variants"][0]["shopify_variant_id"] = VID
    snap["shopify_cart_proof"] = {
        "scope": "named_variant", "source": "products_js_v1", "live_variant_count": 8,
        "variant_id": VID, "available": True, "checked_at": datetime.now(timezone.utc).isoformat(),
        "product_js_url": "https://judydoll.com/products/silky-matte-lip-ink.js",
        "variant_title": "07 BURGUNDY INK", "currency": "USD",
    }
    live = json.loads(SEED.with_name("judydoll_silky_matte_lip_ink_products_js_2026_09_29.json").read_text())
    doc["variants"] = [dict(variant_id=entry["sku"], title=entry["title"], availability="in_stock",
                            price_amount=entry["price"] / 100, price_currency="USD") for entry in live["variants"]]
    return row


def _resolve(monkeypatch, row, *, selected=None, stale=False, catalog_ids=(VID,), signed_id=None):
    async def fetch_all(query, values=None):
        if "FROM catalog_skus" in str(query):
            key = row["attached_product_key"]
            return [dict(product_key=key, sku_key=key + "::v:" + i, source_product_id=PRODUCT,
                         source_variant_id=i, sku_payload=None) for i in catalog_ids]
        if "FROM external_product_seeds" in str(query):
            return [row]
        return []

    async def gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": ["stale_snapshot"] if stale else []})()

    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.delenv("MERCHANT_PURCHASABILITY_ENFORCE", raising=False)
    monkeypatch.setattr(gateway.database, "fetch_all", fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", gate)
    monkeypatch.setattr(gateway, "get_allowed_domains_for_market", AsyncMock(return_value=["judydoll.com"]))
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.test/click"))
    product = {"product_id": PRODUCT}
    if selected:
        product["sku_id"] = selected
    tokens = []
    if signed_id:
        secret = "local-offers-test-verification-only-0001"
        monkeypatch.setenv(olv.SECRET_ENV, secret)
        now = int(time.time())
        claims = {"v": 1, "sid": row["id"], "vid": signed_id, "m": "US", "c": "USD", "a": 11.99,
                  "av": True, "h": row["domain"], "iat": now, "exp": now + 120}
        tokens.append(olv.sign_offer_live_verification(claims, secret))
    response = TestClient(app).post(
        "/agent/shop/v1/invoke", json={
            "operation": "offers.resolve",
            "payload": {"product": product, "limit": 10, "market": "US", "tool": "*",
                        "includeLiveVerificationOffers": True, "liveVerifications": tokens},
            "metadata": {"source": "creator-agent-ui"},
        })
    assert response.status_code == 200, response.text
    [offer] = [o for o in response.json()["offers"] if o["purchase_route"] == "affiliate_outbound"]
    return offer


@pytest.mark.parametrize("selected", [None, VID])
@pytest.mark.parametrize("stale", [False, True])
def test_judydoll_listing_uses_storefront_id_on_both_reads(monkeypatch, selected, stale):
    row = _listing()
    before = deepcopy(row["seed_data"])
    offer = _resolve(monkeypatch, row, selected=selected, stale=stale)
    spec = offer["execution_spec"]
    assert row["seed_data"] == before
    assert row["seed_data"]["variants"][4]["variant_id"] == BARCODE
    if selected:
        assert offer["source"]["variant_match"] == "exact"
    if stale:
        assert offer["requires_live_verification"]["lookup_variant_id"] == VID
        assert spec["variant_id"] is None and spec["cart_url"] is None
    else:
        assert spec["variant_id"] == VID
        assert f"/cart/{VID}:1" in spec["cart_url"]
    assert offer["source"]["variant_id"] == VID


@pytest.mark.parametrize("selected", [None, VID])
def test_only_the_gateway_read_of_the_real_variant_unlocks_the_listing(monkeypatch, selected):
    row = _listing()
    mismatch = _resolve(monkeypatch, row, selected=selected, stale=True, signed_id=BARCODE)
    assert "requires_live_verification" in mismatch and not mismatch["execution_spec"]["cart_url"]
    verified = _resolve(monkeypatch, row, selected=selected, stale=True, signed_id=VID)
    assert verified["live_verification"]["amount"] == 11.99
    assert verified["execution_spec"]["variant_id"] == VID
    assert f"/cart/{VID}:1" in verified["execution_spec"]["cart_url"]


@pytest.mark.parametrize("failure", [
    "missing", "duplicate", "wrong_title", "contradiction", "sku_missing", "no_stamp",
    "stale_proof", "detached", "other_product", "wrong_variant", "selling_plan", "other_host",
    "no_catalog", "wrong_catalog", "unverified_prefix", "other_selection", "no_proof",
    "sku_collision", "conflicting_stamp", "non_shopify",
])
def test_no_cross_variant_alias_on_inconsistent_evidence(monkeypatch, failure):
    row = _listing()
    seed = row["seed_data"]
    entries = seed["variants"]
    snap = seed["snapshot"]
    ids = (VID,)
    if failure == "missing":
        entries.pop(4)
    elif failure == "duplicate":
        entries.append(dict(entries[4]))
    elif failure == "wrong_title":
        entries[4]["title"] = "other"
    elif failure == "contradiction":
        entries[4]["id"] = "49819267170581"
    elif failure == "sku_missing":
        snap["variants"][0].pop("sku")
    elif failure == "no_stamp":
        snap["variants"][0].pop("shopify_variant_id")
    elif failure == "stale_proof":
        snap["shopify_cart_proof"]["checked_at"] = "2001-01-01T00:00:00Z"
    elif failure == "detached":
        row["attached_product_key"] = None
        ids = ()
    elif failure == "other_product":
        row["destination_url"] = row["destination_url"].replace("silky-matte-lip-ink", "other")
    elif failure == "wrong_variant":
        row["destination_url"] = row["destination_url"].replace(VID, "49819267170581")
    elif failure == "selling_plan":
        row["destination_url"] += "&selling_plan=456"
    elif failure == "other_host":
        row["destination_url"] = row["destination_url"].replace("judydoll.com", "other.test")
    elif failure == "no_catalog":
        ids = ()
    elif failure == "wrong_catalog":
        ids = ("49819267170581",)
    elif failure == "unverified_prefix":
        ids = (PRODUCT + ":" + VID,)
    elif failure == "other_selection":
        seed["selected_variant_id"] = "49819267170581"
    elif failure == "sku_collision":
        ids = (VID, BARCODE)
    elif failure == "conflicting_stamp":
        entries[4]["shopify_variant_id"] = BARCODE
    elif failure == "non_shopify":
        snap["storefront_platform"] = "woocommerce"
    elif failure == "no_proof":
        del snap["shopify_cart_proof"]
    offer = _resolve(monkeypatch, row, selected=VID, stale=True, catalog_ids=ids, signed_id=VID)
    assert offer["source"]["variant_match"] == "fallback"
    assert offer["requires_live_verification"]["lookup_variant_id"] is None
    assert not offer["execution_spec"]["cart_url"]


def test_legacy_sku_and_unrelated_requests_keep_their_identity(monkeypatch):
    sku = _resolve(monkeypatch, _listing(), selected=BARCODE, stale=True)
    assert sku["source"]["variant_match"] == "exact"
    assert sku["source"]["variant_id"] == BARCODE
    wrong = _resolve(monkeypatch, _listing(), selected="49819267170581", stale=True)
    assert wrong["source"]["variant_match"] == "fallback"
    assert not wrong["execution_spec"]["cart_url"]

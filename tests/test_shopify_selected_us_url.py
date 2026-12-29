"""Offline selected-variant Shopify proofs on the authenticated SQLite preview route."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.payment_orchestration import shopify_link_evidence as live
from services.payment_orchestration import shopify_us_preview as trial
from services.reap_agentic_purchase import PurchaseRefused
from tests.test_shopify_live_link import (  # noqa: F401 - SQLite and no-network fixtures
    IS_POSTGRES, _db, _env, _no_network, client, prepare_auth_agent, prepare_auth_app,
    connected, door_mounted, dynamic_shop, link_pilot, prepare_seed_cleanup, public_shop,
)
from shopify_live_link_cases import (
    DOMAIN, LINK_PREPARE, URL, VID, DOOR, _live_create, _market_response, database, error, preview, unchanged_state,
)


pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="SQLite route fixture")
LOCAL = f"https://{DOMAIN}/en-us/products/new-shade"


@pytest.fixture
async def shop(dynamic_shop, monkeypatch):
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv(live.SELECTED_US_URL, "1")
    await database.execute("ALTER TABLE a2a_shopify_link_evidence ADD COLUMN us_url_proof TEXT")
    _market_response(dynamic_shop.shop, url=LOCAL)
    return dynamic_shop


async def test_exact_variant_uses_its_us_price_and_stock_with_no_write(client, shop):
    before = await unchanged_state()
    result = await client.post(LINK_PREPARE, headers=shop.headers, json=dict(preview(), quantity=1))
    assert result.status_code == 200, result.text
    selection = result.json()["selection"]
    assert (selection["variant_id"], selection["unit_price_minor"], selection["currency"]) == (VID, 1450, "USD")
    assert selection["merchant_domain"] == DOMAIN and selection["quantity"] == 1
    assert len(shop.calls) == 1
    assert json.loads(shop.calls[0].content)["variables"] == {"id": "gid://shopify/ProductVariant/" + VID,
                                                              "country": "US"}
    assert await unchanged_state() == before


@pytest.mark.parametrize("inferred", [False, True])
async def test_a_known_item_pointer_does_not_get_the_exception(shop, inferred):
    pointer = SimpleNamespace(product_url=URL, variant_id=VID, quantity=1)
    with pytest.raises(PurchaseRefused) as exc:
        await shop.routes._unseen_link(pointer, shop.caller, DOMAIN, DOMAIN, "US", dynamic=True, one_variant=inferred)
    assert exc.value.verification_reason == "variant_mismatch"


async def test_no_selection_when_variant_is_missing(client, shop):
    data = shop.shop.response["data"]
    data["product"] = data.pop("node")["product"]
    body = dict(preview(), quantity=1)
    body.pop("variant_id")
    result = await client.post(LINK_PREPARE, headers=shop.headers, json=body)
    assert result.status_code == 409 and error(result) == "row_variant_unverified"
    assert json.loads(shop.calls[0].content)["variables"] == {"handle": "new-shade", "country": "US"}


async def test_selected_item_must_still_pass_exclusion_check(client, shop, monkeypatch):
    excluded = AsyncMock(side_effect=PurchaseRefused("seller_excluded"))
    monkeypatch.setattr(live, "_index_exclusion", excluded)
    result = await client.post(LINK_PREPARE, headers=shop.headers, json=dict(preview(), quantity=1))
    assert result.status_code == 409 and error(result) == "seller_excluded"
    assert excluded.await_args.args[1:] == ("new-shade", VID, "9001")


@pytest.mark.parametrize("url", [
    LOCAL.replace(DOMAIN, "www." + DOMAIN), LOCAL.replace(DOMAIN, DOMAIN + ".other.example"),
    LOCAL.replace(DOMAIN, DOMAIN + ":443"), LOCAL.replace(DOMAIN, "user@" + DOMAIN),
    LOCAL.replace("https:", "http:"), LOCAL.replace("en-us", "en-ca"), LOCAL.replace("en-us", "en"),
    LOCAL.replace("en-us", "en%2dus"), LOCAL.replace("/products/", "/products%2f"),
    LOCAL.replace("new-shade", "%6eew-shade"), LOCAL.replace("new-shade", "other/../new-shade"),
    LOCAL.replace("new-shade", "other%2f..%2fnew-shade"), LOCAL.replace("products", "prod\nucts"),
    "\x00" + LOCAL, LOCAL + "\n", LOCAL + "/", LOCAL + "-other", LOCAL + "?", LOCAL + "#",
    LOCAL + "?variant=" + VID, LOCAL + "%3Fvariant%3D" + VID, LOCAL + "%23x", LOCAL + "%252F",
])
async def test_the_us_url_must_match_literally(shop, url):
    shop.shop.response["data"]["node"]["product"]["onlineStoreUrl"] = url
    with pytest.raises(PurchaseRefused) as exc:
        await live._public_proof(live.PublicHost(DOMAIN, True), "new-shade", VID, 1, existing=False,
                                 market="US", allow_us_url=True)
    assert exc.value.verification_reason == "variant_mismatch"
    assert len(shop.calls) == 1


@pytest.mark.parametrize("page", [LOCAL, URL + "/", URL + "?variant=" + VID, URL.replace("new", "%6eew")])
async def test_input_still_requires_the_canonical_page(shop, page):
    assert await live.select_unseen(store=live.PublicHost(DOMAIN, True), url=page, variant=VID, quantity=1,
                                    require_seller=lambda _: None, market="US", allow_us_url=True) is None
    assert not shop.calls


@pytest.mark.parametrize("path,value", [
    ("shop.primaryDomain.host", "elsewhere.example"), ("node.id", "gid://shopify/ProductVariant/123"),
    ("node.product.handle", "other"), ("node.__typename", "Product"),
    ("localization.country.isoCode", "CA"), ("localization.country.currency.isoCode", "CAD"),
    ("node.price.currencyCode", "CAD"), ("node.price.amount", "0"),
    ("node.availableForSale", False), ("node.currentlyNotInStock", True),
    ("node.product.requiresSellingPlan", True), ("node.quantityRule.minimum", 2),
])
async def test_identity_price_and_stock_are_still_required(client, shop, path, value):
    field = shop.shop.response["data"]
    *keys, name = path.split(".")
    for key in keys:
        field = field[key]
    field[name] = value
    result = await client.post(LINK_PREPARE, headers=shop.headers, json=dict(preview(), quantity=1))
    assert result.status_code == 409, result.text


@pytest.mark.parametrize("dynamic", [False, True])
async def test_unscoped_public_reads_stay_strict(shop, dynamic, monkeypatch):
    monkeypatch.setattr(live.tierb_cart_link_merchants, "load_merchants",
                        lambda: [live.tierb_cart_link_merchants.Merchant(DOMAIN, "US")])
    with pytest.raises(PurchaseRefused) as exc:
        await live._public_proof(live.PublicHost(DOMAIN, dynamic), "new-shade", VID, 1,
                                 existing=False, allow_us_url=True)
    assert exc.value.verification_reason == "variant_mismatch"


async def test_installed_shop_never_accepts_the_market_alias(client, connected, monkeypatch):
    monkeypatch.setenv(live.SELECTED_US_URL, "1")
    _market_response(connected, url=LOCAL)
    result = await client.post(LINK_PREPARE, json=dict(preview(), quantity=1))
    assert result.status_code == 409 and error(result) == "row_variant_unverified"


async def test_other_market_never_accepts_the_us_alias(client, shop, monkeypatch):
    monkeypatch.setenv("A2A_RAIL_MARKETS", "US,CA")
    _market_response(shop.shop, url=LOCAL, country="CA", currency="CAD")
    result = await client.post(LINK_PREPARE, headers=shop.headers, json=dict(preview(), quantity=1, market_country="CA"))
    assert result.status_code == 409 and error(result) == "row_variant_unverified"


@pytest.mark.parametrize("old_schema", [True, False])
async def test_old_schema_or_disabled_switch_keeps_only_literal_links(client, dynamic_shop, monkeypatch, old_schema):
    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv(live.SELECTED_US_URL, "1" if old_schema else "0")
    if not old_schema:
        await database.execute("ALTER TABLE a2a_shopify_link_evidence ADD COLUMN us_url_proof TEXT")
    _market_response(d.shop)
    exact = await client.post(LINK_PREPARE, headers=d.headers, json=dict(preview(), quantity=1))
    assert exact.status_code == 200, exact.text
    _market_response(d.shop, url=LOCAL)
    result = await client.post(LINK_PREPARE, headers=d.headers, json=dict(preview(), quantity=1))
    assert result.status_code == 409 and error(result) == "row_variant_unverified"


async def _synthetic_row(client, shop, key):
    """Offline route fixture. Only a local SQLite row, no provider or checkout."""
    result = await client.post(LINK_PREPARE, headers=shop.headers, json=dict(preview(), quantity=1))
    assert result.status_code == 200, result.text
    request = _live_create(result.json()["selection"], URL, key)
    opened = await client.post(DOOR, headers=shop.headers, json=request)
    assert opened.status_code == 202, opened.text
    return dict(await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id = :id",
                                         {"id": opened.json()["purchase_id"]}))


async def test_new_proof_is_durable_and_even_a_cached_relay_requires_it(client, shop, monkeypatch):
    row = await _synthetic_row(client, shop, "selected-us-proof")
    params = {"id": row["id"]}
    assert await database.fetch_val(
        "SELECT us_url_proof FROM a2a_shopify_link_evidence WHERE purchase_id = :id", params,
    ) == "explicit_variant_v1"
    before = len(shop.calls)
    assert await live.worker_seller_cause(row, kept=True) is None
    assert len(shop.calls) == before + 1
    assert json.loads(shop.calls[-1].content)["variables"] == {"id": "gid://shopify/ProductVariant/" + VID,
                                                              "country": "US"}
    assert await live.worker_seller_cause(row, kept=True) is None
    assert len(shop.calls) == before + 1
    for flag in (live.SELECTED_US_URL, live.ANY_ITEM):
        with monkeypatch.context() as patch:
            patch.setenv(flag, "0")
            assert await live.worker_seller_cause(row, kept=True) == "seller_check_unavailable"
    for mode, setting in (("preview", trial.GRANT), ("1", trial.GRANT), ("1", trial.SCOPE)):
        with monkeypatch.context() as patch:
            patch.setenv(live.SELECTED_US_URL, mode)
            patch.setenv(setting, "")
            assert await live.worker_seller_cause(row, kept=True) == "seller_check_unavailable"
            assert await live.worker_seller_cause(row) == "seller_check_unavailable"
    assert len(shop.calls) == before + 1
    for marker in ("unknown", None):
        await database.execute("UPDATE a2a_shopify_link_evidence SET us_url_proof = :marker WHERE purchase_id = :id",
                               dict(params, marker=marker))
        assert await live.worker_seller_cause(row, kept=True) == "seller_check_unavailable"
        assert await live.worker_seller_cause(row) == "seller_check_unavailable"


async def test_worker_requires_fresh_matching_price_stock_and_variant(client, shop):
    row = await _synthetic_row(client, shop, "selected-us-changes")
    assert await live.worker_seller_cause(row) is None
    data = shop.shop.response["data"]["node"]
    data["price"]["amount"] = "15.00"
    assert await live.worker_seller_cause(row) == "seller_check_unavailable"
    data["price"]["amount"] = "14.50"
    data["currentlyNotInStock"] = True
    assert await live.worker_seller_cause(row) == "seller_check_unavailable"
    data["currentlyNotInStock"] = False
    data["id"] = "gid://shopify/ProductVariant/123"
    assert await live.worker_seller_cause(row) == "seller_check_unavailable"


async def test_literal_evidence_is_not_eligible_even_when_enabled(client, shop):
    _market_response(shop.shop)
    row = await _synthetic_row(client, shop, "literal-original")
    assert await database.fetch_val(
        "SELECT us_url_proof FROM a2a_shopify_link_evidence WHERE purchase_id = :id", {"id": row["id"]},
    ) is None
    assert await live.worker_seller_cause(row) is None
    _market_response(shop.shop, url=LOCAL)
    assert await live.worker_seller_cause(row) == "seller_check_unavailable"


async def test_internal_selection_request_cannot_opt_in_on_create(shop, monkeypatch):
    from shopify_live_link_cases import _selection_request

    monkeypatch.setenv(live.KNOWN_ITEM, "1")
    payload = _live_create({"merchant_domain": DOMAIN, "product_key": None, "variant_id": VID, "quantity": 1,
                            "unit_price_minor": 1450, "currency": "USD"}, URL, "picker-us-url")
    req = shop.routes.CreatePurchaseRequest.model_validate(payload)
    before = await unchanged_state()
    with pytest.raises(PurchaseRefused) as exc:
        await shop.routes._create_attempt(
            request=_selection_request(), context=shop.caller, req=req, link_policy=True, preferred="a2a",
            capture=False, capture_replay_only=False, door_dark=False,
            owner_of=AsyncMock(return_value="owner-hash-fixture"), selection=True,
            reap_handoff=AsyncMock(side_effect=AssertionError("unexpected fallback")))
    assert exc.value.verification_reason == "variant_mismatch"
    assert await unchanged_state() == before


async def test_disabling_localized_links_during_seller_verification_refuses_preview(client, shop, monkeypatch):
    admit = live._admit_seller

    async def disable_after_admission(*args, **kwargs):
        await admit(*args, **kwargs)
        monkeypatch.setenv(live.SELECTED_US_URL, "0")

    monkeypatch.setattr(live, "_admit_seller", disable_after_admission)
    result = await client.post(LINK_PREPARE, headers=shop.headers, json=dict(preview(), quantity=1))
    assert result.status_code == 409 and error(result) == "row_variant_unverified"
    assert len(shop.calls) == 1

"""Synthetic Shopify catalog-only observations. No buyer, store, browser or cart."""
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import quote, unquote

import pytest

from services.payment_orchestration import product_read as reader, ucp_catalog_first as ucp

HOST = "store.example"
ROOT = f"https://{HOST}"
SHOP = "https://tenant.myshopify.example/api/ucp/mcp"
HAN = quote("水")
HANDLE = HAN * 27 + "-abc2-" * 12 + "5"
VARIANT = "123456"
GID = f"gid://shopify/ProductVariant/{VARIANT}"
LOOKUP = f"{ucp.SHOP}.catalog.lookup"


def request(handle=HANDLE, variant=VARIANT, market="US"):
    return SimpleNamespace(merchant_domain=HOST, product_url=f"{ROOT}/products/{handle}",
                           variant_id=variant, market_country=market, quantity=1, model_fields_set={"variant_id"})


@pytest.fixture
def catalog(monkeypatch):
    monkeypatch.setenv(ucp.FLAG, "1")
    monkeypatch.setattr(ucp, "_routes", OrderedDict())
    monkeypatch.setattr(ucp, "SHOPIFY_SUFFIX", ".myshopify.example")
    monkeypatch.setattr(reader, "enabled", lambda agent_id: True)
    monkeypatch.setattr(reader.live, "_public_host", lambda host, dynamic: host == HOST and dynamic)
    monkeypatch.setattr(reader.live, "market_currency", lambda market: "USD" if market == "US" else None)
    monkeypatch.setattr(reader.policy, "eligible", AsyncMock(return_value=True))
    monkeypatch.setattr(reader.policy, "require_seller", AsyncMock())
    monkeypatch.setattr(reader.live, "_index_exclusion", AsyncMock())
    monkeypatch.setattr(reader, "resolve_seed_seller_identity", lambda **kw: {"merchant_id": "seller"})
    for obj, name in [(reader, "_shopify"), (reader.pages, "read_html"), (reader.links, "_read"),
                      (reader.browser_cart, "_call"), (reader.live, "_fetch")]:
        monkeypatch.setattr(obj, name, AsyncMock(side_effect=AssertionError("unexpected page or cart")))
    profile = {"version": ucp.VERSION, "capabilities": {LOOKUP: [{"version": ucp.VERSION}]},
               "services": {ucp.SHOP: [{"version": ucp.VERSION, "transport": "mcp", "endpoint": SHOP}]}}
    option = {"id": GID, "price": {"amount": 1250, "currency": "USD"},
              "availability": {"status": "in_stock", "available": True}}
    product = {"url": request().product_url, "id": "gid://shopify/Product/42", "handle": unquote(HANDLE),
               "title": "Sample", "brand": "Sample", "variants": [option]}
    data = {"ucp": dict(profile, status="success"), "products": [product]}
    reply = {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": data}}
    call = AsyncMock(side_effect=[{"ucp": profile}, reply])
    monkeypatch.setattr(ucp, "_request", call)
    return SimpleNamespace(profile=profile, option=option, product=product, data=data, call=call, reply=reply)


@pytest.mark.asyncio
@pytest.mark.parametrize("handle", [HANDLE, HAN * 29 + "-abc2-" * 9 + "5oz"])
async def test_only_lookup_by_native_id_and_both_index_spellings(catalog, handle):
    req = request(handle)
    catalog.product.update(url=req.product_url, handle=unquote(handle))
    result = await reader.read(req, "test")
    assert result == {"product_read": {"merchant_domain": HOST, "product_url": req.product_url,
                                      "market": "US", "currency": "USD", "source": "ucp", "product_name": "Sample",
                                      "variant_id": VARIANT, "available": True, "observed_price_minor": 1250}}
    calls = [c.args for c in catalog.call.await_args_list]
    assert [c[:2] for c in calls] == [(HOST, ROOT + ucp.ROOT), (HOST, SHOP)]
    params = calls[1][2]["params"]
    assert params["name"] == "lookup_catalog"
    assert params["arguments"]["catalog"] == {"ids": [GID], "context": {"address_country": "US"}}
    assert handle not in str(calls)
    assert reader.policy.eligible.await_count == 2
    checks = reader.live._index_exclusion.await_args_list
    path = "/products/" + handle
    assert [c.kwargs["path"] for c in checks] == [path, unquote(path)]
    assert all(c.args[2:] == (VARIANT, "42") and c.kwargs["market"] == "US" for c in checks)
    reader.policy.require_seller.assert_awaited_once_with(HOST, "seller", brand="Sample", market="US")
    assert not reader.links.product_page(path) and not reader.links.product_handle(path)


@pytest.mark.asyncio
async def test_disabled_or_ambiguous_input_never_discovers_or_fetches(catalog, monkeypatch):
    for handle in [HAN.lower(), "水", "checkout-" + HAN, "cart-" + HAN, HAN + "/edit", HAN + "%2F",
                   HAN + "%252F", HAN + "%41", HAN + "%3F", HAN + "%5C", HAN + "%26", HAN + "%00",
                   HAN + "%2E%2E", HAN + "%EF%BC%8F", HAN + "%E2%80%AE", HAN + "%C0%AF", HAN + "%FF",
                   HAN + "%", HAN + "_x", HAN + "?variant=1", HAN + "/../x", HAN * 57, HAN + "a" * 190]:
        with pytest.raises(reader.PurchaseRefused):
            await reader.read(request(handle), "test")
    for req in [request(variant=None), request(variant="0"), request(variant="sku"), request(market="CA")]:
        with pytest.raises(reader.PurchaseRefused):
            await reader.read(req, "test")
    monkeypatch.delenv(ucp.FLAG)
    with pytest.raises(reader.PurchaseRefused):
        await reader.read(request(), "test")
    catalog.call.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["not_shopify", "search_only", "other_host", "other_handle", "url_decoded",
                                  "url_changed", "missing_parent", "sku_only", "two_products", "two_options",
                                  "seller", "parent", "variant_url", "option_stock", "inventory",
                                  "wrong_market", "bad_amount", "zero_stock", "conflicting_stock", "catalog_error"])
async def test_no_page_or_checkout_fallback_without_exact_fresh_evidence(catalog, case):
    if case == "not_shopify":
        catalog.profile["services"][ucp.SHOP][0]["endpoint"] = ROOT + "/api/ucp/mcp"
    elif case == "search_only":
        catalog.profile["capabilities"] = {f"{ucp.SHOP}.catalog.search": [{"version": ucp.VERSION}]}
    elif case == "other_host":
        catalog.product["url"] = request().product_url.replace(HOST, "checkout." + HOST)
    elif case == "other_handle":
        catalog.product["handle"] = "different"
    elif case == "url_decoded":
        catalog.product["url"] = unquote(request().product_url)
    elif case == "url_changed":
        catalog.product["url"] += "?variant=" + VARIANT
    elif case == "missing_parent":
        catalog.product.pop("id")
    elif case == "sku_only":
        catalog.option.update(id=GID + "0", sku=VARIANT)
    elif case == "two_products":
        catalog.data["products"].append(dict(catalog.product))
    elif case == "two_options":
        catalog.product["variants"].append(dict(catalog.option, id=GID + "0"))
    elif case == "seller":
        catalog.option["seller"] = {"domain": "other.example"}
    elif case == "parent":
        catalog.option["seller_product_id"] = "gid://shopify/Product/43"
    elif case == "variant_url":
        catalog.option["url"] = request().product_url + "?variant=43"
    elif case == "option_stock":
        catalog.option["available_for_sale"] = False
    elif case == "inventory":
        catalog.option["inventory"] = {"quantity": 0}
    elif case == "wrong_market":
        catalog.option["price"]["currency"] = "CAD"
    elif case == "bad_amount":
        catalog.option["price"]["amount"] = True
    elif case == "zero_stock":
        catalog.option["availability"]["available_quantity"] = 0
    elif case == "conflicting_stock":
        catalog.option["availability"]["status"] = "out_of_stock"
    elif case == "catalog_error":
        catalog.reply["result"]["isError"] = True
    with pytest.raises(reader.PurchaseRefused) as exc:
        await reader.read(request(), "test")
    assert exc.value.reason == "row_variant_unverified"
    assert catalog.call.await_count == (1 if case in ("not_shopify", "search_only") else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("level,conflict", [
    ("product", {"availability": {"available": False, "status": "out_of_stock"}}),
    ("product", {"availability": {"available": False}}),
    ("product", {"availability": {"status": "out_of_stock"}}),
    ("product", {"inventory": {"availableQuantity": 0}}),
    ("product", {"currentlyNotInStock": True}),
    ("product", {"inventory": {"quantity_available": 0}}),
    ("product", {"commerce_facts_v1": {"availability": {"currently_not_in_stock": True}}}),
    ("product", {"quantityAvailable": False}),
    ("product", {"inventory": {"availability": {"in_stock": False}}}),
    ("product", {"commerce_facts_v1": {"availability": {"status": "preorder"}}}),
    ("option", {"inventory": {"status": "out_of_stock"}}),
    ("option", {"inventory": {"availability": "sold_out"}}),
    ("option", {"inventory": {"availableForSale": False}}),
    ("option", {"currentlyNotInStock": True}),
    ("option", {"currentlyNotInStock": 0}),
    ("option", {"inventory": {"currentlyNotInStock": True}}),
    ("option", {"inventory": {"currently_not_in_stock": "false"}}),
    ("option", {"quantityAvailable": 0}),
    ("option", {"quantityAvailable": -1}),
    ("option", {"quantityAvailable": 0, "availableQuantity": 1}),
    ("option", {"availability": {"available": True, "status": "in_stock", "quantityAvailable": 0}}),
    ("option", {"commerceFactsV1": {"inventory": {"quantity_available": True}}}),
    ("option", {"inventory": {"quantityAvailable": None}}),
    ("option", {"inventory": {"stock_status": "backorder"}}),
    ("option", {"commerceFactsV1": {"availability": {"inStock": False}}}),
    ("option", {"availability_status": "out_of_stock"}),
    ("option", {"inventory": None}),
])
async def test_nested_stock_conflict_blocks_positive_option(catalog, level, conflict):
    getattr(catalog, level).update(conflict)
    with pytest.raises(reader.PurchaseRefused) as exc:
        await reader.read(request(), "test")
    assert exc.value.reason == "row_variant_unverified"
    assert catalog.call.await_count == 2


@pytest.mark.asyncio
async def test_matching_parent_and_option_stock_can_still_be_observed(catalog):
    catalog.product.update(availability={"available": True, "status": "in_stock", "quantityAvailable": 2})
    catalog.option.update(currentlyNotInStock=False, quantityAvailable=1,
                          inventory={"status": "low_stock", "available_quantity": 1,
                                     "currently_not_in_stock": False, "quantity_available": 1})
    assert (await reader.read(request(), "test"))["product_read"]["available"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["out_of_stock", "preorder", "backorder"])
async def test_unavailable_or_delayed_items_never_show_in_stock(catalog, status):
    catalog.option.update(url=request().product_url + "?variant=" + VARIANT,
                          seller={"domain": HOST, "url": ROOT + "/"}, seller_product_id=catalog.product["id"])
    catalog.option["availability"].update(available=status != "out_of_stock", status=status)
    assert (await reader.read(request(), "test"))["product_read"]["available"] is False


@pytest.mark.asyncio
async def test_decoded_seller_exclusion_still_blocks_read(catalog):
    reader.live._index_exclusion.side_effect = [None, reader.PurchaseRefused("seller_excluded")]
    with pytest.raises(reader.PurchaseRefused) as exc:
        await reader.read(request(), "test")
    assert exc.value.reason == "seller_excluded"

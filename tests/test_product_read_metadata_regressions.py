"""Shopify product-read failures. Synthetic data, no HTTP or purchase writes."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.payment_orchestration import product_read as reader
from services.reap_agentic_purchase import PurchaseRefused


@pytest.fixture
def store(monkeypatch):
    host = "store.example"
    url = "https://" + host + "/products/sample"
    request = SimpleNamespace(merchant_domain=host, product_url=url, variant_id="123456",
                              market_country="US", quantity=1, model_fields_set={"variant_id"})
    node = {"id": "gid://shopify/ProductVariant/123456", "title": "Default Title",
            "availableForSale": True, "currentlyNotInStock": False, "selectedOptions": [],
            "price": {"amount": "14.50", "currencyCode": "USD"}}
    product = {"id": "gid://shopify/Product/98765", "title": "Sample", "vendor": "Maker", "handle": "sample",
               "onlineStoreUrl": url, "availableForSale": True, "requiresSellingPlan": False,
               "variants": {"pageInfo": {"hasNextPage": False}, "nodes": [node]}}
    data = {"shop": {"id": "gid://shopify/Shop/7654", "primaryDomain": {"host": host}, "name": "Shop"},
            "localization": {"country": {"isoCode": "US", "currency": {"isoCode": "USD"}}}, "product": product}
    fetch = AsyncMock(return_value=(data, 1))
    monkeypatch.setattr(reader.live, "_fetch", fetch)
    monkeypatch.setattr(reader.live, "_public_host", lambda *args, **kwargs: True)
    monkeypatch.setattr(reader.live, "market_currency", lambda market: "USD")
    monkeypatch.setattr(reader.live, "_index_exclusion", AsyncMock())
    monkeypatch.setattr(reader.policy, "require_seller", AsyncMock())
    monkeypatch.setattr(reader.policy, "eligible", AsyncMock(return_value=True))
    monkeypatch.setattr(reader, "enabled", lambda agent: True)
    monkeypatch.setattr(reader, "_catalog", AsyncMock(return_value=None))
    monkeypatch.setattr(reader.pages, "read_html", AsyncMock(side_effect=AssertionError("no HTML fallback")))

    async def read():
        return (await reader.read(request, "tester"))["product_read"]

    return SimpleNamespace(node=node, product=product, data=data, request=request, read=read, fetch=fetch)


async def test_complete_market_product_keeps_the_original_item_and_seller_guards(store):
    result = await store.read()
    assert result["product_url"] == store.request.product_url
    assert result["observed_price_minor"] == 1450
    assert result["variant_id"] == store.request.variant_id and result["available"] is True
    assert result["source"] == "shopify"
    assert reader.policy.require_seller.await_count >= 1
    assert reader.live._index_exclusion.await_count == 1
    assert store.fetch.await_count == 1


async def refused(store, caplog, field, reason):
    with pytest.raises(PurchaseRefused) as exc:
        await store.read()
    assert exc.value.verification_reason == reason
    # Only a fixed field name. No URLs, identifiers, raw values or exception text.
    assert caplog.messages == ["agent_purchases: product_data missing=shopify." + field]
    assert store.fetch.await_count == 1
    reader.pages.read_html.assert_not_awaited()


@pytest.mark.parametrize("key,value,field,reason", [
    ("id", "invalid-private-id", "product_id", "product_metadata_invalid"),
    ("handle", "other-handle", "handle", "product_url_mismatch"),
    ("onlineStoreUrl", "https://store.example/products/other?private=1", "product_url", "product_url_mismatch"),
    ("onlineStoreUrl", None, "product_url", "product_metadata_invalid"),
    ("vendor", "<private-name>", "vendor", "product_metadata_invalid"),
    ("title", "private\x00title", "title", "product_metadata_invalid"),
    ("variants", None, "variants", "product_metadata_invalid"),
])
async def test_invalid_product_logs_only_the_failed_check(store, caplog, key, value, field, reason):
    store.product[key] = value
    await refused(store, caplog, field, reason)


async def test_no_native_product_is_distinct_from_a_mismatched_url(store, caplog):
    store.data["product"] = None
    await refused(store, caplog, "product", "product_metadata_invalid")


@pytest.mark.parametrize("suffix", ["", "/"])
async def test_shop_shape_failure_never_falls_back_on_a_native_product(store, caplog, suffix):
    store.request.product_url += suffix
    del store.data["shop"]["primaryDomain"]
    await refused(store, caplog, "shop", "product_metadata_invalid")


async def test_invalid_shop_label_on_a_native_product_is_also_final(store, caplog):
    store.request.product_url += "/"
    store.data["shop"]["name"] = "https://redacted.example"
    await refused(store, caplog, "shop", "product_metadata_invalid")


async def test_a_seller_refusal_is_never_replaced_by_a_metadata_error(store, caplog):
    store.data["shop"]["primaryDomain"]["host"] = "other.example"
    with pytest.raises(PurchaseRefused) as exc:
        await store.read()
    assert exc.value.reason == "seller_identity_unverified"
    assert not caplog.messages
    reader.pages.read_html.assert_not_awaited()


async def test_no_fallback_when_shopify_has_answered_with_conflicting_data(store, caplog):
    store.request.product_url += "/"
    store.product["onlineStoreUrl"] += "-other"
    await refused(store, caplog, "product_url", "product_url_mismatch")


_US_URL = "https://store.example/en-us/products/sample"


@pytest.mark.parametrize("required", [True, None, 0, "false", "missing"])
async def test_localized_read_requires_explicit_one_time_sale(store, caplog, required):
    store.product["onlineStoreUrl"] = _US_URL
    if required == "missing":
        del store.product["requiresSellingPlan"]
    else:
        store.product["requiresSellingPlan"] = required
    await refused(store, caplog, "availability", "product_metadata_invalid")


@pytest.mark.parametrize("stock", [True, False])
async def test_us_shopify_url_proves_only_the_original_variant_read(store, stock):
    store.product["onlineStoreUrl"] = _US_URL
    store.node["availableForSale"] = stock
    result = await store.read()
    assert result["source"] == "shopify" and result["available"] is stock
    assert (result["market"], result["currency"], result["observed_price_minor"]) == ("US", "USD", 1450)
    assert result["variant_id"] == store.request.variant_id
    assert result["product_url"] == store.request.product_url
    assert result["merchant_domain"] == store.request.merchant_domain
    store.fetch.assert_awaited_once_with(reader.live.PublicHost("store.example", True), None, "sample", "US")
    reader.pages.read_html.assert_not_awaited()
    assert reader.policy.require_seller.await_count >= 1
    exclusion = reader.live._index_exclusion
    exclusion.assert_awaited_once()
    assert exclusion.await_args.args[2:] == ("123456", "98765")
    route = exclusion.await_args.kwargs["path"]
    assert reader.live._index_page(route, "sample") == reader.live._index_page("/en-us/products/sample", "sample")


async def test_us_shopify_url_does_not_override_index_exclusions(store):
    store.product["onlineStoreUrl"] = _US_URL
    reader.live._index_exclusion.side_effect = PurchaseRefused("not_available_on_this_rail")
    with pytest.raises(PurchaseRefused) as exc:
        await store.read()
    assert exc.value.reason == "not_available_on_this_rail"


async def test_us_shopify_url_requires_an_explicit_variant(store, caplog):
    store.product["onlineStoreUrl"] = _US_URL
    store.request.variant_id = None
    store.request.model_fields_set.clear()
    await refused(store, caplog, "product_url", "product_url_mismatch")


async def test_us_shopify_url_never_substitutes_another_variant(store):
    store.product["onlineStoreUrl"] = _US_URL
    store.request.variant_id = "654321"
    with pytest.raises(PurchaseRefused) as exc:
        await store.read()
    assert exc.value.verification_reason == "variant_mismatch"
    reader.pages.read_html.assert_not_awaited()


async def test_us_shopify_url_requires_a_us_request(store, caplog):
    store.product["onlineStoreUrl"] = _US_URL
    store.request.market_country = store.data["localization"]["country"]["isoCode"] = "CA"
    await refused(store, caplog, "product_url", "product_url_mismatch")


@pytest.mark.parametrize("url", [
    "https://www.store.example/en-us/products/sample",
    "https://store.example:443/en-us/products/sample",
    "https://other@store.example/en-us/products/sample",
    "http://store.example/en-us/products/sample",
    "https://store.example/collections/all/products/sample",
    "https://store.example/en-us/products/%73ample",
    "https://store.example/en-us/products/other",
    "https://store.example/en-ca/products/sample",
    "https://store.example/en/products/sample",
    "https://store.example/en-us/prod\nucts/sample",
    "\x00" + _US_URL, _US_URL + "/", _US_URL + "#", _US_URL + "?", _US_URL + "?variant=123456",
])
async def test_shopify_never_normalizes_an_untrusted_store_url(store, caplog, url):
    store.product["onlineStoreUrl"] = url
    await refused(store, caplog, "product_url", "product_url_mismatch")


async def test_unavailable_product_never_lends_stock_to_an_available_variant(store, caplog):
    store.product["availableForSale"] = False
    await refused(store, caplog, "availability", "product_metadata_invalid")


async def test_consistently_unavailable_item_remains_a_negative_observation(store):
    store.node["availableForSale"] = store.product["availableForSale"] = False
    assert (await store.read())["available"] is False


@pytest.mark.parametrize("page", [None, {}, {"hasNextPage": 0}])
async def test_unknown_page_boundary_never_counts_as_a_complete_page(store, caplog, page):
    store.product["variants"]["pageInfo"] = page
    await refused(store, caplog, "pagination", "product_metadata_invalid")


@pytest.mark.parametrize("country,field", [
    (None, "market"),
    ({"isoCode": "SG", "currency": {"isoCode": "USD"}}, "market"),
    ({"isoCode": "US", "currency": {"isoCode": "CAD"}}, "currency"),
    ({"isoCode": "US", "currency": None}, "currency"),
])
@pytest.mark.parametrize("localized", [False, True])
async def test_market_must_prove_the_requested_price(store, caplog, country, field, localized):
    if localized:
        store.product["onlineStoreUrl"] = _US_URL
    store.data["localization"]["country"] = country
    await refused(store, caplog, field, "price_unverified")


@pytest.mark.parametrize("changes,field,reason", [
    ({"id": "gid://shopify/ProductVariant/123456"}, "variant_id", "product_metadata_invalid"),
    ({"id": "private-id"}, "variant_id", "product_metadata_invalid"),
    ({"price": None}, "variant_price", "price_unverified"),
    ({"price": {"amount": "bad-private-value", "currencyCode": "USD"}}, "variant_price", "price_unverified"),
    ({"price": {"amount": "14.50", "currencyCode": "EUR"}}, "variant_currency", "price_unverified"),
    ({"availableForSale": None}, "availability", "product_metadata_invalid"),
    ({"currentlyNotInStock": "false"}, "availability", "product_metadata_invalid"),
    ({"selectedOptions": None}, "options", "product_ambiguous"),
    ({"selectedOptions": []}, "options", "product_ambiguous"),
    ({"selectedOptions": [{"name": "Size", "value": "Medium"}]}, "options", "product_ambiguous"),
])
async def test_exact_variant_never_hides_incomplete_siblings(store, caplog, changes, field, reason):
    store.node["selectedOptions"] = [{"name": "Color", "value": "Blue"}]
    sibling = {**store.node, "id": "gid://shopify/ProductVariant/654321",
               "selectedOptions": [{"name": "Color", "value": "Red"}], **changes}
    store.product["variants"]["nodes"].append(sibling)
    await refused(store, caplog, field, reason)


async def test_all_sibling_option_names_must_be_present_in_any_order(store, caplog):
    store.node["selectedOptions"] = [{"name": "Color", "value": "Blue"}, {"name": "Size", "value": "Medium"}]
    sibling = {**store.node, "id": "gid://shopify/ProductVariant/654321",
               "selectedOptions": [{"name": "Size", "value": "Large"}, {"name": "Color", "value": "Blue"}]}
    store.product["variants"]["nodes"].append(sibling)
    assert (await store.read())["variant_id"] == store.request.variant_id
    store.fetch.reset_mock()
    sibling["selectedOptions"].pop()
    await refused(store, caplog, "options", "product_ambiguous")


@pytest.mark.parametrize("key,field,reason", [
    ("currentlyNotInStock", "availability", "product_metadata_invalid"),
    ("selectedOptions", "options", "product_ambiguous"),
])
@pytest.mark.parametrize("sibling", [False, True])
async def test_omitted_variant_evidence_is_never_defaulted(store, caplog, key, field, reason, sibling):
    node = store.node
    if sibling:
        node = {**node, "id": "gid://shopify/ProductVariant/654321"}
        store.product["variants"]["nodes"].append(node)
    del node[key]
    await refused(store, caplog, field, reason)


@pytest.mark.parametrize("option", [
    {},
    {"name": None, "value": "private"},
    {"name": ["x"], "value": "private"},
    {"name": "  ", "value": "private"},
    {"name": "Color\u200b", "value": "private"},
    {"name": "Color", "value": "private"},
    {"name": "COLOR", "value": "private"},
    {"name": "Color", "value": "private\u200b"},
    {"name": "x" * 256, "value": "private"},
    {"name": "<x>", "value": "private"},
])
async def test_bad_shared_option_names_are_rejected_before_display_filtering(store, caplog, option):
    store.node["selectedOptions"] = [{"name": "Color", "value": "Blue"}, option]
    sibling = {**store.node, "id": "gid://shopify/ProductVariant/654321",
               "selectedOptions": [{"name": "Color", "value": "Red"}, option]}
    store.product["variants"]["nodes"].append(sibling)
    await refused(store, caplog, "options", "product_ambiguous")


async def test_filtered_values_cannot_hide_disagreement_in_raw_option_names(store, caplog):
    store.node["selectedOptions"] = [{"name": "Color", "value": "Blue"}, {"name": "Size", "value": "10\u200bml"}]
    sibling = {**store.node, "id": "gid://shopify/ProductVariant/654321",
               "selectedOptions": [{"name": "Color", "value": "Red"}]}
    store.product["variants"]["nodes"].append(sibling)
    await refused(store, caplog, "options", "product_ambiguous")

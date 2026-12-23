"""Synthetic, read-only product evidence. No live stores or buyer data."""
import json
from unittest.mock import AsyncMock

import pytest

from services.payment_orchestration import product_read as reader, store_fetch_budget as budget

URL = "https://store.example/product/item/123/"
SKU = "item-1"


def product(**kwargs):
    return {"@type": "Product", "name": "Example", "url": URL, "sku": SKU, "offers": {
        "@type": "Offer", "url": URL, "priceCurrency": "USD", "price": "3.50", "availability": "InStock"}, **kwargs}


def page(*nodes, extra="", wanted=SKU):
    body = f'<link rel="canonical" href="{URL}"><meta property="og:type" content="product">{extra}'
    for node in nodes:
        body += f'<script type="application/ld+json">{json.dumps(node)}</script>'
    return reader.page_facts(body.encode(), URL, wanted)


def test_recommendations_cannot_supply_the_product_or_its_price():
    listing = {"@type": "ItemList", "itemListElement": [{"name": "Other", "price": "1"}]}
    assert page(listing, product()).minor == 350
    for other in (product(), {"@type": "SearchResultsPage"}, {"@type": "CollectionPage"}):
        with pytest.raises(ValueError):
            page(product(), other)
    # The page states one ID for its own product. A link without an ID gets that item, and nothing of the list.
    assert page(listing, product(), wanted=None) == page(listing, product())
    with pytest.raises(ValueError):
        page(listing, product(url=URL + "other"), wanted=None)
    with pytest.raises(ValueError):
        page(product(), extra='<meta property="product:price:amount" content="2">'
                              '<meta property="product:price:currency" content="USD">')


def test_cafe24_corroborated_item_number_and_sale_price_only():
    meta = ('<meta property="product:productId" content="123">'
            '<meta property="product:retailer_item_id" content="123">'
            '<meta property="product:price:amount" content="7.00">'
            '<meta property="product:sale_price:amount" content="3.50">'
            '<meta property="product:sale_price:currency" content="USD">')
    item = product(sku="cafe24_sample_2_123")
    assert page(item, extra=meta, wanted="123").minor == 350
    for wrong in (meta.replace("123", "124"), meta.replace("3.50", "4.50")):
        with pytest.raises(ValueError):
            page(item, extra=wrong, wanted="123")


def test_magento_stock_belongs_to_the_same_product():
    markup = ('<div class="stock available">In stock</div>'
              '<div class="product-info-stock-sku"><div class="stock unavailable"><span>Out of stock</span></div>'
              '<div class="product attribute sku"><div class="value">item-1</div></div></div>'
              '<form id="product_addtocart_form" data-product-sku="item-1"></form>')
    node = product()
    del node["offers"]["availability"]
    assert not page(node, extra=markup).available
    for bad in (markup.replace(SKU, "wrong", 1), markup * 2, markup.replace("Out of stock", "In stock"), ""):
        with pytest.raises(ValueError):
            page(node, extra=bad)
    with pytest.raises(ValueError):
        page(product(), extra=markup)


@pytest.mark.parametrize("bad", [{"sku": "other"}, {"price": "1.235"}, {"priceCurrency": "EUR"},
                                 {"url": URL + "other"}, {"availability": "Preorder"}, {"lowPrice": "2.00"}])
def test_inconsistent_or_incomplete_offer_is_unreadable(bad):
    node = product()
    node["offers"].update(bad)
    with pytest.raises(ValueError):
        page(node)


@pytest.mark.asyncio
async def test_read_and_verification_use_separate_first_sights_but_share_global_limits(monkeypatch):
    take = AsyncMock()
    monkeypatch.setattr(budget, "_take", take)
    for reading in (True, False):
        token = budget.enter("agent", product_read=reading)
        try:
            budget.need_first_sight("store.example")
            await budget.spend("store.example")
        finally:
            budget.leave(token)
    read, purchase = [{c.bucket for c in call.args[0]} for call in take.await_args_list]
    assert read - purchase == {budget.PREFIX + name for name in (
        "read_first:store.example", "read_agent:agent", "read_agentfirst:agent", "browse:store.example")}
    assert purchase - read == {budget.PREFIX + name for name in (
        "first:store.example", "agent:agent", "agentfirst:agent")}
    assert read & purchase == {budget.PREFIX + name for name in ("host:store.example", "web:store.example")}


@pytest.mark.asyncio
async def test_read_does_not_turn_negative_checkout_evidence_positive(monkeypatch):
    policy = reader.policy
    monkeypatch.setattr(policy, "merchant_disabled", AsyncMock(return_value=False))
    monkeypatch.setattr(policy.agent_run_condition, "block_cause", AsyncMock(return_value=None))
    monkeypatch.setattr(policy.verdicts, "standing", AsyncMock(return_value=policy.verdicts.Standing(
        negative="card_not_accepted")))
    assert not await policy.clear("store.example")
    assert await policy.clear("store.example", product_read=True)
    assert not await policy.clear("store.example")
    policy.merchant_disabled.return_value = True
    assert not await policy.clear("store.example", product_read=True)


@pytest.mark.asyncio
async def test_unresolved_brand_cannot_clear_a_brand_specific_exclusion(monkeypatch):
    async def requires_brand(**kwargs):
        assert kwargs["require_live"] is True
        await kwargs["brands"]()

    policy = reader.policy
    monkeypatch.setattr(reader.live, "_index_exclusion", AsyncMock())
    store = AsyncMock()
    store.standing.return_value = policy.admission.Standing(False, False)
    store.may_show.return_value = policy.admission.MayShow(False, "unverified", "no_served_tier")
    monkeypatch.setattr(policy.admission, "default_store", lambda: store)
    monkeypatch.setattr(policy.sx, "require_seller_not_excluded", requires_brand)
    with pytest.raises(reader.PurchaseRefused) as exc:
        await reader._seller("store.example", "/product/item", page(product()), "US")
    assert exc.value.reason == "seller_identity_unverified"


@pytest.mark.asyncio
async def test_isolated_javascript_reader_never_opens_a_cart(monkeypatch):
    import time
    monkeypatch.setenv("AGENPAZ_BROWSER_INSPECT_KEY", "x" * 48)
    monkeypatch.delenv("AGENPAZ_BROWSER_OPEN_KEY", raising=False)
    monkeypatch.setattr(budget, "spend", AsyncMock())
    call = AsyncMock(side_effect=[{"variant": SKU}, {
        "variant": SKU, "control": "a" * 64, "name": "Sample", "brand": "Sample", "quantity": 1,
        "unit": 1234, "currency": "USD", "observed": int(time.time())}])
    monkeypatch.setattr(reader.browser_cart, "_call", call)

    async def render(raw):
        return await reader._render_shell(raw, "store.example", URL, "/product/item/123/", None, False)

    for raw in (b'<script type="application/ld+json">{}</script>', b'<div itemprop="price">5</div>'):
        with pytest.raises(ValueError):
            await render(raw)
    assert (await render(b'<script src="/app.js"></script>')).minor == 1234
    monkeypatch.setenv("AGENPAZ_BROWSER_OPEN_KEY", "y" * 48)
    with pytest.raises(ValueError):
        await render(b'<script src="/app.js"></script>')
    assert [c.args[0] for c in call.await_args_list] == ["discover", "inspect"]


@pytest.mark.asyncio
async def test_ucp_exact_read_never_reaches_native_or_cart_and_preserves_limits(monkeypatch):
    from services.payment_orchestration import ucp_catalog_first as catalog

    product_data = {"id": "sample", "title": "Item", "variants": [
        {"id": SKU, "price": {"amount": 900, "currency": "USD"}, "availability": {"available": False}}]}
    monkeypatch.setattr(catalog, "_products", AsyncMock(return_value=[product_data]))
    monkeypatch.setenv("AGENPAZ_UCP_CATALOG_FIRST", "1")
    native = AsyncMock(side_effect=AssertionError("unexpected storefront request"))
    monkeypatch.setattr(reader.links, "_read", native)
    args = ("store.example", URL, "/product/item/123/", SKU, "US", "USD")
    facts, source = await reader._observe(*args)
    assert source == "ucp" and facts.minor == 900 and not facts.available
    # The read's answer takes the catalog's stock as it is. Something sold for later is not in stock.
    stock = product_data["variants"][0]["availability"]
    for status, available in (("in_stock", True), ("backorder", False), ("preorder", False)):
        stock.update(available=True, status=status)
        assert (await reader._observe(*args))[0].available is available
    catalog._products.side_effect = budget.StoreCheckRateLimited(10)
    with pytest.raises(budget.StoreCheckRateLimited):
        await reader._observe(*args)
    native.assert_not_awaited()

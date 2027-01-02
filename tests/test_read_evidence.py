"""Observation-only inputs never confer authority to buy, change price or pick a variant."""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.payment_orchestration import product_read as reader, read_money, promotion_preview
from services.payment_orchestration import storefront_links as links, store_fetch_budget as budget
from services.payment_orchestration.storefront_contract import VerificationError


PRICE = {"price": "8.95", "priceCurrency": "USD"}
SPEC = {"@type": "UnitPriceSpecification", **PRICE}


def test_only_verified_redundant_or_explicit_comparison_can_accompany_price():
    for spec in [SPEC, dict(SPEC, priceType="https://schema.org/ListPrice"),
                 dict(SPEC, priceType="https://schema.org/StrikethroughPrice", price="9")]:
        offer = dict(PRICE, priceSpecification=spec)
        assert read_money.unit_price(offer) == 895
        with pytest.raises(VerificationError):
            links._unit_price(offer)
    for date in ("2099-12-31", "2099-12-31T11:00:28Z", "2099-01-01T00:00:00+00:00", "2099-01-01 17:00"):
        assert read_money.unit_price(dict(PRICE, priceValidUntil=date)) == 895
    assert read_money.unit_price({"priceSpecification": [dict(SPEC, validThrough="2099-01-01")]}) == 895


@pytest.mark.parametrize("bad", [
    dict(PRICE, priceSpecification=[SPEC, SPEC]), dict(PRICE, priceSpecification=dict(SPEC, price="7")),
    dict(PRICE, priceSpecification=dict(SPEC, priceType="https://schema.org/StrikethroughPrice", price="6")),
    dict(PRICE, priceSpecification=dict(SPEC, priceType="SalePrice")),
    dict(PRICE, priceSpecification=dict(SPEC, validThrough="2000-01-01")),
    dict(PRICE, priceSpecification=dict(SPEC, priceCurrency="EUR")),
    dict(PRICE, priceSpecification=dict(SPEC, eligibleQuantity=5)),
    dict(PRICE, priceSpecification=dict(SPEC, validForMemberTier="club")),
    dict(PRICE, priceSpecification=dict(SPEC, valueAddedTaxIncluded=True), valueAddedTaxIncluded=False),
    {"priceSpecification": dict(SPEC, valueAddedTaxIncluded="false")},
    {"priceSpecification": dict(SPEC, priceType="https://schema.org/ListPrice")},
    dict(PRICE, priceValidUntil="2000-01-01T00:00:00Z"), dict(PRICE, priceValidUntil="2099-02-29"),
    dict(PRICE, pricecurrency="EUR"), dict(PRICE, validFrom="2099-12-31"), dict(PRICE, eligibleRegion="CA"),
    dict(PRICE, currency="EUR"), dict(PRICE, price_currency="CAD"), dict(PRICE, unitText="per ounce"),
    dict(PRICE, Price="12.00"), dict(PRICE, priceSpecification=SPEC, price_unit="kg"),
    dict(PRICE, priceSpecification=SPEC, reference_quantity=10),
    dict(PRICE, priceSpecification=SPEC, priceCurrency="USD", PriceCurrency="CAD"),
    dict(PRICE, price="8.959"), dict(PRICE, price="8e1"), dict(PRICE, price=True), dict(PRICE, price="0"),
])
def test_reject_ambiguous_tier_currency_and_time(bad):
    with pytest.raises(VerificationError, match="price_unverified"):
        read_money.unit_price(bad)


URL = "https://store.example/cup_p/abc-01.htm"
ALIAS = "https://store.example/product_p/abc-01.htm"
LEGACY = f"""
<meta property="og:type" content="product"><meta property="og:url" content="{ALIAS}">
<meta property="og:title" content="Store | Sample Mug">
<div itemscope itemtype="http://schema.org/Product">
<form name="MainForm" id="vCSS_mainform" action="/ProductDetails.php?ProductCode=ABC-01" method="POST">
<span itemprop="name">Sample Mug</span><img id="product_photo" itemprop="image" src="/v/vspfiles/photos/ABC-01-2T.jpg">
<div itemprop="offers" itemscope itemtype="http://schema.org/Offer">
<meta itemprop="priceCurrency" content="USD"><span itemprop="price" content="8.95">8.95</span>
<meta itemprop="availability" content="InStock"></div>
<input name="ProductCode" type="hidden" value="ABC-01"></form></div>"""


def test_only_single_product_code_and_literal_confirmed_amount():
    facts = reader.page_facts(LEGACY.encode(), URL, "ABC-01")
    assert facts == reader.Facts("Sample Mug", "ABC-01", 895, True, (), "ABC-01", aliases=(ALIAS,))
    with pytest.raises(ValueError):
        links._page_item(LEGACY.encode(), URL, "ABC-01")


@pytest.mark.parametrize("bad", [
    LEGACY.replace(">8.95", ">8.99"), LEGACY.replace("ABC-01-2T", "XYZ-2T"),
    LEGACY.replace("product_p/", "cart/"), LEGACY.replace("USD", "CAD"),
    LEGACY.replace("ProductCode=ABC-01", "ProductCode=ABC-02"), LEGACY.replace("<input", "<input disabled"),
    LEGACY.replace("<input", "<template><input"), LEGACY.replace("</form>", "<select></select></form>"),
    LEGACY.replace("</form>", ""), LEGACY.replace("priceCurrency", "eligibleQuantity"),
    LEGACY.replace("</form>", '<input name="ProductCode" type="hidden" value="ABC-01"></form>'),
    LEGACY.replace("priceCurrency", "priceCurrency referenceQuantity"), LEGACY.replace('itemprop="price"', 'itemprop="lowPrice"'),
    LEGACY.replace("Store | Sample Mug", "Different Product"), LEGACY.replace('itemprop="offers"', 'itemprop="upsell"'),
    LEGACY + '<script type="application/ld+json">{"@type":"Product"}</script>',
])
def test_legacy_contradictions_refused(bad):
    with pytest.raises((ValueError, KeyError)):
        reader.page_facts(bad.encode(), URL, "ABC-01")


UUID = "aaaa0aaa-0000-0000-0000-000000000001"
PARENT = UUID[:-1] + "2"
DETAIL = "https://store.example/products/cup"


def detail_page(inline, *, product_fields=None, variant_fields=None):
    variant = {"id": UUID, "product_id": PARENT, "price": "8.95", "available": True,
               "url": "/products/cup?variant=" + UUID}
    variant.update(variant_fields or {})
    product = {"id": PARENT, "url": "/products/cup", "handle": "cup", "vendor": "Studio",
               "title": "Cup", "available": True, "price": "8.95", "variants": [variant]}
    product.update(product_fields or {})
    props = {"og:type": "product", "og:url": DETAIL, "og:title": "Cup", "product:price:amount": "8.95",
             "product:availability": "in stock", "product:price:currency": "USD",
             "product:retailer_item_id": PARENT if inline else UUID}
    page = f'<link rel="canonical" href="{DETAIL}">' + "".join(
        f'<meta property="{key}" content="{value}">' for key, value in props.items())
    if not inline:
        return page + f'<script type="application/json" id="product-json" data-id="{PARENT}">' + json.dumps(
            {"product": product, "selected": variant}) + "</script>"
    item = {"@type": "Product", "name": "Cup", "offers": {"@type": "Offer", "availability": "InStock", **PRICE}}
    return (page + f'<script type="application/ld+json">{json.dumps(item)}</script>'
            + f'<input type="hidden" name="variant_id" id="selected_variant_id_{PARENT}" value="{UUID}">'
            + """<script>try { $(function() { $('.product-detail-1').product_detail({ product: """
            + json.dumps(product) + " }); }); } catch(e) {}</script>")


@pytest.mark.parametrize("inline", [True, False])
def test_exact_selected_variant_and_parent_id_required(inline):
    raw = detail_page(inline)
    assert reader.page_facts(raw.encode(), DETAIL, UUID) == reader.Facts("Cup", UUID, 895, True, ("Studio",), PARENT)
    for bad in (raw.replace("8.95", "7.00", 1), raw.replace("in stock", "out of stock"),
                raw.replace("?variant=", "?size="), raw.replace('"available": true', '"available": false', 1),
                raw.replace('"product_id":', '"currency":"CAD","product_id":'),
                raw.replace('"product_id":', '"price":0,"product_id":'), raw.replace(PARENT, UUID, 1),
                raw.replace("try {", "// try {") if inline else raw.replace('"selected":', '"default":'),
                raw.replace("Studio", "x", 1).replace('"Cup"', '"Car"', 1)):
        with pytest.raises((ValueError, KeyError)):
            reader.page_facts(bad.encode(), DETAIL, UUID)


@pytest.mark.parametrize("inline", [True, False])
@pytest.mark.parametrize("where", ["product_fields", "variant_fields"])
def test_optional_selection_currency_must_agree_with_explicit_price_evidence(inline, where):
    for key in ("currency", "priceCurrency", "price_currency"):
        raw = detail_page(inline, **{where: {key: "USD"}})
        assert reader.page_facts(raw.encode(), DETAIL, UUID).minor == 895
        for bad in (None, "", "CAD"):
            invalid = detail_page(inline, **{where: {key: bad}})
            with pytest.raises(VerificationError):
                reader.page_facts(invalid.encode(), DETAIL, UUID)
        without_meta = raw.replace('<meta property="product:price:currency" content="USD">', "")
        with pytest.raises(VerificationError):
            reader.page_facts(without_meta.encode(), DETAIL, UUID)
        if inline:
            without_offer_currency = raw.replace(', "priceCurrency": "USD"', "", 1)
            with pytest.raises(VerificationError, match="price_unverified"):
                reader.page_facts(without_offer_currency.encode(), DETAIL, UUID)


def test_initializer_must_end_after_the_one_product_and_match_the_section():
    normal = detail_page(True)
    section = normal.replace("{ product:", '{section_id:"1",product:').replace(
        " }); });", ', initialSlide: 0}, "detail", true); });')
    assert reader.page_facts(section.encode(), DETAIL, UUID).minor == 895
    for bad in (section.replace('section_id:"1"', 'section_id:"2"'),
                section.replace("initialSlide: 0", "initialSlide: 1"),
                normal.replace(" }); });", ', product: {"id": "different"} }); });'),
                normal.replace(" }); });", ', selected_variant_id:"other" }); });'),
                normal.replace(" }); });", " }, true, false); });"),
                normal.replace(" }); });", " ; });")):
        with pytest.raises(VerificationError):
            reader.page_facts(bad.encode(), DETAIL, UUID)


@pytest.mark.parametrize("inline", [True, False])
@pytest.mark.parametrize("where", ["product_fields", "variant_fields"])
def test_variant_and_parent_cannot_qualify_price_for_another_quantity(inline, where):
    tier = {"price": "8.95", "min_quantity": 1}

    def read(fields):
        return reader.page_facts(detail_page(inline, **{where: fields}).encode(), DETAIL, UUID)

    assert read({"wholesale_price": [tier], "min_quantity": 1}).minor == 895
    for fields in ({"min_quantity": 2}, {"min_quantity": True}, {"mixed_wholesale": True},
                   {"eligibleQuantity": 5}, {"unitText": "per ounce"}, {"referenceQuantity": 10}):
        with pytest.raises(VerificationError):
            read(fields)
    for tiers in ([], [tier, tier], [dict(tier, min_quantity=2)], [dict(tier, min_quantity=True)],
                  [dict(tier, price="8.90")], [dict(tier, currency="CAD")], [{"price": 8.95}]):
        with pytest.raises(VerificationError):
            read({"wholesale_price": tiers})


@pytest.mark.asyncio
async def test_secondary_page_and_id_are_seller_checked_before_result(monkeypatch):
    guard = AsyncMock(side_effect=[None, reader.PurchaseRefused("seller_excluded")])
    monkeypatch.setattr(reader.live, "_index_exclusion", guard)
    facts = reader.Facts("Mug", "ABC-01", 895, True, ("Studio",), "ABC", aliases=(ALIAS,), additional_ids=("99",))
    with pytest.raises(reader.PurchaseRefused, match="seller_excluded"):
        await reader._seller("store.example", "/cup_p/abc-01.htm", facts, "US")
    assert [(c.args[1], c.args[2], c.args[3]) for c in guard.await_args_list] == [
        ("/cup_p/abc-01.htm", "ABC-01", "ABC"), ("/product_p/abc-01.htm", "ABC-01", "99")]


@pytest.mark.asyncio
async def test_cached_promo_probe_never_revalidates_required_reads_still_do(monkeypatch):
    monkeypatch.setenv(promotion_preview.FLAG, "1")
    get = AsyncMock(side_effect=[links._Cached(None, None, 1), links._Cached(None, None, 1), (b"live", 2)])
    monkeypatch.setattr(links, "_get", get)
    monkeypatch.setattr(budget, "spend", AsyncMock())
    token = budget.enter("pilot", product_read=True)
    try:
        with promotion_preview.preview(URL):
            assert await promotion_preview.enrich("store.example", "US", "USD", "ABC-01") == {}
        assert get.await_count == 1
        assert await links._read("store.example", "/cup_p/abc-01.htm", "text/html") == (b"live", 2)
        assert get.await_count == 3
    finally:
        budget.leave(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    b"<title>WAF_Denial</title>", b"Access Denied", b"verify you are human", b"request blocked",
    b"<script id='product-json'>{}</script>", b"<form><input type=password></form>",
])
async def test_never_render_challenges_or_partial_items_as_empty_apps(monkeypatch, body):
    monkeypatch.setenv("AGENPAZ_BROWSER_INSPECT_KEY", "x" * 48)
    monkeypatch.delenv("AGENPAZ_BROWSER_OPEN_KEY", raising=False)
    call = AsyncMock()
    monkeypatch.setattr(reader.browser_cart, "_call", call)
    with pytest.raises(ValueError):
        await reader._render_shell(body + b"<script src='/app.js'></script>", "store.example", URL,
                                   "/cup_p/abc-01.htm", None, False)
    call.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_refusal_diagnostic_is_allowlisted_and_precedes_promotion(monkeypatch, caplog):
    from routes import agent_commerce_purchases as route

    monkeypatch.setattr(reader, "enabled", lambda agent: True)
    monkeypatch.setattr(route.door_live_proof, "from_gateway", AsyncMock(return_value=True))
    monkeypatch.setattr(route.a2a_markets, "market_enabled", lambda market: True)
    monkeypatch.setattr(route.live_link, "market_currency", lambda market: "USD")
    exc = reader.PurchaseRefused("row_variant_unverified", "upstream PRIVATE detail")
    exc.verification_reason = "store_response_stale"
    monkeypatch.setattr(reader, "read", AsyncMock(side_effect=exc))
    monkeypatch.setattr(promotion_preview, "enrich", AsyncMock())
    request = SimpleNamespace(headers=SimpleNamespace(getlist=lambda key: [route.agenpaz.VERSION]), state=SimpleNamespace())
    caplog.set_level(logging.INFO, logger=route.__name__)
    with pytest.raises(reader.PurchaseRefused):
        await route._read_product_only(request, SimpleNamespace(agent_id="PRIVATE", purchase_api_key_verified=True),
                                       SimpleNamespace(market_country="US", product_url=URL))
    assert "reason=store_response_stale" in caplog.text and "PRIVATE" not in caplog.text and URL not in caplog.text
    promotion_preview.enrich.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_page_allows_at_most_one_bounded_complete_gzip_stream(monkeypatch):
    import gzip
    import httpx
    from services.payment_orchestration import product_page_observation as pages

    monkeypatch.setattr(pages, "HTML_LIMIT", 64)

    async def read(payload, encoding="gzip"):
        reply = httpx.Response(200, headers={"Content-Encoding": encoding}, stream=httpx.ByteStream(payload))
        return await pages._body(reply)

    body = b"a" * 64
    compressed = gzip.compress(body)
    assert await read(compressed) == await read(body, "identity") == body
    for bad in (compressed + compressed, compressed[:-1], b"truncated", compressed + b"x", gzip.compress(body + b"1")):
        with pytest.raises(VerificationError):
            await read(bad)
    for encoding in ("gzip, gzip", "br", "identity, gzip", "identity"):
        with pytest.raises(VerificationError):
            await read(body + b"x", encoding)


@pytest.mark.asyncio
async def test_cache_retry_preserves_exact_variant(monkeypatch):
    path = "/products/tray?variant=22222222-0000-0000-0000-000000000002"
    monkeypatch.setattr(links, "uncached", lambda: "?nocache=fresh")
    retry = path + "&nocache=fresh"
    get = AsyncMock(side_effect=[links._Cached(None, None, 1, repeat=False), (retry.encode(), 2)])
    monkeypatch.setattr(links, "_get", get)
    monkeypatch.setattr(budget, "spend", AsyncMock())
    token = budget.enter("pilot", product_read=True)
    try:
        assert await links._read("store.example", path, "text/html") == (path.encode(), 2)
        assert [call.args[1] for call in get.await_args_list] == [path, retry]
    finally:
        budget.leave(token)

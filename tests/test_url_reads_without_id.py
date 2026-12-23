"""A link without an item ID, a /products/ page of a store that is not on Shopify, and the checks that prepare shares
with the read. Every store, page and answer here is made up."""
from copy import deepcopy
import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from services.payment_orchestration import product_read as reader, read_form_options, read_own_id, storefront_links as links
from services.payment_orchestration import shopify_link_evidence as live
from services.payment_orchestration.storefront_contract import VerificationError
from services.payment_orchestration.storefront_metadata import cafe24_number
from services.reap_agentic_purchase import PurchaseRefused
from test_product_observations import PANEL, URL as PANEL_URL
from test_read_evidence import DETAIL, LEGACY, URL as LEGACY_URL, UUID, detail_page
from test_read_product_graph import ID, ITEM, OFFER, URL, group, option

HOST = "store.example"
TYPE = '<meta property="og:type" content="product">'
SIZES = '<select name="size"><option value="1">S</option><option value="2">M</option></select>'


def page(*nodes, canonical=URL, extra=""):
    head = f'<link rel="canonical" href="{canonical}">' if canonical else ""
    return (head + extra + "".join(f'<script type="application/ld+json">{json.dumps(n)}</script>' for n in nodes)).encode()


def why(raw, url=URL, wanted=None, currency=None):
    with pytest.raises((ValueError, KeyError, TypeError, AttributeError)) as exc:
        reader.page_facts(raw, url, wanted, currency)
    return getattr(exc.value, "code", "product_metadata_invalid")


def parsed(raw):
    found = reader.Page(URL, None)
    found.feed(raw.decode())
    found.close()
    return found


LISTED = {"@type": "ItemList", "itemListElement": [{"name": "Other"}]}
REVIEW = {"@type": "Product", "@id": URL, "name": ITEM["name"], "url": URL,
          "aggregateRating": {"@type": "AggregateRating", "ratingCount": 8}}
ONE = {"@type": "AggregateOffer", "offerCount": 1, "offers": [dict(OFFER, sku=ID)], "priceCurrency": "USD",
       "lowPrice": "9.95", "highPrice": "9.95"}
NUMBER = "https://www.store.example/product/690"
BARE = NUMBER.replace("www.", "")
PART = {"@type": "Product", "name": "Part", "sku": 690, "url": BARE, "offers": dict(OFFER, url=BARE)}
CAFE = "https://store.example/product/item/123/"
CAFE_EN = CAFE.replace("/product/", "/en/product/")
CAFE_ITEM = {"@context": "https://schema.org", "@type": "Product", "@id": CAFE + "#product", "name": "Example", "url": CAFE,
             "brand": {"@type": "Brand", "name": "Maker"}, "sku": "cafe24_shop_1_123", "offers": dict(OFFER, url=CAFE)}
CAFE_TAGS = ('<meta property="product:productId" content="123">'
             '<meta property="product:retailer_item_id" content="123">')

# The page, its address and the one ID that it states.
PAGES = {
    "a list of suggestions beside the product": (page(LISTED, ITEM, extra=TYPE), URL, ID),
    "reviews under a second product object": (page(REVIEW, ITEM), URL, ID),
    "a price range over one item": (page(dict(ITEM, offers=ONE)), URL, ID),
    "an offer type in lower case": (page(dict(ITEM, offers=dict(OFFER, **{"@type": "offer"}))), URL, ID),
    "a language in the address": (page(ITEM), URL.replace("/shoes/", "/en/shoes/"), ID),
    "a shop number and a language": (page(CAFE_ITEM, canonical=CAFE, extra=CAFE_TAGS), CAFE_EN, "123"),
    "a product code in the address": (LEGACY.encode(), LEGACY_URL, "ABC-01"),
    "a number in the address and no canonical": (
        page(PART, canonical="", extra=TYPE + f'<meta property="og:url" content="{NUMBER}">'), NUMBER, "690"),
}


# ── one stated ID ────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw, url, item", PAGES.values(), ids=PAGES)
def test_a_link_without_an_id_reads_the_item_that_its_exact_id_reads(raw, url, item):
    exact, bare = (reader.page_facts(raw, url, wanted) for wanted in (item, None))
    assert bare == exact and bare.item == item
    # The same page with an open choice names only the store's default.
    form = f'<form action="/cart/add" method="post">{SIZES}</form>'.encode()
    assert why(raw + form, url) == "product_ambiguous"


def test_a_panel_without_structured_data_reads_its_printed_code():
    exact, bare = (reader.page_facts(PANEL.encode(), PANEL_URL, wanted, "USD") for wanted in ("A-02", None))
    assert bare == exact and bare.item == "A-02"
    for control in ('<select name="option[5]"><option value="1">S</option></select>', '<input type="radio" name="option[5]" value="1">',
                    '<input name="option[5]">', '<select></select>'):
        choice = PANEL.replace('<div id="product">', '<div id="product">' + control)
        assert choice != PANEL
        for wanted in ("A-02", None):
            why(choice.encode(), PANEL_URL, wanted, "USD")
    for code in ("", "A 02", "0"):
        why(PANEL.replace("A-02", code).encode(), PANEL_URL, None, "USD")


def ranged(**changes):
    return dict(ITEM, offers=dict(ONE, **changes))


TWO = [dict(OFFER, sku=ID), dict(OFFER, sku="8", price="11")]
SELECTED = URL + "?sku=" + ID
REFUSED = {
    # The offer that is listed is not the only item, or nothing says that it is.
    "two items": page(ranged(offerCount=2, offers=TWO, highPrice="11")),
    "two items, one listed": page(ranged(offerCount=2)),
    "one item by count, two listed": page(ranged(offers=TWO)),
    "a count in words": page(ranged(offerCount="1")),
    "a count that is true": page(ranged(offerCount=True)),
    "no count": page(dict(ITEM, offers={k: v for k, v in ONE.items() if k != "offerCount"})),
    # The address names the store's default item.
    "the canonical address selects": page({**ITEM, "@id": SELECTED, "url": SELECTED, "offers": dict(OFFER, url=SELECTED)},
                                          canonical=SELECTED),
    "the offer's address selects": page(LISTED, dict(ITEM, offers=dict(OFFER, url=SELECTED)), extra=TYPE),
    "the listed offer's address selects": page(ranged(offers=[dict(OFFER, sku=ID, url=SELECTED)])),
    # One of a group.
    "a variant of a group": page(LISTED, dict(ITEM, isVariantOf={"@type": "ProductGroup", "name": "Shoes"}), extra=TYPE),
    "a group beside the product": page(ITEM, {"@type": "ProductGroup", "name": "Shoes"}),
    "a group ID": page(LISTED, dict(ITEM, inProductGroupWithID="parent"), extra=TYPE),
    "a group ID in the listed offer": page(ranged(offers=[dict(OFFER, sku=ID, inProductGroupWithID="parent")])),
    "a group tag": page(LISTED, ITEM, extra=TYPE + '<meta property="product:item_group_id" content="parent">'),
    "two products": page(LISTED, ITEM, dict(ITEM, **{"@id": URL + "#b", "sku": "8"}), extra=TYPE),
    "another ID in the offer": page(LISTED, dict(ITEM, offers=dict(OFFER, sku="8")), extra=TYPE),
    "no ID": page(LISTED, {k: v for k, v in ITEM.items() if k != "sku"}, extra=TYPE),
    "a UUID": page(LISTED, dict(ITEM, sku=UUID), extra=TYPE),
}


@pytest.mark.parametrize("raw", REFUSED.values(), ids=REFUSED)
def test_a_page_that_may_sell_another_item_gives_no_id(raw):
    why(raw)
    assert read_own_id.find(parsed(raw)) is None


def test_a_store_form_with_its_own_product_id_keeps_its_reader():
    from test_read_choices import BC, bigcommerce
    found = reader.Page(BC, None)
    found.feed(bigcommerce().decode())
    assert found.ids and read_own_id.find(found) is None
    # So does a store that lists its items by its own numbers.
    found = parsed(page(ITEM))
    assert read_own_id.find(found) == ID
    found.contexts = ["7"]
    assert read_own_id.find(found) is None


def test_only_a_script_can_state_that_there_are_options():
    said = "var has_option = 'T';"
    assert read_form_options.asks(f"<script>{said}</script>".encode())
    for text in (f"<p>{said}</p>", f"<script></script>{said}", "<script>var has_option = 'F';</script>",
                 "<script>var no_has_option2 = 'T';</script>"):
        assert not read_form_options.asks(text.encode())


def test_the_id_changes_no_other_check():
    for change in ({"price": "0"}, {"priceCurrency": "EUR"}, {"availability": "Unknown"}, {"minPrice": "1"}):
        broken = page(LISTED, dict(ITEM, offers=dict(ITEM["offers"], **change)), extra=TYPE)
        assert why(broken) and why(broken, wanted=ID)
    # What an exact read refuses keeps the reason that the link had before.
    listing = page(LISTED, ITEM, {"@type": "CollectionPage"}, extra=TYPE)
    with pytest.raises(ValueError) as exc:
        parsed(listing).extract()
    assert why(listing) == getattr(exc.value, "code", "product_metadata_invalid")
    priced = page(LISTED, dict(ITEM, offers=dict(ITEM["offers"], price="0")), extra=TYPE)
    assert (why(priced), why(priced, wanted=ID)) == ("product_metadata_invalid", "price_unverified")
    assert why(detail_page(True).encode(), DETAIL) and reader.page_facts(detail_page(True).encode(), DETAIL, UUID)


def test_a_page_that_was_read_without_an_id_is_read_the_same_way(monkeypatch):
    calls = []
    real = reader.Page.extract
    monkeypatch.setattr(reader.Page, "extract", lambda self: calls.append(self.wanted) or real(self))
    assert reader.page_facts(page(ITEM), URL, None).item == ID and calls == [None]
    calls.clear()
    assert reader.page_facts(page(REVIEW, ITEM), URL, None).item == ID and calls == [None, ID]
    calls.clear()
    assert len(reader.page_facts(page(group()), URL, None).variants) == 2
    cartel = dict(ITEM, sku="parent", offers=[option("7", "1"), option(ID, "9.95")])
    assert len(reader.page_facts(page(cartel, extra='<meta name="generator" content="Big Cartel">'), URL, None).variants) == 2


# ── /products/ on a store that is not on Shopify ─────────────────────────────────────────────────────────────────

SHARED = f"https://{HOST}/products/blue-shoe"
GONE = [200, 301, 302, 400, 401, 403, 404, 405, 410, 422]
OUTAGE = [408, 425, 429, 430, 500, 502, 503, 504]


@pytest.fixture
def answer(monkeypatch):
    """The store's own answer to our Shopify question, over the real transport code."""
    state = SimpleNamespace(status=404, headers={}, body="<html></html>", asked=0)

    def reply(request):
        state.asked += 1
        return httpx.Response(state.status, headers=state.headers, text=state.body)

    async def metered(host, read, seconds, units=1):
        return await read(lambda: None)

    monkeypatch.setattr(live, "_PinnedTransport", lambda *a: httpx.MockTransport(reply))
    monkeypatch.setattr(live.pinned_fetch, "resolve_public_addresses", AsyncMock(return_value=["93.184.215.14"]))
    monkeypatch.setattr(live.pinned_fetch, "refused_lb_ip_digests", lambda: set())
    monkeypatch.setattr(live, "_public_host", lambda *a, **k: True)
    monkeypatch.setattr(live, "any_item", lambda: True)
    monkeypatch.setattr(links.store_fetch_budget, "metered", metered)
    return state


async def asked(dynamic=True):
    with pytest.raises(PurchaseRefused) as exc:
        await live._fetch(live.PublicHost(HOST, dynamic), None, "blue-shoe", "US" if dynamic else None)
    return exc.value


@pytest.mark.parametrize("status", GONE)
async def test_an_answer_without_a_sign_of_shopify_is_told_apart(answer, status):
    answer.status = status
    exc = await asked()
    assert isinstance(exc, live.StorefrontApiAbsent if status == 404 else live.StorefrontNotShopify)
    assert getattr(exc, "denied", None) == (None if status == 404 else status in (401, 403))
    # Whoever does not look for it sees the refusal that this always was.
    assert exc.reason == "row_variant_unverified"
    assert getattr(exc, "verification_reason", None) == (None if status == 404 else "store_response_invalid")
    for headers in ({"X-Shopify-API-Version": "2020-01"}, {"X-Shopify-Stage": "production"}, {"X-ShopId": "1"},
                    {"Powered-By": "Shopify"}, {"Server-Timing": "x", "X-Sorting-Hat-ShopId": "1", "x-shardid": "2"}):
        answer.headers = headers
        exc = await asked()
        assert not isinstance(exc, live.StorefrontNotShopify)
        assert isinstance(exc, live.StorefrontApiAbsent) == (status == 404 and "X-Shopify-API-Version" not in headers)


@pytest.mark.parametrize("status", OUTAGE)
async def test_an_outage_or_a_limit_says_nothing_about_the_platform(answer, status):
    answer.status = status
    exc = await asked()
    assert type(exc) is PurchaseRefused and exc.verification_reason == "store_response_invalid"


async def test_a_challenge_or_a_listed_store_says_nothing_either(answer):
    answer.status, answer.headers = 403, {"CF-Mitigated": "challenge"}
    assert type(await asked()) is PurchaseRefused
    answer.headers = {}
    assert type(await asked(dynamic=False)) is PurchaseRefused


SHOP_SIGNS = ['<script src="https://cdn.shopify.com/s/files/app.js"></script>', '<img src="/cdn/shop/files/a.png">',
              '<script>Shopify.shop = "x";</script>', '<link href="https://x.myshopify.com">',
              '<div id="shopify-section-header"></div>', '<script id="shopify-digital-wallet"></script>']


@pytest.fixture
def read(answer, monkeypatch):
    url = SHARED
    body = page(dict(ITEM, **{"@id": url, "url": url, "offers": dict(OFFER, url=url)}), canonical=url)
    state = SimpleNamespace(answer=answer, page=AsyncMock(return_value=SimpleNamespace(body=body, currency=None, cached_at=None)),
                            body=body)
    monkeypatch.setattr(reader, "_catalog", AsyncMock(return_value=None))
    monkeypatch.setattr(reader.pages, "read_html", state.page)

    async def observe(wanted=None, path="/products/blue-shoe"):
        return await reader._observe(HOST, f"https://{HOST}{path}", path, wanted, "US", "USD")

    async def reason(*args, **kwargs):
        with pytest.raises((PurchaseRefused, ValueError)) as exc:
            await observe(*args, **kwargs)
        return getattr(exc.value, "verification_reason", None) or getattr(exc.value, "code", None)

    state.observe, state.reason = observe, reason
    return state


@pytest.mark.parametrize("status", GONE)
async def test_the_page_is_read_when_it_shows_no_sign_of_shopify_either(read, status):
    read.answer.status = status
    facts, source = await read.observe()
    assert (facts.item, facts.minor, source) == (ID, 995, "structured_page")
    read.page.assert_awaited_once_with(HOST, "/products/blue-shoe")


@pytest.mark.parametrize("sign", SHOP_SIGNS)
async def test_a_page_with_a_sign_of_shopify_keeps_the_refusal(read, sign):
    read.answer.status = 403
    read.page.return_value.body = read.body + sign.encode()
    assert await read.reason() == "store_response_invalid"
    # A plain 404 was always enough, whatever the page still holds.
    read.answer.status = 404
    assert (await read.observe())[0].item == ID


async def test_a_trailing_slash_was_never_shopifys_own_address(read):
    url = SHARED + "/"
    body = page(dict(ITEM, **{"@id": url, "url": url, "offers": dict(OFFER, url=url)}), canonical=url, extra=SHOP_SIGNS[0])
    read.page.return_value.body = body
    for read.answer.status in (403, 200, 404):
        assert (await read.observe(path="/products/blue-shoe/"))[0].item == ID


@pytest.mark.parametrize("status", OUTAGE)
async def test_an_outage_never_reaches_the_page(read, status):
    read.answer.status = status
    assert await read.reason() == "store_response_invalid"
    read.page.assert_not_awaited()


async def test_a_page_that_prepare_would_not_open_is_not_read(read):
    read.answer.status = 403
    assert await read.reason(path="/products/basket") == "store_response_invalid"
    read.page.assert_not_awaited()


async def test_a_weak_answer_never_starts_the_renderer(read, monkeypatch):
    render = AsyncMock(return_value=reader.Facts("Tray", "15", 125, True, ("Garden",)))
    monkeypatch.setattr(reader, "_render_shell", render)
    monkeypatch.setenv("AGENPAZ_BROWSER_INSPECT_KEY", "x")
    read.page.return_value.body = b'<div id="root"></div><script src="/app.js"></script>'
    for status, absent in ((403, False), (404, True)):
        read.answer.status = status
        await read.observe()
        assert render.await_args.args[-1] is absent


STRUCTURED = dict(ITEM, **{"@context": "https://schema.org", "@id": SHARED, "url": SHARED, "offers": dict(
    OFFER, url=SHARED, checkoutPageURLTemplate=f"https://{HOST}/cart?sku={{id}}")})


@pytest.fixture
def prepare(answer, monkeypatch):
    from routes import agent_commerce_purchases as routes

    monkeypatch.setenv("AGENPAZ_STRUCTURED_LINK_ENABLED", "1")
    monkeypatch.delenv("AGENPAZ_BROWSER_CART_MODE", raising=False)
    monkeypatch.setattr(links, "_require_evidence_storage", AsyncMock())
    monkeypatch.setattr(links.policy, "require_seller", AsyncMock())
    monkeypatch.setattr(live, "_index_exclusion", AsyncMock())
    get = AsyncMock(return_value=(page(STRUCTURED, canonical=SHARED), int(time.time())))
    monkeypatch.setattr(links, "_get", get)
    miss = {405: live.StorefrontNotShopify(), 403: live.StorefrontNotShopify(denied=True),
            404: live.StorefrontApiAbsent("row_variant_unverified")}

    async def run(status, variant=None):
        req = SimpleNamespace(product_url=SHARED, variant_id=variant, quantity=1)
        return await routes._page_proof(req, HOST, HOST, discover=variant is None, absent_since=time.monotonic(),
                                        miss=miss[status])
    return SimpleNamespace(run=run, get=get)


@pytest.mark.parametrize("variant", [None, ID])
async def test_prepare_takes_the_page_under_the_same_rule_and_never_after_a_denial(prepare, variant):
    for status in (405, 404):
        chosen = await prepare.run(status, variant)
        assert (chosen.variant_id, chosen.unit_minor, chosen.platform) == (ID, 995, "structured")
    prepare.get.return_value = (page(STRUCTURED, canonical=SHARED, extra=SHOP_SIGNS[0]), int(time.time()))
    assert (await prepare.run(404, variant)).unit_minor == 995
    with pytest.raises(PurchaseRefused) as exc:
        await prepare.run(405, variant)
    assert exc.value.verification_reason == "store_response_invalid"
    prepare.get.reset_mock()
    prepare.get.return_value = (page(STRUCTURED, canonical=SHARED), int(time.time()))
    with pytest.raises(PurchaseRefused) as exc:
        await prepare.run(403, variant)
    assert exc.value.verification_reason == "store_response_invalid"
    prepare.get.assert_not_awaited()


async def test_prepare_never_renders_after_a_weak_answer(prepare, monkeypatch):
    monkeypatch.setenv("AGENPAZ_BROWSER_CART_MODE", "portable")
    render = AsyncMock(return_value=ID)
    monkeypatch.setattr(links.browser_cart, "discover_product", render)
    prepare.get.return_value = (b'<div id="root"></div><script src="/app.js"></script>', int(time.time()))
    for status, expected in ((405, {}), (404, {"api_absent": True})):
        with pytest.raises(PurchaseRefused):
            await prepare.run(status)
        assert render.await_args.kwargs == expected


async def test_prepare_does_not_pick_the_default_of_an_open_choice(prepare):
    from test_read_choices import OWN
    for extra in (f'<form action="/cart/add">{SIZES}</form>', OWN["vtex buttons"], OWN["cafe24 script"]):
        prepare.get.return_value = (page(STRUCTURED, canonical=SHARED, extra=extra), int(time.time()))
        with pytest.raises(PurchaseRefused) as exc:
            await prepare.run(404)
        assert exc.value.verification_reason == "product_ambiguous"
        # The buyer's own choice is the item, whatever else the page offers.
        assert (await prepare.run(404, ID)).variant_id == ID


async def test_the_prepare_route_hands_the_weak_answer_on(answer, monkeypatch):
    from routes import agent_commerce_purchases as routes

    proof = AsyncMock(side_effect=PurchaseRefused("stop"))
    monkeypatch.setattr(routes, "_page_proof", proof)
    monkeypatch.setattr(links, "page_enabled", lambda: True)
    for miss in (live.StorefrontNotShopify(), live.StorefrontApiAbsent("row_variant_unverified")):
        monkeypatch.setattr(live, "discover_options", AsyncMock(side_effect=miss))
        monkeypatch.setattr(live, "select_unseen", AsyncMock(side_effect=miss))
        for name, args in ROUTES.items():
            proof.reset_mock()
            with pytest.raises(PurchaseRefused, match="stop"):
                await args(routes, monkeypatch)
            assert proof.await_args.kwargs["miss"] is miss, name


def _native(variant):
    async def call(routes, monkeypatch):
        req = SimpleNamespace(product_url=SHARED, variant_id=variant, quantity=1, market_country="US")
        monkeypatch.setattr(routes, "_link_prepare_enabled", lambda agent: True)
        monkeypatch.setattr(live, "link_source", lambda *a, **k: live.PublicHost(HOST, True))
        return await routes._native_link(req, SimpleNamespace(agent_id="agent"), HOST, HOST, "US", dynamic=True,
                                         one_variant=False)
    return call


ROUTES = {"exact": _native("123"), "sku": _native(ID)}


# ── the checks that prepare shares with the read ─────────────────────────────────────────────────────────────────

SPEC = {"@type": "UnitPriceSpecification", "price": "9.95", "priceCurrency": "USD"}
LIST_PRICE, CROSSED = ("https://schema.org/" + k for k in ("ListPrice", "StrikethroughPrice"))
NO_CURRENCY = {k: v for k, v in OFFER.items() if k != "priceCurrency"}
PRICES = {
    "the same price again": dict(OFFER, priceSpecification=SPEC),
    "a higher crossed-out price": dict(OFFER, priceSpecification=dict(SPEC, price="99.00", priceType=CROSSED)),
    "a list price in the other spelling": dict(NO_CURRENCY, pricecurrency="USD",
                                               priceSpecification=dict(SPEC, priceType=LIST_PRICE)),
    "a price with an end date": {**{k: v for k, v in OFFER.items() if k not in ("price", "priceCurrency")},
                                 "priceSpecification": dict(SPEC, validThrough="2199-01-01")},
}
BAD_PRICES = {
    "another price": dict(OFFER, priceSpecification=dict(SPEC, price="9.90")),
    "a crossed-out price that is lower": dict(OFFER, priceSpecification=dict(SPEC, price="9.00", priceType=CROSSED)),
    "a sale price": dict(OFFER, priceSpecification=dict(SPEC, price="9.00", priceType="https://schema.org/SalePrice")),
    "another currency": dict(OFFER, priceSpecification=dict(SPEC, priceCurrency="CAD")),
    "a price for ten": dict(OFFER, priceSpecification=dict(SPEC, eligibleQuantity=10)),
    "a member price": dict(OFFER, priceSpecification=SPEC, validForMemberTier="gold"),
    "an ended price": {**PRICES["a price with an end date"], "priceSpecification": dict(SPEC, validThrough="2020-01-01")},
    "two prices": dict(OFFER, priceSpecification=[SPEC, SPEC]),
    "nothing": dict(OFFER, price="0", priceSpecification=dict(SPEC, price="0")),
}


def prepared(offer, **changes):
    item = deepcopy(dict(STRUCTURED, **changes))
    item["offers"] = dict(offer, url=SHARED, checkoutPageURLTemplate=f"https://{HOST}/cart?sku={{id}}")
    return links._page_item(page(item, canonical=SHARED), SHARED, ID)


@pytest.mark.parametrize("offer", PRICES.values(), ids=PRICES)
def test_prepare_takes_a_price_that_the_read_takes(offer):
    assert prepared(offer)[3] == 995 == reader.page_facts(page(dict(ITEM, offers=offer)), URL, ID).minor


@pytest.mark.parametrize("offer", BAD_PRICES.values(), ids=BAD_PRICES)
def test_prepare_takes_no_price_that_another_amount_or_condition_contradicts(offer):
    with pytest.raises(VerificationError, match="price_unverified|product_ambiguous"):
        prepared(offer)


def test_the_strict_price_check_still_comes_first(monkeypatch):
    from services.payment_orchestration import read_money
    second = []
    monkeypatch.setattr(read_money, "unit_price", lambda offer: second.append(offer) or 1)
    assert prepared(OFFER)[3] == 995 and not second
    assert prepared(PRICES["the same price again"])[3] == 1 and len(second) == 1


def test_a_product_without_a_brand_is_read_and_not_sold(caplog):
    nameless = {k: v for k, v in STRUCTURED.items() if k != "brand"}
    assert reader.page_facts(page(nameless, canonical=SHARED), SHARED, ID).brands == ()
    with caplog.at_level(logging.WARNING), pytest.raises(VerificationError, match="product_metadata_invalid"):
        links._page_item(page(nameless, canonical=SHARED), SHARED, ID)
    assert [r.getMessage() for r in caplog.records] == ["agent_purchases: product_data missing=brand"]


def test_prepare_takes_the_shop_number_that_the_read_answers_with():
    form = ('<form action="/exec/front/order/basket" method="post"><input type="hidden" name="product_no" value="123">'
            '</form>')
    raw = page(CAFE_ITEM, canonical=CAFE, extra=CAFE_TAGS)
    assert reader.page_facts(raw, CAFE, None).item == links._discovered_id(raw, CAFE, False) == "123"

    def ends(body, variant):
        with pytest.raises(VerificationError) as exc:
            links._page_item(body, CAFE, variant)
        return exc.value.code
    # The cart is the next question, for either name of the item.
    assert ends(raw, "123") == ends(raw, "cafe24_shop_1_123") == ends(raw + form.encode(), "123") == "checkout_unverified"
    for tags, item in ((CAFE_TAGS.replace("123", "124"), CAFE_ITEM), (CAFE_TAGS.replace("123", "124", 1), CAFE_ITEM),
                       (CAFE_TAGS.replace('id" content="123', 'id" content="124'), CAFE_ITEM), (CAFE_TAGS * 2, CAFE_ITEM), ("", CAFE_ITEM), (CAFE_TAGS, dict(CAFE_ITEM, sku="cafe24_shop_1_1234")),
                       (CAFE_TAGS, dict(CAFE_ITEM, sku="shop_1_123"))):
        assert ends(page(item, canonical=CAFE, extra=tags), "123") == "variant_mismatch"
    assert ends(raw, "124") == "variant_mismatch"
    # The address has to end in the number, and the number has to be one.
    tags = {"product:productId": ["123"], "product:retailer_item_id": ["123"]}
    assert cafe24_number(tags, "/product/item/123/", "cafe24_shop_1_123") == "123"
    for path in ("/product/item/1123/", "/product/item/", "/product/123/item"):
        assert cafe24_number(tags, path, "cafe24_shop_1_123") is None
    for number in ("0123", "abc", ".*", ""):
        tags = {"product:productId": [number], "product:retailer_item_id": [number]}
        assert cafe24_number(tags, "/product/item/" + number, "cafe24_shop_1_" + number) is None


# ── what production can see ──────────────────────────────────────────────────────────────────────────────────────

async def test_a_refused_store_answer_is_logged_with_its_status_and_nothing_of_the_store(answer, caplog):
    answer.status, answer.headers, answer.body = 503, {"X-Note": "secret-header"}, "secret-body"
    with caplog.at_level(logging.WARNING):
        await asked()
    assert [r.getMessage() for r in caplog.records if "agent_purchases" in r.getMessage()] == [
        "agent_purchases: store_read source=shopify status=503 reason=store_response_invalid"]
    caplog.clear()
    answer.status = 404
    with caplog.at_level(logging.WARNING):
        await asked()  # A store on another platform is no fault.
    assert not [r for r in caplog.records if "agent_purchases" in r.getMessage()]
    assert HOST not in caplog.text and "secret" not in caplog.text


def ours(caplog):
    return [r.getMessage() for r in caplog.records if "agent_purchases" in r.getMessage()]


async def test_a_refused_page_is_logged_by_the_read_and_by_prepare(answer, caplog, monkeypatch):
    monkeypatch.setattr(links, "_PinnedTransport", live._PinnedTransport)
    monkeypatch.setattr(reader.pages, "_PinnedTransport", live._PinnedTransport)
    answer.status, answer.body = 403, "secret-body"
    with caplog.at_level(logging.WARNING):
        with pytest.raises(VerificationError):
            await links._get(HOST, "/item/secret-item", "text/html", lambda: None)
        with pytest.raises(VerificationError):
            await links._get(HOST, "/wp-json/wc/store/v1/products/7", "application/json", lambda: None)
        with pytest.raises(VerificationError):
            await reader.pages.read_html(HOST, "/item/secret-item")
    assert ours(caplog) == [
        "agent_purchases: store_read source=page status=403 reason=store_response_invalid",
        "agent_purchases: store_read source=woocommerce status=403 reason=store_response_invalid",
        "agent_purchases: read_page stage=status status=403 reason=store_response_invalid"]
    assert HOST not in caplog.text and "secret" not in caplog.text


@pytest.mark.parametrize("raw, field", [
    (page(canonical=SHARED), "product"),
    (page({**STRUCTURED, "offers": {k: v for k, v in STRUCTURED["offers"].items() if k != "availability"}}, canonical=SHARED),
     "availability"),
    (page({k: v for k, v in STRUCTURED.items() if k not in ("name", "brand")}, canonical=SHARED), "name,brand"),
])
def test_missing_product_data_is_named(raw, field, caplog):
    with caplog.at_level(logging.WARNING), pytest.raises(VerificationError, match="product_metadata_invalid"):
        links._page_item(raw, SHARED, ID)
    assert ours(caplog) == ["agent_purchases: product_data missing=" + field]


async def test_a_refused_read_is_logged_where_production_shows_it(caplog, monkeypatch):
    from routes import agent_commerce_purchases as routes

    monkeypatch.setattr(routes.product_read, "enabled", lambda agent: True)
    monkeypatch.setattr(routes.door_live_proof, "from_gateway", AsyncMock(return_value=True))
    monkeypatch.setattr(routes.a2a_markets, "market_enabled", lambda market: True)
    monkeypatch.setattr(live, "market_currency", lambda market: "USD")
    monkeypatch.setattr(routes.product_read, "read", AsyncMock(side_effect=links.unverified("product_ambiguous")))
    request = SimpleNamespace(state=None, headers=SimpleNamespace(getlist=lambda name: [routes.agenpaz.VERSION]))
    with caplog.at_level(logging.WARNING), pytest.raises(PurchaseRefused):
        await routes._read_product_only(request, SimpleNamespace(agent_id="agent", purchase_api_key_verified=True),
                                        SimpleNamespace(product_url=SHARED, market_country="US"))
    line, = ours(caplog)
    assert line.startswith("agent_purchases: product_read outcome=refused reason=product_ambiguous elapsed_ms=")

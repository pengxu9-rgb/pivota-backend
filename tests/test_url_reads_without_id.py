"""A link without an item ID, a /products/ page of a store that is not on Shopify, and the checks that prepare shares
with the read. Every store, page and answer here is made up."""
from copy import deepcopy
import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import httpx
import pytest

from services.payment_orchestration import product_read as reader, read_own_id, read_script_hints, storefront_links as links
from services.payment_orchestration import shopify_link_evidence as live
from services.payment_orchestration.storefront_contract import VerificationError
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


def asks(raw):
    found = links._Discovery(URL)
    found.feed(raw.decode())
    return found.options.open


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
    # A choice beside the panel, or one that is no form control. The caller's own code is still read.
    beside = '<input type="radio" name="option[5]" value="1"><input type="radio" name="option[5]" value="2">'
    for raw in (PANEL + SIZES.replace("size", "option[5]"), beside + PANEL,
                PANEL.replace('<div id="product">', '<div id="product"><button>S</button><button>M</button>')):
        assert raw != PANEL and why(raw.encode(), PANEL_URL, None, "USD") == "product_ambiguous"
        assert reader.page_facts(raw.encode(), PANEL_URL, "A-02", "USD") == exact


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
    "children": page(LISTED, dict(ITEM, children=[{"sku": "8"}]), extra=TYPE),
    "a product with variants": page(LISTED, dict(ITEM, hasVariant=[{"sku": "8"}]), extra=TYPE),
    "a product that varies": page(LISTED, dict(ITEM, variesBy="size"), extra=TYPE),
    "a group ID": page(LISTED, dict(ITEM, inProductGroupWithID="parent"), extra=TYPE),
    "a group ID in the listed offer": page(ranged(offers=[dict(OFFER, sku=ID, inProductGroupWithID="parent")])),
    "a group tag": page(LISTED, ITEM, extra=TYPE + '<meta property="product:item_group_id" content="parent">'),
    "two products": page(LISTED, ITEM, dict(ITEM, **{"@id": URL + "#b", "sku": "8"}), extra=TYPE),
    "another ID in the offer": page(LISTED, dict(ITEM, offers=dict(OFFER, sku="8")), extra=TYPE),
    "no ID": page(LISTED, {k: v for k, v in ITEM.items() if k != "sku"}, extra=TYPE),
    "a UUID": page(LISTED, dict(ITEM, sku=UUID), extra=TYPE),
}


def beside(extra="", **changes):
    """The item beside a list of suggestions: a page that is read without an ID only by its one stated ID."""
    return page(LISTED, dict(ITEM, **changes), extra=TYPE + extra)


def links_to(name, *values):
    return "".join(f'<a href="/v?pid=1&amp;dwvar_{ID}_{name}={v}">{v}</a>' for v in values)


# Anything that may be a choice, however unsure. The exact ID is read all the same.
HINTS = {
    "salesforce swatches": beside('<ul class="swatches"><li><a href="/v">Red</a></li></ul>'),
    "salesforce addresses": beside(links_to("color", "red", "blue")),
    "a swatch attribute": beside('<div data-swatch-id="1"></div>'),
    "a list outside every form": beside(SIZES),
    "an empty list": beside('<select name="size"></select>'),
    "radio buttons outside every form": beside('<input type="radio" name="size" value="S"><input type="radio" name="size" value="M">'),
    "named buttons": beside('<button class="size-btn">1</button><button class="size-btn">2</button>'),
    "named values in an attribute": beside('<li data-testid="colorOption">1</li><li data-testid="colorOption">2</li>'),
    "salesforce values in a card": beside('<div class="product-tile"><b data-attr-value="1"></b><b data-attr-value="2"></b></div>'),
    "vtex values in a card": beside('<div class="vtex-product-summary-2-x-element"><b class="x-skuSelectorItem--1"></b><b class="x-skuSelectorItem--2"></b></div>'),
    "vtex buttons without names": beside('<div class="vtex-product-summary-2-x-element"><b class="x-skuSelectorItem"></b><b class="x-skuSelectorItem"></b></div>'),
    "size letters": beside("<button>S</button><button> M </button>"),
    "size words": beside("<li>Small</li><li>Large</li>"),
    "a drawn list": beside('<button data-hook="dropdown-base" aria-haspopup="listbox">Select</button>'),
    "drawn radio buttons": beside('<div role="radiogroup" aria-label="Fit"></div>'),
    "a marked control outside every form": beside('<div data-product-attribute="set-radio"></div>'),
    "plain buttons": beside('<button type="button" class="h-10 border">38</button><button type="button" class="h-10 border">39</button>'),
    "plain buttons of two volumes": beside("<button>50 ml</button><button>100 ml</button>"),
    "plain buttons named by their label": beside('<button aria-label="Rose"></button><button aria-label="Mint"></button>'),
    "plain buttons named by their picture": beside('<button><img alt="Rose"></button><button><img alt="Mint"></button>'),
    "packs": beside('<button aria-pressed="false">1 Pack</button><button>3 Pack Save 10%</button><button>6 Pack Save 20%</button>'),
    "packs to buy": beside("<button>Buy 1</button><button>Buy 2, get 1 free</button>"),
    "ways to grind": beside("<button>Whole bean</button><button>Filter</button>"),
    "flavors with common words": beside("<button>Vanilla</button><button>Cookies &amp; Cream</button>"),
    "wraps": beside("<button>Framed</button><button>Gallery wrap</button>"),
    "loads": beside("<button>Top load</button><button>Front load</button>"),
    "months": beside("<button>0-3 months</button><button>3-6 months</button>"),
    "long pressed buttons": beside('<button aria-pressed="true">Queen 60 x 80 in. Medium Firm $1,299.00 In stock</button>'
                                   '<button aria-pressed="false">King 76 x 80 in. Medium Firm $1,499.00 In stock</button>'),
    "numbers as links": beside('<a href="#">38</a><a href=" # ">39</a>'),
    "numbers as links to a script": beside('<a href="JavaScript:pick(1)">50 ml</a><a href="javascript:pick(2)">100 ml</a>'),
    "links in clicked lines": beside('<li onclick="p(1)"><a href="#">Red</a></li><li onclick="p(2)"><a href="#">Blue</a></li>'),
    "numbers in one clicked list": beside('<div onclick="p(event)"><a href="#">38</a><a href="#">39</a></div>'),
    "links in drawn buttons": beside('<div role="button"><a href="javascript:;">Oak</a></div><div role="button"><a href="#">Ash</a></div>'),
    "pressed links": beside('<a href="#" aria-pressed="true">Red</a><a href="#" aria-pressed="false">Blue</a>'),
    "checked dots as links": beside('<a href="#" aria-checked="true"></a><a href="#" aria-checked="false"></a>'),
    "a button in a button": beside('<button>38<button>39</button></button>'),
    "colors as links": beside('<a href="#" onclick="pick(1)">Rose</a><a href="#" onclick="pick(2)">Mint</a>'),
    "colors as links to a script": beside('<a href="javascript:pick(1)">Rose</a><a href="javascript:pick(2)">Mint</a>'),
    "buttons with a preview": beside('<button class="color-preview">Rose</button><button class="color-preview">Mint</button>'),
    "links that a script handles": beside('<a onclick="pick(1)">Rose</a><a onclick="pick(2)">Mint</a>'),
    "drawn buttons with a part first": beside('<div role="button"><div></div>38</div><div role="button"><div></div>39</div>'),
    "input buttons": beside('<input type="button" value="EU 38"><input type="button" value="EU 39">'),
    "colored dots": beside('<span aria-checked="true"></span><span aria-checked="false"></span>'),
    "drawn buttons": beside('<div role="button"><div>Rose</div></div><div role="button"><div>Mint</div> x</div>'),
    "clicked lines": beside('<ul><li onclick="pick(1)">Rose</li><li onclick="pick(2)">Mint</li></ul>'),
    "clicked pictures": beside('<img onclick="pick(1)" alt="Rose"><img onclick="pick(2)" alt="Mint">'),
    "a button that is never closed": beside('<div role="button">Rose<button>Mint</button><button>Sand</button>'),
    "a named control": beside('<div class="size-selector__list"><a>38</a></div>'),
    "values of a control": beside('<li data-size="38">38</li><li data-size="39">39</li>'),
    "IDs of variants": beside('<a data-variant-id="1">38</a><a data-variant-id="2">39</a>'),
    "its own address with a color": beside(f'<a href="{urlsplit(URL).path}?color=red">Red</a>'),
    "a query alone": beside('<a href="?color=red">Red</a>'),
    "its own full address with an option": beside(f'<a href="{URL}/?option=1&amp;utm_source=a">Red</a>'),
    "a list named only by a common word": beside('<select name="code"><option value="1">A</option><option value="2">B</option></select>'),
    "a legend": beside("<fieldset><legend>Size</legend></fieldset>"),
    "a label": beside("<label>Choose a <b>pattern</b></label>"),
    "a labelled group": beside('<fieldset aria-label="Select your fit"></fieldset>'),
    "a button that opens the sizes": beside('<button aria-expanded="false">Color: <b>Red</b></button>'),
    "the language of a book": beside('<select name="language"><option value="1">English</option><option value="2">French</option></select>'),
    "the year of a car": beside('<input type="radio" name="year" value="1"><input type="radio" name="year" value="2">'),
    "sizes in one text": beside(size="S, M, L"),
    "a bundle": beside('<input type="checkbox" name="bundle_option[3][1]" value="1">'),
    "a hidden choice": beside('<input type="hidden" name="productOptions[]" value="1">'),
    "sizes in the data": beside(size=["S", "M"]),
    "colors in the data": beside(color=["Red", "Blue"]),
    "models in the data": beside(model=[{"@type": "ProductModel"}, {"@type": "ProductModel"}]),
    "two values of one property": beside(additionalProperty=[{"name": "Size", "value": "S"}, {"name": "Size", "value": "M"}]),
    "a list of its own colors": page({"@type": "ItemList", "itemListElement": [{"url": URL + "?color=red"}]}, ITEM, extra=TYPE),
    "a group tag with the same ID": beside(f'<meta property="product:item_group_id" content="{ID}">'),
}


@pytest.mark.parametrize("raw", HINTS.values(), ids=HINTS)
def test_any_hint_of_a_choice_gives_no_id(raw):
    why(raw)
    assert read_own_id.find(parsed(raw)) is None
    assert reader.page_facts(raw, URL, ID).item == ID


@pytest.mark.parametrize("raw", [
    beside(links_to("color", "red") + links_to("size", "S") + links_to("color", "red", "")),
    beside('<select name="sort_by"><option value="1">New</option><option value="2">Price</option></select>'),
    beside('<select name="country"><option value="US">US</option><option value="CA">CA</option></select>'),
    beside('<input type="radio" name="rating" value="1"><input type="radio" name="rating" value="2">'),
    beside('<input role="listbox" aria-label="Search"><ul role="listbox" id="search-list"></ul>'),
    beside('<button aria-haspopup="listbox" aria-label="Currency">USD</button><ul role="listbox" aria-label="Country"></ul>'),
    beside(f'<a href="{urlsplit(URL).path}?action=review&amp;utm_source=x">Review</a><a href="?sort_by=new">New</a><a href="http://[?a=1">x</a>'),
    beside(f'<a href="{URL}#reviews">Reviews</a><a href="/shoes/other?color=red">Another</a>'),
    beside('<button>Rose</button><button> rose </button>'),
    beside('<a href="#">Facebook</a><a href="#">Instagram</a><a href="#top"></a><a name="38"></a><a href="/x">38</a><a href="/y">39</a>'),
    beside(''.join(f"<button>{words}</button>" for words in (
        "0 item(s) - $0.00", "$0.00", "Cart (0)", "Back to top", "Pre-Order", "Order now", "Quick look", "Go to slide 2", "Slide 1",
        "Slide 2", "1 of 3", "2 of 3", "3 items", "Buy it now", "Rose"))),
    beside('<button aria-expanded="false">Size &amp; Fit</button><label>Pick up in store</label><button aria-expanded="true">Fragrance</button>'),
    beside('<a href="?add-to-cart=456">Add</a><a href="?sort%0Aby=new">New</a>'),
    beside('<a>Shop</a><a>Brands</a><a href="" onclick="show()">0 reviews</a><a href="" onclick="show()">4.5 stars</a><button>Rose</button>'),
    beside("<button><i></i></button><button><svg></svg></button><button>Rose</button>"),
    beside("<button>Your account</button><button>Site search</button><button>Order frequency</button><button>Category</button>"),
    beside("<label>I would like to get news about new colors, sizes and styles in the shop's monthly email</label>"),
    beside('<ul><li class="attribute-values">Cotton</li><li class="attribute-values">Blue</li></ul>'),
    beside('<select name="code" id="lang-selector"><option value="en">English</option><option value="de">German</option></select>'
           '<select name="code" id="currency-selector"><option value="USD">USD</option><option value="EUR">EUR</option></select>'),
    beside('<label>Email</label><label>Select a country</label><legend>Gift message</legend>'),
    beside('<button>' + "A long text that is no value of any option at all" + '</button><button>Rose</button>'),
    beside('<input aria-haspopup="listbox" placeholder="Find">'),
    beside('<button class="size-btn">1</button>'),
    # The same button for a phone and for a desk.
    beside('<b data-attr-value="1"></b><b data-attr-value="1"></b>'),
    beside('<b class="x-skuSelectorItem x-skuSelectorItem--1 x-skuSelectorItem--selected"></b><b class="x-skuSelectorItem--1"></b>'),
    beside("<p>S</p><p>s</p><p>A small shoe</p><p>Medium heat, large pan</p>"),
    beside("<script>S</script><script>M</script>"),
    beside(size=["S"], color="Red", additionalProperty=[{"name": "Size", "value": "S"}, {"name": "Color", "value": "Red"}]),
    page({"@type": "ItemList", "itemListElement": [{"url": URL}, {"url": URL + "-2?color=red"}]}, ITEM, extra=TYPE),
], ids=range(29))
def test_what_asks_something_else_leaves_the_one_id(raw):
    assert reader.page_facts(raw, URL, None) == reader.page_facts(raw, URL, ID)


# What the pages of common platforms have around a product, as I know their own themes. None of it is a choice.
AROUND = {
    "opencart": '<form action="/currency"><button class="btn btn-link dropdown-toggle">$ Currency</button>'
                '<button class="currency-select btn" name="EUR">Euro</button><button class="currency-select btn" name="GBP">Pound</button></form>'
                '<button class="btn language-select" name="en-gb">English</button><button class="btn language-select" name="de-DE">Deutsch</button>'
                '<div id="search"><input name="search"><button class="btn btn-default btn-lg"><i class="fa"></i></button></div>'
                '<div id="cart"><button data-toggle="dropdown">0 item(s) - $0.00</button></div>'
                '<button title="Add to Wish List" onclick="a()"><i></i></button><button title="Compare this Product" onclick="b()"></button>'
                '<ul><li><a data-toggle="tab" href="#tab-description">Description</a></li></ul>'
                '<label class="control-label" for="input-quantity">Qty</label><button id="button-cart">Add to Cart</button>'
                '<label class="control-label">Your Name</label><label class="control-label">Your Review</label>'
                'Bad <input type="radio" name="rating" value="1"><input type="radio" name="rating" value="2"> Good'
                '<button id="button-review">Continue</button>',
    "magento": '<div class="switcher language" id="switcher-language"><div class="action toggle switcher-trigger" role="button">English</div>'
               '<ul class="dropdown switcher-dropdown"><li class="view-fr switcher-option"><a href="/stores">French</a></li></ul></div>'
               '<span class="action nav-toggle">Toggle Nav</span><button class="action search" title="Search">Search</button>'
               '<div class="product-options-bottom"><button title="Add to Cart" class="action primary tocart">Add to Cart</button></div>'
               '<button class="data item title" role="tab">Ingredients</button><button class="data item title" role="tab">Warranty</button>'
               '<button class="action subscribe primary" title="Subscribe">Subscribe</button>',
    "zen cart": '<form name="currencies_form"><select name="currency"><option value="USD">US</option><option value="EUR">Euro</option></select></form>'
                '<form name="cart_quantity" action="/x?action=add_product"><input name="cart_quantity" value="1">'
                '<input type="image" src="/add.gif" alt="Add to Cart"></form><input type="submit" value="Search">'
                '<form name="sidebox"><select name="manufacturers_id"><option value="">Please Select</option></select></form>',
    "salesforce": '<button class="navbar-toggler" aria-label="Toggle navigation"><span></span></button>'
                  '<button type="submit" name="search-button" aria-label="Submit search keywords"></button>'
                  '<select class="quantity-select custom-select" id="quantity-1"><option value="1">1</option><option value="2">2</option></select>'
                  '<button class="add-to-cart btn">Add to Cart</button><button class="slick-dot">1</button><button class="slick-dot">2</button>'
                  '<button class="btn" aria-expanded="false">Ingredients</button><button class="btn" aria-expanded="false">Warranty</button>'
                  '<button class="affirm btn">Yes</button><button class="decline btn">No</button>',
}


@pytest.mark.parametrize("around", AROUND.values(), ids=AROUND)
def test_the_page_around_a_product_is_no_choice(around):
    raw = beside(around)
    assert reader.page_facts(raw, URL, None) == reader.page_facts(raw, URL, ID)


def script(text, kind=""):
    return f"<script{kind}>{text}</script>"


def state(value):
    return script(json.dumps(value), ' id="__NEXT_DATA__" type="application/json"')


GALLERY = '<div role="tablist" aria-label="Choose {}"><button role="tab"></button></div>'
MENU = '<li class="nav{}" onclick="go(this);"><a href="{}">9 in x 12 in</a></li><li class="nav" onclick="go(this);"><a href="{}">6 in x 6 in</a></li>'
HELP = '<p class="displaynone">Product will be automatically added below when you {}.</p><div>Product <b>List</b></div>'
STEPS = '<img class="{0}Up" onclick="n(1)" alt="up"><img class="{0}Down" onclick="n(-1)" alt="down">'
PART = '<button class="{0}">Products</button><button class="{0}">Company</button>'
ROUTES = '"checkout\\/cart\\/updateitemoptions":["cart","estimate"],"wishlist\\/index\\/updateItemOptions":["wishlist","cart"]'
BADGES = [{"specificationName": "Frozen", "displayValue": "SPECIFICATION_NAME", "visibleWhen": "Frozen"},
          {"specificationName": "Fresh", "displayValue": "SPECIFICATION_NAME", "visibleWhen": "Fresh"}]


def reviews(prompt, *values, name=""):
    return (f'<label><div>Newest</div><select{name}><option disabled="" value="">{prompt}</option>'
            + "".join(f'<option value="{v}">{v}</option>' for v in values) + "</select></label>")


ORDER, STARS = ("Date:desc", "Date:asc", "Rating:desc"), "012345"
TILE = ('<div class="product" data-skus="[1,2]" data-sku="{}"><div class="product-tile"><a href="{}"><img alt="Mug"></a>'
        '<div class="color-swatches"><a href="/p/mug-5.html?dwvar_5_color=red">Red</a><a href="/p/mug-5.html?dwvar_5_color=blue">Blue</a></div>'
        '<button>S</button><button>M</button><label>Choose a size</label></div></div>')
TILES = TILE.format(5, "/p/mug-5.html") + TILE.format(6, "/p/mug-6.html")
SUGGESTED = '<div class="recommendations-container invisible"><div><h2>You may also like</h2>{}</div></div>'
LOGIN = '<button class="{0}" data-option="join">Your profile</button><button class="{0}" data-option="mine">My rewards</button>'
WAYS = '<input type="radio" name="delivery-option" value="{}"><input type="radio" name="delivery-option" value="null">'
LANDS = '<select class="xans-element- xans-{}shippingcountrylist"><option value="AF">TO : A</option><option value="AL">TO : B</option></select>'
# What saved pages of single products have, beside a real choice that looks nearly the same.
PAIRS = {
    "a chat on another site": ('<a href="http://chat.example?welcome">Chat</a><a href="//chat.example?a=1">Chat</a>', '<a href="?welcome">Red</a>'),
    "the product on its phone site": ("", f'<a href="https://m.store.example{urlsplit(URL).path}?color=red">Red</a>'),
    "the tabs of a gallery": (GALLERY.format("gallery item to display"), GALLERY.format("size to display")),
    "a gallery that is no tabs": ("", GALLERY.replace(' role="tablist"', "").format("photo to display")),
    "a wrap": ("", GALLERY.format("gallery wrap")),
    "a menu": (MENU.format(" nav_hover", "/s/1.htm", "/s/2.htm"), MENU.format(" nav_hover", "#", "#")),
    "a menu with places on the page": ("", MENU.format("", "#eu38", " #eu39")),
    "a menu with links without an address": ("", MENU.format("", "", "").replace(' href=""', "")),
    "a box with a link in it": ("", MENU.format("", "/s/1.htm", "/s/2.htm").replace("<li", "<div").replace("</li", "</div")),
    "a menu without links": ("", '<li class="nav" onclick="go(1)">38</li><li class="nav" onclick="go(2)">39</li>'),
    "lines with links": ("", MENU.replace('"nav', '"navy').format("", "/s/1.htm", "/s/2.htm")),
    "a help text for every product": (HELP.format("select an option"), HELP.format("select a size")),
    "a help text of another shop": ("", "<p>The price is shown when you select an option.</p>"),
    "one more and one less": (STEPS.format("Quantity") + STEPS.format("x-quantity-"), STEPS.format("Heel")),
    "a word with quantity": ("", STEPS.format("Aquantity")),
    "the names of a footer": (PART.format("x-footer-nav-head") + PART.format("x-main-nav-back") + PART.format("mega-nav"), PART.format("x-footer-navy")),
    "a word with footer": ("", PART.format("xfooter-nav")),
    "a number for support": (f'<b data-sku="{ID}"></b><a data-sku="S_{ID}" href="/Support/x/S_{ID}#faq">Help</a>',
                             f'<b data-sku="{ID}"></b><a data-sku="S_{ID}" href="/x/S_{ID}">Help</a>'),
    "a number beside support": ("", f'<b data-sku="{ID}"></b><a data-sku="S_{ID}" href="/x/support/S_{ID}">Help</a>'),
    "routes": (state({}).replace("{}", "{" + ROUTES + "}"), state({}).replace("{}", "{" + ROUTES.replace("update", "") + "}")),
    "the options of an address": ("", state({"/api/item/1/options": ["a", "b"]})),
    "an update of options": ("", state({"updateItemOptions": ["a", "b"]})),
    "a name that ends like the ways to pay": ("", state({"mytxVariants": {"a": "a", "b": "b"}})),
    "a name that begins like the ways to pay": ("", state({"txVariantsList": [1, 2]})),
    "ways to pay": (state({"txVariants": {"a": "a", "b": "b"}}), state({"taxVariants": {"a": "a", "b": "b"}})),
    "badges": (state({"specificationsOptions": BADGES}), state({"specificationsOptions": [{"specificationName": "Size"}, {"specificationName": "Color"}]})),
    "badges of one kind": ("", state({"specificationsOptions": [{"visibleWhen": "a"}, {"visibleWhen": "b"}]})),
    "badges without a rule": ("", state({"specificationsOptions": [{"displayValue": "a"}, {"displayValue": "b"}]})),
    "badges under another name": ("", state({"specificationOptions": BADGES})),
    "the size of a picture": ('<img size="500px/500px"><img size="1200px/1080px">', '<img size="500/500"><img size="1200/1080">'),
    "the order of the reviews": (reviews("Sort by:", *ORDER), reviews("Order by:", "Each", "Dozen")),
    "the stars of the reviews": (reviews("Filter by:", *STARS), reviews("Filter by:", "Slim", "Wide")),
    "suggested products": (SUGGESTED.format(TILES), TILES),
    "a slider of suggested products": (SUGGESTED.replace("-container", "-slider").format(TILES) + SUGGESTED.replace("-container", "-carousel").format(TILES), TILES),
    "a box that is called so in part": ("", SUGGESTED.replace("-container", "-containers").format(TILES)),
    "suggested products with a link outside of the cards": ("", SUGGESTED.format(TILES.replace('href="/p', 'data-href="/p') + '<a href="/size-guide">Guide</a>')),
    "suggested products in a template that never end": ("", "<template>" + SUGGESTED.format(TILES).replace("</div></div>", "", 1) + "</template>"),
    "suggested products that begin in a template": ("", "<template>" + SUGGESTED.format(TILES).replace("</div></div>", "", 1) + "</template><button>Red</button><button>Blue</button></div></div>"),
    "a set of products": ('<div class="reset-items"></div>', '<div class="product-detail set-item"></div>'),
    "a set of products in another shop": ("", '<div class="xans-element- xans-product xans-product-setproduct"></div>'),
    "a page of a set": ("", '<div class="container product-set-detail"></div>'),
    "a quantity for each item": ('<input name="QTY.A-1"><input name="QTY.A-1"><input name="cart[1][qty]"><input name="cart[2][qty]"><input name="cart_qty[1]"><input name="cart_qty[2]">',
                                 '<input name="QTY.A-1"><input name="QTY.A-2">'),
    "a line of the order for each item": ("", '<input name="cartEntries[0].quantity"><input name="cartEntries[1].quantity">'),
    "files that are sold one by one": ('<input type="checkbox" name="hyperlinks[1]">', '<input type="checkbox" name="links[]" value="1">'),
    "suggested products and a choice": ("", SUGGESTED.format(TILES) + "<button>Red</button><button>Blue</button>"),
    "a choice and suggested products": ("", "<button>Red</button><button>Blue</button>" + SUGGESTED.format(TILES)),
    "a button on each side": ("", "<button>Red" + SUGGESTED.format(TILES) + "</button><button>Blue</button>"),
    "suggested products that never end": ("", SUGGESTED.format(TILES + "<div>")),
    "suggested products with the heading": ("", SUGGESTED.format("<h1>Mug</h1>" + TILES)),
    "suggested products with this one": ("", SUGGESTED.format(TILES + f'<a href="{URL}">Mug</a>')),
    "suggested products without links": ("", SUGGESTED.format(TILES).replace('href="/p', 'data-href="/p')),
    "suggested products that a script opens": ("", SUGGESTED.format(TILES).replace('href="/p', 'href="javascript:/p')),
    "a size that is recommended": ("", SUGGESTED.format(TILES).replace("product-tile", "fit")),
    "recommendations of a size": ("", SUGGESTED.format(TILES).replace('"recomm', '"size-recomm')),
    "data between suggested products": ("", SUGGESTED.format(TILES) + state({"sizes": ["S", "M"]})),
    "the login": (LOGIN.format("js-login-drawer-open"), LOGIN.format("js-login-required").replace("data-option", "data-x")),
    "the login's data": ("", LOGIN.format("js-login-required").replace("Your profile", "").replace("My rewards", "")),
    "items that need a login": ("", '<a class="login-drawer-open" href="/login" data-sku="A-10">Log in</a><a class="login-drawer-open" href="/login" data-sku="A-12">Log in</a>'),
    "drawers of a word": ("", LOGIN.format("xlogin-drawer").replace("data-option", "data-x")),
    "the shop near you": ('<button class="btn-set_store">Set as mine</button><button class="select-store">Pick mine</button>',
                          '<button class="btn-set_storey">Set as mine</button><button class="select-storey">Pick mine</button>'),
    "the key of a missing text": ('<svg role="button" aria-label="button.show"></svg><button>button.hide</button>', "<button>No.5</button><button>No.7</button>"),
    "a button with a key and a value": ("", "<button>button.size 38</button><button>button.size 39</button>"),
    "a part of the menu": ('<div role="menu" aria-label="rugs-by-style"></div>', '<div role="menu" aria-label="style"></div>'),
    "a menu that asks": ("", '<div role="menu" aria-label="Choose by size"></div>'),
    "a group that is a choice": ("", '<div role="group" aria-label="rugs-by-style"></div>'),
    "ways to get it": (WAYS.format("storeId"), WAYS.format("email")),
    "countries around the product": (LANDS.format("layout-"), LANDS.format("product-")),
}


@pytest.mark.parametrize("beside_it, choice", PAIRS.values(), ids=PAIRS)
def test_what_is_beside_a_single_product_is_no_choice_and_what_looks_like_it_is(beside_it, choice):
    raw = beside(beside_it + "<button>Rose</button>")  # One more button would be a choice.
    assert reader.page_facts(raw, URL, None) == reader.page_facts(raw, URL, ID)
    why(beside(choice))
    assert reader.page_facts(beside(choice), URL, ID).item == ID
    why(beside(beside_it + choice))


CARD = '<div class="product-tile"><a href="/p/mug-5.html"><img></a></div>'
SIGNS = {
    "swatch": '<i data-swatch-id="1"></i>',
    "values": '<b data-attr-value="1"></b><b data-attr-value="2"></b>',
    "sizes": "<p>S</p><p>M</p>",
    "buttons": "<button>Slim</button><button>Wide</button>",
    "named": '<i data-color="1"></i><i data-color="2"></i>',
    "text": "<p>Pick your size</p>",
    "": state({"variants": [1, 2]}),
}


@pytest.mark.parametrize("sign, raw", SIGNS.items(), ids=[*SIGNS][:-1] + ["data"])
def test_each_sign_among_suggested_products_counts_as_soon_as_they_may_be_this_one(sign, raw):
    def seen(html):
        hints = parsed(beside(html)).hints
        listed = hints.listed  # Reading one does not change the other, nor the next read.
        return hints.found, listed, hints.found, hints.listed

    data = None if sign else "variants"
    assert seen(SUGGESTED.format(CARD + raw)) == ("", None) * 2
    for html in (SUGGESTED.format("<h1>Mug</h1>" + CARD + raw), SUGGESTED.format(CARD + raw + "<div>"), SUGGESTED.format(raw),
                 SUGGESTED.format(CARD) + raw, raw + SUGGESTED.format(CARD), SUGGESTED.format(CARD) + raw + SUGGESTED.format(CARD),
                 raw + SUGGESTED.format(CARD + "<div>")):
        assert seen(html) == (sign, data) * 2


def test_a_button_ends_where_suggested_products_begin_and_end():
    def buttons(html):
        return parsed(beside(html)).hints.labels

    box = SUGGESTED.format(CARD + "{}")
    assert buttons("<button>Slim" + box.format("") + "</button>") == {"slim"}
    assert buttons(box.format("<button>Slim") + "<button>Rose</button>") == {"rose"}


GROUPED = '<table id="super-product-table">' + "".join(
    f'<tr><td>{n} in.</td><td><input type="number" name="super_group[{n}]" value="0"></td></tr>' for n in (101, 102)) + "</table>"


@pytest.mark.parametrize("nodes", [[ITEM], [LISTED, ITEM]], ids=["alone", "suggestions"])
@pytest.mark.parametrize("around", ["{}", '<form id="product_addtocart_form" action="/checkout/cart/add">{}</form>'], ids=["no form", "form"])
def test_a_table_of_items_with_a_quantity_each_is_a_choice(nodes, around):
    raw = page(*nodes, extra=TYPE + around.format(GROUPED))
    assert why(raw) == "product_ambiguous" and parsed(raw).options.open == "rows"
    assert reader.page_facts(raw, URL, ID).item == ID  # The caller's own ID is no matter of choice.
    one = page(*nodes, extra=TYPE + around.format(GROUPED.replace("[102]", "[101]")))
    assert reader.page_facts(one, URL, None).item == ID


def test_a_line_with_many_links_is_read_at_once():
    for raw in ('<li onclick="x" class="' + "na " * 20_000 + '">' + "<a></a>" * 4000 + "</li>",
                "<b class='" + "login " * 200_000 + "'" + "".join(f" data-option-{n}='1'" for n in range(500)) + "></b>",
                (SUGGESTED.format(CARD) + "<div class='recommendations'></div>") * 4000):
        started = time.process_time()
        assert parsed(beside(raw)).hints.found == ""
        assert time.process_time() - started < 1.5


LISTS = {
    "a word more": reviews("Sort by size", "Slim", "Wide"),
    "a word before": reviews("Pick or sort by", "Slim", "Wide"),
    "more than five stars": reviews("Filter by:", *STARS, "6"),
    "a filter with a word more": reviews("Filter by size", *STARS),
    "a name": reviews("Sort by:", "Slim", "Wide", name=' name="fit"'),
    "another prompt after": reviews("Sort by:", "Slim", "Wide").replace("</select>", '<option value="">Fit</option></select>'),
    "another prompt before": reviews("Fit", "Slim", "Wide").replace("</select>", '<option value="">Sort by:</option></select>'),
    "words after it": '<select><option value="a">Slim</option><option value="b">Wide</option><option value=""></select>Sort by:',
    "words of a value": reviews("", "Slim", "Wide").replace(">Slim<", ">Sort by:<"),
    "words of a value after an open prompt": '<select><option value=""><option value="a">Sort by:<option value="b" label="Wide"></select>',
    "ways that a script fills in": '<select name="delivery-option"></select>',
}


@pytest.mark.parametrize("html", LISTS.values(), ids=LISTS)
def test_a_list_that_only_looks_like_one_of_the_page_is_a_choice(html):
    assert parsed(beside(html)).options.several
    why(beside(html))


def test_the_prompt_of_a_list_does_not_hide_a_choice_in_the_products_form():
    form = '<form class="cart" action="/cart/add">' + reviews("Sort by:", "S", "M") + "</form>"
    assert parsed(beside(form)).options.open == "form"
    # A page that gives its item no ID of its own is asked by the same rule.
    assert parsed(beside(reviews("Sort by:", *ORDER) + reviews("Filter by:", *STARS))).options.open is None
    assert parsed(beside(reviews("Filter by:", "S", "M"))).options.open == "list"


ROWS = [{"id": "a", "size": "S"}, {"id": "b", "size": "M"}]
FLIGHT = json.dumps([1, "5:" + json.dumps({"product": {"variants": [{"id": "a"}, {"id": "b"}]}})])
# What a shop that draws its options in the browser has in its page: the data, and our word for it in the log.
DATA = {
    "variants in the page's state": (state({"product": {"sku": ID, "variants": ROWS}}), "size"),
    "variants without a size": (state({"product": {"sku": ID, "variants": [{"id": "a"}, {"id": "b"}]}}), "variants"),
    "an option and its values": (script('window.__STATE__={"product":{"options":[{"name":"Fit","values":["S","M","L"]}]}}'), "values"),
    "two options": (state({"options": [{"name": "Size"}, {"name": "Color"}]}), "options"),
    "sizes in script code": (script('var product={sizes:["S","M","L"]};'), "sizes"),
    "sizes in a variable": (script("const availableSizes = ['S', 'M'];"), "sizes"),
    "one more after a trailing comma": (script('var a={sizes:["S",],colors:["Red","Blue",]}'), "colors"),
    "a list that goes on in the next script": (script("push([1," + json.dumps('{"skus":[{"a":1') + "])")
                                               + script("push([1," + json.dumps('},{"a":2}]}') + "])"), "skus"),
    "a list that never ends": (script('var a={sizes:["S"'), "sizes"),
    "a name in a string": (script("push(" + json.dumps('{"skus":["Men\'s",{}]}') + ")"), "skus"),
    "a value that holds a bracket": (script('var a={sizes:["S ]", "M"]}'), "sizes"),
    "a value with an escaped quote": (script(json.dumps({"sizes": ['6" ] pan', '8" pan']})), "sizes"),
    "a string inside a script": (script(f"self.__next_f.push({FLIGHT})"), "variants"),
    "a string in a string": (script("push(" + json.dumps(FLIGHT) + ")"), "variants"),
    "a parsed string": (script("""x=JSON.parse('{"skus":[{"id":1,"for":"Men\\'s"},{"id":2}]}')"""), "skus"),
    "quotes as codes": (script(r"x=JSON.parse('\u007B\u0022skus\u0022:\u005B1,2\u005D\u007D')"), "skus"),
    "quotes as entities": (script("{&quot;sizes&quot;:[&quot;S&quot;,&quot;M&quot;]}", ' type="text/x-state"'), "sizes"),
    "an encoded address": (script("x=decodeURIComponent('%7B%22sizes%22%3A%5B%22S%22%2C%22M%22%5D%7D')"), "sizes"),
    "a map of variants": (state({"variations": {"1": {"id": 1}, "2": {"id": 2}}}), "variations"),
    "a query's name": (state({'variants({"first":9})': {"nodes": [{"id": 1}, {"id": 2}], "more": False}}), "variants"),
    "a list in a wrapper": (state({"variants": {"nodes": [{"id": 1}, {"id": 2}]}}), "variants"),
    "a list of edges": (state({"options": {"__typename": "X", "edges": [{"node": 1}, {"node": 2}]}}), "options"),
    "a list of results": (state({"variants": {"results": [1, 2]}}), "variants"),
    "a map in an attribute": ("""<div data-product='{"variants":{"1":{},"2":{}}}'></div>""", "variants"),
    "names and colons as codes": (script(r"x=JSON.parse('\u007b\u0022skus\u0022\u003a\u005b1,2\u005d\u007d')"), "skus"),
    "an inch mark beside other coded data": (script(r'x={"values":["6\u0022","8\u0022"]}') + script("{&quot;a&quot;:1}"), "values"),
    "a list in an escaped wrapper": (script("push(" + json.dumps(json.dumps({"skus": {"data": [1, 2]}})) + ")"), "skus"),
    "names with a coded inch mark": (script(r'x={"values":["6\u0022","8\u0022"]}'), "values"),
    "names with an inch mark as an entity": (script('x={"values":["6&quot; pot","8&quot; pot"]}'), "values"),
    "short entities": (script("{&q;variantOptions&q;:[1,2]}"), "variantoptions"),
    "numbered entities": (script("{&#34;skus&#34;:[1,2]}"), "skus"),
    "a list from a call": (script("var variants = JSON.parse('[1,2]'), a = 1"), "variants"),
    "a frozen list": (script("const colors = Object.freeze(['Red','Blue'])"), "colors"),
    "choices": (state({"choices": [1, 2]}), "choices"),
    "selections": (state({"selections": [1, 2]}), "selections"),
    "combinations": (state({"combinations": {"1": 1, "2": 2}}), "combinations"),
    "keys without quotes": (script("a=[{size:'S'},{size:'M'}]"), "size"),
    "rows in stock": (state({"stock": [{"id": 1, "color": "black"}, {"id": 2, "color": "white"}]}), "color"),
    "rows in small sizes": (state({"stock": [{"id": 1, "size": "xs"}, {"id": 2, "size": "xl"}]}), "size"),
    "a map with other data first": (state({"skus": {"metadata": [], "A": 1}}), "skus"),
    "one more beside the master": (state({"masterVariant": {"id": 1}, "variants": [{"id": 2}]}), "variants"),
    "a call in an attribute": ("""<div x-data="product({variants:[1,2]})"></div>""", "variants"),
    "data as text": ('<div hidden>{"variants":[1,2]}</div>', "variants"),
    "variants of a page's product": (state({"productPageVariants": [1, 2]}), "variants"),
    "a list of variant ids": (state({"variantIds": [11, 12]}), "variantids"),
    "a list of sku ids": (state({"sku_ids": ["a", "b"]}), "sku_ids"),
    "ids in an attribute": ('<div data-variant-ids="[1,2]"></div>', "variant-ids"),
    "a map by id": (state({"variantsById": {"11": {}, "12": {}}}), "variantsbyid"),
    "child products": (state({"childProducts": [{"id": 1}, {"id": 2}]}), "childproducts"),
    "a sku list": (state({"skuList": [1, 2]}), "skulist"),
    "a sku map": (state({"skuMap": {"1": 1, "2": 2}}), "skumap"),
    "sizes of one item": (state({"size": ["38", "39"]}), "size"),
    "rows under another name": (state({"children": [{"id": 1, "color": "Red"}, {"id": 2, "color": "Blue"}]}), "color"),
    "rows with a named color": (state([{"colorName": "Red"}, {"colorName": "Blue"}]), "color"),
    "size words": (state([{"size": "Small"}, {"size": "Large"}]), "size"),
    "a list as a string": (state({"skus": json.dumps([1, 2])}), "skus"),
    "a map with a longer name": (state({"variantsList": {"1": 1, "2": 2}}), "variantslist"),
    "a list of lists": (state({"options": [["S"], ["M"]]}), "options"),
    "a key that starts like a setting": (state({"regionSizes": [1, 2]}), "sizes"),
    **{word: (state({word.title(): [1, 2]}), word) for word in ("flavors", "flavours", "colours", "scents", "shades", "swatches")},
    "another kind of product": (script("var p={type:'variable'}"), "statement"),
    "a statement": (state({"hasVariants": True}), "statement"),
    "a statement that it is no default": (state({"hasOnlyDefaultVariant": False}), "statement"),
    "a count": (state({"variantCount": 12}), "statement"),
    "a kind of product": (state({"type_id": "configurable"}), "statement"),
    "an attribute": ("""<product-form options='[{"name":"Fit","values":["S","M"]}]'></product-form>""", "values"),
    "an attribute of any element": ("""<div data-product_variations=' [{"id":1},{"id":2}]'></div>""", "variations"),
    "an attribute with script code": ("""<div x-data="{ sizes: ['S', 'M'] }"></div>""", "sizes"),
    "an attribute that says it": ('<div data-has-variants="true"></div>', "statement"),
    "an element of the shop's own": ('<size-picker data-product="1"></size-picker>', "hint:element"),
    "an element named for all options": ("<product-options></product-options>", "hint:element"),
    "a heading over an empty box": ('<div class="t">Select size</div><div id="sizes"></div>', "hint:text"),
    "a heading in two parts": ("<p>Choose <b>your</b>\n" + " " * 80 + "<i>color</i></p>", "hint:text"),
    "a heading after a long text": ("<p>" + "Our products are made with care. " * 9 + "</p><p>Pick a <b>flavour</b></p>", "hint:text"),
    "a heading with more words": ("<h3>Choose one of the available colors</h3>", "hint:text"),
    "a heading for any option": ("<p>Please select an option</p>", "hint:text"),
}


@pytest.mark.parametrize("raw,word", DATA.values(), ids=DATA)
@pytest.mark.parametrize("nodes", [[LISTED, ITEM], [dict(ITEM, offers=ONE)]], ids=["suggestions", "a range over one"])
def test_options_that_only_a_script_draws_give_no_id(nodes, raw, word, caplog):
    raw = page(*nodes, extra=TYPE + raw)
    with caplog.at_level(logging.WARNING):
        why(raw)
    assert [r.getMessage() for r in caplog.records] == ["agent_purchases: own_item_id withheld=" + (word if ":" in word else "data:" + word)]
    assert reader.page_facts(raw, URL, ID).item == ID  # The caller's own ID is no matter of choice.


@pytest.mark.parametrize("raw", [
    state({"product": {"sku": ID, "variants": [{"id": "a", "size": "S"}], "options": [{"name": "Fit", "values": ["S"]}]}}),
    state({"variants": {"nodes": [{"id": "a"}]}, "skus": {}, "sizes": [], "colors": None, "options": [["a", "b"]]}),
    state({"options": {"nav": "thumbs", "loop": True}, "values": {"a": 1, "b": 2}, "variant": {"id": 1, "sku": 2}}),
    state({"imageSizes": [16, 32, 48], "deviceSizes": [640, 750, 828], "adSizes": ["a", "b"], "sortOptions": ["New", "Price"], "shippingOptions": [1, 2],
           "sizes": [[300, 250], [728, 90]], "size": [300, 250], "filterValues": [1, 2]}),
    script("""img({sizes:["(max-width: 40em) 50vw", "50vw"]}); ad({sizes: [[300,250],[728,90]]}); var optionsets=[1,2]"""),
    script("""var a={variants:["S",]}, b={sizes:[f(1,2)]}, c={sizes:["S, M"]}, d={sizes:['a', ]}"""),
    state({"sizes": ["S\\"], "colors": ["Men's"]}),
    script("push(" + json.dumps(json.dumps({"sizes": ['6", 8" pan'], "skus": ["Men's"]})) + ")"),
    state([{"size": "small"}, {"size": "large"}, {"size": "300x250"}, {"size": "12px"}, {"color": "#fff"}, {"color": "#000"},
           {"color": "rgba(0, 0, 0, 1)"}, {"color": "rgb(1, 1, 1)"}, {"color": "primary"}, {"size": "S"}, {"size": " s "}]),
    state({"variants": {"nodes": [{"id": 1}], "pageInfo": {"next": False}}, "skus": {"a": 1, "data": [1]}, "values": {"edges": []}}),
    script(r'x={"variants":[{"title":"6\u0022 pot, 8 in"}],"skus":["6&quot;, 7"]}'),
    state({"masterVariant": {"id": 1}, "variants": [], "skus": [1]}),
    state({"variantIds": [11], "sku_ids": ["a"], "variantsById": {"11": {"a": 1, "b": 2}}, "childProducts": [{"id": 1, "b": 2}]})
    + '<div data-variant-ids="[1]"></div>',
    state({"pageSizes": [12, 24, 48], "pageSizeOptions": [12, 24], "defaultOptions": [1, 2], "deliveryOptions": [1, 2],
           "selectedOptions": [{"name": "Size"}, {"name": "Color"}], "installmentOptions": [3, 6]}),
    script("a=[{size:'sm',color:'light'},{size:'lg',color:'dark'},{'font-size':'S'},{'x.size':'M'}]"),
    "<size-guide></size-guide><size-chart></size-chart><p class='w-[1,2]'>[1, 2]</p>",
    state({"hasVariants": False, "hasOnlyDefaultVariant": True, "variantCount": 1, "type_id": "simple"}),
    """<div data-options='{"nav":true,"loop":false}' data-variants="1" data-type="simple" style="{"></div>""",
    "<color-scheme-toggle></color-scheme-toggle><sort-options></sort-options><product-form></product-form><resize-panel></resize-panel><p>Size</p>",
    "<p>How to choose the right size</p><button>Choose options</button><p>Select</p><p>a gift</p><p>Pick a day</p>",
    "<p>" + "Select " + "the best of our many products by " * 4 + "color</p>",
    # Data that search engines read has its own checks.
    '<script type="application/ld+json">' + json.dumps({"@type": "Organization", "sizes": ["S", "M"]}) + "</script>",
], ids=range(22))
def test_settings_pictures_and_single_values_in_a_script_leave_the_one_id(raw):
    raw = beside(raw)
    assert reader.page_facts(raw, URL, None) == reader.page_facts(raw, URL, ID)


def test_script_data_is_searched_in_one_pass():
    for text in ("values:[" * 60_000, "values:[" * 900 + "a" * 500_000, "variants" + "\\" * 500_000, "\\" * 500_000 + "u00",
                 '"variants":["' + "\\" * 500_000 + '"', "variants(" * 60_000, 'values:["' + "\\" * 500_000,
                 "a" * 500_000 + "sizes:[1]"):
        started = time.process_time()
        read_script_hints.choice(text)
        assert time.process_time() - started < 1
    # A letter that only looks like one of ours is a name of the shop's.
    assert not read_script_hints.choice('"\u017fizes":[1,2],"\u017fize":"S","\u017fize":"M"')
    # More lists than any shop has count as a choice.
    assert read_script_hints.choice('"values":["a"],' * 60_000) == "values" and not read_script_hints.choice('"values":["a"],' * 600)


def test_prepare_reads_the_page_once(monkeypatch):
    passes = []
    feed = links.HTMLParser.feed
    monkeypatch.setattr(links.HTMLParser, "feed", lambda self, text: passes.append(type(self).__name__) or feed(self, text))
    assert links._discovered_id(page(STRUCTURED, canonical=SHARED), SHARED, False) == ID
    assert passes == ["_Discovery"]


def test_a_long_list_of_broken_addresses_is_read_at_once():
    """Two unclosed patterns in a row must not make the reader start over for each: it stops the whole service."""
    for value in ("?dwvar_a" * 60000, "&dwvar_a" * 60000, "?dwvar_" + "a" * 400000):
        raw = beside(f'<select name="size"><option value="{value}">x</option></select><a class="swatchanchor" href="{value}">x</a>')
        started = time.process_time()
        reader.page_facts(raw, URL, ID)
        why(raw)
        asks(raw)
        assert time.process_time() - started < 5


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
    assert asks(f"<script>{said}</script>".encode())
    assert asks(f"<script>{said}</script><script>has_option = 'F'</script>".encode())
    for text in (f"<p>{said}</p>", f"<script></script>{said}", "<script>var has_option = 'F';</script>",
                 "<script>var no_has_option2 = 'T';</script>"):
        assert not asks(text.encode())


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
GONE = [200, 301, 302, 400, 401, 403, 404, 405, 406, 410, 422, 451]
OUTAGE = [202, 408, 425, 429, 430, 500, 502, 503, 504]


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
    for answer.status, answer.headers in ((403, {"CF-Mitigated": "challenge"}), (405, {"X-Amzn-Waf-Action": "captcha"}),
                                          (200, {"Content-Encoding": "x-other"})):
        assert type(await asked()) is PurchaseRefused
    answer.status, answer.headers = 403, {}
    assert type(await asked()) is live.StorefrontNotShopify
    assert type(await asked(dynamic=False)) is PurchaseRefused


async def test_shopifys_own_words_count_without_its_headers(answer):
    for answer.status, answer.body in ((200, '{"data":{"shop":{"id":"gid://shopify/Shop/1"}}}'),
                                       (400, '{"errors":"[API] Shopify Invalid API version"}'),
                                       (200, " " * 60000 + "Shopify")):
        assert type(await asked()) is PurchaseRefused
    # Only the start of a long answer is read.
    taken = []

    async def long():
        for _ in range(100):
            taken.append(1)
            yield b" " * 8192

    reply = httpx.Response(200, content=long())
    assert await live._elsewhere(reply) and len(taken) < 12

    async def broken():
        yield b"{"
        raise httpx.ReadError("x")

    assert not await live._elsewhere(httpx.Response(200, content=broken()))


SHOP_SIGNS = ['<script>{"id":"gid://shopify/ProductVariant/1"}</script>', '<script src="https://a.shopifysvc.com/x.js"></script>',
              '<img src="https://x.shopifycdn.com/x.png">', '<script>window.ShopifyAnalytics={}</script>',
              '<script src="https://shop.app/pay.js"></script>', '<script src="https://cdn.shopify.com/s/files/app.js"></script>', '<img src="/cdn/shop/files/a.png">',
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


@pytest.mark.parametrize("variant", ["123", ID])
async def test_a_purchase_goes_on_from_a_plain_404_only(answer, variant, monkeypatch):
    from routes import agent_commerce_purchases as routes

    page_proof = AsyncMock(side_effect=PurchaseRefused("the page was asked"))
    monkeypatch.setattr(routes, "_page_proof", page_proof)
    monkeypatch.setattr(routes, "_link_prepare_enabled", lambda agent: True)
    monkeypatch.setattr(links, "page_enabled", lambda: True)
    monkeypatch.setattr(live, "link_source", lambda *a, **k: live.PublicHost(HOST, True))
    monkeypatch.setattr(live, "_known", AsyncMock(return_value=False))

    async def unseen(*, store, variant, **kwargs):
        await live._fetch(store, None, "gid://shopify/ProductVariant/" + variant, None)

    monkeypatch.setattr(live, "select_unseen", unseen)
    req = SimpleNamespace(product_url=SHARED, variant_id=variant, quantity=1, market_country="US")
    for answer.status in GONE + OUTAGE:
        page_proof.reset_mock()
        with pytest.raises(PurchaseRefused) as exc:
            await routes._native_link(req, SimpleNamespace(agent_id="agent"), HOST, HOST, "US", dynamic=True, one_variant=False)
        assert page_proof.await_count == (answer.status == 404), answer.status
        if answer.status != 404:
            assert exc.value.verification_reason == "store_response_invalid"
        # What prepare asks for a link without an ID.
        with pytest.raises(PurchaseRefused) as exc:
            await live.discover_options(HOST, SHARED, "US")
        assert isinstance(exc.value, live.StorefrontApiAbsent) == (answer.status == 404)


# ── the checks that prepare shares with the read ─────────────────────────────────────────────────────────────────

STRUCTURED = dict(ITEM, **{"@context": "https://schema.org", "@id": SHARED, "url": SHARED, "offers": dict(
    OFFER, url=SHARED, checkoutPageURLTemplate=f"https://{HOST}/cart?sku={{id}}")})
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


def test_prepare_does_not_pick_the_default_of_an_open_choice():
    from test_read_choices import OWN
    for extra in ("", '<form action="/cart/add"></form>' + SIZES.replace("size", "state")):  # Not the name of an option.
        assert links._discovered_id(page(STRUCTURED, canonical=SHARED, extra=extra), SHARED, False) == ID
    for extra in (f'<form action="/cart/add">{SIZES}</form>', '<form action="/cart/add"></form>' + SIZES, SIZES, OWN["vtex buttons"], OWN["cafe24 script"], OWN["salesforce swatches"]):
        with pytest.raises(VerificationError, match="product_ambiguous"):
            links._discovered_id(page(STRUCTURED, canonical=SHARED, extra=extra), SHARED, False)
        # The buyer's own choice is the item, whatever else the page offers.
        assert links._page_item(page(STRUCTURED, canonical=SHARED, extra=extra), SHARED, ID)[3] == 995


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


# ── what production can see ──────────────────────────────────────────────────────────────────────────────────────

async def test_a_refused_store_answer_is_logged_with_its_status_and_nothing_of_the_store(answer, caplog):
    answer.status, answer.headers, answer.body = 503, {"X-Note": "secret-header"}, "secret-body"
    with caplog.at_level(logging.WARNING):
        await asked()
    assert [r.getMessage() for r in caplog.records if "agent_purchases" in r.getMessage()] == [
        "agent_purchases: store_read source=shopify status=503 reason=store_response_invalid"]
    caplog.clear()
    answer.status = 405
    with caplog.at_level(logging.WARNING):
        await asked()  # The read may still go on, so the line does not call it a bad answer.
    assert ours(caplog) == ["agent_purchases: store_read source=shopify status=405 reason=not_shopify"]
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

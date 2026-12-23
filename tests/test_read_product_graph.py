"""Synthetic single-response examples. No browser, store or buyer data."""
from copy import deepcopy
from decimal import Decimal
import html
import json

import pytest

from services.payment_orchestration import product_read as reader, storefront_metadata

URL = "https://store.example/shoes/10-blue-shoe.html"
ID = "007"
OFFER = {"@type": "Offer", "price": "9.95", "priceCurrency": "USD", "availability": "InStock"}
ITEM = {"@type": "Product", "@id": URL, "name": "Blue shoe", "sku": ID, "url": URL,
        "brand": {"@type": "Brand", "name": "Example"}, "offers": dict(OFFER, url=URL)}
CANON = f'<link rel="canonical" href="{URL}">'


def parse(*nodes, wanted=ID, url=URL, canonical=URL, extra=""):
    body = f'<link rel="canonical" href="{canonical}">{extra}'
    for node in nodes:
        body += f'<script type="application/ld+json">{json.dumps(node)}</script>'
    return reader.page_facts(body.encode(), url, wanted)


def refused(*args, **kwargs):
    with pytest.raises(ValueError):
        parse(*args, **kwargs)


def test_optional_product_currency_cannot_supply_or_contradict_offer_currency():
    assert parse(ITEM).minor == 995
    corroborated = dict(ITEM, priceCurrency="USD")
    assert parse(corroborated).minor == 995
    for bad in (None, "", "CAD"):
        refused(dict(ITEM, priceCurrency=bad))
        refused(dict(corroborated, offers=dict(OFFER, priceCurrency=bad)))
    no_currency = {key: value for key, value in OFFER.items() if key != "priceCurrency"}
    refused(dict(corroborated, offers=no_currency))
    refused(dict(corroborated, offers=dict(no_currency, priceSpecification={
        "@type": "UnitPriceSpecification", "price": OFFER["price"], "priceCurrency": "USD"})))


def test_identical_urls_and_explicit_empty_variants():
    item = dict(ITEM, hasVariant=[], brand={"@type": "Thing", "name": "Example"})
    og = f'<meta property="og:url" content="{URL}">'
    assert parse(item, extra=CANON + og * 2).brands == ("Example",)
    refused(item, extra=CANON.replace(URL, URL + "x"))
    refused(item, extra=og.replace(URL, URL + "?sku=7"))
    refused(item, extra=og + og.replace(URL, "https://elsewhere.example/"))
    refused(item, extra='<meta property="product:brand" content="Other">')
    refused(dict(item, brand={"@type": "Thing", "name": "Example", "url": URL}))
    for invalid in (None, {}, [ITEM], False, ""):
        refused(dict(item, hasVariant=invalid))
    refused(dict(item, isVariantOf={"@id": "#group"}))


def test_review_annotation_needs_identical_object_and_no_competing_claims():
    review = {"@type": "Product", "@id": URL, "name": ITEM["name"], "url": URL,
              "aggregateRating": {"@type": "AggregateRating", "ratingCount": 8}}
    assert parse(review, ITEM, extra=f'<meta property="og:url" content="{URL}?utm_medium=email">').minor == 995
    refused(ITEM, ITEM)
    assert parse(ITEM, review, wanted=None) == parse(ITEM, review)  # One stated ID takes the place of the caller's.
    refused(ITEM, review, {"@type": "ItemList"})
    for extra in ({"sku": ID}, {"brand": "Other"}, {"offers": OFFER}, {"url": URL + "x"},
                  {"@id": "#wrong"}, {"name": "Blue shirt"}, {"@context": "https://other.example/"}):
        refused(ITEM, {**review, **extra})


def test_canonical_sku_and_locale_are_page_local_and_corroborated():
    target = URL + "?sku=" + ID
    item = dict(ITEM, url=target, offers=dict(OFFER, url=target), productID="parent")
    del item["@id"]
    facts = parse(item, canonical=target)
    assert facts.aliases == (target,) and facts.additional_ids == ("parent",)
    for bad in (URL + "?sku=7", target + "&sku=abc", target + "#extra",
                target.replace("store.", "evil."), URL + "?sku=%30%30%37"):
        refused(item, canonical=bad)
    refused(item, canonical=target, wanted=None)
    refused(dict(item, sku="7"), canonical=target)
    refused(dict(item, offers=dict(OFFER, url=URL)), canonical=target)
    localized = URL.replace("/shoes/", "/en/shoes/")
    lower = dict(ITEM, offers={**OFFER, "@type": "offer"})
    assert parse(lower, url=localized).aliases == (URL,)
    assert parse(lower).minor == 995
    refused(lower, url=localized.replace("/en/", "/ca/"))
    refused({**lower, "@id": localized}, url=localized)
    refused(dict(lower, url=localized), url=localized)
    refused(dict(lower, offers=dict(OFFER, priceCurrency="CAD")), url=localized)
    assert parse(lower, url=localized, wanted=None) == parse(lower, url=localized)
    refused(lower, url=localized, extra=f'<meta property="og:url" content="{localized}">')


def option(sku, price):
    return dict(OFFER, sku=sku, price=price, name="Blue shoe (" + sku + ")", url=URL,
                additionalProperty=[{"@type": "PropertyValue", "propertyID": "item_group_id", "value": "parent"}])


def test_multiple_offers_bind_option_name_price_and_stock_together():
    generator = '<meta name="generator" content="Big Cartel">'
    first = option("7", "1")
    second = dict(option(ID, "9.95"), availability="OutOfStock")
    item = dict(ITEM, sku="parent", offers=[first, second])
    facts = parse(item, extra=generator)
    assert facts.product_id == "parent" and facts.item == ID
    assert facts.title == second["name"] and facts.minor == 995 and not facts.available
    refused(item)
    for wanted in ("parent", "other"):
        refused(item, wanted=wanted, extra=generator)
    refused(item, wanted=None)
    for bad in (second, dict(first, url=URL + "x"), dict(first, additionalProperty=[]), dict(first, seller="Other")):
        refused(dict(item, offers=[bad, second]), extra=generator)
    refused(item, {"@type": "ItemList"}, extra=generator)
    refused(item, extra=generator + '<form method="post" action="/cart.php" data-cart-item-add>'
            '<input type="hidden" name="product_id" value="007"></form>')


def test_aggregate_can_only_confirm_one_complete_child():
    child = dict(OFFER, sku=ID)
    agg = {"@type": "AggregateOffer", "offerCount": 1, "offers": [child],
           "priceCurrency": "USD", "lowPrice": "9.95", "highPrice": "9.95"}
    assert parse(dict(ITEM, offers=agg)).minor == 995
    for fields in ({"offerCount": True}, {"priceCurrency": "EUR"}, {"lowPrice": "9.94"},
                   {"highPrice": "10"}, {"offers": []}, {"offers": [child, child]},
                   {"offers": [dict(child, sku="7")]}, {"offers": [dict(child, price="9.94")]},
                   {"offers": [dict(child, eligibleQuantity=10)]}, {"price": "9.95"}):
        refused(dict(ITEM, offers=dict(agg, **fields)))
    # The count is of every item that the product has, so a link without an ID can mean only this one.
    assert parse(dict(ITEM, offers=agg), wanted=None) == parse(dict(ITEM, offers=agg))
    refused(dict(ITEM, offers=dict(agg, offerCount=2)), wanted=None)


def test_repeated_script_attribute_exception_is_narrow():
    ok = '<script crossorigin src="https://cdn.example/a.js" crossorigin="anonymous"></script>'
    assert parse(ITEM, extra=ok).minor == 995
    for bad in (ok.replace("anonymous", "use-credentials"), ok.replace("src=", 'type="application/ld+json" src='),
                ok.replace("crossorigin ", "src=\"bad\" "), '<script type="text/javascript" type="application/ld+json"></script>',
                '<meta property="og:url" content="other" content="' + URL + '">'):
        refused(ITEM, extra=bad)


def group():
    variants = [{"@type": "Product", "sku": sku, "name": "Blue shoe - " + sku,
                 "url": URL + "?skuId=" + sku, "offers": dict(OFFER, price=price)}
                for sku, price in (("7", "1"), (ID, "9.95"))]
    return {"@type": "ProductGroup", "productGroupID": "parent", "name": "Blue shoe",
            "brand": ITEM["brand"], "url": URL, "hasVariant": variants}


def test_group_selects_unique_child_even_when_not_first():
    root = group()
    facts = parse(root)
    assert facts.product_id == "parent" and facts.item == ID
    assert facts.minor == 995 and facts.aliases == (URL + "?skuId=" + ID,)
    assert facts.brands == ("Example",)
    for wanted in ("parent", "other"):
        refused(root, wanted=wanted)
    for other in (root, ITEM, {"@type": "Offer"}, {"@type": "CollectionPage"},
                  {"@type": "https://schema.org/Product"}, {"@type": ["ItemList"]}):
        refused(root, other)
    for fields in ({"sku": "7"}, {"url": URL + "?skuId=7"}, {"brand": "Other"}, {"seller": "Other"},
                   {"offers": dict(OFFER, sku="7")}, {"offers": dict(OFFER, priceCurrency="EUR")},
                   {"offers": dict(OFFER, url=URL + "?skuId=7")}, {"offers": dict(OFFER, lowPrice="1")},
                   {"offers": dict(OFFER, eligibleQuantity=5)}, {"offers": dict(OFFER, seller="Other")}):
        bad = deepcopy(root)
        bad["hasVariant"][1].update(fields)
        refused(bad)
    refused(root, extra='<meta property="product:price:amount" content="1">'
            '<meta property="product:price:currency" content="USD">')
    refused(root, extra='<meta property="product:availability" content="out of stock">')
    root["variesBy"] = ["https://schema.org/size"]
    root["hasVariant"][1]["size"] = "007"
    assert parse(root).item == ID
    root["hasVariant"][1]["size"] = "7"
    refused(root)


def test_selected_numbered_combination_must_explain_exact_sku_and_attributes():
    root = group()
    route = URL.replace("10-", "10-19-")
    root.update({"@id": URL, "url": route + "#/6-size-small"})
    for child in root["hasVariant"]:
        del child["url"]
    code = "0012345678901"
    root["hasVariant"][1]["gtin13"] = code
    root["hasVariant"][1]["name"] = "Blue shoe - Small"
    attrs = {"1": {"reference": ID, "id_attribute": "6", "ean13": code, "group": "Size", "name": "Small"}}
    data = {"name": "Blue shoe", "link": URL, "reference": "parent", "id_product": 10,
            "id_product_attribute": 19, "attributes": attrs, "price": "$9.95", "price_amount": "9.95",
            "minimal_quantity": "1", "customization_required": False, "availability": "available", "quantity": 2}

    def markup(**updates):
        payload = html.escape(json.dumps(dict(data, **updates)))
        return ('<input name="id_product" value="10">'
                f'<div id="product-details" data-product="{payload}"></div>')

    facts = parse(root, extra=CANON + markup(price_amount=str(Decimal.from_float(9.95))))
    assert facts.product_id == "parent" and facts.additional_ids == ("10",)
    assert facts.aliases == (route,) and facts.minor == 995
    for fields in ({"id_product": 20}, {"id_product_attribute": 15}, {"quantity": 0},
                   {"reference": "other"}, {"minimal_quantity": "2"}, {"price_amount": "9.950001"},
                   {"price": "$9.96"}, {"attributes": {"1": dict(attrs["1"], reference="7")}},
                   {"attributes": {"1": dict(attrs["1"], name="Large")}}):
        refused(root, extra=markup(**fields))
    refused(root, extra=markup() * 2)
    refused(dict(root, url=route + "#/6-size-large"), extra=markup())
    refused(dict(root, url=root["url"].replace("store.example", "evil.example")), extra=markup())


def test_conflicting_currency_seller_and_secondary_scopes_cannot_be_ignored():
    seller = {"@type": "Organization", "url": "https://store.example/"}
    assert parse(dict(ITEM, offers=dict(OFFER, seller=seller))).brands == ("Example",)
    for alt in ({"url": "https://store.example.evil.invalid/"}, {"@id": "https://other.example/#id"},
                {"sameAs": "https://store.example@other.example/"}, {"@type": "Person"}):
        refused(dict(ITEM, offers=dict(OFFER, seller=dict(seller, **alt))))
    refused(dict(ITEM, seller=dict(seller, name="Different"), offers=dict(OFFER, seller=seller)))
    refused(dict(ITEM, price="11.99"))
    refused(ITEM, extra='<meta property="product:price:currency" content="CAD">')
    for prop, value in (("priceCurrency", "EUR"), ("price", "9.50"), ("availability", "SoldOut")):
        refused(ITEM, extra='<div itemscope itemtype="https://schema.org/Product">'
                '<div itemscope itemprop="offers" itemtype="https://schema.org/Offer">'
                f'<meta itemprop="{prop}" content="{value}"></div></div>')


def test_checkout_graph_does_not_accept_read_only_reductions():
    for node in (group(), dict(ITEM, brand={"@type": "Thing", "name": "Example"}),
                 dict(ITEM, offers=[option("A", "1"), option(ID, "9.95")])):
        graph = storefront_metadata.Products(URL)
        graph.add(json.dumps(node))
        with pytest.raises(ValueError):
            graph.read()


def test_secondary_microdata_can_only_veto_a_conflicting_graph():
    micro = (f'<meta property="og:url" content="{URL}">'
             '<div itemscope itemtype="https://schema.org/Product">'
             '<h1 itemprop="name">Blue shoe</h1><meta itemprop="sku" content="007">'
             '<div itemscope itemprop="offers" itemtype="https://schema.org/Offer">'
             '<link itemprop="availability" href="https://schema.org/InStock">'
             '<div itemprop="price" content="9.95"></div>'
             '<meta itemprop="priceCurrency" content="USD"></div></div>')
    assert parse(ITEM, extra=micro).minor == 995
    # Secondary attributes by themselves are insufficient to create facts.
    refused(extra=micro)
    for bad in (micro.replace("007", "7"), micro.replace("InStock", "SoldOut"),
                micro.replace("9.95", "1.95"), micro.replace('content="9.95"', ""),
                micro.replace('itemprop="price" content="9.95"', 'itemprop="price" content="9.945"'),
                micro.replace('<div itemprop="price" content="9.95"></div>',
                              '<span itemprop="price" content="8.95">8.95</span>')):
        refused(ITEM, extra=bad)

"""services/payment_orchestration/live_product_picture: whose picture a store's own answers name. No network, no database.
The purchases that keep and show them: tests/shopify_live_link_cases.py."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from services.payment_orchestration import live_product_picture as pictures

OWN = "https://cdn.example.com/own.jpg?v=1"
MAIN = "https://cdn.example.com/main.jpg?v=2"
URL = "https://shop.example.com/shop/p/serum"
SKU = "SQ1"


@pytest.mark.parametrize("name, size", [
    ("Size", True), ("Pack Size", True), ("Women's Size", True), ("Inseam", True), ("Size: One Size", True),
    ("Shoe size (US)", True), ("Quantity", True),
    ("Color", False), ("Shade", False), ("Size / Color", False), ("Style", False), ("Scent", False), ("Title", False),
    ("Bundle", False), ("Taille", False), ("サイズ", False), ("US", False), ("", False), (None, False),
])
def test_only_a_name_made_of_size_words_is_a_size(name, size):
    assert pictures._names_size(name) is size


@pytest.mark.parametrize("options, variants, only", [
    ([("Size", ["S", "M"])], 2, True),
    ([("Size", ["S", "M"]), ("Inseam", ["30", "32"])], 2, True),
    ([("Size", ["S", "M"]), ("Color", ["Red", "Red"])], 2, True),   # every variant is red
    ([("Size", ["S", "S"]), ("Color", ["Red", "Blue"])], 2, False),
    ([("Size", ["50 ml"])], 1, True),
    ([("Color", ["Red"])], 1, False),                               # one variant that names a colour: maybe not the hero's
    ([], 2, False),
])
def test_size_only(options, variants, only):
    assert pictures._size_only(options, variants) is only


def _product(rows, **changes):
    """`rows`: (picture id, {option: value}) of each variant; variant 100 is the one bought."""
    return {"id": "gid://shopify/Product/7", "handle": "serum", "featuredImage": {"id": "main"},
            "variants": {"pageInfo": {"hasNextPage": False}, "nodes": [
                {"id": f"gid://shopify/ProductVariant/{100 + i}", "image": {"id": image},
                 "selectedOptions": [{"name": k, "value": v} for k, v in options.items()]}
                for i, (image, options) in enumerate(rows)]}, **changes}


def _shows(product, variant="100"):
    return pictures._shopify_picture(product, "7", "serum", variant)


RED_S, RED_M, BLUE_S = ({"Color": c, "Size": s} for c, s in (("Red", "S"), ("Red", "M"), ("Blue", "S")))


@pytest.mark.parametrize("rows, shown", [
    ([("main", RED_S), ("blue", BLUE_S)], True),
    ([("main", RED_S), ("main", RED_M), ("blue", BLUE_S)], True),   # the same look in two sizes
    ([("main", RED_S), ("main", BLUE_S), ("m", RED_M)], False),     # two looks share it
    ([("main", RED_S), ("main", BLUE_S)], False),
    ([("main", RED_S), ("main", RED_M)], True),                     # every variant is red
    ([("own", RED_S), ("main", BLUE_S)], False),                    # not the main one after all
    ([("main", RED_S), ("blue", {"Colour": "Blue"})], False),       # options that do not line up
])
def test_the_main_picture_shows_the_variant_bought(rows, shown):
    assert _shows(_product(rows)) is shown


def test_the_answer_is_read_strictly():
    good = [("main", RED_S), ("blue", BLUE_S)]
    for changes in ({"id": "gid://shopify/Product/8"}, {"handle": "cream"}, {"featuredImage": {"id": None}}):
        assert _shows(_product(good, **changes)) is False
    assert _shows(_product([(None, {"Size": "S"}), (None, {"Size": "M"})], featuredImage={"id": None})) is False
    more = _product(good)
    more["variants"]["pageInfo"]["hasNextPage"] = True
    assert _shows(more) is False
    with pytest.raises(ValueError):
        _shows(_product(good), variant="999")   # not listed: `for_purchase` catches
    without = _product(good)
    without["variants"]["nodes"][1]["image"] = None
    with pytest.raises(TypeError):
        _shows(without)


async def test_a_late_live_read_is_not_followed_by_another(monkeypatch):
    from services.payment_orchestration import shopify_link_evidence

    async def never(*a):
        pytest.fail("read")

    monkeypatch.setattr(shopify_link_evidence, "variant_pictures", never)
    live = SimpleNamespace(image_url=None, main_image_url=MAIN, platform="shopify", started=pictures.time.monotonic() - 3.5)
    assert await pictures.for_purchase(live) is None
    live.image_url = OWN
    assert await pictures.for_purchase(live) == OWN


@pytest.mark.parametrize("image, expected", [
    (OWN, OWN), ([OWN, MAIN], OWN), ({"@type": "ImageObject", "contentUrl": OWN}, OWN), ([{"url": OWN}], OWN),
    ("//cdn.example.com/own.jpg?v=1", OWN), ("http://cdn.example.com/own.jpg?v=1", OWN),
    ("/img/a.png", "https://shop.example.com/img/a.png"),
    ([], None), (None, None), ({}, None), (3, None), ("http://10.0.0.1/a.png", None), ("data:image/png;base64,AA", None),
])
def test_a_page_names_its_picture_in_any_usual_shape(image, expected):
    assert pictures._named(image, URL) == expected


@pytest.mark.parametrize("doc, expected", [
    ({"images": [{"src": OWN}, {"src": MAIN}]}, OWN), ({"images": []}, None), ({}, None), ({"images": [None]}, None),
])
def test_woo(doc, expected):
    assert pictures.woo_picture(json.dumps(doc).encode()) == expected


def _html(ld, *, head="", body=""):
    return (f'<link rel="canonical" href="{URL}">{head}<script type="application/ld+json">{json.dumps(ld)}</script>'
            f"{body}").encode()


def _ld(sku=SKU, offers=None, **more):
    return {"@context": "https://schema.org", "@type": "Product", "name": "Serum", "brand": "B", "sku": sku,
            "offers": offers or {"@type": "Offer", "sku": SKU, "price": "9.00", "priceCurrency": "USD",
                                 "availability": "https://schema.org/InStock"}, **more}


def test_a_page_of_one_product():
    assert pictures.page_picture(_html(_ld(image=OWN)), URL, SKU) == OWN
    assert pictures.page_picture(_html(_ld()), URL, SKU) is None
    assert pictures.page_picture(_html(_ld(image=OWN, sku="PARENT")), URL, SKU) is None  # one option of a parent
    assert pictures.page_picture(b"\xff not a page", URL, SKU) is None


def test_a_bigcommerce_page_may_name_it_in_open_graph_only():
    head = (f'<meta name="generator" content="BigCommerce"><meta property="og:image" content="{OWN}">'
            f'<meta property="og:image" content="{MAIN}">')
    assert pictures.page_picture(_html(_ld(), head=head), URL, SKU) == OWN
    assert pictures.page_picture(_html(_ld(image=MAIN), head=head), URL, SKU) == MAIN


@pytest.mark.parametrize("own, sibling, option, expected", [
    ({"assetUrl": OWN}, None, "Color", OWN),
    (None, {"assetUrl": OWN}, "Size", None),
    (None, None, "Color", None),
    (None, None, "Size", MAIN),
])
def test_a_page_that_lists_its_variants(own, sibling, option, expected):
    rows = [{"id": f"u{i}", "sku": sku, "price": {"currency": "USD", "value": "9.00"}, "qtyInStock": 1, "soldOut": False,
             "unlimited": False, "attributes": {option: value}, **({"mainImage": image} if image else {})}
            for i, (sku, value, image) in enumerate(((SKU, "a", own), ("SQ2", "b", sibling)))]
    context = json.dumps({"product": {"id": "p1", "fullUrl": "/shop/p/serum", "title": "Serum", "soldOut": False,
                                      "onSale": False, "variants": rows}}).replace('"', "&quot;")
    offer = {"@type": "AggregateOffer", "priceCurrency": "USD", "lowPrice": "9.00", "highPrice": "9.00",
             "availability": "InStock", "offerCount": 2}
    body = f'<article data-item-id="p1"><div class="product-detail" data-context="{context}"></div></article>'
    assert pictures.page_picture(_html(_ld(image=MAIN, offers=offer), body=body), URL, SKU) == expected

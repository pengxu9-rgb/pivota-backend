"""Offline Magento grouped products. A child proof alone never authorizes a cart."""
import json

import pytest

from services.payment_orchestration import storefront_links as links
from services.payment_orchestration.storefront_contract import VerificationError


URL = "https://supplies.example/size-options.html"
SMALL = ("000135", "459", "100 mL", "0.99")
LARGE = ("000132", "460", "250 mL", "1.49")


def _page(*children):
    items, rows = [], []
    for sku, key, title, price in children:
        items.append({
            "@type": "Product", "@context": "http://schema.org", "name": "Measure",
            "inProductGroupWithID": "measure", "productID": sku, "sku": sku,
            "brand": {"@type": "Brand", "name": "Ocean"},
            "offers": {"@type": "http://schema.org/Offer", "url": URL, "name": title + " - Ocean",
                       "sku": sku, "price": price, "priceCurrency": "USD", "availability": "InStock"},
        })
        rows.append(f'<tr class="grouped-simple" data-product-id="{key}" data-product-sku="{sku}" '
                    f'data-product-brand="Ocean" data-product-title="{title}"><td>'
                    f'<p class="stock available" data-product-id="{key}"></p>'
                    f'<span id="product-price-{key}" data-product-price="{price}"></span>'
                    f'<input type="number" name="super_group[{key}]" min="0" value="0"></td></tr>')
    props = {"og:url": URL, "og:type": "product.item", "og:title": "Measure",
             "product:retailer_item_id": "measure", "product:availability": "in stock",
             "product:brand": "Ocean", "product:price:currency": "USD", "product:price:amount": children[0][3]}
    metas = ''.join(f'<meta property="{p}" content="{v}">' for p, v in props.items())
    return (f'<link rel="canonical" href="{URL}">' + metas + '<script type="application/ld+json">'
            + json.dumps({"children": items}) + '</script><table id="super-product-table">'
            + ''.join(rows) + '</table>').encode()


def test_exact_sku_uses_selected_child_price_even_when_not_the_minimum():
    raw = _page(SMALL, LARGE)
    for sku, title, cents in [("000135", "100 mL", 99), ("000132", "250 mL", 149)]:
        assert links._page_item(raw, URL, sku, rendered=True) == (
            "render", title + " - Ocean", "Ocean", cents, sku, None)
    for sku in ("135", "459", "measure", "000130"):
        with pytest.raises(VerificationError, match="variant_mismatch"):
            links._page_item(raw, URL, sku, rendered=True)
    with pytest.raises(VerificationError, match="product_ambiguous"):
        links._discovered_id(raw, URL, False)


def test_single_child_may_be_discovered_but_unrelated_cart_controls_are_never_used(monkeypatch):
    raw = _page(("200000", "923", "Wrench", "3.59"))
    assert links._discovered_id(raw, URL, False) == "200000"
    assert links._page_item(raw, URL, "200000", rendered=True)[3] == 359
    monkeypatch.setattr(links, "_cart_plan", lambda *args: pytest.fail("unverified cart fallback"))
    with pytest.raises(VerificationError, match="checkout_unverified"):
        links._page_item(raw + b'<form action="/cart"><input name="id" value="200000"></form>', URL, "200000")


@pytest.mark.parametrize("before,after", [
    ('"sku": "000135"', '"sku": 135'),
    ('"productID": "000135"', '"productID": "000132"'),
    ('"inProductGroupWithID": "measure"', '"inProductGroupWithID": "other"'),
    ('"price": "0.99"', '"price": "0.98"'),
    ('"price": "1.49"', '"price": "1.50"'),
    ('"priceCurrency": "USD"', '"priceCurrency": "CAD"'),
    ('"price": "0.99"', '"price": "0.99", "eligibleQuantity": 12'),
    ('"price": "0.99"', '"price": "0.99", "checkoutPageURLTemplate": "https://supplies.example/cart/000135"'),
    ('"availability": "InStock"', '"availability": "OutOfStock"'),
    ('"url": "' + URL + '"', '"url": "https://other.example/size-options.html"'),
    ('"name": "Ocean"', '"name": "Other brand"'),
    ('content="Ocean"', 'content="Other brand"'),
    ('content="Ocean"', 'content="Ocean"><meta property="og:availability" content="outofstock"'),
    ('content="0.99"', 'content="0.98"'),
    ('data-product-brand="Ocean"', 'data-product-brand="Other brand"'),
    ('data-product-id="460"', 'data-product-id="459"'),
    ('data-product-sku="000132"', 'data-product-sku="000135"'),
    ('data-product-price="0.99"', 'data-product-price="1.49"'),
    ('stock available', 'stock unavailable'),
    ('super_group[459]', 'super_group[460]'),
    ('min="0"', 'disabled min="0"'),
    ('value="0"', 'value="1"'),
    ('value="0"', 'value="2"'),
    ('</table>', ''),
    ('</table>', '</table><table id="super-product-table"></table>'),
    ('</table>', '</table><script type="application/ld+json">{"@type":"ItemList"}</script>'),
    ('</table>', '</table><script type="application/ld+json">{"children":[]}</script>'),
])
def test_rejects_incomplete_or_conflicting_group_evidence(before, after):
    raw = _page(SMALL, LARGE)
    assert before.encode() in raw
    with pytest.raises(VerificationError):
        links._page_item(raw.replace(before.encode(), after.encode(), 1), URL, SMALL[0], rendered=True)


def test_selected_card_refusal_preserved():
    raw = _page(SMALL).replace(b'"price":', b'"acceptedPaymentMethod":"Cash","price":')
    with pytest.raises(links.StoreSide, match="card_not_accepted"):
        links._page_item(raw, URL, SMALL[0], rendered=True)


@pytest.mark.asyncio
async def test_partial_group_is_not_a_renderable_shell(monkeypatch):
    monkeypatch.setattr(links.browser_cart, "strategy", lambda: links.browser_cart.PORTABLE)
    monkeypatch.setattr(links.browser_cart, "inspect_product",
                        lambda *a, **kw: pytest.fail("partial static group reached browser"))
    with pytest.raises(VerificationError, match="product_metadata_invalid"):
        await links._select_page(_page(SMALL).split(b"<table")[0], URL, "supplies.example",
                                 "/size-options.html", SMALL[0], None)

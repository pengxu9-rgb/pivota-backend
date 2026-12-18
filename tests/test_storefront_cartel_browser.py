"""Rendered Big Cartel controls are never usable as ordinary HTML cart plans."""
import json
import time
from unittest.mock import AsyncMock

import pytest

from services.payment_orchestration import cart_forms, storefront_links as links


HOST = "store.example.org"
PATH = "/product/tray"
URL = "https://" + HOST + PATH
# Recalculated independently by tests/guest_browser.node.test.cjs in the gateway.
CONTROL = "e3b117736019f62f3cc166b9572f16a2738e8dc1c4c1968d6f8f0415386b65cb"


def page():
    offer = {"@type": "Offer", "sku": "123", "availability": "InStock", "priceCurrency": "USD", "price": "1.25",
             "url": URL, "additionalProperty": [{"@type": "PropertyValue", "propertyID": "item_group_id", "value": "99"}]}
    item = {"@context": "https://schema.org", "@type": "Product", "name": "Tray", "brand": "Garden",
            "sku": "99", "url": URL, "offers": [offer]}
    return (f'<link rel="canonical" href="{URL}"><meta name="generator" content="Big Cartel">'
            f'<script type="application/ld+json">{json.dumps(item)}</script>'
            '<form method="post" action="/cart"><input type="hidden" name="utf8" value="✓">'
            '<input type="hidden" name="cart[add][id]" value="123">'
            '<input type="number" name="cart[add][quantity]" type="text" value="1">'
            '<button type="submit" name="submit" data-selected-price="1.25">Add to cart</button>'
            f'<script src="/assets/instant-checkout-{"a" * 64}.js"></script></form>')


@pytest.fixture
def inspect_only(monkeypatch):
    monkeypatch.setenv("AGENPAZ_BROWSER_CART_MODE", "portable")
    monkeypatch.setenv("AGENPAZ_GUEST_CART_ENABLED", "1")
    inspect = AsyncMock(return_value=(("browserlink", "Tray", "Garden", 125, "123", CONTROL), int(time.time())))
    monkeypatch.setattr(links.browser_cart, "inspect_product", inspect)
    return inspect


@pytest.mark.parametrize("original", [None, "browserlink"])
async def test_requires_rendered_parent_and_option(inspect_only, original, monkeypatch):
    raw = page().encode()
    with pytest.raises(ValueError):
        cart_forms.parse(raw, HOST, "123")
    with pytest.raises(ValueError):
        links._page_item(raw, URL, "123")
    links._require_fallback(raw, URL, HOST, "123")
    result = await links._select_page(raw, URL, HOST, PATH, "123", original)
    assert result == inspect_only.return_value
    inspect_only.assert_awaited_once_with(HOST, PATH, "123", timeout=3)
    monkeypatch.delenv("AGENPAZ_BROWSER_CART_MODE")
    with pytest.raises(ValueError):
        links._require_fallback(raw, URL, HOST, "123")
    with pytest.raises(ValueError):
        await links._select_page(raw, URL, HOST, PATH, "123", original)
    assert inspect_only.await_count == 1


@pytest.mark.parametrize("old,new", [
    ('value="123"', 'value="321"'), ('value="1"', 'value="2"'), ('"value": "99"', '"value": "98"'),
    ('"brand": "Garden"', '"brand": ""'), ("Big Cartel", "Other"), ('rel="canonical"', 'rel="other"'),
    ('data-selected-price="1.25"', 'data-selected-price="1.26"'), ('/assets/', 'https://elsewhere.org/'),
    ('method="post"', 'method="get"'), ('action="/cart"', 'action="/cart/add"'),
    ("</button>", "</button><button type=submit>Other</button>"),
    ("</form>", '<input type=hidden name="checkout" value="1"></form>'),
    ("</form>", '<script>alert(1)</script></form>'),
])
async def test_wrong_static_control_never_inspects(inspect_only, old, new):
    assert old in page()
    with pytest.raises(ValueError):
        await links._select_page(page().replace(old, new).encode(), URL, HOST, PATH, "123", None)
    inspect_only.assert_not_awaited()


async def test_wrong_rendered_control_is_rejected(inspect_only):
    inspect_only.return_value = (("browserlink", "Tray", "Garden", 125, "123", "0" * 64), int(time.time()))
    with pytest.raises(ValueError, match="checkout_unverified"):
        await links._select_page(page().encode(), URL, HOST, PATH, "123", None)
    inspect_only.assert_awaited_once()

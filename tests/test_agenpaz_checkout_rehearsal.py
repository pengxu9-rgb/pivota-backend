"""No buyer, payment, broker or merchant network. Exercise the real deferred resolvers on fixed data."""
import email.utils
import json
import time
from unittest.mock import AsyncMock
from urllib.parse import parse_qs

import httpx
import pytest

from services.payment_orchestration import browser_cart as bridge, cart_forms, guest_cart, storefront_links as links


HOST = "store.example.org"
PATH = "/product-page/blue-mug"
URL = f"https://{HOST}{PATH}"
CHECKOUT = "/checkout/test_only_session"
IDENTIFIERS = ("PRT-12043", "000135", "188ad7e4-2424-f0d0-9e49-dbe57a2c786c")


def _stored(monkeypatch, selection):
    platform, name, vendor, unit, sku, binding = selection
    store = links.binding_id(platform, HOST, PATH, sku, sku, name, vendor, binding)
    key = guest_cart.live.OTHER_PREFIX + store + ":" + sku
    row = dict(handle=PATH, vendor=vendor, unit_minor=unit, click_id="clk_test_only", currency="USD",
               product_id=sku, variant_id=sku, store_id=store, merchant_id="merch_test", buyer_action_expires_at=None)
    # Only the evidence read and eligibility checks here are synthetic. The resolver still verifies the
    # original item, the product binding and the resulting checkout, then rechecks the evidence.
    monkeypatch.setattr(guest_cart.database, "fetch_one", AsyncMock(return_value=row))
    monkeypatch.setattr(guest_cart.policy, "clear", AsyncMock(return_value=True))
    monkeypatch.setattr(guest_cart.policy, "require_seller", AsyncMock())
    monkeypatch.setattr(guest_cart.live, "_public_host", lambda *a, **k: True)
    monkeypatch.setattr(guest_cart.pinned_fetch, "resolve_public_addresses", AsyncMock(return_value=["93.184.215.14"]))
    monkeypatch.setattr(guest_cart.pinned_fetch, "refused_lb_ip_digests", set)
    return guest_cart.CartRequest("ap_fixture", "worker", key, HOST, URL)


def _cart_json(identifiers):
    data = dict(currency="USD", item_count=1, items_subtotal_price=1250,
                items=[dict(identifiers, quantity=1, final_price=1250)])
    return f'<script type="application/json" id="cart-data">{json.dumps(data)}</script>'.encode()


@pytest.mark.parametrize("sku", IDENTIFIERS)
@pytest.mark.parametrize("cartel", [False, True])
async def test_html_rehearsal(monkeypatch, sku, cartel):
    monkeypatch.setenv("AGENPAZ_GUEST_CART_ENABLED", "1")
    monkeypatch.delenv("AGENPAZ_BROWSER_CART_MODE", raising=False)
    offer = {"@type": "Offer", "price": "12.50", "priceCurrency": "USD",
             "availability": "https://schema.org/InStock", "sku": sku}
    doc = {"@context": "https://schema.org", "@type": "Product", "name": "Mug",
           "brand": {"name": "Mugs"}, "sku": "parent" if cartel else sku, "offers": offer}
    action = "/cart" if cartel else "/cart/add"
    identifier = "cart[add][id]" if cartel else "variantId"
    quantity = "cart[add][quantity]" if cartel else "quantity"
    page = (f'<link rel="canonical" href="{URL}"><script type="application/ld+json">{json.dumps(doc)}</script>'
            f'<form action="{action}" method="post"><input type="hidden" name="{identifier}" value="{sku}">'
            f'<input name="{quantity}" value="1"><button type="submit">Add to cart</button></form>').encode()
    page += b" " * (513 * 1024)  # Above the old cap but bounded to the same size on web and worker.
    actions = []

    async def merchant(request):
        actions.append((request.method, request.url.path))
        assert request.url.host == HOST and "authorization" not in request.headers
        headers = {"Date": email.utils.formatdate(usegmt=True), "Content-Type": "text/html"}
        if request.url.path == PATH:
            return httpx.Response(200, content=page, headers=headers)
        if request.url.path == action:
            assert parse_qs(request.content.decode()) == {identifier: [sku], quantity: ["1"]}
            return httpx.Response(303, headers={**headers, "Location": CHECKOUT, "Set-Cookie": "secret=jar; Path=/"})
        assert request.url.path == CHECKOUT and "cookie" not in request.headers
        return httpx.Response(200, content=_cart_json({"sku": sku}), headers=headers)

    monkeypatch.setattr(guest_cart, "_PinnedTransport", lambda pins: httpx.MockTransport(merchant))
    selection, _ = await links._select_page(page, URL, HOST, PATH, sku, None)
    req = _stored(monkeypatch, selection)
    assert not actions
    assert await guest_cart.resolve(req) == "https://" + HOST + CHECKOUT
    assert actions == [("GET", PATH), ("POST", action), ("GET", CHECKOUT)]
    assert guest_cart.database.fetch_one.await_count == 2


@pytest.mark.parametrize("sku", IDENTIFIERS)
async def test_portable_browser_rehearsal(monkeypatch, sku):
    monkeypatch.setenv("AGENPAZ_BROWSER_CART_MODE", "portable")
    monkeypatch.delenv("AGENPAZ_GUEST_CART_ENABLED", raising=False)
    calls = []

    async def browser(action, body):
        calls.append(action)
        assert body["variant"] == sku and body["host"] == HOST and body["path"] == PATH
        assert body["strategy"] == bridge.PORTABLE
        if action == "inspect":
            assert set(body) == {"host", "path", "variant", "strategy"}
            return dict(name="Mug", brand="Mugs", unit=1250, control="a" * 64, variant=sku, currency="USD",
                        quantity=1, observed=int(time.time()))
        assert action == "open" and set(body) == {"host", "path", "variant", "strategy", "unit", "store", "binding"}
        assert body["unit"] == 1250 and body["store"].startswith(bridge.PORTABLE + ".")
        return {"url": "https://" + HOST + CHECKOUT}

    monkeypatch.setattr(bridge, "_call", browser)
    selection, _ = await links._select_page(b'<script src="/app.js"></script>', URL, HOST, PATH, sku, None)
    req = _stored(monkeypatch, selection)
    assert calls == ["inspect"]
    assert await guest_cart.resolve(req) == "https://" + HOST + CHECKOUT
    assert calls == ["inspect", "open"]
    assert guest_cart.database.fetch_one.await_count == 2


@pytest.mark.parametrize("sku,identifiers", [
    ("000135", {"variant_id": 135}), ("True", {"variant_id": True}), ("None", {"sku": None}),
    ("Case", {"sku": "case"}), ("Case", {"sku": "Case", "variantId": "other"}), ("Case", {}),
])
def test_cart_identity_cannot_be_coerced(sku, identifiers):
    with pytest.raises(ValueError):
        guest_cart._verify_checkout(_cart_json(identifiers), dict(variant_id=sku, unit_minor=1250))


def test_conflicting_cart_fields_fail_closed():
    raw = _cart_json({"sku": "Case"}).replace(b'"sku":', b'"sku":"other","sku":')
    with pytest.raises(ValueError):
        guest_cart._verify_checkout(raw, dict(variant_id="Case", unit_minor=1250))


def test_cart_post_only_accepts_an_exact_add_envelope():
    form = ('<form method="POST" action="/cart"><input name="utf8" value="✓" type="hidden">'
            '<input type="hidden" name="cart[add][id]" value="000135">'
            '<input type="number" name="cart[add][quantity]" type="text" value="1">'
            '<button name="submit" type="submit">Add to cart</button></form>')
    plan = cart_forms.parse(form.encode(), HOST, "000135")
    assert plan.fields == {"utf8": "✓", "cart[add][id]": "000135", "cart[add][quantity]": "1"}
    for old, new in [("POST", "GET"), ("000135", "135"), ("cart[add][id]", "id"),
                     ('value="1"', 'value="2"'), ("cart[add]", "cart[remove]"),
                     ('name="submit"', 'name="submit" value="checkout"'), ("</form>", "<script></script></form>"),
                     ('type="text"', 'type="text" name="extra"'), ('name="utf8"', 'name="pay"'),
                     ('value="✓"', 'value="bad"')]:
        with pytest.raises(ValueError):
            cart_forms.parse(form.replace(old, new).encode(), HOST, "000135")


@pytest.mark.parametrize("sku", IDENTIFIERS)
async def test_opaque_selectors_cannot_reach_native_cart_or_reserved_paths(monkeypatch, sku):
    monkeypatch.setenv("AGENPAZ_BROWSER_CART_MODE", "portable")
    req = _stored(monkeypatch, ("formpost", "Mug", "Mugs", 1250, sku, "/cart/add"))
    with pytest.raises(ValueError):
        await guest_cart._evidence(guest_cart.CartRequest(req.purchase, req.worker, guest_cart.SHOP_PREFIX + "x", HOST, URL))
    call = AsyncMock()
    monkeypatch.setattr(bridge, "_call", call)
    for path in ["/products/example", "/product-page/checkout", "/account", "/catalog/add-to-cart"]:
        with pytest.raises(ValueError):
            await bridge.inspect_product(HOST, path, sku)
    call.assert_not_awaited()

"""Real resolver with an offline storefront transport. No partner, buyer or live cart."""
import email.utils
import json
from urllib.parse import parse_qs

import httpx
import pytest

from services.payment_orchestration import cart_forms, guest_cart as cart, storefront_links as links


HOST = "example.org"
ORIGIN = "https://" + HOST
PATH = "/shop/beauty/serum"
TARGET = "/checkout/session_C5U1ZVaR3kFZ"
OFFER = {"@type": "Offer", "price": "14.50", "priceCurrency": "USD", "availability": "https://schema.org/InStock"}
PRODUCT = {"@context": "https://schema.org", "@type": "Product", "sku": "123", "name": "New Shade",
           "offers": OFFER, "brand": {"name": "Example"}}
FORM = '<form method="post" action="/cart/add"><input type="hidden" name="id" value="123">' \
       '<input name="qty" value="1"><input type="hidden" name="csrf_token" value="rotates"></form>'


def _html(doc):
    return f'<script type="application/ld+json">{json.dumps(doc)}</script>'


def _response(body="", status=200, **headers):
    return httpx.Response(status, text=body, headers={"Content-Type": "text/html",
                          "Date": email.utils.formatdate(usegmt=True), **headers})


@pytest.mark.parametrize("change", [
    ("/cart/add", "https://other.example/cart/add"), ("/cart/add", "/cart/add?next=/checkout"),
    ("123", "124"), ('value="1"', 'value="2"'), ("post", "get"), ("/cart/add", "/checkout/pay"),
    ("</form>", '<input name="id" value="123"></form>'), ("</form>", "<select></select></form>"),
    ("</form>", '<input name="email"></form>'), ("</form>", "</form>" + FORM),
    ("</form>", '<button formaction="/checkout"></button></form>'), ("<form", "<form onsubmit='doIt()'"),
    ("<form", '<base href="https://other.example"><form'), ("</form>", '<input name="agree"></form>'),
])
def test_cart_resolution_rejects_ambiguous_or_unsafe_forms(change):
    with pytest.raises(ValueError):
        cart_forms.parse(FORM.replace(*change).encode(), HOST, "123")


@pytest.mark.parametrize("limits", [
    'min="1.000000000000000000001"', 'max="0.999999999999999999999"', 'min="0.1" step="0.2"',
    'step="0"', 'step="-1"', 'step=""', 'max', 'min="NaN"', 'min="2" min="1"', 'max="1e-9999"',
])
def test_short_quantity_name_rejects_unproved_unit(limits):
    raw = FORM.replace('name="qty"', f'name="qty" type="number" {limits}')
    with pytest.raises(ValueError):
        cart_forms.parse(raw.encode(), HOST, "123")


def test_cartel_quantity_keeps_both_type_hints_but_checks_limits():
    form = ('<form action="/cart" method="post"><input type="hidden" name="cart[add][id]" value="123">'
            '<input type="number" name="cart[add][quantity]" type="text" min="1" step="2" value="1"></form>')
    assert cart_forms.parse(form.encode(), HOST, "123").fields["cart[add][quantity]"] == "1"
    with pytest.raises(ValueError):
        cart_forms.parse(form.replace('min="1"', 'min="0"').encode(), HOST, "123")


@pytest.mark.parametrize("case", ["ok", "get", "checkout_entry", "changed_total", "wrong_price", "wrong_sku", "multiple", "cross_origin",
                                   "session_only", "challenge", "cookie_only", "login", "password_box", "stale", "drift",
                                   "no_proof", "redirect", "switched_off", "action_changed", "timeout"])
async def test_cart_resolution_follows_only_verified_guest_steps(monkeypatch, case, caplog):
    monkeypatch.setenv("AGENPAZ_GUEST_CART_ENABLED", "0" if case == "switched_off" else "1")
    form = FORM
    if case == "get":
        form = FORM.replace("post", "get").split('<input type="hidden" name="csrf_token"')[0] + "</form>"
    product = f'<link rel="canonical" href="{ORIGIN}{PATH}">' + _html(PRODUCT) + form
    platform, name, brand, minor, sku, binding = links._page_item(product.encode(), ORIGIN + PATH, "123")
    assert "rotates" not in binding
    store_id = links.binding_id(platform, HOST, PATH, "123", sku, name, brand, binding)
    item = dict(handle=PATH, vendor=brand, product_id="123", variant_id="123", unit_minor=minor, store_id=store_id)
    sent = []

    async def respond(req):
        sent.append(req.url.path)
        assert req.url.host == HOST and "authorization" not in req.headers
        if req.url.path == PATH:
            assert not req.headers.get("cookie")
            body = product.replace("rotates", "fresh")
            if case == "drift":
                body = body.replace("14.50", "14.80")
            if case == "action_changed":
                body = body.replace("/cart/add", "/basket/add")
            return _response(body, **{"Set-Cookie": "cart=private; Path=/; Secure"})
        if req.url.path == "/cart/add":
            assert req.headers["cookie"] == "cart=private"
            if case == "get":
                assert req.method == "GET" and dict(req.url.params) == {"id": "123", "qty": "1"}
                return _response(status=302, Location=ORIGIN + TARGET)
            assert req.method == "POST"
            assert parse_qs(req.content.decode()) == {"qty": ["1"], "id": ["123"], "csrf_token": ["fresh"]}
            if case == "timeout":
                raise httpx.ReadTimeout("lost")
            if case == "challenge":
                return _response(status=403)
            return _response(status=303, Location="https://other.example/cart" if case == "cross_origin" else "/cart")
        if req.url.path == "/cart":
            assert req.headers["cookie"] == "cart=private"
            href = "/checkout" if case in ("session_only", "checkout_entry", "changed_total") else TARGET
            return _response(f'<a href="{href}">Checkout</a>')
        if req.url.path == "/checkout":
            assert req.headers["cookie"] == "cart=private"
            if case == "session_only":
                return _response("current cookie required")
            return _response(status=302, Location=TARGET)
        assert req.url.path == TARGET and "cookie" not in req.headers and req.method == "GET"
        if case in ("checkout_entry", "changed_total"):
            data = {"currency": "USD", "items_subtotal_price": 1450 if case == "checkout_entry" else 1540,
                    "item_count": 1, "items": [{"variant_id": 123, "quantity": 1, "final_price": 1450}]}
            return _response(f'<script id="cart-data" type="application/json">{json.dumps(data)}</script>')
        line = {"@type": "OrderItem", "orderQuantity": 1, "orderedItem": PRODUCT}
        if case == "redirect":
            return _response(status=302, Location="/pay")
        if case == "login":
            return _response(status=302, Location="/account/login?checkout_url=" + TARGET)
        if case == "cookie_only":
            return _response(status=401)
        doc = {"@type": "Order", "@context": "https://schema.org", "orderedItem": [line] * (2 if case == "multiple" else 1)}
        body = _html(doc)
        if case == "wrong_sku":
            body = body.replace("123", "456")
        if case == "wrong_price":
            body = body.replace("14.50", "1.00")
        if case == "password_box":
            body += '<input type="password">'  # a sign-in box on the page is no login gate
        return _response("" if case == "no_proof" else body, Age="3" if case == "stale" else "0")

    session = cart._Session(httpx.MockTransport(respond), HOST)
    if case in ("ok", "get", "checkout_entry", "password_box"):
        assert await cart._form(session, item) == ORIGIN + TARGET
    else:
        with pytest.raises((ValueError, httpx.ReadTimeout)) as raised:
            await cart._form(session, item)
        # Only a redirect to the store's sign-in is its login gate; a 403 challenge is never its verdict.
        assert isinstance(raised.value, cart.links.StoreSide) is (case == "login")
    assert sent.count("/cart/add") == int(case not in ("action_changed", "drift", "switched_off"))
    assert TARGET not in caplog.text and "private" not in caplog.text


@pytest.mark.parametrize("case", ["ok", "price", "subtotal", "variant", "foreign", "currency", "quantity",
                                   "warning", "error", "country", "click", "redirect", "extra", "partial"])
async def test_cart_resolution_shopify(monkeypatch, case):
    item = {"variant_id": "123", "click_id": "clk_fixture", "unit_minor": 1450}
    money = {"amount": "14.50", "currencyCode": "USD"}
    gid = "gid://shopify/ProductVariant/123"
    target = ORIGIN + "/cart/c/abcdefgh1234?key=secret"
    sent = []

    async def respond(req):
        sent.append(req)
        assert req.url == ORIGIN + "/api/" + cart.live._VERSION + "/graphql.json"
        assert req.method == "POST" and not any(k in req.headers for k in ("cookie", "authorization", "x-shopify-storefront-access-token"))
        request = json.loads(req.content)
        assert "cartCreate" in request["query"]
        assert request["variables"] == {"input": {"buyerIdentity": {"countryCode": "US"},
                "attributes": [{"key": "pivota_click_id", "value": "clk_fixture"}],
                "lines": [{"merchandiseId": gid, "quantity": 1}]}}
        line = {"quantity": 1, "merchandise": {"id": gid}, "cost": {"amountPerQuantity": dict(money)}}
        data = {"totalQuantity": 1, "buyerIdentity": {"countryCode": "US"}, "attribute": {"value": "clk_fixture"},
                "checkoutUrl": target, "lines": {"nodes": [line]}, "cost": {"subtotalAmount": dict(money)}}
        create = {"userErrors": [], "warnings": [], "cart": data}
        result = {"data": {"cartCreate": create}}
        if case == "price":
            line["cost"]["amountPerQuantity"]["amount"] = "14.51"
        if case == "subtotal":
            data["cost"]["subtotalAmount"]["amount"] = "14.51"
        if case == "variant":
            line["merchandise"]["id"] += "4"
        if case == "quantity":
            line["quantity"] = 2
        if case == "foreign":
            data["checkoutUrl"] = target.replace(HOST, HOST + ".other.example")
        if case == "currency":
            data["cost"]["subtotalAmount"]["currencyCode"] = "CAD"
        if case == "country":
            data["buyerIdentity"]["countryCode"] = "CA"
        if case == "warning":
            create["warnings"].append({"code": "STOCK"})
        if case == "error":
            create["userErrors"].append({"code": "INVALID"})
        if case == "partial":
            result["errors"] = [{"message": "partial"}]
        if case == "extra":
            data["lines"]["nodes"].append(line)
        if case == "click":
            data["attribute"]["value"] = "wrong"
        if case == "redirect":
            data["checkoutUrl"] += "&next=/pay"
        return _response(json.dumps(result), **{"Content-Type": "application/json",
                                                "X-Shopify-API-Version": cart.live._VERSION})

    session = cart._Session(httpx.MockTransport(respond), HOST)
    if case == "ok":
        assert await cart._shopify(session, item) == target
    else:
        with pytest.raises(ValueError):
            await cart._shopify(session, item)
    assert len(sent) == 1


@pytest.mark.parametrize("case", ["ok", "usd_line", "us_buyer"])
async def test_cart_resolution_shopify_in_the_purchases_own_market(case):
    """Under shopify_link_evidence.ANY_ITEM a CAD purchase is carted in CA, in CAD; anything else refuses."""
    item = {"variant_id": "123", "click_id": "clk_fixture", "unit_minor": 1900, "currency": "CAD"}
    gid = "gid://shopify/ProductVariant/123"
    target = ORIGIN + "/cart/c/abcdefgh1234?key=secret"
    sent = []

    async def respond(req):
        sent.append(req)
        request = json.loads(req.content)
        assert "@inContext(country: $country)" in request["query"]
        assert request["variables"] == {"country": "CA", "input": {"buyerIdentity": {"countryCode": "CA"},
                "attributes": [{"key": "pivota_click_id", "value": "clk_fixture"}],
                "lines": [{"merchandiseId": gid, "quantity": 1}]}}
        money = {"amount": "19.00", "currencyCode": "USD" if case == "usd_line" else "CAD"}
        line = {"quantity": 1, "merchandise": {"id": gid}, "cost": {"amountPerQuantity": dict(money)}}
        data = {"totalQuantity": 1, "buyerIdentity": {"countryCode": "US" if case == "us_buyer" else "CA"},
                "attribute": {"value": "clk_fixture"}, "checkoutUrl": target, "lines": {"nodes": [line]},
                "cost": {"subtotalAmount": {"amount": "19.00", "currencyCode": "CAD"}}}
        result = {"data": {"cartCreate": {"userErrors": [], "warnings": [], "cart": data}}}
        return _response(json.dumps(result), **{"Content-Type": "application/json",
                                                "X-Shopify-API-Version": cart.live._VERSION})

    session = cart._Session(httpx.MockTransport(respond), HOST)
    if case == "ok":
        assert await cart._shopify(session, item) == target
    else:
        with pytest.raises(ValueError):
            await cart._shopify(session, item)
    assert len(sent) == 1


def test_cart_resolution_only_product_paths():
    for path in ("/catalog/product/serum.html", "/serum/p", "/shop/beauty/shade", "/products/serum"):
        assert links.product_page(path)
    for path in ("/p", "/p/", "/shop/cart/add", "/cart/add.html", "/checkout/p", "/products/../admin",
                 "/collections/skin/products/serum", "/en-us/products/serum"):
        assert not links.product_page(path)


@pytest.mark.parametrize("currency,market", [("CAD", "CA"), ("USD", "US")])
async def test_the_cart_checks_the_seller_in_the_purchases_own_market(monkeypatch, currency, market):
    """resolve() checks the live seller in the purchase's market, never the US by default: an exclusion that holds
    only in Canada refuses a CAD purchase's cart, and leaves a USD one alone."""
    from unittest.mock import AsyncMock

    from services.reap_agentic_purchase import PurchaseRefused

    monkeypatch.setenv("A2A_RAIL_MARKETS", "US,CA")
    item = dict(handle=PATH, vendor="Brand", product_id="123", variant_id="123", unit_minor=1450, store_id="s",
                merchant_id="merch_fixture", click_id="clk_fixture1", currency=currency)
    monkeypatch.setattr(cart, "_evidence", AsyncMock(return_value=item))
    monkeypatch.setattr(cart.live, "_public_host", lambda *a, **k: True)

    async def require_seller(host, seller, *, market, **kwargs):
        if market == "CA":
            raise PurchaseRefused("seller_excluded")

    checked = AsyncMock(side_effect=require_seller)
    monkeypatch.setattr(cart.policy, "require_seller", checked)
    req = cart.CartRequest("ap_fixture", "worker", "not-a-cart-key", HOST, ORIGIN + PATH)
    with pytest.raises((PurchaseRefused, ValueError)) as raised:
        await cart.resolve(req)
    assert checked.await_args.kwargs["market"] == market
    assert isinstance(raised.value, PurchaseRefused) is (market == "CA")


@pytest.mark.parametrize("cached", [False, True])
async def test_storefront_read_refuses_a_page_served_from_a_cache(monkeypatch, cached):
    """A CDN answers a cache hit with an Age header: a copy of an earlier page, not this read."""
    async def resolve(host):
        assert host == HOST
        return ["93.184.215.14"]

    page = (f'<link rel="canonical" href="{ORIGIN}{PATH}">' + _html(PRODUCT)).encode()
    headers = {"Date": email.utils.formatdate(usegmt=True), "Content-Type": "text/html; charset=utf-8",
               "Cache-Control": "public, max-age=300", "Vary": "Accept-Encoding"}
    if cached:
        headers["Age"] = "212"
    seen = []

    async def respond(request):
        seen.append(request)
        return httpx.Response(200, headers=headers, content=page)

    real = httpx.AsyncClient
    monkeypatch.setattr(links.pinned_fetch, "_resolve", resolve)
    monkeypatch.setattr(links.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(respond),
                                          **{k: v for k, v in kw.items() if k != "transport"}))
    if cached:
        with pytest.raises(ValueError):
            await links._read(HOST, PATH, "text/html")
    else:
        raw, observed = await links._read(HOST, PATH, "text/html")
        assert raw == page and observed > 0
    # The same address twice, then once under a key no cache has stored. A cache that answers all three is refused.
    assert len(seen) == (3 if cached else 1)
    assert all(req.url.path == PATH for req in seen)
    assert [req.url.query.split(b"=")[0] for req in seen] == ([b"", b"", b"nocache"] if cached else [b""])
    for again in seen[1:]:
        assert again.headers["Cache-Control"] == "no-cache, max-age=0"
        assert "If-None-Match" not in again.headers

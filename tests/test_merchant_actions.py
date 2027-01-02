"""Synthetic themes and a local mock transport. No requests to a real store."""
from email.parser import BytesParser
import json
from urllib.parse import urlsplit

import httpx
import pytest

from scripts.agenpaz_native_evidence import inspect_native
from services.payment_orchestration import guest_cart, merchant_actions, merchant_controls, storefront_links as links
from services.payment_orchestration import ucp_catalog_first as ucp
from tests.test_agenpaz_cart import _response
from tests.test_agenpaz_merchant_controls import CUSTOM, OPTION, PARENT, PID, SHOP, URL, VID, head, independent, shoplazza

TOKEN = "b" * 32


def ajax():
    text = shoplazza().split("<form")[0]
    before, payload = text.split('">{"product":')
    obj = json.loads('{"product":' + payload.split("</script>")[0])
    obj["product"]["options"] = [dict(position=1, name="Color", values=["Blue"])]
    for v in (obj["selected"], obj["product"]["variants"][0]):
        v.update(option1="Blue", options=[dict(name="Color", value="Blue")])
    return before + '">' + json.dumps(obj) + f'''</script>
    <spz-product-form id="product-info-body" product-id="{PARENT}" variant-id="{OPTION}">
    <form><spz-variants id="product-info-variants" src="script:product-json">
    <input type="radio" form="product-info-body" name="product-info-variant-Color" option="Blue" value="Blue" checked>
    </spz-variants><spz-quantity id="pd-info-qty" min="1" value="1" max="5"></spz-quantity>
    <button type="button" role="addToCart" data-track-source="add_to_cart" data-track-content="add_to_cart"
    @tap="product-info-variants.toggleAttribute(force=true,key='needValidate',value=true);">Add</button>
    </form></spz-product-form>'''


def multipart():
    return independent().split("<form")[0] + f'''
    <form data-product-ui="short_order_form" data-product-id="123" method="post"
      enctype="multipart/form-data" action="/cart/add">
    <input type="hidden" name="session_id" value="{TOKEN}">
    <input type="hidden" name="product[id]" value="123">
    <div data-available-stock="20" data-product-id="0J123"></div>
    <input type="text" name="wishlist_product[notify_stock_quantity]">
    <input type="text" name="wishlist_product[quantity_desired]">
    <table class="pricing"><tr><th>Price break</th><th>Unit price (US$)</th></tr>
    <tr><td>1</td><td>12.50</td></tr></table>
    <input type="text" name="product[quantity]" value="1">
    <button name="submit" value="add_to_cart" data-add-to-cart="true" data-freeze-cart="false">Add</button>
    <button name="submit" value="add_to_list">List</button></form>'''


def preload():
    sku = "85000001"
    v = dict(id=VID, sku=sku, url="/products/example?sku=" + VID, price=1250, available=True, inventory_policy="deny",
             inventory_quantity=1, options=["Blue"], option1="Blue", title="Blue", requires_selling_plan=False,
             selling_plan_allocations=[], quantity_rule=dict(min=1, max=None, increment=1), quantity_price_breaks=None)
    p = dict(id=PID, title="Tray", handle="example", url="/products/example", price=1250, price_min=1250,
             price_max=1250, available=True, vendor="Garden", brand="Garden", gift_card=False,
             requires_selling_plan=False, selling_plan_groups=[], selected_variant=None,
             selected_or_first_available_variant=v, variants=[v])
    item = {"@context": "https://schema.org", "@type": "Product", "name": "Tray", "sku": sku,
            "productID": PID, "brand": {"@type": "Brand", "name": "Garden"}, "offers": {
                "@type": "Offer", "price": "12.50", "priceCurrency": "USD", "url": URL,
                "availability": "https://schema.org/InStock"}}
    prefix = 'if(!window.__PRELOAD_STATE__){ window.__PRELOAD_STATE__ = {} };__PRELOAD_STATE__.'
    return head(URL) + f'''<script type="application/ld+json">{json.dumps(item)}</script>
    <script>{prefix}product={json.dumps(p)};</script><script>{prefix}currencyCode="USD";</script>
    <input type="hidden" name="country_code" value="US">
    <div id="product-detail-sku-stepper_productDetail"><input type="text" class="stepper-input" value="1"></div>
    <div id="product-button-list_productDetail"><button data-ssr-plugin-pdp-button-addtocart
    class="shopline-element-add-to-cart" type="button">Add</button></div>'''


SAMPLES = [(SHOP, OPTION, ajax, "shoplazza_ajax"), (CUSTOM, "123", multipart, "multipart_form"),
           (URL, VID, preload, "shopline")]


@pytest.mark.parametrize("url,variant,build,label", SAMPLES)
def test_preview_is_gated_and_secret_free(monkeypatch, url, variant, build, label):
    raw = build().encode()
    assert inspect_native("html", url, variant, raw).evidence == label
    monkeypatch.setenv(links.live.ANY_ITEM, "1")
    host = urlsplit(url).hostname
    monkeypatch.setenv(merchant_controls.HOSTS, host)
    if label != "shopline":
        for hosts in ("", "*", "other.example"):
            monkeypatch.setenv(merchant_actions.HOSTS, hosts)
            with pytest.raises(ValueError):
                links._page_item(raw, url, variant)
    monkeypatch.setenv(merchant_actions.HOSTS, host)
    mode, title, _, _, ids, binding = links._page_item(raw, url, variant)
    if label == "shopline":
        assert ids == (PID, "85000001") and title == "Tray — Blue" and binding == "/cart/" + VID + ":1"
    else:
        assert ucp.Compatibility().advisory(mode, binding)["checkout_compatibility"]["native_evidence"] == "form"
    assert TOKEN not in binding and TOKEN not in repr(links._page_item(raw, url, variant, worker_action=True))
    assert ucp.Compatibility(version="v2").advisory(mode, binding)["checkout_compatibility"]["native_evidence"] == label
    for bad in ('<base href="https://elsewhere.example">', '<input type="password">', '<form action="/cart/add"></form>'):
        assert inspect_native("html", url, variant, raw + bad.encode()).minor is None


@pytest.mark.parametrize("idx,before,after", [
    (0, 'role="addToCart"', 'role="buyNow"'), (0, ' checked', ''), (0, 'option="Blue"', 'option="Red"'),
    (0, 'max="5"', 'max="0"'), (0, 'value="1"', 'value="2"'), (0, 'vendor": "Garden"', 'vendor": ""'),
    (0, 'variant-id="' + OPTION, 'variant-id="' + PARENT), (0, 'product-id="' + PARENT, 'product-id="' + OPTION),
    (0, '@tap="product-', '@tap="buyNow();product-'), (0, '<button', '<button disabled'),
    (0, '<form>', '<form action="/checkout">'), (0, 'product-json">', 'other">'),
    (1, 'product[id]', 'product[alt]'), (1, 'value="1"', 'value="2"'), (1, TOKEN, 'stub'),
    (1, 'name="product[quantity]"', 'name="product[quantity]" min="0" step="2"'),
    (1, 'name="product[quantity]"', 'name="product[quantity]" data-quantity-min="2"'),
    (1, 'data-available-stock="20"', 'data-available-stock="0"'), (1, '>12.50<', '>12.51<'),
    (1, '/cart/add', 'https://other.example/cart/add'), (1, 'name="submit"', 'formaction="/checkout" name="submit"'),
    (1, 'add_to_cart', 'add_to_list'), (1, 'data-freeze-cart="false"', 'data-freeze-cart="true"'),
    (1, '</form>', '<input type="file" name="attachment"></form>'),
    (2, 'currencyCode="USD"', 'currencyCode="MYR"'), (2, 'priceCurrency": "USD"', 'priceCurrency": "JPY"'),
    (2, 'value="US"', 'value="JP"'), (2, 'value="1"', 'value="2"'), (2, 'type="button"', 'disabled type="button"'),
    (2, '<div id="product-button', '<template><div id="product-button'), (2, 'min": 1', 'min": true'),
    (2, 'inventory_quantity": 1', 'inventory_quantity": 0'), (2, 'price_max": 1250', 'price_max": 1249'),
    (2, 'currencyCode="USD"', 'currencyCode=null'), (2, '"price": 1250', '"currency": "MYR", "price": 1250'),
    (2, '"priceCurrency": "USD",', ''), (2, 'gift_card": false', 'gift_card": true'), (2, 'sku=' + VID, 'sku=' + PID),
    (2, 'option1": "Blue"', 'option1": "Green"'), (2, 'product={', 'product=run({'),
    (2, 'product={', 'product={"price":1250,'), (2, 'productID": "' + PID, 'productID": "' + VID),
])
def test_unsafe_controls(idx, before, after):
    url, variant, build, _ = SAMPLES[idx]
    assert before in build()
    assert inspect_native("html", url, variant, build().replace(before, after).encode()).minor is None


@pytest.mark.parametrize("url,variant,build,label", SAMPLES[:2])
@pytest.mark.parametrize("case", ["ok", "lost", "login", "revoked", "changed", "wrong_total", "wrong_variant", "foreign",
                                  "no_currency", "ledger_currency", "checkout_currency"])
async def test_worker(monkeypatch, url, variant, build, label, case):
    await exercise(monkeypatch, url, variant, build, case)


async def test_multipart_worker_rechecks_quantity_before_post(monkeypatch):
    await exercise(monkeypatch, CUSTOM, "123", multipart, "new_maximum")


@pytest.mark.parametrize("case", ["extra_line", "extra_property", "different_parent", "bad_amount", "failed", "redirect", "currency", "options", "extra_qty"])
async def test_ajax_response(monkeypatch, case):
    await exercise(monkeypatch, SHOP, OPTION, ajax, case)


async def exercise(monkeypatch, url, variant, build, case, *, pinned=False, branded_store=False):
    host, path = urlsplit(url).hostname, urlsplit(url).path
    monkeypatch.setenv(links.live.ANY_ITEM, "1")
    monkeypatch.setenv("AGENPAZ_GUEST_CART_ENABLED", "1")
    monkeypatch.setenv(merchant_controls.HOSTS, host)
    monkeypatch.setenv(merchant_actions.HOSTS, host)
    mode, name, vendor, minor, ids, binding = links._page_item(build().encode(), url, variant)
    item = dict(handle=path, currency="USD", variant_id=variant, product_id=variant, unit_minor=minor, vendor=vendor,
                store_id=links.binding_id(mode, host, path, variant, ids, name, vendor, binding))
    if pinned:
        from services.payment_orchestration import shoplazza_identity
        item["merchant_id"] = links.resolve_seed_seller_identity(brand=vendor, domain=host)["merchant_id"]
        if case == "seller_changed":
            item["merchant_id"] = "different"
        if case == "removed_pin":
            monkeypatch.delenv(shoplazza_identity.PINS)
    if case == "no_currency":
        del item["currency"]
    if case == "ledger_currency":
        item["currency"] = "JPY"
    if case == "revoked":
        monkeypatch.delenv(merchant_actions.HOSTS)
    posts = []
    target = "/checkout/fixture00000000"
    fresh = "a" * 32

    async def respond(req):
        assert req.url.host == host and req.url.scheme == "https" and "authorization" not in req.headers
        if req.url.path == path:
            assert req.method == "GET"
            exact = (pinned or branded_store) and case not in ("revoked", "removed_pin")
            assert req.url.query == (("variant=" + variant).encode() if exact else b"")
            html = build().replace(TOKEN, fresh)
            if case == "changed":
                html = html.replace('value="1"', 'value="2"')
            if case == "lost_identity":
                html = html[html.index('<link rel="canonical"'):]
            if case == "branded_page":
                html = ajax()
            if case == "ignored_id":
                html = html.replace(OPTION, "3" + OPTION[1:])
            if case == "new_maximum":
                html = html.replace('name="product[quantity]"', 'name="product[quantity]" max="0"')
            return _response(html, **{"Set-Cookie": "cart=fake; Path=/"})
        if req.method == "POST":
            posts.append(req.url.path)
            assert req.headers["origin"] == "https://" + host and req.headers["cookie"] == "cart=fake"
            if build == multipart:
                assert req.url.path == "/cart/add"
                msg = BytesParser().parsebytes(b"Content-Type: " + req.headers["content-type"].encode()
                                               + b"\r\n\r\n" + req.content)
                parts = msg.get_payload()
                assert len(parts) == 4 and all(p.get_filename() is None for p in parts)
                assert {p.get_param("name", header="content-disposition"): p.get_payload() for p in parts} == {
                    "product[id]": variant, "product[quantity]": "1", "session_id": fresh, "submit": "add_to_cart"}
            else:
                assert req.url.path == "/api/cart" and req.headers["content-type"] == "application/json"
                assert json.loads(req.content) == dict(product_id=PARENT, variant_id=variant, quantity=1,
                                                       refer_info=dict(source="add_to_cart"))
            if case == "lost":
                raise httpx.ReadTimeout("fixture")
            if case == "login":
                return _response(status=302, Location="/account/login")
            if build == ajax or pinned or branded_store:
                if case == "redirect":
                    return _response(status=303, Location=target)
                line = dict(product_id=OPTION if case == "different_parent" else PARENT, variant_id=variant,
                            vendor=vendor, sku="TRAY-B", product_url=path, quantity=1, published=True,
                            add_quantity="2" if case == "extra_qty" else "1",
                            options=[dict(name="Color", value="Red" if case == "options" else "Blue")],
                            currency="MYR" if case == "currency" else "USD",
                            price="12.50", line_price="1" if case == "bad_amount" else "12.50", disabled=False,
                            properties="{}" if case == "extra_property" else "", custom=False)
                if pinned and case != "nonblank":
                    line["vendor"] = ""
                if case in ("missing_options", "legacy_amounts"):
                    del line["options"]
                if case == "wrong_store":
                    line["shop_id"] = "other"
                if case == "ok":
                    del line["currency"]  # documented amount-only response, final checkout still has to prove USD
                payload = dict(state="error" if case == "failed" else "success", errors=[],
                               data=dict(items=[line] * (2 if case == "extra_line" else 1)))
                if case == "foreign_market":
                    payload["shippingCountry"] = "GB"
                if case == "other_store_alias":
                    payload["data"]["shopId"] = "other"
                if case == "other_product":
                    line["productId"] = "other"
                if case == "other_option":
                    line["selected-variant-id"] = "other"
                return _response(json.dumps(payload), **{"Content-Type": "application/json"})
            return _response(status=303, Location="/cart")
        if req.url.path == "/cart":
            if branded_store:
                assert case not in ("wrong_store", "other_store_alias", "foreign_market", "other_product",
                                    "other_option", "missing_options", "options", "currency")
            assert req.method == "GET"
            link = ("https://other.example" if case == "foreign" else "") + target
            return _response(f'<a href="{link}">Checkout</a>')
        assert req.method == "GET" and req.url.path == target and "cookie" not in req.headers
        data = dict(currency="JPY" if case == "checkout_currency" else "USD", item_count=1, items_subtotal_price=1 if case == "wrong_total" else minor,
                    items=[dict(variant_id="other" if case == "wrong_variant" else variant, quantity=1, final_price=minor)])
        return _response(f'<script type="application/json" id="cart-data">{json.dumps(data)}</script>')

    session = guest_cart._Session(httpx.MockTransport(respond), host)
    if case in ("ok", "legacy_amounts"):
        assert await guest_cart._form(session, item) == session.origin + target
    else:
        with pytest.raises((ValueError, httpx.ReadTimeout)):
            await guest_cart._form(session, item)
    assert len(posts) == int(case not in ("changed", "new_maximum", "revoked", "no_currency", "ledger_currency",
                                         "removed_pin", "seller_changed", "branded_page", "ignored_id", "lost_identity"))

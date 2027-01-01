"""Only synthetic bodies and mocked dependencies. Never contact a shop."""
import json
import time
from unittest.mock import AsyncMock

import pytest

from scripts.agenpaz_native_evidence import inspect_native
from services.payment_orchestration import merchant_controls as controls, product_read
from services.payment_orchestration import storefront_links as links, ucp_catalog_first as ucp
from services.payment_orchestration.storefront_contract import VerificationError
from services.reap_agentic_purchase import PurchaseRefused

HOST = "demo.myshopline.com"
PATH = "/products/example"
URL = "https://" + HOST + PATH
PID = "16074622181710734360402275"
VID = "18074622181712579854172275"
SHOP = "https://garden.example/products/tray"
CUSTOM = "https://garden.example/product/123"
PARENT = "11111111-0000-0000-0000-000000000001"
OPTION = "22222222-0000-0000-0000-000000000002"


def meta(key, value):
    return f'<meta property="{key}" content="{value}">'


def head(url):
    return (f'<link rel="canonical" href="{url}">' + meta("og:url", url) + meta("og:type", "product")
            + meta("og:title", "Tray"))


def ld(url, /, **extra):
    offer = {"@type": "Offer", "availability": "https://schema.org/InStock",
             "price": "12.50", "priceCurrency": "USD", **extra}
    item = {"@context": "https://schema.org", "@type": "Product", "brand": "Garden", "name": "Tray",
            "offers": offer}
    item.update({"url": url} if url else {"sku": 123})
    return f'<script type="application/ld+json">{json.dumps(item)}</script>'


def shopline():
    state = dict(storeId="1756288624321", currency="USD", customerCountry="US", handle="demo",
                 designMode=False, customer=None, uri=dict(alias="ProductsDetail", domain=HOST, root_url="/",
                                                           path=PATH, params={"uniqueKey": "example"}))
    return (f"<script>window.Shopline = {json.dumps(state)};</script>" + head(URL) + meta("og:price:amount", "12.50") + meta("og:price:currency", "USD")
            + f'''<theme-product-detail data-section-id="template--main" data-section-type="main-product"
          data-id="{PID}" data-url="{PATH}" data-handle="example">
          <input type="number" form="product-form-template--main" name="quantity" value="1" min="1">
          <form method="post" action="{controls.ADD}" class="shopline-product-form"
             id="product-form-template--main" data-type="add-to-cart-form">
           <input type="hidden" name="returnTo" value="/cart">
           <input type="hidden" name="productSeq" value="{PID}">
           <input type="hidden" name="id" value="{VID}">
           <div data-availibility="true"><button type="submit" name="add">Add</button></div>
          </form></theme-product-detail>''' + ld(URL, url=URL + "?sku=" + VID))


def form(key, value):
    return (f'<form method="post" action="/cart/add"><input type="hidden" name="{key}" value="{value}">'
            '<input name="quantity" value="1"><button type="submit">Add</button></form>')


def shoplazza():
    chosen = dict(id=OPTION, title="Blue", product_id=PARENT, sku="TRAY-B", available=True,
                  url="/products/tray?variant=" + OPTION, price="12.50", inventory_quantity=1)
    product = dict(id=PARENT, url="/products/tray", handle="tray", title="Tray", vendor="Garden",
                   variants=[chosen], published=True, available=True, price="12.50")
    data = json.dumps(dict(product=product, selected=chosen))
    return (head(SHOP) + meta("product:price:amount", "12.50") + meta("product:price:currency", "USD")
            + meta("product:availability", "in stock") + meta("product:retailer_item_id", OPTION)
            + f'<script type="application/json" id="product-json" data-id="{PARENT}">{data}</script>'
            + form("variant_id", OPTION).replace('<input type="hidden"', f'<input id="selected_variant_id_{PARENT}" type="hidden"'))


def independent():
    return meta("og:url", CUSTOM) + ld(None, URL=CUSTOM) + form("product_id", "123")


CASES = [(URL, VID, shopline, "shopline"), (SHOP, OPTION, shoplazza, "form"),
         (CUSTOM, "123", independent, "form")]


@pytest.mark.parametrize("url,variant,build,evidence", CASES)
def test_replay_does_not_activate_a_host(monkeypatch, url, variant, build, evidence):
    raw = build().encode()
    monkeypatch.setenv(links.live.ANY_ITEM, "1")
    for settings in ("", "*", "other.example", "myshopline.com"):
        monkeypatch.setenv(controls.HOSTS, settings)
        with pytest.raises(ValueError):
            links._page_item(raw, url, variant)
    proof = inspect_native("html", url, variant, raw)
    assert (proof.evidence, proof.minor) == (evidence, 1250)
    for other in (variant + "9", "0", PID):
        assert inspect_native("html", url, other, raw).minor is None
    assert inspect_native("html", url.replace("https://", "https://other."), variant, raw).minor is None
    for bad in ('<input type="password">', '<base href="https://other.example">', form("id", variant),
                meta("product:availability", "out of stock")):
        assert inspect_native("html", url, variant, raw + bad.encode()).minor is None


@pytest.mark.parametrize("url,variant,build,evidence", CASES)
async def test_exact_selection_and_worker_rebind(monkeypatch, url, variant, build, evidence):
    host = links.urlsplit(url).hostname
    monkeypatch.setenv(links.live.ANY_ITEM, "1")
    monkeypatch.setenv(controls.HOSTS, host)
    monkeypatch.setenv("AGENPAZ_STRUCTURED_LINK_ENABLED", "1")
    monkeypatch.setenv("AGENPAZ_GUEST_CART_ENABLED", "1")
    monkeypatch.delenv("A2A_WOO_CHECKOUT_LINK_ENABLED", raising=False)
    monkeypatch.delenv(links.live.PRODUCT_IMAGE, raising=False)
    monkeypatch.setattr(links.live, "_public_host", lambda *a, **kw: True)
    monkeypatch.setattr(links, "_require_evidence_storage", AsyncMock())
    monkeypatch.setattr(links.policy, "require_seller", AsyncMock())
    monkeypatch.setattr(links.live, "_index_exclusion", AsyncMock())
    read = AsyncMock(return_value=(build().encode(), int(time.time())))
    monkeypatch.setattr(links, "_read", read)

    async def select(**kwargs):
        return await links.select(host, url, variant, 1, api_absent=True, **kwargs)

    result = await select()
    read.assert_awaited_once_with(host, links.urlsplit(url).path, "text/html")
    assert result.variant_id == variant and result.unit_minor == 1250
    if url != CUSTOM:
        args = links.live._index_exclusion.await_args.args
        required = {PID, VID} if url == URL else {OPTION, PARENT, "TRAY-B"}
        assert set(args[2]) == set(args[3]) == required
    rechecked = await select(existing=True, original_platform=result.platform)
    assert rechecked.product_key == result.product_key
    assert links.policy.require_seller.await_args.kwargs["worker"] is True
    click = "clk_abcdef"
    if url == URL:
        assert links.checkout_url(rechecked, click) == f"https://{host}/cart/{VID}:1?pvt_click_id={click}"
        assert links.checkout_url(rechecked, "invalid") is None
        monkeypatch.delenv(controls.HOSTS)
        assert links.checkout_url(rechecked, click) is None
        monkeypatch.setenv(controls.HOSTS, host)
    else:
        assert links.checkout_url(rechecked, click) == url  # ledger anchor only
    monkeypatch.setattr(links.policy, "require_seller", AsyncMock(side_effect=PurchaseRefused("seller_excluded")))
    with pytest.raises(PurchaseRefused) as refused:
        await select()
    assert refused.value.reason == "seller_excluded"
    monkeypatch.setattr(links.policy, "require_seller", AsyncMock())
    read.return_value = build().encode(), int(time.time()) - 3600
    with pytest.raises(PurchaseRefused):
        await select()
    read.return_value = build().replace(variant, "999").encode(), int(time.time())
    with pytest.raises(PurchaseRefused):
        await select(existing=True, original_platform=result.platform)


def test_shopline_explicit_read_and_no_default():
    raw = shopline().encode()
    facts = product_read.page_facts(raw, URL, VID)
    assert facts.product_id == PID and facts.item == VID and facts.minor == 1250
    with pytest.raises(ValueError):
        product_read.page_facts(raw, URL, None)
    assert not ucp.Compatibility().advisory("shopline")
    assert ucp.Compatibility(version="v2").advisory("shopline")["checkout_compatibility"]["payment"] == "unverified"


@pytest.mark.parametrize("before,after", [
    (controls.ADD, "https://other.example" + controls.ADD), (controls.ADD, "/account/login"),
    ('name="add"', 'disabled name="add"'), ('name="add"', 'formaction="/checkout" name="add"'),
    ('name="id"', 'name="id" name="id"'), ('value="1"', 'value="2"'), ('value="/cart"', 'value="/login"'),
    ('value="' + PID, 'value="' + VID), ('value="' + VID, 'value="' + PID),
    ('?sku=' + VID, '?sku=' + VID + '&x=1'), ('data-availibility="true"', 'data-availibility="false"'),
    ('"price": "12.50"', '"price": "0.01"'), ('"price": "12.50"', '"priceValidUntil": "2001-01-01"'),
    ('"priceCurrency": "USD"', '"priceCurrency": "EUR"'), ('InStock', 'OutOfStock'),
    ('"price":', '"priceValidUntil": "2001-01-01", "price":'), ('"brand":', '"seller": {}, "brand":'),
    ('<theme-product-detail', '<template><theme-product-detail'), ('</form>', '<input name="gift"></form>'),
])
def test_shopline_requires_exact_evidence(before, after):
    page = shopline()
    assert before in page
    assert inspect_native("html", URL, VID, page.replace(before, after).encode()).minor is None


@pytest.mark.parametrize("before,after", [
    ('"inventory_quantity": 1', '"inventory_quantity": 0'), ('"available": true', '"available": false'),
    ('"vendor": "Garden"', '"vendor": ""'), ('"price": "12.50"', '"price": "20.00"'),
    ('"published": true', '"published": false'), ('?variant=', '?sku='), ('"sku":', '"seller": "other", "sku":'),
    ('value="' + OPTION, 'value="' + PARENT), ('type="hidden"', 'type="text"'),
    ('action="/cart/add"', 'action="https://other.example/cart/add"'), ('type="submit"', 'type="button"'),
])
def test_shoplazza_refuses_conflicts_or_unusable_controls(before, after):
    page = shoplazza()
    assert before in page
    assert inspect_native("html", SHOP, OPTION, page.replace(before, after).encode()).minor is None


@pytest.mark.parametrize("before,after", [
    ('"inventory_quantity": 1', '"inventory_quantity": 0'),
    ('"inventory_quantity": 1', '"inventory_quantity": true'),
    ('"vendor": "Garden"', '"vendor": "Garden", "inventory_quantity": 0'),
    ('"vendor": "Garden"', '"vendor": "Garden", "brand": "Other"'),
    ('"sku":', '"vendor": "Other", "sku":'),
    ('"sku":', '"brand": "Other", "sku":'),
    ('"sku":', '"currencyCode": "EUR", "sku":'),
    ('"vendor":', '"currency_code": "EUR", "vendor":'),
    ('<form', '<input type="hidden" name="country_code" value="JP"><form'),
    ('<script', '<select name="currency"><option>EUR</option><option>USD</option></select><script'),
])
def test_shoplazza_read_rejects_conflicts_without_purchase_controls(monkeypatch, before, after):
    monkeypatch.delenv(controls.HOSTS, raising=False)
    raw = shoplazza()
    assert before in raw
    with pytest.raises(VerificationError):
        product_read.page_facts(raw.replace(before, after).encode(), SHOP, OPTION)


@pytest.mark.parametrize("where", ["product", "variant"])
@pytest.mark.parametrize("fields", [
    {"published": False}, {"published": 1},
    {"redirect": True, "redirect_url": "/products/another-item"},
    {"redirect": True}, {"redirect": False, "redirect_url": "/products/another-item"},
    {"redirectUrl": "https://elsewhere.example/other"},
    {"in_stock": False}, {"inStock": False}, {"currentlyNotInStock": True},
    {"inventoryQuantity": 0}, {"availableQuantity": 0}, {"availableQuantity": True},
    {"inventory": {"quantityAvailable": 0}}, {"availability": {"status": "preorder"}},
    {"commerceFactsV1": {"inventory": {"availableForSale": False}}},
])
def test_shoplazza_withdrawal_or_stock_conflict_vetoes_read_and_selection(monkeypatch, where, fields):
    # Keep the repeated selection identical so only the contradictory facts can veto it.
    page = shoplazza()
    start = page.index('{"product":')
    end = page.index("</script>", start)
    doc = json.loads(page[start:end])
    if where == "product":
        doc["product"].update(fields)
    else:
        doc["product"]["variants"][0].update(fields)
        doc["selected"].update(fields)
    raw = (page[:start] + json.dumps(doc) + page[end:]).encode()
    monkeypatch.delenv(controls.HOSTS, raising=False)
    with pytest.raises(VerificationError):
        product_read.page_facts(raw, SHOP, OPTION)
    assert inspect_native("html", SHOP, OPTION, raw).minor is None


def test_shoplazza_read_accepts_corroborating_evidence_and_repeated_id():
    raw = ('<select name="country_code"><option>JP</option><option selected>US</option></select>'
           + shoplazza().replace('"sku":', '"vendor": "Garden", "brand": "Garden", "currencyCode": "USD", "sku":'))
    facts = product_read.page_facts(raw.encode(), SHOP, OPTION)
    assert facts.available and facts.brands == ("Garden",) and facts.item == OPTION


def test_positive_stock_aliases_preserve_the_selected_item():
    raw = shoplazza().replace('"published": true', '"published": true, "redirect": false, "redirect_url": "", "in_stock": true')
    raw = raw.replace('"inventory_quantity": 1', '"inventory_quantity": 1, "availableQuantity": 1, "inventoryQuantity": 1')
    assert product_read.page_facts(raw.encode(), SHOP, OPTION).available
    assert inspect_native("html", SHOP, OPTION, raw.encode()).minor == 1250


def test_independent_requires_a_second_exact_url_and_supported_control():
    for bad in (independent().replace('"URL":', '"url":'), independent().replace('"URL":', '"url": "bad", "URL":'),
                independent().replace('method="post"', 'method="post" enctype="multipart/form-data"'),
                independent().replace('name="product_id"', 'name="product[id]"')):
        assert inspect_native("html", CUSTOM, "123", bad.encode()).minor is None


@pytest.mark.parametrize("price,selected", [(1251, VID), (1250, PID), (1250, VID)])
def test_shopline_conflicting_page_selection_vetoes_but_never_supplies_proof(price, selected):
    report = f"<script>selected_or_first_available_variant: {{id: '{selected}', sku: '', price: {price}, options: []}}</script>"
    proof = inspect_native("html", URL, VID, (report + shopline()).encode())
    assert (proof.minor == 1250) == (price == 1250 and selected == VID)
    assert inspect_native("html", URL, VID, report.encode()).minor is None


@pytest.mark.parametrize("url,variant,build,key", [(SHOP, OPTION, shoplazza, "variant_id"),
                                                    (CUSTOM, "123", independent, "product_id")])
@pytest.mark.parametrize("case", ["ok", "quantity", "login", "changed", "lost", "revoked", "new_minimum", "no_stock"])
async def test_portable_guest_form_has_one_attempt_and_no_partner_call(monkeypatch, url, variant, build, key, case):
    from urllib.parse import parse_qs, urlsplit
    import httpx
    from services.payment_orchestration import guest_cart
    from tests.test_agenpaz_cart import _response

    host, path = urlsplit(url).hostname, urlsplit(url).path
    monkeypatch.setenv(links.live.ANY_ITEM, "1")
    monkeypatch.setenv("AGENPAZ_GUEST_CART_ENABLED", "1")
    monkeypatch.setenv(controls.HOSTS, host)
    raw = build().encode()
    mode, name, brand, minor, ids, binding = links._page_item(raw, url, variant)
    item = dict(handle=path, variant_id=variant, product_id=variant, unit_minor=minor, vendor=brand,
                store_id=links.binding_id(mode, host, path, variant, ids, name, brand, binding))
    if case == "revoked":
        monkeypatch.delenv(controls.HOSTS)
    posts = []
    target = "/checkout/fixture_000000"

    async def respond(req):
        assert req.url.host == host and "authorization" not in req.headers
        if req.url.path == path:
            assert req.method == "GET"
            html = build()
            if case == "new_minimum":
                html = html.replace('name="quantity"', 'name="quantity" type="number" min="2"')
            if case == "no_stock":
                html = html.replace('name="quantity"', 'name="quantity" data-available-stock="0"')
            return _response(html)
        if req.url.path == "/cart/add":
            posts.append(req.method)
            assert parse_qs(req.content.decode()) == {key: [variant], "quantity": ["1"]}
            if case == "lost":
                raise httpx.ReadTimeout("no answer")
            return _response(status=303, Location="/account/login" if case == "login" else target)
        assert req.method == "GET" and req.url.path == target and "cookie" not in req.headers
        line = dict(variant_id="other" if case == "changed" else variant,
                    quantity=2 if case == "quantity" else 1, final_price=1250)
        data = dict(currency="USD", item_count=1, items_subtotal_price=1250, items=[line])
        return _response(f'<script type="application/json" id="cart-data">{json.dumps(data)}</script>')

    session = guest_cart._Session(httpx.MockTransport(respond), host)
    if case == "ok":
        assert await guest_cart._form(session, item) == "https://" + host + target
    else:
        with pytest.raises((ValueError, httpx.ReadTimeout)):
            await guest_cart._form(session, item)
    assert posts == ([] if case in ("revoked", "new_minimum", "no_stock") else ["POST"])


@pytest.mark.parametrize("case,limits", [
    ("ok", ""), ("control_off", ""), ("cart_off", ""), ("sold_out", ""), ("wrong_offer", ""),
    ("wrong_og", ""), ("wrong_form", ""), ("other_sku", ""), ("canonical_conflict", ""),
    ("choice", ""), ("excluded", ""),
    ("ok", 'min="1" max="1" step="1"'), ("ok", 'min="1" step="2"'),
    ("ok", 'min="0.5" step="0.25"'), ("ok", 'min="0.5" step="any"'),
    ("blocked", 'min="2"'), ("blocked", 'max="0"'), ("blocked", 'min="2" max="4" step="2"'),
    ("blocked", 'min="0" step="2"'), ("blocked", "disabled"), ("blocked", 'form="other"'),
    ("ok", 'data-available-stock="1" data-quantity-min="1" data-quantity-max="3"'),
    ("blocked", 'data-available-stock="0"'), ("blocked", 'data-available-stock="unknown"'),
    ("blocked", 'data-quantity-min="2"'), ("blocked", 'data-quantity-max="0"'),
    ("blocked", 'min="1" data-quantity-min="2"'), ("blocked", 'data-quantity-min'),
])
async def test_discover_independent_exact_numeric_product(monkeypatch, case, limits):
    host = "garden.example"
    raw = independent()
    if limits:
        raw = raw.replace('name="quantity"', f'name="quantity" type="number" {limits}')
    if case == "wrong_offer":
        raw = raw.replace('"URL": "' + CUSTOM, '"URL": "' + CUSTOM + "9")
    if case == "wrong_og":
        raw = raw.replace(CUSTOM, CUSTOM + "9", 1)
    if case == "other_sku":
        raw = raw.replace('"sku": 123', '"sku": 124')
    if case == "wrong_form":
        raw = raw.replace('value="123"', 'value="124"')
    if case == "canonical_conflict":
        raw += '<link rel="canonical" href="https://garden.example/product/124">'
    if case == "sold_out":
        raw = raw.replace("InStock", "OutOfStock")
    if case == "choice":
        raw = raw.replace("</form>", '<select name="size"><option>S</option><option>M</option></select></form>')
    monkeypatch.setenv(links.live.ANY_ITEM, "1")
    monkeypatch.setenv(controls.HOSTS, host if case != "control_off" else "")
    monkeypatch.setenv("AGENPAZ_GUEST_CART_ENABLED", "1" if case != "cart_off" else "0")
    monkeypatch.setenv("AGENPAZ_STRUCTURED_LINK_ENABLED", "1")
    monkeypatch.delenv("A2A_WOO_CHECKOUT_LINK_ENABLED", raising=False)
    monkeypatch.delenv(links.live.PRODUCT_IMAGE, raising=False)
    monkeypatch.setattr(links.live, "_public_host", lambda *a, **kw: True)
    monkeypatch.setattr(links, "_require_evidence_storage", AsyncMock())
    monkeypatch.setattr(links.policy, "require_seller", AsyncMock())
    exclusion = AsyncMock(side_effect=PurchaseRefused("seller_excluded") if case == "excluded" else None)
    monkeypatch.setattr(links.live, "_index_exclusion", exclusion)
    read = AsyncMock(return_value=(raw.encode(), int(time.time())))
    monkeypatch.setattr(links, "_read", read)
    if case == "ok":
        found = await links.select(host, CUSTOM, None, 1, discover=True)
        assert (found.variant_id, found.unit_minor, found.platform) == ("123", 1250, "formpost")
        exclusion.assert_awaited_once()
        read.assert_awaited_once_with(host, "/product/123", "text/html")
        exact = await links.select(host, CUSTOM, "123", 1)
        assert found.product_key == exact.product_key
    else:
        with pytest.raises(PurchaseRefused):
            await links.select(host, CUSTOM, None, 1, discover=True)
        if case == "blocked":
            with pytest.raises(PurchaseRefused):
                await links.select(host, CUSTOM, "123", 1)
            exclusion.assert_not_awaited()

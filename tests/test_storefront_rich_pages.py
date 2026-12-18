"""Exact product proofs from offline merchant page markup. No checkout or browser calls."""
import json

import pytest

from services.payment_orchestration import storefront_links as links
from services.payment_orchestration.storefront_contract import VerificationError


HOST = "shop.example.org"
PATH = "/product-page/seed-tray"
URL = "https://" + HOST + PATH
CANONICAL = f'<link rel="canonical" href="{URL}">'
OFFER = {"@type": "Offer", "availability": "http://schema.org/InStock", "price": "1.2500", "priceCurrency": "USD",
         "checkoutPageURLTemplate": "https://" + HOST + "/checkout?sku={id}&quantity=1"}
PRODUCT = {"@context": "http://schema.org/", "@type": "Product", "name": "Seed Tray", "brand": "Garden",
           "sku": "A_00-9", "offers": OFFER}
NATIVE = '<meta name="generator" content="BigCommerce">'
FORM = ('<form data-cart-item-add method="post" action="/cart.php"><input name="action" value="add">'
        '<input name="product_id" value="15"><input name="qty[]" value="1"></form>')


def _html(doc):
    return (CANONICAL + '<script type="application/ld+json">' + json.dumps(doc) + '</script>').encode()


@pytest.mark.parametrize("sku", ["TRAY-009", "000135", "188ad7e4-2424-f0d0-9e49-dbe57a2c786c", "a" * 64])
def test_graph_with_local_offer_brand_and_price_references(sku):
    product = {"@type": "Product", "@id": "#tray", "url": PATH, "name": "Seed Tray",
               "brand": {"@id": "#garden"}, "offers": [{"@id": URL + "#offer"}]}
    offer = {"@type": "Offer", "@id": "#offer", "sku": sku, "url": URL, "availability": "InStock",
             "itemOffered": {"@id": "#tray"}, "priceSpecification": {"@id": "#unit"},
             "checkoutPageURLTemplate": "https://" + HOST + "/checkout?items={VARIANT_ID_1}:{Quantity_1}"}
    nodes = [{"@type": "WebPage", "mainEntity": {"@id": "#tray"}}, product, offer,
             {"@id": "#garden", "@type": "Brand", "name": "Garden"},
             {"@id": "#unit", "@type": "UnitPriceSpecification", "priceCurrency": "USD", "price": 1.25}]
    markup = _html({"@context": "https://schema.org", "@graph": nodes})
    assert links._page_item(markup, URL, sku) == ("structured", "Seed Tray", "Garden", 125, sku,
                                                  f"/checkout?items={sku}:1")
    with pytest.raises(VerificationError, match="variant_mismatch"):
        links._page_item(markup, URL, sku[1:])


def test_nested_price_needs_its_own_currency_and_agreement_with_outer_offer():
    money = {"@type": "UnitPriceSpecification", "price": "1.25", "priceCurrency": "USD"}
    assert links._unit_price({"priceSpecification": money}) == 125
    for offer in ({"priceSpecification": money, "priceCurrency": "CAD"},
                  {"priceSpecification": money, "priceCurrency": None},
                  {"priceSpecification": {"@type": "UnitPriceSpecification", "price": "1.25"},
                   "priceCurrency": "USD"}):
        with pytest.raises(VerificationError, match="price_unverified"):
            links._unit_price(offer)


@pytest.mark.parametrize("kind", ["UnitPriceSpecification", "PriceSpecification"])
@pytest.mark.parametrize("extra", [
    {"billingDuration": "P1M"}, {"billingIncrement": 1}, {"unitCode": "MON"},
    {"minPrice": "9.99"}, {"maxPrice": "9.99"}, {"unknown": None},
    {"priceType": "sale"}, {"eligibleQuantity": 1}, {"referenceQuantity": 1},
])
def test_only_unconditional_one_off_prices_are_eligible(kind, extra):
    money = {"@type": kind, "priceCurrency": "USD", "price": "9.99", "valueAddedTaxIncluded": True}
    assert links._unit_price({"priceSpecification": money}) == 999
    with pytest.raises(VerificationError, match="price_unverified"):
        links._unit_price({"priceSpecification": {**money, **extra}})
    # Page-local references may carry graph metadata but never erase price conditions.
    linked = {"@type": "Offer", "availability": "InStock", "priceSpecification": {"@id": "#unit"}}
    graph = [dict(PRODUCT, offers=linked), {"@id": "#unit", **money, **extra}]
    with pytest.raises(VerificationError, match="price_unverified"):
        links._page_item(_html({"@context": "https://schema.org", "@graph": graph}), URL, "A_00-9")


@pytest.mark.parametrize("key", ["billingDuration", "billingIncrement", "unitCode", "minPrice", "maxPrice"])
def test_conditional_outer_offer_is_refused_even_with_simple_inner_price(key):
    for offer in ({"priceCurrency": "USD", "price": "9.99"},
                  {"priceSpecification": {"@type": "PriceSpecification", "priceCurrency": "USD", "price": "9.99"}}):
        with pytest.raises(VerificationError, match="price_unverified"):
            links._unit_price({**offer, key: "1"})


def test_offer_sku_and_root_relative_paths_must_agree():
    product = dict(PRODUCT, offers=[dict(OFFER, sku="A_00-9", url=PATH)])
    del product["sku"]
    markup = _html([{"@type": "BreadcrumbList"}, product]).replace(URL.encode(), PATH.encode())
    assert links._page_item(markup, URL, "A_00-9") == (
        "structured", "Seed Tray", "Garden", 125, "A_00-9", "/checkout?sku=A_00-9&quantity=1")
    with pytest.raises(VerificationError):
        links._page_item(markup, URL, "a_00-9")


@pytest.mark.parametrize("doc,reason", [
    ([PRODUCT, PRODUCT], "product_ambiguous"),
    (dict(PRODUCT, offers=[OFFER, OFFER]), "product_ambiguous"),
    (dict(PRODUCT, offers=dict(OFFER, **{"@type": "AggregateOffer"})), "product_ambiguous"),
    (dict(PRODUCT, hasVariant=[{"sku": "A_00-9"}]), "product_ambiguous"),
    (dict(PRODUCT, offers={"@id": "https://elsewhere.example/path#offer"}), "product_metadata_invalid"),
    ([PRODUCT, {"@type": "Brand", "@id": "#b"}, {"@type": "Brand", "@id": URL + "#b"}], "product_ambiguous"),
    (dict(PRODUCT, brand=[{"name": "Garden"}, {"name": "Other"}]), "product_ambiguous"),
    (dict(PRODUCT, url="https://elsewhere.example" + PATH), "product_url_mismatch"),
    (dict(PRODUCT, **{"@id": "https://elsewhere.example#product"}), "product_url_mismatch"),
    (dict(PRODUCT, **{"@context": "https://elsewhere.example"}), "product_metadata_invalid"),
    (dict(PRODUCT, offers=dict(OFFER, url="//elsewhere.example" + PATH)), "product_url_mismatch"),
    (dict(PRODUCT, offers=dict(OFFER, sku="DIFFERENT")), "variant_mismatch"),
    (dict(PRODUCT, offers=dict(OFFER, availability="OutOfStock")), "out_of_stock"),
    (dict(PRODUCT, offers=dict(OFFER, price="1.2501")), "price_unverified"),
    (dict(PRODUCT, offers=dict(OFFER, priceCurrency="CAD")), "price_unverified"),
    (dict(PRODUCT, offers=dict(OFFER, priceSpecification={"price": 2})), "price_unverified"),
    (dict(PRODUCT, offers=dict(OFFER, acceptedPaymentMethod="GiftCard")), "payment_method_unsupported"),
    (dict(PRODUCT, offers=dict(OFFER, checkoutPageURLTemplate="https://elsewhere.example/cart/{id}")),
     "checkout_unverified"),
    (dict(PRODUCT, offers=dict(OFFER, checkoutPageURLTemplate="https://" + HOST + "/checkout?id={id}&url=bad")),
     "checkout_unverified"),
    ([{"@type": "WebPage"}] * 257, "product_metadata_invalid"),
    (dict(PRODUCT, description="x" * (256 * 1024)), "product_metadata_invalid"),
])
def test_conflicting_or_incomplete_product_evidence(doc, reason):
    with pytest.raises(VerificationError, match=reason):
        links._page_item(_html(doc), URL, "A_00-9")


def test_duplicate_json_members_and_explicit_no_cards():
    with pytest.raises(VerificationError, match="product_ambiguous"):
        links._page_item(_html(PRODUCT).replace(b'"sku":', b'"sku":"other","sku":'), URL, "A_00-9")
    with pytest.raises(links.StoreSide, match="card_not_accepted"):
        links._page_item(_html(dict(PRODUCT, offers=dict(OFFER, acceptedPaymentMethod=["Cash"]))), URL, "A_00-9")


@pytest.mark.parametrize("variant", ["A.9", "sku?next", "#foo", "a/../b", "A+1", "sku%40", "a" * 65, "000", "\n"])
def test_template_substitution_is_not_a_path_escape(variant):
    with pytest.raises(VerificationError, match="checkout_unverified"):
        links._checkout_path(HOST, "https://" + HOST + "/cart/{id}", variant)


@pytest.mark.parametrize("sku", ["confirm", "pay", "clear", "PLACE-order", "submit_payment"])
def test_reserved_cart_action_can_only_appear_as_an_explicit_item_parameter(sku):
    with pytest.raises(VerificationError, match="checkout_unverified"):
        links._checkout_path(HOST, "https://" + HOST + "/checkout/{id}", sku)
    assert links._checkout_path(HOST, "https://" + HOST + "/cart?sku={id}", sku) == "/cart?sku=" + sku


def _micro():
    og = {"og:title": "Seed Tray", "og:url": URL, "og:type": "product", "og:availability": "instock",
          "product:price:amount": "1.25", "product:price:currency": "USD"}
    meta = "".join(f'<meta property="{k}" content="{v}">' for k, v in og.items())
    return (CANONICAL + NATIVE + meta + '<div itemscope itemtype="https://schema.org/Product">'
            '<h1 itemprop="name">Seed Tray</h1><dd itemprop="sku" data-product-sku>A_00-9</dd>'
            '<h2 itemprop="brand" itemscope itemtype="http://schema.org/Brand"><span itemprop="name">Garden</span></h2>'
            '<div itemprop="offers" itemscope itemtype="http://schema.org/Offer">'
            '<meta itemprop="availability" content="https://schema.org/InStock">'
            '<meta itemprop="price" content="1.25"><meta itemprop="priceCurrency" content="USD"></div>'
            + FORM + '</div>')


def test_identical_offer_currency_only_and_product_brand_agreement():
    currency = '<meta itemprop="priceCurrency" content="USD">'
    raw = _micro().replace(currency, currency * 2).replace('content="Seed Tray"', 'content=" Seed Tray "')
    assert links._page_item(raw.encode(), URL, "15")[3] == 125
    for other in (raw.replace(currency, currency.replace("USD", "CAD"), 1),
                  raw + '<meta property="product:brand" content="Other">',
                  raw.replace('content="1.25"', 'content="1.26"', 1)):
        with pytest.raises(VerificationError):
            links._page_item(other.encode(), URL, "15")


def test_bigcommerce_microdata_scopes_the_native_form_and_requires_open_graph():
    card = FORM.replace("data-cart-item-add", "data-cart-item-add-from-card").replace('value="15"', 'value="99"')
    raw = (_micro() + card).encode()
    assert links._page_item(raw, URL, "15") == ("bigcommerce", "Seed Tray", "Garden", 125, "A_00-9", None)
    for wrong in ("99", "015", "A_00-9"):
        with pytest.raises(VerificationError):
            links._page_item(raw, URL, wrong)


@pytest.mark.parametrize("old,new", [
    ('content="1.25"', 'content="1.50"'),
    ('content="instock"', 'content="outofstock"'),
    ('itemprop="sku" data-product-sku', 'itemprop="sku"'),
    ('value="1"', 'value="2"'),
    ('</form>', '<select name="attribute[90]"></select></form>'),
    ('</form>', '<input name="product_id" value="15"></form>'),
    ('</form>', '</form>' + FORM.replace('value="15"', 'value="99"')),
    (FORM, ''),
    ('</form></div>', '</form></div>' + FORM),
])
def test_bigcommerce_conflict_is_never_resolved_by_first_match(old, new):
    with pytest.raises(VerificationError):
        links._page_item(_micro().replace(old, new, 1).encode(), URL, "15")


def test_bigcommerce_duplicate_responsive_controls_must_be_identical():
    doc = dict(PRODUCT, offers={k: v for k, v in OFFER.items() if k != "checkoutPageURLTemplate"})
    raw = _html(doc) + (NATIVE + FORM + FORM).encode()
    assert links._page_item(raw, URL, "15")[:5] == ("bigcommerce", "Seed Tray", "Garden", 125, "A_00-9")
    with pytest.raises(VerificationError):
        links._page_item(raw + FORM.replace("15", "99").encode(), URL, "15")
    inconsistent = (b'<meta property="product:price:amount" content="0.99">'
                    b'<meta property="product:price:currency" content="USD">')
    with pytest.raises(VerificationError, match="price_unverified"):
        links._page_item(raw + inconsistent, URL, "15")


@pytest.mark.parametrize("path", ["/category/seed-trays.html", "/listing/seed-trays", "/catalog/seed-trays"])
def test_bigcommerce_one_product_listing_is_not_item_evidence(path):
    assert links.product_page(path)
    url = "https://" + HOST + path
    doc = dict(PRODUCT, offers={k: v for k, v in OFFER.items() if k != "checkoutPageURLTemplate"})

    def page(nodes, form=FORM, meta=""):
        return _html(nodes).replace(URL.encode(), url.encode()) + (NATIVE + meta + form).encode()

    # The same path with an exact detail page can be valid. Each conflicting signal alone must refuse.
    assert links._page_item(page(doc), url, "15")[0] == "bigcommerce"
    for listing in ("CollectionPage", "SearchResultsPage", "ItemList", "OfferCatalog", ["WebPage", "ItemList"]):
        with pytest.raises(VerificationError, match="product_ambiguous"):
            links._page_item(page([{"@type": listing}, doc]), url, "15")
    with pytest.raises(VerificationError, match="product_ambiguous"):
        links._page_item(page(doc, meta='<meta property="og:type" content="website">'), url, "15")
    with pytest.raises(VerificationError, match="product_ambiguous"):
        links._page_item(page(doc, FORM.replace("data-cart-item-add", "data-cart-item-add-from-card")), url, "15")


def test_big_cartel_parent_id_does_not_replace_a_verified_add_control():
    doc = dict(PRODUCT, sku="923", offers=dict(OFFER, sku="000135"))
    del doc["offers"]["checkoutPageURLTemplate"]
    form = b'<form method="post" action="/cart"><input type="hidden" name="cart[add][id]" value="000135"></form>'
    assert links._page_item(_html(doc) + form, URL, "000135")[:5] == ("formpost", "Seed Tray", "Garden", 125, "000135")
    for other in (b"", form.replace(b"000135", b"135"), form.replace(b"/cart", b"/cart/add")):
        with pytest.raises(VerificationError):
            links._page_item(_html(doc) + other, URL, "000135")


@pytest.mark.parametrize("sku", ["000135", "KRP01076", "188ad7e4-2424-f0d0-9e49-dbe57a2c786c"])
def test_discovery_preserves_exact_storefront_ids(sku):
    raw = _html(dict(PRODUCT, sku=sku))
    assert links._discovered_id(raw, URL, False) == sku
    assert links._page_item(raw, URL, sku)[4] == sku


def test_discovery_never_uses_a_listing_or_unbound_identifier():
    assert links._discovered_id((NATIVE + FORM).encode() + _html(PRODUCT), URL, False) == "15"
    for raw in (_html([PRODUCT, PRODUCT]), _html([PRODUCT, {"@type": "ItemList"}]),
                _html(dict(PRODUCT, sku="")), _html(PRODUCT).replace(URL.encode(), b"https://other.example/p"),
                (NATIVE + FORM + FORM.replace('"15"', '"16"')).encode() + _html(PRODUCT)):
        with pytest.raises(VerificationError):
            links._discovered_id(raw, URL, False)
    item = {"id": 25, "permalink": URL}
    for docs in ([], [item, item], [dict(item, id=True)], [dict(item, permalink=URL + "-other")]):
        with pytest.raises(VerificationError):
            links._discovered_id(json.dumps(docs).encode(), URL, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("body,encoding,expected", [
    (b"", "identity", links._NoStoreApi),
    (b'{"code":"missing_product"}', "identity", VerificationError),
    (b"", "gzip", VerificationError),
])
async def test_only_empty_identity_json_404_can_fall_back(monkeypatch, body, encoding, expected):
    import httpx

    async def resolve(host):
        assert host == HOST
        return ["192.0.2.1"]

    async def respond(request):
        return httpx.Response(404, headers={"Content-Type": "application/json", "Content-Encoding": encoding},
                              stream=httpx.ByteStream(body))

    monkeypatch.setattr(links.pinned_fetch, "resolve_public_addresses", resolve)
    monkeypatch.setattr(links.pinned_fetch, "refused_lb_ip_digests", lambda: ())
    monkeypatch.setattr(links, "_PinnedTransport", lambda pins: httpx.MockTransport(respond))
    with pytest.raises(expected):
        await links._get(HOST, PATH, "application/json", lambda: None)


@pytest.mark.parametrize("path", ["/Nest-Drape-4", "/silk-screens/botanical-leaves-designer-silk-screen"])
def test_slug_preserves_case_and_requires_exact_page_proof(path):
    url = "https://" + HOST + path
    data = _html(PRODUCT).replace(URL.encode(), url.encode())
    assert links.product_page(path) and links.page_id(url, "A_00-9")
    assert links._page_item(data, url, "A_00-9")[:4] == ("structured", "Seed Tray", "Garden", 125)
    with pytest.raises(VerificationError):
        links._page_item(data, "https://" + HOST + path.swapcase(), "A_00-9")
    with pytest.raises(VerificationError):
        links._page_item(data, url, "a_00-9")


def test_slug_routes_are_not_arbitrary_paths():
    for path in ("/art-tools/Checkout-Now", "/admin-tools/Mixed-Case", "/delete-item/Gift-Box",
                 "/sign-in/Some-Product", "/art-tools/Mixed-Case?token=x", "/Art-Tools/%2FBrush-Kit",
                 "/art-tools/brush-kits/Big-Blue", "/art-tools/../admin", "/products/Foo-Bar/buy-item"):
        assert not links.product_page(path), path

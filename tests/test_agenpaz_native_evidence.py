"""Public, synthetic selection bodies only. No cart or buyer state."""
from hashlib import sha256
import json
import socket

import pytest

from scripts.agenpaz_native_evidence import inspect_native as inspect_selection
from scripts.replay_agenpaz_compatibility import replay

HOST = "demo.example.org"
URL = "https://" + HOST + "/products/seed-tray"
WOO = "https://" + HOST + "/product/seed-tray/"
SKU = "TRAY-01"


def inspect_native(*args):
    return inspect_selection(*args).evidence


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Native parser replay attempted network access")

    monkeypatch.setattr(socket, "getaddrinfo", unexpected)
    monkeypatch.setattr(socket.socket, "connect", unexpected)


def _shopify():
    option = {"id": "gid://shopify/ProductVariant/21", "title": "Green", "availableForSale": True,
              "currentlyNotInStock": False, "price": {"amount": "2.00", "currencyCode": "USD"}}
    product = {"id": "gid://shopify/Product/12", "handle": "seed-tray", "onlineStoreUrl": URL,
               "title": "Seed Tray", "vendor": "Garden", "availableForSale": True, "requiresSellingPlan": False,
               "variants": {"nodes": [option], "pageInfo": {"hasNextPage": False}}}
    node = {**option, "__typename": "ProductVariant", "product": product, "requiresShipping": True,
            "requiresComponents": False, "quantityRule": {"minimum": 1, "increment": 1, "maximum": None},
            "quantityPriceBreaks": {"nodes": []}}
    return {"data": {"node": node, "localization": {"country": {"isoCode": "US", "currency": {"isoCode": "USD"}}},
                     "shop": {"id": "gid://shopify/Shop/19", "primaryDomain": {"host": HOST}, "name": "Garden"}}}


def _woo():
    return {"id": 21, "permalink": WOO, "type": "simple", "name": "Seed Tray", "brands": [{"name": "Garden"}],
            "is_in_stock": True, "is_purchasable": True, "has_options": False,
            "prices": {"currency_code": "USD", "price": "200", "currency_minor_unit": 2},
            "add_to_cart": {"minimum": 1, "maximum": 3}}


def _html(extra="", **fields):
    offer = {"@type": "Offer", "price": "2.00", "priceCurrency": "USD", "availability": "InStock", **fields}
    doc = {"@context": "https://schema.org", "@type": "Product", "name": "Seed Tray", "brand": "Garden",
           "sku": SKU, "offers": offer}
    return (f'<link rel="canonical" href="{URL}"><script type="application/ld+json">{json.dumps(doc)}</script>'
            + extra).encode()


def _raw(body):
    return json.dumps(body).encode()


def test_shopify_needs_one_matching_public_us_variant():
    body = _shopify()
    assert inspect_native("shopify_graphql", URL, "21", _raw(body)) == "shopify"
    assert inspect_native("shopify_graphql", URL, "12", _raw(body)) == "unverified"
    assert inspect_native("shopify_graphql", URL, "21", _raw(dict(body, errors=[{}]))) == "unverified"
    node = body["data"]["node"]
    node["price"] = {"amount": "2.50", "currencyCode": "USD"}
    assert inspect_native("shopify_graphql", URL, "21", _raw(body)) == "unverified"
    node["price"]["amount"] = "2.00"
    node["product"]["variants"]["nodes"] *= 2
    assert inspect_native("shopify_graphql", URL, "21", _raw(body)) == "unverified"


@pytest.mark.parametrize("key,value", [("availableForSale", False), ("currentlyNotInStock", True),
                                       ("requiresShipping", False), ("requiresComponents", True)])
def test_shopify_refusals(key, value):
    body = _shopify()
    body["data"]["node"][key] = value
    assert inspect_native("shopify_graphql", URL, "21", _raw(body)) == "unverified"


def test_woo_requires_simple_item_exact_url_and_id_and_usd():
    body = _woo()
    assert inspect_native("woo_json", WOO, "21", _raw(body)) == "woocommerce"
    assert inspect_native("woo_json", WOO, "22", _raw(body)) == "unverified"
    assert inspect_native("woo_json", WOO, "21", _raw([body])) == "unverified"
    for changes in ({"permalink": URL}, {"is_on_backorder": True}, {"type": "variable"}, {"is_in_stock": False},
                    {"prices": dict(body["prices"], currency_code="CAD")}):
        assert inspect_native("woo_json", WOO, "21", _raw({**body, **changes})) == "unverified"


def test_bigcommerce_needs_agreeing_form_product_id():
    form = ('<meta name="generator" content="BigCommerce"><form action="/cart.php" method="post">'
            '<input name="product_id" value="21"></form>')
    assert inspect_native("html", URL, "21", _html(form)) == "bigcommerce"
    assert inspect_native("html", URL, SKU, _html(form)) == "unverified"
    assert inspect_native("html", URL, "21", _html(form + form.replace("21", "22"))) == "unverified"


@pytest.mark.parametrize("method", ["get", "post"])
def test_generic_form_proof_is_bound_to_sku_and_host(method):
    form = f'<form method="{method}" action="/basket/add"><input name="id" value="{SKU}"></form>'
    assert inspect_native("html", URL, SKU, _html(form)) == "form"
    assert inspect_native("html", URL, SKU, _html(form.replace(SKU, "TRAY-02"))) == "unverified"
    foreign = form.replace("/basket/add", "https://other.example.org/basket/add")
    assert inspect_native("html", URL, SKU, _html(foreign)) == "unverified"


def test_structured_link_needs_same_store_and_positive_selection():
    template = f"https://{HOST}/checkout?sku={{id}}&quantity=1"
    body = _html(checkoutPageURLTemplate=template)
    assert inspect_native("html", URL, SKU, body) == "structured"
    assert inspect_native("html", URL, SKU.lower(), body) == "unverified"
    assert inspect_native("html", URL, SKU, _html()) == "unverified"
    for changes in ({"availability": "OutOfStock"}, {"priceCurrency": "CAD"},
                    {"checkoutPageURLTemplate": template.replace(HOST, "other.example.org")}):
        invalid = _html(**{"checkoutPageURLTemplate": template, **changes})
        assert inspect_native("html", URL, SKU, invalid) == "unverified"


@pytest.mark.parametrize("kind,url,variant,body,limit", [
    ("shopify_graphql", URL, "21", _raw(_shopify()), 65536),
    ("woo_json", WOO, "21", _raw(_woo()), 524288),
    ("html", URL, SKU, _html(checkoutPageURLTemplate="https://" + HOST + "/cart/{id}"), 2097152),
])
def test_invalid_captures_are_unverified(kind, url, variant, body, limit):
    for invalid in (url + "?x=1", url.replace(HOST, "elsewhere.example.org"), url.replace("https:", "http:"),
                    url.replace(HOST, "127.0.0.1"), url + "#handoff"):
        assert inspect_native(kind, invalid, variant, body) == "unverified"
    for invalid in (b"", b"not a product", b"\xff", b'{"id":21,"id":21}', body.ljust(limit + 1)):
        assert inspect_native(kind, url, variant, invalid) == "unverified"
    assert inspect_native("other", url, variant, body) == "unverified"


def test_replay_pins_native_and_negotiated_ucp_captures(tmp_path):
    version = "2026-04-08"
    endpoint = f"https://{HOST}/api/ucp/mcp"

    def profile(v):
        return {"version": v, "capabilities": {
            "dev.ucp.shopping.catalog.lookup": [{"version": v}],
            "dev.ucp.shopping.checkout": [{"version": v}]},
            "services": {"dev.ucp.shopping": [{"version": v, "transport": "mcp", "endpoint": endpoint}]}}

    root = profile("2026-08-25")
    root["supported_versions"] = {version: f"https://{HOST}/.well-known/ucp/{version}"}
    variant = {"id": "21", "price": {"amount": 200, "currency": "USD"}, "availability": {"available": True}}
    lookup = {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {
        "ucp": dict(profile(version), status="success"), "products": [{"url": WOO, "variants": [variant]}]}}}
    parts = {"native": _woo(), "ucp": {"ucp": root}, "compat": {"ucp": profile(version)}, "lookup": lookup}
    manifest = tmp_path / "samples.json"

    def run():
        hashes = {}
        for name, obj in parts.items():
            raw = _raw(obj)
            (tmp_path / f"one.{name}").write_bytes(raw)
            hashes[name] = sha256(raw).hexdigest()
        manifest.write_bytes(_raw([{"id": "one", "url": WOO, "variant_id": "21", "kind": "woo_json",
                                    "sha256": hashes}]))
        return replay(manifest)[0]

    expected = {"id": "one", "native_evidence": "woocommerce", "reason": None,
                "profile_checkout": "advertised", "ucp_checkout": "advertised", "ucp_catalog": "match",
                "guest_checkout": "unverified", "payment": "unverified"}
    assert run() == expected
    variant["price"]["amount"] = 250
    assert run() == dict(expected, ucp_catalog="conflict")
    parts["compat"]["ucp"]["services"]["dev.ucp.shopping"][0]["endpoint"] = "https://other.example.org/api/ucp/mcp"
    assert run() == dict(expected, ucp_checkout="unverified", ucp_catalog="unverified")
    del parts["ucp"]
    assert run() == dict(expected, profile_checkout="unverified", ucp_checkout="unverified", ucp_catalog="unverified")
    (tmp_path / "one.native").write_bytes(b"changed")
    with pytest.raises(ValueError, match="hash"):
        replay(manifest)


@pytest.mark.parametrize("key", ["../unsafe", "a/b", "", ".", "bad?"])
def test_replay_only_accepts_simple_identifiers(tmp_path, key):
    manifest = tmp_path / "samples.json"
    manifest.write_bytes(_raw([{"id": key, "url": URL, "variant_id": SKU}]))
    with pytest.raises(ValueError, match="identifier"):
        replay(manifest)


@pytest.mark.parametrize("limits,stock,expected", [
    ('min="1" data-quantity-min="0" data-quantity-max="0"', 'in stock', 'bigcommerce'),
    ('max="1" step="1"', 'instock', 'bigcommerce'),
    ('min="2"', 'instock', 'unverified'),
    ('data-quantity-min="2"', 'instock', 'unverified'),
    ('max="0"', 'instock', 'unverified'),
    ('data-quantity-max="-1"', 'instock', 'unverified'),
    ('step="2"', 'instock', 'unverified'),
    ('min="1"', 'out of stock', 'unverified'),
])
def test_bigcommerce_one_unit_and_consistent_stock(limits, stock, expected):
    form = ('<meta name="generator" content="BigCommerce">'
            f'<meta property="product:availability" content="{stock}">'
            '<form action="/cart.php" method="post"><input name="product_id" value="21">'
            f'<input name="qty[]" value="1" {limits}></form>')
    assert inspect_native("html", URL, "21", _html(form)) == expected


@pytest.mark.parametrize("inside,before,after,expected", [
    ('<input name="qty[]" type="tel" value="1">', '', '', 'bigcommerce'),
    ('<button type="submit">Add</button>', '', '<input form="search" name="qty[]" value="2">', 'bigcommerce'),
    ('', '', '<input form="cart" name="qty[]" min="2" value="2">', 'unverified'),
    ('', '<input form="cart" name="qty[]" value="2">', '', 'unverified'),
    ('<input name="qty[]" value="1">', '', '<button form="cart" name="qty[]" value="2">Add</button>', 'unverified'),
    ('<button type="submit" name="qty[]" value="2">Add</button>', '', '', 'unverified'),
    ('<input name="qty[]" value="1"><button name="qty[]" value="2">Add</button>', '', '', 'unverified'),
    ('<input type="submit" name="qty[]" value="1">', '', '', 'unverified'),
    ('<input type="checkbox" name="qty[]" value="1">', '', '', 'unverified'),
    ('<input form="other" name="qty[]" value="1">', '', '', 'unverified'),
    ('<fieldset disabled><input name="qty[]" value="1"></fieldset>', '', '', 'unverified'),
    ('<button disabled>Add</button>', '', '', 'unverified'),
    ('<input name="qty[]" value="1" data-available-stock="0">', '', '', 'unverified'),
    ('', '', '<meta name="product:availability" content="out of stock">', 'unverified'),
])
def test_bigcommerce_form_owner_and_submit_controls(inside, before, after, expected):
    form = ('<meta name="generator" content="BigCommerce">' + before
            + '<form id="cart" action="/cart.php" method="post"><input name="product_id" value="21">'
            + inside + '</form>' + after)
    assert inspect_native("html", URL, "21", _html(form)) == expected


def _woo_pair():
    parent = dict(_woo(), id=20, type="variable", variations=[{"id": 21}], brands=[{"id": 1, "name": "Garden"}],
                  attributes=[dict(name="Size", has_variations=True, taxonomy="pa_size",
                                   terms=[dict(name="Small", slug="small")])])
    child = dict(_woo(), type="variation", parent=20, permalink=WOO + "?attribute_pa_size=small", brands=[],
                 prices=dict(price="6950", currency_minor_unit=3, currency_code="USD"))
    return parent, child


@pytest.mark.parametrize("multiple,expected", [(1, True), (2, False), (0, False), (True, False), ("1", False), (None, False)])
def test_woo_single_unit_multiple_for_simple_item_and_both_variation_records(multiple, expected):
    limits = dict(minimum=1, maximum=3, multiple_of=multiple)
    assert (inspect_native("woo_json", WOO, "21", _raw(dict(_woo(), add_to_cart=limits))) == "woocommerce") == expected
    for index in (0, 1):
        parent, child = _woo_pair()
        (parent, child)[index]["add_to_cart"] = limits
        result = inspect_selection("woo_variation", WOO, "21", _raw(child), parent=_raw(parent))
        assert (result.minor == 695) == expected


@pytest.mark.parametrize("change", [
    {"id": 22}, {"parent": 19}, {"type": "simple"}, {"is_in_stock": False}, {"is_on_backorder": True},
    {"brands": [{"id": 2}]}, {"permalink": WOO}, {"permalink": WOO + "?attribute_pa_size=large"},
    {"permalink": WOO + "?attribute_pa_size=small&attribute_pa_size=small"},
    {"prices": dict(price="6951", currency_minor_unit=3, currency_code="USD")},
    {"prices": dict(price="6950", currency_minor_unit=3, currency_code="CAD")},
    {"add_to_cart": dict(minimum=2, maximum=5)},
])
def test_woo_option_needs_exact_available_child(change):
    parent, child = _woo_pair()
    proof = inspect_selection("woo_variation", WOO, "21", _raw({**child, **change}), parent=_raw(parent))
    assert proof.minor is None


def test_woo_option_replay_requires_both_pinned_bodies(tmp_path):
    parent, child = _woo_pair()
    manifest = tmp_path / "manifest.json"
    row = dict(id="tray", kind="woo_variation", url=WOO, variant_id="21", sha256={})
    for part, body in (("native", child), ("parent", parent)):
        (tmp_path / ("tray." + part)).write_bytes(_raw(body))
        row["sha256"][part] = sha256(_raw(body)).hexdigest()
        manifest.write_bytes(_raw([row]))
        if part == "native":
            with pytest.raises(ValueError):
                replay(manifest)
    assert replay(manifest)[0]["native_evidence"] == "woocommerce"
    assert inspect_selection("woo_variation", WOO, "21", _raw(child), parent=_raw(parent)).minor == 695
    (tmp_path / "tray.parent").write_bytes(_raw({**parent, "id": 22}))
    with pytest.raises(ValueError):
        replay(manifest)

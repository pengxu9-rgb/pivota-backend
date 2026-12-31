"""Localized offers are diagnostics for an offline capture only."""
from hashlib import sha256
import json

import pytest

from scripts.replay_agenpaz_compatibility import replay
from scripts.shopline_market import localized_offer
from tests.test_agenpaz_merchant_controls import URL, VID
from tests.test_merchant_actions import preload

PATH = "/en-us/products/example"
LOCAL = URL.replace("/products/example", PATH)
REQUEST = PATH + "?country=US"


def localized():
    uri = dict(alias="ProductsDetail", isExact=True, params={"uniqueKey": "example"},
               query={"country": "US"}, url=REQUEST, root_url="/en-us")
    state = dict(designMode=False, uri=uri, handle="demo", merchantId="123", storeId="1756288624321",
                 currency="USD", themeId="123", themeName="test", storeThemeName="trial", themeVersion="1.0",
                 themeTypeVersion=1, updateMode=1, locale="en", customerCountry="JP", routes={"root": "/en-us/"})
    script = "window.__LE__ = true;if(!window.Shopline){ window.Shopline = {} };"
    script += "".join(f"Shopline.{k}={json.dumps(v)};" for k, v in state.items())
    form = f'''<form method="post" action="/en-us/localization">
    <input type="hidden" name="return_to" value="{REQUEST}">
    <input type="hidden" name="country_code" value="US">
    <input type="hidden" name="locale_code" value="en"></form>'''
    item = preload().split('<input type="hidden" name="country_code"')[0].replace("/products/example", PATH)
    return f"<script>{script}</script>" + item + form


@pytest.mark.parametrize("refresh", [True, False])
def test_localized_replay_never_supplies_a_cart_or_protocol_price(tmp_path, refresh):
    text = localized()
    if refresh:
        text += '<noscript><meta http-equiv="refresh" content="0; url=https://other.example/"></noscript>'
    raw = text.encode()
    (tmp_path / "us.native").write_bytes(raw)
    manifest = tmp_path / "manifest.json"
    row = dict(id="us", url=LOCAL, variant_id=VID, kind="html", sha256={"native": sha256(raw).hexdigest()})
    manifest.write_text(json.dumps([row]))
    result, = replay(manifest)
    assert result["shopline_market"] == dict(market="US", currency="USD", unit_price_minor=1250,
                                             customer_country="JP", meta_refresh=refresh)
    for key in ("native_evidence", "ucp_catalog", "ucp_checkout", "guest_checkout", "payment"):
        assert result[key] == "unverified"


@pytest.mark.parametrize("old,new", [
    ("country=US", "country=CA"), ('"country": "US"', '"country": "CA"'), ('name="country_code"', 'disabled name="country_code"'),
    ('Shopline.handle="demo"', 'Shopline.handle="other"'), ('Shopline.currency="USD"', 'Shopline.currency="EUR"'),
    ('Shopline.designMode=false', 'Shopline.designMode=true'), ('currencyCode="USD"', 'currencyCode="EUR"'),
    ('name="country_code" value="US"', 'name="country_code" value="JP"'),
    ('"price": "12.50"', '"price": "13.50"'), ('"inventory_quantity": 1', '"inventory_quantity": 0'),
    ("InStock", "SoldOut"), ('"vendor": "Garden"', '"vendor": "Elsewhere"'),
    ("Shopline.locale=", "Shopline.currency=\"USD\";Shopline.locale="),
    ("<script>", "<script src='other'>"), ("</form>", ""), ("</form>", '</form><input name="currency" value="JPY">'),
])
def test_missing_or_conflicting_market_is_unverified(old, new):
    text = localized()
    assert old in text
    assert localized_offer(LOCAL, VID, text.replace(old, new).encode()) is None


def test_localized_offer_requires_exact_page_and_sku():
    raw = localized().encode()
    for url, sku in ((URL, VID), (LOCAL, VID[:-1] + "9"), (LOCAL + "?country=US", VID),
                     (LOCAL.replace("demo.", "other."), VID)):
        assert localized_offer(url, sku, raw) is None


@pytest.mark.parametrize("statement", [
    'Shopline["currency"]="CAD";', 'Shopline["customerCountry"]="US";', "window.Shopline['designMode']=true;",
    'Shopline["handle"]="other";', 'Shopline.storeId="1555555555555";', 'Shopline.uri["domain"]="other";',
    'Object.assign(window.Shopline, {currency:"JPY"});', 'Shopline.customerCountry /* changed */ = "US";',
    'Shopline.isLogin=true;',
])
def test_localized_offer_rejects_overrides(statement):
    raw = (localized() + f"<script>{statement}</script>").encode()
    assert localized_offer(LOCAL, VID, raw) is None


def test_localized_offer_allows_guest_and_read_only_copy():
    page = localized() + '<script>Shopline.isLogin=false; const copy = Object.assign({}, Shopline);</script>'
    assert localized_offer(LOCAL, VID, page.encode()) == localized_offer(LOCAL, VID, localized().encode())


@pytest.mark.parametrize("before", [False, True])
@pytest.mark.parametrize("statement", [
    'Shopline.customer={"id":123};', 'Shopline["customer"].id=123;', 'Shopline.isLogin=true;',
    'Shopline.locale="fr";', 'window.Shopline["locale"] /* override */ = "fr";', 'Shopline.currency="CAD";',
    'Shopline = {};', 'window["Shopline"]={customerCountry:"CA"};', 'window.Shopline=other;',
    'window.Shopline[m]=v;', 'Shopline["loc" + "ale"]="fr";', 'Shopline.customer=null;Shopline.customer=null;',
    '(window.Shopline).currency="JPY";', '(Shopline).customerCountry="JP";',
    '(Shopline.uri).domain="other.example";', '(Shopline).isLogin=true;',
    '((window["Shopline"])["locale"])="fr";', '((Shopline.routes)).root="/fr/";',
])
def test_localized_offer_refuses_conflicting_theme_state(statement, before):
    extra = f"<script>{statement}</script>"
    page = extra + localized() if before else localized() + extra
    assert localized_offer(LOCAL, VID, page.encode()) is None


def test_localized_offer_allows_guest_and_guarded_initializers():
    script = ('window.Shopline=window.Shopline||{},window.Shopline.analytics={};'
              'window.Shopline||(window.Shopline={}),window.Shopline.customer=null;'
              'const locale=((Shopline).locale);')
    page = localized() + f"<script>{script}</script>"
    assert localized_offer(LOCAL, VID, page.encode())["unit_price_minor"] == 1250

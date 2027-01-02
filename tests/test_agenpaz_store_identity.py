"""Store identity and market regressions. Only fixtures and local transports."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from scripts.agenpaz_native_evidence import inspect_native
from services.payment_orchestration import agenpaz_eligibility as policy, merchant_controls, shoplazza_identity
from services.payment_orchestration import storefront_links as links, ucp_catalog_first as ucp
from services.reap_agentic_purchase import PurchaseRefused
from tests.test_agenpaz_merchant_controls import HOST, OPTION, PARENT, SHOP, URL, VID, shopline
from tests.test_merchant_actions import ajax, exercise, preload

DOMAIN = "garden.example"
CUSTOM = URL.replace(HOST, DOMAIN)
SL = '{"garden.example":{"id":"1756288624321","handle":"demo"}}'
SZ = '{"garden.example":{"id":"12543","slug":"flowers","name":"Florist"}}'


def custom():
    return shopline().replace(HOST, DOMAIN)


def blank():
    settings = ('{routes:{root:""},currency_code:"USD",shop:{"shop_id":"12543","shop_name":"Florist",'
                '"shop_env":0,"wholesale_enabled":false},slug:"flowers",store_trial:false,password_enabled:false,'
                'namespace:"production",market:{"market_currency":null,"market_domain":null},'
                'app_root_domain:"shoplazza.com",meta:{page:{"template_name":"product","resource_id":"'
                + PARENT + '"}},sa_web_url:"https://r.shoplazza.com/?store_id=12543",'
                'sa_server_url:"https://r.shoplazza.com/sa?project=production&store_id=12543"}')
    return ('<meta property="og:site_name" content="Florist"><script>window.C_SETTINGS='
            + settings + shoplazza_identity.SUFFIX + "</script>" + ajax().replace('"vendor": "Garden"', '"vendor": ""'))


def enable(monkeypatch):
    monkeypatch.setenv(merchant_controls.DOMAINS, SL)
    monkeypatch.setenv(shoplazza_identity.PINS, SZ)


@pytest.mark.parametrize("url,variant,build,flag,pin,label", [
    (CUSTOM, VID, custom, merchant_controls.DOMAINS, SL, "shopline_domain"),
    (SHOP, OPTION, blank, shoplazza_identity.PINS, SZ, "shoplazza_store_ajax"),
])
def test_exact_pin(monkeypatch, url, variant, build, flag, pin, label):
    raw = build().encode()
    for bad in ("", "{}", "*", pin.replace(DOMAIN, "www." + DOMAIN), pin.replace(DOMAIN, "*"),
                pin.replace('id":"1', 'id":"9'), pin.replace('"id":', '"id":"bad","id":'), pin[:-1]+","+pin[1:]):
        monkeypatch.setenv(flag, bad)
        assert inspect_native("html", url, variant, raw).minor is None
    monkeypatch.setenv(flag, pin)
    proof = inspect_native("html", url, variant, raw)
    assert (proof.evidence, proof.minor) == (label, 1250)
    mode, title, name, minor, ids, binding = links._page_item(raw, url, variant, replay=True)
    assert ucp.Compatibility(version="v2").advisory(mode, binding)["checkout_compatibility"]["native_evidence"] == label
    assert label not in str(ucp.Compatibility().advisory(mode, binding))
    if build is blank:
        assert name == "Florist" and "Florist" not in title and ids == (PARENT, "TRAY-B")
        assert "flowers" not in binding and "12543" not in binding
    else:
        monkeypatch.setenv(links.live.ANY_ITEM, "1")
        monkeypatch.setenv(merchant_controls.HOSTS, DOMAIN)
        monkeypatch.setenv("AGENPAZ_STRUCTURED_LINK_ENABLED", "1")
        selection = SimpleNamespace(store=SimpleNamespace(merchant_domain=DOMAIN), quantity=1,
                                    platform=mode, variant_id=variant, checkout_path=binding)
        assert links.checkout_url(selection, "clk_abcdef") == f"https://{DOMAIN}/cart/{VID}:1?pvt_click_id=clk_abcdef"
        monkeypatch.setenv(flag, pin.replace("demo", "swapped"))
        assert links.checkout_url(selection, "clk_abcdef") is None


@pytest.mark.parametrize("old,new", [
    ('"customerCountry": "US"', '"customerCountry": "JP"'), ('"customerCountry": "US",', ''),
    ('"currency": "USD"', '"currency": "JPY"'), ('"currency": "USD"', '"currency":"USD","currency":"USD"'),
    ('"designMode": false', '"designMode": true'), ('"customer": null', '"customer": {}'),
    ('"domain": "garden.example"', '"domain": "elsewhere.example"'), ('"handle": "demo"', '"handle": "other"'),
    ('"path": "/products/example"', '"path": "/products/other"'), ('"1756288624321"', '"1756288624322"'),
    ('<script>', '<script src="/remote">'), ('<script>', '<script>window.Shopline = {};</script><script>'),
    ('<script>', '<script>window.Shopline = null;</script><script>'),
    ('<script>', '<script>window.Shopline.currency = "JPY";</script><script>'),
    ('<script>', '<script>window.Shopline.customerCountry = "JP";</script><script>'),
    ('<script>', '<input name="country_code" value="JP"><script>'),
    ('<script>', '<select name="country_code"><option selected value="DE"></option></select><script>'),
])
def test_custom_domain_conflicts(monkeypatch, old, new):
    enable(monkeypatch)
    assert old in custom()
    assert inspect_native("html", CUSTOM, VID, custom().replace(old, new).encode()).minor is None


@pytest.mark.parametrize("worker", [False, True])
@pytest.mark.parametrize("url,sku,build,old,new", [
    (SHOP, OPTION, ajax, '"vendor":', '"brand": "Other", "vendor":'),
    (SHOP, OPTION, ajax, '"inventory_quantity":', '"vendor": "Other", "inventory_quantity":'),
    (SHOP, OPTION, ajax, '"inventory_quantity":', '"brand": "Other", "inventory_quantity":'),
    (URL, VID, preload, '"price_min":', '"inventory_quantity": 0, "price_min":'),
    (URL, VID, preload, '"inventory_quantity":', '"vendor": "Other", "inventory_quantity":'),
    (URL, VID, preload, '"inventory_quantity":', '"brand": "Other", "inventory_quantity":'),
    (URL, VID, preload, '"inventory_quantity":', '"available_quantity": 0, "inventory_quantity":'),
    (CUSTOM, VID, custom, 'min="1"', 'min="1" max="0.0"'),
    (CUSTOM, VID, custom, 'min="1"', 'min="1" max="0.5"'),
    (CUSTOM, VID, custom, 'min="1"', 'min="1" max="0.99999999999999999999"'),
    (CUSTOM, VID, custom, 'min="1"', 'min="1" max="-1"'),
    (CUSTOM, VID, custom, 'min="1"', 'min="1" max="NaN"'),
])
def test_selection_and_recheck_refuse_conflicting_evidence(monkeypatch, worker, url, sku, build, old, new):
    from services.payment_orchestration import merchant_actions

    enable(monkeypatch)
    monkeypatch.setenv(links.live.ANY_ITEM, "1")
    for flag in (merchant_actions.HOSTS, merchant_controls.HOSTS):
        monkeypatch.setenv(flag, links.urlsplit(url).hostname)
    page = build()
    assert old in page
    assert links._page_item(page.encode(), url, sku, worker_action=worker)[3] == 1250
    with pytest.raises(ValueError):
        links._page_item(page.replace(old, new).encode(), url, sku, worker_action=worker)


@pytest.mark.parametrize("maximum", ["1", "1.0", "1.5", "99999"])
def test_shopline_quantity_allows_one(monkeypatch, maximum):
    enable(monkeypatch)
    raw = custom().replace('min="1"', f'min="1" max="{maximum}"')
    assert inspect_native("html", CUSTOM, VID, raw.encode()).minor == 1250


@pytest.mark.parametrize("old,new", [
    ('"shop_id":"12543"', '"shop_id":"12541"'), ('"shop_env":0', '"shop_env":false'),
    ('"shop_name":"Florist"', '"shop_name":"Other"'), ('slug:"flowers"', 'slug:"garden"'),
    ('"resource_id":"' + PARENT, '"resource_id":"' + OPTION), ('store_id=12543', 'store_id=12545'),
    ('store_trial:false', 'store_trial:true'), ('password_enabled:false', 'password_enabled:true'),
    ('"wholesale_enabled":false', '"wholesale_enabled":true'), ('"production"', '"test"'),
    ('market_currency":null', 'market_currency":"JPY"'), ('currency_code:"USD"', 'currency_code:"EUR"'),
    ('currency_code:"USD"', 'currency_code:"USD",currency_code:"EUR"'), ('shop:{', 'shop:fn({'),
    ('"shop_id":', '"shop_id":"12543","shop_id":'), ('content="Florist"', 'content="Other"'),
    ('<meta property="og:site_name"', '<meta property="og:site_name" content="Florist"><meta property="og:site_name"'),
    ('window.C_SETTINGS=', 'window.C_SETTINGS={};window.C_SETTINGS='), ('<script>', '<script src="/remote">'),
    ('<script>', '<script>window.C_SETTINGS.shop.shop_id="2";</script><script>'),
    ('<script>', '<meta property="product:brand" content="Other"><script>'),
    ('<script>', '<meta property="og:brand" content="Florist"><script>'),
    ('<script>', '<meta property="product:seller" content="Another"><script>'),
    ('"vendor": ""', '"vendor": "", "currency_code":"EUR"'),
    ('"vendor": "",', ''), ('"vendor": ""', '"vendor": null'), ('"vendor": ""', '"vendor": "", "seller":"other"'),
    ('"vendor": ""', '"vendor": "", "merchant_id":"other"'), (' checked', ''),
])
def test_store_identity_conflicts(monkeypatch, old, new):
    enable(monkeypatch)
    assert old in blank()
    assert inspect_native("html", SHOP, OPTION, blank().replace(old, new).encode()).minor is None


@pytest.mark.parametrize("case", ["ok", "changed", "lost", "revoked", "login", "wrong_variant", "different_parent",
                                  "options", "nonblank", "wrong_total", "checkout_currency", "removed_pin",
                                  "seller_changed", "missing_options", "wrong_store", "branded_page", "ignored_id",
                                  "foreign_market", "other_store_alias", "other_product", "other_option"])
async def test_store_worker(monkeypatch, case):
    enable(monkeypatch)
    check = AsyncMock()
    monkeypatch.setattr(policy, "require_seller", check)
    await exercise(monkeypatch, SHOP, OPTION, blank, case, pinned=True)
    if case not in ("changed", "revoked", "removed_pin", "seller_changed", "branded_page", "ignored_id"):
        check.assert_awaited_once()
        assert check.await_args.kwargs == dict(brand="Florist", worker=True, market="US", unknown_brand=True)


async def test_unknown_product_brand_cannot_skip_exclusions(monkeypatch):
    store = SimpleNamespace(standing=AsyncMock(return_value=SimpleNamespace(quarantined=False, test_merchant=False)),
                            may_show=AsyncMock(return_value=SimpleNamespace(reason="no_served_tier")))
    monkeypatch.setattr(policy.admission, "default_store", lambda: store)

    async def restricted(**kwargs):
        assert kwargs["require_live"] and kwargs["brand"] == "Florist" and kwargs["market"] == "US"
        assert kwargs["merchant_id"] == "seller"
        await kwargs["brands"]()

    check = AsyncMock(side_effect=restricted)
    monkeypatch.setattr(policy.sx, "require_seller_not_excluded", check)
    with pytest.raises(PurchaseRefused) as err:
        await policy.require_seller(DOMAIN, "seller", brand="Florist", market="US", unknown_brand=True)
    assert err.value.reason == "seller_identity_unverified"
    check.assert_awaited_once()


def test_compare_independent_captures(monkeypatch):
    from scripts.compare_shoplazza_store import compare

    monkeypatch.delenv(shoplazza_identity.PINS, raising=False)
    first = blank().encode()
    alias = blank().replace(DOMAIN, "flowers.myshoplaza.com")
    result = compare(SHOP, OPTION, first, alias.encode())
    assert result["candidate"] == json.loads(SZ)[DOMAIN]
    assert inspect_native("html", SHOP, OPTION, first).minor is None
    for other in [blank(), alias.replace("12543", "12544"), alias.replace("Florist", "Garden"),
                  alias.replace(PARENT, "3" + PARENT[1:]), alias.replace("TRAY-B", "TRAY-A"),
                  alias.replace("12.50", "12.51"), alias.replace(" checked", "")]:
        with pytest.raises(ValueError):
            compare(SHOP, OPTION, first, other.encode())


@pytest.mark.parametrize("label,control,accepted", [
    ("US", '<select name="country_code"><option value="US">USA</option></select>', True),
    ("US explicit second", '<select name="country_code"><option value="JP">Japan</option><option value="US" selected>USA</option></select>', True),
    ("USD default", '<select name="currency_code"><option value="USD">US Dollar</option></select>', True),
    ("USD explicit second", '<select name="currency"><option value="EUR">EUR</option><option value="USD" selected>USD</option></select>', True),
    ("JP explicit", '<select name="country_code"><option value="JP" selected>Japan</option></select>', False),
    ("JP default", '<select name="country_code"><option value="JP">Japan</option></select>', False),
    ("JP first", '<select name="country_code"><option value="JP">Japan</option><option value="US">USA</option></select>', False),
    ("disabled optgroup US falls through to JP", '<select name="country_code"><optgroup disabled><option value="US">US</option></optgroup><option value="JP">JP</option></select>', False),
    ("JP hidden", '<input type="hidden" name="country_code" value="JP">', False),
    ("dup hidden name hides country_code", '<input type="hidden" name="country_code" name="x" value="JP">', False),
    ("dup hidden name second country_code", '<input type="hidden" name="x" name="country_code" value="JP">', False),
    ("dup select name hides currency_code", '<select name="currency_code" name="x"><option value="EUR">EUR</option></select>', False),
    ("checked EUR radio", '<input type="radio" name="currency_code" value="USD"><input type="radio" name="currency_code" value="EUR" checked>', False),
    ("CA explicit", '<select name="country_code"><option value="CA" selected>Canada</option></select>', False),
    ("eur selected", '<select name="currency_code"><option selected value="EUR">Euro</option></select>', False),
    ("eur default", '<select name="currency_code"><option value="EUR">Euro</option></select>', False),
    ("eur hidden", '<input type="hidden" name="currency_code" value="EUR">', False),
])
@pytest.mark.parametrize("kind,fixture,page,variant", [("SHOPLINE", custom, CUSTOM, VID), ("Shoplazza", blank, SHOP, OPTION)])
@pytest.mark.parametrize("mode", ["offline", "selection", "worker"])
def test_market_controls_us_usd_agreement(monkeypatch, mode, label, control, accepted, kind, fixture, page, variant):
    enable(monkeypatch)
    raw = (control + fixture()).encode()
    if mode == "offline":
        evidence = inspect_native("html", page, variant, raw).minor
    else:
        monkeypatch.setenv(links.live.ANY_ITEM, "1")
        monkeypatch.setenv("AGENPAZ_MERCHANT_ACTION_HOSTS", DOMAIN)
        monkeypatch.setenv("AGENPAZ_MERCHANT_CONTROL_HOSTS", DOMAIN)
        try:
            evidence = links._page_item(raw, page, variant, worker_action=mode == "worker")[3]
        except Exception:
            evidence = None
    if accepted:
        assert evidence == 1250, (kind, label, mode, evidence)
    else:
        assert evidence is None, (kind, label, mode, evidence)


@pytest.mark.parametrize("field", ["sellerId", "merchant_id", "vendor_url", "storeId", "shop_id", "brandName",
                                   "vendorId", "currencyCode"])
@pytest.mark.parametrize("where", ["parent", "variant", "selected"])
def test_conflicting_store_claim_blocks_comparison_and_recheck(monkeypatch, field, where):
    from scripts.compare_shoplazza_store import compare

    enable(monkeypatch)
    before, payload = blank().split('">{"product":')
    record, after = payload.split("</script>", 1)
    obj = json.loads('{"product":' + record)
    node = {"parent": obj["product"], "variant": obj["product"]["variants"][0], "selected": obj["selected"]}[where]
    node[field] = "other"
    raw = (before + '">' + json.dumps(obj) + "</script>" + after).encode()
    with pytest.raises(ValueError):
        compare(SHOP, OPTION, raw, raw.replace(DOMAIN.encode(), b"flowers.myshoplaza.com"))
    for worker in (False, True):
        with pytest.raises(ValueError):
            links._page_item(raw, SHOP, OPTION, replay=True, worker_action=worker)


@pytest.mark.parametrize("host,expected", [("flowers.myshoplaza.com", 1250), ("other.myshoplaza.com", None)])
def test_pin_on_platform_host_must_match_tenant(monkeypatch, host, expected):
    monkeypatch.setenv(shoplazza_identity.PINS, SZ.replace(DOMAIN, host))
    proof = inspect_native("html", SHOP.replace(DOMAIN, host), OPTION, blank().replace(DOMAIN, host).encode())
    assert proof.minor == expected


@pytest.mark.parametrize("case", ["ok", "pin", "merchant", "action", "excluded", "api", "brand", "selector",
                                  "other_id", "option", "sibling", "stock", "quantity", "extra", "seller"])
async def test_single_variant_blank_vendor_discovery(monkeypatch, case):
    import time
    from services.payment_orchestration import merchant_actions

    enable(monkeypatch)
    for flag in (links.live.ANY_ITEM, "AGENPAZ_STRUCTURED_LINK_ENABLED", "AGENPAZ_GUEST_CART_ENABLED"):
        monkeypatch.setenv(flag, "1")
    monkeypatch.delenv("A2A_WOO_CHECKOUT_LINK_ENABLED", raising=False)
    monkeypatch.delenv(links.live.PRODUCT_IMAGE, raising=False)
    monkeypatch.setenv(merchant_controls.HOSTS, "" if case == "merchant" else DOMAIN)
    monkeypatch.setenv(merchant_actions.HOSTS, "" if case == "action" else DOMAIN)
    if case == "pin":
        monkeypatch.delenv(shoplazza_identity.PINS)
    raw = ajax() if case == "brand" else blank()
    if case == "selector":
        raw = raw.replace(" checked", "")
    if case == "other_id":
        raw = raw.replace(OPTION, PARENT, 1)
    if case == "option":
        raw = raw.replace('["Blue"]', '["Blue", "Red"]')
    if case == "sibling":
        raw = raw.replace('"variants": [', '"variants": [{"id": "3' + OPTION[1:] + '"}, ')
    if case == "stock":
        raw = raw.replace('"inventory_quantity": 1', '"inventory_quantity": 0')
    if case == "quantity":
        raw = raw.replace('min="1"', 'min="2"')
    if case == "extra":
        raw += '<select name="size"><option>S</option><option>M</option></select>'
    if case == "seller":
        raw = raw.replace('"vendor": ""', '"vendor": "", "seller_id":"other"')
    monkeypatch.setattr(links.live, "_public_host", lambda *a, **kw: True)
    monkeypatch.setattr(links, "_require_evidence_storage", AsyncMock())
    monkeypatch.setattr(links.policy, "require_seller", AsyncMock())
    refusal = PurchaseRefused("seller_excluded") if case == "excluded" else None
    monkeypatch.setattr(links.live, "_index_exclusion", AsyncMock(side_effect=refusal))
    read = AsyncMock(return_value=(raw.encode(), int(time.time())))
    monkeypatch.setattr(links, "_read", read)
    if case != "ok":
        with pytest.raises(PurchaseRefused):
            await links.select(DOMAIN, SHOP, None, 1, discover=True, api_absent=case != "api")
        if case == "api":
            read.assert_not_awaited()
        if case == "excluded":
            links.live._index_exclusion.assert_awaited_once()
        return
    found = await links.select(DOMAIN, SHOP, None, 1, discover=True, api_absent=True)
    read.assert_awaited_once_with(DOMAIN, "/products/tray", "text/html")
    assert (found.variant_id, found.unit_minor, found.platform) == (OPTION, 1250, "formpost")
    assert links.policy.require_seller.await_args.kwargs["unknown_brand"] is True
    assert links.live._index_exclusion.await_args.args[2] == (OPTION, PARENT, "TRAY-B")
    exact = await links.select(DOMAIN, SHOP, OPTION, 1, api_absent=True)
    assert exact.product_key == found.product_key


@pytest.mark.parametrize("script,expected", [
    ('Shopline.customerCountry="US";Shopline.currency="USD";Shopline.designMode=false;', 1250),
    ('Shopline.customerCountry="JP";', None), ('Shopline["currency"]="CAD";', None),
    ('Shopline.designMode=true;', None), ('Shopline.customerCountry="US";Shopline.customerCountry="JP";', None),
    ('window.Shopline = {"customerCountry":"JP"};', None), ('Shopline.currency=getCurrency();', None),
])
def test_preload_market_declarations(script, expected):
    raw = ("<script>" + script + "</script>" + preload()).encode()
    assert inspect_native("html", URL, VID, raw).minor == expected


READ_ONLY = (
    'Shopline["storeId"] === "other"; const current = Shopline["currency"];'
    'const copy = Object.assign({}, window.Shopline);'
    'const currency = Shopline /* market */ .currency;'
    'const guest = ((window.Shopline).isLogin) === false;'
    'const domain = ((Shopline["uri"])).domain;'
)


@pytest.mark.parametrize("build,url", [(shopline, URL), (custom, CUSTOM), (preload, URL)])
@pytest.mark.parametrize("worker", [False, True], ids=["preview", "worker"])
@pytest.mark.parametrize("statement", [
    '',
    'Shopline.customerCountry="JP";',
    'Shopline["customerCountry"]="JP";',
    'window.Shopline["currency"]="CAD";',
    "Shopline['designMode']=true;",
    'Shopline["handle"]="different";',
    'Shopline["storeId"]="1555555555555";',
    'Shopline.handle = "other";',
    'window.Shopline.storeId = "1756288624321";',
    'window["Shopline"]["uri"].domain="other.example";',
    'Shopline.uri [ "params" ] [ "uniqueKey" ] = "other";',
    'window.Shopline [ "customer" ] = {};',
    'Shopline["currency"] ||= "JPY";',
    'Shopline["customer" + "Country"]="JP";',
    'Object.assign(window.Shopline, {customerCountry:"JP",currency:"JPY"});',
    'Object.assign(Shopline, patch);',
    'Object["assign"](/* target */ window["Shopline"].uri, {domain:"other.example"});',
    'Object.defineProperty(Shopline, "handle", {value:"other"});',
    'Reflect.set(window.Shopline, "isLogin", true);',
    'Shopline.customerCountry /* override */ = "JP";',
    'window.Shopline /* market */ . /* field */ currency = "JPY";',
    'window[/* theme */ "Shopline"] /* x */ ["storeId"] // seller\n = "123";',
    'Shopline.isLogin=true;',
    '(window.Shopline).currency="JPY";',
    '(Shopline).customerCountry="JP";',
    '(Shopline.uri).domain="other.example";',
    '(Shopline).isLogin=true;',
    '(((window["Shopline"]) /* route */ ["uri"]).params)["uniqueKey"]="other";',
    '((Shopline) /* market */ ["currency"]) = "CAD";',
    '(window.Shopline["handle"])="other";',
    '(Object.assign)((window).Shopline, {customerCountry:"JP"});',
    '(Reflect).set((Shopline), "currency", "JPY");',
    READ_ONLY,
], ids=["original", "dot-country", "bracket-country", "currency", "design", "handle", "store",
        "dot-handle", "untrusted-id", "domain", "nested", "customer", "computed-op", "computed-key",
        "merge", "dynamic-merge", "nested-merge", "define-property", "reflect-set", "comment",
        "comment-path", "line-comment", "login", "group-root", "group-country", "group-uri", "group-login",
        "group-nested", "group-bracket", "group-field", "group-merge", "group-set", "read"])
def test_shopline_declaration_overrides(monkeypatch, build, url, worker, statement):
    enable(monkeypatch)
    monkeypatch.setenv(links.live.ANY_ITEM, "1")
    monkeypatch.setenv(merchant_controls.HOSTS, links.urlsplit(url).hostname)
    raw = (build() + (f"<script>{statement}</script>" if statement else "")).encode()
    if statement in ("", READ_ONLY):
        assert links._page_item(raw, url, VID, worker_action=worker)[3] == 1250
    else:
        with pytest.raises(links.VerificationError):
            links._page_item(raw, url, VID, worker_action=worker)


@pytest.mark.parametrize("build,url", [(shopline, URL), (custom, CUSTOM)])
@pytest.mark.parametrize("worker", [False, True], ids=["preview", "worker"])
@pytest.mark.parametrize("login", [False, True, "yes", "false", None, 0, 1])
def test_shopline_guest_bootstrap(monkeypatch, build, url, worker, login):
    enable(monkeypatch)
    monkeypatch.setenv(links.live.ANY_ITEM, "1")
    monkeypatch.setenv(merchant_controls.HOSTS, links.urlsplit(url).hostname)
    page = build()
    assert page.count('"customer": null') == 1
    raw = page.replace('"customer": null', '"customer": null, "isLogin": ' + json.dumps(login)).encode()
    if login is False:
        assert links._page_item(raw, url, VID, worker_action=worker)[3] == 1250
    else:
        with pytest.raises(links.VerificationError):
            links._page_item(raw, url, VID, worker_action=worker)


@pytest.mark.parametrize("statement,minor", [
    ('Shopline["handle"]="demo";Shopline.currency="USD";Shopline["customerCountry"]="US";', 1250),
    ('Shopline.handle="demo";Shopline["handle"]="demo";', None),
    ('Shopline["currency"]="USD";Shopline.currency="CAD";', None),
    ('Shopline.currency="USD";window.Shopline={};', None),
    ('Shopline["isLogin"]=true;', None),
    ('Shopline["isLogin"] /* guest */ = false;', 1250),
    ('Shopline.isLogin=0;', None),
])
def test_preload_checks_literal_declarations_before_product(statement, minor):
    raw = ("<script>" + statement + "</script>" + preload()).encode()
    assert inspect_native("html", URL, VID, raw).minor == minor


def two_colors():
    before, rest = blank().split('">{"product":')
    payload, form = rest.split("</script>", 1)
    data = json.loads('{"product":' + payload)
    product = data["product"]
    product["options"][0]["values"].insert(0, "Red")
    red = json.dumps(data["selected"]).replace(OPTION, "3" + OPTION[1:])
    red = red.replace("Blue", "Red").replace("TRAY-B", "TRAY-R")
    product["variants"].insert(0, json.loads(red))
    blue = next(line for line in form.splitlines() if 'type="radio"' in line)
    red_control = blue.replace("Blue", "Red").replace(" checked", "")
    return before + '">' + json.dumps(data) + "</script>" + form.replace(blue, red_control + blue)


@pytest.mark.parametrize("case", ["selected", "ignored", "stock", "pin", "brand", "conflict", "shell", "repinned"])
async def test_exact_option_read_never_falls_back_to_default(monkeypatch, case):
    import time
    from services.payment_orchestration import merchant_actions

    enable(monkeypatch)
    monkeypatch.setenv(links.live.ANY_ITEM, "1")
    monkeypatch.setenv("AGENPAZ_GUEST_CART_ENABLED", "1")
    monkeypatch.delenv(links.live.PRODUCT_IMAGE, raising=False)
    for flag in (merchant_controls.HOSTS, merchant_actions.HOSTS):
        monkeypatch.setenv(flag, DOMAIN)
    monkeypatch.setattr(links.live, "_public_host", lambda *a, **kw: True)
    monkeypatch.setattr(links, "_require_evidence_storage", AsyncMock())
    monkeypatch.setattr(links.policy, "require_seller", AsyncMock())
    monkeypatch.setattr(links.live, "_index_exclusion", AsyncMock())
    page = two_colors()
    default = page.replace(OPTION, "4" + OPTION[1:])
    response = {
        "selected": page, "ignored": default, "stock": page.replace('"inventory_quantity": 1', '"inventory_quantity": 0'),
        "pin": page.replace("12543", "62543"), "brand": ajax(), "repinned": ajax(), "shell": "<html></html>",
        "conflict": page + '<script>window.C_SETTINGS.currency_code="JPY"</script>',
    }[case]
    path = "/products/tray"
    exact = path + "?variant=" + OPTION

    async def fetch(host, target, mime):
        assert (host, mime) == (DOMAIN, "text/html")
        if case == "repinned":
            monkeypatch.setenv(shoplazza_identity.PINS, SZ.replace("12543", "62543"))
        return (response if target == exact else default).encode(), int(time.time())

    read = AsyncMock(side_effect=fetch)
    monkeypatch.setattr(links, "_read", read)
    if case not in ("selected", "brand"):
        with pytest.raises(PurchaseRefused):
            await links.select(DOMAIN, SHOP, OPTION, 1, api_absent=True)
        read.assert_awaited_once_with(DOMAIN, exact, "text/html")
        links.policy.require_seller.assert_not_awaited()
        return
    preview = await links.select(DOMAIN, SHOP, OPTION, 1, api_absent=True)
    again = await links.select(DOMAIN, SHOP, OPTION, 1, api_absent=True, existing=True, original_platform="formpost")
    assert (preview.handle, preview.variant_id, preview.unit_minor) == (path, OPTION, 1250)
    assert preview.product_key == again.product_key
    assert [c.args[1] for c in read.await_args_list] == [exact, exact]
    assert [c.kwargs["worker"] for c in links.policy.require_seller.await_args_list] == [False, True]
    assert all(c.kwargs.get("unknown_brand", False) == (case != "brand")
               for c in links.policy.require_seller.await_args_list)
    with pytest.raises(PurchaseRefused):
        await links.select(DOMAIN, SHOP, None, 1, discover=True, api_absent=True)
    assert read.await_args.args[1] == path


def test_variant_query_requires_exact_controls_and_store_pin(monkeypatch):
    from services.payment_orchestration import merchant_actions

    path = "/products/tray"
    flags = {links.live.ANY_ITEM: "1", "AGENPAZ_GUEST_CART_ENABLED": "1", merchant_actions.HOSTS: DOMAIN,
             merchant_controls.HOSTS: DOMAIN, shoplazza_identity.PINS: SZ}
    for flag, value in flags.items():
        monkeypatch.setenv(flag, value)
    assert links.product_read_path(DOMAIN, path, OPTION) == path + "?variant=" + OPTION
    for flag, value in flags.items():
        monkeypatch.delenv(flag)
        assert links.product_read_path(DOMAIN, path, OPTION) == path
        monkeypatch.setenv(flag, value)
    for value in (None, VID, "123", OPTION + "&size=L", OPTION + "#red", OPTION[:-1] + "A"):
        assert links.product_read_path(DOMAIN, path, value) == path
    for pin in (SZ.replace(DOMAIN, "www." + DOMAIN), SZ[:-1] + "," + SZ[1:], "{}", "*"):
        monkeypatch.setenv(shoplazza_identity.PINS, pin)
        assert links.product_read_path(DOMAIN, path, OPTION) == path


def _option_page(branded, case):
    page = two_colors()
    if branded:
        page = page.replace('"vendor": ""', '"vendor": "Garden"')
    before, rest = page.split('">{"product":')
    payload, form = rest.split("</script>", 1)
    data = json.loads('{"product":' + payload)
    product = data["product"]
    red, blue = product["variants"]
    if case == "alias":
        blue["variant_id"] = red["id"]
    if case == "title":
        blue["title"] = "Red"
    if case == "same_choice":
        red.update(title="Blue", option1="Blue", options=blue["options"])
    if case == "duplicate":
        product["options"][0]["values"].append("Blue")
    if case == "seller":
        blue["shop_id"] = "62543"
    if case == "sibling":
        red.update(inventory_quantity=0, available=False, price="6.01")
    data["selected"] = blue
    return before + '">' + json.dumps(data) + "</script>" + form


@pytest.mark.parametrize("branded", [False, True])
@pytest.mark.parametrize("case", ["alias", "title", "same_choice", "duplicate", "seller", "sibling"])
def test_exact_option_evidence(monkeypatch, branded, case):
    enable(monkeypatch)
    raw = _option_page(branded, case).encode()
    if case == "sibling":
        result = links._page_item(raw, SHOP, OPTION, replay=True)
        assert result[1:4] == ("Tray — Blue", "Garden" if branded else "Florist", 1250)
    else:
        with pytest.raises(ValueError):
            links._page_item(raw, SHOP, OPTION, replay=True)


@pytest.mark.parametrize("branded", [False, True])
@pytest.mark.parametrize("old,new", [
    ("12543", "62543"), ('slug:"flowers"', 'slug:"another"'), ("Florist", "Another"),
    ('currency_code:"USD"', 'currency_code:"JPY"'), ('market_currency":null', 'market_currency":"EUR"'),
    ('market_domain":null', 'market_domain":"other.example"'), ("password_enabled:false", "password_enabled:true"),
    ("routes:{", 'customerCountry:"JP",routes:{'), ("routes:{", 'currencyCode:"JPY",routes:{'),
    ("<spz-quantity ", '<spz-quantity data-available-stock="0" '),
    ("<button ", '<button data-available-stock="0" '),
    ("<spz-quantity ", '<spz-quantity data-quantity-min="2" '),
    ("<button ", '<button data-quantity-max="0" '),
    ("<button ", '<button data-variant-id="other" '),
    ("<button ", '<button data-quantity-max="0" data-quantity-max="1" '),
    ("<button ", '<button data-selected-variant-id="other" '),
    ("<button ", '<button data-product-id="other" '),
    ("<button ", '<button data-market-country="CA" '),
    ("<spz-product-form ", '<spz-product-form data-shop-id="62543" '),
    ("<spz-quantity ", '<spz-quantity data-store-id="62543" '),
    ("<button ", '<button data-seller-id="62543" '),
    ("<button ", '<button data-merchant-id="62543" '),
    ("<button ", '<button data-shop-id="12543" data-owner-id="62543" '),
    ("<spz-variants ", '<spz-variants merchantId="62543" '),
    ("<input ", '<input data_owner_id="62543" '),
    ("<button ", '<button data-store-name="Another" '),
    ("<button ", '<button data-seller-slug="another" '),
    ('"shop_id":"12543"', '"shop_id":"12543","shopId":"62543"'),
    ('"market_domain":null', '"market_domain":null,"marketDomain":"foreign.example"'),
    ('"market_currency":null', '"market_currency":null,"locale_currency":"JPY"'),
    ('"market_currency":null', '"market_currency":null,"country":"JP"'),
    ('"handle": "tray"', '"handle": "tray", "market_country": "JP"'),
    ('"handle": "tray"', '"handle": "tray", "customer_country": "JP"'),
    ('"handle": "tray"', '"handle": "tray", "shipping_country": "GB"'),
    ('"sku": "TRAY-B"', '"sku": "TRAY-B", "marketCountry": "CA"'),
    ('"sku": "TRAY-B"', '"sku": "TRAY-B", "shipping-country": "GB"'),
    ('"sku": "TRAY-B"', '"sku": "TRAY-B", "customer_country": "JP"'),
    ('"sku": "TRAY-B"', '"sku": "TRAY-B", "variant-id": "other"'),
    ('"sku": "TRAY-B"', '"sku": "TRAY-B", "parentProductId": "other"'),
])
async def test_last_option_read_blocks_contradictions_before_cart(monkeypatch, branded, old, new):
    from services.payment_orchestration import guest_cart, merchant_actions

    enable(monkeypatch)
    for flag in (merchant_controls.HOSTS, merchant_actions.HOSTS):
        monkeypatch.setenv(flag, DOMAIN)
    monkeypatch.setenv(links.live.ANY_ITEM, "1")
    monkeypatch.setenv("AGENPAZ_GUEST_CART_ENABLED", "1")
    clean = _option_page(branded, "sibling")
    assert old in clean
    path = "/products/tray"
    mode, name, vendor, price, ids, binding = links._page_item(clean.encode(), SHOP, OPTION, store_variant=True)
    item = dict(handle=path, currency="USD", variant_id=OPTION, product_id=OPTION, vendor=vendor, unit_minor=price,
                merchant_id=links.resolve_seed_seller_identity(brand=vendor, domain=DOMAIN)["merchant_id"],
                store_id=links.binding_id(mode, DOMAIN, path, OPTION, ids, name, vendor, binding))
    session = SimpleNamespace(origin="https://" + DOMAIN,
                              read=AsyncMock(return_value=(None, clean.replace(old, new).encode())))
    monkeypatch.setattr(links.policy, "require_seller", AsyncMock())
    monkeypatch.setattr(guest_cart, "_action", AsyncMock())
    with pytest.raises(ValueError):
        await guest_cart._form(session, item)
    session.read.assert_awaited_once_with(path + "?variant=" + OPTION, product_page=True)
    guest_cart._action.assert_not_awaited()


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("case", ["ok", "options", "currency", "wrong_store", "missing_options", "wrong_variant",
                                  "foreign_market", "other_store_alias", "other_product", "other_option"])
async def test_branded_store_keeps_vendor_and_checks_cart_options(monkeypatch, case, legacy):
    enable(monkeypatch)
    page = _option_page(True, "sibling")
    if legacy:
        page = page[page.index('<link rel="canonical"'):]
    await exercise(monkeypatch, SHOP, OPTION, lambda: page, case, branded_store=True)


async def test_worker_refuses_disappearing_branded_store_identity(monkeypatch):
    enable(monkeypatch)
    await exercise(monkeypatch, SHOP, OPTION, lambda: _option_page(True, "sibling"), "lost_identity", branded_store=True)


async def test_unpinned_legacy_brand_can_return_amounts_without_options(monkeypatch):
    monkeypatch.delenv(shoplazza_identity.PINS, raising=False)
    await exercise(monkeypatch, SHOP, OPTION, ajax, "legacy_amounts")


@pytest.mark.parametrize("changed", [None, SZ.replace("12543", "62543"), SZ.replace("flowers", "roses"),
                                     SZ.replace("Florist", "Other"), SZ.replace(DOMAIN, "other.example")])
@pytest.mark.parametrize("restore_during_get", [False, True])
async def test_legacy_worker_requires_original_pin_even_with_identical_html(monkeypatch, changed, restore_during_get):
    from services.payment_orchestration import guest_cart, merchant_actions

    enable(monkeypatch)
    for flag in (merchant_controls.HOSTS, merchant_actions.HOSTS):
        monkeypatch.setenv(flag, DOMAIN)
    monkeypatch.setenv(links.live.ANY_ITEM, "1")
    monkeypatch.setenv("AGENPAZ_GUEST_CART_ENABLED", "1")
    raw = ajax().encode()
    path = "/products/tray"
    mode, name, brand, price, ids, binding = links._page_item(raw, SHOP, OPTION, store_variant=True)
    assert brand == "Garden"
    item = dict(handle=path, currency="USD", variant_id=OPTION, product_id=OPTION, vendor=brand, unit_minor=price,
                store_id=links.binding_id(mode, DOMAIN, path, OPTION, ids, name, brand, binding))
    if changed is None:
        monkeypatch.delenv(shoplazza_identity.PINS)
    else:
        monkeypatch.setenv(shoplazza_identity.PINS, changed)

    async def read(target, *, product_page):
        # Even if the original pin returns before parsing, the GET used a different route or pin.
        assert product_page and target == (path + "?variant=" + OPTION if changed and DOMAIN in changed else path)
        if restore_during_get:
            monkeypatch.setenv(shoplazza_identity.PINS, SZ)
        return None, raw

    session = SimpleNamespace(origin="https://" + DOMAIN, read=AsyncMock(side_effect=read))
    monkeypatch.setattr(guest_cart, "_action", AsyncMock())
    with pytest.raises(ValueError):
        await guest_cart._form(session, item)
    session.read.assert_awaited_once()
    guest_cart._action.assert_not_awaited()


def test_branded_store_cannot_silently_lose_its_proof(monkeypatch):
    enable(monkeypatch)
    page = _option_page(True, "sibling")
    legacy = page[page.index('<link rel="canonical"'):]
    binding = links._page_item(page.encode(), SHOP, OPTION, replay=True)[-1]
    assert binding.startswith("shoplazza_ajax:") and "12543" not in binding
    assert links._page_item(legacy.encode(), SHOP, OPTION, replay=True)[-1] != binding
    with pytest.raises(ValueError):
        links._page_item((legacy + '<script>window.C_SETTINGS.currency_code="JPY"</script>').encode(),
                         SHOP, OPTION, replay=True)


@pytest.mark.parametrize("branded", [False, True])
def test_repeated_matching_store_and_option_evidence(monkeypatch, branded):
    enable(monkeypatch)
    page = _option_page(branded, "sibling")
    repeated = (page.replace('"shop_id":"12543"', '"shop_id":"12543","shopId":"12543"')
                .replace('"market_domain":null', '"market_domain":null,"country":"US","marketDomain":null')
                .replace('"handle": "tray"', '"handle": "tray", "customer_country": "US", "localeCurrency": "USD"')
                .replace('"sku": "TRAY-B"', '"sku": "TRAY-B", "shipping-country": "US", "variant-id": "' + OPTION + '"')
                .replace("<spz-product-form ", '<spz-product-form data-shop-id="12543" ')
                .replace("<spz-quantity ", '<spz-quantity data-merchant-id="12543" ')
                .replace("<button ", f'<button data-owner-id="12543" data-selected-variant-id="{OPTION}" data-product-id="{PARENT}" '))
    assert links._page_item(repeated.encode(), SHOP, OPTION, replay=True) == links._page_item(
        page.encode(), SHOP, OPTION, replay=True)


def picker(**sibling):
    before, rest = two_colors().split('">{"product":')
    payload, form = rest.split("</script>", 1)
    data = json.loads('{"product":' + payload)
    product = data["product"]
    product.update(has_only_default_variant=False, price_min="12.50", price_max="12.50", price_varies=True)
    for i, v in enumerate(product["variants"], 1):
        v.update(position=i, wholesale_price=[dict(min_quantity=1, price="12.50")])
    product["variants"][0].update(sibling)
    data["selected"] = product["variants"][1]
    return before + '">' + json.dumps(data) + "</script>" + form


def _picker_environment(monkeypatch, host, html):
    import time
    from services.payment_orchestration import merchant_actions

    enable(monkeypatch)
    for flag in (links.live.ANY_ITEM, "AGENPAZ_STRUCTURED_LINK_ENABLED", "AGENPAZ_GUEST_CART_ENABLED"):
        monkeypatch.setenv(flag, "1")
    for flag in (merchant_controls.HOSTS, merchant_actions.HOSTS):
        monkeypatch.setenv(flag, host)
    monkeypatch.delenv(links.live.PRODUCT_IMAGE, raising=False)
    monkeypatch.setattr(links.live, "_public_host", lambda *a, **kw: True)
    monkeypatch.setattr(links, "_require_evidence_storage", AsyncMock())
    monkeypatch.setattr(links.policy, "require_seller", AsyncMock())
    monkeypatch.setattr(links.live, "_index_exclusion", AsyncMock())
    monkeypatch.setattr(links, "_read", AsyncMock(return_value=(html.encode(), int(time.time()))))


@pytest.mark.parametrize("build", [shopline, preload])
@pytest.mark.parametrize("case", ["ok", "market", "wrong_id", "host", "options", "api", "no_storage", "price",
                                  "stock", "minimum", "second_sku"])
async def test_sole_shopline_sku_needs_exact_market_and_item(monkeypatch, build, case):
    html = build()
    if case == "market":
        html = html.replace('"US"', '"JP"')
    if case == "wrong_id":
        html = html.replace("?sku=" + VID, "?sku=9" + VID[1:])
    if case == "price":
        html = html.replace('"USD"', '"CAD"')
    if case == "options":
        html += '<select name="size"><option>S</option><option>M</option></select>'
    if case == "second_sku":
        html += '<a href="/products/example?sku=9' + VID[1:] + '">Other</a>'
    if case in ("stock", "minimum"):
        attr = 'data-available-stock="0"' if case == "stock" else 'data-quantity-min="2"'
        html = html.replace('value="1"', 'value="1" ' + attr)
    _picker_environment(monkeypatch, HOST, html)
    if case == "host":
        monkeypatch.delenv(merchant_controls.HOSTS)
    if case == "no_storage":
        links._require_evidence_storage.side_effect = ValueError()
    call = links.select(HOST, URL, None, 1, discover=True, api_absent=case != "api")
    if case == "ok":
        found = await call
        assert (found.variant_id, found.platform, found.unit_minor) == (VID, "shopline", 1250)
        links._require_evidence_storage.assert_awaited_once_with(VID)
        links.policy.require_seller.assert_awaited_once()
        links.live._index_exclusion.assert_awaited_once()
        assert (await links.select(HOST, URL, VID, 1, api_absent=True)).product_key == found.product_key
    else:
        with pytest.raises(PurchaseRefused):
            await call


@pytest.mark.parametrize("change", [
    dict(shopId="62543"), dict(vendor="Other"), dict(market_country="CA"), dict(currency="JPY"),
    dict(sku="TRAY-B"), dict(sku=PARENT), dict(sku=""), dict(sku=OPTION), dict(title="Blue"),
    dict(price="11.50"), dict(min_quantity=2), dict(inventory_quantity=0), dict(available=False),
    dict(position=True), dict(variant_id=OPTION), dict(selected_variant_id=OPTION), dict(published=False),
    dict(wholesale_price=[dict(min_quantity=1, price="13.50")]), dict(flashsale_info={"discount_id": "active"}),
    dict(login_required=True), dict(selling_plan_id="1"), dict(redirect=True), dict(custom=True),
])
async def test_picker_rejects_unverified_sibling(monkeypatch, change):
    _picker_environment(monkeypatch, DOMAIN, picker(**change))
    with pytest.raises(PurchaseRefused):
        await links.select(DOMAIN, SHOP, None, 1, discover=True, api_absent=True)


@pytest.mark.parametrize("case", ["ok", "api", "pin", "merchant", "action", "storage", "policy", "exclusion",
                                  "changed", "extra", "owner", "market", "partial", "limit", "personal", "stale"])
async def test_pinned_blank_vendor_picker_is_never_a_selection(monkeypatch, case):
    from services.payment_orchestration import merchant_actions

    html = picker()
    if case == "extra":
        html += '<select name="size"><option>S</option><option>M</option></select>'
    if case == "owner":
        html = html.replace("<spz-quantity ", '<spz-quantity data-shop-id="62543" ')
    if case == "market":
        html += '<script>window.SHOPLAZZA.currency_code="CAD"</script>'
    if case == "partial":
        html = html.replace('["Red", "Blue"]', '["Red", "Blue", "Green"]')
    if case == "personal":
        html = html.replace('id="pd-info-qty"', 'id="pd-info-qty" disabled')
    if case == "limit":
        html = html.replace('"price_max": "12.50"', '"price_max": "12.51"')
    _picker_environment(monkeypatch, DOMAIN, html)
    if case in ("pin", "merchant", "action"):
        monkeypatch.delenv(dict(pin=shoplazza_identity.PINS, merchant=merchant_controls.HOSTS,
                               action=merchant_actions.HOSTS)[case])
    if case == "storage":
        links._require_evidence_storage.side_effect = ValueError()
    if case == "changed":
        links.policy.require_seller.side_effect = lambda *a, **kw: monkeypatch.delenv(shoplazza_identity.PINS)
    if case == "stale":
        links._read.return_value = html.encode(), 0
    if case in ("policy", "exclusion"):
        guard = links.policy.require_seller if case == "policy" else links.live._index_exclusion
        guard.side_effect = PurchaseRefused("seller_excluded")
    call = links.select(DOMAIN, SHOP, None, 1, discover=True, api_absent=case != "api")
    if case != "ok":
        with pytest.raises(PurchaseRefused):
            await call
        return
    found = await call
    assert isinstance(found, links.Options) and found.product_name == "Tray"
    assert not hasattr(found, "product_key")
    assert [v["variant_title"] for v in found.variants] == ["Red", "Blue"]
    assert all(v["unit_price_minor"] == 1250 and v["available"] for v in found.variants)
    assert links.policy.require_seller.await_args.kwargs == dict(brand="Florist", market="US", unknown_brand=True)
    ids = (PARENT, "3" + OPTION[1:], "TRAY-R", OPTION, "TRAY-B")
    assert links.live._index_exclusion.await_args.args[2:] == (ids, ids)
    links._read.assert_awaited_once_with(DOMAIN, "/products/tray", "text/html")
    # A shop ignoring the requested UUID on the follow-up may never substitute Blue for Red.
    with pytest.raises(PurchaseRefused):
        await links.select(DOMAIN, SHOP, ids[1], 1, api_absent=True)
    assert links._read.await_args.args[1] == "/products/tray?variant=" + ids[1]


@pytest.mark.parametrize("build", [shopline, preload])
@pytest.mark.parametrize("href,allow", [
    ("?sku=other", False), ("?utm_source=x&amp;sku=other", False),
    (URL + "?country=US&amp;sku=other", False), ("./example?%73ku=other", False),
    ("/products/example?sku=" + VID + "&amp;sku=other", False),
    ("?country=US&amp;sku=" + VID, True), ("/products/different?sku=other", True),
])
async def test_sole_option_checks_resolved_product_links(monkeypatch, build, href, allow):
    _picker_environment(monkeypatch, HOST, build() + f'<a href="{href}">Color</a>')
    call = links.select(HOST, URL, None, 1, discover=True, api_absent=True)
    if allow:
        assert (await call).variant_id == VID
    else:
        with pytest.raises(PurchaseRefused):
            await call


@pytest.mark.parametrize("build", [shopline, preload])
@pytest.mark.parametrize("attrs,allow", [
    ('data-variant-id="123"', False), ('data-product-id="123"', False), ('data-store-id="123"', False),
    ('data-country="JP"', False), ('data-currency="JPY"', False),
    (f'data-country="US" data-currency="USD" data-variant-id="{VID}" data-product-id="16074622181710734360402275"', True),
])
async def test_sole_option_requires_consistent_controls(monkeypatch, build, attrs, allow):
    tag = "<form " if build is shopline else "<div "
    _picker_environment(monkeypatch, HOST, build().replace(tag, f"{tag}{attrs} "))
    call = links.select(HOST, URL, None, 1, discover=True, api_absent=True)
    if allow:
        assert (await call).variant_id == VID
    else:
        with pytest.raises(PurchaseRefused):
            await call


@pytest.mark.parametrize("build,anchor,extra,allow", [
    (shopline, "customer", {"marketCountry": "JP"}, False),
    (shopline, "customer", {"currencyCode": "CAD"}, False),
    (shopline, "customer", {"marketCountry": "US", "currencyCode": "USD"}, True),
    (preload, "gift_card", {"market_country": "JP"}, False),
    (preload, "gift_card", {"has_more_variants": True}, False),
    (preload, "gift_card", {"quantity_rule": {"min": 2}}, False),
    (shopline, "customer", {"hasMoreVariants": True}, False),
    (preload, "gift_card", {"selected_variant_id": "123"}, False),
    (preload, "inventory_policy", {"product_id": "123"}, False),
    (preload, "inventory_policy", {"market_country": "JP"}, False),
    (preload, "gift_card", {"options": [{"name": "Color", "values": ["Blue", "Red"]}]}, False),
    (preload, "gift_card", {"options_with_values": [{"name": "Color", "values": ["Red"]}]}, False),
    (preload, "gift_card", {"options": [{"name": "Color", "values": ["Blue"]}]}, True),
])
async def test_sole_option_agrees_with_product_declarations(monkeypatch, build, anchor, extra, allow):
    key = json.dumps(anchor) + ":"
    html = build().replace(key, json.dumps(extra)[1:-1] + "," + key)
    assert html != build()
    _picker_environment(monkeypatch, HOST, html)
    call = links.select(HOST, URL, None, 1, discover=True, api_absent=True)
    if allow:
        assert (await call).variant_id == VID
    else:
        with pytest.raises(PurchaseRefused):
            await call


@pytest.mark.parametrize("attrs,red,allow", [
    ('data-sku="TRAY-B"', "3" + OPTION[1:], False),
    (f'data-variant-id="{OPTION}"', "3" + OPTION[1:], False),
    ('data-price="99.00"', "3" + OPTION[1:], False),
    ('data-owner-id="90000"', "3" + OPTION[1:], False),
    ('data-market-country="JP"', "3" + OPTION[1:], False),
    ('data-available-stock="0"', "3" + OPTION[1:], False),
    ('data-sku="TRAY-R" data-price="12.50" data-owner-id="12543"', "3" + OPTION[1:], True),
    ("", "00000000-0000-0000-0000-000000000000", False),
    ("", "00000000-0000-0000-0000-000000000001", True),
])
async def test_sibling_radio_agrees_with_its_own_selectable_row(monkeypatch, attrs, red, allow):
    html = picker().replace("3" + OPTION[1:], red).replace('option="Red"', f'option="Red" {attrs}')
    _picker_environment(monkeypatch, DOMAIN, html)
    call = links.select(DOMAIN, SHOP, None, 1, discover=True, api_absent=True)
    if allow:
        assert all(links.page_id(SHOP, v["variant_id"]) for v in (await call).variants)
    else:
        with pytest.raises(PurchaseRefused):
            await call


@pytest.mark.parametrize("stage", ["seller", "exclusion", "clear", "first_sight"])
@pytest.mark.parametrize("build,change", [
    (shopline, "host"), (preload, "host"), (picker, "host"), (picker, "action"),
    (picker, "pin"), (picker, "swap"), (picker, "stale"), (picker, "unchanged"),
])
async def test_discovery_proof_must_survive_until_response(monkeypatch, stage, build, change):
    from routes import agent_commerce_purchases as route
    from services.payment_orchestration import merchant_actions

    host, url = (DOMAIN, SHOP) if build is picker else (HOST, URL)
    _picker_environment(monkeypatch, host, build())
    for name in ("_link_prepare_enabled", "_link_market_enabled", "_link_platform_allowed"):
        monkeypatch.setattr(route, name, lambda *a, **kw: True)
    monkeypatch.setattr(route, "_link_rail", lambda: "a2a")
    for name in ("_dynamic_link", "_a2a_agent_may_run", "_a2a_worker_alive"):
        monkeypatch.setattr(route, name, AsyncMock(return_value=True))
    monkeypatch.setattr(route.rail_router, "choose_rail", lambda **kw: SimpleNamespace(rail="a2a"))
    monkeypatch.setattr(route.agenpaz, "approved", lambda agent: True)
    monkeypatch.setattr(route.agenpaz, "clear", AsyncMock(return_value=True))
    monkeypatch.setattr(route.agenpaz, "first_sight_passed", AsyncMock())
    monkeypatch.setattr(links.live, "discover_options", AsyncMock(
        side_effect=links.live.StorefrontApiAbsent("row_variant_unverified")))

    def late_change(*a, **kw):
        if change == "swap":
            monkeypatch.setenv(shoplazza_identity.PINS, SZ.replace("12543", "72543"))
        elif change == "stale":
            clock = links.live.time
            now = clock.time() + links.live._FRESH_SECONDS + 2
            monkeypatch.setattr(links.live, "time", SimpleNamespace(time=lambda: now, monotonic=clock.monotonic))
        elif change != "unchanged":
            monkeypatch.delenv({"pin": shoplazza_identity.PINS, "host": merchant_controls.HOSTS,
                                "action": merchant_actions.HOSTS}[change])
        return True

    guard = {"seller": links.policy.require_seller, "exclusion": links.live._index_exclusion,
             "clear": route.agenpaz.clear, "first_sight": route.agenpaz.first_sight_passed}[stage]
    guard.side_effect = late_change
    request = route.LinkPreview(item_source="cart_link", market_country="US", merchant_domain=host,
                                product_url=url, quantity=1)
    try:
        response = await route._prepare_link_selection_scoped(SimpleNamespace(agent_id="buyer"), request)
    except PurchaseRefused:
        assert change != "unchanged"
    else:
        assert (response.status_code == 200) == (change == "unchanged")
        if change == "unchanged":
            assert response.headers["cache-control"] == "no-store"
            assert set(json.loads(response.body)) == {"options", "execution_rail"}
    guard.assert_awaited()


@pytest.mark.parametrize("field", ["variants_count", "variantsCount", "variant_count", "variantCount"])
@pytest.mark.parametrize("count", [1, 2, True, "1"])
async def test_preload_requires_a_complete_count(monkeypatch, field, count):
    raw = preload().replace('"gift_card":', json.dumps(field) + ':' + json.dumps(count) + ',"gift_card":')
    _picker_environment(monkeypatch, HOST, raw)
    call = links.select(HOST, URL, None, 1, discover=True, api_absent=True)
    if type(count) is int and count == 1:
        assert (await call).variant_id == VID
    else:
        with pytest.raises(PurchaseRefused):
            await call


@pytest.mark.parametrize("build,tag,sku", [
    (shopline, "<form ", VID), (preload, '<div id="product-detail-sku', "85000001"),
    (picker, "<spz-product-form ", "TRAY-B"), (picker, "<spz-quantity ", "TRAY-B"),
    (picker, "<button ", "TRAY-B"),
])
@pytest.mark.parametrize("conflict", [None, "data-sku", "data-price", "data-sku-id", "data-variants-count"])
async def test_current_controls_only_corroborate_the_verified_option(monkeypatch, build, tag, sku, conflict):
    host, url, vid = (DOMAIN, SHOP, OPTION) if build is picker else (HOST, URL, VID)
    attributes = {"data-sku": sku, "data-price": "12.50", "data-sku-id": vid,
                  "data-variants-count": "2" if build is picker else "1"}
    if conflict:
        attributes[conflict] = {"data-sku": "OTHER", "data-price": "99.00", "data-sku-id": "9" + vid[1:],
                                "data-variants-count": "3"}[conflict]
    attrs = " ".join(f'{k}="{v}"' for k, v in attributes.items())
    head, tail = tag.split(" ", 1)
    raw = build().replace(tag, f"{head} {attrs} {tail}")
    assert raw != build()
    _picker_environment(monkeypatch, host, raw)
    call = links.select(host, url, None, 1, discover=True, api_absent=True)
    if conflict:
        with pytest.raises(PurchaseRefused):
            await call
    elif build is picker:
        assert [v["variant_id"] for v in (await call).variants] == ["3" + OPTION[1:], OPTION]
    else:
        assert (await call).variant_id == VID


@pytest.mark.parametrize("sibling,allow", [
    ({"barcode": "TRAY-B"}, False), ({"barcode": "456789", "retail_price": "99.00"}, True),
    ({"flashsale_info": {"discount_id": "", "discount_price": "1.00"}}, False),
    ({"flashsale_info": {"discount_id": "", "discount_price": "12.50"}}, True),
])
async def test_display_metadata_never_selects_or_reprices_a_row(monkeypatch, sibling, allow):
    _picker_environment(monkeypatch, DOMAIN, picker(**sibling))
    call = links.select(DOMAIN, SHOP, None, 1, discover=True, api_absent=True)
    if allow:
        assert (await call).variants[0]["unit_price_minor"] == 1250
    else:
        with pytest.raises(PurchaseRefused):
            await call


@pytest.mark.parametrize("nested", [True, False])
@pytest.mark.parametrize("terms,allow", [
    (dict(available=True, price=1250, inventory_quantity=1, sku="85000001", market_country="US"), True),
    (dict(price=8800), False), (dict(skuPrice=8800), False), (dict(inventory_quantity=0), False),
    (dict(available=False), False), (dict(sku="OTHER"), False), (dict(currency="CAD"), False),
    (dict(quantity_rule=dict(min=2, increment=1, max=None)), False), (dict(sellerId="other"), False),
    (dict(selectedSkuId="12345678901234567890"), False), (dict(market_country="JP"), False),
    (dict(has_more_variants=True), False), (dict(unknown_terms={"stock": 0}), False),
])
async def test_preload_sku_list_and_container_are_both_evidence(monkeypatch, nested, terms, allow):
    row = dict(productId="16074622181710734360402275", skuId=VID)
    sku = dict(skuList=[row])
    (row if nested else sku).update(terms)
    html = preload().replace('"gift_card":', '"sku":' + json.dumps(sku) + ',"gift_card":')
    _picker_environment(monkeypatch, HOST, html)
    for variant in (None, VID):
        call = links.select(HOST, URL, variant, 1, discover=variant is None, api_absent=True)
        if allow:
            assert (await call).unit_minor == 1250
        else:
            with pytest.raises(PurchaseRefused):
                await call


def _picker_parent(**changes):
    start, payload = picker().split('">{"product":')
    record, end = payload.split("</script>", 1)
    data = json.loads('{"product":' + record)
    data["product"].update(changes)
    return start + '">' + json.dumps(data) + "</script>" + end


async def _assert_picker(monkeypatch, html, allow):
    _picker_environment(monkeypatch, DOMAIN, html)
    call = links.select(DOMAIN, SHOP, None, 1, discover=True, api_absent=True)
    if allow:
        assert [v["variant_title"] for v in (await call).variants] == ["Red", "Blue"]
    else:
        with pytest.raises(PurchaseRefused):
            await call


@pytest.mark.parametrize("parent", [True, False])
@pytest.mark.parametrize("terms,allow", [
    (dict(available=True, shop_id="12543", currency="USD", price="12.50", min_quantity=1), True),
    (dict(discount_price="2.00"), False), (dict(product_id=OPTION), False), (dict(available=False), False),
    (dict(inventory_quantity=0), False), (dict(seller_id="90000"), False), (dict(min_quantity=2), False),
    (dict(market_country="JP"), False), (dict(currency="CAD"), False), (dict(extra={"price": 1}), False),
])
async def test_nested_promotion_terms_cannot_override_picker(monkeypatch, parent, terms, allow):
    offer = dict(discount_id="", variant_id=OPTION if parent else "3" + OPTION[1:], **terms)
    html = (_picker_parent if parent else picker)(flashsale_info=offer)
    await _assert_picker(monkeypatch, html, allow)


@pytest.mark.parametrize("claims,allow", [
    (dict(has_more_variants=False), True), (dict(has_more_variants=True), False),
    (dict(options_with_values=[dict(name="Color", values=["Red", "Blue"])]), True),
    (dict(options_with_values=[dict(name="Color", values=["Red", "Blue", "Green"])]), False),
    (dict(quantity_rule=dict(min=2, max=None, increment=1)), False), (dict(max_quantity=0), False),
    (dict(quantity_rule=dict(min=1, max=1, increment=1)), True),
])
async def test_parent_confirms_all_options_and_one_unit(monkeypatch, claims, allow):
    await _assert_picker(monkeypatch, _picker_parent(**claims), allow)


@pytest.mark.parametrize("index", [0, 1])
async def test_picker_selected_copy_agrees_with_checked_row(monkeypatch, index):
    product = json.loads('{"product":' + picker().split('">{"product":')[1].split("</script>")[0])["product"]
    await _assert_picker(monkeypatch, _picker_parent(selected_variant=product["variants"][index]), index == 1)


@pytest.mark.parametrize("binding", ["radio", "wrap", "for"])
@pytest.mark.parametrize("attrs,allow", [
    ('data-variant-id="3' + OPTION[1:] + '" data-sku="TRAY-R" data-price="12.50"', True),
    (f'data-variant-id="{OPTION}"', False), ('data-sku="TRAY-B"', False), ('data-price="2.00"', False),
    ('data-available="false"', False), ('data-inventory-quantity="0"', False), ('data-stock-quantity="0"', False),
    ('data-vendor="Other"', False), ('data-shop-id="12543"', True),
])
async def test_radio_and_its_label_belong_to_the_same_option(monkeypatch, binding, attrs, allow):
    html = picker()
    start = html.rindex("<input ", 0, html.index('option="Red"'))
    red = html[start:html.index(">", start) + 1]
    if binding == "wrap":
        replacement = f'<label {attrs}>{red}Red</label>'
    elif binding == "for":
        replacement = f'<label for="red" {attrs}>Red</label>' + red.replace("<input ", '<input id="red" ')
    else:
        replacement = red.replace("<input ", f"<input {attrs} ")
    await _assert_picker(monkeypatch, html.replace(red, replacement), allow)


@pytest.mark.parametrize("field,bad,good", [
    ("minimum-quantity", "2", "1"), ("maximum-quantity", "0", "1"),
    ("has-next-page", "true", "false"), ("requires-selling-plan", "true", "false"),
    ("login-required", "true", "false"), ("discount-price", "29.99", "12.50"),
    ("hidden", "true", "false"), ("unknown-claim", "other", None),
])
async def test_choice_labels_never_override_verified_terms(monkeypatch, field, bad, good):
    html = picker().replace("<form>", "<form><div hidden>Decoration</div>")
    start = html.rindex("<input ", 0, html.index('option="Red"'))
    red = html[start:html.index(">", start) + 1]
    for value, allow in ((bad, False), (good, True)):
        attrs = f'data-{field}="{value}"' if value is not None else ""
        await _assert_picker(monkeypatch, html.replace(red, f"<label {attrs}>{red}Red</label>"), allow)


def _attribute_map(group_terms, value_terms, references):
    option = dict(defaultValue="Blue", **value_terms)
    group = dict(skuAttributeValueMap={"blue": option}, **group_terms)
    row = dict(productId="16074622181710734360402275", skuId=VID, skuAttributeIds=references)
    sku = dict(skuList=[row], skuAttributeMap={"color": group})
    return preload().replace('"gift_card":', '"sku":' + json.dumps(sku) + ',"gift_card":')


@pytest.mark.parametrize("target", ["group", "value"])
@pytest.mark.parametrize("terms,allow", [
    (dict(price=1250, stock=1, skuId=VID, sku="85000001", currency="USD", available=True), True),
    (dict(price=8800), False), (dict(stock=0), False), (dict(inventory_quantity=0), False),
    (dict(available=False), False), (dict(currency="JPY"), False), (dict(skuId="820001"), False),
    (dict(sku="OTHER"), False), (dict(sellerId="other"), False), (dict(min_quantity=2), False),
    (dict(hidden=True), False), (dict(unknown_claim={"price": 88}), False),
])
async def test_attribute_map_claims_must_agree(monkeypatch, target, terms, allow):
    raw = _attribute_map(terms if target == "group" else {}, terms if target == "value" else {}, ["blue"])
    _picker_environment(monkeypatch, HOST, raw)
    call = links.select(HOST, URL, None, 1, discover=True, api_absent=True)
    if allow:
        assert (await call).unit_minor == 1250
    else:
        with pytest.raises(PurchaseRefused):
            await call


@pytest.mark.parametrize("references,allow", [
    (["blue"], True), (["red"], False), ([], False), (["blue", "blue"], False),
    ([dict(id="color", valueId="blue")], True), ([dict(id="size", valueId="blue")], False),
    ([dict(id="color", valueId="red")], False), ([dict(id="color", valueId="blue", price=1)], False),
])
async def test_preload_sku_references_the_exact_attribute_group_and_value(monkeypatch, references, allow):
    _picker_environment(monkeypatch, HOST, _attribute_map({}, {}, references))
    call = links.select(HOST, URL, None, 1, discover=True, api_absent=True)
    if allow:
        assert (await call).variant_id == VID
    else:
        with pytest.raises(PurchaseRefused):
            await call

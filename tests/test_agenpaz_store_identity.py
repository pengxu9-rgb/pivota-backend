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
                                  "seller_changed", "missing_options", "wrong_store"])
async def test_store_worker(monkeypatch, case):
    enable(monkeypatch)
    check = AsyncMock()
    monkeypatch.setattr(policy, "require_seller", check)
    await exercise(monkeypatch, SHOP, OPTION, blank, case, pinned=True)
    if case not in ("changed", "revoked", "removed_pin", "seller_changed"):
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

"""Offline seller corroboration and conflicting Shoplazza theme state."""
import json

import pytest

from scripts import compare_shoplazza_store as audit
from tests.test_agenpaz_store_identity import (
    DOMAIN, OPTION, PARENT, SHOP, SZ, blank, enable, inspect_native, links,
    merchant_controls, shoplazza_identity,
)


def pair(path="tray", parent=PARENT, variant=OPTION):
    url = SHOP.replace("/tray", "/" + path)
    body = blank().replace("tray", path).replace(PARENT, parent).replace(OPTION, variant)
    return url, variant, body.encode(), body.replace(DOMAIN, "flowers.myshoplaza.com").encode()


@pytest.mark.parametrize("statement", [
    'window.C_SETTINGS["shop"]["shop_id"]="2"',
    'C_SETTINGS /* gap */ .shop.shop_name = "Other"',
    '(window["C_SETTINGS"]).market.market_currency="CAD"',
    'window.SHOPLAZZA.slug="another"',
    'window["SHOPLAZZA"].shop={}',
    'C_SETTINGS[fields[0]] ||= {}',
    'Object.assign?.(SHOPLAZZA.shop,{shop_id:"2"})',
    'Reflect?.set((window.C_SETTINGS), "currency_code", "EUR")',
    'Object["defineProperty"](self["SHOPLAZZA"], "shop", {})',
    'window[atob("U0hPUExBWlpB")].shop.shop_id++',
    'window[atob("U0hPUExBWlpB",)].shop.shop_id="2"',
    'window[window.atob("U0hPUExBWlpB", )].shop.shop_id="2"',
    'window[(self.atob)(("U0hPUExBWlpB"),)].currency_code="CAD"',
    'delete self[globalThis["atob"]?.((`U0hPUExBWlpB`) /* key */, /* end */)].market',
    'Reflect.set(window[atob("U0hPUExBWlpB", // end\n)],"slug","other")',
    "Object.assign(window[(self.atob)((('U0hPUExBWlpB')),)].shop,{shop_id:'2'})",
    'window[window.atob("U0hPUExBWlpB")].shop.shop_id="2"',
    'window[self.atob("U0hPUExBWlpB")].shop.shop_id="2"',
    'window[globalThis.atob("U0hPUExBWlpB")].shop.shop_id="2"',
    'window[window /* alias */ .atob("U0hPUExBWlpB")].shop.shop_id="2"',
    'window[window["atob"]("U0hPUExBWlpB")].shop.shop_id="2"',
    'window[(window.atob)("U0hPUExBWlpB")].slug="other"',
    'delete self[(globalThis).atob(("U0hPUExBWlpB"))].market',
    'Reflect.set?.(window[self?.[`atob`]?.(`U0hPUExBWlpB`)],"currency_code","CAD")',
    "Object.assign(window[(self['atob'])('U0hPUExBWlpB')].shop,{shop_id:'2'})",
    'delete (window.C_SETTINGS).market',
    '++SHOPLAZZA.shop.shop_id',
])
def test_conflicting_shop(monkeypatch, statement):
    enable(monkeypatch)
    monkeypatch.setenv(links.live.ANY_ITEM, "1")
    monkeypatch.setenv(merchant_controls.HOSTS, DOMAIN)
    monkeypatch.setenv("AGENPAZ_MERCHANT_ACTION_HOSTS", DOMAIN)
    url, variant, custom, tenant = pair()
    script = f"<script>{statement};</script>".encode()
    for worker in (False, True):
        assert links._page_item(custom, url, variant, worker_action=worker)[3] == 1250
        with pytest.raises(ValueError):
            links._page_item(custom + script, url, variant, worker_action=worker)
    assert inspect_native("html", url, variant, custom + script).minor is None
    for first, second in ((custom + script, tenant), (custom, tenant + script)):
        with pytest.raises(ValueError):
            audit.compare(url, variant, first, second)


@pytest.mark.parametrize("statement", [
    'const name=SHOPLAZZA.shop.shop_name', 'C_SETTINGS?.shop?.shop_id === "12543"',
    'Object.assign?.({},window.C_SETTINGS)', 'Reflect.get(SHOPLAZZA,"market")',
    'window.C_SETTINGS[fields[0]] !== undefined',
    'const store=window[window.atob("U0hPUExBWlpB")].shop.shop_id',
    'const store=window[atob("U0hPUExBWlpB",)].shop.shop_id',
    'window[(self.atob)(("U0hPUExBWlpB") /* key */, /* end */)].currency_code === "USD"',
    'Object.assign({}, window[globalThis["atob"]?.(`U0hPUExBWlpB`,)].shop)',
    'window[window.atob("T1RIRVI=",)].shop.shop_id="2"',
    'Object.assign({}, self[globalThis["atob"]("U0hPUExBWlpB")].shop)',
    'window[window.atob("T1RIRVI=")].shop.shop_id="2"',
    'window[windowatob("U0hPUExBWlpB")].slug="other"',
])
def test_settings_reads(monkeypatch, statement):
    enable(monkeypatch)
    url, variant, custom, tenant = pair()
    body = custom + f"<script>{statement};</script>".encode()
    assert inspect_native("html", url, variant, body).minor == 1250
    assert audit.compare(url, variant, body, tenant)["candidate"] == json.loads(SZ)[DOMAIN]


def test_corroborate_store(monkeypatch):
    monkeypatch.delenv(shoplazza_identity.PINS, raising=False)
    first = pair()
    second = pair("bowl", "3" + PARENT[1:], "4" + OPTION[1:])
    result = audit.compare_store([first, second])
    assert result["candidate"] == json.loads(SZ)[DOMAIN]
    assert [p["url"] for p in result["products"]] == [first[0], second[0]]
    assert result["products"][0]["merchant_sha256"] == audit.compare(*first)["merchant_sha256"]
    assert inspect_native("html", *first[:3]).minor is None


@pytest.mark.parametrize("case", ["single", "parent", "path", "variant", "identity", "hostname", "wrong_copy"])
def test_inconsistent_corroboration(case):
    first = pair()
    second = pair("tray" if case == "path" else "bowl", PARENT if case == "parent" else "3" + PARENT[1:],
                  OPTION if case == "variant" else "4" + OPTION[1:])
    url, variant, merchant, tenant = second
    if case == "identity":
        merchant, tenant = (body.replace(b"12543", b"12544") for body in (merchant, tenant))
    if case == "hostname":
        url = url.replace(DOMAIN, "another.example")
        merchant = merchant.replace(DOMAIN.encode(), b"another.example")
    if case == "wrong_copy":
        tenant = first[3]
    second = url, variant, merchant, tenant
    if case != "wrong_copy":
        audit.compare(*second)
    with pytest.raises(ValueError):
        audit.compare_store([first] if case == "single" else [first, second])

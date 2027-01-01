"""SHOPLINE writes must invalidate both buyer paths and saved market observations."""
import pytest

from tests.test_agenpaz_localized_offer import LOCAL, localized, localized_offer
from tests.test_agenpaz_store_identity import (
    CUSTOM, URL, VID, custom, enable, links, merchant_controls, preload, shopline,
)


@pytest.mark.parametrize("statement,allowed", [
    ("", True),
    ('const fields=["currency"]; const current=Shopline[fields[0]];', True),
    ('const code=Shopline.currency; const copy=Object.assign?.({},Shopline);', True),
    ('const copy=Object?.assign({},window.Shopline);', True),
    ('const copy=Object?.["assign"]?.({},(Shopline));', True),
    ('const value=Reflect?.get?.(Shopline,"customerCountry");', True),
    ('const ok=Shopline[fields[0]] === "USD";', True),
    ('const value=Shopline[lookup["]"] /* ] */];', True),
    ('delete (window.Shopline).currency;', False),
    ('++window["Shopline"].storeId;', False),
    ('--(Shopline).merchantId;', False),
    ('const fields=["currency"]; Shopline[fields[0]]="JPY";', False),
    ('const fields=["isLogin"]; (window["Shopline"])[fields[0]]=true;', False),
    ('Object.assign?.(Shopline, {currency:"JPY"});', False),
    ('Reflect.set?.(Shopline,"customerCountry","JP");', False),
    ('Object?.assign(Shopline, {isLogin:true});', False),
    ('Object?.["assign"]?.(window.Shopline, {customerCountry:"CA"});', False),
    ('Reflect?.set?.((window.Shopline), "currency", "CAD");', False),
    ('Object.defineProperty?.(Shopline, "isLogin", {value:true});', False),
    ('Object[methods[0]]?.(Shopline, patch);', False),
    ('Reflect?.["set"] /* call */ ?.((window?.Shopline), "handle", "other");', False),
    ('((Shopline)[fields[indices[0]]]).domain="other.example";', False),
    ('Shopline[lookup["]"] /* ] */] ||= "JPY";', False),
    ('Shopline.uri[parts[0]]["domain"]="other.example";', False),
    ('Shopline[fields[0] // ] comment\n ] = "JPY";', False),
    ('Shopline[fields[0] = "JPY";', False),
    ("Shopline" + "[" * 65 + "0" + "]" * 65 + "=0;", False),
    ("Shopline" + ".Shopline" * 65 + ".currency='CAD';", False),
])
@pytest.mark.parametrize("build,url,mode", [
    (shopline, URL, "preview"), (shopline, URL, "worker"),
    (custom, CUSTOM, "preview"), (custom, CUSTOM, "worker"),
    (preload, URL, "preview"), (preload, URL, "worker"),
    (localized, LOCAL, "offline"),
])
def test_shopline_theme_evidence(monkeypatch, build, url, mode, statement, allowed):
    raw = (build() + (f"<script>{statement}</script>" if statement else "")).encode()
    if mode == "offline":
        observation = localized_offer(url, VID, raw)
        if allowed:
            assert observation["unit_price_minor"] == 1250
        else:
            assert observation is None
        return
    enable(monkeypatch)
    monkeypatch.setenv(links.live.ANY_ITEM, "1")
    monkeypatch.setenv(merchant_controls.HOSTS, links.urlsplit(url).hostname)
    if allowed:
        assert links._page_item(raw, url, VID, worker_action=mode == "worker")[3] == 1250
    else:
        with pytest.raises(links.VerificationError):
            links._page_item(raw, url, VID, worker_action=mode == "worker")

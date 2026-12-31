"""Offline observations of localized SHOPLINE offers. No buyer, seller or cart authority."""
from collections import Counter
import json
import re
from urllib.parse import urlsplit

from services.payment_orchestration import merchant_controls, shoplazza_identity, shopline_preload as preload
from services.payment_orchestration import shopline_declarations, storefront_links
from services.payment_orchestration.shopline_preload import require
from services.payment_orchestration.storefront_contract import HTML_LIMIT, unique_pairs

_START = "window.__LE__ = true;if(!window.Shopline){ window.Shopline = {} };"
_FIELDS = ("designMode", "uri", "handle", "merchantId", "storeId", "currency", "themeId", "themeName",
           "storeThemeName", "themeVersion", "themeTypeVersion", "updateMode", "locale", "customerCountry", "routes")


class _Market(shoplazza_identity.MarketControls):
    """Read literal theme declarations and the active localization form, never cart controls."""

    def __init__(self):
        super().__init__()
        self.preload = preload._Page()
        self.state = {}
        self.refresh = False
        self.fields = {}
        self.form = self.localized = False

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        a = dict(attrs)
        require(tag != "base")
        if tag == "meta" and (a.get("http-equiv") or "").lower() == "refresh":
            self.refresh = True
        if tag == "script":
            self.preload.script = not attrs and not self.inert
        if tag == "form":
            require(not self.form)
            self.form = True
            self.localized = (a.get("action") == "/en-us/localization" and a.get("method") == "post")
        if tag == "input" and a.get("name") in ("return_to", "country_code", "locale_code"):
            require(self.localized and not self.inert and a["name"] not in self.fields
                    and a["type"] == "hidden" and not a.keys() & {"form", "disabled"})
            self.fields[a["name"]] = a["value"]

    def handle_endtag(self, tag):
        super().handle_endtag(tag)
        if tag == "script":
            self.preload.script = False
        if tag == "form":
            self.form = self.localized = False

    def handle_data(self, text):
        super().handle_data(text)
        self.preload.handle_data(text)
        if self.preload.script and text.startswith(_START):
            require(not self.state)
            decoder = json.JSONDecoder(object_pairs_hook=unique_pairs)
            pos = len(_START)
            for key in _FIELDS:
                token = "Shopline." + key + "="
                require(text.startswith(token, pos))
                self.state[key], pos = decoder.raw_decode(text, pos + len(token))
                require(text[pos] == ";")
                pos += 1


def localized_offer(url, variant, raw):
    try:
        target = urlsplit(url)
        host, path = target.netloc, target.path
        require(len(raw) <= HTML_LIMIT and merchant_controls.SHOPLINE.fullmatch(host)
                and merchant_controls.NUMBER.fullmatch(variant) and url == "https://" + host + path
                and path.startswith("/en-us/") and storefront_links.shared_product_path(path[len("/en-us"):]))
        text = raw.decode("utf-8")
        page = storefront_links._Discovery(url, variant)
        page.feed(text)
        page.close()
        require(page.canonical == [url] and page.micro.og.get("og:url") == [url]
                and page.micro.og.get("og:type") == ["product"] and not page.native and not page.forms
                and not page.options.asks(variant) and not page.graph.is_listing() and len(page.graph.nodes) <= 2)
        item, = page.products
        market = _Market()
        market.feed(text)
        market.close()
        state, data = market.state, market.preload
        requested = path + "?country=US"
        require(market.valid() and not market.form and market.fields == {
            "return_to": requested, "country_code": "US", "locale_code": "en"})
        require(text.count(preload.PRODUCT) == 1 and text.count(preload.CURRENCY) == len(data.currencies)
                and set(data.currencies) == {"USD"} and state["currency"] == "USD"
                and state["designMode"] is False and state["handle"] + ".myshopline.com" == host
                and state["locale"] == "en" and state["routes"] == {"root": "/en-us/"}
                and re.fullmatch("[A-Z]{2}", state["customerCountry"]))
        # The literal bootstrap already provided these values. A second write
        # (even in bracket notation or to a nested route) makes them ambiguous.
        counts = Counter()
        for field, simple, offset in shopline_declarations.writes(text):
            counts[field] += 1
            if field == "isLogin":
                require(simple and counts[field] == 1 and re.compile(r"\s*false\s*;").match(text, offset))
        require(all(counts[key] == 1 for key in ("uri", "routes", "handle", "merchantId", "storeId",
                                                "currency", "customerCountry", "designMode")))
        p, uri = data.product, state["uri"]
        require(uri["alias"] == "ProductsDetail" and uri["isExact"] is True and uri["root_url"] == "/en-us"
                and uri["params"] == {"uniqueKey": p["handle"]} and uri["query"] == {"country": "US"}
                and uri["url"] == requested)
        title, = page.micro.og["og:title"]
        require(title == p["title"] or title.startswith((p["title"] + " - ", p["title"] + "-")))
        _, _, minor, _ = preload.product_evidence(p, item, url, variant, "/en-us/products/")
        return {"market": "US", "currency": "USD", "unit_price_minor": minor,
                "customer_country": state["customerCountry"], "meta_refresh": market.refresh}
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError, OverflowError):
        return None

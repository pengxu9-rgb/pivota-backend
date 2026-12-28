"""Match a Shoplazza product page to an independently reviewed, exact store pin."""
from hashlib import sha256
from html.parser import HTMLParser
import json
import os
import re

from services.payment_orchestration.storefront_contract import unique_pairs

PINS = "AGENPAZ_SHOPLAZZA_STORE_PINS"
PREFIX = "window.C_SETTINGS="
SUFFIX = ';window[atob("U0hPUExBWlpB")]= window.C_SETTINGS;'
_KEY = re.compile(r"([A-Za-z_][A-Za-z_0-9]*):")
_JSON = json.JSONDecoder(object_pairs_hook=unique_pairs)


def _require(ok):
    if not ok:
        raise ValueError("unverified shop")


def _settings(text):
    # Only the observed literal assignment. Never search inside quoted strings for keys,
    # parse arbitrary JavaScript, or execute the trailing platform alias.
    _require(len(text) <= 65536 and text.startswith(PREFIX + "{") and text.endswith("}" + SUFFIX))
    end = len(text) - len(SUFFIX) - 1
    pos, result = len(PREFIX) + 1, {}
    while pos < end:
        match = _KEY.match(text, pos)
        _require(match and match[1] not in result)
        key, pos = match[1], match.end()
        # These two members are themselves single-key JS literals. All other values are JSON.
        wrapper = {"routes": "{root:", "meta": "{page:"}.get(key)
        if wrapper:
            _require(text.startswith(wrapper, pos))
            pos += len(wrapper)
        result[key], pos = _JSON.raw_decode(text, pos)
        if wrapper:
            _require(text[pos] == "}")
            pos += 1
        if pos == end:
            return result
        _require(text[pos] == ",")
        pos += 1
    raise ValueError("incomplete settings")


class _Identity(HTMLParser):
    def __init__(self):
        super().__init__()
        self.names = []
        self.settings = None
        self.script = False
        self.inert = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("template", "noscript"):
            self.inert += 1
        if tag == "meta":
            _require(not any(k in ("property", "name", "itemprop") and (v or "").lower().split(":")[-1]
                             in ("brand", "vendor", "seller", "merchant") for k, v in attrs))
        if tag == "meta" and any(k in ("property", "name") and (v or "").lower() == "og:site_name"
                                 for k, v in attrs):
            a = dict(attrs)
            _require(not self.inert and len(a) == len(attrs) and a.get("property") == "og:site_name")
            self.names.append(a["content"])
        if tag == "script":
            self.script = not attrs and not self.inert

    def handle_endtag(self, tag):
        if tag in ("template", "noscript"):
            self.inert -= 1
        if tag == "script":
            self.script = False

    def handle_data(self, text):
        if self.script and text.startswith(PREFIX):
            _require(self.settings is None)
            self.settings = _settings(text)


def identity(raw, parent):
    """Return a candidate for independent comparison. This alone never admits a seller."""
    text = raw.decode("utf-8")
    _require(len(re.findall(r"\bC_SETTINGS\s*=(?!=)", text)) == 1
             and not re.search(r"\bC_SETTINGS\.(?:shop|slug|currency_code|market|meta)(?:\.\w+)*\s*=(?!=)", text))
    page = _Identity()
    page.feed(text)
    page.close()
    data = page.settings
    _require(data and not page.inert and data["namespace"] == "production"
             and data["app_root_domain"] == "shoplazza.com" and data["store_trial"] is False
             and data["password_enabled"] is False and data["currency_code"] == "USD"
             and data["routes"] == "" and data["meta"]["template_name"] == "product"
             and data["meta"]["resource_id"] == parent)
    market = data["market"]
    _require(market["market_currency"] in (None, "USD") and market["market_domain"] is None)
    shop, slug = data["shop"], data["slug"]
    sid, name = shop["shop_id"], shop["shop_name"]
    _require(re.fullmatch("[1-9][0-9]{0,19}", sid) and re.fullmatch("[a-z0-9][a-z0-9-]{0,61}[a-z0-9]", slug)
             and type(shop["shop_env"]) is int and shop["shop_env"] == 0 and shop["wholesale_enabled"] is False
             and page.names == [name] and re.fullmatch(r"[\w][\w .&'-]{0,99}", name) and name == name.strip()
             and data["sa_web_url"] == "https://r.shoplazza.com/?store_id=" + sid
             and data["sa_server_url"] == "https://r.shoplazza.com/sa?project=production&store_id=" + sid)
    return {"id": sid, "slug": slug, "name": name}


def pinned(raw, host, product, selected):
    from services.payment_orchestration.merchant_actions import MissingVendor

    try:
        pins = json.loads(os.environ[PINS], object_pairs_hook=unique_pairs)
        pin = pins[host]
        _require(product["vendor"] == "" and selected.get("vendor", "") == ""
                 and all(not node.keys() & {"brand", "seller", "shop_id", "store_id", "merchant_id"}
                         and all(node[k] == "USD" for k in ("currency_code", "currencyCode") if k in node)
                         for node in (product, selected)))
        _require(pin == identity(raw, product["id"]))
        digest = sha256(json.dumps([host, pin], sort_keys=True).encode()).hexdigest()
        return pin["name"], digest
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
        raise MissingVendor() from None

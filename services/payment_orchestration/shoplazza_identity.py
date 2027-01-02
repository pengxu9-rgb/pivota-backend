"""Match a Shoplazza product page to an independently reviewed, exact store pin."""
from hashlib import sha256
from html.parser import HTMLParser
import json
import os
import re

from services.payment_orchestration.storefront_contract import unique_pairs
from services.payment_orchestration.theme_declarations import Declarations

PINS = "AGENPAZ_SHOPLAZZA_STORE_PINS"
PREFIX = "window.C_SETTINGS="
SUFFIX = ';window[atob("U0hPUExBWlpB")]= window.C_SETTINGS;'
_THEME = Declarations(("C_SETTINGS", "SHOPLAZZA"), encoded_alias="U0hPUExBWlpB")
_KEY = re.compile(r"([A-Za-z_][A-Za-z_0-9]*):")
_JSON = json.JSONDecoder(object_pairs_hook=unique_pairs)
_CURRENCY_FIELDS = frozenset({
    "currency", "pricecurrency", "marketcurrency", "presentmentcurrency", "localecurrency",
})
_COUNTRY_FIELDS = frozenset({
    "country", "marketcountry", "customercountry", "shippingcountry", "localecountry", "buyercountry",
})
_STORE_PREFIXES = ("shop", "store", "seller", "merchant", "owner")
_STORE_FIELDS = {prefix + suffix: suffix for prefix in _STORE_PREFIXES for suffix in ("id", "name", "slug")}
_OWNER_FIELDS = frozenset({
    "vendor", "vendorurl", "vendorid", "vendorname", "brand", "brandid", "brandname",
    *_STORE_PREFIXES, *_STORE_FIELDS,
})


def store_field(field):
    return field in _STORE_FIELDS or field in _STORE_PREFIXES


def require_store_field(field, value, store):
    """An owner declared by a control can corroborate a store, never select one."""
    if store is None:
        return  # An unpinned branded form has no independent store ID to compare.
    if field in _STORE_FIELDS:
        _require(value == store[_STORE_FIELDS[field]])
    elif field in _STORE_PREFIXES:
        _require(value in (store["id"], store["name"]))


def field_name(key):
    """Compare camelCase, snake_case and hyphenated declarations without rewriting their values."""
    return key.replace("_", "").replace("-", "").lower()


def market_field(field):
    return field == "marketdomain" or field.removesuffix("code") in _COUNTRY_FIELDS | _CURRENCY_FIELDS


def require_market(field, value):
    normalized = field.removesuffix("code")
    if normalized in _COUNTRY_FIELDS:
        _require(value == "US")
    elif normalized in _CURRENCY_FIELDS:
        _require(value == "USD")
    elif field == "marketdomain":
        _require(value is None)


def require_cart_owner(record, vendor):
    # The cart response can echo the checked line vendor. It cannot establish
    # an additional seller or replace the store bound by the product GET.
    for key, value in record.items():
        if key == "vendor":
            _require(value == vendor)
        else:
            _require(field_name(key) not in _OWNER_FIELDS)


class MarketControls(HTMLParser):
    """Verify every HTML country/currency selector or input agrees with US/USD, including HTML5 default selection."""

    def __init__(self):
        super().__init__()
        self.inert = 0
        self.ok = True
        self.select_expected = None
        self.select_size_gt_1 = False
        self.select_explicit = []
        self.select_enabled = []
        self.optgroup_disabled = False
        self.option_open = False
        self.option_disabled = False
        self.option_selected = False
        self.option_has_value = False
        self.option_value = ""
        self.option_text = []
        self.radio_groups = {}

    def _expected_for_name(self, raw_name):
        name = (raw_name or "").strip().lower()
        field = field_name(name).removesuffix("code")
        if name == "market" or field in _COUNTRY_FIELDS:
            return name, "US"
        if field in _CURRENCY_FIELDS:
            return name, "USD"
        return name, None

    def _close_option(self):
        if not self.option_open:
            return
        value = self.option_value if self.option_has_value else "".join(self.option_text).strip()
        self.option_open = False
        if not self.option_disabled:
            self.select_enabled.append(value)
            if self.option_selected:
                self.select_explicit.append(value)

    def handle_starttag(self, tag, attrs):
        if tag in ("template", "noscript"):
            self.inert += 1
        attr_keys = [(k or "").lower() for k, _ in attrs]
        has_dup_attrs = len(set(attr_keys)) != len(attr_keys)
        raw_names = [v for k, v in attrs if (k or "").lower() == "name"]
        matched_controls = [
            (norm_name, exp)
            for norm_name, exp in (self._expected_for_name(raw_name) for raw_name in raw_names)
            if exp is not None
        ]
        if tag in ("select", "optgroup", "option", "input", "form") and has_dup_attrs:
            self.ok = False
        if matched_controls and (len(raw_names) != 1 or has_dup_attrs):
            self.ok = False
        a = dict(attrs)
        if tag == "select":
            if self.select_expected is not None:
                self.ok = False
                return
            expected = matched_controls[0][1] if len(matched_controls) == 1 else None
            if len(matched_controls) > 1:
                self.ok = False
                expected = matched_controls[0][1]
            if expected is not None:
                if self.inert or has_dup_attrs or "multiple" in a:
                    self.ok = False
                size_raw = a.get("size")
                if size_raw is not None and not size_raw.isdigit():
                    self.ok = False
                self.select_expected = expected
                self.select_size_gt_1 = bool(size_raw and size_raw.isdigit() and int(size_raw) > 1)
                self.select_explicit = []
                self.select_enabled = []
                self.optgroup_disabled = False
                self.option_open = False
            return

        if self.select_expected is not None and tag == "optgroup":
            self._close_option()
            if self.inert or has_dup_attrs:
                self.ok = False
            self.optgroup_disabled = "disabled" in a
            return

        if self.select_expected is not None and tag == "option":
            self._close_option()
            if self.inert or has_dup_attrs:
                self.ok = False
            self.option_open = True
            self.option_disabled = ("disabled" in a) or self.optgroup_disabled
            self.option_selected = "selected" in a
            if self.option_selected and self.option_disabled:
                self.ok = False
            if "value" in a:
                self.option_has_value = True
                self.option_value = a["value"]
            else:
                self.option_has_value = False
                self.option_value = ""
                self.option_text = []
            return

        if tag == "input":
            if not matched_controls:
                return
            if self.inert or has_dup_attrs or len(raw_names) != 1:
                self.ok = False
                return
            name, expected = matched_controls[0]
            itype = (a.get("type") or "text").strip().lower()
            if itype in ("radio", "checkbox"):
                group = self.radio_groups.setdefault((name, expected), [])
                if "checked" in a:
                    if "disabled" in a:
                        self.ok = False
                    group.append(a.get("value", ""))
            else:
                if a.get("value") != expected:
                    self.ok = False

    def handle_data(self, data):
        if self.option_open and not self.option_has_value:
            self.option_text.append(data)

    def handle_endtag(self, tag):
        if tag in ("template", "noscript"):
            if self.inert <= 0:
                self.ok = False
            else:
                self.inert -= 1
            return
        if self.select_expected is not None and tag == "option":
            self._close_option()
            return
        if self.select_expected is not None and tag == "optgroup":
            self._close_option()
            self.optgroup_disabled = False
            return
        if self.select_expected is not None and tag == "select":
            self._close_option()
            self.optgroup_disabled = False
            if len(self.select_explicit) > 1:
                self.ok = False
            elif len(self.select_explicit) == 1:
                if self.select_explicit[0] != self.select_expected:
                    self.ok = False
            else:
                if self.select_size_gt_1 or not self.select_enabled or self.select_enabled[0] != self.select_expected:
                    self.ok = False
            self.select_expected = None

    def valid(self):
        if self.inert != 0 or self.select_expected is not None or self.option_open:
            return False
        for (_name, expected), vals in self.radio_groups.items():
            if vals != [expected]:
                return False
        return self.ok


def us_market_controls(text):
    parser = MarketControls()
    parser.feed(text)
    parser.close()
    return parser.valid()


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
        self.settings = self.bootstrap = None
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
            self.bootstrap = text


def identity(raw, parent, *, optional=False):
    """Return a candidate for independent comparison. This alone never admits a seller."""
    text = raw.decode("utf-8")
    _require(us_market_controls(text))
    page = _Identity()
    page.feed(text)
    page.close()
    if optional and not page.bootstrap and not page.names:
        # A legacy branded form can lack store settings entirely. Partial or
        # computed declarations must not take that path.
        _require(not any(_THEME.writes(text)))
        return None
    # Exempt only the exact literal and its platform alias validated by _settings.
    # Neither the original nor its alias may be rewritten elsewhere on the page.
    _require(page.bootstrap and text.count(page.bootstrap) == 1)
    _require(not any(_THEME.writes(text.replace(page.bootstrap, " ", 1))))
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
    store = {"id": sid, "slug": slug, "name": name}
    for node in (data, market, shop):
        for key, value in node.items():
            # Null is the platform default only on this canonical setting.
            if node is market and key == "market_currency" and value is None:
                continue
            field = field_name(key)
            require_market(field, value)
            if not (node is data and key == "shop"):
                require_store_field(field, value, store)
    _require(re.fullmatch("[1-9][0-9]{0,19}", sid) and re.fullmatch("[a-z0-9][a-z0-9-]{0,61}[a-z0-9]", slug)
             and type(shop["shop_env"]) is int and shop["shop_env"] == 0 and shop["wholesale_enabled"] is False
             and page.names == [name] and re.fullmatch(r"[\w][\w .&'-]{0,99}", name) and name == name.strip()
             and data["sa_web_url"] == "https://r.shoplazza.com/?store_id=" + sid
             and data["sa_server_url"] == "https://r.shoplazza.com/sa?project=production&store_id=" + sid)
    return store


def candidate(raw, host, product, selected):
    """Require consistent blank-vendor evidence before comparison or pin lookup."""
    _require(product["vendor"] == "")
    return _store_evidence(raw, host, product, selected, branded=False)


def _store_evidence(raw, host, product, selected, *, branded):
    vendor = product["vendor"]
    for node in (product, selected, *product["variants"]):
        _require(node.get("vendor", vendor) == vendor and node.get("vendor_url", "") == "")
        for key, value in node.items():
            field = field_name(key)
            require_market(field, value)
            if branded and key == "brand":
                _require(value == vendor)
            elif key not in ("vendor", "vendor_url"):
                _require(field not in _OWNER_FIELDS)
    shop = identity(raw, product["id"], optional=branded)
    if shop is None:
        return None
    if host.endswith(".myshoplaza.com"):
        _require(host == shop["slug"] + ".myshoplaza.com")
    return shop


def store_pin(host):
    """Routing hint only. Each response must independently prove the full identity."""
    try:
        pin = json.loads(os.environ[PINS], object_pairs_hook=unique_pairs)[host]
        if (isinstance(pin, dict) and set(pin) == {"id", "slug", "name"}
                and all(isinstance(value, str) and value.strip() for value in pin.values())):
            return pin
    except (ValueError, KeyError, TypeError, RecursionError):
        pass
    return None


def branded_store_digest(raw, host, product, selected):
    """On pinned stores a product brand never overrides contradictory store evidence."""
    pin = store_pin(host)
    if pin is None:
        return None
    shop = _store_evidence(raw, host, product, selected, branded=True)
    if shop is None:
        # Bind the routing decision without claiming the page proved store
        # ownership. Losing a previously verified bootstrap must change the key.
        return _digest(host, pin, legacy=True)
    _require(shop == pin)
    return _digest(host, pin)


def _digest(host, pin, *, legacy=False):
    evidence = [host, pin, "legacy-branded"] if legacy else [host, pin]
    return sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()


def pinned(raw, host, product, selected):
    from services.payment_orchestration.merchant_actions import MissingVendor

    try:
        pin = store_pin(host)
        _require(pin and pin == candidate(raw, host, product, selected))
        return pin["name"], _digest(host, pin)
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
        raise MissingVendor() from None

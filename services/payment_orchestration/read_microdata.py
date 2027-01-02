"""Read-only product evidence. Never submit forms, evaluate scripts or follow their URLs."""
import json
import re
from urllib.parse import urlsplit

from services.payment_orchestration import read_money, shoplazza_identity, storefront_links
from services.payment_orchestration.storefront_contract import (
    VerificationError, unique_pairs, valid_item_id, verify_us_variant_evidence,
)

_UUID = re.compile(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}")
_DETAIL = re.compile(r"""\.product_detail\(\{\s*(?:section_id:\s*(["'])([0-9]{1,25})\1\s*,\s*)?"""
                     r"""(?:product|'product'|"product")\s*:\s*(?=\{)""")
_DETAIL_END = re.compile(r"""\s*(?:,\s*initialSlide:\s*0\s*)?\}\s*(?:,\s*(?:true|"detail"|'detail')\s*,\s*true\s*)?\)\s*;""")
_INIT = re.compile(r"""\s*try\s*\{\s*\$\(function\s*\(\)\s*\{\s*\$\((['"])\.product-detail-([0-9]{1,25})\1\)""")
_MAX_DATA = 256 * 1024


def _check(ok):
    if not ok:
        raise VerificationError("product_metadata_invalid")


def _one(items):
    item, = items
    return item


def _price(value):
    return storefront_links._unit_price({"price": value, "priceCurrency": "USD"})


def _selection(product, page):
    pid = product["id"]
    _check(valid_item_id(pid) and _UUID.fullmatch(pid) and product["url"] == page.path == "/products/" + product["handle"])
    variants = product["variants"]
    _check(isinstance(variants, list) and 0 < len(variants) <= 100)
    seen = set()
    for v in variants:
        key = v["id"]
        _check(valid_item_id(key) and _UUID.fullmatch(key) and key != pid and key not in seen and v["product_id"] == pid
               and v["url"] == page.path + "?variant=" + key and type(v["available"]) is bool)
        seen.add(key)
    selected = _one(v for v in variants if v["id"] == page.wanted)
    verify_one_unit(product, selected)
    _check(product.get("selected_variant_id") in (None, page.wanted))
    return pid, product["title"], product["vendor"], selected


def verify_one_unit(product, selected):
    """The exact read and each advertised Shoplazza choice need the same unit terms."""
    _check(selected["available"] is product["available"] and _price(product["price"]) == _price(selected["price"]))
    verify_us_variant_evidence(product["vendor"], product, selected)
    for node in (product, selected):
        _check(node.get("mixed_wholesale", False) is False and not node.keys() & {
            "eligibleQuantity", "referenceQuantity", "unitCode", "unitText", "validForMemberTier"})
        minimum = node.get("min_quantity", 1)
        _check(type(minimum) is int and minimum == 1)
        if "wholesale_price" in node:
            tiers = node["wholesale_price"]
            _check(isinstance(tiers, list) and len(tiers) == 1)
            tier = tiers[0]
            _check(isinstance(tier, dict) and set(tier) == {"price", "min_quantity"}
                   and type(tier["min_quantity"]) is int and tier["min_quantity"] == 1
                   and _price(tier["price"]) == _price(selected["price"]))


class Evidence:
    """Collect only declarations relevant to the requested product identifier."""
    def __init__(self, page):
        self.page = page
        self.uuid = _UUID.fullmatch(page.wanted or "")
        # Country and currency controls can precede the product script.
        self.market = shoplazza_identity.MarketControls() if self.uuid else None
        self.code = re.fullmatch(r"/[a-zA-Z0-9_-]+[-_]p/([a-z0-9_-]+)\.htm", page.path)
        self.script = None
        self.data = []
        self.initializers = 0
        self.image = None
        self.inputs = []
        self.forms = []
        self.active = None
        self.field = None
        self.values = {}

    def start(self, tag, attrs):
        if not (self.code or self.uuid):
            return
        a = dict(attrs)
        if tag == "input" and a.get("name") in ("ProductCode", "variant_id"):
            _check(not any(t[0] in ("template", "noscript") for t in self.page.stack)
                   and "disabled" not in a and "form" not in a)
        if self.uuid:
            self.market.handle_starttag(tag, attrs)
            if tag == "script" and "src" not in a and not any(t[0] in ("template", "noscript") for t in self.page.stack):
                self.script = a
            if tag == "input" and a.get("name") == "variant_id":
                _check(len(attrs) == len(a) and not self.inputs and a.get("type") == "hidden")
                self.inputs.append((a["id"], a["value"]))
            return
        _check(self.field is None)
        stack = self.page.stack
        if tag == "form" and a.get("id") == "vCSS_mainform":
            _check(not self.forms and len(attrs) == len(a))
            self.forms.append(a)
            self.active = len(stack)
        if tag == "input" and a.get("name") == "ProductCode":
            _check(self.active is not None and len(attrs) == len(a) and not self.inputs
                   and "form" not in a and a["type"] == "hidden")
            self.inputs.append(a["value"])
        if self.active is None:
            return
        _check(tag not in ("form", "select") or tag == "form" and len(stack) == self.active)
        prop = a.get("itemprop")
        if prop in (None, "manufacturer", "description", "offers"):
            return
        if prop == "image":
            _check(self.image is None and tag == "img" and a["id"] == "product_photo")
            self.image = urlsplit(a["src"]).path
            return
        _check(prop in ("name", "price", "priceCurrency", "availability"))
        scopes = [s[2] for s in stack if s[2]]
        _check(scopes == (["schema.org/Product"] if prop == "name" else ["schema.org/Product", "schema.org/Offer"])
               and prop not in self.values and not any(t[0] in ("template", "noscript") for t in stack))
        if prop in ("price", "name"):
            _check(tag == "span")
            self.field = prop, a.get("content")
        else:
            _check(tag == "meta" and prop in ("priceCurrency", "availability"))
            self.values[prop] = a["content"]

    def end(self, tag):
        if self.market:
            self.market.handle_endtag(tag)
        if tag == "script":
            self.script = None
        if self.field:
            _check(tag == "span" and self.field[0] in self.values)
            self.field = None
        if self.active is not None and tag == "form":
            _check(len(self.page.stack) > self.active and self.page.stack[self.active][0] == "form")
            self.active = None

    def text(self, text):
        if self.market:
            self.market.handle_data(text)
        if self.field:
            prop, content = self.field
            _check(prop not in self.values and (content == text.strip() or prop == "name" and content is None))
            self.values[prop] = text.strip()
        if self.script is None:
            return
        decoder = json.JSONDecoder(object_pairs_hook=unique_pairs, parse_float=str)
        if self.script.get("id") == "product-json":
            _check(not self.data and self.script.get("type") == "application/json" and len(text) <= _MAX_DATA)
            doc = decoder.decode(text)
            _check(self.script["data-id"] == doc["product"]["id"] and doc["selected"]["id"] == self.page.wanted)
            self.data.append((doc["product"], doc["selected"]))
        elif self.script.get("type", "") in ("", "text/javascript", "application/javascript"):
            initializer = _INIT.match(text)
            for match in _DETAIL.finditer(text):
                primary = initializer and initializer.end() == match.start()
                _check(match[2] is None or primary and match[2] == initializer[2])
                if primary:
                    # A comment/string or secondary declaration cannot establish selection.
                    self.initializers += 1
                _check(len(self.data) < 2)
                product, end = decoder.raw_decode(text[match.end():match.end() + _MAX_DATA])
                # Reject trailing overrides in the surrounding JavaScript object.
                _check(_DETAIL_END.match(text, match.end() + end))
                self.data.append((product, None))

    def aliases(self, page):
        if not self.code or not self.forms:
            return ()
        _check(page.products == page.offers == 1 and not page.graph.nodes and not page.contexts
               and not page.articles and not page.ids and not page.product_details and not page.form_skus
               and not page.ld and self.active is None and self.field is None and page.canonical in ([], [page.url]))
        form = _one(self.forms)
        code = _one(self.inputs)
        _check(valid_item_id(code) and code == page.wanted and code.lower() == self.code[1]
               and self.image and self.image.endswith("/v/vspfiles/photos/" + code + "-2T.jpg")
               and form["method"].lower() == "post" and form["name"] == "MainForm"
               and form["action"] == "/ProductDetails.php?ProductCode=" + code)
        meta = page.meta
        alias = _one(meta["og:url"])
        origin = "https://" + urlsplit(page.url).netloc
        _check(alias in (origin + "/product_p/" + code.lower() + ".htm", origin + "/product-p/" + code.lower() + ".htm")
               and meta["og:type"] == ["product"] and set(page.micro) <= {"brand", "priceCurrency", "availability"})
        # Some SEO titles omit a suffix or expand the designer's name.
        title = _one(meta["og:title"]).split(" | ")
        name = self.values["name"]
        _check(name in title or (page.canonical and len(title[0].split()) >= 2
                                 and (name.startswith(title[0] + " ") or
                                      (" - " in name and title[0].startswith(name.split(" - ")[0] + " ")
                                       and name.split()[-1] in title[0].split()))))
        return (alias,) if alias != page.url else ()

    def item(self, page):
        if self.forms:
            return {"name": self.values["name"], "sku": page.wanted,
                    "brand": _one(page.micro.get("brand", [None])), "offers": self.values}
        if self.data:
            product, selected = _one(self.data)
            _check(selected is not None and not page.products and not page.offers and not page.graph.nodes)
            return {"name": product["title"], "offers": {
                "price": selected["price"], "priceCurrency": "USD",
                "availability": "InStock" if selected["available"] else "OutOfStock"}}
        return None

    def bind(self, page, item):
        if not self.data:
            return item
        if not self.market.valid():
            raise VerificationError("price_unverified")
        pid, title, vendor, variant = _selection(self.data[0][0], page)
        meta = page.meta
        _check(not page.products and not page.offers and page.canonical == [page.url] and meta["og:url"] == [page.url]
               and meta["og:type"] == ["product"] and meta["og:title"] == [title] and title == item["name"]
               and not page.parent_id and not page.contexts and not page.ids and not page.form_skus
               and meta.get("product:price:currency") == ["USD"] and item.get("sku", page.wanted) == page.wanted
               and _price(_one(meta["product:price:amount"])) == _price(variant["price"])
               and read_money.unit_price(item["offers"]) == _price(variant["price"])
               and meta["product:availability"] == ["in stock" if variant["available"] else "out of stock"]
               and isinstance(vendor, str) and (not vendor or item.get("brand") in (None, "", vendor)))
        if self.data[0][1] is not None:
            # A native form can repeat the same selected UUID under its parent. Never pick an option from it.
            verify_us_variant_evidence(vendor, self.data[0][1])
            _check(self.inputs in ([], [("selected_variant_id_" + pid, page.wanted)])
                   and len(self.data) == 1 and self.data[0][1] == variant
                   and meta["product:retailer_item_id"] == [page.wanted])
        else:
            _check(self.initializers == 1 and _one(self.inputs) == ("selected_variant_id_" + pid, page.wanted)
                   and meta["product:retailer_item_id"] == [pid] and page.graph.nodes)
            for data, selected in self.data[1:]:
                _check(selected is None and _selection(data, page) == (pid, title, vendor, variant))
        page.parent_id = pid
        return dict(item, sku=page.wanted, brand=vendor or item.get("brand"))

"""Two specific one-item cart instructions. Never evaluate theme scripts or serialize a DOM."""
from dataclasses import dataclass, field
from html.parser import HTMLParser
import json
import os
import re

from services.payment_orchestration import shoplazza_identity
from services.payment_orchestration.cart_forms import data_permits_one_unit, require_one_unit
from services.payment_orchestration.storefront_contract import VerificationError

HOSTS = "AGENPAZ_MERCHANT_ACTION_HOSTS"
AJAX = "shoplazza_ajax"
STORE_AJAX = "shoplazza_store_ajax"
MULTIPART = "multipart_form"


def evidence(binding):
    if binding == MULTIPART:
        return MULTIPART
    if isinstance(binding, str) and binding.startswith(STORE_AJAX + ":"):
        return STORE_AJAX
    if isinstance(binding, str) and binding.startswith(AJAX + ":"):
        return AJAX
    return "form"


def enabled(host):
    return bool(host) and host in {v.strip() for v in os.getenv(HOSTS, "").split(",")}


class MissingVendor(VerificationError):
    """A usable add control cannot identify the seller."""

    def __init__(self):
        super().__init__("checkout_unverified")


def require(ok):
    if not ok:
        raise VerificationError("checkout_unverified")


@dataclass(frozen=True)
class Action:
    # Only binding leaves the parser on preview. The worker uses its own fresh token.
    binding: str
    token: str = field(default="", repr=False)
    options: str = ""
    store_bound: bool = False

    def bind_store(self, digest, *, blank_vendor):
        kind = STORE_AJAX if blank_vendor else AJAX
        return Action(f"{kind}:{digest}:{self.options}", options=self.options, store_bound=True)


class _Controls(HTMLParser):
    inert = 0
    form = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("template", "noscript"):
            self.inert += 1
        require(tag != "base" and not a.keys() & {"formaction", "formmethod", "formenctype", "formtarget"}
                and not (tag == "input" and (a.get("type") or "").lower() == "password")
                and not (tag == "fieldset" and "disabled" in a))
        if tag == "meta":
            require((a.get("http-equiv") or "").lower() != "refresh"
                    and not (a.get("property") or "").startswith(("og:price:", "product:sale_price:")))
        if tag == "form":
            require(not self.form)
            self.form = True
        if (a.keys() & {"data-available-stock", "data-quantity-min", "data-quantity-max", "data-variant-id"}
                or (self.form and any(k.startswith("data-") for k in a))
                or tag in ("form", "button", "input", "label", "spz-product-form", "spz-quantity", "spz-variants")):
            require(len(a) == len(attrs))
        self.start(tag, a)

    def handle_endtag(self, tag):
        if tag in ("template", "noscript"):
            require(self.inert)
            self.inert -= 1
        if tag == "form":
            require(self.form)
            self.form = False
        self.end(tag)

    def read(self, raw):
        self.feed(raw.decode("utf-8"))
        self.close()
        require(not self.inert and not self.form)


class _Shoplazza(_Controls):
    inside = variants = False
    main = quantity = submit = selectors = forms = 0

    def __init__(self, product, selected, store):
        super().__init__()
        self.parent, self.variant, self.store = product["id"], selected["id"], store
        self.selected = selected
        self.count = len(product["variants"])
        self.checked = []
        self.radios = {}
        self.radio_ids = {}
        self.labels = []
        self.label = None
        self.vendor = product["vendor"]

    def start(self, tag, a):
        if tag == "spz-product-form":
            require(not self.inert and not self.form and not self.main and a["id"] == "product-info-body"
                    and a["product-id"] == self.parent and a["variant-id"] == self.variant
                    and not a.keys() & {"action", "action-xhr", "disabled", "hidden", "onsubmit", "target"})
            self.inside = True
            self.main += 1
        if "form" in a:
            require(self.inside and self.variants and tag == "input")
        if not self.inside:
            if tag == "form":
                require((not a.get("action") and a.get("action-xhr") in
                         ("/api/cart/note", "/api/customers/newsletters")) or
                        (a.get("id", "").startswith("app-smart-search-form-") and a.get("method") == "GET"
                         and not a.keys() & {"action", "action-xhr"}))
            require(a.get("role") != "addToCart" and a.get("id") not in
                    ("product-info-body", "pd-info-qty", "product-info-variants"))
            return
        require(tag not in ("select", "textarea", "object", "iframe", "template"))
        # Any control in the selected form may narrow quantity or stock.
        require(data_permits_one_unit(a))
        # Labels can wrap a radio or point to one by id, before or after the input.
        # Resolve them only when all radio IDs and option combinations are known.
        if tag == "label" and self.variants:
            require(self.label is None and not self.inert)
            self.label = (a.get("for"), [], [])
        if self.label is not None and tag != "input":
            require(not a.keys() & {"hidden", "disabled", "aria-disabled", "onclick"})
            self.label[1].append(a)
        elif tag != "input":
            require_selection(a, self.parent, self.variant, html=True, store=self.store)
            _require_shoplazza_terms(a, self.selected, self.count, self.vendor)
        if tag in ("form", "input", "button", "spz-variants", "spz-quantity"):
            require(not self.inert and not a.keys() & {"disabled", "hidden", "onclick", "required",
                                                       "action", "action-xhr", "onsubmit", "aria-disabled"})
        if tag == "form":
            require(not a)
            self.forms += 1
        if tag == "spz-variants":
            require(self.form and not self.selectors and a["src"] == "script:product-json"
                    and a["id"] == "product-info-variants")
            self.selectors += 1
            self.variants = True
        if tag == "input":
            require(self.variants and self.form and a["form"] == "product-info-body" and a["type"] == "radio"
                    and a["value"] == a["option"] and a["name"].startswith("product-info-variant-"))
            pair = (a["name"].removeprefix("product-info-variant-"), a["value"])
            require(pair not in self.radios)
            self.radios[pair] = [a]
            if "id" in a:
                require(a["id"] and a["id"] not in self.radio_ids)
                self.radio_ids[a["id"]] = pair
            if self.label is not None:
                self.label[2].append(pair)
            if "checked" in a:
                self.checked.append(pair)
        if tag == "spz-quantity":
            require(self.form and a["id"] == "pd-info-qty" and a["min"] == a["value"] == "1"
                    and re.fullmatch("[1-9][0-9]{0,9}", a["max"]) and a.get("step", "1") == "1")
            self.quantity += 1
        if tag == "button":
            require(self.form and a["type"] == "button" and a["role"] in ("addToCart", "buyNow")
                    and a.get("@tap") == "product-info-variants.toggleAttribute(force=true,key='needValidate',value=true);")
            if a["role"] == "addToCart":
                require(a["data-track-source"] == a["data-track-content"] == "add_to_cart")
                self.submit += 1

    def end(self, tag):
        if tag == "label" and self.variants:
            require(self.label is not None)
            self.labels.append(self.label)
            self.label = None
        if tag == "spz-variants" and self.inside:
            require(self.variants and self.label is None)
            for target, attrs, wrapped in self.labels:
                if target is None:
                    pair, = wrapped
                else:
                    pair = self.radio_ids[target]
                    require(not wrapped or wrapped == [pair])
                self.radios[pair].extend(attrs)
            self.variants = False
        if tag == "spz-product-form":
            require(self.inside and not self.variants and not self.form)
            self.inside = False


def require_selection(record, parent, variant, *, html=False, store=None):
    """Each declared selector must name the same parent and option as the native form."""
    for key, value in record.items():
        field = shoplazza_identity.field_name(key)
        if html:
            field = field.removeprefix("data")
            shoplazza_identity.require_store_field(field, value, store)
        if field in {"variantid", "selectedvariantid"}:
            require(value == variant)
        elif field in {"productid", "parentid", "parentproductid"}:
            require(value == parent)
        shoplazza_identity.require_market(field, value)


VARIANT_COUNTS = {"variantcount", "variantscount", "totalvariants", "totalvariantcount", "totalvariantscount",
           "varianttotal", "variantstotal", "skucount", "skuscount", "totalskus"}


def require_variant_count(record, count):
    """A loaded array is not a complete option list if a declared total disagrees."""
    for key, value in record.items():
        if shoplazza_identity.field_name(key) in VARIANT_COUNTS:
            require(type(value) is int and value == count)


def require_control_terms(attrs, variant, sku, minor, count, *, strict=False):
    """Display fields may veto, never supply, the independently verified selection.

    SKU IDs are selectors. A bare SKU can repeat the printed code or the selector.
    A control price is a USD decimal, never guessed to be an integer number of cents.
    """
    from services.payment_orchestration import read_microdata

    for key, value in attrs.items():
        field = shoplazza_identity.field_name(key).removeprefix("data")
        if field in {"skuid", "selectedskuid", "variantid", "selectedvariantid"}:
            require(value == variant)
        elif field in {"sku", "variantsku", "selectedsku"}:
            require(value == variant or (sku and value == sku))
        elif field in {"price", "unitprice", "variantprice", "saleprice", "skuprice", "productprice", "discountprice"}:
            require(read_microdata._price(value) == minor)
        elif field in VARIANT_COUNTS:
            require(value == str(count))
        elif field in {"available", "instock", "availableforsale", "enabled"}:
            require(value == "true")
        elif field in {"soldout", "disabled", "outofstock", "hasmorevariants", "hasnextpage", "hasmore",
                       "requiressellingplan", "loginrequired", "allowoversold", "infinitestock"}:
            require(value == "false")
        elif field in {"inventoryquantity", "stockquantity", "availablequantity", "quantityavailable",
                       "availablestock", "stock", "maxquantity", "maximumquantity", "quantitymax"}:
            require(re.fullmatch("[1-9][0-9]{0,12}", value or ""))
        elif field in {"minquantity", "minimumquantity", "quantitymin", "quantitystep", "quantityincrement"}:
            require(value in ("0", "1") if field in {"minquantity", "quantitymin"} else value == "1")
        elif key == "data-hidden":
            require(value == "false")
        elif strict and key.startswith("data-"):
            # Never infer safety from an unrecognized control term. Only presentation
            # metadata and fields checked by require_selection or the vendor guard remain.
            require(key in {"data-keyword", "data-type", "data-track", "data-track-content", "data-track-source",
                            "data-version", "data-nosnippet"}
                    or field in {"productid", "parentid", "parentproductid", "vendor", "brand", "vendorname",
                                 "brandname", "vendorid", "brandid", "vendorurl"}
                    or shoplazza_identity.market_field(field) or shoplazza_identity.store_field(field))


def _require_shoplazza_terms(attrs, variant, count, vendor):
    from services.payment_orchestration import read_microdata

    for key, value in attrs.items():
        field = shoplazza_identity.field_name(key).removeprefix("data")
        if field in {"vendor", "brand", "vendorname", "brandname"}:
            require(value == vendor)
        elif field in {"vendorid", "brandid", "vendorurl"}:
            require(not value)
    require_control_terms(attrs, variant["id"], variant.get("sku"), read_microdata._price(variant["price"]),
                          count, strict=True)


def shoplazza(raw, product, selected, *, store):
    controls = _Shoplazza(product, selected, store)
    require_variant_count(product, controls.count)
    controls.read(raw)
    require(not controls.inside and controls.main == controls.forms == controls.selectors
            == controls.quantity == controls.submit == 1)
    options = [(o["name"], o["value"]) for o in selected["options"]]
    require(controls.checked == options and 1 <= len(options) == len(product["options"]) <= 3
            and len({k for k, _ in options}) == len(options))
    groups = product["options"]
    for i, (key, value) in enumerate(options, 1):
        group = groups[i - 1]
        values = group["values"]
        require(group["name"] == key and group["position"] == i and key and value
                and isinstance(values, list) and len(values) == len(set(values)) and value in values)
    require(set(controls.radios) == {(o["name"], v) for o in groups for v in o["values"]})
    # Every radio selection must resolve to one UUID. Sibling prices and
    # availability are independent of the buyer's selected variant.
    seen = set()
    matched = set()
    for variant in product["variants"]:
        values = tuple(variant[f"option{i}"] for i in range(1, len(groups) + 1))
        require(values not in seen and variant["title"] == "-".join(values))
        seen.add(values)
        require(not any(variant.get(f"option{i}") for i in range(len(groups) + 1, 4)))
        require([(o["name"], o["value"]) for o in variant["options"]]
                == [(g["name"], value) for g, value in zip(groups, values)])
        require(all(value in group["values"] for group, value in zip(groups, values)))
        require_selection(variant, product["id"], variant["id"])
        for group, value in zip(groups, values):
            # A radio shared across dimensions must agree with every row it could select.
            pair = (group["name"], value)
            matched.add(pair)
            for attrs in controls.radios[pair]:
                require_selection(attrs, product["id"], variant["id"], html=True, store=store)
                _require_shoplazza_terms(attrs, variant, controls.count, controls.vendor)
    require(matched == set(controls.radios))
    require_selection(product, product["id"], selected["id"])
    for record in (product, selected):
        require(not record.get("flashsale_info", {}).get("discount_id")
                and not record.keys() & {"custom", "properties", "personalization", "selling_plan_id"})
    encoded = json.dumps(options, separators=(",", ":"))
    return Action(AJAX + ":" + encoded, options=encoded)


class _ShortOrder(_Controls):
    active = seen = pricing = False
    stock = adds = 0

    def __init__(self, host, variant):
        super().__init__()
        self.origin, self.variant = "https://" + host, variant
        self.inputs = {}
        self.price = []

    def start(self, tag, a):
        require("form" not in a)
        if tag == "form":
            path = a["action"]
            if path != "/cart/add":
                require(path in ("/search", self.origin + "/wishlist_product/set_price_notification",
                                 self.origin + "/account/logout"))
                return
            require(not self.inert and not self.seen and a == {
                "action": "/cart/add", "method": "post", "enctype": "multipart/form-data",
                "data-product-id": self.variant, "data-product-ui": "short_order_form"})
            self.active = self.seen = True
        if not self.active:
            require("data-add-to-cart" not in a)
            return
        require(not self.inert and tag not in ("object", "textarea", "select", "script", "iframe")
                and not a.keys() & {"disabled", "required", "aria-disabled"} and not any(k.startswith("on") for k in a))
        require(data_permits_one_unit(a))
        if "data-available-stock" in a:
            require(a["data-product-id"] == "0J" + self.variant)
            self.stock += 1
        if tag == "table" and a.get("class") == "pricing":
            require(not self.price)
            self.pricing = True
        if tag == "input":
            name = a["name"]
            require(name not in self.inputs)
            if name == "product[quantity]":
                require_one_unit(a)
            self.inputs[name] = (a["type"], a.get("value", ""))
        if tag == "button":
            if a.get("type", "submit") == "button":
                require(not a.keys() & {"name", "data-add-to-cart"})
            else:
                require(a.get("type", "submit") == "submit" and a["name"] == "submit"
                        and a["value"] in ("add_to_cart", "add_to_list"))
                if a["value"] == "add_to_cart":
                    require(a["data-add-to-cart"] == "true" and a["data-freeze-cart"] == "false" and "hidden" not in a)
                    self.adds += 1
                else:
                    require("data-add-to-cart" not in a)

    def end(self, tag):
        if tag == "table":
            self.pricing = False
        if tag == "form":
            require(not self.pricing)
            self.active = False

    def handle_data(self, data):
        if self.pricing and data.strip():
            self.price.append(data.strip())


def multipart(raw, host, variant, minor):
    controls = _ShortOrder(host, variant)
    controls.read(raw)
    kind, token = controls.inputs.pop("session_id")
    require(kind == "hidden" and re.fullmatch("[a-f0-9]{32}", token)
            and controls.stock == controls.adds == 1 and controls.inputs == {
                "product[id]": ("hidden", variant), "product[quantity]": ("text", "1"),
                "wishlist_product[notify_stock_quantity]": ("text", ""),
                "wishlist_product[quantity_desired]": ("text", "")})
    require(controls.price[:4] == ["Price break", "Unit price (US$)", "1", f"{minor // 100}.{minor % 100:02d}"]
            and "1" not in controls.price[4::2])
    return Action(MULTIPART, token)

"""Read the product assignment on SHOPLINE's server-rendered storefront. No script execution."""
from html.parser import HTMLParser
import json
from urllib.parse import urlsplit

from services.payment_orchestration import cart_forms, merchant_actions, shopline_declarations
from services.payment_orchestration.storefront_contract import (
    VerificationError, unique_pairs, valid_item_id, verify_us_variant_evidence,
)

PRODUCT = "__PRELOAD_STATE__.product="
PREFIX = "if(!window.__PRELOAD_STATE__){ window.__PRELOAD_STATE__ = {} };"
CURRENCY = "__PRELOAD_STATE__.currencyCode="


def require(ok, code="product_ambiguous"):
    if not ok:
        raise VerificationError(code)


class _Page(HTMLParser):
    script = False
    product = None
    stepper = buttons = count = adds = 0
    container = None
    depth = 0

    def __init__(self):
        super().__init__()
        self.currencies, self.countries = [], []
        self.declarations = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        require(tag not in ("base", "template", "noscript", "select", "textarea") and not a.keys() & {"form", "formaction", "formmethod", "formtarget"}
                and not (tag == "fieldset" and "disabled" in a))
        if tag == "meta":
            require((a.get("http-equiv") or "").lower() != "refresh"
                    and not (a.get("property") or "").startswith(("product:", "og:price:", "og:availability")))
        if tag == "script":
            self.script = not attrs
        if tag == "form":
            require(a.get("action") == "/localization")
        if tag == "div":
            if self.container:
                self.depth += 1
            if a.get("id") in ("product-detail-sku-stepper_productDetail", "product-button-list_productDetail"):
                require(not self.container and len(a) == len(attrs) and not a.keys() & {"hidden", "disabled"})
                self.container = a["id"]
                if self.container.startswith("product-detail"):
                    self.stepper += 1
                else:
                    self.buttons += 1
        if self.container or "data-ssr-plugin-pdp-button-addtocart" in a:
            require(len(a) == len(attrs) and cart_forms.data_permits_one_unit(a), "checkout_unverified")
            self.declarations.append(a)
        if tag == "input":
            require(len(a) == len(attrs) and (a.get("type") or "").lower() != "password"
                    and a.get("name") not in ("quantity", "id", "variant_id", "productSeq"))
            if a.get("name") == "country_code":
                self.countries.append(a["value"])
            if "stepper-input" in a.get("class", "").split() or self.container:
                require(self.container == "product-detail-sku-stepper_productDetail"
                        and a["type"] == "text" and a["value"] == "1" and "stepper-input" in a["class"].split()
                        and not a.keys() & {"disabled", "hidden", "name", "required"})
                cart_forms.require_one_unit(a)
                self.count += 1
        if tag == "button" and "shopline-element-add-to-cart" in a.get("class", "").split():
            require("data-ssr-plugin-pdp-button-addtocart" in a)
        if "data-ssr-plugin-pdp-button-addtocart" in a:
            require(self.container == "product-button-list_productDetail" and tag == "button"
                    and len(a) == len(attrs) and a["type"] == "button" and "shopline-element-add-to-cart" in a["class"].split()
                    and set(a) == {"data-ssr-plugin-pdp-button-addtocart", "type", "class"})
            self.adds += 1

    def handle_endtag(self, tag):
        if tag == "script":
            self.script = False
        if tag == "div" and self.container:
            if self.depth:
                self.depth -= 1
            else:
                self.container = None

    def handle_data(self, text):
        if not self.script:
            return
        if text.startswith(PREFIX + CURRENCY):
            self.currencies.append(json.loads(text.removeprefix(PREFIX + CURRENCY).removesuffix(";")))
        if text.startswith(PREFIX + PRODUCT):
            require(self.product is None)
            data = text.removeprefix(PREFIX + PRODUCT).removesuffix(";")
            # No general JS parsing. Only the optional local pickup flag can be undefined.
            data = data.replace('"pick_up_enabled":undefined,', '"pick_up_enabled":null,')
            self.product = json.loads(data, object_pairs_hook=unique_pairs)


def selection(raw, page, variant):
    from services.payment_orchestration import merchant_controls as controls, storefront_links

    target = urlsplit(page.url)
    require(controls.SHOPLINE.fullmatch(target.netloc) and controls.NUMBER.fullmatch(variant)
            and storefront_links.shared_product_path(target.path) and page.url == "https://" + target.netloc + target.path
            and page.canonical == [page.url] and page.micro.og.get("og:url") == [page.url]
            and page.micro.og.get("og:type") == ["product"] and not page.native and not page.forms
            and not page.options.asks(variant) and not page.graph.is_listing() and len(page.graph.nodes) <= 2)
    item, = page.products
    offer = item["offers"]
    require(offer["priceCurrency"] == "USD", "price_unverified")
    controls_page = _Page()
    text = raw.decode("utf-8")
    shopline_declarations.check_theme(text, preload_host=target.netloc)
    from services.payment_orchestration import shoplazza_identity
    require(shoplazza_identity.us_market_controls(text), "price_unverified")
    controls_page.feed(text)
    controls_page.close()
    require(text.count(PRODUCT) == 1 and text.count(CURRENCY) == len(controls_page.currencies)
            and controls_page.currencies and set(controls_page.currencies) == {"USD"}
            and controls_page.countries == ["US"], "price_unverified")
    require(not controls_page.container and controls_page.stepper == controls_page.count
            == controls_page.buttons == controls_page.adds == 1, "checkout_unverified")
    p = controls_page.product
    require(page.micro.og["og:title"] == [p["title"]])
    title, brand, minor, ids = product_evidence(p, item, page.url, variant, "/products/")
    for attrs in controls_page.declarations:
        shopline_declarations.check_record(attrs, p["id"], variant, html=True)
        merchant_actions.require_control_terms(attrs, variant, item["sku"], minor, len(p["variants"]))
    return "shopline", title, brand, minor, ids, f"/cart/{variant}:1"


def product_evidence(p, item, url, variant, prefix):
    """Compare the exact offer and inventory. This cannot establish a cart instruction."""
    from services.payment_orchestration import merchant_controls as controls, product_read, read_money

    target = urlsplit(url)
    offer = item["offers"]
    require(offer["priceCurrency"] == "USD", "price_unverified")
    parent, brand = p["id"], product_read.label(p["vendor"])
    require(controls.NUMBER.fullmatch(parent) and parent == item["productID"] != variant
            and p["url"] == target.path == prefix + p["handle"] and offer["url"] == url
            and p["title"] == item["name"]
            and item["brand"] == brand and brand == p["brand"]
            and not item.keys() - {"@context", "@type", "name", "image", "description", "sku", "productID",
                                   "brand", "gtin", "review", "aggregateRating", "offers"}
            and not offer.keys() - {"@type", "priceValidUntil", "url", "priceCurrency", "price", "availability"}
            and offer["@type"] == "Offer" and not p.get("seller") and p["gift_card"] is False
            and p["requires_selling_plan"] is False and p["selling_plan_groups"] == [] and p["selected_variant"] is None)
    minor = read_money.unit_price(offer)
    v = p["selected_or_first_available_variant"]
    sku = v["sku"]
    require(valid_item_id(sku) and sku == item["sku"] and sku != parent and v["id"] == variant
            and v["url"] == target.path + "?sku=" + variant and 0 < len(p["variants"]) <= 100, "variant_mismatch")
    chosen, = [other for other in p["variants"] if other["id"] == variant or other.get("sku") in (sku, variant)
               or other["id"] == sku]
    require(all(not other.get("selected") and other["id"] != parent for other in p["variants"]))
    require({k: value for k, value in v.items() if k != "store_availabilities"} ==
            {k: value for k, value in chosen.items() if k != "store_availabilities"}
            and chosen["id"] == variant and v["requires_selling_plan"] is False and v["selling_plan_allocations"] == []
            and type(v["quantity_rule"]["min"]) is type(v["quantity_rule"]["increment"]) is int
            and v["quantity_rule"] == {"increment": 1, "min": 1, "max": None} and v["quantity_price_breaks"] is None)
    merchant_actions.require_variant_count(p, len(p["variants"]))
    # Discovery, explicit selectors and worker rechecks must agree on the sole row.
    if len(p["variants"]) == 1:
        require_sole_options(p, chosen)
    for record in (p, v, chosen):
        shopline_declarations.check_record(record, parent, variant)
    verify_us_variant_evidence(brand, p, v, chosen)
    require(offer["availability"] == "https://schema.org/InStock" and p["available"] is v["available"] is True
            and v["inventory_policy"] == "deny" and "inventory_quantity" in v, "out_of_stock")
    require(all(type(x) is int and x == minor for x in (p["price_min"], p["price_max"], p["price"], v["price"]))
            and all(not n.keys() & {"validThrough", "priceValidUntil", "priceSpecification",
                                      "login_required", "subscription", "selling_plan", "acceptedPaymentMethod"} for n in (v, p)), "price_unverified")
    options = v["options"]
    require(isinstance(options, list) and 1 <= len(options) <= 5 and v["title"] == "/".join(options)
            and all(v["option" + str(i)] == product_read.label(val) for i, val in enumerate(options, 1)))
    title = product_read.label(p["title"] + " — " + v["title"])
    return title, brand, minor, (parent, sku)


def require_sole_options(product, only):
    """A single variant row is insufficient if the product still offers another value."""
    from services.payment_orchestration import storefront_option_terms

    storefront_option_terms.require_single_unit(product)
    storefront_option_terms.require_single_unit(only)
    values = only["options"]
    names = None
    for key in ("options", "options_with_values", "options_by_name"):
        if key not in product:
            continue
        groups = product[key]
        if key == "options_by_name":
            require(isinstance(groups, dict) and all(g["name"] == k for k, g in groups.items()))
            groups = [groups[name] for name in names] if names else list(groups.values())
        require(isinstance(groups, list) and len(groups) == len(values) == len(product[key]))
        current = []
        for group, value in zip(groups, values):
            if isinstance(group, str):
                require(key == "options")
                current.append(group)
            else:
                require(group["values"] == [value] and group.get("selected_value") in (None, value))
                current.append(group["name"])
        require(all(isinstance(n, str) and n.strip() for n in current)
                and len(set(current)) == len(current) and names in (None, current))
        names = current
    first = product.get("first_available_variant")
    if first is not None:
        require(first == only)
    if "sku" in product:
        sku = product["sku"]
        if isinstance(sku, dict):
            storefront_option_terms.sole_sku(product, only, sku)
        else:
            require(sku == only["sku"])

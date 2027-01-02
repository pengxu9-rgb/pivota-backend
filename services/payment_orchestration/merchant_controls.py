"""Narrow, read-only proofs for selected merchant controls. No form submission or script execution."""
from dataclasses import dataclass
from html.parser import HTMLParser
import json
import os
import re
from urllib.parse import urlsplit

from services.payment_orchestration import cart_forms, merchant_actions, shoplazza_identity, shopline_declarations
from services.payment_orchestration.storefront_contract import VerificationError, unique_pairs, valid_item_id

HOSTS = "AGENPAZ_MERCHANT_CONTROL_HOSTS"
SHOPLINE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.myshopline\.com")
SHOPLAZZA_ID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
NUMBER = re.compile(r"[1-9][0-9]{20,31}")
ADD = "/api/carts/ajax-cart/addSingle.js"


DOMAINS = "AGENPAZ_SHOPLINE_DOMAIN_PINS"


def domain_pin(host):
    # An exact custom domain and its independently reviewed SHOPLINE store ID and handle.
    try:
        pin = json.loads(os.environ[DOMAINS], object_pairs_hook=unique_pairs)[host]
        if (not host.endswith(".myshopline.com") and host != "myshopline.com"
                and set(pin) == {"id", "handle"} and re.fullmatch("[1-9][0-9]{12}", pin["id"])
                and SHOPLINE.fullmatch(pin["handle"] + ".myshopline.com")):
            return pin["id"] + ":" + pin["handle"]
    except (ValueError, KeyError, TypeError, RecursionError):
        pass
    return None


def allowed(host):
    # No wildcards, www folding, default tenants or inheritance from another platform.
    return bool(host) and host in {s.strip() for s in os.getenv(HOSTS, "").split(",")}


def check(ok, reason="product_ambiguous"):
    if not ok:
        raise VerificationError(reason)


class _Shopline(HTMLParser):
    """A single main form, plus optional matching, inert installment and quick-view copies."""
    def __init__(self, path, variant):
        super().__init__()
        self.path, self.variant = path, variant
        self.parent = self.section = self.form = None
        self.inside = False
        self.forms = set()
        self.quantities = {}
        self.prices = {}
        self.inert = 0
        self.form_open = False
        self.report = self.store = None
        self.script = False
        self.country = False
        self.markets = []
        self.declarations = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        check(not (tag == "input" and a.get("type", "").lower() == "password")
              and not (tag == "fieldset" and "disabled" in a) and "itemprop" not in a)
        if tag in ("template", "noscript"):
            self.inert += 1
        if tag == "script":
            self.script = not attrs and not self.inert
        raw_names = [(v or "").strip() for k, v in attrs if (k or "").lower() == "name"]
        if tag == "select":
            if "country_code" in raw_names:
                check(len(a) == len(attrs) and len(raw_names) == 1 and not self.inert)
            self.country = "country_code" in raw_names
        if ((tag == "option" and self.country and "selected" in a)
                or (tag == "input" and "country_code" in raw_names
                    and (a.get("type") != "radio" or "checked" in a))):
            check(len(a) == len(attrs) and not self.inert)
            self.markets.append(a["value"])
        if tag == "meta":
            check((a.get("http-equiv") or "").lower() != "refresh"
                  and not (a.get("property") or "").startswith("product:sale_price:"))
        if self.inside and tag in ("input", "button", "select", "textarea"):
            auxiliary = (tag == "button" and a.get("name") != "add"
                         or tag == "input" and a.get("type") == "hidden" and "name" not in a)
            check(not self.inert and (self.form or "form" in a or auxiliary))
        if tag == "input" and a.get("name") in ("id", "productSeq", "quantity", "variant_id"):
            check(self.form or "form" in a)
        if tag == "meta" and a.get("property") in ("og:price:amount", "og:price:currency"):
            key = a["property"]
            check(key not in self.prices)
            self.prices[key] = a["content"]
        check(tag != "base" and not a.keys() & {"formaction", "formmethod", "formtarget"})
        if tag == "theme-product-detail":
            check(not self.inert and not self.parent and len(attrs) == len(a)
                  and a["data-section-type"] == "main-product" and a["data-url"] == self.path
                  and a["data-handle"] == self.path.removeprefix("/products/")
                  and NUMBER.fullmatch(a["data-id"]) and a["data-id"] != self.variant
                  and re.fullmatch(r"template--[a-zA-Z0-9_-]{1,120}", a["data-section-id"]))
            self.parent, self.section, self.inside = a["data-id"], a["data-section-id"], True
        if self.inside or self.form or "form" in a or (tag == "form" and a.get("action") == ADD):
            check(len(a) == len(attrs) and cart_forms.data_permits_one_unit(a), "checkout_unverified")
            self.declarations.append(a)
        if "form" in a:
            check(tag == "input" and len(attrs) == len(a) and a["form"] not in self.quantities
                  and a.get("type") == "number" and a.get("name") == "quantity" and a.get("value") == "1"
                  and a.get("min") == "1" and a.get("step", "1") == "1" and "disabled" not in a
                  and not self.inert and not self.form_open)
            # Require a decimal upper bound with an integer part of at least one.
            # Avoid rounding a value just below one up to the requested quantity.
            if "max" in a:
                check(re.fullmatch(r"0*[1-9][0-9]*(?:\.[0-9]+)?", a["max"] or ""), "checkout_unverified")
            self.quantities[a["form"]] = self.inside
        if tag == "form":
            check(not self.form_open and len(attrs) == len(a))
            self.form_open = True
            action = a.get("action", "")
            if action != ADD:
                check(not self.inside and action in ("/search", "/api/user/front/form/subscribe"))
                return
            check(self.parent and not self.inert and a["method"].lower() == "post"
                  and "shopline-product-form" in a["class"].split()
                  and not a.keys() & {"target", "onsubmit", "enctype"})
            section = self.section if self.inside else "sections--overlay-group__quick-view"
            self.form = a["id"]
            self.add = self.form == "product-form-" + section
            check(self.form not in self.forms and (
                (self.add and a.get("data-type") == "add-to-cart-form")
                or (not self.add and self.form == "product-form-installment-" + section and "data-type" not in a)))
            self.forms.add(self.form)
            self.fields, self.buttons, self.stock = {}, 0, []
        if self.form:
            check(not self.inert and tag not in ("select", "textarea", "script", "iframe", "object")
                  and not any(k.startswith("on") for k in a) and "disabled" not in a and len(a) == len(attrs))
            if "data-availibility" in a:
                self.stock.append(a["data-availibility"])
            if tag == "input":
                check(a["type"] == "hidden" and a["name"] not in self.fields)
                self.fields[a["name"]] = a["value"]
            if tag == "button":
                check(a["type"] == "submit" and a["name"] == "add" and not a.get("value"))
                self.buttons += 1

    def handle_endtag(self, tag):
        if tag == "script":
            self.script = False
        if tag == "select":
            self.country = False
        if tag in ("template", "noscript"):
            self.inert -= 1
        if tag == "form":
            check(self.form_open)
            self.form_open = False
        if tag == "form" and self.form:
            check(self.fields == {"returnTo": "/cart", "productSeq": self.parent, "id": self.variant},
                  "variant_mismatch")
            check(self.buttons == int(self.add) and self.stock == (["true"] if self.add else []),
                  "checkout_unverified")
            self.form = None
        if tag == "theme-product-detail":
            check(self.inside and not self.form)
            self.inside = False

    def handle_data(self, text):
        prefix = "window.Shopline = "
        if self.script and text.lstrip().startswith(prefix + "{"):
            check(self.store is None)
            literal = text.lstrip().removeprefix(prefix)
            self.store, end = json.JSONDecoder(object_pairs_hook=unique_pairs).raw_decode(literal)
            check(literal[end:].startswith(";") and (not literal[end + 1:].strip()
                  or literal[end + 1:].lstrip().startswith("window.__ENV__ = ")))
        # A storefront analytics block is never affirmative evidence. A conflicting
        # selected variant, nonempty choices or different amount veto the proof.
        if "selected_or_first_available_variant:" in text:
            check(self.report is None and text.count("selected_or_first_available_variant:") == 1)
            match = re.search(r"selected_or_first_available_variant:\s*\{\s*id:\s*'([0-9]+)',"
                              r"\s*sku:\s*'',\s*price:\s*([0-9]{1,10}),\s*options:\s*\[\s*\]", text)
            check(match and match[1] == self.variant, "variant_mismatch")
            self.report = int(match[2])

    def close(self):
        super().close()
        check(self.section and not self.inside and not self.form_open and not self.inert)
        main = "product-form-" + self.section
        check(main in self.forms and self.quantities.get(main) is True
              and set(self.quantities) == {f for f in self.forms if not f.startswith("product-form-installment-")},
              "checkout_unverified")


def shopline(raw, page, variant):
    from services.payment_orchestration import read_money, storefront_links as links

    url = page.url
    target = urlsplit(url)
    pin = domain_pin(target.netloc)
    check((pin or SHOPLINE.fullmatch(target.netloc)) and links.shared_product_path(target.path)
          and url == "https://" + target.netloc + target.path and NUMBER.fullmatch(variant)
          and page.canonical == [url] and not page.native and not page.forms and not page.graph.is_listing()
          and not page.options.asks(None) and len(page.graph.nodes) == 1)
    product, = page.products
    offer = product["offers"]
    og = page.micro.og
    check("@context" in product and product.get("url") == url and og.get("og:url") == [url]
          and og.get("og:type") == ["product"] and og.get("og:title") == [product["name"]]
          and offer.get("url") == url + "?sku=" + variant, "product_url_mismatch")
    check(not product.keys() - {"@context", "@type", "name", "url", "brand", "description", "image", "offers"}
          and not offer.keys() - {"@type", "url", "price", "priceCurrency", "availability", "priceValidUntil"}
          and og.get("product:retailer_item_id", [variant]) == [variant])
    brand = links.corroborate_brand(og, product["brand"])
    check(brand and product["name"] and not og.keys() & {"product:price:amount", "product:price:currency",
                                                         "og:availability", "product:availability"})
    check(offer["availability"] == "https://schema.org/InStock", "out_of_stock")
    minor = read_money.unit_price(offer)
    controls = _Shopline(target.path, variant)
    text = raw.decode("utf-8")
    controls.feed(text)
    controls.close()
    state = controls.store
    check(state and state["customerCountry"] == "US" and state["currency"] == "USD"
          and shoplazza_identity.us_market_controls(text)
          and all(country == "US" for country in controls.markets), "price_unverified")
    shopline_declarations.check_record(state, controls.parent, variant, store=state["storeId"])
    merchant_actions.require_variant_count(state, 1)
    for attrs in controls.declarations:
        merchant_actions.require_control_terms(attrs, variant, None, minor, 1)
        shopline_declarations.check_record(attrs, controls.parent, variant, store=state["storeId"], html=True)
    uri = state["uri"]
    shopline_declarations.check_theme(text)
    check(state["customer"] is None and state.get("isLogin", False) is False and state["designMode"] is False
          and uri["alias"] == "ProductsDetail" and uri["domain"] == target.netloc
          and uri["path"] == target.path and uri["root_url"] == "/"
          and uri["params"] == {"uniqueKey": target.path.removeprefix("/products/")}
          and re.fullmatch("[1-9][0-9]{12}", state["storeId"])
          and SHOPLINE.fullmatch(state["handle"] + ".myshopline.com"), "product_url_mismatch")
    if pin:
        check(pin == state["storeId"] + ":" + state["handle"], "product_url_mismatch")
    else:
        check(target.netloc == state["handle"] + ".myshopline.com", "product_url_mismatch")
    check(controls.report in (None, minor), "price_unverified")
    check(minor == links._unit_price({"price": controls.prices["og:price:amount"],
                                      "priceCurrency": controls.prices["og:price:currency"]}), "price_unverified")
    # The permalink takes the offer's numeric variant. The distinct parent participates in binding and exclusions.
    if pin:
        # The internal binding includes the reviewed store identity. Never use page text as a cart URL.
        return "shoplinedomain", product["name"], brand, minor, controls.parent, pin
    return "shopline", product["name"], brand, minor, controls.parent, f"/cart/{variant}:1"


class _ExactForm(cart_forms._Forms):
    """For this extension require one enabled submit and the actual hidden item field."""
    submits = 0
    hidden_id = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        check(tag not in ("template", "noscript") and not (tag == "fieldset" and "disabled" in a)
              and not a.keys() & {"formtarget", "formenctype", "action-xhr"}
              and not (tag == "input" and a.get("type", "").lower() == "password"), "checkout_unverified")
        if tag == "form":
            check(a.get("action") in ("/cart/add", self.origin + "/cart/add") and not self.plans,
                  "checkout_unverified")
        if tag == "meta":
            key = a.get("property") or ""
            check((a.get("http-equiv") or "").lower() != "refresh"
                  and not key.startswith(("og:price:", "product:sale_price:")))
        super().handle_starttag(tag, attrs)
        if self.current and tag in ("input", "button"):
            if (a.get("type") or ("submit" if tag == "button" else "text")).lower() == "submit":
                self.submits += 1
            if tag == "input" and a.get("type") == "hidden" and a.get("name") in ("variant_id", "product_id"):
                self.hidden_id = a["name"]


def selected_item(raw, page, variant):
    """Share exact item and offer checks with the offline tenant comparison."""
    from services.payment_orchestration import product_read, storefront_links as links

    url = page.url
    target = urlsplit(url)
    check(not page.native and not page.forms and not page.graph.is_listing() and not page.options.asks(variant)
          and page.micro.og.get("og:url") == [url] and url == "https://" + target.netloc + target.path)
    reader = product_read.Page(url, variant)
    text = raw.decode("utf-8")
    if not reader.extended.uuid:  # UUID product evidence checks these during the same HTML pass.
        check(shoplazza_identity.us_market_controls(text), "price_unverified")
    reader.feed(text)
    reader.close()
    facts = reader.extract().validate(variant)
    check(facts.available, "out_of_stock")
    check(facts.item == variant and not facts.aliases and not facts.additional_ids and not facts.listed)
    name = facts.title
    if reader.extended.uuid:
        # Shoplazza. A UUID in a radio group or a JS button alone is never a checkout plan.
        product, selected = reader.extended.data[0]
        check(selected and links.shared_product_path(target.path) and page.canonical == [url]
              and not page.graph.nodes and len(reader.extended.data) == 1 and product["published"] is True
              and product.get("redirect", False) is False and not product.get("redirect_url")
              and not product.get("mixed_wholesale") and not reader.corroboration and not reader.micro)
        for node in (product, selected):
            check(not node.keys() & {"priceValidUntil", "validThrough", "acceptedPaymentMethod",
                                     "selling_plan", "subscription", "login_required", "priceSpecification"})
        title = product_read.label(selected["title"])
        name = product_read.label(f"{name} — {title}")
        sku = selected.get("sku", variant)
        check(valid_item_id(sku) and sku != facts.product_id
              and all(v["id"] == variant or (v["id"] != sku and v.get("sku") not in (sku, variant))
                      for v in product["variants"]))
        ids = (facts.product_id, sku)
    else:
        # Independent numeric item pages sometimes spell the offer URL in capitals.
        product, = page.products
        offer = product["offers"]
        check(target.path == "/product/" + variant and links.native_id(variant)
              and not page.canonical and "@context" in product and facts.product_id == variant
              and not product.keys() - {"@context", "@type", "name", "sku", "brand", "description", "image", "offers"}
              and not offer.keys() - {"@type", "URL", "price", "priceCurrency", "availability", "priceValidUntil"}
              and offer["URL"] == url and page.micro.og.get("og:type", ["product"]) == ["product"]
              and page.micro.og.get("product:retailer_item_id", [variant]) == [variant], "product_url_mismatch")
        ids = variant
    return reader, facts, name, ids


def selected_form(raw, page, variant, *, discover_store=False):
    """Require an independently executable, one-line native form."""
    from services.payment_orchestration import storefront_links as links

    target = urlsplit(page.url)
    reader, facts, name, ids = selected_item(raw, page, variant)
    if reader.extended.uuid:
        product, selected = reader.extended.data[0]
    if discover_store:
        check(reader.extended.uuid and b"<spz-product-form" in raw and product["vendor"] == ""
              and len(product["variants"]) == 1
              and all(isinstance(o["values"], list) and len(o["values"]) == 1 for o in product["options"]))
    if reader.extended.uuid and b"<spz-product-form" in raw:
        action = merchant_actions.shoplazza(raw, product, selected, store=shoplazza_identity.store_pin(target.netloc))
    elif not reader.extended.uuid and b"short_order_form" in raw:
        action = merchant_actions.multipart(raw, target.netloc, variant, facts.minor)
    else:
        action = None
    if action:
        if reader.extended.uuid and product["vendor"] == "":
            if facts.brands:
                raise merchant_actions.MissingVendor()
            seller, digest = shoplazza_identity.pinned(raw, target.netloc, product, selected)
            action = action.bind_store(digest, blank_vendor=True)
            return "formpost", name, seller, facts.minor, ids, action
        check(len(facts.brands) == 1 and (not reader.extended.uuid or product["vendor"] == facts.brands[0]))
        if reader.extended.uuid:
            digest = shoplazza_identity.branded_store_digest(raw, target.netloc, product, selected)
            if digest:
                action = action.bind_store(digest, blank_vendor=False)
        return "formpost", name, facts.brands[0], facts.minor, ids, action
    if reader.extended.uuid:
        check(facts.brands == (product["vendor"],) and bool(product["vendor"]), "checkout_unverified")
    plan = links._cart_plan(raw, target.netloc, variant)
    controls = _ExactForm(target.netloc)
    controls.feed(raw.decode("utf-8"))
    controls.close()
    check(controls.submits == 1 and controls.hidden_id == ("variant_id" if reader.extended.uuid else "product_id"),
          "checkout_unverified")
    check(plan.method == "POST" and set(plan.fields) <= {"variant_id" if reader.extended.uuid else "product_id",
                                                        "quantity"} and len(facts.brands) == 1, "checkout_unverified")
    return "formpost", name, facts.brands[0], facts.minor, ids, plan.binding


def shopline_hint(raw, page, offer):
    """Only a sole SKU, never the first of several. The exact parser must still prove US/USD and the form."""
    from services.payment_orchestration import shopline_preload

    check(not page.options.several)
    if b"<theme-product-detail" in raw:
        check(shopline_preload.PRODUCT.encode() not in raw)
        prefix = page.url + "?sku="
        check(offer["url"].startswith(prefix))
        variant = offer["url"][len(prefix):]
    else:
        state = shopline_preload._Page()
        state.feed(raw.decode("utf-8"))
        state.close()
        only, = state.product["variants"]
        variant = only["id"]
        shopline_preload.require_sole_options(state.product, only)
    check(NUMBER.fullmatch(variant) and candidate(raw, page.url, variant) in (shopline, shopline_preload.selection))
    shopline_declarations.check_links(page.url, page.option_links, variant)
    path = urlsplit(page.url).path
    check(set(re.findall(re.escape(path) + r"[?]sku=([0-9]+)", raw.decode("utf-8"))) == {variant})
    return variant


@dataclass(frozen=True)
class StoreChoices:
    seller: str
    title: str
    ids: tuple
    variants: tuple


def shoplazza_choices(raw, page, variant):
    """A complete, uniformly priced picker on a pinned store. The form selection is never a buyer choice."""
    from services.payment_orchestration import product_read, read_microdata, storefront_links

    host = urlsplit(page.url).netloc
    reader, facts, _, _ = selected_item(raw, page, variant)
    (product, selected), = reader.extended.data
    variants = product["variants"]
    check(not facts.brands and product["vendor"] == "" and 2 <= len(variants) <= 50)
    seller, _ = shoplazza_identity.pinned(raw, host, product, selected)
    merchant_actions.shoplazza(raw, product, selected, store=shoplazza_identity.store_pin(host))
    # The only open choices must be the radio groups validated against the complete variant matrix.
    groups = product["options"]
    check(page.options.open == "list" and page.options.values == {
        ("product-info-body", "product-info-variant-" + g["name"]): set(g["values"]) for g in groups})
    count = 1
    for group in groups:
        check(not group.keys() - {"id", "name", "values", "position"} and type(group["position"]) is int)
        count *= len(group["values"])
    # Some themes set price_varies even on one-SKU pages. Never infer a price
    # from this flag. Require both endpoints and each explicit one-unit tier.
    check(count == len(variants) and product["has_only_default_variant"] is False
          and all(storefront_links._unit_price({"price": product[k], "priceCurrency": "USD"}) == facts.minor
                  for k in ("price_min", "price_max")))
    title = product_read.label(product["title"])
    ids = [product["id"]]
    choices = []
    for position, item in enumerate(variants, 1):
        read_microdata.verify_one_unit(product, item)
        check(type(item["position"]) is int and item["position"] == position
              and valid_item_id(item["sku"]) and item["inventory_quantity"] > 0 and "wholesale_price" in item
              and not item.get("flashsale_info", {}).get("discount_id"))
        # Unrecognized sibling terms may change ownership, price, availability or quantity.
        check(not item.keys() - {"id", "product_id", "title", "weight_unit", "inventory_quantity", "sku",
                                 "barcode", "position", "option1", "option2", "option3", "note", "image",
                                 "wholesale_price", "weight", "compare_at_price", "price", "retail_price",
                                 "available", "url", "available_quantity", "options", "off_ratio",
                                 "flashsale_info", "sales"})
        # retail_price and compare_at_price can be crossed-out amounts. A quoted
        # flash offer, even with an empty promotion ID, cannot change the unit price.
        flash = item.get("flashsale_info", {})
        check(flash.get("variant_id", item["id"]) == item["id"]
              and flash.get("product_id") in (None, "", product["id"])
              and all(read_microdata._price(flash[k]) == facts.minor
                      for k in ("price", "discount_price") if k in flash))
        ids.extend((item["id"], item["sku"]))
        options = []
        for option in item["options"]:
            check(set(option) == {"name", "value"} and all(product_read.label(v) == v for v in option.values()))
            options.append({"name": option["name"], "value": option["value"]})
        check(product_read.label(item["title"]) == item["title"] and len(title + " — " + item["title"]) <= 255)
        choices.append(dict(variant_id=item["id"], variant_title=item["title"], options=options,
                            currency="USD", unit_price_minor=facts.minor, available=True))
    check(len(set(ids)) == len(ids) and len({v["variant_title"] for v in choices}) == len(choices))
    # A barcode never selects an option. Refuse a collision with a different row's
    # usable SKU or UUID rather than publishing two meanings for the same code.
    for item in variants:
        barcode = item.get("barcode")
        check(not barcode or barcode not in ids or barcode in (item["sku"], item["id"]))
    return StoreChoices(seller, title, tuple(ids), tuple(choices))


def candidate(raw, url, variant):
    if not valid_item_id(variant):
        return None
    target = urlsplit(url)
    if NUMBER.fullmatch(variant) and (SHOPLINE.fullmatch(target.netloc) or domain_pin(target.netloc)):
        if b"<theme-product-detail" in raw:
            return shopline
        if b"__PRELOAD_STATE__.product=" in raw:
            from services.payment_orchestration.shopline_preload import selection
            return selection
    if (target.path.startswith("/products/") and b"product-json" in raw
            and SHOPLAZZA_ID.fullmatch(variant)):
        return selected_form
    if target.path == "/product/" + variant and b'"URL"' in raw:
        return selected_form
    return None

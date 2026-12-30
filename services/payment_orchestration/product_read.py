"""Product information only. No purchase selections, checkout evidence or buyer data."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import html
from html.parser import HTMLParser
import json
import os
import re
import time
from urllib.parse import quote, unquote, urlsplit

import httpx

from services import pinned_fetch
from services.payment_orchestration import agenpaz_eligibility as policy, shopify_link_evidence as live
from services.payment_orchestration import browser_cart, promotion_preview, store_fetch_budget, storefront_links as links
from services.payment_orchestration import woo_options
from services.payment_orchestration import product_page_observation as pages
from services.payment_orchestration import (
    read_choice_hints, read_choices, read_form_options, read_microdata, read_money, read_own_id, read_product_graph,
)
from services.payment_orchestration.opencart_observation import Panel
from services.payment_orchestration.storefront_contract import (
    VerificationError, lacks, native_id, valid_item_id, unique_pairs, unverified,
)
from services.payment_orchestration.storefront_metadata import Products, corroborate_brand, exact_sku
from services.reap_agentic_purchase import PurchaseRefused
from services.seller_identity import resolve_seed_seller_identity

FLAG = "AGENPAZ_PRODUCT_READ_ENABLED"
_PARSE_ERRORS = (ValueError, KeyError, TypeError, AttributeError, IndexError, OverflowError, RecursionError)


def require(ok):
    if not ok:
        raise ValueError("unverified product")


def label(value):
    require(isinstance(value, str) and 0 < len(value.strip()) <= 255 and value.strip().isprintable())
    require(not re.search(r"[<>]|://", value))
    return value.strip()


def stock(value):
    require(isinstance(value, str))
    value = re.sub(r"^https?://schema[.]org/", "", value).replace(" ", "").lower()
    require(value in ("instock", "outofstock", "soldout"))
    return value == "instock"


@dataclass(frozen=True)
class Facts:
    title: str
    item: str
    minor: int
    available: bool
    brands: tuple = ()
    product_id: str | None = None
    cached_at: int | None = None
    catalog_host: str | None = None
    # Page-local alternate routes must pass the same exclusion check as the request.
    aliases: tuple[str, ...] = ()
    additional_ids: tuple[str, ...] = ()
    # The SKU the caller sent, when the store sells the same item under the ID in `item`.
    requested: str | None = None
    # The SKU the page itself lists that item under, when `item` is the form's ID. It names the same item for the
    # page's own offers and for the seller check.
    listed: str | None = None

    def validate(self, wanted):
        label(self.title)
        require(valid_item_id(self.item))
        if wanted not in (None, self.requested or self.item):
            raise VerificationError("variant_mismatch")
        require(type(self.minor) is int and 0 < self.minor <= 9999999999 and type(self.available) is bool)
        if self.product_id is not None:
            require(isinstance(self.product_id, str) and 0 < len(self.product_id) <= 160 and self.product_id.isprintable())
        for brand in self.brands:
            label(brand)
        require(all(valid_item_id(pid) for pid in self.additional_ids))
        return self


def only(values):
    value, = values
    return value


class Page(HTMLParser):
    """Read explicit product data. Ignore cart controls, scripts and recommendation text."""
    def __init__(self, url, wanted):
        super().__init__()
        self.url = url
        self.path = urlsplit(url).path
        self.wanted = wanted
        self.graph = Products(url)
        self.extended = read_microdata.Evidence(self)
        self.parent_id = None
        self.additional_ids = ()
        self.product_details = []
        self.product_numbers = []
        self.canonical = []
        self.meta = {}
        self.micro = {}
        self.corroboration = {}
        self.ids = set()
        self.options = read_form_options.Controls()
        self.hints = read_choice_hints.Hints(self.path) if wanted is None else None
        self.form_id = None
        self.form = False
        self.products = self.offers = 0
        self.stack = []
        self.ld = False
        self.contexts = []
        self.articles = []
        self.big_cartel = False
        self.stock_blocks = []
        self.form_skus = []

    def handle_starttag(self, tag, attrs):
        self.extended.start(tag, attrs)
        self.options.start(tag, attrs)
        if self.hints:
            self.hints.start(attrs, tag)
        a = dict(attrs)
        if tag in ("link", "meta", "script") or "itemprop" in a:
            if len(a) != len(attrs):
                # External, non-data SDKs can repeat a boolean crossorigin attribute.
                require(tag == "script" and (a.get("src") or "").startswith("https://")
                        and set(a) == {"src", "crossorigin"}
                        and sum(k == "src" for k, _ in attrs) == 1
                        and all(v in (None, "", "anonymous") for k, v in attrs if k == "crossorigin"))
        if tag == "script":
            self.ld = (a.get("type") or "").lower().split(";")[0].strip() == "application/ld+json"
        if tag == "div" and a.get("id") == "product-details" and "data-product" in a:
            require(len(a) == len(attrs))
            self.product_details.append(a["data-product"])
        if tag == "input" and a.get("name") == "id_product":
            require(len(a) == len(attrs))
            self.product_numbers.append(a.get("value"))
        if tag == "link" and "canonical" in (a.get("rel") or "").lower().split():
            self.canonical.append(a["href"])
        if tag == "article" and a.get("data-item-id"):
            self.articles.append(a["data-item-id"])
        if "product-detail" in (a.get("class") or "").split() and "data-context" in a:
            self.contexts.append(a["data-context"])
        if tag == "meta":
            if a.get("name") == "generator" and a.get("content") == "Big Cartel":
                self.big_cartel = True
            key = a.get("property") or ""
            if key.startswith(("product:", "og:")):
                self.meta.setdefault(key, []).append(a.get("content"))
        if tag == "form":
            if a.get("id") == "product_addtocart_form":
                self.form_skus.append(a.get("data-product-sku"))
            self.form = ("data-cart-item-add" in a and "data-cart-item-add-from-card" not in a
                         and a.get("method", "").lower() == "post"
                         and a.get("action") in ("/cart.php", "https://" + urlsplit(self.url).netloc + "/cart.php"))
        if self.form and tag == "input" and a.get("name") == "product_id" and a.get("type") == "hidden":
            self.ids.add(a.get("value"))
        kind = None
        if "itemscope" in a:
            kind = a.get("itemtype", "").removeprefix("https://").removeprefix("http://")
            if kind == "schema.org/Product":
                self.products += 1
            if kind == "schema.org/Offer" and a.get("itemprop") == "offers":
                self.offers += 1
        prop = a.get("itemprop")
        in_product = any(t[2] == "schema.org/Product" for t in self.stack)
        in_offer = any(t[2] == "schema.org/Offer" for t in self.stack)
        if in_product and tag == "meta" and (prop == "brand" or
                (in_offer and prop in ("availability", "price", "priceCurrency"))):
            self.micro.setdefault(prop, set()).add(a["content"])
        # These attributes can veto a conflicting JSON-LD observation. They
        # must never provide a missing field to the standalone microdata path.
        if in_product:
            if tag == "meta" and prop == "sku":
                self.corroboration.setdefault(prop, set()).add(a.get("content"))
            if in_offer and tag == "link" and prop == "availability":
                self.corroboration.setdefault(prop, set()).add(a.get("href"))
            if in_offer and tag in ("span", "div") and prop in ("price", "priceCurrency"):
                self.corroboration.setdefault(prop, set()).add(a.get("content"))
        if tag not in ("img", "input", "link", "meta", "br", "hr", "wbr", "source", "area", "base", "col",
                       "embed", "track", "param"):
            require(len(self.stack) < 192)
            classes = frozenset((a.get("class") or "").split())
            if "product-info-stock-sku" in classes:
                self.stock_blocks.append({"sku": [], "stock": []})
            field = prop if in_product and (prop == "sku" or (tag == "h1" and prop == "name")) else None
            self.stack.append((tag, field, kind, classes))

    def handle_endtag(self, tag):
        self.extended.end(tag)
        self.options.end(tag)
        if self.hints:
            self.hints.end(tag)
        if tag == "form":
            self.form = False
        if tag == "script":
            self.ld = False
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                # A stray formatting closer cannot terminate a containing price
                # block or its Offer scope in legacy product-code tables.
                if (self.extended.code and tag in ("b", "i", "font")
                        and any(s[0] in ("div", "table", "form") for s in self.stack[i + 1:])):
                    return
                del self.stack[i:]
                break

    def handle_data(self, text):
        self.extended.text(text)
        if self.stack and self.stack[-1][0] == "script":
            self.options.script(text)
            if self.hints and not self.ld:
                self.hints.script(text)
        else:
            self.options.text(text)
            if self.hints:
                self.hints.text(text)
        if self.ld:
            self.graph.add(text)
        elif self.stack and self.stack[-1][1] and text.strip():
            self.micro.setdefault(self.stack[-1][1], set()).add(text.strip())

        if self.stock_blocks and len(self.stack) >= 3 and text.strip():
            scope, parent, leaf = (t[3] for t in self.stack[-3:])
            if "product-info-stock-sku" in scope:
                if parent == {"product", "attribute", "sku"} and "value" in leaf:
                    self.stock_blocks[-1]["sku"].append(text.strip())
                if "stock" in parent:
                    self.stock_blocks[-1]["stock"].append((parent, text.strip().lower()))

    def _magento_availability(self, item, sku):
        # Only the product's own stock block, independently bound to its SKU.
        # A carousel's stock badge and a buy button cannot establish availability.
        block = only(self.stock_blocks)
        require(self.meta.get("og:type") == ["product"] and item.get("url") == item["offers"].get("url") == self.url
                and sku == only(block["sku"]) == only(self.form_skus))
        classes, text = only(block["stock"])
        if classes == {"stock", "available"} and text == "in stock":
            return True
        require(classes == {"stock", "unavailable"} and text == "out of stock")
        return False

    def _microdata(self):
        extra = self.extended.item(self)
        if extra is not None:
            return extra
        require(self.products == self.offers == 1 and self.canonical and self.meta.get("og:url") == [self.url])
        m = {k: only(v) for k, v in self.micro.items()}
        require("sku" in m)
        sku = m["sku"]
        if self.ids:
            sku = only(self.ids)
            require(native_id(sku) and self.meta["og:title"][0].strip() == m["name"])
            require(self.meta["product:price:currency"] == ["USD"])
            require(links._unit_price({"priceCurrency": "USD", "price": only(self.meta["product:price:amount"])})
                    == links._unit_price(m))
        require(valid_item_id(m.pop("sku")))
        return {"name": m["name"], "sku": sku, "brand": m.get("brand"), "offers": m}

    def _group(self, group):
        require(self.canonical and self.wanted and 0 < len(group) <= 100)
        ids = set()
        selected = None
        for child in group:
            sku, offer = child["sku"], child["offers"]
            require(child["@type"] == "Product" and child["productID"] == sku == offer["sku"]
                    and valid_item_id(sku) and sku not in ids and offer["url"] == self.url
                    and offer["@type"] in ("Offer", "https://schema.org/Offer", "http://schema.org/Offer")
                    and self.meta.get("product:retailer_item_id") == [child["inProductGroupWithID"]]
                    and self.meta.get("product:brand") == [child["brand"]["name"]])
            ids.add(sku)
            if sku == self.wanted:
                selected = dict(child, name=offer.get("name", child["name"]), brand=child["brand"]["name"])
        require(selected)
        return selected

    def extract(self):
        require(not self.ld)
        if self.options.asks(self.wanted):
            raise VerificationError("product_ambiguous")
        aliases = self.extended.aliases(self)
        if not aliases:
            aliases = read_product_graph.prepare(self)
        groups = [node["children"] for node in self.graph.nodes if "children" in node]
        require(len(self.contexts) <= 1)
        items = self.graph.read(selected_offer=self._selected_offer if self.contexts and self.wanted else None)
        if self.graph.is_listing():
            # A recommendation ItemList may accompany the main, explicitly bound product.
            main = only(items)
            require(self.canonical and self.meta.get("og:type") in (["product.item"], ["product"])
                    and self.wanted and exact_sku(main.get("sku")) == self.wanted
                    and main.get("url") == main["offers"].get("url") == self.url
                    and not any(str(kind).rsplit("/", 1)[-1] in ("CollectionPage", "SearchResultsPage", "OfferCatalog")
                                for n in self.graph.nodes for kind in
                                (n["@type"] if isinstance(n.get("@type"), list) else [n.get("@type")])))
        if groups:
            require(not items)
            item = self._group(only(groups))
        elif items:
            item = only(items)
        else:
            item = self._microdata()
        item = self.extended.bind(self, item)
        offer = item["offers"]
        read_product_graph.check_seller(self.url, item, offer)
        require(not (item.keys() & {"hasVariant", "isVariantOf"}) and not (offer.keys() & {"offers", "lowPrice", "highPrice"}))
        for node in (item, offer):
            if node.get("url", self.url) not in (self.url, self.path, *aliases):
                require(not self.canonical and self.meta.get("og:type") == ["product"]
                        and self.url.startswith("https://www.") and node["url"] == self.url.replace("://www.", "://", 1)
                        and self.wanted == exact_sku(item.get("sku")) and self.path.endswith("/" + self.wanted))
        product_id = exact_sku(item.get("sku"))
        sku = exact_sku(offer.get("sku", product_id))
        if sku != product_id and product_id is not None:
            require(self.big_cartel and self.canonical and valid_item_id(product_id))
        listed_sku, requested, by_form, mapped = sku, None, False, False
        if self.ids and items:
            # The store sells this item by its form's product ID. Prepare and the cart take only that ID, so the
            # read answers with it too, whichever of the item's two proven IDs (or none) the caller sent.
            bound = (not self.parent_id and not aliases and not self.big_cartel and sku == product_id
                     and self.canonical and self.meta.get("og:type") == ["product"] and item.get("url") == self.url
                     and offer.get("url") == self.url and len(self.ids) == 1 and native_id(only(self.ids)))
            if self.wanted in self.ids:
                require(bound)
                sku, by_form, mapped = self.wanted, True, self.form_id == self.wanted
            elif bound and self.form_id == only(self.ids):
                sku, by_form, mapped = self.form_id, True, True
                requested = None if self.wanted is None else listed_sku
        if isinstance(sku, str) and sku.startswith("cafe24_"):
            # Cafe24 exposes a shop-qualified SKU and a numeric public product number.
            number = only(self.meta["product:productId"])
            require(native_id(number) and self.meta["product:retailer_item_id"] == [number]
                    and self.path.rstrip("/").endswith("/" + number)
                    and re.fullmatch(r"cafe24_[a-zA-Z0-9_-]+_[0-9]+_" + number, sku))
            if self.wanted != sku:
                sku = number
        amount = read_money.unit_price(offer)
        # A second structured scope can corroborate the observation, never
        # override the selected identity, stock or money.
        if items:
            require(self.products <= 1 and self.offers <= 1)
            require(not (item.keys() & {"price", "priceSpecification", "lowPrice", "highPrice"}))
            require("brand" not in offer)
            if "priceCurrency" in item:
                require(item["priceCurrency"] == "USD")
            for prop, values in self.corroboration.items():
                self.micro.setdefault(prop, set()).update(values)
            if "sku" in self.micro:
                # A theme prints either of the item's two IDs here. The one the caller sent was always enough.
                require(only(self.micro["sku"]) in ({listed_sku, self.wanted} - {None} if mapped else {sku}))
            if "priceCurrency" in self.micro:
                require(only(self.micro["priceCurrency"]) == "USD")
            if "price" in self.micro:
                require("priceCurrency" in self.micro
                        and amount == links._unit_price({"price": only(self.micro["price"]),
                                                        "priceCurrency": only(self.micro["priceCurrency"])}))
        for currency in ("product:price:currency", "product:sale_price:currency"):
            if currency in self.meta:
                require(self.meta[currency] == ["USD"])
        if not groups and not self.contexts:
            prefix = "product:sale_price:" if "product:sale_price:amount" in self.meta else "product:price:"
            if prefix + "amount" in self.meta:
                require(amount == links._unit_price({"price": only(self.meta[prefix + "amount"]),
                                                     "priceCurrency": only(self.meta[prefix + "currency"])}))
        if self.stock_blocks and ("availability" not in offer or any(b["stock"] for b in self.stock_blocks)):
            available = self._magento_availability(item, sku)
            if "availability" in offer:
                require(stock(offer["availability"]) == available)
        else:
            available = stock(offer.get("availability"))
        for key in ("product:availability", "og:availability"):
            if key in self.meta and not groups:
                require(stock(only(self.meta[key])) == available)
        if "availability" in item:
            require(stock(item["availability"]) == available)
        if items and "availability" in self.micro:
            require(stock(only(self.micro["availability"])) == available)
        brand = corroborate_brand(self.meta, item.get("brand"))
        if items and "brand" in self.micro:
            require(brand == only(self.micro["brand"]))
        return Facts(label(html.unescape(item["name"]) if items else item["name"]), sku, amount, available,
                     (brand,) if brand else (),
                     self.parent_id or product_id, aliases=aliases, additional_ids=self.additional_ids,
                     requested=requested, listed=listed_sku if by_form and listed_sku != sku else None)

    def _selected_offer(self, product, aggregate):
        # Use the same complete, exact variant checks as the checkout parser.
        reader = links._Page(self.url, self.wanted)
        reader.graph, reader.contexts = self.graph, self.contexts
        reader.articles, reader.canonical = self.articles, self.canonical
        return reader._selected_offer(product, aggregate)


def _form_id(raw, url):
    """The one product ID that prepare's own parser takes from this page's cart form, or None."""
    page = links._Page(url)
    try:
        page.feed(raw.decode("utf-8"))
        page.close()
    except _PARSE_ERRORS:
        return None
    return page.ids[0] if page.native and page.ids and len(set(page.ids)) == 1 else None


def page_facts(raw, url, wanted, currency=None):
    if wanted:
        from services.payment_orchestration import merchant_controls
        if merchant_controls.candidate(raw, url, wanted) is merchant_controls.shopline:
            page = links._Discovery(url, wanted)
            page.feed(raw.decode("utf-8"))
            page.close()
            _, title, brand, minor, parent, _ = merchant_controls.shopline(raw, page, wanted)
            return Facts(title, wanted, minor, True, (brand,), parent).validate(wanted)
    page = Page(url, wanted)
    page.feed(raw.decode("utf-8"))
    page.close()
    if page.ids and (wanted not in page.ids or "sku" in page.corroboration or "sku" in page.micro):
        page.form_id = _form_id(raw, url)
    # Never mask a failed structured offer with a price scraped from elsewhere.
    if (not page.graph.nodes and not page.products and not page.offers and not page.meta
            and not page.contexts and not page.ids and not page.articles and not page.form_skus
            and not page.ld and b"product_page-right" in raw
            and not re.search(rb"itemprop\s*=\s*[^a-z]?(?:price|sku|offers|availability|brand)|schema[.]org/(?:Product|Offer)|ld[+]json", raw, re.I)):
        if wanted is None and read_own_id.choice(page):
            raise VerificationError("product_ambiguous")  # The panel's own checks see only what is inside it.
        title, code, pid, price, available, brand = Panel().parse(raw, url, page.canonical, wanted, currency)
        minor = links._unit_price({"price": price, "priceCurrency": currency})
        return Facts(title, code, minor, available, (brand,), pid).validate(wanted)
    if wanted is None:
        listed = read_choices.from_page(page)
        if listed:
            return listed
        named = read_own_id.named(page)  # Before `extract`, which reduces the page's evidence.
        if named:
            try:
                return page.extract().validate(None)
            except _PARSE_ERRORS as exc:
                refused = exc
            try:
                return named.extract().validate(named.wanted)
            except _PARSE_ERRORS:
                raise refused from None
    return page.extract().validate(wanted)


def _woo_brands(doc, url):
    # A choice such as a size is an attribute too. Only a stated brand has to be one that we can prove.
    stated = doc.get("brands") or any(str(a.get("name")).strip().casefold() == "brand" for a in doc.get("attributes") or ())
    return tuple(links._woo_brands(doc, url)) if stated else ()


def _woo_title(name, values, picked=False):
    """The product's name, and which option this is. Without it a buyer could take the last size left for their own."""
    name = html.unescape(name).strip()
    title = " - ".join((name, " / ".join(values)))
    # Too long for one line. A buyer who picked this option knows which one it is.
    return label(name if picked and len(title) > 255 else title)


async def _woo(host, url, wanted, raw):
    """A WooCommerce item, or the options of a product that has several. Its options are read all at once."""
    doc = woo_options.named(raw) if wanted is None else json.loads(raw, object_pairs_hook=unique_pairs)

    async def more(path):
        try:
            return (await links._read(host, path, "application/json"))[0]
        except links._NoStoreApi:
            raise VerificationError("store_response_invalid") from None

    if doc.get("type") == "variable":
        if wanted is not None:
            raise VerificationError("variant_mismatch")  # The product itself. It says nothing about one option.
        parent = woo_options.parent(doc, url)
        variants = woo_options.listing(await more(woo_options.listing_path(parent)), parent, url)
        brands = _woo_brands(doc, url)
        if len(variants) > 1:
            return read_choices.Choices(label(html.unescape(parent.name)), variants, brands, parent.item)
        v = only(variants)
        return Facts(_woo_title(parent.name, [o["value"] for o in v["options"]]), v["variant_id"], v["unit_price_minor"],
                     v["available"], brands, parent.item).validate(None)
    if wanted is not None and doc.get("type") == "variation":
        pid = woo_options.parent_id(doc, wanted, url)
        product = json.loads(await more(f"{woo_options.API}/{pid}"), object_pairs_hook=unique_pairs)
        parent = woo_options.parent(product, url)
        one = woo_options.option(doc, parent, url)
        return Facts(_woo_title(parent.name, [c["value"] for c in one.choices], picked=True), one.item, one.minor, one.available,
                     _woo_brands(product, url), pid).validate(wanted)
    return woo_facts(raw, url, wanted)


def woo_facts(raw, url, wanted):
    doc = json.loads(raw, object_pairs_hook=unique_pairs)
    if isinstance(doc, list):
        doc = woo_options.named(raw)
    if wanted is None and (doc.get("type") == "variable" or doc.get("variations") or doc.get("has_options")):
        raise VerificationError("product_ambiguous")
    require(type(doc["id"]) is int and native_id(str(doc["id"]))
            and doc["permalink"].rstrip("/") == url.rstrip("/")
            and doc.get("is_password_protected", False) is False and doc.get("type") in ("simple", "variation")
            and not doc.get("variations") and not doc.get("has_options") and not doc.get("prices", {}).get("price_range"))
    item, problem = links.read_product(doc, str(doc["id"]))
    require(not problem and item and item["currency"] == "USD" and type(doc["is_in_stock"]) is bool)
    brands = _woo_brands(doc, url)
    return Facts(label(html.unescape(doc["name"])), str(doc["id"]), item["price_minor"],
                 doc["is_in_stock"] and not doc.get("is_on_backorder"), tuple(brands)).validate(wanted)


def _encoded_catalog_handle(path, wanted, market):
    """Read-only catalog identifier. Never a page, purchase selector or URL to fetch."""
    if (market != "US" or not native_id(wanted) or os.getenv("AGENPAZ_UCP_CATALOG_FIRST") != "1"
            or not re.fullmatch(r"/products/[A-Za-z0-9%-]{1,512}", path) or "%" not in path):
        return None
    handle = path.removeprefix("/products/")
    try:
        decoded = unquote(handle, errors="strict")
    except UnicodeDecodeError:
        return None
    # Canonical UTF-8 escapes of Han characters only. Check the existing action
    # and length limits on an ASCII projection, never substitute it into the URL.
    han = r"[\u3400-\u4dbf\u4e00-\u9fff]"
    if (not re.search(han, decoded) or not re.fullmatch(r"[a-zA-Z0-9\u3400-\u4dbf\u4e00-\u9fff-]+", decoded)
            or quote(decoded, safe="") != handle
            or not links.product_page("/products/" + re.sub(han, "x", decoded))):
        return None
    return decoded


async def _catalog(host, url, wanted, market, currency):
    if os.getenv("AGENPAZ_UCP_CATALOG_FIRST") != "1":
        return None
    # Same profile, transport, version and authority restrictions as the purchase probe.
    from services.payment_orchestration import ucp_catalog_first as ucp

    try:
        async with asyncio.timeout(1.8):
            path = urlsplit(url).path
            exact_handle = _encoded_catalog_handle(path, wanted, market)
            if "%" in path and not exact_handle:
                return None
            products = await ucp._products(host, url, wanted, market, for_read=True, exact_handle=exact_handle)
            observations = ucp._observations(products)
            if not observations:
                return None
            product = only(products)
            key = wanted
            if key is None:
                variant = only(product["variants"])
                require(not variant.get("options"))
                key = variant["id"].removeprefix("gid://shopify/ProductVariant/")
            if key not in observations:
                return None
            price, code, available = observations[key]
            if code != currency:
                raise unverified("price_unverified")
            pid = product["id"].removeprefix("gid://shopify/Product/")
            brand = product.get("brand")
            if isinstance(brand, dict):
                brand = brand["name"]
            catalog_host = urlsplit(product.get("url", url)).hostname
            return Facts(label(product["title"]), key, price, available,
                         (brand,) if brand else (), pid,
                         catalog_host=catalog_host if catalog_host != host else None).validate(wanted)
    except PurchaseRefused:
        raise
    except ucp.CATALOG_ERRORS:
        return None


def _shopify_check(ok, field, reason="product_metadata_invalid"):
    """Only our fixed field names go to the log. Never include store values or exception text."""
    if not ok:
        lacks("shopify." + field)
        raise VerificationError(reason)


def _shopify_label(product, field):
    try:
        return label(product.get(field))
    except ValueError:
        lacks("shopify." + field)
        raise VerificationError("product_metadata_invalid") from None


def _shopify_option_names(options):
    # Check the original names before the display reader omits unprintable option values.
    _shopify_check(isinstance(options, list), "options", "product_ambiguous")
    names = set()
    for option in options:
        name = option.get("name") if isinstance(option, dict) else None
        _shopify_check(isinstance(name, str) and 0 < len(name) <= 255 and name.isprintable()
                       and name == name.strip() and not re.search(r"[<>]|://", name),
                       "options", "product_ambiguous")
        names.add(name)
    _shopify_check(len({" ".join(name.split()).casefold() for name in names}) == len(options),
                   "options", "product_ambiguous")
    return frozenset(names)


def _shopify_variants(product, currency):
    connection = product.get("variants")
    _shopify_check(isinstance(connection, dict), "variants")
    nodes, page = connection.get("nodes"), connection.get("pageInfo")
    _shopify_check(isinstance(page, dict) and type(page.get("hasNextPage")) is bool, "pagination")
    _shopify_check(isinstance(nodes, list) and 0 < len(nodes) <= live._VARIANTS_PAGE, "variants")
    available = product.get("availableForSale")
    _shopify_check(type(available) is bool, "availability")
    option_names = set()
    for node in nodes:
        _shopify_check(isinstance(node, dict), "variants")
        key = node.get("id")
        _shopify_check(isinstance(key, str) and re.fullmatch(r"gid://shopify/ProductVariant/([1-9][0-9]{0,19})", key),
                       "variant_id")
        _shopify_check(type(node.get("availableForSale")) is bool and (available or not node["availableForSale"])
                       and type(node.get("currentlyNotInStock")) is bool, "availability")
        price = node.get("price")
        _shopify_check(isinstance(price, dict), "variant_price", "price_unverified")
        _shopify_check(price.get("currencyCode") == currency, "variant_currency", "price_unverified")
        option_names.add(_shopify_option_names(node.get("selectedOptions")))
    _shopify_check(len(option_names) == 1, "options", "product_ambiguous")
    # The shared reader skips malformed prices. Even an exact ID must not hide a missing sibling.
    variants = live._variants(product, currency)
    _shopify_check(len(variants) == len(nodes), "variant_price", "price_unverified")
    _shopify_check(len({v["variant_id"] for v in variants}) == len(variants), "variant_id")
    names = {frozenset(o["name"] for o in v["options"]) for v in variants}
    _shopify_check(len(names) == 1, "options", "product_ambiguous")
    return variants, nodes, page["hasNextPage"]


async def _shopify(host, url, wanted, market, currency, handle):
    data, _ = await live._fetch(live.PublicHost(host, True), None, handle, market)
    try:
        store = await live.public_store(data, host)
        label(data["shop"]["name"])
    except VerificationError:
        raise
    except _PARSE_ERRORS:
        lacks("shopify.shop")
        # A native product with malformed seller metadata cannot try a different reader.
        if data.get("product") is not None:
            raise VerificationError("product_metadata_invalid") from None
        raise
    product = data.get("product")
    if product is None:
        # No native answer. Preserve the existing trailing-slash page fallback.
        lacks("shopify.product")
        raise ValueError("unverified product")
    _shopify_check(isinstance(product, dict), "product")
    key = product.get("id")
    pid = isinstance(key, str) and re.fullmatch(r"gid://shopify/Product/([1-9][0-9]{0,19})", key)
    _shopify_check(pid, "product_id")
    returned = product.get("handle")
    _shopify_check(isinstance(returned, str) and returned, "handle")
    _shopify_check(returned == handle, "handle", "product_url_mismatch")
    online = product.get("onlineStoreUrl")
    _shopify_check(isinstance(online, str) and online, "product_url")
    # Shopify can publish the US market path for the same product. Match the
    # entire string, never follow it. The index checks both paths by their
    # shared /products/<handle> suffix. A read still has to prove this variant.
    localized = (market == "US" and currency == "USD" and native_id(wanted)
                 and url == f"https://{host}/products/{handle}"
                 and online == f"https://{host}/en-us/products/{handle}")
    _shopify_check(online == url or localized, "product_url", "product_url_mismatch")
    if localized:
        # A plan-only price cannot support a one-time purchase at this address.
        _shopify_check(product.get("requiresSellingPlan") is False, "availability")
    localization = data.get("localization")
    country = localization.get("country") if isinstance(localization, dict) else None
    _shopify_check(isinstance(country, dict) and country.get("isoCode") == market, "market", "price_unverified")
    money = country.get("currency")
    _shopify_check(isinstance(money, dict) and money.get("isoCode") == currency, "currency", "price_unverified")
    variants, nodes, more = _shopify_variants(product, currency)
    # A longer list than one page can still name the exact ID asked for, never "the only one" or "every option".
    chosen = [v for v in variants if wanted is None or v["variant_id"] == wanted]
    if more and (wanted is None or not chosen):
        raise VerificationError("product_ambiguous")
    if not chosen:
        raise VerificationError("variant_mismatch")
    vendor = _shopify_label(product, "vendor")
    await policy.require_seller(host, store.merchant_id, brand=vendor, market=market)
    title = _shopify_label(product, "title")
    if len(chosen) > 1:
        # The catalog reader leaves out an option value it cannot print. The variant's own title still names it.
        whole = all(v["variant_title"] or len(v["options"]) == len(n.get("selectedOptions") or [])
                    for v, n in zip(variants, nodes))
        if not whole:
            raise VerificationError("product_ambiguous")
        return read_choices.Choices(title, read_choices.told_apart(chosen),
                                    (vendor, data["shop"]["name"]), pid[1])
    v = only(chosen)
    return Facts(title, v["variant_id"], v["unit_price_minor"], v["available"],
                 (vendor, data["shop"]["name"]), pid[1]).validate(wanted)


async def _render_shell(raw, host, url, path, wanted, api_absent):
    # The isolated inspector has no open credential. Reuse the strict shell
    # classifier, never replace ambiguous, contradictory or partial evidence.
    if (not os.getenv("AGENPAZ_BROWSER_INSPECT_KEY") or os.getenv("AGENPAZ_BROWSER_OPEN_KEY")
            or ("/products/" in path.lower() and not api_absent)):
        raise ValueError()
    require(not re.search(rb"WAF[_ -]Denial|access denied|request blocked|verify (?:that )?you are human"
                          rb"|security check|enable cookies|product_detail\(|product-json|ProductCode", raw, re.I))
    page = links._Page(url, wanted)
    page.feed(raw.decode("utf-8"))
    page.close()
    require(links._renderable_shell(page, raw) and not page.graph.nodes
            and not re.search(rb"itemprop|itemscope|product:price|product:availability|ld[+]json", raw, re.I))

    async def inspect(action, **fields):
        async def read(answered):
            if action == "inspect":
                result = await browser_cart.inspect_proof(host, path, fields["variant"], browser_cart.PORTABLE)
            else:
                result = await browser_cart._call(action, dict(host=host, path=path, strategy=browser_cart.PORTABLE))
            answered()
            return result
        return await store_fetch_budget.metered(host, read, 3)

    if wanted is None:
        candidate = await inspect("discover")
        require(set(candidate) == {"variant"} and valid_item_id(candidate["variant"]))
        wanted = candidate["variant"]
    proof = await inspect("inspect", variant=wanted)
    require(set(proof) == {"name", "brand", "unit", "control", "variant", "currency", "quantity", "observed"}
            and type(proof["observed"]) is int and live._fresh(proof["observed"])
            and proof["currency"] == "USD" and proof["variant"] == wanted
            and type(proof["quantity"]) is int and proof["quantity"] == 1
            and re.fullmatch("[a-f0-9]{64}", proof["control"]))
    # The inspect contract requires a unique, explicitly in-stock offer.
    return Facts(label(proof["name"]), wanted, proof["unit"], True, (proof["brand"],)).validate(wanted)


async def _observe(host, url, path, wanted, market, currency):
    catalog = await _catalog(host, url, wanted, market, currency)
    if catalog:
        return catalog, "ucp"
    if "%" in path:
        # Encoded paths are never sent to the store, native API, browser or a fallback reader.
        raise unverified("store_response_invalid")
    api_absent, unproven = False, None
    handle = path.removeprefix("/products/").removesuffix("/")
    if path.startswith("/products/") and live._HANDLE.fullmatch(handle) and (wanted is None or native_id(wanted)):
        try:
            return await _shopify(host, url.removesuffix("/"), wanted, market, currency, handle), "shopify"
        except live.StorefrontApiAbsent:
            api_absent = True
        except live.StorefrontNotShopify as exc:
            # The page decides below. One with a trailing slash never was Shopify's own address.
            unproven = None if path.endswith("/") else exc
            if not links.product_page(path):
                raise
        except (PurchaseRefused, httpx.HTTPError, *_PARSE_ERRORS) as exc:
            # Shopify's own address has no trailing slash. Unless Shopify answered for this product, the page is read
            # as before.
            definite = isinstance(exc, (PurchaseRefused, VerificationError)) and getattr(
                exc, "verification_reason", None) not in ("store_response_invalid", "store_timeout")
            if definite or not path.endswith("/") or not links.product_page(path):
                raise
    if not links.product_page(path):
        # `product_handle` let it in for Shopify only. Prepare could not buy from such a page either.
        raise unverified("checkout_disabled")
    if market != "US" or currency != "USD":
        raise unverified("price_unverified")
    if links.woo_path(url) and (wanted is None or native_id(wanted)):
        suffix = "/" + wanted if wanted else "?slug=" + path.strip("/").split("/")[-1]
        try:
            raw, _ = await links._read(host, "/wp-json/wc/store/v1/products" + suffix, "application/json")
            return await _woo(host, url, wanted, raw), "woocommerce"
        except links._NoStoreApi:
            pass
    page = await pages.read_html(host, path)
    if unproven and live.shopify_page(page.body):
        raise unproven
    promotion_preview.remember(url, page.body, cached=page.cached_at is not None)
    try:
        facts = await asyncio.to_thread(page_facts, page.body, url, wanted, page.currency)
        if isinstance(facts, Facts) and facts.listed and wanted != facts.item:
            promotion_preview.listed_as(facts.listed)
        return replace(facts, cached_at=page.cached_at), "structured_page"
    except VerificationError:
        raise
    except _PARSE_ERRORS:
        # An identified OpenCart panel with disputed evidence is never an empty shell.
        if (page.cached_at is not None or b"product_page-right" in page.body
                or not os.getenv("AGENPAZ_BROWSER_INSPECT_KEY")):
            raise
        return await _render_shell(page.body, host, url, path, wanted, api_absent), "rendered_page"


async def _unknown_brands():
    # Called by the live guard only if the domain has a relevant exclusion.
    raise PurchaseRefused("seller_identity_unverified")


async def _seller(host, path, facts, market):
    domain = policy.policy_host(host)
    # The exclusion query matches path OR product ID OR SKU. Check every
    # observed path and ID without a Cartesian product or requesting aliases.
    items, parent = facts.item, facts.product_id
    if isinstance(facts, read_choices.Choices):
        parent = parent or items  # Items listed without a parent are products themselves.
    elif facts.listed:
        # One item under two IDs. Prepare and the cart later see only the form's: neither may hide an exclusion.
        items = parent = tuple(dict.fromkeys(i for i in (facts.item, facts.listed, facts.product_id) if i))
    routes = [path]
    if "%" in path:
        # The index may store either spelling. Neither is a fetch target.
        routes.append(unquote(path, errors="strict"))
    for value in facts.aliases:
        alias = urlsplit(value)
        if (alias.scheme != "https" or alias.netloc != host or alias.fragment
                or alias.query not in ("", "sku=" + facts.item, "skuId=" + facts.item)
                or not links.product_page(alias.path)):
            raise unverified("product_url_mismatch")
        if alias.path not in routes:
            routes.append(alias.path)
    products = [parent, *facts.additional_ids]
    for i in range(max(len(routes), len(products))):
        route = routes[i] if i < len(routes) else path
        product = products[i] if i < len(products) else parent
        await live._index_exclusion(live.PublicHost(host, True), route, items, product, path=route, market=market)
    if facts.brands:
        for brand in set(facts.brands):
            seller = resolve_seed_seller_identity(brand=brand, domain=domain)["merchant_id"]
            await policy.require_seller(host, seller, brand=brand, market=market)
        return
    # Never manufacture an identity from a product title. Unknown brands can
    # be displayed only when no brand-specific exclusion needs an answer.
    admission = policy.admission
    key = admission.SellerKey(admission.seller_registrable_domain(domain), admission.WILDCARD_BRAND, market)
    store = admission.default_store()
    standing = await store.standing(domain, key)
    if (not key.selling_domain or admission.is_marketplace_stand_in(domain, key)
            or standing.quarantined or standing.test_merchant
            or (await store.may_show(key)).reason not in ("served_tier", "no_served_tier")):
        raise PurchaseRefused("not_available_on_this_rail")
    try:
        await policy.sx.require_seller_not_excluded(domain=domain, market=market, brands=_unknown_brands,
                                                    surface="reap_checkout", require_live=True)
    except policy.sx.SellerRefused as exc:
        raise PurchaseRefused(exc.code) from None


def enabled(agent_id):
    from config.platform import is_sandbox
    from services import url_pilot_registry as isolated

    if os.getenv(FLAG) != "1" or is_sandbox():
        return False
    # The reviewer has a dedicated read-only registration. Never enroll it
    # for purchases or relax any store, seller, market or budget check.
    if isolated.gemini_agent(agent_id):
        return bool(isolated.binding(agent_id) and live.any_item())
    return policy.approved(agent_id) and live.any_item()


async def read(req, agent_id):
    host, url, wanted, market = req.merchant_domain, req.product_url, req.variant_id, req.market_country
    prefix = "https://" + host
    path = url.removeprefix(prefix)
    if (req.quantity != 1 or "product_key" in req.model_fields_set or not url.startswith(prefix + "/")
            or not (links.product_page(path) or links.product_handle(path) or _encoded_catalog_handle(path, wanted, market))
            or ("variant_id" in req.model_fields_set and not valid_item_id(wanted))):
        raise PurchaseRefused("invalid_request")
    currency = live.market_currency(market)
    if not currency:
        raise PurchaseRefused("invalid_request")

    async def guard(domain=host):
        if (not enabled(agent_id) or not live._public_host(domain, dynamic=True)
                or not await policy.eligible(domain, market=market, product_read=True)):
            raise PurchaseRefused("not_available_on_this_rail")

    await guard()
    try:
        async with asyncio.timeout(7):
            facts, source = await _observe(host, url, path, wanted, market, currency)
            # Pin the observation before any admission or seller check can yield.
            # A delayed check must not stamp an older price or stock as newer.
            observed_at = datetime.now(timezone.utc)
    except PurchaseRefused:
        raise
    except VerificationError as exc:
        raise unverified(exc.code) from None
    except (TimeoutError, httpx.TimeoutException):
        raise unverified("store_timeout") from None
    except (OSError, httpx.HTTPError, pinned_fetch.PinnedFetchRefused):
        raise unverified("store_response_invalid") from None
    except _PARSE_ERRORS:
        raise unverified("product_metadata_invalid") from None
    await guard()
    await _seller(host, path, facts, market)
    if facts.catalog_host:
        await guard(facts.catalog_host)
        await _seller(facts.catalog_host, path, facts, market)
    extra = {}
    if facts.cached_at is not None:
        age = int(time.time()) - facts.cached_at
        if not 1 <= age <= pages.MAX_AGE:
            raise unverified("store_response_stale")
        extra["observation_age_seconds"] = age
    if isinstance(facts, read_choices.Choices):
        return {"product_options": {"merchant_domain": host, "product_url": url, "market": market, "source": source,
                                    "product_name": facts.title, "currency": currency,
                                    "variants": [dict(v) for v in facts.variants], **extra}}
    if facts.requested is not None:
        extra["requested_variant_id"] = facts.requested
    payload = {"merchant_domain": host, "product_url": url, "market": market, "source": source,
               "product_name": facts.title, "variant_id": facts.item, "available": facts.available,
               "observed_price_minor": facts.minor, "currency": currency, **extra}
    if facts.cached_at is None:
        try:
            from services.storefront_read_price_writeback import observe_live_product_read

            await asyncio.wait_for(observe_live_product_read(dict(payload), now=observed_at), timeout=0.05)
        except Exception:
            pass
        try:
            from services.agent_url_offer_ingestion import observe_live_product_read as ingest_observed_offer

            await asyncio.wait_for(
                ingest_observed_offer(
                    dict(payload),
                    now=observed_at,
                    brand=facts.brands[0] if facts.brands else None,
                ),
                timeout=0.15,
            )
        except Exception:
            pass
    return {"product_read": payload}

"""Read only inline, single-product evidence. Never dereference a JSON-LD identifier."""
from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

from services.payment_orchestration.storefront_contract import VerificationError, native_id, unique_pairs


_SCHEMA = ("http://schema.org", "http://schema.org/", "https://schema.org", "https://schema.org/")


def _one(value):
    if isinstance(value, list):
        if len(value) != 1:
            raise VerificationError("product_ambiguous")
        return value[0]
    return value


class Products:
    """A restricted schema.org subset. Only page-local graph nodes can supply a referenced field."""

    def __init__(self, url: str):
        self.url = url
        self.path = urlsplit(url).path
        self.size = 0
        self.nodes = []
        self.refs = {}

    def add(self, data: str):
        self.size += len(data)
        if self.size > 256 * 1024:
            raise VerificationError("product_metadata_invalid")
        try:
            doc = json.loads(data, object_pairs_hook=unique_pairs, parse_float=str)
        except VerificationError:
            raise
        except (ValueError, RecursionError):
            raise VerificationError("product_metadata_invalid") from None
        self._visit(doc)

    def _fragment(self, key):
        if isinstance(key, str):
            key = key.removeprefix(self.url) if key.startswith(self.url) else key.removeprefix(self.path)
            if re.fullmatch(r"#[A-Za-z0-9_.:-]{1,128}", key):
                return key
        return None

    def _visit(self, node, context=None, depth=0):
        if depth > 6 or len(self.nodes) >= 256:
            raise VerificationError("product_metadata_invalid")
        if isinstance(node, list):
            for child in node:
                self._visit(child, context, depth + 1)
            return
        if not isinstance(node, dict):
            raise VerificationError("product_metadata_invalid")
        node = node.copy()
        if context and "@context" not in node:
            node["@context"] = context
        self.nodes.append(node)
        ref = self._fragment(node.get("@id"))
        if ref and node.keys() - {"@id", "@context"}:
            if ref in self.refs:
                raise VerificationError("product_ambiguous")
            self.refs[ref] = node
        if "@graph" in node:
            self._visit(node["@graph"], node.get("@context"), depth + 1)
        if node.get("@type") in ("WebPage", "ItemPage") and "mainEntity" in node:
            self._visit(node["mainEntity"], node.get("@context"), depth + 1)

    def _resolve(self, value):
        value = _one(value)
        if isinstance(value, dict) and "@id" in value:
            linked = self.refs.get(self._fragment(value["@id"]))
            if set(value) == {"@id"}:
                value = linked
            elif linked is not None and value is not linked:
                raise VerificationError("product_ambiguous")
        if not isinstance(value, dict) or value.get("@context", _SCHEMA[0]) not in _SCHEMA:
            raise VerificationError("product_metadata_invalid")
        return value

    def is_listing(self):
        for node in self.nodes:
            kind = node.get("@type")
            for item in kind if isinstance(kind, list) else [kind]:
                if isinstance(item, str) and item.rsplit("/", 1)[-1] in (
                        "CollectionPage", "SearchResultsPage", "ItemList", "OfferCatalog"):
                    return True
        return False

    def read(self, *, selected_offer=None):
        products, offers = [], []
        for node in self.nodes:
            kind = node.get("@type")
            if isinstance(kind, list) and any(t in kind for t in ("Product", "ProductGroup", "Offer", "AggregateOffer")):
                raise VerificationError("product_ambiguous")
            if kind in ("ProductGroup", "AggregateOffer"):
                raise VerificationError("product_ambiguous")
            if kind == "Product":
                products.append(node)
            if kind == "Offer":
                offers.append(node)
        if not products and not offers:
            return []
        product = _one(products)
        offer = self._resolve(product.get("offers"))
        if offer.get("@type") == "AggregateOffer" and selected_offer and not offers:
            offer = selected_offer(product, offer)
        if offer.get("@type") != "Offer" or (offers and _one(offers) is not offer):
            raise VerificationError("product_ambiguous")
        for node in (product, offer):
            if "@id" in node and node["@id"] not in (self.url, self.path) and not self._fragment(node["@id"]):
                raise VerificationError("product_url_mismatch")
        if product.get("@context", _SCHEMA[0]) not in _SCHEMA:
            raise VerificationError("product_metadata_invalid")
        if "itemOffered" in offer and self._resolve(offer["itemOffered"]) is not product:
            raise VerificationError("variant_mismatch")
        if "priceSpecification" in offer:
            money = self._resolve(offer["priceSpecification"])
            # Only _resolve's validated page-local link can contribute graph metadata.
            # Keep all price fields for the one-off price allowlist, including any unknown keys.
            if self.refs.get(self._fragment(money.get("@id"))) is money:
                money = {k: v for k, v in money.items() if k not in ("@id", "@context")}
            offer = dict(offer, priceSpecification=money)
        brand = _one(product.get("brand"))
        if isinstance(brand, dict):
            brand = self._resolve(brand)
            if brand.get("@type", "Brand") not in ("Brand", "Organization"):
                raise VerificationError("product_metadata_invalid")
            brand = brand.get("name")
        return [dict(product, offers=offer, brand=brand)]


class BigCommerceMicrodata:
    """Support a Stencil product scope when there is no JSON-LD. Require matching Open Graph evidence."""

    def __init__(self):
        self.stack = []
        self.seen = set()
        self.values = {}
        self.og = {}

    @property
    def inside(self):
        return bool(self.stack)

    def _put(self, key, value):
        # Stencil repeats the Offer currency in a nested price specification.
        if key == "priceCurrency" and self.values.get(key) == value == "USD":
            return
        if key in self.values or not value:
            raise VerificationError("product_ambiguous")
        self.values[key] = value

    def start(self, tag, attrs):
        prop = attrs.get("itemprop")
        if tag == "meta" and attrs.get("property") in (
                "og:type", "og:title", "og:url", "og:availability", "product:price:amount", "product:price:currency",
                "product:brand", "og:brand", "product:retailer_item_id", "product:productId", "product:availability", "og:image"):
            content = attrs.get("content")
            if attrs["property"] == "og:title" and isinstance(content, str):
                content = content.strip()
            self.og.setdefault(attrs["property"], []).append(content)
        kind = (attrs.get("itemtype") or "").rsplit("/", 1)[-1] if "itemscope" in attrs else ""
        if kind == "Product" or (self.inside and kind in ("Brand", "Offer", "PriceSpecification")):
            if (kind in self.seen or attrs["itemtype"] not in ("https://schema.org/" + kind, "http://schema.org/" + kind)
                    or (kind != "Product" and prop != {"Brand": "brand", "Offer": "offers",
                                                       "PriceSpecification": "priceSpecification"}[kind])):
                raise VerificationError("product_ambiguous")
            self.seen.add(kind)
        if not self.inside and kind != "Product":
            return
        if len(self.stack) >= 128 or prop in ("hasVariant", "isVariantOf", "eligibleQuantity", "acceptedPaymentMethod"):
            raise VerificationError("product_ambiguous")
        if prop == "sku" and "data-product-sku" not in attrs:
            raise VerificationError("variant_mismatch")
        if prop in ("availability", "price", "priceCurrency"):
            if tag != "meta" or not any(scope == "Offer" for _, scope, _ in self.stack):
                raise VerificationError("product_metadata_invalid")
            self._put(prop, attrs.get("content"))
        if tag in ("area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param",
                   "source", "track", "wbr"):
            return
        field = None
        if prop == "sku" and "data-product-sku" in attrs:
            field = "sku"
        if prop == "name":
            if tag == "h1":
                field = "name"
            elif any(scope == "Brand" for _, scope, _ in self.stack):
                field = "brand"
        self.stack.append((tag, kind, field))

    def end(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def data(self, text):
        if self.stack and self.stack[-1][2] and text.strip():
            self._put(self.stack[-1][2], text.strip())

    def read(self, url):
        if self.inside or not {"Product", "Offer"}.issubset(self.seen):
            raise VerificationError("product_metadata_invalid")
        v = self.values.copy()
        if "Brand" not in self.seen:
            v["brand"] = corroborate_brand(self.og, None)
        expected = {"og:type": "product", "og:title": v.get("name"), "og:url": url, "og:availability": "instock",
                    "product:price:amount": v.get("price"), "product:price:currency": v.get("priceCurrency")}
        if not v.get("brand") or not v.get("sku") or any(not x or self.og.get(k) != [x] for k, x in expected.items()):
            raise VerificationError("product_metadata_invalid")
        return {"name": v["name"], "brand": v["brand"], "sku": v["sku"],
                "offers": {k: v.get(k) for k in ("availability", "price", "priceCurrency")}}


def corroborate_brand(og, brand):
    """A site title or arbitrary hostname is not a brand. Product-level claims must agree."""
    names = [v for key in ("product:brand", "og:brand") for v in og.get(key, [])]
    if brand is not None and brand != "":
        names.append(brand)
    if not names:
        return None
    if any(not isinstance(n, str) or not n.strip() or n.strip() != names[0].strip() for n in names):
        raise VerificationError("product_metadata_invalid")
    return brand or names[0].strip()


def cafe24_number(meta, path, sku):
    """Cafe24 lists a SKU that holds the shop's name. The shop's own public number for the same product, or None: both
    of the page's tags, its address and the SKU have to agree on it."""
    numbers = meta.get("product:productId", [])
    if (isinstance(sku, str) and len(numbers) == 1 and native_id(numbers[0])
            and meta.get("product:retailer_item_id") == numbers and path.rstrip("/").endswith("/" + numbers[0])
            and re.fullmatch(r"cafe24_[a-zA-Z0-9_-]+_[0-9]+_" + numbers[0], sku)):
        return numbers[0]
    return None


def exact_sku(value):
    if type(value) is int and 0 < value <= 9007199254740991:
        return str(value)
    return value

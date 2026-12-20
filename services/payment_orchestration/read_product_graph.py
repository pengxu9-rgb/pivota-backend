"""Bind alternate schema.org shapes for product reads only.

Each reduction leaves one Product and one explicit Offer for the usual graph,
price, stock, brand and exclusion checks. No URL here is a fetch target.
"""
from __future__ import annotations

import html
import json
import re
from decimal import Decimal
from urllib.parse import urlsplit

from services.payment_orchestration import storefront_links
from services.payment_orchestration.storefront_contract import VerificationError, native_id, unique_pairs, valid_item_id
from services.payment_orchestration.storefront_metadata import exact_sku


def _check(ok, reason="product_ambiguous"):
    if not ok:
        raise VerificationError(reason)


def _single(value):
    if isinstance(value, list):
        _check(len(value) == 1)
        return value[0]
    return value


def _tracking_only(og, url):
    if not isinstance(og, str) or not og.startswith(url + "?") or len(og) > 2048:
        return False
    # Only on secondary Open Graph tags beside an exact canonical.
    return all(re.fullmatch(r"(?:camp|utm_source|utm_medium|utm_campaign|gad_source|gad_campaignid|gbraid|gclid)"
                            r"=[a-zA-Z0-9%:_+.-]+", field)
               for field in og[len(url) + 1:].split("&"))


def _urls(page, products):
    """An alias must describe the requested item independently of any form fields."""
    page.canonical = list(dict.fromkeys(page.canonical))
    og = list(dict.fromkeys(page.meta.get("og:url", [])))
    if og:
        page.meta["og:url"] = og
    url = page.url
    if not page.canonical:
        # A genuine empty app may still be inspected by the isolated shell
        # reader. Disputed product evidence is a terminal verification error.
        if not og and not page.graph.nodes and not page.products and not page.offers and not page.meta:
            raise ValueError("no page identity")
        _check(og == [url], "product_url_mismatch")
        return ()
    canonical = _single(page.canonical)
    if canonical in (url, page.path):
        _check(not og or og == [url] or _tracking_only(_single(og), url), "product_url_mismatch")
        return ()
    _check(valid_item_id(page.wanted) and (not og or og == [canonical]) and not page.ids
           and not page.contexts and not page.graph.is_listing(), "product_url_mismatch")
    product = _single(products)
    offer = _single(product.get("offers"))
    _check(product["@type"] == "Product" and isinstance(offer, dict)
           and offer.get("@type") in ("Offer", "offer")
           and offer.get("priceCurrency") == "USD" and "price" in offer
           and "sku" in product and "hasVariant" not in product and "isVariantOf" not in product)
    sku = exact_sku(product["sku"])
    if canonical == url + "?sku=" + page.wanted:
        _check(sku == page.wanted and offer.get("url") == canonical and product.get("url", canonical) == canonical,
               "variant_mismatch")
        if "productID" in product:
            page.additional_ids = (exact_sku(product["productID"]),)
    else:
        # Remove one language-only prefix. Never remove a country, store or collection.
        _check(page.path.startswith("/en/") and canonical == url.replace("/en/", "/", 1)
               and product.get("@id") in (canonical, canonical + "#product")
               and canonical in (offer.get("url"), product.get("url"))
               and all(n.get("url", canonical) == canonical for n in (product, offer))
               and (sku == page.wanted or (isinstance(sku, str) and sku.startswith("cafe24_"))),
               "product_url_mismatch")
    # Only an inline product and offer are supported here. No alias can
    # introduce a new resolution base for a previously registered reference.
    _check(not page.graph.refs)
    page.graph.url, page.graph.path = canonical, urlsplit(canonical).path
    return (canonical,)


def check_seller(url, item, offer):
    """A page cannot attest another store's offer. Never infer a brand from the seller."""
    if "seller" not in item and "seller" not in offer:
        return
    seller = offer.get("seller", item.get("seller"))
    _check(isinstance(seller, dict) and item.get("seller", seller) == seller
           and seller.get("@type", "Organization") == "Organization")
    origin = "https://" + urlsplit(url).netloc
    for key in ("url", "@id", "sameAs"):
        if key in seller:
            value = seller[key]
            _check(isinstance(value, str) and (value in (origin, origin + "/")
                   or (key == "@id" and re.fullmatch(r"#[a-zA-Z0-9_.:-]{1,128}", value.removeprefix(origin + "/")))),
                   "product_url_mismatch")


def _without_reviews(page, products):
    """Only a review annotation tied to the same object can be discarded."""
    primary = _single([p for p in products if "offers" in p])
    review = _single([p for p in products if "offers" not in p])
    page.graph._resolve(review)
    _check(page.canonical and page.wanted and not page.graph.is_listing()
           and primary["@type"] == review["@type"] == "Product"
           and exact_sku(primary.get("sku")) == page.wanted
           and primary.get("@id") == review.get("@id") == review.get("url") == page.url
           and primary["name"] == review["name"] and _single(primary["offers"]).get("url") == page.url
           and review.keys() & {"review", "aggregateRating"}
           and not review.keys() - {"@type", "@context", "name", "url", "@id", "review", "aggregateRating"})
    page.graph.nodes.remove(review)
    return primary


def _option(page, product, offers):
    """Every option belongs to this one parent. A parent's ID cannot select an option."""
    pid = exact_sku(product.get("sku"))
    _check(page.big_cartel and page.canonical and page.wanted and not page.ids and not page.contexts
           and not page.graph.is_listing() and product.get("url") == page.url and valid_item_id(pid)
           and len(offers) <= 100)
    options = {}
    for offer in offers:
        sku = exact_sku(offer.get("sku"))
        _check(offer.get("@type") == "Offer" and valid_item_id(sku) and sku not in options and sku != pid
               and offer.get("url") == page.url and "seller" not in offer and "brand" not in offer
               and offer.get("additionalProperty") == [
                   {"@type": "PropertyValue", "propertyID": "item_group_id", "value": pid}])
        options[sku] = offer
    _check(page.wanted in options, "variant_mismatch")
    selected = options[page.wanted]
    _check(selected["name"].startswith(product["name"] + " "))
    product.update(name=selected["name"], offers=selected)


def _single_aggregate(page, product, aggregate):
    """The child is the price source. The parent range can only corroborate."""
    _check(page.wanted and page.canonical and not page.graph.is_listing() and not page.ids
           and product.get("@id") == page.url and exact_sku(product.get("sku")) == page.wanted
           and set(aggregate) == {"@type", "priceCurrency", "lowPrice", "highPrice", "offerCount", "offers"}
           and type(aggregate["offerCount"]) is int and aggregate["offerCount"] == 1
           and isinstance(aggregate["offers"], list))
    child = _single(aggregate["offers"])
    _check(child.get("@type") == "Offer" and exact_sku(child.get("sku")) == page.wanted
           and "price" in child and child.get("priceCurrency") == aggregate["priceCurrency"])
    amount = storefront_links._unit_price(child)
    for key in ("lowPrice", "highPrice"):
        _check(amount == storefront_links._unit_price({"price": aggregate[key], "priceCurrency": "USD"}),
               "price_unverified")
    product["offers"] = child


def _selected_combination(page, group, selected):
    """An alternate numbered route must describe exactly the page's selected combination."""
    raw = _single(page.product_details)
    _check(len(raw) <= 256 * 1024)
    data = json.loads(raw, object_pairs_hook=unique_pairs, parse_float=str)
    pid, combination = str(data["id_product"]), str(data["id_product_attribute"])
    _check(native_id(pid) and native_id(combination) and page.product_numbers == [pid]
           and group.get("@id") == data["link"] == page.url and data["reference"] == group["productGroupID"]
           and data["name"] == html.unescape(group["name"])
           and str(data["minimal_quantity"]) == "1" and data["customization_required"] is False)
    base, _, slug = page.url.rpartition("/")
    _check(slug.startswith(pid + "-"))
    route = base + "/" + pid + "-" + combination + slug[len(pid):]
    attrs = data["attributes"]
    _check(isinstance(attrs, dict) and 0 < len(attrs) <= 12)
    _check(selected["name"].startswith(group["name"] + " - "))
    description = selected["name"].removeprefix(group["name"] + " - ")
    fragments = []
    for attr in attrs.values():
        _check(attr["reference"] == page.wanted and attr["ean13"] == selected["gtin13"]
               and re.fullmatch(r"[0-9]{13}", attr["ean13"]) and native_id(attr["id_attribute"]),
               "variant_mismatch")
        _check(" " + attr["name"].strip() + " " in " " + description + " ", "variant_mismatch")
        labels = [s.strip().lower().replace(" ", "_") for s in (attr["group"], attr["name"])]
        _check(all(re.fullmatch("[a-z0-9_.-]{1,80}", s) for s in labels))
        fragments.append("/" + "-".join([attr["id_attribute"], *labels]))
    _check(group["url"] == route + "#" + "".join(fragments), "product_url_mismatch")
    offer = selected["offers"]
    _check(data["availability"] in ("available", "last_remaining_items")
           and type(data["quantity"]) is int and data["quantity"] > 0
           and offer["availability"] in ("https://schema.org/InStock", "http://schema.org/InStock", "InStock"))
    # The typed USD offer is authoritative. Some storefronts serialize
    # price_amount as the full exact decimal expansion of an IEEE double.
    # Accept only those two encodings, with a separate exact display check.
    cents = storefront_links._unit_price(offer)
    amount = str(data["price_amount"])
    displayed = f"{cents // 100}.{cents % 100:02d}"
    _check(data["price"] == "$" + displayed and re.fullmatch(r"[0-9]{1,8}(?:[.][0-9]{1,80})?", amount)
           and Decimal(amount) in (Decimal(displayed), Decimal.from_float(float(displayed))), "price_unverified")
    page.additional_ids = (pid,)
    return route


def _group(page, group):
    """Only an explicitly requested, uniquely identified child can supply facts."""
    graph = page.graph
    graph._resolve(group)
    pid = exact_sku(group.get("productGroupID"))
    children = group["hasVariant"]
    _check(page.canonical and valid_item_id(page.wanted) and not graph.is_listing() and not page.contexts and not page.ids
           and valid_item_id(pid) and page.meta.get("product:retailer_item_id", [pid]) == [pid]
           and not group.keys() & {"sku", "offers", "availability", "isVariantOf", "seller",
                                   "price", "priceCurrency", "priceSpecification", "highPrice", "lowPrice"}
           and exact_sku(group.get("productID", pid)) == pid
           and group.get("@id", page.url) == page.url and isinstance(children, list) and 0 < len(children) <= 100)
    options = {}
    for child in children:
        sku = exact_sku(child.get("sku"))
        offer = child.get("offers")
        # Other sizes may contain a decimal point. They do not become valid request IDs.
        _check(child.get("@type") == "Product" and isinstance(sku, str) and len(sku) <= 64
               and re.fullmatch(r"[A-Za-z0-9_-]+(?:[.][A-Za-z0-9_-]+)*", sku) and sku not in options and sku != pid
               and not child.keys() & {"@id", "isVariantOf", "hasVariant", "seller", "price"}
               and child.get("brand", group["brand"]) == group["brand"]
               and child.get("inProductGroupWithID", pid) == pid and exact_sku(child.get("productID", sku)) == sku
               and isinstance(offer, dict) and offer.get("@type") == "Offer"
               and not offer.keys() & {"brand", "seller", "itemOffered"}
               and exact_sku(offer.get("sku", sku)) == sku)
        if group["url"] == page.url:
            _check(child.get("url") in (page.url + "?skuId=" + sku, page.url + "?sku=" + sku)
                   and offer.get("url", child["url"]) == child["url"], "product_url_mismatch")
        else:
            _check("url" not in child and "url" not in offer, "product_url_mismatch")
        options[sku] = child
    _check(page.wanted in options, "variant_mismatch")
    selected = options[page.wanted]
    if group["url"] == page.url:
        _check(not page.product_details and not page.product_numbers)
        if "variesBy" in group:
            prop = _single(group["variesBy"])
            _check(prop in ("https://schema.org/color", "https://schema.org/size"))
            value = selected.get(prop.rsplit("/", 1)[1])
            _check(isinstance(value, str) and value.strip() and selected["name"] == group["name"] + " - " + value,
                   "variant_mismatch")
        alias = selected["url"]
    else:
        alias = _selected_combination(page, group, selected)
    page.parent_id = pid
    graph.nodes[graph.nodes.index(group)] = dict(selected, brand=group["brand"])
    return (alias,)


def prepare(page):
    """Prepare only this observation's private graph, never the checkout parser."""
    nodes = page.graph.nodes
    products = []
    for node in nodes:
        kind = node.get("@type")
        for entry in kind if isinstance(kind, list) else [kind]:
            if isinstance(entry, str) and entry.rsplit("/", 1)[-1].lower() in (
                    "collectionpage", "searchresultspage", "offercatalog"):
                raise VerificationError("product_ambiguous")
            if isinstance(entry, str) and entry.rsplit("/", 1)[-1].lower() in (
                    "product", "productgroup", "offer", "aggregateoffer"):
                _check(kind in ("Product", "ProductGroup", "Offer", "AggregateOffer"))
        if kind in ("Product", "ProductGroup"):
            products.append(node)
    aliases = _urls(page, products)
    if not products:
        return aliases
    product = _without_reviews(page, products) if len(products) > 1 else products[0]
    if product["@type"] == "ProductGroup":
        _check(not aliases)
        return _group(page, product)
    if product.get("hasVariant") == []:
        del product["hasVariant"]
    brand = product.get("brand")
    if isinstance(brand, dict) and brand.get("@type") == "Thing":
        _check(set(brand) == {"@type", "name"} and isinstance(brand["name"], str) and brand["name"].strip())
        product["brand"] = brand["name"]
    offers = product.get("offers")
    if isinstance(offers, list) and len(offers) > 1:
        _option(page, product, offers)
    elif offers:
        offer = _single(offers)
        if offer.get("@type") == "offer":
            _check(page.canonical and page.wanted and exact_sku(product.get("sku")) == page.wanted
                   and product.get("url") == page.graph.url)
            offer["@type"] = "Offer"
        if offer.get("@type") == "AggregateOffer" and not page.contexts:
            _single_aggregate(page, product, offer)
    return aliases

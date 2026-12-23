"""The one ID that a page gives its own item, for a link that names none.

Some page evidence counts only for an item that the caller named (read_product_graph, read_microdata). A page that names
exactly one item, and shows no choice, can take the caller's place: the exact read then checks everything as before.

Nothing here is proof, and nothing here picks. Two IDs, a page that says its item is one of a group, or an address that
selects one of several (`?sku=`: the store's default) give no ID, and the read ends as it did without this. So does any
hint of a choice (`read_choice_hints`, `read_script_hints`).
"""
from __future__ import annotations

from copy import deepcopy
import json
import logging
import re

from services.payment_orchestration.storefront_contract import valid_item_id
from services.payment_orchestration.storefront_metadata import exact_sku

logger = logging.getLogger(__name__)
_UUID = re.compile(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}", re.I)
_GROUPED = ("hasVariant", "isVariantOf", "inProductGroupWithID", "variesBy", "children")
# What a product's data lists more than one of when it is sold in several of them.
_SEVERAL = ("size", "color", "material", "pattern", "model", "additionalType")


def choice(page):
    """Where the page may have a choice of item, in our own words, or None."""
    for kind, sees in (("control", lambda: page.options.several), ("hint", lambda: page.hints.found),
                       ("data", lambda: page.hints.listed)):  # The last one is slow, so only when the others see none.
        seen = sees()
        if seen:
            return f"{kind}:{seen}"
    return None


def _one(items):
    item, = items
    return item


def named(page):
    """The same parsed page as if the caller had sent the ID that it gives its item, or None. Call it before the page's
    evidence is reduced to one item. Only a UUID changes what the parser itself keeps, and none is taken here."""
    item = find(page)
    if item is None:
        return None
    try:
        copy = deepcopy(page)
    except RecursionError:
        return None
    copy.wanted = item
    return copy


def find(page):
    """The ID, or None."""
    try:
        found = _find(page)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):  # A VerificationError is a ValueError.
        return None
    # A UUID names one of a list that is only read for an ID the caller sent.
    if not valid_item_id(found) or _UUID.fullmatch(found):
        return None
    seen = choice(page)
    if seen:
        logger.warning("agent_purchases: own_item_id withheld=%s", seen)
    return None if seen else found


def _find(page):
    if page.ids or page.contexts:
        return None  # A cart form's own product ID and a store's own item list have their readers.
    if page.extended.code:
        return _one(page.extended.inputs)  # The address ends in the same code. The exact read compares them.
    nodes = page.graph.nodes
    if page.meta.get("product:item_group_id") or any(
            n.get("@type") == "ProductGroup" or any(n.get(k) for k in _GROUPED) for n in nodes):
        return None
    product = _one([n for n in nodes if n.get("@type") == "Product" and "offers" in n])
    if any((isinstance(v, list) and len(v) > 1) or (isinstance(v, str) and re.search("[,;|]", v))
           for v in map(product.get, _SEVERAL)):
        return None
    listed = product.get("additionalProperty")
    named = [p.get("name") for p in listed if isinstance(p, dict)] if isinstance(listed, list) else []
    if len(set(named)) < len(named):
        return None  # Two values of one property.
    if any(page.path + "?" in json.dumps(n) for n in nodes if n.get("@type") == "ItemList"):
        return None  # The product's own address with something chosen in it.
    offer = page.graph._resolve(product["offers"])
    addresses = [*page.canonical, product.get("url"), offer.get("url")]
    if offer.get("@type") == "AggregateOffer":
        # VTEX counts every item of the product here, the sold-out ones too, and lists those that have a price.
        if type(offer["offerCount"]) is not int or offer["offerCount"] != 1:
            return None
        offer = _one(offer["offers"])
        addresses.append(offer.get("url"))
    if any(offer.get(k) for k in _GROUPED) or any(a is not None and "?" in a for a in addresses):
        return None
    sku = _one({exact_sku(n["sku"]) for n in (product, offer) if n.get("sku") not in (None, "")})
    if sku.startswith("cafe24_"):
        return _one(page.meta["product:productId"])  # The shop's public number for it, which the read answers with.
    return sku

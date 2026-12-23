"""The one ID that a page gives its own item, for a link that names none.

Some page evidence counts only for an item that the caller named (read_product_graph, read_microdata). A page that names
exactly one item, and shows no choice, can take the caller's place: the exact read then checks everything as before.

Nothing here is proof, and nothing here picks. Two IDs, a page that says its item is one of a group, or an address that
selects one of several (`?sku=`: the store's default) give no ID, and the read ends as it did without this.
"""
from __future__ import annotations

from copy import deepcopy
import re

from services.payment_orchestration.storefront_contract import valid_item_id
from services.payment_orchestration.storefront_metadata import exact_sku

_UUID = re.compile(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}", re.I)
_GROUPED = ("hasVariant", "isVariantOf", "inProductGroupWithID", "variesBy", "children")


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
    except (ValueError, KeyError, TypeError, AttributeError):  # A VerificationError is a ValueError.
        return None
    # A UUID names one of a list that is only read for an ID the caller sent.
    return found if valid_item_id(found) and not _UUID.fullmatch(found) else None


def _find(page):
    if page.options.open or page.ids or page.contexts:
        return None  # A cart form's own product ID and a store's own item list have their readers.
    if page.extended.code:
        return _one(page.extended.inputs)  # The address ends in the same code. The exact read compares them.
    nodes = page.graph.nodes
    if any(n.get("@type") == "ProductGroup" or any(n.get(k) for k in _GROUPED) for n in nodes):
        return None
    product = _one([n for n in nodes if n.get("@type") == "Product" and "offers" in n])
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
    if _one({sku, *page.meta.get("product:item_group_id", [])}) != sku:
        return None
    if sku.startswith("cafe24_"):
        return _one(page.meta["product:productId"])  # The shop's public number for it, which the read answers with.
    return sku

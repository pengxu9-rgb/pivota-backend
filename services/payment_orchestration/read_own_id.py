"""The one ID that a page gives its own item, for a link that names none.

Some page evidence counts only for an item that the caller named (read_product_graph, read_microdata). A page that names
exactly one item, and shows no choice, can take the caller's place: the exact read then checks everything as before.

Nothing here is proof, and nothing here picks. Two IDs, a page that says its item is one of a group, or an address that
selects one of several (`?sku=`: the store's default) give no ID, and the read ends as it did without this. So does any
hint of a choice, even one that `read_form_options` is not sure of: here a wrong hint costs only this extra read, and a
missed one shows the buyer the store's default as if it were the only item.
"""
from __future__ import annotations

from copy import deepcopy
import json
import re

from services.payment_orchestration.read_form_options import ADDRESS, ITEM, said_elsewhere
from services.payment_orchestration.storefront_contract import valid_item_id
from services.payment_orchestration.storefront_metadata import exact_sku

_UUID = re.compile(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}", re.I)
_GROUPED = ("hasVariant", "isVariantOf", "inProductGroupWithID", "variesBy", "children")
# What a product's data lists more than one of when it is sold in several of them.
_SEVERAL = ("size", "color", "material", "pattern", "model", "additionalType")
# Names that themes give one value of an option: `size-btn`, `colorOption`, `variant_item`.
_VALUE = re.compile(r"(?:size|colou?r|flavou?r|scent|shade|variant|variation|option|attribute)s?[-_]{0,2}"
                    r"(?:btn|button|option|item|value|box|tile|chip|pill|choice|link|radio)s?(?![a-z])", re.I)
# A field that carts name for a chosen option: `bundle_option[3][1]`, `productOptions[]`.
_FIELD = re.compile(r"(?:option|attribute|variant|variation)[a-z_-]{0,20}\[", re.I)
_SIZES = frozenset("xxs xs s m l xl xxl xxxl 2xl 3xl 4xl small medium large x-small x-large xx-large".split())
_NAMES = ("class", "id", "name", "data-role", "data-testid", "data-hook")


class Hints:
    """Fed with the page's tags and text."""

    def __init__(self):
        self.stated = False
        self.count = 0
        self.values = set()
        self.sizes = set()
        self.addresses = {}

    def start(self, attrs, tag):
        a = {k: v or "" for k, v in reversed(attrs)}
        names = " ".join(a[k] for k in _NAMES if k in a)
        self.stated |= ("swatch" in names.lower() or any("swatch" in k for k in a)
                        or (tag in ("input", "select") and bool(_FIELD.search(a.get("name", "")))))
        self.count += 1
        if _VALUE.search(names):
            self.values.add(self.count)
        # Salesforce and VTEX name the value, so the same button for a phone and for a desk counts once.
        if "data-attr-value" in a:
            self.values.add(a["data-attr-value"])
        button = {m[1] for m in ITEM.finditer(a.get("class", ""))}
        if button:
            self.values.update(button - {None, "selected"} or {self.count})
        for value in a.values():
            if "dwvar_" in value:
                for option, chosen in ADDRESS.findall(value):
                    if chosen:
                        self.addresses.setdefault(option, set()).add(chosen)
        # A search box suggests with the same roles. A country or language picker says that it is one.
        if (a.get("role", "").lower() in ("radio", "radiogroup", "option", "listbox")
                or a.get("aria-haspopup", "").lower() == "listbox") and tag != "input":
            self.stated |= not any(said_elsewhere(a[k]) for k in ("aria-label", "name", "id") if a.get(k))

    def text(self, text):
        if len(text) < 40 and text.strip().lower() in _SIZES:
            self.sizes.add(text.strip().lower())

    @property
    def found(self):
        return (self.stated or len(self.values) > 1 or len(self.sizes) > 1
                or any(len(chosen) > 1 for chosen in self.addresses.values()))


def choice(page):
    """Whether anything on the page may be a choice of item."""
    return page.options.several or page.hints.found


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
    return found if valid_item_id(found) and not _UUID.fullmatch(found) else None


def _find(page):
    if choice(page) or page.ids or page.contexts:
        return None  # A cart form's own product ID and a store's own item list have their readers.
    if page.extended.code:
        return _one(page.extended.inputs)  # The address ends in the same code. The exact read compares them.
    nodes = page.graph.nodes
    if page.meta.get("product:item_group_id") or any(
            n.get("@type") == "ProductGroup" or any(n.get(k) for k in _GROUPED) for n in nodes):
        return None
    product = _one([n for n in nodes if n.get("@type") == "Product" and "offers" in n])
    if any(isinstance(product.get(k), list) and len(product[k]) > 1 for k in _SEVERAL):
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

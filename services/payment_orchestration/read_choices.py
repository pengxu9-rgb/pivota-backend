"""The options a product page or catalog lists, for the buyer to pick from. Browsing evidence only.

A link without an item ID may name a product that has several. The reader then answers with the whole list, never
with the store's default. Every listed option passed the same exact-ID checks as a read that names it, and
prepare still proves the buyer's pick from scratch.

A field that sets one option apart is either shown to the buyer or ends the list. Free text, images and reviews are not
compared.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
import html
import json
import re

from services.payment_orchestration.storefront_contract import VerificationError, unique_pairs, valid_item_id
from services.payment_orchestration.storefront_metadata import exact_sku

#: The most options one answer carries: the live reader's own page size and the gateway's limit.
LIMIT = 50
#: Each option is read from its own copy of the parsed page. This bounds all copies together, in parsed values. A full
#: list with shipping, returns and ten reviews on every option takes about 1,000,000, and the limit well under a second.
MAX_WORK = 1_500_000
_FEATURES = ("color", "size", "material", "pattern")
#: What may differ between two options without a word to the buyer: identity, media, reviews, and what the answer shows
#: anyway. A difference in any other field (a condition, a measure, a property) would go unsaid.
_ROW = frozenset({"@id", "sku", "mpn", "productID", "gtin", "gtin8", "gtin12", "gtin13", "gtin14", "name", "url", "image",
                  "description", "offers", "review", "aggregateRating", *_FEATURES})
_OFFER = frozenset({"@id", "sku", "mpn", "gtin", "gtin8", "gtin12", "gtin13", "gtin14", "name", "url", "image", "description",
                    "price", "priceValidUntil", "priceSpecification", "availability", "inventoryLevel"})
#: Set between a product's name and an option's. Anything else ("-1.50", a longer word) belongs to the option.
_BREAKS = (" - ", " – ", " — ", " / ", " | ")
_UUID = re.compile(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}", re.I)
_ERRORS = (ValueError, KeyError, TypeError, AttributeError, IndexError, OverflowError, RecursionError)


@dataclass(frozen=True)
class Choices:
    title: str
    variants: tuple
    brands: tuple = ()
    product_id: str | None = None
    cached_at: int | None = None
    # The seller check reads these on every observation. A list names no alternate route.
    catalog_host: None = None
    aliases: tuple = ()
    additional_ids: tuple = ()

    @property
    def item(self):
        """Every listed ID: the seller check asks about each, as it would for a read that names it."""
        return tuple(v["variant_id"] for v in self.variants)


def _ambiguous(ok):
    if not ok:
        raise VerificationError("product_ambiguous")


def _shown(value):
    """Store text as the buyer will read it, or None when it cannot be shown."""
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return text if 0 < len(text) <= 255 and text.isprintable() and not re.search(r"[<>]|://", text) else None


def _labels(values):
    out = []
    for name, value in values.items():
        if value is None or value == "":
            continue
        label = {"name": _shown(name[:1].upper() + name[1:]), "value": _shown(value)}
        _ambiguous(label["name"] and label["value"])
        out.append(label)
    return out


def _title(full, name):
    for mark in _BREAKS:
        if full.startswith(name + mark) and full[len(name + mark):].strip():
            return full[len(name + mark):].strip()
    return None if full == name else full


def told_apart(variants):
    """The options as listed, once the buyer can read every one and tell it from the others. Never ask for a SKU instead."""
    titles = {v["variant_title"] for v in variants}
    if len(titles) == 1:
        variants = [{**v, "variant_title": None} for v in variants]  # The shop's or product's name, not the option's.
    seen = set()
    for v in variants:
        title, labels = v["variant_title"], v["options"]
        _ambiguous((title or labels) and (title is None or _shown(title))
                   and all(_shown(o["name"]) and _shown(o["value"]) for o in labels))
        key = ((title or "").casefold(), json.dumps(labels, sort_keys=True).casefold())
        _ambiguous(key not in seen)
        seen.add(key)
    return tuple(variants)


def _alike(rows, known):
    """No two options differ in a field that the answer does not show."""
    first = {k: v for k, v in rows[0].items() if k not in known}
    _ambiguous(all({k: v for k, v in row.items() if k not in known} == first for row in rows))


def _varies_by(node, rows):
    """A feature the store says its options differ in must be one that every option states."""
    named = node.get("variesBy", [])
    for feature in named if isinstance(named, list) else [named]:
        _ambiguous(isinstance(feature, str))
        feature = re.sub(r"^https?://schema[.]org/", "", feature)
        _ambiguous(feature in _FEATURES and all(row.get(feature) for row in rows))


def _listed(page):
    """(product name, {id: option labels}) of the one option list on this page, or None when it has none."""
    found = []
    for node in page.graph.nodes:
        name = node.get("name")
        if isinstance(name, str):
            name = html.unescape(name)
        if node.get("@type") in ("Product", "ProductGroup") and isinstance(node.get("hasVariant"), list) and node["hasVariant"]:
            found.append((name, node["hasVariant"], None, node))
        if isinstance(node.get("children"), list) and node["children"]:
            children = node["children"]
            _ambiguous(all(isinstance(c, dict) for c in children))
            found.append((node.get("name", children[0].get("name")), children, None, node))
        offers = node.get("offers")
        if page.big_cartel and node.get("@type") == "Product" and isinstance(offers, list) and len(offers) > 1:
            found.append((name, offers, None, node))
    for context in page.contexts:
        try:
            _ambiguous(len(context) <= 256 * 1024)
            product = json.loads(context, object_pairs_hook=unique_pairs, parse_float=str)["product"]
            rows = product["variants"]
        except VerificationError:
            raise
        except (ValueError, KeyError, TypeError):
            continue  # Not an option list. The page's own typed offer is still checked as before.
        if isinstance(rows, list) and len(rows) > 1:
            found.append((product.get("title"), rows, "attributes", None))
    if not found:
        return None
    _ambiguous(len(found) == 1)
    name, rows, features, node = found[0]
    if not _shown(name):
        raise VerificationError("product_metadata_invalid")
    _ambiguous(0 < len(rows) <= LIMIT and all(isinstance(row, dict) for row in rows))
    ids = {}
    for row in rows:
        sku = exact_sku(row.get("sku"))
        # A UUID turns on further page evidence while the page is parsed. Such an option needs its own read.
        _ambiguous(valid_item_id(sku) and sku not in ids and not _UUID.fullmatch(sku))
        labels = (row.get(features) or {}) if features else {k: row.get(k) for k in _FEATURES}
        _ambiguous(isinstance(labels, dict))
        ids[sku] = _labels(labels)
    if node is not None and len(rows) > 1:  # A context row has a closed set of fields, checked by its exact read.
        _varies_by(node, rows)
        if rows is node.get("offers"):
            _alike(rows, _OFFER)
        else:
            _alike(rows, _ROW)
            try:
                _alike([page.graph._resolve(row.get("offers")) for row in rows], _OFFER)
            except _ERRORS:
                raise VerificationError("product_ambiguous") from None
    return _shown(name), ids


def _bounded(page, copies):
    """Whether `copies` copies of the parsed page stay within MAX_WORK."""
    left, stack, seen = MAX_WORK // copies, [vars(page)], set()
    while stack:
        item = stack.pop()
        left -= 1
        if left < 0:
            return False
        if isinstance(item, (dict, list, tuple, set, frozenset)):
            if id(item) in seen:
                continue
            seen.add(id(item))
            left -= len(item)
            stack.extend(item.values() if isinstance(item, dict) else item)
        elif hasattr(item, "__dict__") and not isinstance(item, type) and id(item) not in seen:
            seen.add(id(item))
            stack.append(vars(item))
    return True


def from_page(page):
    """The page's whole option list, its one item when it lists only one, or None when it lists no options.
    A list with one unproved entry is no list."""
    listed = _listed(page)
    if listed is None:
        return None
    name, ids = listed
    _ambiguous(_bounded(page, len(ids)))
    # One listed option beside an open choice in the store's own form is the default, not the buyer's pick.
    _ambiguous(len(ids) > 1 or not page.options.asks(None))
    variants, brands, parents = [], [], set()
    for sku, labels in ids.items():
        # `extract` narrows the page's own graph to the ID asked for: each option reads its own copy.
        one = copy.deepcopy(page)
        one.wanted = sku
        try:
            facts = one.extract().validate(sku)
        except _ERRORS:
            raise VerificationError("product_ambiguous") from None
        if len(ids) == 1:
            return facts
        _ambiguous(all(alias.split("?")[0] == page.url for alias in facts.aliases))
        # Grouped items have no parent of their own: each one's product ID is itself.
        parents.add(None if facts.product_id == sku else facts.product_id)
        brands.extend(b for b in facts.brands if b not in brands)
        variants.append({"variant_id": sku, "variant_title": _title(facts.title, name), "options": labels,
                         "unit_price_minor": facts.minor, "currency": "USD", "available": facts.available})
    _ambiguous(len(parents) == 1)
    return Choices(name, told_apart(variants), tuple(brands), parents.pop())

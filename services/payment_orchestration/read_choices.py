"""The options a product page or catalog lists, for the buyer to pick from. Browsing evidence only.

A link without an item ID may name a product that has several. The reader then answers with the whole list, never
with the store's default. Every listed option passed the same exact-ID checks as a read that names it, and
prepare still proves the buyer's pick from scratch.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
import json
import re

from services.payment_orchestration.storefront_contract import VerificationError, unique_pairs, valid_item_id
from services.payment_orchestration.storefront_metadata import exact_sku

#: The most options one answer carries: the live reader's own page size and the gateway's limit.
LIMIT = 50
_FEATURES = ("color", "size", "material", "pattern")
_UUID = re.compile(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}", re.I)


@dataclass(frozen=True)
class Choices:
    title: str
    variants: tuple
    brands: tuple = ()
    product_id: str | None = None
    cached_at: int | None = None
    # The seller check reads these on every observation. A list names no single item and no alternate route.
    item: None = None
    catalog_host: None = None
    aliases: tuple = ()
    additional_ids: tuple = ()


def _ambiguous(ok):
    if not ok:
        raise VerificationError("product_ambiguous")


def _labels(row):
    out = []
    for name, value in row.items():
        if isinstance(value, str) and 0 < len(value.strip()) <= 255 and value.strip().isprintable():
            out.append({"name": name[:1].upper() + name[1:], "value": value.strip()})
    return out


def _listed(page):
    """(product name, {id: option labels}) of the one option list on this page, or None when it has none."""
    found = []
    for node in page.graph.nodes:
        if node.get("@type") in ("Product", "ProductGroup") and isinstance(node.get("hasVariant"), list) and node["hasVariant"]:
            found.append((node.get("name"), node["hasVariant"], None))
        if isinstance(node.get("children"), list) and node["children"]:
            children = node["children"]
            _ambiguous(all(isinstance(c, dict) for c in children))
            found.append((node.get("name", children[0].get("name")), children, None))
        offers = node.get("offers")
        if page.big_cartel and node.get("@type") == "Product" and isinstance(offers, list) and len(offers) > 1:
            found.append((node.get("name"), offers, None))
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
            found.append((product.get("title"), rows, "attributes"))
    if not found:
        return None
    _ambiguous(len(found) == 1)
    name, rows, features = found[0]
    _ambiguous(isinstance(name, str) and name.strip() and 0 < len(rows) <= LIMIT)
    ids = {}
    for row in rows:
        _ambiguous(isinstance(row, dict))
        sku = exact_sku(row.get("sku"))
        # A UUID turns on further page evidence while the page is parsed. Such an option needs its own read.
        _ambiguous(valid_item_id(sku) and sku not in ids and not _UUID.fullmatch(sku))
        labels = row.get(features) if features else {k: row.get(k) for k in _FEATURES}
        ids[sku] = _labels(labels if isinstance(labels, dict) else {})
    return name.strip(), ids


def from_page(page):
    """The page's whole option list, its one item when it lists only one, or None when it lists no options.
    A list with one unproved entry is no list."""
    listed = _listed(page)
    if listed is None:
        return None
    name, ids = listed
    variants, brands, parents, seen = [], [], set(), set()
    for sku, labels in ids.items():
        # `extract` narrows the page's own graph to the ID asked for: each option reads its own copy.
        one = copy.deepcopy(page)
        one.wanted = sku
        try:
            facts = one.extract().validate(sku)
        except (ValueError, KeyError, TypeError, AttributeError, IndexError, OverflowError, RecursionError):
            raise VerificationError("product_ambiguous") from None
        if len(ids) == 1:
            return facts
        _ambiguous(all(alias.split("?")[0] == page.url for alias in facts.aliases))
        title = facts.title.removeprefix(name).strip(" -–—|:/,") if facts.title != name else ""
        key = (title.casefold(), json.dumps(labels, sort_keys=True).casefold())
        # Two options the buyer cannot tell apart are not a choice. Never ask for a SKU instead.
        _ambiguous(key not in seen and (title or labels))
        seen.add(key)
        parents.add(facts.product_id)
        brands.extend(b for b in facts.brands if b not in brands)
        variants.append({"variant_id": sku, "variant_title": title or None, "options": labels,
                         "unit_price_minor": facts.minor, "currency": "USD", "available": facts.available})
    _ambiguous(len(parents) == 1)
    return Choices(name, tuple(variants), tuple(brands), parents.pop())

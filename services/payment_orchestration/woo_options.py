"""The options of a WooCommerce product, each proved by the store's own record of that option.

Read from WooCommerce 10.0, 10.4 and trunk on 2026-12-23 (`src/StoreApi`, `CheckoutLink.php`, `CartController.php`,
and `VariationMatcher.php`, new in 11.4):

- A product with options is `type: variable`. Its `variations` name the options that the shop's page offers and its
  `attributes` print the choices. Its brands count for its options too. An import can also write them on an option.
- An option is a `type: variation` record with its own ID, price and stock. Its `permalink` is the product's address
  and one `attribute_...` field for each of its choices, written from the option itself.
- The product keeps a cached copy of those choices, which can outlive a change to the option. It never decides what an
  option is. It has to agree only where the permalink leaves a doubt (`Parent.copy`).
- An option keeps a choice that the shop has since deleted, and its permalink still states it.
- A choice left at "any" is missing from the permalink. The store's checkout link takes an option's ID and nothing
  more, and the store refuses an option with an open choice there. So do we. One that states every choice can always
  be added by its ID, whatever the product's other options cover.
- An option can share its product's name in an address (`slug`), so a lookup by that name can answer both.

Pure. The callers read the store, check the seller and compare the price.
"""
from __future__ import annotations

from dataclasses import dataclass
import html
import json
import re
from urllib.parse import parse_qsl

from services.payment_orchestration import read_choices
from services.payment_orchestration.storefront_contract import VerificationError, native_id, unique_pairs
from services.woo_checkout_link_preflight import read_product

API = "/wp-json/wc/store/v1/products"
#: The store's largest page. Options that its page hides count here too, so an offered one can be missing: refused.
_PAGE = 100
#: Everything `option` reads. Descriptions and pictures of fifty options would pass the size limit of one answer.
_FIELDS = ("id,parent,type,permalink,brands,prices,is_purchasable,is_in_stock,is_on_backorder,is_password_protected,"
           "has_options,variations,sold_individually,add_to_cart")


def _require(ok, code="product_metadata_invalid"):
    if not ok:
        raise VerificationError(code)


@dataclass(frozen=True)
class Parent:
    item: str
    #: As the store wrote it. The callers print it by their own rules.
    name: str
    #: The permalink's field: (the choice's printed name, {the store's word for a value: its printed name}). The field
    #: is None for the one choice whose name WordPress spells in a way we cannot repeat.
    choices: dict
    #: The IDs of the options on the shop's page, in its order.
    offered: tuple
    #: The IDs of its brands. The callers check each of them.
    brands: frozenset
    #: Only with a field None: {option ID: the product's copy of that choice's value}. A choice left at "any" has none.
    copy: dict
    #: Whether that choice is one that the shop's products share. The names of those fields start with `attribute_pa_`.
    shared: bool


@dataclass(frozen=True)
class Option:
    item: str
    #: ({"name": "Size", "value": "Small"}, ...)
    choices: tuple
    #: Zero when the store states no price.
    minor: int
    sold_out: bool
    available: bool

    @property
    def title(self) -> str:
        return " / ".join(c["value"] for c in self.choices)


def named(raw: bytes) -> dict:
    """The one product that a lookup by the link's name found, never an option that shares the name."""
    rows = json.loads(raw, object_pairs_hook=unique_pairs)
    _require(isinstance(rows, list), "product_ambiguous")
    _require(all(isinstance(row, dict) for row in rows))
    products = [row for row in rows if row.get("type") != "variation"]
    _require(len(products) == 1, "product_ambiguous")
    return products[0]


def listing_path(parent: Parent) -> str:
    return f"{API}?type=variation&parent={parent.item}&per_page={_PAGE}&_fields={_FIELDS}"


def _field(attribute: dict) -> str | None:
    """The permalink field for a choice, or None when WordPress spells its name in a way we cannot repeat: that depends
    on the shop's language (`remove_accents`)."""
    taxonomy, name = attribute.get("taxonomy"), html.unescape(attribute["name"])
    if taxonomy is not None:
        _require(isinstance(taxonomy, str) and taxonomy.startswith("pa_"), "product_ambiguous")
        return "attribute_" + taxonomy if re.fullmatch(r"[a-z0-9_-]+", taxonomy) else None
    # WordPress sanitize_title() for plain ASCII.
    if not name.isascii() or re.search(r"[%<>]|&.+?;", name):
        return None
    slug = re.sub(r"[^a-z0-9 _-]", "", re.sub(r"[/.]", "-", re.sub(r"\s+", " ", name.lower())))
    slug = re.sub(r"-+", "-", slug.replace(" ", "-")).strip("-")
    return "attribute_" + slug if slug else None


def _printed(value: object) -> str:
    text = read_choices._shown(html.unescape(value) if isinstance(value, str) else value)
    _require(text, "product_ambiguous")
    return text


def _brands(doc: dict) -> frozenset:
    return frozenset(brand["id"] for brand in doc.get("brands") or ())


def permits_one_unit(doc: dict, *, variable=False) -> bool:
    # The parent advertises choices, not the selected line. Its limits are vetoes
    # when present. The actual item must supply both bounds, even for older stores
    # that omit multiple_of. A multiple is a divisor of the quantity, not an offset.
    limits = doc.get("add_to_cart", {})
    if not isinstance(limits, dict):
        return False
    default = 1 if variable else None
    minimum, maximum = limits.get("minimum", default), limits.get("maximum", default)
    multiple = limits.get("multiple_of", 1)
    return (type(minimum) is int and minimum == 1 and type(maximum) is int and maximum >= 1
            and type(multiple) is int and multiple == 1)


def parent(doc: dict, url: str) -> Parent:
    """The product at this address and the choices it offers."""
    pid = doc.get("id")
    _require(type(pid) is int and native_id(str(pid)))
    _require(doc["permalink"].rstrip("/") == url.rstrip("/"), "product_url_mismatch")
    _require(doc.get("type") == "variable" and not doc.get("parent")
             and doc.get("is_password_protected", False) is False
             and isinstance(doc["name"], str) and isinstance(doc["variations"], list))
    if doc.get("is_in_stock") is False or doc.get("is_on_backorder") is True:
        raise VerificationError("out_of_stock")
    _require(doc.get("is_in_stock", True) is True and doc.get("is_on_backorder", False) is False
             and doc.get("is_purchasable", True) is True and permits_one_unit(doc, variable=True))
    choices, shared = {}, False
    for attribute in doc["attributes"]:
        if attribute.get("has_variations") is not True:
            continue
        field, name = _field(attribute), _printed(attribute["name"])
        shared = shared or field is None and attribute.get("taxonomy") is not None
        values = {}
        for term in attribute["terms"]:
            _require(isinstance(term["slug"], str) and term["slug"] and term["slug"] not in values, "product_ambiguous")
            values[term["slug"]] = _printed(term["name"])
        _require(field not in choices and name not in [n for n, _ in choices.values()], "product_ambiguous")
        choices[field] = (name, values)
    ids = [row["id"] for row in doc["variations"]]
    _require(all(type(i) is int and native_id(str(i)) for i in ids))
    _require(choices and ids and len(set(ids)) == len(ids), "product_ambiguous")
    copy = {}
    if None in choices:
        copy = {str(row["id"]): [a["value"] for a in row["attributes"] if _printed(a["name"]) == choices[None][0]]
                for row in doc["variations"]}
    return Parent(str(pid), doc["name"], choices, tuple(str(i) for i in ids), _brands(doc), copy,
                  shared)


def parent_id(doc: dict, item: str, url: str) -> str:
    """The product that an option's record names, before that product is read."""
    _require(type(doc.get("id")) is int and str(doc["id"]) == item, "variant_mismatch")
    _require(doc["permalink"].partition("?")[0].rstrip("/") == url.rstrip("/"), "product_url_mismatch")
    _require(type(doc.get("parent")) is int and native_id(str(doc["parent"])))
    return str(doc["parent"])


def option(doc: dict, whole: Parent, url: str) -> Option:
    """What this option is and costs, from its own record."""
    item = str(doc["id"])
    _require(parent_id(doc, item, url) == whole.item and doc.get("type") == "variation", "variant_mismatch")
    fact, problem = read_product(doc, item)
    _require(not problem and fact and doc.get("is_password_protected", False) is False
             and doc.get("has_options", False) is False and not doc.get("variations"))
    # The seller checks read the product's brands. One that only the option states would go unchecked.
    _require(_brands(doc) <= whole.brands, "product_ambiguous")
    _require(fact["currency"] == "USD" and doc["prices"]["currency_minor_unit"] in (2, 3, 4)
             and doc["prices"].get("price_range") is None, "price_unverified")
    query = doc["permalink"].partition("?")[2]
    pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True) if query else []
    words = dict(pairs)
    if None in whole.choices:
        # The one name we cannot repeat belongs to the one field that no other choice has. That field could also be a
        # deleted choice beside one left at "any", so it has to be of the same kind, and the product's copy has to state
        # the same value. The copy has only the options on the shop's page. The others are refused below.
        other = [field for field in words if field not in whole.choices]
        _require(len(other) == 1 and other[0].startswith("attribute_")
                 and other[0].startswith("attribute_pa_") == whole.shared, "product_ambiguous")
        words[None] = words.pop(other[0])
        _require(item not in whole.offered or whole.copy.get(item) == [words[None]], "product_ambiguous")
    # Every choice the product has, each once, and nothing else. A missing one is a choice left at "any".
    _require(len(words) == len(pairs) and set(words) == set(whole.choices), "product_ambiguous")
    choices = []
    for field, (name, values) in whole.choices.items():
        _require(words[field] in values, "product_ambiguous")
        choices.append({"name": name, "value": values[words[field]]})
    sold_out = not fact["in_stock"] or doc.get("is_on_backorder", False) is not False
    # Not on the shop's page: hidden for being sold out, or by the shop.
    _require(item in whole.offered, "out_of_stock" if sold_out else "variant_mismatch")
    return Option(item, tuple(choices), fact["price_minor"], sold_out,
                  not sold_out and fact["purchasable"] and fact["price_minor"] > 0
                  and permits_one_unit(doc))


def listing(raw: bytes, whole: Parent, url: str) -> tuple:
    """Every option that the shop's page offers, for the buyer to pick from. One unproved option and there is no list."""
    _require(len(whole.offered) <= read_choices.LIMIT, "product_ambiguous")
    rows = json.loads(raw, object_pairs_hook=unique_pairs)
    _require(isinstance(rows, list) and all(isinstance(row, dict) for row in rows))
    records = {str(row["id"]): row for row in rows}
    _require(len(records) == len(rows), "product_ambiguous")
    variants = []
    for item in whole.offered:
        _require(item in records, "product_ambiguous")
        one = option(records[item], whole, url)
        if not one.minor:
            # The shop's page leaves out an option without a price. A free one cannot be paid for.
            _require(records[item]["is_purchasable"] is False, "price_unverified")
            continue
        variants.append({"variant_id": item, "variant_title": one.title, "options": [dict(c) for c in one.choices],
                         "unit_price_minor": one.minor, "currency": "USD", "available": one.available})
    _require(variants, "product_ambiguous")
    return read_choices.told_apart(variants)

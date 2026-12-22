"""What a storefront's own listing said about its options, kept beside a seed's variants.

WHY. A Shopify `/products.json` product names every option axis and gives every variant's value on
each. The seed's `variants[].options` keeps ONE axis (`option1`), because that is what the PDP picker
renders (ingestion._drop_options_that_do_not_distinguish). So a shirt sold by Color and Size is stored
without its sizes and without the fact that sizes exist, and no reader can prove which variant a
buyer's "black, medium" names. This block keeps the listing's own answer and changes no existing field.

STORED at `seed_data[OPTION_EVIDENCE_KEY]`:

    {"source": "storefront_products_json",
     "options": [{"name": "Color", "values": ["Black", "Red"]}, {"name": "Size", "values": ["S", "M"]}],
     "variants": {"41000000000001": ["Black", "S"], ...},     # by merchant variant id, in options order
     "all_values_seen": true}                                 # every value the shop lists is on a variant

`options: []` means the shop sells the product without options.

NO COUNT, ON PURPOSE. The feed states no variant total and no end marker, and the length of the list we
were sent establishes neither (docs/catalog-variant-observation.md). `all_values_seen: false` proves
that variants are missing; `true` does not prove that none are. The block says what each listed variant
is. It never says there are no others.

ALL OR NOTHING. One unreadable axis, value or id and there is no block: a partial one would read as a
product with fewer options than it has.

READERS must match `variants` against the seed's CURRENT variant ids. Other writers replace a seed's
variants without knowing about this block, and an id that is missing here has no evidence.
"""

from __future__ import annotations

import os
import unicodedata
from typing import Any, Dict, Iterable, List, Optional

OPTION_EVIDENCE_KEY = "option_evidence"
OPTION_EVIDENCE_SOURCE = "storefront_products_json"

#: DEFAULT OFF. Read by each runner from its own environment, like ingestion.STRUCTURED_GALLERY_FLAG.
#: Off, every record and seed is byte-identical to what it was.
OPTION_EVIDENCE_FLAG = "CRAWL_OPTION_EVIDENCE_ENABLED"

MAX_AXES = 3          # Shopify's own limit: option1..option3
MAX_VARIANTS = 100    # what a seed keeps (ingestion.MAX_SEED_VARIANTS) and a coverage reader accepts
MAX_LABEL = 128       # the gateway's limit for an option name or value


def option_evidence_enabled() -> bool:
    return os.getenv(OPTION_EVIDENCE_FLAG, "").strip().lower() in {"1", "true", "yes", "on"}


def _label(value: Any) -> Optional[str]:
    """The label as the shop wrote it, trimmed. None for anything that is not one, including text that
    jsonb refuses (NUL, a lone surrogate): that would fail the whole seed row, not just this block."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > MAX_LABEL or any(unicodedata.category(c) in {"Cc", "Cs"} for c in text):
        return None
    return text


def _variant_id(value: Any) -> Optional[str]:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    text = str(value).strip()
    return text if text.isascii() and text.isdigit() and int(text) > 0 else None


def _is_optionless(names: List[str], rows: List[List[str]]) -> bool:
    """Shopify's stand-in for "no options": one axis called Title with the one value Default Title."""
    return ([n.lower() for n in names] == ["title"] and len(rows) == 1
            and rows[0][0].lower() == "default title")


def option_evidence_from_shopify_product(product: Any) -> Optional[Dict[str, Any]]:
    """The block for one UNFOLDED `/products.json` product, or None when any part of it is unreadable.

    Never pass a product the shade fold built: its variants come from several listings, so no single
    listing's options or count describes them.
    """
    if not isinstance(product, dict):
        return None
    axes, variants = product.get("options"), product.get("variants")
    if not isinstance(axes, list) or not 1 <= len(axes) <= MAX_AXES:
        return None
    if not isinstance(variants, list) or not 1 <= len(variants) <= MAX_VARIANTS:
        return None

    names: List[str] = []
    for index, axis in enumerate(axes):
        name = _label(axis.get("name")) if isinstance(axis, dict) else None
        # option1 is the axis at position 1. An axis list in another order would label every value wrong.
        if name is None or axis.get("position", index + 1) != index + 1:
            return None
        names.append(name)
    if len({n.casefold() for n in names}) != len(names):
        return None

    rows: Dict[str, List[str]] = {}
    for variant in variants:
        if not isinstance(variant, dict):
            return None
        vid = _variant_id(variant.get("id"))
        values = [_label(variant.get(f"option{i}")) for i in range(1, len(names) + 1)]
        # A value on an axis the product does not name: the product's own list is not the whole story.
        extra = [variant.get(f"option{i}") for i in range(len(names) + 1, MAX_AXES + 1)]
        if vid is None or vid in rows or None in values or any(e not in (None, "") for e in extra):
            return None
        rows[vid] = values
    if len({tuple(v) for v in rows.values()}) != len(rows):
        return None

    all_values_seen = True
    options: List[Dict[str, Any]] = []
    for i, name in enumerate(names):
        carried = list(dict.fromkeys(v[i] for v in rows.values()))
        listed = axes[i].get("values")
        if not isinstance(listed, list) or {_label(v) for v in listed} != set(carried):
            all_values_seen = False
        options.append({"name": name, "values": carried})

    if _is_optionless(names, list(rows.values())):
        options, rows = [], {vid: [] for vid in rows}
    return {
        "source": OPTION_EVIDENCE_SOURCE,
        "options": options,
        "variants": rows,
        "all_values_seen": all_values_seen,
    }


def valid_option_evidence(raw: Any) -> Optional[Dict[str, Any]]:
    """A block read back from a record or a row, rebuilt from its known keys; None when it is not one."""
    if not isinstance(raw, dict) or raw.get("source") != OPTION_EVIDENCE_SOURCE:
        return None
    options, variants = raw.get("options"), raw.get("variants")
    if not isinstance(options, list) or len(options) > MAX_AXES:
        return None
    if not isinstance(variants, dict) or not 1 <= len(variants) <= MAX_VARIANTS:
        return None
    names = [_label(o.get("name")) if isinstance(o, dict) else None for o in options]
    if None in names or len({n.casefold() for n in names}) != len(names):
        return None
    rows: Dict[str, List[str]] = {}
    for vid, values in variants.items():
        if _variant_id(vid) != vid or not isinstance(values, list) or len(values) != len(names):
            return None
        rows[vid] = [_label(v) for v in values]
        if None in rows[vid]:
            return None
    if len({tuple(v) for v in rows.values()}) != len(rows):
        return None
    # Compared as sets: jsonb does not keep the order of `variants`, only of the value lists.
    for i, option in enumerate(options):
        listed = [_label(v) for v in option["values"]] if isinstance(option.get("values"), list) else []
        if None in listed or len(set(listed)) != len(listed) or set(listed) != {v[i] for v in rows.values()}:
            return None
    if not isinstance(raw.get("all_values_seen"), bool):
        return None
    return {
        "source": OPTION_EVIDENCE_SOURCE,
        "options": [{"name": o["name"], "values": list(o["values"])} for o in options],
        "variants": rows,
        "all_values_seen": raw["all_values_seen"],
    }


def option_evidence_for_seed(raw: Any, seed_variant_ids: Iterable[Any]) -> Optional[Dict[str, Any]]:
    """The block to store on a seed that keeps these variants: only when it describes every one."""
    evidence = valid_option_evidence(raw)
    ids = [str(v) for v in seed_variant_ids]
    if evidence is None or not ids or any(i not in evidence["variants"] for i in ids):
        return None
    return evidence

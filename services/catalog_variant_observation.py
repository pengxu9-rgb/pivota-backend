"""Carry only observable sibling coverage through the search projection.

A seed may be folded from several listings. A response timestamp, the length
of a projected array and generated SKUs provide no evidence of completeness.
"""

from __future__ import annotations

import hashlib
import json
import re

from services.seed_variant_options import seed_variant_options_as_mapping


def _has_end(source: dict, size: int) -> bool:
    count = source.get("variant_count")
    if "variant_count" in source and (type(count) is not int or count != size):
        return False
    if "variants_page_info" not in source:
        return count == size
    page = source["variants_page_info"]
    return (
        isinstance(page, dict)
        and page.get("has_next_page") is False
        and page.get("has_previous_page") is False
        and page.get("next_cursor") is None
        and page.get("previous_cursor") is None
    )


def project_variant_observation(product: dict, source: dict, rows: list) -> None:
    """Annotate a new result, never stored data. Never transmit source tokens."""
    variants = product.get("variants")
    if not isinstance(variants, list) or not isinstance(rows, list) or not rows:
        return
    if len(rows) > 100 or len(rows) != len(variants):
        product["variants_incomplete"] = True
        return
    if not isinstance(source, dict):
        return
    if "variant_count" not in source and "variants_page_info" not in source:
        return
    if (source.get("variants_incomplete") or not _has_end(source, len(rows))
            or source.get("complete") is False or source.get("coherent") is False):
        product["variants_incomplete"] = True
        return
    snapshot = source.get("snapshot_id")
    if not isinstance(snapshot, str) or not snapshot.strip() or len(snapshot) > 256:
        return
    identities: set[str] = set()
    for raw, public in zip(rows, variants):
        if not isinstance(raw, dict) or raw.get("snapshot_id") != snapshot:
            product["variants_incomplete"] = True
            return
        identity = raw.get("variant_id") or raw.get("id")
        options = raw.get("options")
        if not isinstance(options, (list, dict)) or not 1 <= len(options) <= 8:
            product["variants_incomplete"] = True
            return
        mapped = seed_variant_options_as_mapping(options)
        if (
            not isinstance(identity, str) or not re.fullmatch(r"[a-zA-Z0-9._:-]{1,160}", identity)
            or identity in identities or identity != public.get("variant_id")
            or raw.get("id", identity) != identity
            or raw.get("product_id", product.get("product_id")) != product.get("product_id")
            or raw.get("merchant_id", product.get("merchant_id")) != product.get("merchant_id")
            or raw.get("url_source")
            or len(options) != len(public.get("options") or {})
            or mapped != seed_variant_options_as_mapping(public.get("options"))
            or len(mapped) != len(options)
        ):
            product["variants_incomplete"] = True
            return
        identities.add(identity)
    # Scope the opaque correlation value to one listing and its observed
    # membership. A digest is only a comparison key, never a credential.
    scope = [product.get(k) for k in ("platform", "merchant_id", "external_seed_id", "product_id", "currency")]
    if not all(v is None or isinstance(v, (str, int)) for v in scope):
        return
    token = hashlib.sha256(json.dumps([scope, snapshot, sorted(identities)]).encode()).hexdigest()
    product["snapshot_id"] = token
    product["variant_count"] = len(variants)  # exact source count or explicitly exhausted page above
    product["variants"] = [dict(v, snapshot_id=token) for v in variants]


def canonical_observation(product: dict, normalized: list) -> dict:
    """Recheck v1 membership at the v2 boundary, including connected catalog rows."""
    partial = {"variants_incomplete": True}
    raw = product.get("variants")
    if product.get("variants_incomplete"):
        return partial
    if not isinstance(raw, list) or not raw:
        return {}
    if len(raw) != len(normalized) or len(raw) > 100:
        return partial
    # Connected products may carry the upstream report in platform metadata.
    source = product if product.get("source") == "external_seed" else product.get("platform_metadata")
    if not isinstance(source, dict) or not ("variant_count" in source or "variants_page_info" in source):
        return {}
    if "snapshot_id" not in source and _has_end(source, len(raw)):
        return {}
    rows = []
    for v, result in zip(raw, normalized):
        if not isinstance(v, dict):
            return partial
        item = dict(v)
        if source is product:
            # The external builder prefixes id but leaves variant_id unchanged.
            if v.get("id") == f"{product.get('product_id')}:{v.get('variant_id')}":
                item.pop("id")
        elif isinstance(v.get("platform_metadata"), dict):
            item["snapshot_id"] = v["platform_metadata"].get("snapshot_id")
        if not isinstance(v.get("options"), (dict, list)) or len(v["options"]) > 8:
            return partial
        options = seed_variant_options_as_mapping(v["options"])
        selected = result["variant_attributes"].get("selected_options")
        if selected is not None and (
            len(selected) != len(options) or seed_variant_options_as_mapping(selected) != options
        ):
            return partial
        rows.append(item)
    copy = {**product, "variants": raw}
    project_variant_observation(copy, source, rows)
    if copy.get("variants_incomplete"):
        return partial
    if copy.get("variants") is raw:
        return {}
    for variant, observed in zip(normalized, copy["variants"]):
        variant["snapshot_id"] = observed["snapshot_id"]
        variant["variant_attributes"]["selected_options"] = [
            {"name": name, "value": value}
            for name, value in seed_variant_options_as_mapping(observed["options"]).items()
        ]
    return {"variant_count": copy["variant_count"], "snapshot_id": copy["snapshot_id"]}

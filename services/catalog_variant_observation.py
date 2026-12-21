"""Carry only observable sibling coverage through the search projection.

A seed may be folded from several listings. A response timestamp, the length
of a projected array and generated SKUs provide no evidence of completeness.
"""

from __future__ import annotations

import hashlib
import json
import re

from services.seed_variant_options import seed_variant_options_as_mapping


_IDENTITY = re.compile(r"(?:[a-zA-Z0-9._:-]{1,160}|gid://shopify/ProductVariant/[1-9][0-9]{0,19})")


def public_seed_data(data):
    """Do not forward provider revisions in nested legacy attachments."""
    if isinstance(data, dict):
        return {key: public_seed_data(value) for key, value in data.items() if key != "snapshot_id"}
    if isinstance(data, list):
        return [public_seed_data(value) for value in data]
    return data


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
    if not isinstance(source, dict) or not ("variant_count" in source or "variants_page_info" in source):
        return
    if len(rows) > 100 or len(rows) != len(variants):
        product["variants_incomplete"] = True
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
        if options is None and len(rows) == 1:
            options = {}
        if not isinstance(options, (list, dict)) or len(options) > 8 or (not options and len(rows) != 1):
            product["variants_incomplete"] = True
            return
        mapped = seed_variant_options_as_mapping(options)
        if (
            not isinstance(identity, str) or not _IDENTITY.fullmatch(identity)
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
    # An unreported listing stays unknown even if the display projection is capped.
    # Connected products may carry the upstream report in platform metadata.
    source = product if product.get("source") == "external_seed" else product.get("platform_metadata")
    if not isinstance(source, dict) or not ("variant_count" in source or "variants_page_info" in source):
        return {}
    if len(raw) != len(normalized) or len(raw) > 100:
        return partial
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
        if v.get("options") is None and len(raw) == 1:
            item["options"] = {}
        if not isinstance(item.get("options"), (dict, list)) or len(item["options"]) > 8:
            return partial
        options = seed_variant_options_as_mapping(item["options"])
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
        if not observed.get("options"):
            continue
        variant["variant_attributes"]["selected_options"] = [
            {"name": name, "value": value}
            for name, value in seed_variant_options_as_mapping(observed["options"]).items()
        ]
    return {"variant_count": copy["variant_count"], "snapshot_id": copy["snapshot_id"]}


def retain_listing_observation(product, source: dict) -> None:
    """Record an intact, counted, single response at the adapter boundary only.

    Never call on persisted or combined rows. A response digest is scoped to
    membership and option values. It cannot replace the provider's end signal.
    """
    raw = source.get("variants")
    rows = product.variants
    if not isinstance(raw, list) or not rows or len(raw) != len(rows) or len(rows) > 100:
        return
    if (not _has_end(source, len(rows)) or source.get("variants_incomplete")
            or source.get("complete") is False or source.get("coherent") is False
            or str(source.get("id")) != product.id or product.id in ("", "None")):
        return
    revision = source.get("snapshot_id")
    if "snapshot_id" in source and (not isinstance(revision, str) or not revision.strip() or len(revision) > 256):
        return
    identities = set()
    members = []
    for item, row in zip(raw, rows):
        if (not isinstance(item, dict) or not row.options or len(row.options) > 8
                or not _IDENTITY.fullmatch(row.id)
                or row.id in identities or item.get("id") is None or str(item["id"]) != row.id
                or str(item.get("variant_id", row.id)) != row.id
                or str(item.get("product_id", product.id)) != product.id
                or str(item.get("parent_id", product.id)) != product.id
                or item.get("merchant_id", product.merchant_id) != product.merchant_id
                or item.get("url_source") or item.get("own_listing_url")
                or item.get("snapshot_id") != revision
                or ("snapshot_id" in item) != ("snapshot_id" in source)
                or len({k.strip().casefold() for k in row.options}) != len(row.options)
                or any(not k.strip() or not v.strip() for k, v in row.options.items())):
            return
        identities.add(row.id)
        members.append([row.id, sorted(row.options.items())])
    scope = [product.platform, product.merchant_id, product.id, product.currency, revision, members]
    token = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
    product.platform_metadata = {**(product.platform_metadata or {}), "snapshot_id": token, "variant_count": len(rows)}
    for row in rows:
        row.platform_metadata = {**(row.platform_metadata or {}), "snapshot_id": token}

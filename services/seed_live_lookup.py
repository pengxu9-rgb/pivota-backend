"""What a live store read of one search listing needs: its options' variant numbers and its currency.

Search withholds the price and stock of a listing nobody has checked for 7 days, and sends it without options
(routes/agent_api `_build_external_seed_product`). The caller was meant to ask the store, and could not: no variant
number, no page. offers.resolve already sends one (`requires_live_verification.lookup_variant_id`); this is the same
for a search. Nothing here is a commerce fact: no price, no stock. The page is added by routes/agent_v2, where the
seller exclusion check is.
"""
from __future__ import annotations

import os
import re
import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

from services.external_referral_readiness import EXTERNAL_REFERRAL_AGE_ONLY_ANOMALIES
from services.handover_variant_identity import (
    CLAIM_VARIANT_ID_KEYS, stored_entry_claimed_variant_ids, url_named_variant_id,
)

LIVE_LOOKUP_FLAG = "SEARCH_LIVE_LOOKUP_ENABLED"  # default off: no block is built or sent
LIVE_LOOKUP_KEY = "live_lookup"
MAX_OPTIONS = 10  # what one merchant catalog lookup answers
_HOST_LABEL_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*\.[a-z]{2,}$"
)
_SHOPIFY_PRODUCT_PATH_RE = re.compile(
    r"^(?:/([a-z]{2})(?:-([a-z]{2}|[a-z]{4}))?)?(?:/collections/[^/]+)?/products/([^/]+?)(?:\.json|\.js)?/?$",
    re.IGNORECASE,
)


def bare_shop_host(raw: Any) -> Optional[str]:
    """Valid lowercase storefront host with at most one leading `www.` removed, or None."""
    host = str(raw or "").strip().lower()
    if not _HOST_LABEL_RE.fullmatch(host):
        return None
    stripped = host[4:] if host.startswith("www.") else host
    return stripped if _HOST_LABEL_RE.fullmatch(stripped) else None


def _normalize_product_handle(raw: Any) -> Optional[str]:
    """Mirror PIVOTA-Agent ucpLiveOfferRead.normalizeProductHandle and a2a_door_live_proof.normalize_handle."""
    if not isinstance(raw, str):
        return None
    try:
        handle = unquote(raw.strip(), errors="strict")
    except UnicodeDecodeError:
        return None
    handle = unicodedata.normalize("NFC", handle).lower()
    if not handle:
        return None
    for idx, ch in enumerate(handle):
        cat = unicodedata.category(ch)
        if cat[0] in ("L", "N"):
            continue
        if idx > 0 and (cat[0] == "M" or ch in "-_"):
            continue
        return None
    return handle


def _product_handle_and_country(path: str) -> Tuple[Optional[str], Optional[str]]:
    match = _SHOPIFY_PRODUCT_PATH_RE.fullmatch(path or "")
    if not match:
        return None, None
    handle = _normalize_product_handle(match.group(3))
    if not handle:
        return None, None
    subtag = match.group(2)
    country = subtag.upper() if subtag and len(subtag) == 2 else None
    return handle, country


def live_lookup_enabled() -> bool:
    return str(os.getenv(LIVE_LOOKUP_FLAG) or "").strip().lower() in {"1", "true", "yes", "on"}


def overdue_only(reasons: Iterable[Any]) -> bool:
    """Every reason says only that nobody looked recently. A wrong market, currency or option is not that."""
    return set(reasons or ()) <= EXTERNAL_REFERRAL_AGE_ONLY_ANOMALIES


def live_lookup_variant_id(entry: Any) -> Optional[str]:
    """The ONE merchant variant id a stored seed entry CLAIMS (variant_id, variantId, id,
    shopify_variant_id, source_variant_id -- a JSON-LD @id's `?variant=N` included -- plus its own
    `url`'s `variant=`), or None when it claims none or several. Never `sku`: on this corpus an
    8+-digit sku is routinely a barcode, which would either name a wrong id or make a real one
    ambiguous (review of #2629)."""
    if not isinstance(entry, dict):
        return None
    ids = set(stored_entry_claimed_variant_ids(entry))
    named = url_named_variant_id(entry.get("url"))
    if named:
        ids.add(named)
    ids = sorted(i for i in ids if i.isdigit())
    return ids[0] if len(ids) == 1 else None


def live_lookup_for_search(
    seed_variants: List[Dict[str, Any]], *, currency: Any, reasons: Iterable[Any]
) -> Optional[Dict[str, Any]]:
    """Every option or none: a read that leaves one out would let the stored list choose for the buyer."""
    if not overdue_only(reasons) or not 1 <= len(seed_variants) <= MAX_OPTIONS:
        return None
    options = [
        {"lookup_variant_id": live_lookup_variant_id(v), "title": str(v.get("title") or v.get("name") or "").strip()[:128]}
        for v in seed_variants
    ]
    ids = {o["lookup_variant_id"] for o in options}
    if None in ids or len(ids) != len(options):
        return None
    return {"currency": str(currency or "").strip().upper(), "options": options}


def referral_lookup_variant_id(
    entry: Dict[str, Any], variants: List[Dict[str, Any]], *, source_id: str,
    requested: Optional[str], page: str, merchant_domain: str,
    market: Optional[str] = None, currency: Optional[str] = None,
    listing_pages: Iterable[str] = (), snapshot: Any = None,
) -> Optional[str]:
    """Read-only identity for a fresh referral. Never infer a selection from the first option."""
    variant = live_lookup_variant_id(entry)
    if not variant or not re.fullmatch(r"[0-9]{6,20}", variant):
        return None
    # Require the published source and any explicit selector to name the
    # stored variant. A SKU or caller-supplied number alone proves nothing.
    def names(value: str) -> bool:
        return value in (variant, f"gid://shopify/ProductVariant/{variant}") or url_named_variant_id(value) == variant

    if not names(source_id) or (requested and not names(requested)):
        return None
    if not requested and len(variants) != 1:
        return None
    # Also reject a competing entry claiming this id alongside another id.
    if any(v is not entry and (variant in stored_entry_claimed_variant_ids(v)
                               or url_named_variant_id(v.get("url")) == variant) for v in variants):
        return None
    # Snapshot evidence can veto a selection, never create one. Do not treat
    # a non-numeric inventory SKU as a competing Shopify variant number.
    if snapshot is not None and not isinstance(snapshot, dict):
        return None
    options = (snapshot or {}).get("variants", [])
    if not isinstance(options, list) or (not requested and len(options) > 1):
        return None
    matched = []
    has_native_ids = False
    for option in options:
        if not isinstance(option, dict):
            return None
        claims = {key for key in stored_entry_claimed_variant_ids(option) if key.isdigit()}
        named = url_named_variant_id(option.get("url"))
        if named:
            claims.add(named)
        if not claims:
            continue
        has_native_ids = True
        if not requested or variant in claims:
            if claims != {variant}:
                return None
            matched.append(option)
    if has_native_ids and len(matched) != 1:
        return None

    selectors = {"country": market, "market": market, "currency": currency}
    expected_host = bare_shop_host(merchant_domain)
    if not expected_host:
        return None
    try:
        product = urlsplit(page)
        product_handle, product_country = _product_handle_and_country(product.path)
        if (
            product.scheme != "https"
            or product.username
            or product.password
            or product.port is not None
            or bare_shop_host(product.hostname) != expected_host
            or not product_handle
            or (product_country and (not market or product_country != market.upper()))
        ):
            return None
        # Reject a subscription, a contradictory page selector or a JSON-LD id
        # belonging to a different seller/product, even beside a valid numeric id.
        values = [page, *listing_pages, requested]
        for evidence in [entry, *matched]:
            values.extend(evidence.get(k) for k in ("url", *CLAIM_VARIANT_ID_KEYS))
        for value in values:
            raw = str(value or "").strip()
            if not raw or raw == f"gid://shopify/ProductVariant/{variant}":
                continue
            if not any(c in raw for c in "/?") and ":" not in raw:
                continue
            url = urlsplit(urljoin(page, raw))
            url_handle, url_country = _product_handle_and_country(url.path)
            if (
                url.scheme != "https"
                or url.username
                or url.password
                or url.port is not None
                or bare_shop_host(url.hostname) != expected_host
                or url_handle != product_handle
                or (url_country and (not market or url_country != market.upper()))
            ):
                return None
            query = parse_qs(url.query, keep_blank_values=True)
            for key, params in query.items():
                key = key.strip().lower()
                if key == "selling_plan" or (key == "variant" and any(v != variant for v in params)):
                    return None
                if key in selectors and any(
                    not selectors[key] or v.upper() != selectors[key].upper() for v in params
                ):
                    return None
    except ValueError:
        return None
    return variant

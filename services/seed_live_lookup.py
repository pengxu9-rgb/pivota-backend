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
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_SELECTOR_FRAGMENT_RE = re.compile(
    r"(?:^|[&#;?])(?:variant|variant_?id|selected_variant_?id|product_variant|sku|sku_?id|selling_plan(?:_id)?)\s*=",
    re.IGNORECASE,
)
_SELECTOR_ASSIGN_RE = re.compile(
    r"(?:variant|variant_?id|selected_variant_?id|product_variant|sku|sku_?id|selling_plan(?:_id)?)\s*=",
    re.IGNORECASE,
)
_FORBIDDEN_SELECTOR_PARAMS = frozenset({
    "selling_plan",
    "selling_plan_id",
    "sku",
    "sku[]",
    "sku_id",
    "skuid",
    "selected_sku",
    "selected_sku_id",
    "product_sku",
    "variant_sku",
    "variant[]",
    "variant_id",
    "variantid",
    "selected_variant",
    "selected_variant_id",
    "product_variant",
})
_EXTRA_VARIANT_KEYS = ("selected_variant_id", "lookup_variant_id", "live_lookup_variant_id", "retailer_variant_id")
_STRICT_NATIVE_VARIANT_KEYS = ("shopify_variant_id", "source_variant_id", "selected_variant_id")


def _is_restated_product_id(variant: str, product_id: Any) -> bool:
    pid = str(product_id or "").strip()
    if not variant or not pid:
        return False
    if variant == pid:
        return True
    if not variant.startswith(pid):
        return False
    return not variant[len(pid)].isalnum()


def _clean_sku_token(value: Any) -> Tuple[bool, Optional[str]]:
    """Return (valid, token). Rejects non-scalar, control chars, or URL/selector-shaped SKU values."""
    if value is None:
        return True, None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return False, None
    token = str(value).strip()
    if not token:
        return True, None
    if _CONTROL_CHAR_RE.search(token) or any(c in token for c in "/?:") or _SELECTOR_ASSIGN_RE.search(token):
        return False, None
    return True, token


def _raw_url_mentions_variant(raw: Any, variant: str) -> bool:
    text = str(raw or "").strip()
    if not text or not any(c in text for c in "/?"):
        return False
    try:
        parsed = urlsplit(text)
        query = parse_qs(parsed.query, keep_blank_values=True)
    except ValueError:
        return False
    for key, params in query.items():
        if key.strip().lower() == "variant" and any(v.strip() == variant for v in params):
            return True
    return False


def _valid_referral_url(
    raw: Any,
    *,
    base_page: str,
    expected_host: str,
    expected_handle: str,
    variant: str,
    selectors: Dict[str, Optional[str]],
    market: Optional[str],
    allow_relative: bool,
) -> bool:
    if not isinstance(raw, str):
        return False
    text = raw.strip()
    if not text or _CONTROL_CHAR_RE.search(text):
        return False
    try:
        if allow_relative:
            url = urlsplit(urljoin(base_page, text))
        else:
            url = urlsplit(text)
            if not url.scheme or not url.netloc:
                return False
        url_handle, url_country = _product_handle_and_country(url.path)
        if (
            url.scheme != "https"
            or url.username
            or url.password
            or url.port is not None
            or bare_shop_host(url.hostname) != expected_host
            or url_handle != expected_handle
            or (url_country and (not market or url_country != market.upper()))
            or _SELECTOR_FRAGMENT_RE.search(url.fragment or "")
        ):
            return False
        query = parse_qs(url.query, keep_blank_values=True)
        for raw_key, params in query.items():
            key = raw_key.strip().lower()
            if key in _FORBIDDEN_SELECTOR_PARAMS:
                return False
            if key == "variant" and (raw_key != "variant" or any(v != variant for v in params)):
                return False
            if key in selectors and any(
                not selectors[key] or v.strip().upper() != selectors[key].upper() for v in params
            ):
                return False
    except ValueError:
        return False
    return True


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
    listing_pages: Iterable[Any] = (), snapshot: Any = None,
    external_product_id: Any = None, seed_selectors: Iterable[Any] = (),
) -> Optional[str]:
    """Read-only identity for a fresh referral. Never infer a selection from the first option."""
    variant = live_lookup_variant_id(entry)
    if not variant or not re.fullmatch(r"[0-9]{6,20}", variant):
        return None
    if _is_restated_product_id(variant, external_product_id):
        return None
    gid = f"gid://shopify/ProductVariant/{variant}"
    # Require the published source and any explicit selector to name the
    # stored variant. A SKU or caller-supplied number alone proves nothing.
    def names(value: Any) -> bool:
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            return False
        text = str(value).strip()
        if not text or _CONTROL_CHAR_RE.search(text):
            return False
        return text in (variant, gid) or url_named_variant_id(text) == variant

    def looks_url_like(raw: str) -> bool:
        return bool(raw and raw != gid and (any(c in raw for c in "/?") or ":" in raw))

    if not names(source_id) or (requested is not None and str(requested).strip() != "" and not names(requested)):
        return None
    # Reject any contradictory variant/SKU claim on the chosen entry itself,
    # including non-numeric strings or URLs with competing SKU/variant selectors.
    for key in (*CLAIM_VARIANT_ID_KEYS, *_EXTRA_VARIANT_KEYS):
        raw_val = entry.get(key)
        if raw_val is not None and str(raw_val).strip() != "" and not names(raw_val):
            return None
    entry_skus = set()
    for sku_key in ("sku", "sku_id"):
        ok_sku, sku_tok = _clean_sku_token(entry.get(sku_key))
        if not ok_sku:
            return None
        if sku_tok:
            entry_skus.add(sku_tok)
    if len(entry_skus) > 1:
        return None

    if not requested and len(variants) != 1:
        return None
    # Also reject a competing entry claiming this id alongside another id.
    if any(v is not entry and (variant in stored_entry_claimed_variant_ids(v)
                               or url_named_variant_id(v.get("url")) == variant
                               or _raw_url_mentions_variant(v.get("url"), variant)) for v in variants):
        return None
    # Snapshot evidence can veto a selection, never create one. Do not treat
    # a non-numeric inventory SKU as a competing Shopify variant number.
    if snapshot is not None and not isinstance(snapshot, dict):
        return None
    options = (snapshot or {}).get("variants", [])
    if not isinstance(options, list) or (not requested and len(options) > 1):
        return None
    matched: List[Dict[str, Any]] = []
    has_native_ids = False
    for option in options:
        if not isinstance(option, dict):
            return None
        claims = {key for key in stored_entry_claimed_variant_ids(option) if key.isdigit()}
        named = url_named_variant_id(option.get("url"))
        if named:
            claims.add(named)
        mentions_target = (
            variant in claims
            or _raw_url_mentions_variant(option.get("url"), variant)
            or any(_raw_url_mentions_variant(option.get(k), variant) for k in CLAIM_VARIANT_ID_KEYS)
        )
        if claims:
            has_native_ids = True
            if not requested or mentions_target:
                if claims != {variant}:
                    return None
                matched.append(option)
        elif not requested or mentions_target:
            # Never skip a sole snapshot option or an option mentioning this variant
            # when `url_named_variant_id` returned empty due to `?sku=`, `selling_plan`,
            # or contradictory duplicate `variant=` parameters.
            matched.append(option)
    if has_native_ids and len(matched) != 1:
        return None
    if len(matched) > 1:
        return None

    for option in matched:
        for key in (*_STRICT_NATIVE_VARIANT_KEYS, *_EXTRA_VARIANT_KEYS):
            raw_val = option.get(key)
            if raw_val is not None and str(raw_val).strip() != "" and not names(raw_val):
                return None
        for key in CLAIM_VARIANT_ID_KEYS:
            raw_val = option.get(key)
            if raw_val is None:
                continue
            raw_text = str(raw_val).strip()
            if not raw_text:
                continue
            if raw_text.isdigit() or looks_url_like(raw_text) or raw_text.startswith("gid://"):
                if not names(raw_val):
                    return None
        opt_skus = set(entry_skus)
        for sku_key in ("sku", "sku_id"):
            ok_sku, sku_tok = _clean_sku_token(option.get(sku_key))
            if not ok_sku:
                return None
            if sku_tok:
                opt_skus.add(sku_tok)
        if len(opt_skus) > 1:
            return None

    # Validate top-level seed and snapshot variant selectors against `variant`.
    top_selectors: List[Any] = list(seed_selectors)
    if isinstance(snapshot, dict):
        for key in (*_STRICT_NATIVE_VARIANT_KEYS, "variant_id", "variantId", "lookup_variant_id", "live_lookup_variant_id"):
            top_selectors.append(snapshot.get(key))
        if not requested:
            top_selectors.append(snapshot.get("default_variant_id"))
    for raw_sel in top_selectors:
        if raw_sel is None or str(raw_sel).strip() == "":
            continue
        if not names(raw_sel):
            return None

    selectors = {"country": market, "market": market, "currency": currency}
    expected_host = bare_shop_host(merchant_domain)
    if not expected_host or not isinstance(page, str) or _CONTROL_CHAR_RE.search(page):
        return None
    try:
        product = urlsplit(page.strip())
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
    except ValueError:
        return None

    url_ctx = dict(
        base_page=page.strip(),
        expected_host=expected_host,
        expected_handle=product_handle,
        variant=variant,
        selectors=selectors,
        market=market,
    )
    # Absolute listing/page URLs must all be valid HTTPS URLs on the same storefront product
    # with no contradictory variant, SKU, subscription, or market/currency selectors.
    absolute_urls: List[Any] = [page, *listing_pages]
    if isinstance(snapshot, dict):
        for key in ("url", "canonical_url", "destination_url", "product_url"):
            absolute_urls.append(snapshot.get(key))
    for raw_url in absolute_urls:
        if raw_url is None:
            continue
        if not isinstance(raw_url, str):
            return None
        if not raw_url.strip():
            continue
        if not _valid_referral_url(raw_url, allow_relative=False, **url_ctx):
            return None

    # JSON-LD @id and option URLs may be relative to `page`, but must still agree on
    # seller, product handle, variant, and have no contradictory SKU/variant/selling_plan selectors.
    for evidence in [entry, *matched]:
        ev_url = evidence.get("url")
        if ev_url is not None:
            if not isinstance(ev_url, str) or (ev_url.strip() and not _valid_referral_url(ev_url, allow_relative=True, **url_ctx)):
                return None
    relative_values: List[Any] = [source_id, requested, *top_selectors]
    for evidence in [entry, *matched]:
        relative_values.extend(evidence.get(k) for k in (*CLAIM_VARIANT_ID_KEYS, *_EXTRA_VARIANT_KEYS))
    for value in relative_values:
        if value is None:
            continue
        raw = str(value).strip()
        if not raw or raw == gid:
            continue
        if not looks_url_like(raw):
            continue
        if not _valid_referral_url(raw, allow_relative=True, **url_ctx):
            return None
    return variant

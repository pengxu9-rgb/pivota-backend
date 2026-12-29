"""Agent-Observed URL Offer Ledger writer and `offers.resolve` reader.

Captures verified live `read_storefront_product` observations into the dedicated, provenance-tagged
`public.agent_observed_url_offers` table (migration 346) and serves fresh (<= 7d) offers in
`offers.resolve` by exact normalized `canonical_url` or exact validated `gtin14`.

NEVER writes to core catalog, SKU, offer, or external product tables, so
`shopify_link_evidence._known` and seller-admission writer ratchets remain completely untouched.

Switches (both default `off`, read per call, case-insensitive):
  * `STOREFRONT_READ_OFFER_INGESTION`: `off` | `on` (writer hook in `product_read.read`)
  * `OFFERS_RESOLVE_AGENT_URL_OFFERS`: `off` | `on` (reader hook in `offers.resolve`; also requires
    `OFFERS_RESOLVE_PARTNER_INPUT=on`)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from config.platform import is_sandbox
from db import agenpaz_store_verdicts
from db import agent_observed_url_offers as repo
from services import market_registry, offers_partner_input, transaction_verified_offers
from services.payment_orchestration import agenpaz_eligibility
from services.reap_webhooks import MAX_AMOUNT_MINOR, minor_to_major
from services.seller_admission import exclusion_check as sx
from services.synthetic_call import is_synthetic_call
from services.test_merchant_policy import DEMO_DOMAIN_PREFIX, static_test_merchant_ids

logger = logging.getLogger(__name__)

INGESTION_ENV = "STOREFRONT_READ_OFFER_INGESTION"
RESOLVE_ENV = "OFFERS_RESOLVE_AGENT_URL_OFFERS"
SOURCE_TYPE = "agent_url_observed"
FRESHNESS_SECONDS = repo.DEFAULT_FRESHNESS_SECONDS
IO_TIMEOUT_SECONDS = 0.15

_MAX_VARIANT_ID_LEN = 128
_MAX_SKU_LEN = 128
_MAX_PRODUCT_TITLE_LEN = 300
_MAX_VARIANT_TITLE_LEN = 255
_MAX_BRAND_LEN = 255
_MAX_PLATFORM_LEN = 64
_MAX_URL_BYTES = 2048
_SHOPIFY_VARIANT_GID_RE = re.compile(r"^gid://shopify/ProductVariant/([0-9]{1,24})\Z")
_SYNTHETIC_VARIANT_LITERALS = frozenset({"default", "null", "none", "∅"})
_SENTINEL_MERCHANT_LITERALS = frozenset({"external_seed", "external seed"})


def ingestion_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    source = os.environ if env is None else env
    return str(source.get(INGESTION_ENV) or "").strip().lower() == "on"


def resolve_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    source = os.environ if env is None else env
    return str(source.get(RESOLVE_ENV) or "").strip().lower() == "on"


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _clean_optional_text(value: Any, max_len: int) -> Optional[str]:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split()).strip()
    if not cleaned or not cleaned.isprintable():
        return None
    return cleaned[:max_len]


def _normalize_gtin14(raw: Any) -> Optional[str]:
    """Return a validated, non-restricted 14-digit GS1 barcode, or None."""
    g = offers_partner_input.gtin14_or_none(raw)
    if g is None or offers_partner_input.gtin_is_restricted(g):
        return None
    return g


def _canonical_variant_token(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or len(text) > _MAX_VARIANT_ID_LEN:
        return None
    if not text.isprintable() or any(ch.isspace() for ch in text):
        return None
    low = text.lower()
    if (
        low in _SYNTHETIC_VARIANT_LITERALS
        or low.endswith("-default")
        or low.endswith("::canonical")
    ):
        return None
    gid = _SHOPIFY_VARIANT_GID_RE.match(text)
    return gid.group(1) if gid else text


def _variants_equal(a: Any, b: Any) -> bool:
    ta = _canonical_variant_token(str(a).strip()) if a is not None else None
    tb = _canonical_variant_token(str(b).strip()) if b is not None else None
    return bool(ta and tb and ta == tb)


def _parse_listing_url_and_variant(
    raw_url: Any,
    *,
    require_https: bool = False,
    expected_store_host: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Return ``(canonical_listing_url_without_variant, url_variant_id, invalid_reason)``.

    Preserves all non-tracking listing query keys (such as ``?product_id=99``), strips ``?variant=``
    from the canonical listing key after verifying there is at most one non-empty non-synthetic
    ``variant`` query value, and refuses subscription ``selling_plan`` query URLs.
    """
    if not isinstance(raw_url, str):
        return None, None, "invalid_product_url"
    text = raw_url.strip()
    if not text or len(text) > offers_partner_input.PRODUCT_URL_MAX_CHARS:
        return None, None, "invalid_product_url"
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text) or "\\" in text:
        return None, None, "invalid_product_url"
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return None, None, "invalid_product_url"

    scheme = parts.scheme.lower()
    if require_https and scheme != "https":
        return None, None, "invalid_product_url"
    if scheme not in ("http", "https"):
        return None, None, "invalid_product_url"
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return None, None, "invalid_product_url"
    default_port = 443 if scheme == "https" else 80
    if port is not None and port != default_port:
        return None, None, "invalid_product_url"

    url_host = agenpaz_eligibility.policy_host(parts.hostname or "")
    if not url_host:
        return None, None, "invalid_product_url"
    if expected_store_host is not None and url_host != expected_store_host:
        return None, None, "invalid_product_url"

    pairs = parse_qsl(parts.query, keep_blank_values=True)
    variant_values: List[str] = []
    filtered_pairs: List[Tuple[str, str]] = []
    for k, v in pairs:
        folded = k.strip().casefold()
        if folded == "selling_plan":
            return None, None, "invalid_product_url"
        if folded == "variant":
            tok = _canonical_variant_token(v)
            if tok is None:
                return None, None, "invalid_variant_id"
            variant_values.append(tok)
            continue
        filtered_pairs.append((k, v))

    unique_variants = set(variant_values)
    if len(unique_variants) > 1:
        return None, None, "conflicting_url_variant"
    url_variant = next(iter(unique_variants), None)

    rebuilt_query = f"?{urlencode(filtered_pairs, quote_via=quote)}" if filtered_pairs else ""
    rebuilt_fragment = f"#{parts.fragment}" if parts.fragment else ""
    stripped_url = f"{scheme}://{parts.hostname or ''}{parts.path}{rebuilt_query}{rebuilt_fragment}"
    canonical_url = offers_partner_input.product_url_listing(stripped_url)
    if not canonical_url:
        return None, None, "invalid_product_url"
    if require_https and not canonical_url.startswith("https://"):
        return None, None, "invalid_product_url"
    if len(canonical_url.encode("utf-8")) > _MAX_URL_BYTES:
        return None, None, "invalid_product_url"
    return canonical_url, url_variant, None


def _validate_variant_id(raw: Any) -> Optional[str]:
    if not isinstance(raw, str) or raw != raw.strip():
        return None
    if _canonical_variant_token(raw) is None:
        return None
    return raw


def _validate_observation_row(
    observation: Any,
    *,
    cached_at: Any,
    now: Optional[datetime],
    brand: Optional[str],
    sku: Optional[str],
    gtin: Optional[str],
    variant_title: Optional[str],
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if not isinstance(observation, Mapping):
        return None, "invalid_observation"
    if "product_options" in observation or "variants" in observation:
        return None, "not_single_variant"
    if (
        cached_at is not None
        or observation.get("cached_at") is not None
        or "observation_age_seconds" in observation
    ):
        return None, "cached_observation"

    unit_minor = observation.get("observed_price_minor")
    if type(unit_minor) is not int or not (0 < unit_minor <= MAX_AMOUNT_MINOR):
        return None, "invalid_price"

    in_stock = observation.get("available")
    if type(in_stock) is not bool:
        return None, "invalid_available"

    raw_market = observation.get("market")
    raw_currency = observation.get("currency")
    if not isinstance(raw_market, str) or not isinstance(raw_currency, str):
        return None, "market_currency_mismatch"
    market = market_registry.normalize_market(raw_market)
    currency = raw_currency.strip().upper()
    if not market or market not in market_registry.served_markets():
        return None, "unsupported_market"
    expected_currency = market_registry.currency_for(market)
    if not expected_currency or currency != expected_currency:
        return None, "market_currency_mismatch"

    store_host = agenpaz_eligibility.policy_host(observation.get("merchant_domain"))
    if not store_host or not agenpaz_eligibility.safe_host(store_host):
        return None, "invalid_store_host"

    canonical_url, url_variant, url_err = _parse_listing_url_and_variant(
        observation.get("product_url"),
        require_https=True,
        expected_store_host=store_host,
    )
    if canonical_url is None:
        return None, url_err or "invalid_product_url"

    variant_id = _validate_variant_id(observation.get("variant_id"))
    if variant_id is None:
        return None, "invalid_variant_id"

    if url_variant is not None and not _variants_equal(url_variant, variant_id):
        return None, "conflicting_url_variant"

    observed_dt = _as_utc(now) if isinstance(now, datetime) else datetime.now(timezone.utc)
    observed_at = int(observed_dt.timestamp())
    if observed_at <= 0:
        return None, "invalid_observed_at"
    observed_ts = observed_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    raw_gtin = gtin if gtin is not None else observation.get("gtin14", observation.get("gtin"))
    raw_sku = sku if sku is not None else observation.get("sku")
    raw_brand = brand if brand is not None else observation.get("brand")
    raw_variant_title = variant_title if variant_title is not None else observation.get("variant_title")
    raw_product_title = observation.get("product_name", observation.get("product_title"))
    raw_platform = observation.get("source", observation.get("platform"))
    platform = _clean_optional_text(raw_platform, _MAX_PLATFORM_LEN)
    if platform is not None:
        platform = platform.lower()

    return (
        {
            "store_host": store_host,
            "canonical_url": canonical_url,
            "product_url": canonical_url,
            "market_country": market,
            "currency": currency,
            "variant_id": variant_id,
            "sku": _clean_optional_text(raw_sku, _MAX_SKU_LEN),
            "gtin14": _normalize_gtin14(raw_gtin),
            "product_title": _clean_optional_text(raw_product_title, _MAX_PRODUCT_TITLE_LEN),
            "variant_title": _clean_optional_text(raw_variant_title, _MAX_VARIANT_TITLE_LEN),
            "brand": _clean_optional_text(raw_brand, _MAX_BRAND_LEN),
            "platform": platform,
            "unit_minor": unit_minor,
            "in_stock": in_stock,
            "observed_at": observed_at,
            "observed_ts": observed_ts,
        },
        None,
    )


def _log_writer_event(*, outcome: str, error_type: Optional[str] = None) -> None:
    record: Dict[str, Any] = {
        "event": "agent_url_offer_ingestion",
        "outcome": outcome,
    }
    if error_type is not None:
        record["error_type"] = error_type
    logger.info(json.dumps(record, sort_keys=True))


async def _writer_firewall_and_upsert(row: Dict[str, Any], *, db: Any) -> Dict[str, Any]:
    store_host = row["store_host"]
    market = row["market_country"]
    brand = row.get("brand")

    try:
        if await repo.is_connected_merchant_host(store_host, db=db):
            _log_writer_event(outcome="skipped_connected_merchant")
            return {"enabled": True, "outcome": "skipped_connected_merchant", "upserted": 0}
    except Exception as exc:  # noqa: BLE001 - fail closed when firewall cannot be checked
        logger.warning(
            "agent_url_offer_ingestion: merchant_stores check failed error_type=%s",
            type(exc).__name__,
        )
        _log_writer_event(outcome="firewall_unavailable", error_type=type(exc).__name__)
        return {"enabled": True, "outcome": "firewall_unavailable", "upserted": 0}

    try:
        standing = await agenpaz_store_verdicts.standing(store_host, market)
    except Exception as exc:  # noqa: BLE001 - fail closed when store verdict cannot be read
        logger.warning(
            "agent_url_offer_ingestion: store verdict check failed error_type=%s",
            type(exc).__name__,
        )
        _log_writer_event(outcome="firewall_unavailable", error_type=type(exc).__name__)
        return {"enabled": True, "outcome": "firewall_unavailable", "upserted": 0}

    if standing.negative is not None:
        _log_writer_event(outcome="skipped_negative_verdict")
        return {"enabled": True, "outcome": "skipped_negative_verdict", "upserted": 0}

    try:
        await sx.require_seller_not_excluded(
            domain=store_host,
            brand=brand,
            market=market,
            surface="agent_url_offer_ingestion",
            db=db,
            require_live=True,
        )
    except sx.SellerRefused as exc:
        outcome = "skipped_excluded_seller" if exc.code == sx.SELLER_EXCLUDED else "firewall_unavailable"
        _log_writer_event(outcome=outcome, error_type=exc.code if outcome == "firewall_unavailable" else None)
        return {"enabled": True, "outcome": outcome, "upserted": 0}
    except Exception as exc:  # noqa: BLE001 - fail closed
        _log_writer_event(outcome="firewall_unavailable", error_type=type(exc).__name__)
        return {"enabled": True, "outcome": "firewall_unavailable", "upserted": 0}

    written = await repo.upsert_observed_offer(row, db=db)
    if written is None:
        _log_writer_event(outcome="table_missing")
        return {"enabled": True, "outcome": "table_missing", "upserted": 0}
    if written:
        _log_writer_event(outcome="upserted")
        return {"enabled": True, "outcome": "upserted", "upserted": 1}
    _log_writer_event(outcome="stale_ignored")
    return {"enabled": True, "outcome": "stale_ignored", "upserted": 0}


async def observe_live_product_read(
    observation: Mapping[str, Any],
    *,
    cached_at: Any = None,
    now: Optional[datetime] = None,
    brand: Optional[str] = None,
    sku: Optional[str] = None,
    gtin: Optional[str] = None,
    variant_title: Optional[str] = None,
    db: Any = None,
) -> Dict[str, Any]:
    """Validate and best-effort persist a fresh live product observation into `agent_observed_url_offers`.

    Never stores PII (`agent_id`, buyer ref, JWT, IP, or request headers).
    Never raises: bounded at `IO_TIMEOUT_SECONDS` (150ms) and fails soft on errors/missing table.
    """
    if not ingestion_enabled():
        return {"enabled": False, "outcome": "disabled", "upserted": 0}
    if is_sandbox():
        return {"enabled": True, "outcome": "skipped_sandbox", "upserted": 0}
    if is_synthetic_call():
        return {"enabled": True, "outcome": "skipped_synthetic", "upserted": 0}

    row, invalid_reason = _validate_observation_row(
        observation,
        cached_at=cached_at,
        now=now,
        brand=brand,
        sku=sku,
        gtin=gtin,
        variant_title=variant_title,
    )
    if row is None:
        _log_writer_event(outcome=invalid_reason or "invalid_observation")
        return {"enabled": True, "outcome": invalid_reason or "invalid_observation", "upserted": 0}

    try:
        return await asyncio.wait_for(
            _writer_firewall_and_upsert(row, db=db),
            timeout=IO_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        _log_writer_event(outcome="timeout", error_type="TimeoutError")
        return {"enabled": True, "outcome": "timeout", "upserted": 0}
    except Exception as exc:  # noqa: BLE001 - best-effort hook never raises
        logger.warning(
            "agent_url_offer_ingestion: unexpected write failure error_type=%s",
            type(exc).__name__,
        )
        _log_writer_event(outcome="error", error_type=type(exc).__name__)
        return {"enabled": True, "outcome": "error", "upserted": 0}


def format_observed_offer(row: Mapping[str, Any]) -> Dict[str, Any]:
    """Format one fresh `agent_observed_url_offers` row as an honest MerchPaz offer dict."""
    store_host = str(row["store_host"])
    canonical_url = str(row["canonical_url"])
    product_url = str(row.get("product_url") or canonical_url)
    market = str(row["market_country"]).upper()
    currency = str(row["currency"]).upper()
    variant_id = str(row["variant_id"])
    unit_minor = int(row["unit_minor"])
    observed_at = int(row["observed_at"])
    price_major = float(minor_to_major(unit_minor, currency))
    price_as_of = datetime.fromtimestamp(observed_at, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    in_stock = bool(row["in_stock"])
    url_digest = hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()[:12]
    offer_id = f"of:{SOURCE_TYPE}:{store_host}:{market}:{variant_id}:{url_digest}"
    seller = str(row.get("brand") or store_host).strip() or store_host

    optional_fields: Dict[str, Any] = {}
    for src_key, dst_key in (
        ("sku", "sku"),
        ("gtin14", "gtin14"),
        ("product_title", "title"),
        ("variant_title", "variant_title"),
        ("brand", "brand"),
        ("platform", "platform"),
    ):
        val = row.get(src_key)
        if val:
            optional_fields[dst_key] = val

    return {
        "offer_id": offer_id,
        "source_type": SOURCE_TYPE,
        "merchant_id": store_host,
        "merchant_name": seller,
        "merchant_domain": store_host,
        "seller": seller,
        "price": price_major,
        "unit_minor": unit_minor,
        "currency": currency,
        "market": market,
        "in_stock": in_stock,
        "product_url": product_url,
        "canonical_url": canonical_url,
        "variant_id": variant_id,
        **optional_fields,
        "merchant_price_verified": False,
        "stock_verified": False,
        "price_stale": False,
        "price_as_of": price_as_of,
        "purchase_route": "affiliate_outbound",
        "source": {
            "type": SOURCE_TYPE,
            "merchant_domain": store_host,
            "product_url": product_url,
            "canonical_url": canonical_url,
            "variant_id": variant_id,
            **optional_fields,
            "price_as_of": price_as_of,
        },
    }


def _existing_offer_keys(offers: List[Dict[str, Any]]) -> Tuple[Set[Tuple[str, str]], Set[Tuple[str, str]]]:
    by_host_variant: Set[Tuple[str, str]] = set()
    by_url_variant: Set[Tuple[str, str]] = set()
    for offer in offers:
        if not isinstance(offer, Mapping):
            continue
        source = offer.get("source") if isinstance(offer.get("source"), Mapping) else {}
        spec = offer.get("execution_spec") if isinstance(offer.get("execution_spec"), Mapping) else {}
        raw_variant = offer.get("variant_id") or source.get("variant_id") or spec.get("variant_id")
        variant_tok = _canonical_variant_token(str(raw_variant).strip()) if raw_variant is not None else None
        if not variant_tok:
            continue
        for candidate in (
            offer.get("merchant_domain"),
            source.get("merchant_domain"),
            source.get("domain"),
            offer.get("store_host"),
            source.get("store_host"),
            offer.get("product_url"),
            offer.get("canonical_url"),
            source.get("canonical_url"),
            source.get("product_url"),
            offer.get("merchant_id"),
        ):
            if not isinstance(candidate, str) or not candidate.strip():
                continue
            host_candidate = candidate.strip()
            if "://" in host_candidate:
                try:
                    host_candidate = urlsplit(host_candidate).hostname or ""
                except ValueError:
                    host_candidate = ""
            folded = agenpaz_eligibility.policy_host(host_candidate)
            if folded:
                by_host_variant.add((folded, variant_tok))
        for raw_url in (
            offer.get("canonical_url"),
            offer.get("product_url"),
            source.get("canonical_url"),
            source.get("product_url"),
        ):
            norm, _uv, _err = _parse_listing_url_and_variant(raw_url)
            if norm:
                by_url_variant.add((norm, variant_tok))
    return by_host_variant, by_url_variant


def _requested_domain_filter(requested_merchant_raw: Optional[Any]) -> Tuple[Optional[str], bool]:
    """Return ``(domain_scope, invalid_non_domain_or_bad_host)``."""
    raw = str(requested_merchant_raw or "").strip()
    if not raw or raw.lower() in _SENTINEL_MERCHANT_LITERALS:
        return None, False
    if "." not in raw and "://" not in raw:
        return None, True
    candidate = raw
    if "://" in candidate:
        try:
            candidate = urlsplit(candidate).hostname or ""
        except ValueError:
            return None, True
    folded = agenpaz_eligibility.policy_host(candidate)
    if not folded or not agenpaz_eligibility.safe_host(folded):
        return None, True
    return folded, False


def _is_static_test_merchant_or_domain(value: str) -> bool:
    v = value.strip()
    return bool(v) and (v in static_test_merchant_ids() or v.lower().startswith(DEMO_DOMAIN_PREFIX))


def _catalog_row_is_non_servable(row: Mapping[str, Any], excluded: Set[str]) -> bool:
    mid = str(row.get("merchant_id") or "").strip()
    if mid and (mid in excluded or _is_static_test_merchant_or_domain(mid)):
        return True
    if row.get("suppression_reason"):
        return True
    if row.get("suppressed_at") is not None:
        return True
    if row.get("excluded_by_admission_id") is not None:
        return True
    if "sync_status" in row and str(row.get("sync_status") or "").strip().lower() != "live":
        return True
    return False


async def _is_url_vetoed_by_stored_records(
    canonical_url: str,
    store_host: str,
    *,
    excluded: Set[str],
    db: Any,
) -> bool:
    try:
        cat_rows, cat_overflow = await repo.fetch_catalog_url_candidates(
            store_host, canonical_url, db=db
        )
        ext_rows, ext_overflow = await repo.fetch_external_url_candidates(
            store_host, canonical_url, db=db
        )
    except Exception as exc:  # noqa: BLE001 - fail closed when stored suppression state cannot be verified
        logger.warning(
            "offers.resolve.agent_url_offers.catalog_guard_failed error_type=%s",
            type(exc).__name__,
        )
        return True
    if cat_overflow or ext_overflow:
        return True

    for row in cat_rows:
        norm_url, _uv, _err = _parse_listing_url_and_variant(row.get("canonical_url"))
        if norm_url == canonical_url and _catalog_row_is_non_servable(row, excluded):
            return True

    for row in ext_rows:
        norm_url, _uv, _err = _parse_listing_url_and_variant(row.get("canonical_url"))
        if norm_url == canonical_url:
            if "status" in row and str(row.get("status") or "").strip().lower() != "active":
                return True
    return False


async def _is_gtin_vetoed_by_stored_records(
    gtin14: str,
    *,
    excluded: Set[str],
    db: Any,
) -> bool:
    try:
        from services.intake_identity import gtin_spellings

        spellings = gtin_spellings(gtin14)
        cat_rows, cat_overflow = await repo.fetch_catalog_gtin_candidates(spellings, db=db)
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.warning(
            "offers.resolve.agent_url_offers.gtin_guard_failed error_type=%s",
            type(exc).__name__,
        )
        return True
    if cat_overflow:
        return True

    return any(_catalog_row_is_non_servable(row, excluded) for row in cat_rows)


async def _load_fresh_allowed_offers(
    *,
    partner: offers_partner_input.PartnerInput,
    market: str,
    currency: str,
    now_ts: int,
    limit: int,
    wanted_variants: Optional[Set[str]],
    priority_variants: Sequence[str] = (),
    domain_scope: Optional[str],
    excluded_merchants: Set[str],
    db: Any,
) -> List[Dict[str, Any]]:
    min_observed_at = now_ts - FRESHNESS_SECONDS
    url_variant_filter: Optional[str] = None
    expected_url_host: Optional[str] = None
    query_limit = max(1, min(max(int(limit or 1) * 4, repo.DEFAULT_QUERY_LIMIT), 100))

    def _dedupe_rows(items: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
        seen: Set[Tuple[str, str, str]] = set()
        unique: List[Dict[str, Any]] = []
        for item in items:
            key = (
                str(item.get("store_host") or ""),
                str(item.get("canonical_url") or ""),
                str(item.get("variant_id") or ""),
            )
            if key in seen:
                continue
            seen.add(key)
            unique.append(item)
        return unique

    if partner.by == "product_url" and partner.product_url:
        canonical_url, url_variant_filter, url_err = _parse_listing_url_and_variant(partner.product_url)
        if not canonical_url or url_err is not None:
            return []
        try:
            expected_url_host = agenpaz_eligibility.policy_host(urlsplit(canonical_url).hostname or "")
        except ValueError:
            return []
        if not expected_url_host:
            return []
        if domain_scope is not None and expected_url_host != domain_scope:
            return []
        if await _is_url_vetoed_by_stored_records(
            canonical_url,
            expected_url_host,
            excluded=excluded_merchants,
            db=db,
        ):
            return []
        exact_targets: Optional[List[str]] = None
        if url_variant_filter is not None:
            if wanted_variants is not None and url_variant_filter not in wanted_variants:
                return []
            exact_targets = [url_variant_filter]
        elif wanted_variants is not None:
            exact_targets = sorted(wanted_variants)[:20]

        if exact_targets is not None:
            targeted_rows: List[Dict[str, Any]] = []
            for vid in exact_targets:
                targeted_rows.extend(
                    await repo.find_fresh_offers_by_url_and_variant(
                        canonical_url=canonical_url,
                        variant_id=vid,
                        market_country=market,
                        currency=currency,
                        min_observed_at=min_observed_at,
                        db=db,
                    )
                )
            rows = _dedupe_rows(targeted_rows)
        else:
            priority_rows: List[Dict[str, Any]] = []
            for vid in list(dict.fromkeys(priority_variants))[:20]:
                priority_rows.extend(
                    await repo.find_fresh_offers_by_url_and_variant(
                        canonical_url=canonical_url,
                        variant_id=vid,
                        market_country=market,
                        currency=currency,
                        min_observed_at=min_observed_at,
                        db=db,
                    )
                )
            general_rows = await repo.find_fresh_offers_by_url(
                canonical_url=canonical_url,
                market_country=market,
                currency=currency,
                min_observed_at=min_observed_at,
                limit=query_limit,
                db=db,
            )
            rows = _dedupe_rows([*priority_rows, *general_rows])
    elif partner.by == "gtin" and partner.gtin14:
        if offers_partner_input.gtin_is_restricted(partner.gtin14):
            return []
        if await _is_gtin_vetoed_by_stored_records(
            partner.gtin14,
            excluded=excluded_merchants,
            db=db,
        ):
            return []
        if wanted_variants is not None:
            targeted_rows = []
            for vid in sorted(wanted_variants)[:20]:
                targeted_rows.extend(
                    await repo.find_fresh_offers_by_gtin_and_variant(
                        gtin14=partner.gtin14,
                        variant_id=vid,
                        market_country=market,
                        currency=currency,
                        min_observed_at=min_observed_at,
                        db=db,
                    )
                )
            rows = _dedupe_rows(targeted_rows)
        else:
            priority_rows = []
            for vid in list(dict.fromkeys(priority_variants))[:20]:
                priority_rows.extend(
                    await repo.find_fresh_offers_by_gtin_and_variant(
                        gtin14=partner.gtin14,
                        variant_id=vid,
                        market_country=market,
                        currency=currency,
                        min_observed_at=min_observed_at,
                        db=db,
                    )
                )
            general_rows = await repo.find_fresh_offers_by_gtin(
                gtin14=partner.gtin14,
                market_country=market,
                currency=currency,
                min_observed_at=min_observed_at,
                limit=query_limit,
                db=db,
            )
            rows = _dedupe_rows([*priority_rows, *general_rows])
    else:
        return []

    if not rows:
        return []

    admission_cache: Dict[Tuple[str, Optional[str]], bool] = {}
    connected_cache: Dict[str, bool] = {}
    verdict_cache: Dict[str, bool] = {}
    url_veto_cache: Dict[Tuple[str, str], bool] = {}
    formatted: List[Dict[str, Any]] = []

    max_formatted = query_limit + min(len(priority_variants), 20)
    for row in rows:
        if len(formatted) >= max_formatted:
            break
        try:
            obs_ts = int(row["observed_at"])
            unit_minor = int(row["unit_minor"])
        except (KeyError, TypeError, ValueError):
            continue
        if unit_minor <= 0 or (now_ts - obs_ts) > FRESHNESS_SECONDS or obs_ts > now_ts + 5:
            continue
        store_host = agenpaz_eligibility.policy_host(row.get("store_host"))
        if not store_host:
            continue
        if store_host in excluded_merchants or _is_static_test_merchant_or_domain(store_host):
            continue
        if expected_url_host is not None and store_host != expected_url_host:
            continue
        if domain_scope is not None and store_host != domain_scope:
            continue

        row_canonical_url = str(row.get("canonical_url") or "")
        try:
            row_url_host = agenpaz_eligibility.policy_host(urlsplit(row_canonical_url).hostname or "")
        except ValueError:
            row_url_host = None
        if row_url_host != store_host:
            continue

        row_variant_tok = _canonical_variant_token(str(row.get("variant_id") or ""))
        if not row_variant_tok:
            continue
        if url_variant_filter is not None and row_variant_tok != url_variant_filter:
            continue
        if wanted_variants is not None and row_variant_tok not in wanted_variants:
            continue
        if partner.by == "gtin":
            if str(row.get("gtin14") or "").strip() != partner.gtin14:
                continue
            veto_key = (row_canonical_url, store_host)
            vetoed = url_veto_cache.get(veto_key)
            if vetoed is None:
                vetoed = await _is_url_vetoed_by_stored_records(
                    row_canonical_url,
                    store_host,
                    excluded=excluded_merchants,
                    db=db,
                )
                url_veto_cache[veto_key] = vetoed
            if vetoed:
                continue

        is_connected = connected_cache.get(store_host)
        if is_connected is None:
            try:
                is_connected = await repo.is_connected_merchant_host(store_host, db=db)
            except Exception as exc:  # noqa: BLE001 - fail closed when ownership lookup times out or errors
                logger.warning(
                    "offers.resolve.agent_url_offers.ownership_check_failed error_type=%s",
                    type(exc).__name__,
                )
                is_connected = True
            connected_cache[store_host] = is_connected
        if is_connected:
            continue

        verdict_ok = verdict_cache.get(store_host)
        if verdict_ok is None:
            try:
                st = await agenpaz_store_verdicts.standing(store_host, market)
                verdict_ok = st.negative is None
            except Exception as exc:  # noqa: BLE001 - fail soft ONLY if 331 table absent; fail closed on timeout/error
                if repo.is_table_missing_error(exc, "agenpaz_store_verdicts"):
                    verdict_ok = True
                else:
                    logger.warning(
                        "offers.resolve.agent_url_offers.verdict_check_failed error_type=%s",
                        type(exc).__name__,
                    )
                    verdict_ok = False
            verdict_cache[store_host] = verdict_ok
        if not verdict_ok:
            continue

        brand = str(row["brand"]).strip() if isinstance(row.get("brand"), str) and row.get("brand").strip() else None
        cache_key = (store_host, brand)
        allowed = admission_cache.get(cache_key)
        if allowed is None:
            try:
                await sx.require_seller_not_excluded(
                    domain=store_host,
                    brand=brand,
                    market=market,
                    surface="offers_resolve_agent_url_offers",
                    db=db,
                    require_live=True,
                )
                allowed = True
            except sx.SellerRefused:
                allowed = False
            except Exception as exc:  # noqa: BLE001 - fail closed on serve-time exclusion check error
                logger.warning(
                    "offers.resolve.agent_url_offers.exclusion_check_failed error_type=%s",
                    type(exc).__name__,
                )
                allowed = False
            admission_cache[cache_key] = allowed
        if not allowed:
            continue
        formatted.append(format_observed_offer({**row, "store_host": store_host}))
    return formatted


def _parse_iso_epoch(raw_iso: Any) -> Optional[float]:
    if not isinstance(raw_iso, str) or not raw_iso.strip():
        return None
    text = raw_iso.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).timestamp()


def _merge_newer_observation_into_tx_offer(
    existing: Mapping[str, Any],
    obs_offer: Mapping[str, Any],
    *,
    tx_ended_epochs: Optional[Mapping[str, float]] = None,
) -> Optional[Dict[str, Any]]:
    source = existing.get("source") if isinstance(existing.get("source"), Mapping) else {}
    if source.get("type") != "transaction_verified":
        return None
    obs_epoch = _parse_iso_epoch(obs_offer.get("price_as_of"))
    offer_id = str(existing.get("offer_id") or "")
    tx_epoch: Optional[float] = None
    if tx_ended_epochs is not None and offer_id in tx_ended_epochs:
        tx_epoch = tx_ended_epochs[offer_id]
    else:
        tx_epoch = transaction_verified_offers.get_internal_offer_ended_epoch(existing)
    if obs_epoch is not None and tx_epoch is not None:
        if obs_epoch < tx_epoch:
            return None
    else:
        # Sub-day precision is unavailable: only replace when the observation is strictly on a
        # later UTC calendar day (`obs_day > tx_day`); withhold ambiguous same-day replacements.
        obs_day = str(obs_offer.get("price_as_of") or "")[:10]
        tx_day = str(existing.get("last_paid_day") or "")[:10]
        if not obs_day or not tx_day or obs_day <= tx_day:
            return None
    updated = dict(existing)
    updated["in_stock"] = bool(obs_offer["in_stock"])
    updated["stock_verified"] = False
    updated["price"] = obs_offer["price"]
    updated["unit_minor"] = obs_offer["unit_minor"]
    updated["price_stale"] = False
    updated["price_as_of"] = obs_offer["price_as_of"]
    updated.pop("live_quote_required", None)
    return updated


async def merge_observed_offers(
    base_response: Any,
    *,
    partner: offers_partner_input.PartnerInput,
    market: Optional[str],
    merchant_scope: Optional[str],
    requested_merchant_raw: Optional[Any] = None,
    requested_variant_id: Optional[Any] = None,
    requested_variant_aliases: Optional[Iterable[Any]] = None,
    excluded_merchants: Iterable[str] = (),
    tx_ended_epochs: Optional[Mapping[str, float]] = None,
    db: Any = None,
    now_ts: Optional[int] = None,
    limit: int = repo.DEFAULT_QUERY_LIMIT,
) -> Any:
    """Merge fresh non-excluded observed URL offers into an `offers.resolve` partner-input response.

    No-op unless `OFFERS_RESOLVE_AGENT_URL_OFFERS=on`, `OFFERS_RESOLVE_PARTNER_INPUT=on`,
    not in partner sandbox, `partner.by` is `product_url` or `gtin`, `merchant_scope` is unset,
    and `market` is a served market.
    """
    if not (offers_partner_input.partner_input_enabled() and resolve_enabled()):
        return base_response
    if is_sandbox():
        return base_response
    if not isinstance(base_response, dict) or offers_partner_input.is_named_refusal(base_response):
        return base_response
    if partner.by not in ("product_url", "gtin") or merchant_scope:
        return base_response
    domain_scope, blocked_merchant = _requested_domain_filter(requested_merchant_raw)
    if blocked_merchant:
        return base_response
    if partner.by == "gtin" and partner.gtin14 and offers_partner_input.gtin_is_restricted(partner.gtin14):
        return base_response

    wanted_variants: Optional[Set[str]] = None
    raw_variant_inputs = [
        v
        for v in [requested_variant_id, *(list(requested_variant_aliases or []))]
        if v is not None and str(v).strip()
    ]
    if raw_variant_inputs:
        wanted_variants = {
            tok
            for v in raw_variant_inputs
            for tok in [_canonical_variant_token(str(v).strip())]
            if tok is not None
        }
        if not wanted_variants:
            return base_response

    subj = base_response.get("subject_resolution")
    if not isinstance(subj, dict):
        return base_response
    subj_status = subj.get("status")
    if subj_status not in ("unresolved", "resolved"):
        return base_response
    if subj_status == "unresolved" and subj.get("reason"):
        return base_response
    if subj_status == "resolved":
        meta_in = base_response.get("metadata") if isinstance(base_response.get("metadata"), Mapping) else {}
        reason_code = str(meta_in.get("reason_code") or "").strip().upper()
        res_mode = str(base_response.get("resolution_mode") or "").strip().lower()
        if (
            base_response.get("status") != "success"
            or not base_response.get("offers")
            or res_mode in ("not_servable", "error", "unavailable")
            or reason_code in ("NOT_SERVABLE", "DB_ERROR", "UNAVAILABLE", "ERROR")
        ):
            return base_response

    norm_market = market_registry.normalize_market(market) if isinstance(market, str) and market.strip() else ""
    if not norm_market or norm_market not in market_registry.served_markets():
        return base_response
    currency = market_registry.currency_for(norm_market)
    if not currency:
        return base_response

    cap = max(1, int(limit or repo.DEFAULT_QUERY_LIMIT))
    excluded_set = {str(m).strip() for m in excluded_merchants if str(m or "").strip()}
    effective_now = int(time.time()) if now_ts is None else int(now_ts)
    priority_variants: List[str] = []
    for existing in list(base_response.get("offers") or []):
        if not isinstance(existing, Mapping):
            continue
        src = existing.get("source") if isinstance(existing.get("source"), Mapping) else {}
        vtok = _canonical_variant_token(str(existing.get("variant_id") or src.get("variant_id") or ""))
        if vtok and vtok not in priority_variants:
            priority_variants.append(vtok)
    try:
        observed_offers = await asyncio.wait_for(
            _load_fresh_allowed_offers(
                partner=partner,
                market=norm_market,
                currency=currency,
                now_ts=effective_now,
                limit=cap,
                wanted_variants=wanted_variants,
                priority_variants=priority_variants,
                domain_scope=domain_scope,
                excluded_merchants=excluded_set,
                db=db,
            ),
            timeout=IO_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 - fail soft, preserve base response
        logger.warning(
            "offers.resolve.agent_url_offers.read_failed by=%s error_type=%s",
            partner.by,
            type(exc).__name__,
        )
        return base_response

    if not observed_offers:
        return base_response

    if subj_status == "unresolved" and not base_response.get("offers"):
        capped_offers = observed_offers[:cap]
        return {
            "status": "success",
            "input": {"product_id": None, "sku_id": None},
            "resolution_mode": SOURCE_TYPE,
            "requested_target": {},
            "resolved_target": None,
            "substitution_reason_codes": [],
            "offers": capped_offers,
            "offers_count": len(capped_offers),
            "mapping": {
                "canonical_ref": None,
                "canonical_product_group_id": None,
                "canonical_identity_status": "no_canonical_identity",
                "candidates": [],
            },
            "metadata": {
                "source": "offers.resolve",
                "has_external": True,
                "has_internal": False,
                "has_agent_url_observed": True,
                "merchant_scope": None,
                "sources": [
                    {
                        "source": SOURCE_TYPE,
                        "status": "ok",
                        "count": len(capped_offers),
                        "ok": True,
                    }
                ],
            },
            "subject_resolution": {"by": partner.by, "status": "resolved"},
            "partner_anchor": partner.anchor(),
        }

    existing_offers = list(base_response.get("offers") or [])
    tx_index_by_host_variant: Dict[Tuple[str, str], int] = {}
    tx_index_by_url_variant: Dict[Tuple[str, str], int] = {}
    for idx, existing in enumerate(existing_offers):
        if not isinstance(existing, Mapping):
            continue
        src = existing.get("source") if isinstance(existing.get("source"), Mapping) else {}
        if src.get("type") != "transaction_verified":
            continue
        vtok = _canonical_variant_token(str(existing.get("variant_id") or src.get("variant_id") or ""))
        if not vtok:
            continue
        sh = agenpaz_eligibility.policy_host(existing.get("store_host") or src.get("store_host") or "")
        if sh:
            tx_index_by_host_variant.setdefault((sh, vtok), idx)
        norm_u, _uv, _err = _parse_listing_url_and_variant(existing.get("product_url") or src.get("canonical_url"))
        if norm_u:
            tx_index_by_url_variant.setdefault((norm_u, vtok), idx)

    by_host_variant, by_url_variant = _existing_offer_keys(existing_offers)
    appended: List[Dict[str, Any]] = []
    updated_tx_count = 0
    for offer in observed_offers:
        variant_tok = _canonical_variant_token(str(offer["variant_id"]))
        if not variant_tok:
            continue
        host_key = (offer["merchant_domain"], variant_tok)
        url_key = (offer["canonical_url"], variant_tok)
        tx_idx = tx_index_by_url_variant.get(url_key)
        if tx_idx is None:
            tx_idx = tx_index_by_host_variant.get(host_key)
        if tx_idx is not None:
            merged_tx = _merge_newer_observation_into_tx_offer(
                existing_offers[tx_idx],
                offer,
                tx_ended_epochs=tx_ended_epochs,
            )
            if merged_tx is not None:
                existing_offers[tx_idx] = merged_tx
                updated_tx_count += 1
            continue
        if host_key in by_host_variant or url_key in by_url_variant:
            continue
        if len(existing_offers) + len(appended) >= cap:
            continue
        by_host_variant.add(host_key)
        by_url_variant.add(url_key)
        appended.append(offer)

    if not appended and updated_tx_count == 0:
        return base_response

    out = dict(base_response)
    merged_offers = (existing_offers + appended)[:cap]
    out["offers"] = merged_offers
    out["offers_count"] = len(merged_offers)
    meta = dict(out.get("metadata") or {})
    meta["has_external"] = True
    meta["has_agent_url_observed"] = True
    sources = list(meta.get("sources") or [])
    sources.append(
        {
            "source": SOURCE_TYPE,
            "status": "ok",
            "count": len(appended) + updated_tx_count,
            "ok": True,
        }
    )
    meta["sources"] = sources
    out["metadata"] = meta
    return out


__all__ = [
    "FRESHNESS_SECONDS",
    "INGESTION_ENV",
    "IO_TIMEOUT_SECONDS",
    "RESOLVE_ENV",
    "SOURCE_TYPE",
    "format_observed_offer",
    "ingestion_enabled",
    "merge_observed_offers",
    "observe_live_product_read",
    "resolve_enabled",
]

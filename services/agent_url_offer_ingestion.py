"""Agent-Observed URL Offer Ledger writer and `offers.resolve` reader.

Captures verified live `read_storefront_product` observations into the dedicated, provenance-tagged
`public.agent_observed_url_offers` table (migration 346) and serves fresh (<= 7d) offers in
`offers.resolve` by exact normalized `canonical_url` or exact validated `gtin14`.

NEVER writes to `catalog_products`, `catalog_skus`, `catalog_offers`, or `external_product_seeds`, so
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
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from config.platform import is_sandbox
from db import agenpaz_store_verdicts
from db import agent_observed_url_offers as repo
from services import market_registry, offers_partner_input
from services.payment_orchestration import agenpaz_eligibility
from services.reap_webhooks import MAX_AMOUNT_MINOR, minor_to_major
from services.seller_admission import exclusion_check as sx
from services.synthetic_call import is_synthetic_call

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


def _validate_https_product_url(raw_url: Any, store_host: str) -> Optional[str]:
    """Validate public HTTPS URL matching `store_host` and return canonical URL via `offers_partner_input`."""
    if not isinstance(raw_url, str):
        return None
    text = raw_url.strip()
    if not text or len(text) > offers_partner_input.PRODUCT_URL_MAX_CHARS:
        return None
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text) or "\\" in text:
        return None
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme.lower() != "https":
        return None
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return None
    if port is not None and port != 443:
        return None
    url_host = agenpaz_eligibility.policy_host(parts.hostname or "")
    if url_host != store_host:
        return None
    canonical_url = offers_partner_input.product_url_listing(text)
    if not canonical_url or not canonical_url.startswith("https://"):
        return None
    if len(canonical_url.encode("utf-8")) > _MAX_URL_BYTES:
        return None
    return canonical_url


def _validate_variant_id(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    if (
        not (0 < len(raw) <= _MAX_VARIANT_ID_LEN)
        or raw != raw.strip()
        or not raw.isprintable()
        or any(ch.isspace() for ch in raw)
    ):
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

    canonical_url = _validate_https_product_url(observation.get("product_url"), store_host)
    if canonical_url is None:
        return None, "invalid_product_url"

    variant_id = _validate_variant_id(observation.get("variant_id"))
    if variant_id is None:
        return None, "invalid_variant_id"

    observed_dt = _as_utc(now) if isinstance(now, datetime) else datetime.now(timezone.utc)
    observed_at = int(observed_dt.timestamp())
    if observed_at <= 0:
        return None, "invalid_observed_at"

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


def _existing_offer_keys(offers: List[Dict[str, Any]]) -> Tuple[set[Tuple[str, str]], set[Tuple[str, str]]]:
    by_host_variant: set[Tuple[str, str]] = set()
    by_url_variant: set[Tuple[str, str]] = set()
    for offer in offers:
        if not isinstance(offer, Mapping):
            continue
        source = offer.get("source") if isinstance(offer.get("source"), Mapping) else {}
        spec = offer.get("execution_spec") if isinstance(offer.get("execution_spec"), Mapping) else {}
        raw_variant = offer.get("variant_id") or source.get("variant_id") or spec.get("variant_id")
        variant_id = str(raw_variant).strip() if raw_variant is not None else ""
        if not variant_id:
            continue
        for candidate in (
            offer.get("merchant_domain"),
            source.get("merchant_domain"),
            source.get("domain"),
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
                by_host_variant.add((folded, variant_id))
        for raw_url in (
            offer.get("canonical_url"),
            offer.get("product_url"),
            source.get("canonical_url"),
            source.get("product_url"),
        ):
            norm = offers_partner_input.product_url_listing(raw_url)
            if norm:
                by_url_variant.add((norm, variant_id))
    return by_host_variant, by_url_variant


async def _load_fresh_allowed_offers(
    *,
    partner: offers_partner_input.PartnerInput,
    market: str,
    currency: str,
    now_ts: int,
    limit: int,
    db: Any,
) -> List[Dict[str, Any]]:
    min_observed_at = now_ts - FRESHNESS_SECONDS
    if partner.by == "product_url" and partner.product_url:
        canonical_url = offers_partner_input.product_url_listing(partner.product_url)
        if not canonical_url:
            return []
        rows = await repo.find_fresh_offers_by_url(
            canonical_url=canonical_url,
            market_country=market,
            currency=currency,
            min_observed_at=min_observed_at,
            limit=limit,
            db=db,
        )
    elif partner.by == "gtin" and partner.gtin14:
        if offers_partner_input.gtin_is_restricted(partner.gtin14):
            return []
        rows = await repo.find_fresh_offers_by_gtin(
            gtin14=partner.gtin14,
            market_country=market,
            currency=currency,
            min_observed_at=min_observed_at,
            limit=limit,
            db=db,
        )
    else:
        return []

    if not rows:
        return []

    admission_cache: Dict[Tuple[str, Optional[str]], bool] = {}
    formatted: List[Dict[str, Any]] = []
    for row in rows:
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


async def merge_observed_offers(
    base_response: Any,
    *,
    partner: offers_partner_input.PartnerInput,
    market: Optional[str],
    merchant_scope: Optional[str],
    db: Any = None,
    now_ts: Optional[int] = None,
    limit: int = repo.DEFAULT_QUERY_LIMIT,
) -> Any:
    """Merge fresh non-excluded observed URL offers into an `offers.resolve` partner-input response.

    No-op unless `OFFERS_RESOLVE_AGENT_URL_OFFERS=on`, `OFFERS_RESOLVE_PARTNER_INPUT=on`,
    `partner.by` is `product_url` or `gtin`, `merchant_scope` is unset, and `market` is a served market.
    """
    if not (offers_partner_input.partner_input_enabled() and resolve_enabled()):
        return base_response
    if not isinstance(base_response, dict) or offers_partner_input.is_named_refusal(base_response):
        return base_response
    if partner.by not in ("product_url", "gtin") or merchant_scope:
        return base_response
    if partner.by == "gtin" and partner.gtin14 and offers_partner_input.gtin_is_restricted(partner.gtin14):
        return base_response

    subj = base_response.get("subject_resolution")
    if not isinstance(subj, dict):
        return base_response
    subj_status = subj.get("status")
    if subj_status not in ("unresolved", "resolved"):
        return base_response

    norm_market = market_registry.normalize_market(market) if isinstance(market, str) and market.strip() else ""
    if not norm_market or norm_market not in market_registry.served_markets():
        return base_response
    currency = market_registry.currency_for(norm_market)
    if not currency:
        return base_response

    effective_now = int(time.time()) if now_ts is None else int(now_ts)
    try:
        observed_offers = await asyncio.wait_for(
            _load_fresh_allowed_offers(
                partner=partner,
                market=norm_market,
                currency=currency,
                now_ts=effective_now,
                limit=limit,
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
        return {
            "status": "success",
            "input": {"product_id": None, "sku_id": None},
            "resolution_mode": SOURCE_TYPE,
            "requested_target": {},
            "resolved_target": None,
            "substitution_reason_codes": [],
            "offers": observed_offers,
            "offers_count": len(observed_offers),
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
                        "count": len(observed_offers),
                        "ok": True,
                    }
                ],
            },
            "subject_resolution": {"by": partner.by, "status": "resolved"},
            "partner_anchor": partner.anchor(),
        }

    existing_offers = list(base_response.get("offers") or [])
    by_host_variant, by_url_variant = _existing_offer_keys(existing_offers)
    appended: List[Dict[str, Any]] = []
    for offer in observed_offers:
        host_key = (offer["merchant_domain"], offer["variant_id"])
        url_key = (offer["canonical_url"], offer["variant_id"])
        if host_key in by_host_variant or url_key in by_url_variant:
            continue
        by_host_variant.add(host_key)
        by_url_variant.add(url_key)
        appended.append(offer)

    if not appended:
        return base_response

    out = dict(base_response)
    merged_offers = existing_offers + appended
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
            "count": len(appended),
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

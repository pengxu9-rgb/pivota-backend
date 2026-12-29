"""Best-effort price & freshness write-back from live `read_storefront_product` reads.

When `product_read.read` completes a fresh (`cached_at is None`), single-variant verified
storefront observation, this module can refresh matching external `catalog_offers` rows
(price, availability, and `price_checked_at`) without inserting unindexed catalog rows and
without ever mutating connected first-party merchant offers.

Switch: `STOREFRONT_READ_PRICE_WRITEBACK` = `off` (default) | `shadow` | `on`
(case-insensitive, read per call; empty/unknown values fall back to `off`).

  * `off`: returns immediately without touching the database or emitting logs.
  * `shadow`: validates, matches, classifies, emits one structured JSON log (counts only,
    no PII/URLs/prices), and writes nothing.
  * `on`: compare-and-set updates eligible matching `catalog_offers` rows inside a
    transaction, never overwriting a newer `price_checked_at` stamp or concurrently moved
    row, and emits one structured JSON log.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import parse_qsl, urlsplit

from db.database import IS_POSTGRES, database
from db.reap_agentic_ledger import amount_minor_or_none
from services import market_registry
from services.reap_webhooks import MAX_AMOUNT_MINOR, minor_to_major

logger = logging.getLogger(__name__)

STOREFRONT_READ_PRICE_WRITEBACK_ENV = "STOREFRONT_READ_PRICE_WRITEBACK"
WRITEBACK_MODES = ("off", "shadow", "on")

_MATCH_LIMIT = 50
_MAX_VARIANT_ID_LEN = 128
_HOST_RE = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")

# Module-level SQL constants (passed directly to database.* for static PG PREPARE scanning).
_SELECT_CANDIDATES_PG_SQL = r"""
SELECT
    p.product_key,
    p.canonical_url,
    p.merchant_id,
    p.platform,
    p.source_product_id,
    p.catalog_track AS product_catalog_track,
    s.sku_key,
    s.source_variant_id,
    o.offer_id,
    o.catalog_track,
    o.is_first_party,
    o.currency,
    CAST(o.list_price AS TEXT) AS list_price,
    CAST(o.merchant_effective_price AS TEXT) AS merchant_effective_price,
    CAST(o.estimated_best_price AS TEXT) AS estimated_best_price,
    o.availability,
    o.price_checked_at
FROM catalog_products p
JOIN catalog_skus s
  ON s.product_key = p.product_key
 AND s.merchant_id = p.merchant_id
 AND s.platform = p.platform
 AND s.source_product_id = p.source_product_id
JOIN catalog_offers o
  ON o.product_key = p.product_key
 AND o.sku_key = s.sku_key
 AND o.merchant_id = p.merchant_id
WHERE p.suppressed_at IS NULL
  AND p.suppression_reason IS NULL
  AND s.suppressed_at IS NULL
  AND s.suppression_reason IS NULL
  AND o.suppressed_at IS NULL
  AND o.suppression_reason IS NULL
  AND s.source_variant_id = :variant_id
  AND UPPER(TRIM(COALESCE(o.currency, ''))) = :currency
  AND rtrim(
      regexp_replace(
          regexp_replace(
              split_part(split_part(LOWER(TRIM(COALESCE(p.canonical_url, ''))), '?', 1), '#', 1),
              '^https?://(www\.)?',
              ''
          ),
          '^([^/:]+)' || chr(58) || '443(/|$)',
          '\1\2'
      ),
      '/'
  ) = :host_and_path
ORDER BY o.offer_id
LIMIT :match_limit
"""

_SELECT_CANDIDATES_SQLITE_SQL = r"""
SELECT
    p.product_key,
    p.canonical_url,
    p.merchant_id,
    p.platform,
    p.source_product_id,
    p.catalog_track AS product_catalog_track,
    s.sku_key,
    s.source_variant_id,
    o.offer_id,
    o.catalog_track,
    o.is_first_party,
    o.currency,
    CAST(o.list_price AS TEXT) AS list_price,
    CAST(o.merchant_effective_price AS TEXT) AS merchant_effective_price,
    CAST(o.estimated_best_price AS TEXT) AS estimated_best_price,
    o.availability,
    o.price_checked_at
FROM catalog_products p
JOIN catalog_skus s
  ON s.product_key = p.product_key
 AND s.merchant_id = p.merchant_id
 AND s.platform = p.platform
 AND s.source_product_id = p.source_product_id
JOIN catalog_offers o
  ON o.product_key = p.product_key
 AND o.sku_key = s.sku_key
 AND o.merchant_id = p.merchant_id
WHERE p.suppressed_at IS NULL
  AND p.suppression_reason IS NULL
  AND s.suppressed_at IS NULL
  AND s.suppression_reason IS NULL
  AND o.suppressed_at IS NULL
  AND o.suppression_reason IS NULL
  AND s.source_variant_id = :variant_id
  AND UPPER(TRIM(COALESCE(o.currency, ''))) = :currency
  AND (
      LOWER(TRIM(COALESCE(p.canonical_url, ''))) IN (
          :url_https, :url_https_slash,
          :url_https_www, :url_https_www_slash,
          :url_https_443, :url_https_443_slash,
          :url_https_www_443, :url_https_www_443_slash,
          :url_http, :url_http_slash,
          :url_http_www, :url_http_www_slash
      )
      OR LOWER(TRIM(COALESCE(p.canonical_url, ''))) LIKE :like_https_q ESCAPE '\'
      OR LOWER(TRIM(COALESCE(p.canonical_url, ''))) LIKE :like_https_f ESCAPE '\'
      OR LOWER(TRIM(COALESCE(p.canonical_url, ''))) LIKE :like_https_sq ESCAPE '\'
      OR LOWER(TRIM(COALESCE(p.canonical_url, ''))) LIKE :like_https_sf ESCAPE '\'
      OR LOWER(TRIM(COALESCE(p.canonical_url, ''))) LIKE :like_https_www_q ESCAPE '\'
      OR LOWER(TRIM(COALESCE(p.canonical_url, ''))) LIKE :like_https_www_f ESCAPE '\'
      OR LOWER(TRIM(COALESCE(p.canonical_url, ''))) LIKE :like_https_www_sq ESCAPE '\'
      OR LOWER(TRIM(COALESCE(p.canonical_url, ''))) LIKE :like_https_www_sf ESCAPE '\'
      OR LOWER(TRIM(COALESCE(p.canonical_url, ''))) LIKE :like_http_q ESCAPE '\'
      OR LOWER(TRIM(COALESCE(p.canonical_url, ''))) LIKE :like_http_f ESCAPE '\'
      OR LOWER(TRIM(COALESCE(p.canonical_url, ''))) LIKE :like_http_sq ESCAPE '\'
      OR LOWER(TRIM(COALESCE(p.canonical_url, ''))) LIKE :like_http_sf ESCAPE '\'
      OR LOWER(TRIM(COALESCE(p.canonical_url, ''))) LIKE :like_http_www_q ESCAPE '\'
      OR LOWER(TRIM(COALESCE(p.canonical_url, ''))) LIKE :like_http_www_f ESCAPE '\'
      OR LOWER(TRIM(COALESCE(p.canonical_url, ''))) LIKE :like_http_www_sq ESCAPE '\'
      OR LOWER(TRIM(COALESCE(p.canonical_url, ''))) LIKE :like_http_www_sf ESCAPE '\'
  )
ORDER BY o.offer_id
LIMIT :match_limit
"""

_UPDATE_OFFER_PG_SQL = """
UPDATE catalog_offers
   SET list_price = :price,
       merchant_effective_price = :price,
       estimated_best_price = :price,
       availability = :availability,
       price_checked_at = :observed_at,
       updated_at = CURRENT_TIMESTAMP
 WHERE offer_id = :offer_id
   AND suppressed_at IS NULL
   AND suppression_reason IS NULL
   AND UPPER(TRIM(COALESCE(currency, ''))) = :currency
   AND (
       NOT COALESCE(is_first_party, FALSE)
       OR LOWER(TRIM(COALESCE(catalog_track, ''))) = 'external_referral'
   )
   AND list_price IS NOT DISTINCT FROM :old_list_price
   AND merchant_effective_price IS NOT DISTINCT FROM :old_effective_price
   AND estimated_best_price IS NOT DISTINCT FROM :old_estimated_price
   AND availability IS NOT DISTINCT FROM :old_availability
   AND price_checked_at IS NOT DISTINCT FROM :old_price_checked_at
   AND (price_checked_at IS NULL OR price_checked_at < :observed_at)
   AND product_key = :old_product_key
   AND sku_key = :old_sku_key
   AND EXISTS (
       SELECT 1
         FROM catalog_products p
         JOIN catalog_skus s ON s.product_key = p.product_key
        WHERE p.product_key = :old_product_key
          AND s.sku_key = :old_sku_key
          AND s.source_variant_id = :old_source_variant_id
          AND p.canonical_url = :old_canonical_url
          AND p.merchant_id = :old_merchant_id AND s.merchant_id = :old_merchant_id
          AND p.platform = :old_platform AND s.platform = :old_platform
          AND p.source_product_id = :old_source_product_id AND s.source_product_id = :old_source_product_id
          AND p.catalog_track = :old_product_track
          AND p.suppressed_at IS NULL AND p.suppression_reason IS NULL
          AND s.suppressed_at IS NULL AND s.suppression_reason IS NULL
          FOR SHARE OF p, s NOWAIT
   )
   AND merchant_id = :old_merchant_id
   AND catalog_track = :old_offer_track
   AND is_first_party = :old_first_party
RETURNING offer_id
"""

_UPDATE_OFFER_SQLITE_SQL = """
UPDATE catalog_offers
   SET list_price = :price,
       merchant_effective_price = :price,
       estimated_best_price = :price,
       availability = :availability,
       price_checked_at = :observed_at,
       updated_at = CURRENT_TIMESTAMP
 WHERE offer_id = :offer_id
   AND suppressed_at IS NULL
   AND suppression_reason IS NULL
   AND UPPER(TRIM(COALESCE(currency, ''))) = :currency
   AND (
       COALESCE(is_first_party, 0) = 0
       OR LOWER(TRIM(COALESCE(catalog_track, ''))) = 'external_referral'
   )
   AND list_price IS :old_list_price
   AND merchant_effective_price IS :old_effective_price
   AND estimated_best_price IS :old_estimated_price
   AND availability IS :old_availability
   AND price_checked_at IS :old_price_checked_at
   AND product_key = :old_product_key
   AND sku_key = :old_sku_key
   AND EXISTS (
       SELECT 1
         FROM catalog_products p
         JOIN catalog_skus s ON s.product_key = p.product_key
        WHERE p.product_key = :old_product_key
          AND s.sku_key = :old_sku_key
          AND s.source_variant_id = :old_source_variant_id
          AND p.canonical_url = :old_canonical_url
          AND p.merchant_id = :old_merchant_id AND s.merchant_id = :old_merchant_id
          AND p.platform = :old_platform AND s.platform = :old_platform
          AND p.source_product_id = :old_source_product_id AND s.source_product_id = :old_source_product_id
          AND p.catalog_track = :old_product_track
          AND p.suppressed_at IS NULL AND p.suppression_reason IS NULL
          AND s.suppressed_at IS NULL AND s.suppression_reason IS NULL
   )
   AND merchant_id = :old_merchant_id
   AND catalog_track = :old_offer_track
   AND is_first_party = :old_first_party
RETURNING offer_id
"""


class _Raced(Exception):
    """A matching offer changed between read and compare-and-set update."""


@dataclass(frozen=True)
class _ValidatedObservation:
    host: str
    canonical_path: str
    variant_id: str
    observed_price_minor: int
    major_price: Decimal
    available: bool
    availability: str
    currency: str
    market: str
    observed_at: datetime


def writeback_mode() -> str:
    """Return 'off' | 'shadow' | 'on' from STOREFRONT_READ_PRICE_WRITEBACK (read per call)."""
    raw = (os.getenv(STOREFRONT_READ_PRICE_WRITEBACK_ENV) or "").strip().lower()
    return raw if raw in WRITEBACK_MODES else "off"


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_utc_datetime(value: Any) -> Optional[datetime]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return _as_utc(value)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw[-1] in ("Z", "z"):
            raw = raw[:-1] + "+00:00"
        try:
            return _as_utc(datetime.fromisoformat(raw))
        except ValueError:
            return None
    return None


def _decimal_text(value: Any) -> Optional[str]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float):
        return repr(value)
    return str(value)


def _decimal_or_none(value: Any) -> Optional[Decimal]:
    text = _decimal_text(value)
    if text is None:
        return None
    stripped = text.strip()
    if not stripped:
        return None
    try:
        dec = Decimal(stripped)
    except InvalidOperation:
        return None
    return dec if dec.is_finite() else None


def _major_decimal(minor: int, currency: str) -> Decimal:
    exponent = 0 if minor_to_major(1, currency) == 1 else 2
    quant = Decimal(1) if exponent == 0 else Decimal("0.01")
    return minor_to_major(minor, currency).quantize(quant)


def _has_bad_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in text)


def _normalize_domain(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    if not raw or raw != raw.strip() or _has_bad_chars(raw):
        return None
    if any(ch in raw for ch in ("/", "\\", "?", "#", "@", ":")):
        return None
    host = raw.lower()
    if host.startswith("www."):
        host = host[4:]
    if not _HOST_RE.fullmatch(host):
        return None
    return host


def _canonical_url_key(
    raw: Any,
    *,
    allow_http: bool = False,
    allow_query_fragment: bool = False,
) -> Optional[Tuple[str, str]]:
    if not isinstance(raw, str):
        return None
    if not raw or raw != raw.strip() or _has_bad_chars(raw) or "\\" in raw:
        return None
    if not allow_query_fragment and ("?" in raw or "#" in raw):
        return None
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme == "https":
        if not raw[:8].lower() == "https://":
            return None
        default_port = "443"
    elif allow_http and scheme == "http":
        if not raw[:7].lower() == "http://":
            return None
        default_port = "80"
    else:
        return None
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return None
    netloc_host, sep, raw_port = parts.netloc.partition(":")
    if sep and raw_port != default_port:
        return None
    if not allow_http and sep and raw_port != "443":
        return None
    if allow_http and scheme == "http" and sep:
        # Reject explicit non-default or ambiguous ports on stored canonical URLs.
        return None
    host = _normalize_domain(netloc_host)
    if host is None:
        return None
    path = parts.path
    if not path.startswith("/") or "//" in path:
        return None
    segments = path.split("/")
    if any(seg in (".", "..") for seg in segments):
        return None
    canonical_path = path.rstrip("/").lower()
    if not canonical_path or canonical_path == "/":
        return None
    return host, canonical_path


def _stored_variant_matches(url: str, variant_id: str) -> bool:
    """Ignore only known tracking fields. Never discard a contradictory selector."""
    try:
        parts = urlsplit(url)
        if parts.fragment and parts.fragment.lower() not in {"details", "reviews", "description"}:
            return False
        if ";" in parts.query or re.search(r"%(?![0-9a-fA-F]{2})", parts.query):
            return False
        pairs = parse_qsl(
            parts.query, keep_blank_values=True, strict_parsing=True, errors="strict", max_num_fields=32
        )
    except ValueError:
        return False
    seen = False
    for key, value in pairs:
        name = key.lower()
        if name in {"ref", "utm_source", "utm_medium", "utm_campaign", "utm_id", "utm_term", "utm_content"}:
            continue
        if name not in {"variant", "variant_id", "variantid", "sku", "sku_id", "skuid", "variation_id"}:
            return False
        if seen or value != variant_id:
            return False
        seen = True
    return True


def _validate_observation(
    observation: Any,
    *,
    cached_at: Any,
    now: Optional[datetime],
) -> Tuple[Optional[_ValidatedObservation], Optional[str]]:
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

    raw_minor = observation.get("observed_price_minor")
    if type(raw_minor) is not int or not (0 < raw_minor <= MAX_AMOUNT_MINOR):
        return None, "invalid_price"

    raw_available = observation.get("available")
    if type(raw_available) is not bool:
        return None, "invalid_available"

    raw_market = observation.get("market")
    raw_currency = observation.get("currency")
    if not isinstance(raw_market, str) or not isinstance(raw_currency, str):
        return None, "market_currency_mismatch"
    market = raw_market.strip().upper()
    currency = raw_currency.strip().upper()
    if not market or market not in market_registry.served_markets():
        return None, "unsupported_market"
    expected_currency = market_registry.currency_for(market)
    if not expected_currency or currency != expected_currency:
        return None, "market_currency_mismatch"

    merchant_domain = _normalize_domain(observation.get("merchant_domain"))
    if merchant_domain is None:
        return None, "invalid_merchant_domain"

    url_key = _canonical_url_key(observation.get("product_url"), allow_http=False, allow_query_fragment=False)
    if url_key is None or url_key[0] != merchant_domain:
        return None, "invalid_product_url"
    host, canonical_path = url_key

    raw_variant_id = observation.get("variant_id")
    if (
        not isinstance(raw_variant_id, str)
        or not (0 < len(raw_variant_id) <= _MAX_VARIANT_ID_LEN)
        or raw_variant_id != raw_variant_id.strip()
        or not raw_variant_id.isprintable()
        or any(ch.isspace() for ch in raw_variant_id)
    ):
        return None, "invalid_variant_id"

    observed_at = _as_utc(now) if isinstance(now, datetime) else datetime.now(timezone.utc)
    return (
        _ValidatedObservation(
            host=host,
            canonical_path=canonical_path,
            variant_id=raw_variant_id,
            observed_price_minor=raw_minor,
            major_price=_major_decimal(raw_minor, currency),
            available=raw_available,
            availability="in_stock" if raw_available else "out_of_stock",
            currency=currency,
            market=market,
            observed_at=observed_at,
        ),
        None,
    )


def _is_eligible_offer(row: Mapping[str, Any]) -> bool:
    """Connected first-party merchant offers are strictly off-limits.

    Eligible ONLY when:
      NOT COALESCE(is_first_party, FALSE)
      OR LOWER(TRIM(COALESCE(catalog_track, ''))) = 'external_referral'
    """
    is_first_party = bool(row.get("is_first_party"))
    track = str(row.get("catalog_track") or "").strip().lower()
    return (not is_first_party) or track == "external_referral"


def _row_effective_minor(row: Mapping[str, Any], currency: str) -> Optional[int]:
    for col in ("merchant_effective_price", "estimated_best_price", "list_price"):
        val = amount_minor_or_none(_decimal_text(row.get(col)), currency)
        if val is not None:
            return val
    return None


def _row_price_fields_match(row: Mapping[str, Any], obs: _ValidatedObservation) -> bool:
    eff = amount_minor_or_none(_decimal_text(row.get("merchant_effective_price")), obs.currency)
    est = amount_minor_or_none(_decimal_text(row.get("estimated_best_price")), obs.currency)
    lst = amount_minor_or_none(_decimal_text(row.get("list_price")), obs.currency)
    return (
        eff == obs.observed_price_minor
        and est == obs.observed_price_minor
        and lst == obs.observed_price_minor
    )


def _row_any_price_changed(row: Mapping[str, Any], obs: _ValidatedObservation) -> bool:
    if _row_effective_minor(row, obs.currency) != obs.observed_price_minor:
        return True
    for col in ("list_price", "merchant_effective_price", "estimated_best_price"):
        if row.get(col) is None:
            continue
        if amount_minor_or_none(_decimal_text(row.get(col)), obs.currency) != obs.observed_price_minor:
            return True
    return False


def _row_availability_matches(row: Mapping[str, Any], obs: _ValidatedObservation) -> bool:
    raw = row.get("availability")
    return isinstance(raw, str) and raw.strip().lower() == obs.availability


def _sqlite_candidate_params(obs: _ValidatedObservation) -> Dict[str, Any]:
    https_base = f"https://{obs.host}{obs.canonical_path}"
    https_www_base = f"https://www.{obs.host}{obs.canonical_path}"
    https_443_base = f"https://{obs.host}:443{obs.canonical_path}"
    https_www_443_base = f"https://www.{obs.host}:443{obs.canonical_path}"
    http_base = f"http://{obs.host}{obs.canonical_path}"
    http_www_base = f"http://www.{obs.host}{obs.canonical_path}"
    e_https = _escape_like(https_base)
    e_https_www = _escape_like(https_www_base)
    e_http = _escape_like(http_base)
    e_http_www = _escape_like(http_www_base)
    return {
        "variant_id": obs.variant_id,
        "currency": obs.currency,
        "match_limit": _MATCH_LIMIT,
        "url_https": https_base,
        "url_https_slash": https_base + "/",
        "url_https_www": https_www_base,
        "url_https_www_slash": https_www_base + "/",
        "url_https_443": https_443_base,
        "url_https_443_slash": https_443_base + "/",
        "url_https_www_443": https_www_443_base,
        "url_https_www_443_slash": https_www_443_base + "/",
        "url_http": http_base,
        "url_http_slash": http_base + "/",
        "url_http_www": http_www_base,
        "url_http_www_slash": http_www_base + "/",
        "like_https_q": e_https + "?%",
        "like_https_f": e_https + "#%",
        "like_https_sq": e_https + "/?%",
        "like_https_sf": e_https + "/#%",
        "like_https_www_q": e_https_www + "?%",
        "like_https_www_f": e_https_www + "#%",
        "like_https_www_sq": e_https_www + "/?%",
        "like_https_www_sf": e_https_www + "/#%",
        "like_http_q": e_http + "?%",
        "like_http_f": e_http + "#%",
        "like_http_sq": e_http + "/?%",
        "like_http_sf": e_http + "/#%",
        "like_http_www_q": e_http_www + "?%",
        "like_http_www_f": e_http_www + "#%",
        "like_http_www_sq": e_http_www + "/?%",
        "like_http_www_sf": e_http_www + "/#%",
    }


def _log_event(
    *,
    mode: str,
    outcome: str,
    matched_offers: int = 0,
    eligible_offers: int = 0,
    updated_offers: int = 0,
    skipped_offers: int = 0,
    price_changed: bool = False,
    error_type: Optional[str] = None,
) -> None:
    record: Dict[str, Any] = {
        "event": "storefront_read_price_writeback",
        "mode": mode,
        "outcome": outcome,
        "matched_offers": matched_offers,
        "eligible_offers": eligible_offers,
        "updated_offers": updated_offers,
        "skipped_offers": skipped_offers,
        "price_changed": price_changed,
    }
    if error_type is not None:
        record["error_type"] = error_type
    logger.info(json.dumps(record, sort_keys=True))


async def _read_candidates(obs: _ValidatedObservation) -> List[Dict[str, Any]]:
    if IS_POSTGRES:
        raw_rows = await database.fetch_all(
            _SELECT_CANDIDATES_PG_SQL,
            {
                "variant_id": obs.variant_id,
                "currency": obs.currency,
                "host_and_path": f"{obs.host}{obs.canonical_path}",
                "match_limit": _MATCH_LIMIT,
            },
        )
    else:
        raw_rows = await database.fetch_all(
            _SELECT_CANDIDATES_SQLITE_SQL,
            _sqlite_candidate_params(obs),
        )
    return [dict(r) for r in raw_rows or []]


async def _fetch_matching_rows(obs: _ValidatedObservation) -> List[Dict[str, Any]]:
    rows = await _read_candidates(obs)
    # Never filter away evidence that the SQL result may have been truncated.
    return rows if len(rows) >= _MATCH_LIMIT else _matching_rows(rows, obs)


def _matching_rows(rows: List[Dict[str, Any]], obs: _ValidatedObservation) -> List[Dict[str, Any]]:
    return [
        row
        for row in rows
        if _canonical_url_key(row.get("canonical_url"), allow_http=True, allow_query_fragment=True)
        == (obs.host, obs.canonical_path)
        and _stored_variant_matches(row["canonical_url"], obs.variant_id)
        and row.get("source_variant_id") == obs.variant_id
        and str(row.get("currency") or "").strip().upper() == obs.currency
    ]


async def _update_offer_cas(row: Mapping[str, Any], obs: _ValidatedObservation) -> bool:
    # Bind both edges of the offer -> SKU -> product chain, including the
    # merchant. A recycled offer ID and equal amounts do not prove identity.
    identity = {
        "old_product_key": row["product_key"],
        "old_sku_key": row["sku_key"],
        "old_source_variant_id": row["source_variant_id"],
        "old_canonical_url": row["canonical_url"],
        "old_merchant_id": row["merchant_id"],
        "old_platform": row["platform"],
        "old_source_product_id": row["source_product_id"],
        "old_product_track": row["product_catalog_track"],
        "old_offer_track": row["catalog_track"],
        "old_first_party": row["is_first_party"],
    }
    if IS_POSTGRES:
        written = await database.fetch_one(
            _UPDATE_OFFER_PG_SQL,
            {
                "offer_id": row["offer_id"],
                "currency": obs.currency,
                "price": obs.major_price,
                "availability": obs.availability,
                "observed_at": obs.observed_at,
                "old_list_price": _decimal_or_none(row.get("list_price")),
                "old_effective_price": _decimal_or_none(row.get("merchant_effective_price")),
                "old_estimated_price": _decimal_or_none(row.get("estimated_best_price")),
                "old_availability": row.get("availability"),
                "old_price_checked_at": row.get("price_checked_at"),
                **identity,
            },
        )
    else:
        old_list = _decimal_or_none(row.get("list_price"))
        old_eff = _decimal_or_none(row.get("merchant_effective_price"))
        old_est = _decimal_or_none(row.get("estimated_best_price"))
        written = await database.fetch_one(
            _UPDATE_OFFER_SQLITE_SQL,
            {
                "offer_id": row["offer_id"],
                "currency": obs.currency,
                "price": float(obs.major_price),
                "availability": obs.availability,
                "observed_at": obs.observed_at.isoformat(),
                "old_list_price": float(old_list) if old_list is not None else None,
                "old_effective_price": float(old_eff) if old_eff is not None else None,
                "old_estimated_price": float(old_est) if old_est is not None else None,
                "old_availability": row.get("availability"),
                "old_price_checked_at": row.get("price_checked_at"),
                **identity,
            },
        )
    return written is not None


async def observe_live_product_read(
    observation: Mapping[str, Any],
    *,
    cached_at: Any = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Validate and optionally write back a fresh single-variant storefront product read.

    Never inserts catalog rows. Never mutates connected first-party merchant offers.
    Never raises: errors are logged as counts/outcome/error_type only.
    """
    mode = writeback_mode()
    if mode == "off":
        return {
            "mode": "off",
            "outcome": "disabled",
            "matched_offers": 0,
            "eligible_offers": 0,
            "updated_offers": 0,
            "skipped_offers": 0,
            "price_changed": False,
        }

    obs, invalid_reason = _validate_observation(observation, cached_at=cached_at, now=now)
    if obs is None:
        outcome = invalid_reason or "invalid_observation"
        _log_event(mode=mode, outcome=outcome)
        return {
            "mode": mode,
            "outcome": outcome,
            "matched_offers": 0,
            "eligible_offers": 0,
            "updated_offers": 0,
            "skipped_offers": 0,
            "price_changed": False,
        }

    try:
        matched = await _fetch_matching_rows(obs)
        if len(matched) >= _MATCH_LIMIT:
            _log_event(mode=mode, outcome="ambiguous_target", matched_offers=len(matched))
            return {
                "mode": mode,
                "outcome": "ambiguous_target",
                "matched_offers": len(matched),
                "eligible_offers": 0,
                "updated_offers": 0,
                "skipped_offers": len(matched),
                "price_changed": False,
            }

        if not matched:
            _log_event(mode=mode, outcome="no_match")
            return {
                "mode": mode,
                "outcome": "no_match",
                "matched_offers": 0,
                "eligible_offers": 0,
                "updated_offers": 0,
                "skipped_offers": 0,
                "price_changed": False,
            }

        product_keys = {str(r.get("product_key") or "") for r in matched}
        sku_keys = {str(r.get("sku_key") or "") for r in matched}
        if len(product_keys) != 1 or len(sku_keys) != 1:
            _log_event(
                mode=mode,
                outcome="ambiguous_target",
                matched_offers=len(matched),
                skipped_offers=len(matched),
            )
            return {
                "mode": mode,
                "outcome": "ambiguous_target",
                "matched_offers": len(matched),
                "eligible_offers": 0,
                "updated_offers": 0,
                "skipped_offers": len(matched),
                "price_changed": False,
            }

        eligible = [row for row in matched if _is_eligible_offer(row)]
        if not eligible:
            _log_event(
                mode=mode,
                outcome="ineligible_first_party",
                matched_offers=len(matched),
                skipped_offers=len(matched),
            )
            return {
                "mode": mode,
                "outcome": "ineligible_first_party",
                "matched_offers": len(matched),
                "eligible_offers": 0,
                "updated_offers": 0,
                "skipped_offers": len(matched),
                "price_changed": False,
            }

        to_update: List[Dict[str, Any]] = []
        stale_count = 0
        unchanged_count = 0
        price_changed = False
        for row in eligible:
            existing_checked = _parse_utc_datetime(row.get("price_checked_at"))
            if row.get("price_checked_at") is not None and (
                existing_checked is None or existing_checked > obs.observed_at
            ):
                stale_count += 1
                continue
            fields_match = _row_price_fields_match(row, obs) and _row_availability_matches(row, obs)
            if existing_checked is not None and existing_checked == obs.observed_at:
                if fields_match:
                    unchanged_count += 1
                else:
                    stale_count += 1
                continue
            if _row_any_price_changed(row, obs):
                price_changed = True
            to_update.append(row)

        if not to_update:
            outcome = "stale_existing_check" if stale_count > 0 and unchanged_count == 0 else "unchanged"
            _log_event(
                mode=mode,
                outcome=outcome,
                matched_offers=len(matched),
                eligible_offers=len(eligible),
                updated_offers=0,
                skipped_offers=len(matched),
                price_changed=False,
            )
            return {
                "mode": mode,
                "outcome": outcome,
                "matched_offers": len(matched),
                "eligible_offers": len(eligible),
                "updated_offers": 0,
                "skipped_offers": len(matched),
                "price_changed": False,
            }

        if mode == "shadow":
            _log_event(
                mode=mode,
                outcome="would_update",
                matched_offers=len(matched),
                eligible_offers=len(eligible),
                updated_offers=0,
                skipped_offers=len(matched) - len(to_update),
                price_changed=price_changed,
            )
            return {
                "mode": mode,
                "outcome": "would_update",
                "matched_offers": len(matched),
                "eligible_offers": len(eligible),
                "updated_offers": 0,
                "skipped_offers": len(matched) - len(to_update),
                "price_changed": price_changed,
            }

        try:
            async with database.transaction():
                # A second SKU or product could have appeared since the first read.
                # Recheck the whole ordered set before the per-offer compare-and-set.
                current = await _read_candidates(obs)
                if (len(current) >= _MATCH_LIMIT or _matching_rows(current, obs) != matched
                        or writeback_mode() != "on"):
                    raise _Raced()
                for row in to_update:
                    if not await _update_offer_cas(row, obs):
                        raise _Raced()
        except _Raced:
            _log_event(
                mode=mode,
                outcome="raced",
                matched_offers=len(matched),
                eligible_offers=len(eligible),
                updated_offers=0,
                skipped_offers=len(matched),
                price_changed=price_changed,
            )
            return {
                "mode": mode,
                "outcome": "raced",
                "matched_offers": len(matched),
                "eligible_offers": len(eligible),
                "updated_offers": 0,
                "skipped_offers": len(matched),
                "price_changed": price_changed,
            }

        updated_count = len(to_update)
        _log_event(
            mode=mode,
            outcome="updated",
            matched_offers=len(matched),
            eligible_offers=len(eligible),
            updated_offers=updated_count,
            skipped_offers=len(matched) - updated_count,
            price_changed=price_changed,
        )
        return {
            "mode": mode,
            "outcome": "updated",
            "matched_offers": len(matched),
            "eligible_offers": len(eligible),
            "updated_offers": updated_count,
            "skipped_offers": len(matched) - updated_count,
            "price_changed": price_changed,
        }
    except Exception as exc:  # noqa: BLE001 - fail-open hook must never raise
        _log_event(mode=mode, outcome="error", error_type=type(exc).__name__)
        return {
            "mode": mode,
            "outcome": "error",
            "matched_offers": 0,
            "eligible_offers": 0,
            "updated_offers": 0,
            "skipped_offers": 0,
            "price_changed": False,
        }


__all__ = [
    "STOREFRONT_READ_PRICE_WRITEBACK_ENV",
    "WRITEBACK_MODES",
    "observe_live_product_read",
    "writeback_mode",
]

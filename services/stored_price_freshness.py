"""Reusable 7-day stored-price freshness and exemption helpers.

Used by ``offers.resolve`` (``routes/agent_shop_gateway.py``) behind the
default-off tri-state switch ``BACKEND_OFFERS_OLD_PRICE_WITHHOLD``
(``off`` | ``shadow`` | ``on``).

Timestamp precedence (strict — never falls back to ``updated_at``,
``created_at``, ``destination_checked_at``, or ``snapshot.extracted_at``):

* ``catalog_offers`` rows: ``price_checked_at`` only (migration 246).
* ``external_product_seeds`` rows:
  1. ``row["price_checked_at"]``
  2. ``row["last_crawled_at"]`` (migration 202)
  3. ``seed_data["snapshot"]["price_checked_at"]``

The first present (non-``None``, non-blank) candidate is authoritative; if it
is unparseable the standing is ``undated``.

Exemption rules:

* Any offer whose price was verified live in-request
  (``merchant_price_verified is True``).
* Connected first-party merchant offers:
  - ``purchase_route == "internal_checkout"`` or
    ``source.type == "internal_product"``.
  - Rows/offers with truthy ``is_first_party`` whose ``catalog_track`` (when
    present and non-empty) equals ``"internal_merchant"``.
* External seed offers (``source.type == "external_seed"``) and seed mirrors
  with ``seed_kind='self'`` (``catalog_track == "external_referral"``, even
  when ``is_first_party`` is truthy) are **never** exempt unless
  ``merchant_price_verified is True``.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional

logger = logging.getLogger(__name__)

BACKEND_OFFERS_OLD_PRICE_WITHHOLD_ENV = "BACKEND_OFFERS_OLD_PRICE_WITHHOLD"
OLD_PRICE_WITHHOLD_MODES = frozenset({"off", "shadow", "on"})
# Matches EXTERNAL_REFERRAL_STALE_DAYS (7) / CRAWL_FRESH_DEFAULT_DAYS (7).
OLD_PRICE_MAX_AGE_SECONDS = 7 * 86400

# Underscore-prefixed helper keys attached only when mode != "off" and always
# stripped before returning so response schemas (including group-mode
# published ``price_checked_at``) are never altered.
INTERNAL_OFFER_FRESHNESS_KEYS = frozenset(
    {
        "_old_price_checked_at",
        "_old_price_catalog_track",
        "_old_price_skip",
    }
)


def old_price_withhold_mode(env_var: str) -> str:
    """Read a tri-state old-price withhold switch per call.

    Returns ``'off' | 'shadow' | 'on'``. Empty or unknown values fall back to
    ``'off'``.
    """
    raw = (os.getenv(env_var) or "").strip().lower()
    if raw in OLD_PRICE_WITHHOLD_MODES:
        return raw
    return "off"


def backend_offers_old_price_withhold_mode() -> str:
    """Tri-state switch for ``offers.resolve`` (``BACKEND_OFFERS_OLD_PRICE_WITHHOLD``)."""
    return old_price_withhold_mode(BACKEND_OFFERS_OLD_PRICE_WITHHOLD_ENV)


def is_missing_column_error(exc: BaseException, column: str) -> bool:
    """Return True when a Postgres or SQLite error indicates ``column`` is absent."""
    code = (
        getattr(exc, "sqlstate", None)
        or getattr(exc, "pgcode", None)
        or getattr(getattr(exc, "orig", None), "sqlstate", None)
        or getattr(getattr(exc, "orig", None), "pgcode", None)
    )
    message = str(exc).lower()
    col = column.lower()
    return col in message and (
        code == "42703"
        or "does not exist" in message
        or "no such column" in message
    )


def as_utc(dt: datetime) -> datetime:
    """Normalize a naive (assumed UTC) or tz-aware datetime to UTC."""
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_price_checked_at(value: Any) -> Optional[datetime]:
    """Parse a price-verification timestamp (datetime or ISO-8601 string) as UTC."""
    if value is None or isinstance(value, bool):
        return None
    dt: Optional[datetime] = None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw[-1] in ("Z", "z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
    else:
        return None
    try:
        return as_utc(dt)
    except (ValueError, OverflowError):
        # A syntactically valid offset can move year 1 or 9999 outside UTC's range.
        return None


def _is_present_timestamp(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str) and not value.strip():
        return False
    return True


def extract_external_seed_price_checked_at(
    row: Mapping[str, Any],
    seed_data: Optional[Mapping[str, Any]] = None,
) -> Any:
    """Select the authoritative price-check timestamp for an external seed row.

    Precedence:
    1. ``row["price_checked_at"]``
    2. ``row["last_crawled_at"]``
    3. ``seed_data["snapshot"]["price_checked_at"]``

    Never falls back to ``updated_at``, ``created_at``, ``destination_checked_at``,
    or ``snapshot.extracted_at``.
    """
    for candidate in (row.get("price_checked_at"), row.get("last_crawled_at")):
        if _is_present_timestamp(candidate):
            return candidate

    effective_seed_data: Optional[Mapping[str, Any]] = (
        seed_data if isinstance(seed_data, Mapping) else None
    )
    if effective_seed_data is None and isinstance(row.get("seed_data"), Mapping):
        effective_seed_data = row.get("seed_data")
    snapshot = (
        effective_seed_data.get("snapshot")
        if effective_seed_data is not None
        else None
    )
    if isinstance(snapshot, Mapping):
        snap_ts = snapshot.get("price_checked_at")
        if _is_present_timestamp(snap_ts):
            return snap_ts
    return None


def is_exempt_first_party_offer(row: Mapping[str, Any]) -> bool:
    """Return True for connected first-party merchant offers exempt from the 7-day rule.

    External seed rows (``source.type == 'external_seed'``) and seed mirrors
    with ``seed_kind='self'`` (``catalog_track == 'external_referral'`` alongside
    ``is_first_party=True``) are **not** exempt. Minimal schemas or mocks that
    omit ``catalog_track`` fall back to ``bool(is_first_party)`` for non-seed
    rows.
    """
    source = row.get("source") if isinstance(row.get("source"), Mapping) else {}
    purchase_route = str(row.get("purchase_route") or "").strip().lower()
    source_type = str(source.get("type") or "").strip().lower()

    if purchase_route == "internal_checkout" or source_type == "internal_product":
        return True
    if source_type == "external_seed":
        return False

    if "is_first_party" in row:
        first_party = bool(row.get("is_first_party"))
    else:
        first_party = bool(source.get("is_first_party"))
    if not first_party:
        return False

    if "_old_price_catalog_track" in row:
        raw_track = row.get("_old_price_catalog_track")
    elif "catalog_track" in row:
        raw_track = row.get("catalog_track")
    else:
        raw_track = source.get("catalog_track")

    if raw_track is None:
        return True
    track = str(raw_track).strip().lower()
    if not track:
        return True
    return track == "internal_merchant"


def is_exempt_offer(row: Mapping[str, Any]) -> bool:
    """Return True if an offer is exempt (live-verified or connected first-party)."""
    if row.get("merchant_price_verified") is True:
        return True
    return is_exempt_first_party_offer(row)


def classify_offer_price_standing(
    row: Mapping[str, Any],
    *,
    now_utc: datetime,
) -> str:
    """Return ``'exempt' | 'fresh' | 'stale' | 'undated'`` under the 7-day rule."""
    if is_exempt_offer(row):
        return "exempt"
    raw_checked = (
        row.get("_old_price_checked_at")
        if "_old_price_checked_at" in row
        else row.get("price_checked_at")
    )
    checked = parse_price_checked_at(raw_checked)
    if checked is None:
        return "undated"
    if (as_utc(now_utc) - checked).total_seconds() > OLD_PRICE_MAX_AGE_SECONDS:
        return "stale"
    return "fresh"


def strip_internal_freshness_fields(row: Mapping[str, Any]) -> Dict[str, Any]:
    """Return a copy of ``row`` without internal-only freshness helper keys."""
    return {k: v for k, v in row.items() if k not in INTERNAL_OFFER_FRESHNESS_KEYS}


def apply_offers_old_price_withhold(
    offers: List[Dict[str, Any]],
    *,
    mode: str,
    now: Optional[datetime] = None,
    event_name: str = "backend_offers_old_price_withhold",
) -> List[Dict[str, Any]]:
    """Classify candidate offers, emit one structured JSON log, and strip helper keys.

    * ``off``: returns ``offers`` untouched with no log.
    * ``shadow``: returns all offers (stripped of internal helper keys).
    * ``on``: drops ``stale`` and ``undated`` non-exempt offers (rows flagged
      ``_old_price_skip`` due to a missing DB column are kept).
    """
    if mode == "off":
        return offers

    now_utc = as_utc(now) if isinstance(now, datetime) else datetime.now(timezone.utc)
    kept_offers: List[Dict[str, Any]] = []
    all_clean_offers: List[Dict[str, Any]] = []
    withheld_stale = 0
    withheld_undated = 0

    for row in offers:
        clean = strip_internal_freshness_fields(row)
        all_clean_offers.append(clean)
        if row.get("_old_price_skip"):
            kept_offers.append(clean)
            continue
        standing = classify_offer_price_standing(row, now_utc=now_utc)
        if standing == "stale":
            withheld_stale += 1
        elif standing == "undated":
            withheld_undated += 1
        else:
            kept_offers.append(clean)

    logger.info(
        json.dumps(
            {
                "event": event_name,
                "mode": mode,
                "total_offers": len(offers),
                "kept_offers": len(kept_offers),
                "withheld_stale": withheld_stale,
                "withheld_undated": withheld_undated,
            },
            sort_keys=True,
        )
    )
    return kept_offers if mode == "on" else all_clean_offers

"""Read-only transaction-verified offers from completed AgenPaz orders (migration 332).

Default-off switch: ``OFFERS_RESOLVE_TRANSACTION_OUTCOMES = off (default) | on``, read per call,
and always off in the partner sandbox (``config.platform.is_sandbox()``).

This is the single audited read-only MerchPaz module permitted to query
``public.agenpaz_order_outcomes`` (enforced by ``tests/test_agenpaz_order_outcomes.py``). It never
writes to any table and never touches ``catalog_products``, ``catalog_offers``, or
``external_product_seeds`` — keeping ``shopify_link_evidence._known`` and dynamic AgenPaz checkout
untouched.

Privacy and honesty contract:
  * Never selects or exposes ``purchase_id``, ``agent_id``, ``ordered_at``, ``written_at``,
    ``read_at``, ``outcome_code``, or exact ``ended_at``. Only the UTC ISO day ``YYYY-MM-DD``
    (``last_paid_day``) and aggregate ``completed_orders_30d`` leave this module.
  * Strictly reads ``outcome = 'completed' AND skip_reason IS NULL`` within the trailing 30 days
    (``ended_at >= cutoff``), matching the normalized target ``market_country`` and market currency.
  * Optionally reads ``public.agenpaz_store_verdicts`` (migration 331) in a separate short read
    transaction; an active negative standing verdict withholds the store's offers, an active
    positive verdict reports ``"positive"``, and absent/expired/unreadable verdicts report
    ``"unverified"``.
  * Withholds sellers excluded by ``services.seller_admission.exclusion_check`` or the caller's
    ``excluded_merchants`` set.
  * Standalone offers always carry ``transaction_verified: True`` and
    ``merchant_price_verified: False`` (historical paid price is transaction proof, never a live
    storefront quote; AgenPaz ``prepare_purchase`` still verifies live price before purchase).
  * Orders ``<= 7`` days old populate standard offer price fields (``price_stale: False``,
    ``price_as_of`` / ``last_paid_day``). Orders ``> 7`` and ``<= 30`` days old set
    ``price_stale: True`` and ``live_quote_required: True``, and withhold top-level ``price`` when
    ``BACKEND_OFFERS_OLD_PRICE_WITHHOLD=on`` while still surfacing ``last_paid_price``.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import parse_qsl

from config import platform as config_platform
from db import agenpaz_store_verdicts as store_verdicts
from db import database as db_core
from services import market_registry, offers_partner_input
from services.seller_admission import exclusion_check, row_keys
from services.stored_price_freshness import (
    OLD_PRICE_MAX_AGE_SECONDS,
    backend_offers_old_price_withhold_mode,
)
from utils.money import from_minor_units

logger = logging.getLogger(__name__)

TRANSACTION_OUTCOMES_ENV = "OFFERS_RESOLVE_TRANSACTION_OUTCOMES"
DEFAULT_MARKET = "US"
LOOKBACK_DAYS = 30
MAX_OUTCOME_ROWS = 200
MAX_HOSTS_PER_QUERY = 16
READ_TIMEOUT_MS = 150

# Module-level SQL constants passed directly to db.execute / db.fetch_all (SQL prepare gate).
_SET_READ_TIMEOUT_PG_SQL = "SET LOCAL statement_timeout = '150ms'"

_SELECT_OUTCOMES_PG_SQL = """
    SELECT ended_at,
           store_host,
           seller_id,
           platform,
           product_key,
           product_id,
           product_path,
           variant_id,
           item_ref,
           product_title,
           variant_title,
           brand,
           market_country,
           currency,
           unit_minor,
           quantity
      FROM public.agenpaz_order_outcomes
     WHERE outcome = 'completed'
       AND skip_reason IS NULL
       AND ended_at >= now() - (CAST(:days AS INTEGER) * INTERVAL '1 day')
       AND UPPER(market_country) = :market_country
       AND UPPER(currency) = :currency
       AND store_host = ANY(CAST(:store_hosts AS TEXT[]))
       AND product_path = ANY(CAST(:product_paths AS TEXT[]))
     ORDER BY ended_at DESC
     LIMIT :limit
"""

_SELECT_OUTCOMES_SQLITE_SQL = """
    SELECT ended_at,
           store_host,
           seller_id,
           platform,
           product_key,
           product_id,
           product_path,
           variant_id,
           item_ref,
           product_title,
           variant_title,
           brand,
           market_country,
           currency,
           unit_minor,
           quantity
      FROM agenpaz_order_outcomes
     WHERE outcome = 'completed'
       AND skip_reason IS NULL
       AND datetime(ended_at) >= datetime('now', '-' || :days || ' days')
       AND UPPER(market_country) = :market_country
       AND UPPER(currency) = :currency
       AND store_host = :store_host
     ORDER BY ended_at DESC
     LIMIT :limit
"""

_SELECT_VERDICTS_PG_SQL = """
    SELECT store_host,
           verdict,
           CAST(EXTRACT(EPOCH FROM (now() - checked_at)) AS DOUBLE PRECISION) AS age_seconds
      FROM public.agenpaz_store_verdicts
     WHERE store_host = ANY(CAST(:store_hosts AS TEXT[]))
       AND market_country = :market_country
       AND product_ref = ''
"""

_SELECT_VERDICTS_SQLITE_SQL = """
    SELECT store_host,
           verdict,
           ((julianday('now') - julianday(checked_at)) * 86400.0) AS age_seconds
      FROM agenpaz_store_verdicts
     WHERE store_host = :store_host
       AND market_country = :market_country
       AND product_ref = ''
"""


@dataclass(frozen=True)
class ProductUrlTarget:
    store_host: str
    canonical_path: str
    variant_id: Optional[str] = None


def transaction_outcomes_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """``OFFERS_RESOLVE_TRANSACTION_OUTCOMES=on``, read per call; always off in sandbox."""
    if config_platform.is_sandbox(env):
        return False
    source = os.environ if env is None else env
    return str(source.get(TRANSACTION_OUTCOMES_ENV) or "").strip().lower() == "on"


def _normalize_target_market(market: Optional[str]) -> Optional[Tuple[str, str]]:
    """Return ``(market_country, currency)`` from the market registry, or None if unknown."""
    raw = str(market or "").strip()
    country = market_registry.normalize_market(raw) if raw else DEFAULT_MARKET
    entry = market_registry.market_or_none(country)
    if not entry:
        return None
    currency = str(entry.get("currency") or "").strip().upper()
    if not currency:
        return None
    return country, currency


def normalize_outcome_product_path(raw_path: Any) -> Optional[str]:
    """Normalize a stored outcome ``product_path`` (bare Shopify handle or path) to ``/...``."""
    text = str(raw_path or "").strip()
    if not text:
        return None
    if not text.startswith("/"):
        text = "/products/" + text
    normalized = text.rstrip("/")
    return normalized or None


def _path_spellings_for_query(canonical_path: str) -> Set[str]:
    """All ``product_path`` spellings migration 332 rows may hold for ``canonical_path``."""
    spellings = {canonical_path, canonical_path + "/"}
    if canonical_path.startswith("/products/"):
        handle = canonical_path[len("/products/"):]
        if handle and "/" not in handle:
            spellings.add(handle)
    return spellings


def parse_product_url_target(
    raw_url: Any,
    *,
    reject_extra_query: bool = True,
) -> Optional[ProductUrlTarget]:
    """Parse an http(s) product URL into ``(store_host, canonical_path, variant_id)``.

    Refuses affiliate tracking hosts, homepages, fragment routes, custom ports, and (when
    ``reject_extra_query`` is True) non-tracking query keys other than ``variant`` so a store that
    keys products in the query string is never conflated across items.
    """
    split = offers_partner_input._split_url(raw_url)
    if split is None:
        return None
    _scheme, host, port_part, path, pairs, fragment = split
    if port_part or not path or fragment.startswith(("/", "!")):
        return None
    store_host = store_verdicts.fold(host)
    if not store_host or row_keys.row_domain_key((store_host,)) is None:
        return None
    canonical_path = path.rstrip("/")
    if not canonical_path:
        return None
    variants: List[str] = []
    for key, value in pairs:
        if offers_partner_input._is_tracking_key(key):
            continue
        if key == "variant":
            trimmed = value.strip()
            if trimmed:
                variants.append(trimmed)
            continue
        if reject_extra_query:
            return None
    unique_variants = set(variants)
    if len(unique_variants) > 1:
        return None
    variant_id = next(iter(unique_variants), None)
    return ProductUrlTarget(store_host=store_host, canonical_path=canonical_path, variant_id=variant_id)


def _row_dict(row: Any) -> Dict[str, Any]:
    if isinstance(row, Mapping):
        return dict(row)
    mapping = getattr(row, "_mapping", None)
    if mapping is not None:
        return dict(mapping)
    return dict(row)


def _parse_utc_datetime(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.endswith(("Z", "z")):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
    else:
        return None
    try:
        if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _use_postgres_timeout(db: Any) -> bool:
    return bool(db_core.IS_POSTGRES and hasattr(db, "transaction") and hasattr(db, "execute"))


async def _query_outcomes(
    db: Any,
    *,
    hosts: Sequence[str],
    path_spellings: Sequence[str],
    market_country: str,
    currency: str,
) -> List[Dict[str, Any]]:
    """Read-only bounded query on ``agenpaz_order_outcomes``; fails soft to ``[]``."""
    try:
        if _use_postgres_timeout(db):
            async with db.transaction():
                await db.execute(_SET_READ_TIMEOUT_PG_SQL)
                rows = await db.fetch_all(
                    _SELECT_OUTCOMES_PG_SQL,
                    {
                        "days": LOOKBACK_DAYS,
                        "market_country": market_country,
                        "currency": currency,
                        "store_hosts": list(hosts),
                        "product_paths": list(path_spellings),
                        "limit": MAX_OUTCOME_ROWS,
                    },
                )
            return [_row_dict(r) for r in (rows or [])]
        if db_core.IS_POSTGRES:
            rows = await db.fetch_all(
                _SELECT_OUTCOMES_PG_SQL,
                {
                    "days": LOOKBACK_DAYS,
                    "market_country": market_country,
                    "currency": currency,
                    "store_hosts": list(hosts),
                    "product_paths": list(path_spellings),
                    "limit": MAX_OUTCOME_ROWS,
                },
            )
            return [_row_dict(r) for r in (rows or [])]
        collected: List[Dict[str, Any]] = []
        for host in hosts:
            rows = await db.fetch_all(
                _SELECT_OUTCOMES_SQLITE_SQL,
                {
                    "days": LOOKBACK_DAYS,
                    "market_country": market_country,
                    "currency": currency,
                    "store_host": host,
                    "limit": MAX_OUTCOME_ROWS,
                },
            )
            collected.extend(_row_dict(r) for r in (rows or []))
        return collected
    except Exception as exc:  # noqa: BLE001 - fail-soft so offers.resolve never breaks without 332
        logger.warning(
            "transaction_verified_offers: outcomes read failed error_type=%s",
            type(exc).__name__,
        )
        return []


async def _query_store_verdicts(
    db: Any,
    *,
    hosts: Sequence[str],
    market_country: str,
) -> Dict[str, str]:
    """Optional read of ``agenpaz_store_verdicts`` in its own short read transaction.

    Returns ``{store_host: 'positive' | 'negative' | 'unverified'}``. Missing table, timeout, or
    any DB error fails soft to empty dict (treated as ``'unverified'``).
    """
    if not hosts:
        return {}
    try:
        if _use_postgres_timeout(db):
            async with db.transaction():
                await db.execute(_SET_READ_TIMEOUT_PG_SQL)
                rows = await db.fetch_all(
                    _SELECT_VERDICTS_PG_SQL,
                    {"store_hosts": list(hosts), "market_country": market_country},
                )
        elif db_core.IS_POSTGRES:
            rows = await db.fetch_all(
                _SELECT_VERDICTS_PG_SQL,
                {"store_hosts": list(hosts), "market_country": market_country},
            )
        else:
            rows = []
            for host in hosts:
                found = await db.fetch_all(
                    _SELECT_VERDICTS_SQLITE_SQL,
                    {"store_host": host, "market_country": market_country},
                )
                rows.extend(found or [])
    except Exception as exc:  # noqa: BLE001 - optional read; 331 absence never breaks offers.resolve
        logger.warning(
            "transaction_verified_offers: store verdicts read failed error_type=%s",
            type(exc).__name__,
        )
        return {}

    neg_ttl = store_verdicts.negative_seconds()
    pos_ttl = store_verdicts.positive_seconds()
    standings: Dict[str, str] = {}
    for raw in rows or []:
        row = _row_dict(raw)
        host = store_verdicts.fold(str(row.get("store_host") or ""))
        if not host:
            continue
        verdict = str(row.get("verdict") or "").strip().lower()
        try:
            age = float(row.get("age_seconds"))
        except (TypeError, ValueError):
            continue
        if verdict == "negative":
            standings[host] = "negative" if age <= neg_ttl else "unverified"
        elif verdict == "positive":
            standings[host] = "positive" if age <= pos_ttl else "unverified"
    return standings


def _build_offer_record(
    *,
    latest_row: Dict[str, Any],
    latest_ended_at: datetime,
    completed_orders_30d: int,
    store_host: str,
    canonical_path: str,
    variant_id: str,
    store_standing_verdict: str,
    now_utc: datetime,
    old_price_withhold_mode: str,
) -> Optional[Dict[str, Any]]:
    try:
        unit_minor = int(latest_row.get("unit_minor") or 0)
    except (TypeError, ValueError):
        return None
    currency = str(latest_row.get("currency") or "").strip().upper()
    if unit_minor <= 0 or not currency:
        return None

    amount = from_minor_units(unit_minor, currency)
    last_paid_day = latest_ended_at.strftime("%Y-%m-%d")
    age_seconds = max(0.0, (now_utc - latest_ended_at).total_seconds())
    is_stale = age_seconds > OLD_PRICE_MAX_AGE_SECONDS

    product_url = f"https://{store_host}{canonical_path}"
    seller_id = str(latest_row.get("seller_id") or "").strip() or None
    brand = str(latest_row.get("brand") or "").strip() or None
    product_title = str(latest_row.get("product_title") or "").strip() or None
    variant_title = str(latest_row.get("variant_title") or "").strip() or None
    product_id = str(latest_row.get("product_id") or "").strip() or None
    platform = str(latest_row.get("platform") or "").strip() or None
    raw_item_ref = str(latest_row.get("item_ref") or "").strip()
    if not raw_item_ref:
        named = store_verdicts.item_ref(store_host, canonical_path, variant_id)
        raw_item_ref = store_verdicts.product_ref(named) if named else f"{store_host}:{variant_id}"

    last_paid_price: Dict[str, Any] = {
        "amount": amount,
        "unit_minor": unit_minor,
        "currency": currency,
        "day": last_paid_day,
        "completed_orders_30d": completed_orders_30d,
    }
    withhold_current_price = is_stale and old_price_withhold_mode == "on"
    merchant_label = brand or store_host

    offer: Dict[str, Any] = {
        "offer_id": f"of:tx_verified:{raw_item_ref}",
        "merchant_id": seller_id,
        "merchant_name": merchant_label,
        "seller": merchant_label,
        "store_host": store_host,
        "product_url": product_url,
        "variant_id": variant_id,
        **({"variant_title": variant_title} if variant_title else {}),
        **({"title": product_title} if product_title else {}),
        **({"brand": brand} if brand else {}),
        "currency": currency,
        "price": None if withhold_current_price else amount,
        **({} if withhold_current_price else {"unit_minor": unit_minor}),
        "price_stale": is_stale,
        "price_as_of": last_paid_day,
        "last_paid_day": last_paid_day,
        "completed_orders_30d": completed_orders_30d,
        "last_paid_price": last_paid_price,
        "transaction_verified": True,
        "merchant_price_verified": False,
        "store_standing_verdict": store_standing_verdict,
        **({"live_quote_required": True} if is_stale else {}),
        "purchase_route": "affiliate_outbound",
        "source": {
            "type": "transaction_verified",
            "store_host": store_host,
            "canonical_url": product_url,
            "variant_id": variant_id,
            **({"platform": platform} if platform else {}),
            **({"product_id": product_id} if product_id else {}),
            **({"brand": brand} if brand else {}),
            **({"title": product_title} if product_title else {}),
        },
    }
    return offer


async def _fetch_grouped_offers(
    db: Any,
    targets: Sequence[Tuple[str, str]],
    *,
    market: Optional[str],
    variant_filter_by_target: Optional[Mapping[Tuple[str, str], Optional[str]]] = None,
    merchant_scope: Optional[str] = None,
    excluded_merchants: Iterable[str] = (),
    now: Optional[datetime] = None,
) -> List[Tuple[Tuple[str, str, str], Dict[str, Any]]]:
    """Load, filter, group, and build transaction-verified offers for exact ``(host, path)`` targets."""
    if not targets:
        return []
    market_pair = _normalize_target_market(market)
    if market_pair is None:
        return []
    market_country, currency = market_pair
    target_set = {(store_verdicts.fold(h), p.rstrip("/")) for h, p in targets if h and p}
    if not target_set:
        return []

    hosts = sorted({h for h, _ in target_set})[:MAX_HOSTS_PER_QUERY]
    host_set = set(hosts)
    scoped_targets = {(h, p) for h, p in target_set if h in host_set}
    path_spellings = sorted({s for _h, p in scoped_targets for s in _path_spellings_for_query(p)})
    if not hosts or not path_spellings:
        return []

    now_utc = now.astimezone(timezone.utc) if isinstance(now, datetime) else datetime.now(timezone.utc)
    cutoff_seconds = LOOKBACK_DAYS * 86400
    excluded = {str(m).strip() for m in excluded_merchants if str(m or "").strip()}
    scope = str(merchant_scope or "").strip() or None

    raw_rows = await _query_outcomes(
        db,
        hosts=hosts,
        path_spellings=path_spellings,
        market_country=market_country,
        currency=currency,
    )
    if not raw_rows:
        return []

    grouped: Dict[Tuple[str, str, str], Tuple[datetime, Dict[str, Any], int]] = {}
    for row in raw_rows:
        host = store_verdicts.fold(str(row.get("store_host") or ""))
        canonical_path = normalize_outcome_product_path(row.get("product_path"))
        variant_id = str(row.get("variant_id") or "").strip()
        if not host or not canonical_path or not variant_id:
            continue
        pair = (host, canonical_path)
        if pair not in scoped_targets:
            continue
        if variant_filter_by_target is not None:
            wanted_variant = variant_filter_by_target.get(pair)
            if wanted_variant is not None and variant_id != wanted_variant:
                continue
        seller_id = str(row.get("seller_id") or "").strip()
        if scope and seller_id != scope:
            continue
        if seller_id and seller_id in excluded:
            continue
        ended_at = _parse_utc_datetime(row.get("ended_at"))
        if ended_at is None:
            continue
        if (now_utc - ended_at).total_seconds() > cutoff_seconds:
            continue
        if str(row.get("market_country") or "").strip().upper() != market_country:
            continue
        if str(row.get("currency") or "").strip().upper() != currency:
            continue

        key = (host, canonical_path, variant_id)
        existing = grouped.get(key)
        if existing is None:
            grouped[key] = (ended_at, row, 1)
        else:
            prev_dt, prev_row, prev_count = existing
            if ended_at > prev_dt:
                grouped[key] = (ended_at, row, prev_count + 1)
            else:
                grouped[key] = (prev_dt, prev_row, prev_count + 1)

    if not grouped:
        return []

    # Check seller_admission exclusions outside the outcome read transaction.
    items = list(grouped.items())
    seller_refs = [
        exclusion_check.SellerRef(
            domain=key[0],
            merchant_id=str(row.get("seller_id") or "").strip() or None,
            brand=str(row.get("brand") or "").strip() or None,
            market=market_country,
        )
        for key, (_dt, row, _cnt) in items
    ]
    try:
        seller_verdicts = await exclusion_check.excluded_verdicts(
            seller_refs,
            surface="offers.resolve.transaction_verified",
            db=db,
        )
    except Exception as exc:  # noqa: BLE001 - fail closed on unexpected exclusion error
        logger.warning(
            "transaction_verified_offers: seller exclusion check failed error_type=%s",
            type(exc).__name__,
        )
        return []

    admitted_items = [
        item for item, verdict in zip(items, seller_verdicts) if not verdict.excluded
    ]
    if not admitted_items:
        return []

    admitted_hosts = sorted({key[0] for key, _ in admitted_items})
    standings = await _query_store_verdicts(
        db,
        hosts=admitted_hosts,
        market_country=market_country,
    )
    old_price_mode = backend_offers_old_price_withhold_mode()

    built: List[Tuple[Tuple[str, str, str], Dict[str, Any]]] = []
    for key, (latest_dt, latest_row, count_30d) in admitted_items:
        host, canonical_path, variant_id = key
        standing = standings.get(host, "unverified")
        if standing == "negative":
            continue
        offer = _build_offer_record(
            latest_row=latest_row,
            latest_ended_at=latest_dt,
            completed_orders_30d=count_30d,
            store_host=host,
            canonical_path=canonical_path,
            variant_id=variant_id,
            store_standing_verdict="positive" if standing == "positive" else "unverified",
            now_utc=now_utc,
            old_price_withhold_mode=old_price_mode,
        )
        if offer is not None:
            built.append((key, offer))

    built.sort(
        key=lambda pair: (
            pair[1]["last_paid_day"],
            int(pair[1]["completed_orders_30d"]),
        ),
        reverse=True,
    )
    return built


async def resolve_for_product_url(
    db: Any,
    product_url: Any,
    *,
    market: Optional[str] = None,
    merchant_scope: Optional[str] = None,
    excluded_merchants: Iterable[str] = (),
    limit: int = 10,
    now: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Return standalone transaction-verified offers matching a caller's ``product_url``."""
    if not transaction_outcomes_enabled():
        return []
    target = parse_product_url_target(product_url, reject_extra_query=True)
    if target is None:
        return []
    pair = (target.store_host, target.canonical_path)
    variant_filter = {pair: target.variant_id} if target.variant_id is not None else None
    built = await _fetch_grouped_offers(
        db,
        [pair],
        market=market,
        variant_filter_by_target=variant_filter,
        merchant_scope=merchant_scope,
        excluded_merchants=excluded_merchants,
        now=now,
    )
    cap = max(1, int(limit or 10))
    return [offer for _key, offer in built[:cap]]


def _offer_url_and_variant(offer: Mapping[str, Any]) -> Tuple[Optional[ProductUrlTarget], Optional[str]]:
    source = offer.get("source") if isinstance(offer.get("source"), Mapping) else {}
    raw_url = (
        source.get("canonical_url")
        or offer.get("product_url")
        or offer.get("canonical_url")
        or source.get("destination_url")
        or offer.get("url")
    )
    target = parse_product_url_target(raw_url, reject_extra_query=False)
    if target is None:
        return None, None
    exec_spec = offer.get("execution_spec") if isinstance(offer.get("execution_spec"), Mapping) else {}
    variant = (
        source.get("variant_id")
        or offer.get("variant_id")
        or exec_spec.get("variant_id")
        or target.variant_id
    )
    variant_id = str(variant).strip() if variant is not None and str(variant).strip() else None
    return target, variant_id


async def enrich_or_append_offers(
    db: Any,
    offers: List[Dict[str, Any]],
    *,
    market: Optional[str] = None,
    merchant_scope: Optional[str] = None,
    excluded_merchants: Iterable[str] = (),
    limit: int = 10,
    now: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Enrich matching offers and append unseen variant/store transaction-verified offers.

    Deduplicates strictly on ``(store_host, canonical_path, variant_id)``: matching offers gain
    ``transaction_verified: True``, ``last_paid_price``, and ``store_standing_verdict`` without
    mutating their own pricing or verification claims. Unseen offers are appended up to ``limit``.
    """
    if not transaction_outcomes_enabled() or not offers:
        return offers

    offer_keys: List[Optional[Tuple[str, str, Optional[str]]]] = []
    targets: List[Tuple[str, str]] = []
    seen_targets: Set[Tuple[str, str]] = set()
    for offer in offers:
        if not isinstance(offer, Mapping):
            offer_keys.append(None)
            continue
        target, variant_id = _offer_url_and_variant(offer)
        if target is None:
            offer_keys.append(None)
            continue
        pair = (target.store_host, target.canonical_path)
        offer_keys.append((pair[0], pair[1], variant_id))
        if pair not in seen_targets:
            seen_targets.add(pair)
            targets.append(pair)

    if not targets:
        return offers

    built = await _fetch_grouped_offers(
        db,
        targets,
        market=market,
        merchant_scope=merchant_scope,
        excluded_merchants=excluded_merchants,
        now=now,
    )
    if not built:
        return offers

    by_key: Dict[Tuple[str, str, str], Dict[str, Any]] = {key: offer for key, offer in built}
    matched_keys: Set[Tuple[str, str, str]] = set()
    result: List[Dict[str, Any]] = []
    for offer, okey in zip(offers, offer_keys):
        if not isinstance(offer, Mapping) or okey is None or okey[2] is None:
            result.append(offer)
            continue
        exact_key = (okey[0], okey[1], okey[2])
        tx_offer = by_key.get(exact_key)
        if tx_offer is None:
            result.append(offer)
            continue
        matched_keys.add(exact_key)
        enriched = dict(offer)
        enriched["transaction_verified"] = True
        enriched["last_paid_price"] = dict(tx_offer["last_paid_price"])
        enriched["store_standing_verdict"] = tx_offer["store_standing_verdict"]
        result.append(enriched)

    cap = max(1, int(limit or 10))
    for key, tx_offer in built:
        if key in matched_keys:
            continue
        if len(result) >= cap:
            break
        result.append(tx_offer)
    return result


def product_url_resolved_response(
    partner: offers_partner_input.PartnerInput,
    offers: List[Dict[str, Any]],
    *,
    market: Optional[str] = None,
    merchant_scope: Optional[str] = None,
    commerce_surface: str = "agent_api",
) -> Dict[str, Any]:
    """Build a valid ``offers.resolve`` envelope for URL-resolved transaction-verified offers."""
    requested_target: Dict[str, Any] = {"merchant_id": merchant_scope} if merchant_scope else {}
    return {
        "status": "success",
        "input": {"product_id": None, "sku_id": None},
        "commerce_surface": commerce_surface,
        "resolution_mode": "external_only",
        "requested_target": requested_target,
        "resolved_target": None,
        "substitution_reason_codes": [],
        "offers": offers,
        "offers_count": len(offers),
        "mapping": {
            "canonical_ref": None,
            "canonical_product_group_id": None,
            "canonical_identity_status": "no_canonical_identity",
            "canonical_product": None,
            "requested_target": requested_target,
            "resolved_target": None,
            "resolution_mode": "external_only",
            "substitution_reason_codes": [],
            "candidates": [],
        },
        "metadata": {
            "source": "offers.resolve",
            "commerce_surface": commerce_surface,
            "has_external": True,
            "has_internal": False,
            "merchant_scope": merchant_scope,
            "reason_code": "OK",
            "reason": "resolved",
            "sources": [
                {
                    "source": "transaction_verified_outcomes",
                    "status": "ok",
                    "reason_code": "OK",
                    "ok": True,
                    "count": len(offers),
                }
            ],
            "failure_breakdown": {},
            "requested_target": requested_target,
            "resolved_target": None,
            "resolution_mode": "external_only",
            "substitution_reason_codes": [],
            "servable_reason_codes": [],
            "transaction_verified_count": len(offers),
            **({"market": market} if market else {}),
        },
        "subject_resolution": offers_partner_input.subject_resolution(partner.by, "resolved"),
    }


__all__ = [
    "LOOKBACK_DAYS",
    "MAX_HOSTS_PER_QUERY",
    "MAX_OUTCOME_ROWS",
    "READ_TIMEOUT_MS",
    "TRANSACTION_OUTCOMES_ENV",
    "ProductUrlTarget",
    "enrich_or_append_offers",
    "normalize_outcome_product_path",
    "parse_product_url_target",
    "product_url_resolved_response",
    "resolve_for_product_url",
    "transaction_outcomes_enabled",
]

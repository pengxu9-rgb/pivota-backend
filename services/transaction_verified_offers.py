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
  * Partitions outcomes strictly by ``(store_host, canonical_path, variant_id, seller_id,
    shop_domain, product_id)`` so completed orders from distinct sellers, backing shops, or replaced
    products are never merged, summed, or cross-attributed.
  * Enriches an existing offer only when every URL, domain, shop_domain, seller_id/merchant_id,
    product_id, and non-synthetic variant carrier on the offer strictly agrees with the outcome row.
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
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import parse_qsl, urlsplit

from config import platform as config_platform
from db import agenpaz_store_verdicts as store_verdicts
from db import agent_observed_url_offers as observed_repo
from db import database as db_core
from services import market_registry, offers_partner_input
from services.seller_admission import exclusion_check, row_keys
from services.stored_price_freshness import (
    OLD_PRICE_MAX_AGE_SECONDS,
    backend_offers_old_price_withhold_mode,
)
from services.test_merchant_policy import DEMO_DOMAIN_PREFIX, static_test_merchant_ids
from utils.money import from_minor_units

logger = logging.getLogger(__name__)

TRANSACTION_OUTCOMES_ENV = "OFFERS_RESOLVE_TRANSACTION_OUTCOMES"
LOOKBACK_DAYS = 30
MAX_OUTCOME_ROWS = 200
MAX_HOSTS_PER_QUERY = 16
READ_TIMEOUT_MS = 150

_SHOPIFY_VARIANT_GID_RE = re.compile(r"^gid://shopify/ProductVariant/([0-9]{1,24})\Z")
_CART_SINGLE_LINE_RE = re.compile(r"^/cart/([0-9]{1,24}):[0-9]+\/?\Z")
_PIVOTA_OWN_HOST_RE = re.compile(r"(?:^|\.)pivota\.cc\Z", re.IGNORECASE)
_LIVE_PRODUCT_KEY_RE = re.compile(r"^(?:shopify|storefront)_live:v1:[^:]+:(.+)\Z")
_SYNTHETIC_VARIANT_LITERALS = frozenset({"default", "null", "none", "∅"})
_SENTINEL_MERCHANT_LITERALS = frozenset({"external_seed", "external seed"})
_UNVERIFIED_CONNECTED_OWNER_SENTINELS = frozenset(
    {"__connected_unknown_merchant__", "__null_connected_merchant__"}
)

# Internal in-memory map recording exact `ended_at` epoch seconds for newly built transaction offers
# so `merge_observed_offers` can compare sub-day ordering without serializing `ended_at` in JSON.
_OFFER_ENDED_EPOCH: Dict[int, Tuple[str, float]] = {}
_OFFER_ENDED_EPOCH_MAX = 2048


def _remember_offer_ended_epoch(offer: Dict[str, Any], ended_at: datetime) -> None:
    if len(_OFFER_ENDED_EPOCH) >= _OFFER_ENDED_EPOCH_MAX:
        oldest_key = next(iter(_OFFER_ENDED_EPOCH), None)
        if oldest_key is not None:
            _OFFER_ENDED_EPOCH.pop(oldest_key, None)
    _OFFER_ENDED_EPOCH[id(offer)] = (str(offer.get("offer_id") or ""), ended_at.timestamp())


def get_internal_offer_ended_epoch(offer: Mapping[str, Any]) -> Optional[float]:
    entry = _OFFER_ENDED_EPOCH.get(id(offer))
    if entry is None:
        return None
    if entry[0] != str(offer.get("offer_id") or ""):
        return None
    return entry[1]

# Module-level SQL constants passed directly to db.execute / db.fetch_all (SQL prepare gate).
_SET_READ_TIMEOUT_PG_SQL = "SET LOCAL statement_timeout = '150ms'"

_SELECT_OUTCOMES_PG_SQL = """
    SELECT ended_at,
           store_host,
           shop_domain,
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
       AND ended_at <= now() + INTERVAL '5 seconds'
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
           shop_domain,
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
       AND datetime(ended_at) <= datetime('now', '+5 seconds')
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

_SELECT_CONNECTED_MERCHANTS_PG_SQL = r"""
    SELECT merchant_id,
           rtrim(
               regexp_replace(
                   split_part(
                       split_part(
                           split_part(
                               split_part(
                                   regexp_replace(LOWER(TRIM(COALESCE(domain, ''))), '^https?://', ''),
                                   '/', 1
                               ),
                               '?', 1
                           ),
                           '#', 1
                       ),
                       chr(58), 1
                   ),
                   '^www\.', ''
               ),
               '.'
           ) AS store_host
      FROM public.merchant_stores
     WHERE LOWER(TRIM(COALESCE(status, ''))) IN ('active', 'connected')
       AND domain IS NOT NULL
       AND rtrim(
               regexp_replace(
                   split_part(
                       split_part(
                           split_part(
                               split_part(
                                   regexp_replace(LOWER(TRIM(COALESCE(domain, ''))), '^https?://', ''),
                                   '/', 1
                               ),
                               '?', 1
                           ),
                           '#', 1
                       ),
                       chr(58), 1
                   ),
                   '^www\.', ''
               ),
               '.'
           ) = ANY(CAST(:store_hosts AS TEXT[]))
"""

_SELECT_CONNECTED_MERCHANTS_SQLITE_SQL = """
    SELECT merchant_id, domain
      FROM merchant_stores
     WHERE LOWER(TRIM(COALESCE(status, ''))) IN ('active', 'connected')
       AND domain IS NOT NULL
     LIMIT 200
"""

_SELECT_CONNECTED_MERCHANTS_DOMAIN_ONLY_SQLITE_SQL = """
    SELECT domain
      FROM merchant_stores
     WHERE LOWER(TRIM(COALESCE(status, ''))) IN ('active', 'connected')
       AND domain IS NOT NULL
     LIMIT 200
"""


@dataclass(frozen=True)
class ProductUrlTarget:
    store_host: str
    canonical_path: str
    variant_id: Optional[str] = None


@dataclass(frozen=True)
class OutcomeGroupKey:
    store_host: str
    canonical_path: str
    variant_id: str
    seller_id: str
    shop_domain: str
    product_id: str

    @property
    def target_pair(self) -> Tuple[str, str]:
        return (self.store_host, self.canonical_path)

    @property
    def seller_lineage(self) -> Tuple[str, str, str, str, str]:
        return (
            self.store_host,
            self.canonical_path,
            self.seller_id,
            self.shop_domain,
            self.product_id,
        )


@dataclass(frozen=True)
class OfferIdentity:
    store_host: str
    canonical_path: str
    variant_id: str
    url_pinned_variant: Optional[str]
    seller_id: Optional[str]
    shop_domain: Optional[str]
    storefront_product_id: Optional[str]


@dataclass(frozen=True)
class UrlResolutionOutcome:
    offers: List[Dict[str, Any]]
    vetoed: bool = False
    ended_epochs: Tuple[Tuple[str, float], ...] = ()


def transaction_outcomes_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """``OFFERS_RESOLVE_TRANSACTION_OUTCOMES=on``, read per call; always off in sandbox."""
    if config_platform.is_sandbox(env):
        return False
    source = os.environ if env is None else env
    return str(source.get(TRANSACTION_OUTCOMES_ENV) or "").strip().lower() == "on"


def _normalize_target_market(market: Optional[str]) -> Optional[Tuple[str, str]]:
    """Return ``(market_country, currency)`` from the market registry, or None if missing/unknown."""
    raw = str(market or "").strip()
    if not raw:
        return None
    country = market_registry.normalize_market(raw)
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
    if "?" in text or "#" in text or any(ch.isspace() for ch in text):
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


def _is_restated_product_id(candidate: str, product_ids: Iterable[str]) -> bool:
    low = candidate.lower()
    for raw_pid in product_ids:
        pid = str(raw_pid or "").strip()
        if not pid:
            continue
        pid_low = pid.lower()
        if low == pid_low:
            return True
        if low.startswith(pid_low) and len(low) > len(pid_low):
            sep = low[len(pid_low)]
            if not sep.isalnum():
                suffix = low[len(pid_low) + 1:]
                if suffix == "default" or suffix == "canonical":
                    return True
    return False


def _url_shaped_variant_id(text: str) -> Optional[str]:
    if "variant=" not in text:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in text):
        return None
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    if any(k.strip().casefold() == "selling_plan" for k, _ in pairs):
        return None
    values: List[str] = []
    for key, val in pairs:
        if key.strip().casefold() == "variant":
            v = val.strip()
            if not v or not v.isdigit():
                return None
            values.append(v)
    unique = set(values)
    return next(iter(unique)) if len(unique) == 1 else None


def canonical_variant_token(
    raw: Any,
    *,
    product_ids: Iterable[str] = (),
) -> Optional[str]:
    """Normalize a variant identifier and refuse synthetic/placeholder/restated values."""
    if raw is None or isinstance(raw, bool):
        return None
    if not isinstance(raw, (str, int)):
        return None
    text = str(raw).strip()
    if not text or len(text) > 256:
        return None
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return None
    low = text.lower()
    if (
        low in _SYNTHETIC_VARIANT_LITERALS
        or low.endswith("-default")
        or low.endswith("::canonical")
    ):
        return None
    gid_match = _SHOPIFY_VARIANT_GID_RE.match(text)
    if gid_match:
        token = gid_match.group(1)
    elif "://" in text or text.startswith("/") or "variant=" in low:
        url_vid = _url_shaped_variant_id(text)
        if not url_vid:
            return None
        token = url_vid
    else:
        token = text
    if _is_restated_product_id(token, product_ids):
        return None
    return token


def parse_product_url_target(
    raw_url: Any,
    *,
    reject_extra_query: bool = True,
    allow_pivota_attribution_query: bool = False,
) -> Optional[ProductUrlTarget]:
    """Parse an http(s) product URL into ``(store_host, canonical_path, variant_id)``.

    Refuses affiliate tracking/Pivota redirect hosts, homepages, fragment routes, custom ports,
    empty/conflicting ``variant`` params, and (when ``reject_extra_query`` is True) non-tracking
    query keys other than ``variant`` so stores that key products or subscription plans in the
    query string are never conflated across items.
    """
    split = offers_partner_input._split_url(raw_url)
    if split is None:
        return None
    _scheme, host, port_part, path, pairs, fragment = split
    if port_part or not path or fragment.startswith(("/", "!")):
        return None
    store_host = store_verdicts.fold(host)
    if not store_host or _PIVOTA_OWN_HOST_RE.search(store_host):
        return None
    if row_keys.row_domain_key((store_host,)) is None:
        return None
    canonical_path = path.rstrip("/")
    if not canonical_path or canonical_path == "/r":
        return None
    variants: List[str] = []
    for key, value in pairs:
        if offers_partner_input._is_tracking_key(key):
            continue
        folded_key = key.strip().casefold()
        if allow_pivota_attribution_query and folded_key.startswith(("pv_", "pvt_")):
            continue
        if folded_key == "variant":
            token = canonical_variant_token(value)
            if token is None:
                return None
            variants.append(token)
            continue
        if reject_extra_query:
            return None
    unique_variants = set(variants)
    if len(unique_variants) > 1:
        return None
    variant_id = next(iter(unique_variants), None)
    return ProductUrlTarget(store_host=store_host, canonical_path=canonical_path, variant_id=variant_id)


def _fold_host_candidate(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return None
    if "://" in text:
        split = offers_partner_input._split_url(text)
        if split is None or split[2]:
            return None
        folded = store_verdicts.fold(split[1])
    else:
        if "/" in text or "?" in text or "#" in text or ":" in text or "@" in text:
            return None
        folded = store_verdicts.fold(text)
    if not folded or _PIVOTA_OWN_HOST_RE.search(folded):
        return None
    if row_keys.row_domain_key((folded,)) is None:
        return None
    return folded


def _classify_requested_merchant(
    merchant_scope: Optional[str],
    requested_merchant_raw: Optional[Any],
) -> Tuple[Optional[str], Optional[str], bool]:
    """Return ``(seller_id_scope, domain_scope, invalid_conflict)`` for caller merchant filters."""
    scope_id = str(merchant_scope or "").strip() or None
    if scope_id and (scope_id.lower() in _SENTINEL_MERCHANT_LITERALS or "." in scope_id):
        scope_id = None

    raw = str(requested_merchant_raw or "").strip()
    if not raw or raw.lower() in _SENTINEL_MERCHANT_LITERALS:
        return scope_id, None, False

    if "." in raw or "://" in raw:
        folded_domain = _fold_host_candidate(raw)
        if not folded_domain:
            return None, None, True
        return scope_id, folded_domain, False

    if scope_id and scope_id != raw:
        return None, None, True
    return raw, None, False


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
) -> Tuple[Optional[List[Dict[str, Any]]], bool]:
    """Read-only bounded query on ``agenpaz_order_outcomes``.

    Returns ``(rows, overflowed)``:
    - ``([], False)`` when the query returns 0 rows or optional migration 332 table is absent.
    - ``(None, False)`` on timeout or database error so callers fail closed and veto URL fallback.
    - ``(rows, True)`` when eligible history exceeds ``MAX_OUTCOME_ROWS`` (incomplete window).
    """
    probe_limit = MAX_OUTCOME_ROWS + 1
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
                        "limit": probe_limit,
                    },
                )
            items = [_row_dict(r) for r in (rows or [])]
            return items[:MAX_OUTCOME_ROWS], len(items) > MAX_OUTCOME_ROWS
        if db_core.IS_POSTGRES:
            rows = await db.fetch_all(
                _SELECT_OUTCOMES_PG_SQL,
                {
                    "days": LOOKBACK_DAYS,
                    "market_country": market_country,
                    "currency": currency,
                    "store_hosts": list(hosts),
                    "product_paths": list(path_spellings),
                    "limit": probe_limit,
                },
            )
            items = [_row_dict(r) for r in (rows or [])]
            return items[:MAX_OUTCOME_ROWS], len(items) > MAX_OUTCOME_ROWS
        collected: List[Dict[str, Any]] = []
        overflowed = False
        for host in hosts:
            rows = await db.fetch_all(
                _SELECT_OUTCOMES_SQLITE_SQL,
                {
                    "days": LOOKBACK_DAYS,
                    "market_country": market_country,
                    "currency": currency,
                    "store_host": host,
                    "limit": probe_limit,
                },
            )
            host_items = [_row_dict(r) for r in (rows or [])]
            if len(host_items) > MAX_OUTCOME_ROWS:
                overflowed = True
            collected.extend(host_items[:MAX_OUTCOME_ROWS])
            if len(collected) > MAX_OUTCOME_ROWS:
                overflowed = True
        return collected[:MAX_OUTCOME_ROWS], overflowed
    except Exception as exc:  # noqa: BLE001 - fail-soft ONLY if 332 table absent; fail-closed on timeout/error
        logger.warning(
            "transaction_verified_offers: outcomes read failed error_type=%s",
            type(exc).__name__,
        )
        if observed_repo.is_table_missing_error(exc, "agenpaz_order_outcomes"):
            return [], False
        return None, False


async def _query_store_verdicts(
    db: Any,
    *,
    hosts: Sequence[str],
    market_country: str,
) -> Optional[Dict[str, str]]:
    """Optional read of ``agenpaz_store_verdicts`` in its own short read transaction.

    Returns ``{store_host: 'positive' | 'negative' | 'unverified'}``.
    Fails soft to ``{}`` ONLY when optional migration 331 table ``agenpaz_store_verdicts`` is
    absent; returns ``None`` on timeout or database errors so callers fail closed.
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
    except Exception as exc:  # noqa: BLE001
        if observed_repo.is_table_missing_error(exc, "agenpaz_store_verdicts"):
            return {}
        logger.warning(
            "transaction_verified_offers: store verdicts read failed error_type=%s",
            type(exc).__name__,
        )
        return None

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


async def _query_connected_merchants_by_host(
    db: Any,
    *,
    hosts: Sequence[str],
) -> Optional[Dict[str, Set[str]]]:
    """Read active/connected ``merchant_stores`` keyed by normalized ``store_host``.

    Prevents crediting dynamic open-web AgenPaz outcomes onto a domain-only offer when the domain
    is registered to a different connected merchant in ``merchant_stores``.
    Fails soft to ``{}`` ONLY when ``merchant_stores`` does not exist in unit-test stubs;
    returns ``None`` on timeout or database error so callers fail closed and withhold affected offers.
    """
    if not hosts:
        return {}
    host_set = {store_verdicts.fold(h) for h in hosts if store_verdicts.fold(h)}
    if not host_set:
        return {}
    domain_only_fallback = False
    try:
        if _use_postgres_timeout(db):
            async with db.transaction():
                await db.execute(_SET_READ_TIMEOUT_PG_SQL)
                rows = await db.fetch_all(
                    _SELECT_CONNECTED_MERCHANTS_PG_SQL,
                    {"store_hosts": sorted(host_set)},
                )
        elif db_core.IS_POSTGRES:
            rows = await db.fetch_all(
                _SELECT_CONNECTED_MERCHANTS_PG_SQL,
                {"store_hosts": sorted(host_set)},
            )
        else:
            try:
                rows = await db.fetch_all(_SELECT_CONNECTED_MERCHANTS_SQLITE_SQL, {})
            except Exception as sqlite_exc:
                if "no such column: merchant_id" in str(sqlite_exc).lower():
                    domain_only_fallback = True
                    rows = await db.fetch_all(_SELECT_CONNECTED_MERCHANTS_DOMAIN_ONLY_SQLITE_SQL, {})
                else:
                    raise
    except Exception as exc:  # noqa: BLE001
        if observed_repo.is_sqlite_fixture_missing_table(
            exc, "merchant_stores", is_postgres=bool(db_core.IS_POSTGRES)
        ):
            return {}
        logger.warning(
            "transaction_verified_offers: merchant_stores ownership read failed error_type=%s",
            type(exc).__name__,
        )
        return None

    owners: Dict[str, Set[str]] = {}
    for raw in rows or []:
        row = _row_dict(raw)
        raw_host = row.get("store_host") if "store_host" in row else row.get("domain")
        folded = _fold_host_candidate(str(raw_host or ""))
        if not folded or folded not in host_set:
            continue
        if domain_only_fallback:
            mid = "__connected_unknown_merchant__"
        else:
            mid = str(row.get("merchant_id") or "").strip() or "__null_connected_merchant__"
        owners.setdefault(folded, set()).add(mid)
    return owners


def _connected_owners_allow_seller(
    connected_owners: Optional[Set[str]],
    seller_id: str,
) -> bool:
    """True when no active connected store claims the host, or exactly ONE non-null owner matches `seller_id`."""
    if not connected_owners:
        return True
    if len(connected_owners) != 1:
        return False
    sole_owner = next(iter(connected_owners))
    if sole_owner in _UNVERIFIED_CONNECTED_OWNER_SENTINELS:
        return False
    return bool(seller_id) and seller_id == sole_owner


async def _is_url_vetoed_by_stored_catalog(
    db: Any,
    *,
    product_url: Any,
    target: ProductUrlTarget,
    excluded_merchants: Iterable[str],
) -> bool:
    """Return True if `catalog_products` or `external_product_seeds` holds a suppressed/retired/excluded listing for `target`."""
    excluded = {str(m).strip() for m in excluded_merchants if str(m or "").strip()}
    listing_url = offers_partner_input.product_url_listing(str(product_url or ""))
    try:
        cat_rows, cat_overflow = await observed_repo.fetch_catalog_url_candidates(
            target.store_host, target.canonical_path, db=db
        )
        ext_rows, ext_overflow = await observed_repo.fetch_external_url_candidates(
            target.store_host, target.canonical_path, db=db
        )
    except Exception as exc:  # noqa: BLE001 - fail closed when suppression state cannot be verified
        logger.warning(
            "transaction_verified_offers: catalog suppression check failed error_type=%s",
            type(exc).__name__,
        )
        return True
    if cat_overflow or ext_overflow:
        return True

    for row in cat_rows:
        raw_c = row.get("canonical_url")
        c_listing = offers_partner_input.product_url_listing(str(raw_c or ""))
        c_target = parse_product_url_target(raw_c, reject_extra_query=False)
        same_url = bool(listing_url and c_listing == listing_url) or bool(
            c_target
            and c_target.store_host == target.store_host
            and c_target.canonical_path == target.canonical_path
        )
        if not same_url:
            continue
        mid = str(row.get("merchant_id") or "").strip()
        if (
            (mid and (mid in excluded or mid in static_test_merchant_ids() or mid.lower().startswith(DEMO_DOMAIN_PREFIX)))
            or bool(row.get("suppression_reason"))
            or row.get("suppressed_at") is not None
            or row.get("excluded_by_admission_id") is not None
            or ("sync_status" in row and str(row.get("sync_status") or "").strip().lower() != "live")
        ):
            return True

    for row in ext_rows:
        raw_c = row.get("canonical_url")
        c_listing = offers_partner_input.product_url_listing(str(raw_c or ""))
        c_target = parse_product_url_target(raw_c, reject_extra_query=False)
        same_url = bool(listing_url and c_listing == listing_url) or bool(
            c_target
            and c_target.store_host == target.store_host
            and c_target.canonical_path == target.canonical_path
        )
        if same_url and "status" in row and str(row.get("status") or "").strip().lower() != "active":
            return True
    return False


def _extract_outcome_product_id(row: Mapping[str, Any]) -> str:
    direct = str(row.get("product_id") or "").strip()
    if direct:
        return direct
    pk = str(row.get("product_key") or "").strip()
    match = _LIVE_PRODUCT_KEY_RE.match(pk)
    if match:
        return match.group(1).strip()
    return ""


def _build_offer_record(
    *,
    group_key: OutcomeGroupKey,
    latest_row: Dict[str, Any],
    latest_ended_at: datetime,
    completed_orders_30d: int,
    store_standing_verdict: str,
    now_utc: datetime,
    old_price_withhold_mode: str,
    disambiguate_offer_id: bool = False,
) -> Optional[Dict[str, Any]]:
    try:
        unit_minor = int(latest_row.get("unit_minor") or 0)
    except (TypeError, ValueError):
        return None
    currency = str(latest_row.get("currency") or "").strip().upper()
    if unit_minor <= 0 or not currency:
        return None

    store_host = group_key.store_host
    canonical_path = group_key.canonical_path
    variant_id = group_key.variant_id
    seller_id = group_key.seller_id or None
    shop_domain = group_key.shop_domain or None

    amount = from_minor_units(unit_minor, currency)
    last_paid_day = latest_ended_at.strftime("%Y-%m-%d")
    age_seconds = max(0.0, (now_utc - latest_ended_at).total_seconds())
    is_stale = age_seconds > OLD_PRICE_MAX_AGE_SECONDS

    product_url = f"https://{store_host}{canonical_path}"
    brand = str(latest_row.get("brand") or "").strip() or None
    product_title = str(latest_row.get("product_title") or "").strip() or None
    variant_title = str(latest_row.get("variant_title") or "").strip() or None
    product_id = group_key.product_id or None
    platform = str(latest_row.get("platform") or "").strip() or None
    raw_item_ref = str(latest_row.get("item_ref") or "").strip()
    if not raw_item_ref:
        named = store_verdicts.item_ref(store_host, canonical_path, variant_id)
        raw_item_ref = store_verdicts.product_ref(named) if named else f"{store_host}:{variant_id}"

    offer_id = (
        f"of:tx_verified:{seller_id}:{raw_item_ref}"
        if disambiguate_offer_id and seller_id
        else f"of:tx_verified:{raw_item_ref}"
    )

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
        "offer_id": offer_id,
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
            **({"shop_domain": shop_domain} if shop_domain else {}),
            **({"seller_id": seller_id} if seller_id else {}),
            "canonical_url": product_url,
            "variant_id": variant_id,
            **({"platform": platform} if platform else {}),
            **({"product_id": product_id} if product_id else {}),
            **({"brand": brand} if brand else {}),
            **({"title": product_title} if product_title else {}),
        },
    }
    _remember_offer_ended_epoch(offer, latest_ended_at)
    return offer


async def _fetch_grouped_offers(
    db: Any,
    targets: Sequence[Tuple[str, str]],
    *,
    market: Optional[str],
    variant_filter_by_target: Optional[Mapping[Tuple[str, str], Optional[Set[str]]]] = None,
    global_variant_filter: Optional[Set[str]] = None,
    merchant_scope: Optional[str] = None,
    requested_merchant_raw: Optional[Any] = None,
    excluded_merchants: Iterable[str] = (),
    now: Optional[datetime] = None,
) -> Tuple[List[Tuple[OutcomeGroupKey, Dict[str, Any]]], bool]:
    """Load, filter, group, and build transaction-verified offers + `(vetoed_by_history_or_verdict)`."""
    if not targets:
        return [], False
    scope_id, domain_scope, invalid_merchant = _classify_requested_merchant(
        merchant_scope,
        requested_merchant_raw,
    )
    if invalid_merchant:
        return [], False
    market_pair = _normalize_target_market(market)
    if market_pair is None:
        return [], False
    market_country, currency = market_pair
    target_set = {
        (store_verdicts.fold(h), p.rstrip("/"))
        for h, p in targets
        if h and p and (domain_scope is None or store_verdicts.fold(h) == domain_scope)
    }
    if not target_set:
        return [], False

    hosts = sorted({h for h, _ in target_set})[:MAX_HOSTS_PER_QUERY]
    host_set = set(hosts)
    scoped_targets = {(h, p) for h, p in target_set if h in host_set}
    path_spellings = sorted({s for _h, p in scoped_targets for s in _path_spellings_for_query(p)})
    if not hosts or not path_spellings:
        return [], False

    now_utc = now.astimezone(timezone.utc) if isinstance(now, datetime) else datetime.now(timezone.utc)
    cutoff_seconds = LOOKBACK_DAYS * 86400
    excluded = {str(m).strip() for m in excluded_merchants if str(m or "").strip()}

    raw_rows, outcomes_overflowed = await _query_outcomes(
        db,
        hosts=hosts,
        path_spellings=path_spellings,
        market_country=market_country,
        currency=currency,
    )
    if raw_rows is None or outcomes_overflowed:
        return [], True
    if not raw_rows:
        return [], False

    grouped: Dict[OutcomeGroupKey, Tuple[datetime, Dict[str, Any], int]] = {}
    saw_excluded_seller = False
    for row in raw_rows:
        host = store_verdicts.fold(str(row.get("store_host") or ""))
        if not host or (domain_scope is not None and host != domain_scope):
            continue
        canonical_path = normalize_outcome_product_path(row.get("product_path"))
        if not canonical_path:
            continue
        pair = (host, canonical_path)
        if pair not in scoped_targets:
            continue

        seller_id = str(row.get("seller_id") or "").strip()
        if not seller_id:
            continue
        if scope_id and seller_id != scope_id:
            continue

        ended_at = _parse_utc_datetime(row.get("ended_at"))
        if ended_at is None:
            continue
        if ended_at > now_utc + timedelta(seconds=5):
            continue
        if (now_utc - ended_at).total_seconds() > cutoff_seconds:
            continue
        if str(row.get("market_country") or "").strip().upper() != market_country:
            continue
        if str(row.get("currency") or "").strip().upper() != currency:
            continue

        if seller_id in excluded or seller_id in static_test_merchant_ids() or seller_id.lower().startswith(DEMO_DOMAIN_PREFIX):
            saw_excluded_seller = True
            continue

        raw_shop_domain = str(row.get("shop_domain") or "").strip()
        shop_domain = store_verdicts.fold(raw_shop_domain) if raw_shop_domain else host
        if raw_shop_domain and not shop_domain:
            continue

        outcome_product_id = _extract_outcome_product_id(row)
        product_id_refs = [
            ref
            for ref in (outcome_product_id, str(row.get("product_key") or "").strip())
            if ref
        ]
        non_variant_product_refs = [
            ref for ref in product_id_refs if not ref.isdigit()
        ]
        variant_id = canonical_variant_token(
            row.get("variant_id"),
            product_ids=non_variant_product_refs,
        )
        if not variant_id:
            continue

        if global_variant_filter is not None and variant_id not in global_variant_filter:
            continue
        if variant_filter_by_target is not None:
            wanted_variants = variant_filter_by_target.get(pair)
            if wanted_variants is not None and variant_id not in wanted_variants:
                continue

        key = OutcomeGroupKey(
            store_host=host,
            canonical_path=canonical_path,
            variant_id=variant_id,
            seller_id=seller_id,
            shop_domain=shop_domain,
            product_id=outcome_product_id,
        )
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
        return [], saw_excluded_seller

    # Check seller_admission exclusions outside the outcome read transaction.
    items = list(grouped.items())
    seller_refs = [
        exclusion_check.SellerRef(
            domain=key.store_host,
            merchant_id=key.seller_id or None,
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
        return [], True

    if any(verdict.excluded for verdict in seller_verdicts):
        saw_excluded_seller = True
    admitted_items = [
        item for item, verdict in zip(items, seller_verdicts) if not verdict.excluded
    ]
    if not admitted_items:
        return [], True

    admitted_hosts = sorted({key.store_host for key, _ in admitted_items})
    standings = await _query_store_verdicts(
        db,
        hosts=admitted_hosts,
        market_country=market_country,
    )
    if standings is None:
        return [], True

    old_price_mode = backend_offers_old_price_withhold_mode()

    sellers_per_item: Dict[Tuple[str, str, str], Set[str]] = {}
    for key, _ in admitted_items:
        sellers_per_item.setdefault(
            (key.store_host, key.canonical_path, key.variant_id),
            set(),
        ).add(key.seller_id)

    built: List[Tuple[OutcomeGroupKey, Dict[str, Any], float]] = []
    saw_negative_verdict = False
    for key, (latest_dt, latest_row, count_30d) in admitted_items:
        standing = standings.get(key.store_host, "unverified")
        if standing == "negative":
            saw_negative_verdict = True
            continue
        item_triple = (key.store_host, key.canonical_path, key.variant_id)
        offer = _build_offer_record(
            group_key=key,
            latest_row=latest_row,
            latest_ended_at=latest_dt,
            completed_orders_30d=count_30d,
            store_standing_verdict="positive" if standing == "positive" else "unverified",
            now_utc=now_utc,
            old_price_withhold_mode=old_price_mode,
            disambiguate_offer_id=len(sellers_per_item.get(item_triple, ())) > 1,
        )
        if offer is not None:
            built.append((key, offer, latest_dt.timestamp()))

    built.sort(
        key=lambda item: (
            item[1]["last_paid_day"],
            int(item[1]["completed_orders_30d"]),
        ),
        reverse=True,
    )
    return built, (saw_excluded_seller or saw_negative_verdict)


async def resolve_for_product_url_outcome(
    db: Any,
    product_url: Any,
    *,
    market: Optional[str] = None,
    merchant_scope: Optional[str] = None,
    requested_merchant_raw: Optional[Any] = None,
    excluded_merchants: Iterable[str] = (),
    limit: int = 10,
    now: Optional[datetime] = None,
) -> UrlResolutionOutcome:
    """Resolve URL transaction offers and report whether a safety veto must block downstream readers."""
    if not transaction_outcomes_enabled():
        return UrlResolutionOutcome([], vetoed=False)
    target = parse_product_url_target(product_url, reject_extra_query=True)
    if target is None:
        return UrlResolutionOutcome([], vetoed=False)
    if await _is_url_vetoed_by_stored_catalog(
        db,
        product_url=product_url,
        target=target,
        excluded_merchants=excluded_merchants,
    ):
        return UrlResolutionOutcome([], vetoed=True)
    pair = (target.store_host, target.canonical_path)
    variant_filter = {pair: {target.variant_id}} if target.variant_id is not None else None
    built, history_vetoed = await _fetch_grouped_offers(
        db,
        [pair],
        market=market,
        variant_filter_by_target=variant_filter,
        merchant_scope=merchant_scope,
        requested_merchant_raw=requested_merchant_raw,
        excluded_merchants=excluded_merchants,
        now=now,
    )
    if history_vetoed:
        return UrlResolutionOutcome([], vetoed=True)
    if not built:
        return UrlResolutionOutcome([], vetoed=False)

    distinct_owners = {
        (key.seller_id, key.shop_domain, key.product_id)
        for key, _offer, _epoch in built
    }
    if len(distinct_owners) > 1:
        return UrlResolutionOutcome([], vetoed=True)

    connected_by_host = await _query_connected_merchants_by_host(db, hosts=[target.store_host])
    if connected_by_host is None:
        return UrlResolutionOutcome([], vetoed=True)
    connected_owners = connected_by_host.get(target.store_host)
    sole_seller_id = next(iter(distinct_owners))[0]
    if not _connected_owners_allow_seller(connected_owners, sole_seller_id):
        return UrlResolutionOutcome([], vetoed=True)

    cap = max(1, int(limit or 10))
    selected = built[:cap]
    return UrlResolutionOutcome(
        [offer for _key, offer, _epoch in selected],
        vetoed=False,
        ended_epochs=tuple(
            (str(offer.get("offer_id") or ""), epoch)
            for _key, offer, epoch in selected
        ),
    )


async def resolve_for_product_url(
    db: Any,
    product_url: Any,
    *,
    market: Optional[str] = None,
    merchant_scope: Optional[str] = None,
    requested_merchant_raw: Optional[Any] = None,
    excluded_merchants: Iterable[str] = (),
    limit: int = 10,
    now: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Return standalone transaction-verified offers matching a caller's ``product_url``."""
    outcome = await resolve_for_product_url_outcome(
        db,
        product_url,
        market=market,
        merchant_scope=merchant_scope,
        requested_merchant_raw=requested_merchant_raw,
        excluded_merchants=excluded_merchants,
        limit=limit,
        now=now,
    )
    return outcome.offers


def _extract_cart_url_info(raw_cart_url: Any) -> Tuple[Optional[str], Optional[str], bool]:
    """Return ``(host, variant_id, invalid)`` from ``execution_spec.cart_url``."""
    if raw_cart_url is None:
        return None, None, False
    if not isinstance(raw_cart_url, str) or not raw_cart_url.strip():
        return None, None, False
    split = offers_partner_input._split_url(raw_cart_url)
    if split is None or split[2]:
        return None, None, True
    host = store_verdicts.fold(split[1])
    if not host or _PIVOTA_OWN_HOST_RE.search(host):
        return None, None, True
    match = _CART_SINGLE_LINE_RE.match(split[3])
    if not match:
        return host, None, True
    token = canonical_variant_token(match.group(1))
    if not token:
        return host, None, True
    return host, token, False


def _extract_storefront_product_id(
    offer: Mapping[str, Any],
    source: Mapping[str, Any],
) -> Tuple[Optional[str], bool]:
    """Extract comparable storefront product IDs on an offer; flag conflicts if two disagree."""
    found: Set[str] = set()
    candidates: List[Any] = [
        source.get("product_id"),
        offer.get("source_product_id"),
    ]
    ext_pid = source.get("external_product_id")
    if isinstance(ext_pid, (str, int)) and not isinstance(ext_pid, bool):
        ext_text = str(ext_pid).strip()
        if ext_text.isdigit():
            candidates.append(ext_text)
    pk = str(source.get("product_key") or offer.get("product_key") or "").strip()
    pk_match = _LIVE_PRODUCT_KEY_RE.match(pk)
    if pk_match:
        candidates.append(pk_match.group(1))
    items = offer.get("internal_checkout_items")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, Mapping) and item.get("product_id") is not None:
                candidates.append(item.get("product_id"))

    for raw in candidates:
        if raw is None or isinstance(raw, bool):
            continue
        val = str(raw).strip()
        if not val:
            continue
        low = val.lower()
        if low.startswith(("sig_", "pg_", "ext_", "ext:")):
            continue
        found.add(val)

    if len(found) > 1:
        return None, True
    return (next(iter(found)), False) if found else (None, False)


def _extract_offer_identity(offer: Mapping[str, Any]) -> Optional[OfferIdentity]:
    """Strictly validate all URL, host, seller, product, and variant fields on an existing offer.

    Returns ``None`` if the offer lacks a verifiable storefront URL or real variant ID, is a
    product-level fallback (``source.variant_match != 'exact'``), or has any conflicting URL, host,
    seller, product, or variant fields.
    """
    source = offer.get("source") if isinstance(offer.get("source"), Mapping) else {}
    exec_spec = offer.get("execution_spec") if isinstance(offer.get("execution_spec"), Mapping) else {}
    req_live = (
        offer.get("requires_live_verification")
        if isinstance(offer.get("requires_live_verification"), Mapping)
        else {}
    )

    raw_variant_match = source.get("variant_match")
    if raw_variant_match is not None and str(raw_variant_match).strip().lower() != "exact":
        return None

    # 1. Storefront product URLs must all parse cleanly (reject_extra_query=True) and agree on (host, path).
    raw_url_fields: List[Tuple[str, Any]] = [
        ("source.canonical_url", source.get("canonical_url")),
        ("source.destination_url", source.get("destination_url")),
        ("source.product_url", source.get("product_url")),
        ("offer.product_url", offer.get("product_url")),
        ("offer.canonical_url", offer.get("canonical_url")),
        ("offer.destination_url", offer.get("destination_url")),
        ("exec_spec.pdp_url", exec_spec.get("pdp_url")),
        ("offer.url", offer.get("url")),
    ]
    parsed_targets: List[ProductUrlTarget] = []
    for field_name, raw_val in raw_url_fields:
        if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
            continue
        if not isinstance(raw_val, str):
            return None
        # Ignore signed Pivota /r redirect URLs if ever placed in `offer.url`.
        split = offers_partner_input._split_url(raw_val)
        if field_name == "offer.url" and split is not None and (
            split[3] == "/r" or _PIVOTA_OWN_HOST_RE.search(split[1])
        ):
            continue
        parsed = parse_product_url_target(
            raw_val,
            reject_extra_query=True,
            allow_pivota_attribution_query=(field_name == "exec_spec.pdp_url"),
        )
        if parsed is None:
            return None
        parsed_targets.append(parsed)

    if not parsed_targets:
        return None

    target_pairs = {(t.store_host, t.canonical_path) for t in parsed_targets}
    if len(target_pairs) != 1:
        return None
    store_host, canonical_path = next(iter(target_pairs))

    url_variants = {t.variant_id for t in parsed_targets if t.variant_id is not None}
    if len(url_variants) > 1:
        return None
    url_pinned_variant = next(iter(url_variants), None)

    # 2. Cart URL (when present) must agree on host and single-line variant ID.
    cart_host, cart_variant, cart_invalid = _extract_cart_url_info(exec_spec.get("cart_url"))
    if cart_invalid:
        return None
    if cart_host is not None and cart_host != store_host:
        return None

    # 3. Domain/host fields and seller/merchant IDs must never disagree.
    explicit_hosts: Set[str] = set()
    for raw_domain in (
        offer.get("store_host"),
        offer.get("merchant_domain"),
        offer.get("domain"),
        source.get("store_host"),
        source.get("merchant_domain"),
        source.get("domain"),
        exec_spec.get("merchant_domain"),
    ):
        if raw_domain is None or (isinstance(raw_domain, str) and not raw_domain.strip()):
            continue
        folded_domain = _fold_host_candidate(raw_domain)
        if folded_domain is None:
            return None
        explicit_hosts.add(folded_domain)

    opaque_sellers: Set[str] = set()
    seller_candidates: List[Any] = [
        offer.get("merchant_id"),
        offer.get("seller_id"),
        source.get("merchant_id"),
        source.get("seller_id"),
        exec_spec.get("merchant_id"),
    ]
    items = offer.get("internal_checkout_items")
    if isinstance(items, list):
        if len(items) > 1:
            return None
        for item in items:
            if not isinstance(item, Mapping):
                return None
            seller_candidates.append(item.get("merchant_id"))

    for raw_seller in seller_candidates:
        if raw_seller is None or isinstance(raw_seller, bool):
            continue
        s = str(raw_seller).strip()
        if not s or s.lower() in _SENTINEL_MERCHANT_LITERALS:
            continue
        if "." in s or "://" in s:
            folded_seller_host = _fold_host_candidate(s)
            if folded_seller_host is None:
                return None
            explicit_hosts.add(folded_seller_host)
        else:
            opaque_sellers.add(s)

    if any(h != store_host for h in explicit_hosts):
        return None
    if len(opaque_sellers) > 1:
        return None
    seller_id = next(iter(opaque_sellers), None)

    # Optional shop_domain / myshopify_domain on the offer or source.
    shop_domains: Set[str] = set()
    for raw_shop in (
        offer.get("shop_domain"),
        offer.get("myshopify_domain"),
        source.get("shop_domain"),
        source.get("myshopify_domain"),
    ):
        if raw_shop is None or (isinstance(raw_shop, str) and not raw_shop.strip()):
            continue
        folded_shop = _fold_host_candidate(raw_shop)
        if folded_shop is None:
            return None
        shop_domains.add(folded_shop)
    if len(shop_domains) > 1:
        return None
    shop_domain = next(iter(shop_domains), None)

    # 4. Product ID references (for restatement rejection + cross-product collision check).
    storefront_product_id, pid_conflict = _extract_storefront_product_id(offer, source)
    if pid_conflict:
        return None

    product_refs_for_restatement = [
        str(val).strip()
        for val in (
            offer.get("product_id"),
            offer.get("product_key"),
            offer.get("source_product_id"),
            source.get("product_id"),
            source.get("external_product_id"),
            source.get("product_key"),
            source.get("seed_id"),
        )
        if val is not None and not isinstance(val, bool) and str(val).strip()
    ]

    # 5. All present variant carriers must be non-synthetic and strictly equal.
    variant_tokens: Set[str] = set()
    if url_pinned_variant is not None:
        token = canonical_variant_token(url_pinned_variant, product_ids=product_refs_for_restatement)
        if token is None:
            return None
        variant_tokens.add(token)
    if cart_variant is not None:
        token = canonical_variant_token(cart_variant, product_ids=product_refs_for_restatement)
        if token is None:
            return None
        variant_tokens.add(token)

    raw_variant_carriers: List[Any] = [
        offer.get("variant_id"),
        offer.get("shopify_variant_id"),
        offer.get("sku_id"),
        source.get("variant_id"),
        source.get("retailer_variant_id"),
        exec_spec.get("variant_id"),
        req_live.get("lookup_variant_id"),
    ]
    if isinstance(items, list):
        for item in items:
            if isinstance(item, Mapping):
                if item.get("variant_id") is None:
                    return None
                raw_variant_carriers.append(item.get("variant_id"))

    for raw_vid in raw_variant_carriers:
        if raw_vid is None or (isinstance(raw_vid, str) and not raw_vid.strip()):
            continue
        token = canonical_variant_token(raw_vid, product_ids=product_refs_for_restatement)
        if token is None:
            return None
        variant_tokens.add(token)

    if len(variant_tokens) != 1:
        return None

    return OfferIdentity(
        store_host=store_host,
        canonical_path=canonical_path,
        variant_id=next(iter(variant_tokens)),
        url_pinned_variant=url_pinned_variant,
        seller_id=seller_id,
        shop_domain=shop_domain,
        storefront_product_id=storefront_product_id,
    )


def _offer_url_and_variant(offer: Mapping[str, Any]) -> Tuple[Optional[ProductUrlTarget], Optional[str]]:
    """Backwards-compatible helper returning validated ``(ProductUrlTarget, variant_id)`` or ``(None, None)``."""
    ident = _extract_offer_identity(offer)
    if ident is None:
        return None, None
    return (
        ProductUrlTarget(
            store_host=ident.store_host,
            canonical_path=ident.canonical_path,
            variant_id=ident.url_pinned_variant,
        ),
        ident.variant_id,
    )


def _outcome_matches_offer(
    ident: OfferIdentity,
    key: OutcomeGroupKey,
    *,
    connected_owners_for_host: Optional[Set[str]],
    unambiguous_target_lineage: bool,
) -> bool:
    if ident.store_host != key.store_host or ident.canonical_path != key.canonical_path:
        return False
    if ident.variant_id != key.variant_id:
        return False
    # Active connected store ownership in `merchant_stores` governs BOTH explicit-seller and
    # domain-only offers: once the store domain is owned by another merchant, has multiple active
    # owners, or has a NULL merchant_id, older sellers no longer receive transaction credit.
    if not _connected_owners_allow_seller(connected_owners_for_host, key.seller_id):
        return False
    if ident.seller_id is not None:
        if ident.seller_id != key.seller_id:
            return False
    else:
        if not unambiguous_target_lineage:
            return False
    if ident.shop_domain is not None and ident.shop_domain != key.shop_domain:
        return False
    if (
        ident.storefront_product_id is not None
        and key.product_id
        and ident.storefront_product_id != key.product_id
    ):
        return False
    return True


def _normalize_requested_variants(
    requested_variant_id: Optional[Any],
    requested_variant_aliases: Optional[Iterable[Any]],
) -> Optional[Set[str]]:
    tokens: Set[str] = set()
    had_input = False
    for raw in [requested_variant_id, *(list(requested_variant_aliases or []))]:
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            continue
        had_input = True
        tok = canonical_variant_token(raw)
        if tok is not None:
            tokens.add(tok)
    if not had_input:
        return None
    return tokens


async def enrich_or_append_offers(
    db: Any,
    offers: List[Dict[str, Any]],
    *,
    market: Optional[str] = None,
    merchant_scope: Optional[str] = None,
    requested_merchant_raw: Optional[Any] = None,
    requested_variant_id: Optional[Any] = None,
    requested_variant_aliases: Optional[Iterable[Any]] = None,
    excluded_merchants: Iterable[str] = (),
    limit: int = 10,
    now: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Enrich strictly agreeing offers and append sibling variants of proven product/seller lineages.

    Never credits an outcome across mismatched ``seller_id``/``merchant_id``, ``shop_domain``,
    conflicting URLs/domains, synthetic/fallback variants, or mismatched ``product_id``/``variant_id``.
    Unseen variants are appended only when the caller did not request a specific ``sku_id``/variant,
    the matched listing URL is not pinned to a single ``?variant=``, and that exact
    ``(store_host, canonical_path, seller_id, shop_domain, product_id)`` lineage already matched at
    least one variant on the response.
    """
    if not transaction_outcomes_enabled() or not offers:
        return offers

    market_pair = _normalize_target_market(market)
    if market_pair is None:
        return offers
    _target_market, target_currency = market_pair

    wanted_variants = _normalize_requested_variants(requested_variant_id, requested_variant_aliases)
    if wanted_variants is not None and not wanted_variants:
        return offers

    identities: List[Optional[OfferIdentity]] = []
    targets: List[Tuple[str, str]] = []
    seen_targets: Set[Tuple[str, str]] = set()
    existing_variants_by_target: Dict[Tuple[str, str], Set[str]] = {}
    unpinned_targets: Set[Tuple[str, str]] = set()

    for offer in offers:
        if not isinstance(offer, Mapping):
            identities.append(None)
            continue
        source_map = offer.get("source") if isinstance(offer.get("source"), Mapping) else {}
        raw_offer_ccy = offer.get("currency")
        if raw_offer_ccy is None or (isinstance(raw_offer_ccy, str) and not raw_offer_ccy.strip()):
            raw_offer_ccy = source_map.get("currency") or source_map.get("price_currency")
        if raw_offer_ccy is not None and str(raw_offer_ccy).strip():
            if str(raw_offer_ccy).strip().upper() != target_currency:
                identities.append(None)
                continue
        ident = _extract_offer_identity(offer)
        if ident is None:
            identities.append(None)
            continue
        if wanted_variants is not None and ident.variant_id not in wanted_variants:
            identities.append(None)
            continue
        identities.append(ident)
        pair = (ident.store_host, ident.canonical_path)
        existing_variants_by_target.setdefault(pair, set()).add(ident.variant_id)
        if ident.url_pinned_variant is None:
            unpinned_targets.add(pair)
        if pair not in seen_targets:
            seen_targets.add(pair)
            targets.append(pair)

    if not targets:
        return offers

    built, _history_vetoed = await _fetch_grouped_offers(
        db,
        targets,
        market=market,
        global_variant_filter=wanted_variants,
        merchant_scope=merchant_scope,
        requested_merchant_raw=requested_merchant_raw,
        excluded_merchants=excluded_merchants,
        now=now,
    )
    if not built:
        return offers

    connected_by_host = await _query_connected_merchants_by_host(
        db,
        hosts=sorted({h for h, _ in targets}),
    )
    if connected_by_host is None:
        return offers

    lineages_by_target: Dict[Tuple[str, str], Set[Tuple[str, str, str, str, str]]] = {}
    for key, _tx_offer, _epoch in built:
        lineages_by_target.setdefault(key.target_pair, set()).add(key.seller_lineage)

    matched_group_keys: Set[OutcomeGroupKey] = set()
    proven_append_lineages: Set[Tuple[str, str, str, str, str]] = set()
    result: List[Dict[str, Any]] = []

    for offer, ident in zip(offers, identities):
        if not isinstance(offer, Mapping) or ident is None:
            result.append(offer)
            continue
        pair = (ident.store_host, ident.canonical_path)
        unambiguous_lineage = len(lineages_by_target.get(pair, ())) == 1
        connected_owners = connected_by_host.get(ident.store_host)

        candidates = [
            (key, tx_offer)
            for key, tx_offer, _epoch in built
            if _outcome_matches_offer(
                ident,
                key,
                connected_owners_for_host=connected_owners,
                unambiguous_target_lineage=unambiguous_lineage,
            )
        ]
        if len(candidates) != 1:
            result.append(offer)
            continue

        matched_key, tx_offer = candidates[0]
        matched_group_keys.add(matched_key)
        if ident.url_pinned_variant is None:
            proven_append_lineages.add(matched_key.seller_lineage)
        enriched = dict(offer)
        enriched["transaction_verified"] = True
        enriched["last_paid_price"] = dict(tx_offer["last_paid_price"])
        enriched["store_standing_verdict"] = tx_offer["store_standing_verdict"]
        result.append(enriched)

    if wanted_variants is not None or not proven_append_lineages:
        return result

    cap = max(1, int(limit or 10))
    appended_target_variants: Set[Tuple[str, str, str]] = set()
    for key, tx_offer, _epoch in built:
        if len(result) >= cap:
            break
        if key in matched_group_keys:
            continue
        if key.target_pair not in unpinned_targets:
            continue
        if key.seller_lineage not in proven_append_lineages:
            continue
        if key.variant_id in existing_variants_by_target.get(key.target_pair, ()):
            continue
        triple = (key.store_host, key.canonical_path, key.variant_id)
        if triple in appended_target_variants:
            continue
        appended_target_variants.add(triple)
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
            "market": _normalize_target_market(market)[0] if _normalize_target_market(market) else None,
            "sources": [
                {
                    "source": "transaction_verified_outcomes",
                    "status": "ok",
                    "reason_code": "ok",
                    "row_count": len(offers),
                }
            ],
        },
        "subject_resolution": {"by": "product_url", "status": "resolved"},
        "partner_anchor": partner.anchor(),
    }

"""db/agent_observed_url_offers.py -- Agent-Observed URL Offer Ledger (migration 346, hand-applied).

Stores non-PII live product-read observations from `read_storefront_product` so `offers.resolve` can serve
fresh (<= 7d) offers by exact normalized `canonical_url` or exact validated `gtin14`.

Every `db.execute` / `db.fetch_one` / `db.fetch_all` call passes a module-level SQL constant directly
inside an explicit `if IS_POSTGRES:` branch so `tests/test_repo_sql_prepare_postgres.py` sees and plans
every PostgreSQL statement statically.

All reads and writes fail soft when `public.agent_observed_url_offers` has not been created yet (warning
logged, no exception raised).
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from db.database import IS_POSTGRES, database

logger = logging.getLogger(__name__)

TABLE = "agent_observed_url_offers"
DEFAULT_FRESHNESS_SECONDS = 7 * 86400
DEFAULT_QUERY_LIMIT = 20
STATEMENT_TIMEOUT_MS = 150

# Module-level SQL constants (passed directly to db.* for static PG PREPARE scanning).
_SET_STATEMENT_TIMEOUT_PG_SQL = "SET LOCAL statement_timeout = '150ms'"

_CHECK_CONNECTED_MERCHANT_PG_SQL = r"""
SELECT 1 AS matched
FROM merchant_stores
WHERE LOWER(TRIM(COALESCE(status, ''))) IN ('active', 'connected')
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
  ) = :store_host
LIMIT 1
"""

_CHECK_CONNECTED_MERCHANT_SQLITE_SQL = r"""
SELECT domain
FROM merchant_stores
WHERE LOWER(TRIM(COALESCE(status, ''))) IN ('active', 'connected')
  AND domain IS NOT NULL
  AND LOWER(domain) LIKE :host_like ESCAPE '\'
LIMIT 50
"""

_UPSERT_OFFER_PG_SQL = """
INSERT INTO public.agent_observed_url_offers (
    store_host,
    canonical_url,
    product_url,
    market_country,
    currency,
    variant_id,
    sku,
    gtin14,
    product_title,
    variant_title,
    brand,
    platform,
    unit_minor,
    in_stock,
    observed_at,
    updated_at
) VALUES (
    :store_host,
    :canonical_url,
    :product_url,
    :market_country,
    :currency,
    :variant_id,
    :sku,
    :gtin14,
    :product_title,
    :variant_title,
    :brand,
    :platform,
    :unit_minor,
    :in_stock,
    :observed_at,
    :observed_ts
)
ON CONFLICT (store_host, canonical_url, market_country, variant_id) DO UPDATE
   SET product_url = EXCLUDED.product_url,
       currency = EXCLUDED.currency,
       sku = EXCLUDED.sku,
       gtin14 = EXCLUDED.gtin14,
       product_title = EXCLUDED.product_title,
       variant_title = EXCLUDED.variant_title,
       brand = EXCLUDED.brand,
       platform = EXCLUDED.platform,
       unit_minor = EXCLUDED.unit_minor,
       in_stock = EXCLUDED.in_stock,
       observed_at = EXCLUDED.observed_at,
       updated_at = EXCLUDED.updated_at
 WHERE EXCLUDED.observed_at > agent_observed_url_offers.observed_at
    OR (
        EXCLUDED.observed_at = agent_observed_url_offers.observed_at
        AND EXCLUDED.updated_at >= agent_observed_url_offers.updated_at
    )
RETURNING store_host
"""

_UPSERT_OFFER_SQLITE_SQL = """
INSERT INTO agent_observed_url_offers (
    store_host,
    canonical_url,
    product_url,
    market_country,
    currency,
    variant_id,
    sku,
    gtin14,
    product_title,
    variant_title,
    brand,
    platform,
    unit_minor,
    in_stock,
    observed_at,
    updated_at
) VALUES (
    :store_host,
    :canonical_url,
    :product_url,
    :market_country,
    :currency,
    :variant_id,
    :sku,
    :gtin14,
    :product_title,
    :variant_title,
    :brand,
    :platform,
    :unit_minor,
    :in_stock,
    :observed_at,
    :observed_ts
)
ON CONFLICT (store_host, canonical_url, market_country, variant_id) DO UPDATE
   SET product_url = excluded.product_url,
       currency = excluded.currency,
       sku = excluded.sku,
       gtin14 = excluded.gtin14,
       product_title = excluded.product_title,
       variant_title = excluded.variant_title,
       brand = excluded.brand,
       platform = excluded.platform,
       unit_minor = excluded.unit_minor,
       in_stock = excluded.in_stock,
       observed_at = excluded.observed_at,
       updated_at = excluded.updated_at
 WHERE excluded.observed_at > agent_observed_url_offers.observed_at
    OR (
        excluded.observed_at = agent_observed_url_offers.observed_at
        AND excluded.updated_at >= agent_observed_url_offers.updated_at
    )
RETURNING store_host
"""

_SELECT_BY_URL_PG_SQL = """
SELECT
    store_host,
    canonical_url,
    product_url,
    market_country,
    currency,
    variant_id,
    sku,
    gtin14,
    product_title,
    variant_title,
    brand,
    platform,
    unit_minor,
    in_stock,
    observed_at
FROM public.agent_observed_url_offers
WHERE canonical_url = :canonical_url
  AND market_country = :market_country
  AND currency = :currency
  AND observed_at >= :min_observed_at
ORDER BY observed_at DESC, store_host ASC, variant_id ASC
LIMIT :limit
"""

_SELECT_BY_URL_SQLITE_SQL = """
SELECT
    store_host,
    canonical_url,
    product_url,
    market_country,
    currency,
    variant_id,
    sku,
    gtin14,
    product_title,
    variant_title,
    brand,
    platform,
    unit_minor,
    in_stock,
    observed_at
FROM agent_observed_url_offers
WHERE canonical_url = :canonical_url
  AND market_country = :market_country
  AND currency = :currency
  AND observed_at >= :min_observed_at
ORDER BY observed_at DESC, store_host ASC, variant_id ASC
LIMIT :limit
"""

_SELECT_BY_GTIN_PG_SQL = """
SELECT
    store_host,
    canonical_url,
    product_url,
    market_country,
    currency,
    variant_id,
    sku,
    gtin14,
    product_title,
    variant_title,
    brand,
    platform,
    unit_minor,
    in_stock,
    observed_at
FROM public.agent_observed_url_offers
WHERE gtin14 = :gtin14
  AND market_country = :market_country
  AND currency = :currency
  AND observed_at >= :min_observed_at
ORDER BY observed_at DESC, store_host ASC, variant_id ASC
LIMIT :limit
"""

_SELECT_BY_GTIN_SQLITE_SQL = """
SELECT
    store_host,
    canonical_url,
    product_url,
    market_country,
    currency,
    variant_id,
    sku,
    gtin14,
    product_title,
    variant_title,
    brand,
    platform,
    unit_minor,
    in_stock,
    observed_at
FROM agent_observed_url_offers
WHERE gtin14 = :gtin14
  AND market_country = :market_country
  AND currency = :currency
  AND observed_at >= :min_observed_at
ORDER BY observed_at DESC, store_host ASC, variant_id ASC
LIMIT :limit
"""

_SELECT_BY_URL_VARIANT_PG_SQL = """
SELECT
    store_host,
    canonical_url,
    product_url,
    market_country,
    currency,
    variant_id,
    sku,
    gtin14,
    product_title,
    variant_title,
    brand,
    platform,
    unit_minor,
    in_stock,
    observed_at
FROM public.agent_observed_url_offers
WHERE canonical_url = :canonical_url
  AND market_country = :market_country
  AND currency = :currency
  AND variant_id = :variant_id
  AND observed_at >= :min_observed_at
ORDER BY observed_at DESC, store_host ASC
LIMIT :limit
"""

_SELECT_BY_URL_VARIANT_SQLITE_SQL = """
SELECT
    store_host,
    canonical_url,
    product_url,
    market_country,
    currency,
    variant_id,
    sku,
    gtin14,
    product_title,
    variant_title,
    brand,
    platform,
    unit_minor,
    in_stock,
    observed_at
FROM agent_observed_url_offers
WHERE canonical_url = :canonical_url
  AND market_country = :market_country
  AND currency = :currency
  AND variant_id = :variant_id
  AND observed_at >= :min_observed_at
ORDER BY observed_at DESC, store_host ASC
LIMIT :limit
"""

_SELECT_BY_GTIN_VARIANT_PG_SQL = """
SELECT
    store_host,
    canonical_url,
    product_url,
    market_country,
    currency,
    variant_id,
    sku,
    gtin14,
    product_title,
    variant_title,
    brand,
    platform,
    unit_minor,
    in_stock,
    observed_at
FROM public.agent_observed_url_offers
WHERE gtin14 = :gtin14
  AND market_country = :market_country
  AND currency = :currency
  AND variant_id = :variant_id
  AND observed_at >= :min_observed_at
ORDER BY observed_at DESC, store_host ASC
LIMIT :limit
"""

_SELECT_BY_GTIN_VARIANT_SQLITE_SQL = """
SELECT
    store_host,
    canonical_url,
    product_url,
    market_country,
    currency,
    variant_id,
    sku,
    gtin14,
    product_title,
    variant_title,
    brand,
    platform,
    unit_minor,
    in_stock,
    observed_at
FROM agent_observed_url_offers
WHERE gtin14 = :gtin14
  AND market_country = :market_country
  AND currency = :currency
  AND variant_id = :variant_id
  AND observed_at >= :min_observed_at
ORDER BY observed_at DESC, store_host ASC
LIMIT :limit
"""

GUARD_PREFILTER_CAP = 200

_SELECT_CATALOG_URL_GUARD_PG_SQL = r"""
SELECT canonical_url, merchant_id, suppression_reason, suppressed_at, sync_status
FROM public.catalog_products
WHERE canonical_url IS NOT NULL
  AND LOWER(canonical_url) LIKE :host_like ESCAPE '\'
  AND (
      LOWER(canonical_url) LIKE :path_end ESCAPE '\'
      OR LOWER(canonical_url) LIKE :path_slash ESCAPE '\'
      OR LOWER(canonical_url) LIKE :path_q ESCAPE '\'
      OR LOWER(canonical_url) LIKE :path_h ESCAPE '\'
  )
LIMIT 201
"""

_SELECT_CATALOG_URL_GUARD_SQLITE_SQL = r"""
SELECT *
FROM catalog_products
WHERE canonical_url IS NOT NULL
  AND LOWER(canonical_url) LIKE :host_like ESCAPE '\'
  AND (
      LOWER(canonical_url) LIKE :path_end ESCAPE '\'
      OR LOWER(canonical_url) LIKE :path_slash ESCAPE '\'
      OR LOWER(canonical_url) LIKE :path_q ESCAPE '\'
      OR LOWER(canonical_url) LIKE :path_h ESCAPE '\'
  )
LIMIT 201
"""

_SELECT_EXTERNAL_URL_GUARD_PG_SQL = r"""
SELECT canonical_url, status
FROM public.external_product_seeds
WHERE canonical_url IS NOT NULL
  AND LOWER(canonical_url) LIKE :host_like ESCAPE '\'
  AND (
      LOWER(canonical_url) LIKE :path_end ESCAPE '\'
      OR LOWER(canonical_url) LIKE :path_slash ESCAPE '\'
      OR LOWER(canonical_url) LIKE :path_q ESCAPE '\'
      OR LOWER(canonical_url) LIKE :path_h ESCAPE '\'
  )
LIMIT 201
"""

_SELECT_EXTERNAL_URL_GUARD_SQLITE_SQL = r"""
SELECT *
FROM external_product_seeds
WHERE canonical_url IS NOT NULL
  AND LOWER(canonical_url) LIKE :host_like ESCAPE '\'
  AND (
      LOWER(canonical_url) LIKE :path_end ESCAPE '\'
      OR LOWER(canonical_url) LIKE :path_slash ESCAPE '\'
      OR LOWER(canonical_url) LIKE :path_q ESCAPE '\'
      OR LOWER(canonical_url) LIKE :path_h ESCAPE '\'
  )
LIMIT 201
"""

_SELECT_CATALOG_GTIN_GUARD_PG_SQL = """
SELECT merchant_id, suppression_reason, suppressed_at, sync_status
FROM public.catalog_products
WHERE gtin IN (:b0, :b1, :b2, :b3)
LIMIT 201
"""

_SELECT_CATALOG_GTIN_GUARD_SQLITE_SQL = """
SELECT *
FROM catalog_products
WHERE gtin IN (:b0, :b1, :b2, :b3)
LIMIT 201
"""

# For SQLite unit tests only; never run automatically in production.
SQLITE_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS agent_observed_url_offers (
    store_host TEXT NOT NULL,
    canonical_url TEXT NOT NULL,
    product_url TEXT NOT NULL,
    market_country TEXT NOT NULL,
    currency TEXT NOT NULL,
    variant_id TEXT NOT NULL,
    sku TEXT,
    gtin14 TEXT,
    product_title TEXT,
    variant_title TEXT,
    brand TEXT,
    platform TEXT,
    unit_minor INTEGER NOT NULL CHECK (unit_minor > 0),
    in_stock INTEGER NOT NULL,
    observed_at INTEGER NOT NULL CHECK (observed_at > 0),
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (store_host, canonical_url, market_country, variant_id)
)
"""


def _supports_statement_timeout(db: Any) -> bool:
    url = str(getattr(db, "url", "") or "").strip().lower()
    return url.startswith("postgres") and hasattr(db, "transaction") and hasattr(db, "execute")


def is_table_missing_error(exc: BaseException, table_name: str) -> bool:
    t = table_name.lower()
    name = type(exc).__name__
    msg = str(exc).lower()
    sqlstate = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
    if name in ("UndefinedTableError", "UndefinedTable") or sqlstate == "42P01":
        return not msg or t in msg
    return (
        f"no such table: {t}" in msg
        or (f'relation "{t}" does not exist' in msg)
        or (f'relation "public.{t}" does not exist' in msg)
        or ("undefinedtable" in msg and t in msg)
    )


def is_undefined_table_error(exc: BaseException) -> bool:
    return is_table_missing_error(exc, TABLE)


def is_sqlite_fixture_missing_table(
    exc: BaseException,
    table_name: str,
    *,
    is_postgres: Optional[bool] = None,
) -> bool:
    """True ONLY when an in-memory SQLite unit-test fixture omitted creating a core table.

    Never returns True on PostgreSQL (`IS_POSTGRES`), on SQLSTATE `42P01`, or on Postgres-style
    `relation "..." does not exist` errors so missing core production tables always fail closed.
    """
    pg = IS_POSTGRES if is_postgres is None else bool(is_postgres)
    if pg:
        return False
    if type(exc).__name__ != "OperationalError":
        return False
    sqlstate = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
    if sqlstate:
        return False
    msg = str(exc).lower()
    if "relation " in msg:
        return False
    return f"no such table: {table_name.lower()}" in msg


def _url_guard_params(store_host: str, canonical_path_or_url: Optional[str]) -> Optional[Dict[str, str]]:
    host = _normalize_store_domain(store_host)
    if not host:
        return None
    raw_path = str(canonical_path_or_url or "").strip()
    if "://" in raw_path:
        try:
            raw_path = urlsplit(raw_path).path or ""
        except ValueError:
            raw_path = ""
    norm_path = raw_path.split("?", 1)[0].split("#", 1)[0].rstrip("/").lower()
    if not norm_path or not norm_path.startswith("/"):
        esc_host = _escape_like(host)
        return {
            "host_like": f"%{esc_host}%",
            "path_end": f"%{esc_host}%",
            "path_slash": f"%{esc_host}/%",
            "path_q": f"%{esc_host}?%",
            "path_h": f"%{esc_host}#%",
        }
    esc_host = _escape_like(host)
    esc_path = _escape_like(norm_path)
    return {
        "host_like": f"%{esc_host}%",
        "path_end": f"%{esc_path}",
        "path_slash": f"%{esc_path}/%",
        "path_q": f"%{esc_path}?%",
        "path_h": f"%{esc_path}#%",
    }


def _parse_observed_datetime(obs_int: int, raw_ts: Any) -> Tuple[datetime, str]:
    dt: Optional[datetime] = None
    if isinstance(raw_ts, datetime):
        dt = raw_ts.astimezone(timezone.utc) if raw_ts.tzinfo else raw_ts.replace(tzinfo=timezone.utc)
    elif isinstance(raw_ts, str) and raw_ts.strip():
        text = raw_ts.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
            dt = parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            dt = None
    if dt is None:
        dt = datetime.fromtimestamp(obs_int, tz=timezone.utc)
    return dt, dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _normalize_store_domain(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    text = re.sub(r"^https?://", "", text)
    text = text.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    text = text.split(":", 1)[0]
    if text.startswith("www."):
        text = text[4:]
    return text.rstrip(".")


async def is_connected_merchant_host(store_host: str, *, db: Any = None) -> bool:
    """Return True when `store_host` matches an active/connected row in `merchant_stores`.

    Fails soft to False ONLY if an in-memory SQLite unit-test fixture omitted `merchant_stores`;
    propagates missing-relation errors on PostgreSQL, timeouts, and all other DB errors so callers fail closed.
    """
    host = _normalize_store_domain(store_host)
    if not host:
        return False
    db = database if db is None else db
    try:
        if IS_POSTGRES:
            rows = await db.fetch_all(_CHECK_CONNECTED_MERCHANT_PG_SQL, {"store_host": host})
            return bool(rows)
        rows = await db.fetch_all(
            _CHECK_CONNECTED_MERCHANT_SQLITE_SQL,
            {"host_like": f"%{_escape_like(host)}%"},
        )
    except Exception as exc:
        if is_sqlite_fixture_missing_table(exc, "merchant_stores", is_postgres=IS_POSTGRES):
            return False
        raise
    for row in rows or []:
        if _normalize_store_domain(dict(row).get("domain")) == host:
            return True
    return False


async def fetch_catalog_url_candidates(
    store_host: str,
    canonical_path_or_url: Optional[str] = None,
    *,
    db: Any = None,
) -> Tuple[List[Dict[str, Any]], bool]:
    """Fetch `catalog_products` rows prefiltered by `(store_host, path)` + overflow flag."""
    params = _url_guard_params(store_host, canonical_path_or_url)
    if params is None:
        return [], False
    db = database if db is None else db
    try:
        if IS_POSTGRES:
            rows = await db.fetch_all(_SELECT_CATALOG_URL_GUARD_PG_SQL, params)
        else:
            rows = await db.fetch_all(_SELECT_CATALOG_URL_GUARD_SQLITE_SQL, params)
        items = [dict(r) for r in rows or []]
        return items[:GUARD_PREFILTER_CAP], len(items) > GUARD_PREFILTER_CAP
    except Exception as exc:
        if is_sqlite_fixture_missing_table(exc, "catalog_products", is_postgres=IS_POSTGRES):
            return [], False
        raise


async def fetch_external_url_candidates(
    store_host: str,
    canonical_path_or_url: Optional[str] = None,
    *,
    db: Any = None,
) -> Tuple[List[Dict[str, Any]], bool]:
    """Fetch `external_product_seeds` rows prefiltered by `(store_host, path)` + overflow flag."""
    params = _url_guard_params(store_host, canonical_path_or_url)
    if params is None:
        return [], False
    db = database if db is None else db
    try:
        if IS_POSTGRES:
            rows = await db.fetch_all(_SELECT_EXTERNAL_URL_GUARD_PG_SQL, params)
        else:
            rows = await db.fetch_all(_SELECT_EXTERNAL_URL_GUARD_SQLITE_SQL, params)
        items = [dict(r) for r in rows or []]
        return items[:GUARD_PREFILTER_CAP], len(items) > GUARD_PREFILTER_CAP
    except Exception as exc:
        if is_sqlite_fixture_missing_table(exc, "external_product_seeds", is_postgres=IS_POSTGRES):
            return [], False
        raise


async def fetch_catalog_gtin_candidates(
    spellings: Sequence[str],
    *,
    db: Any = None,
) -> Tuple[List[Dict[str, Any]], bool]:
    """Fetch `catalog_products` rows matching up to 4 GTIN spellings + overflow flag."""
    cleaned = [str(s).strip() for s in spellings if str(s or "").strip()]
    if not cleaned:
        return [], False
    padded = (cleaned + [cleaned[0]] * 4)[:4]
    params = {"b0": padded[0], "b1": padded[1], "b2": padded[2], "b3": padded[3]}
    db = database if db is None else db
    try:
        if IS_POSTGRES:
            rows = await db.fetch_all(_SELECT_CATALOG_GTIN_GUARD_PG_SQL, params)
        else:
            rows = await db.fetch_all(_SELECT_CATALOG_GTIN_GUARD_SQLITE_SQL, params)
        items = [dict(r) for r in rows or []]
        return items[:GUARD_PREFILTER_CAP], len(items) > GUARD_PREFILTER_CAP
    except Exception as exc:
        if is_sqlite_fixture_missing_table(exc, "catalog_products", is_postgres=IS_POSTGRES):
            return [], False
        if not IS_POSTGRES and "no such column: gtin" in str(exc).lower():
            return [], False
        raise


async def upsert_observed_offer(row: Mapping[str, Any], *, db: Any = None) -> Optional[bool]:
    """Monotonically upsert one observed offer row (with microsecond ordering on equal seconds).

    Binds a timezone-aware `datetime` on PostgreSQL (asyncpg binary protocol) and fixed-width
    UTC ISO-8601 microsecond text on SQLite.
    """
    obs_int = int(row["observed_at"])
    obs_dt, obs_ts_text = _parse_observed_datetime(obs_int, row.get("observed_ts"))
    params = {
        "store_host": str(row["store_host"]),
        "canonical_url": str(row["canonical_url"]),
        "product_url": str(row["product_url"]),
        "market_country": str(row["market_country"]),
        "currency": str(row["currency"]),
        "variant_id": str(row["variant_id"]),
        "sku": row.get("sku"),
        "gtin14": row.get("gtin14"),
        "product_title": row.get("product_title"),
        "variant_title": row.get("variant_title"),
        "brand": row.get("brand"),
        "platform": row.get("platform"),
        "unit_minor": int(row["unit_minor"]),
        "in_stock": bool(row["in_stock"]),
        "observed_at": obs_int,
        "observed_ts": obs_dt if IS_POSTGRES else obs_ts_text,
    }
    db = database if db is None else db
    try:
        if _supports_statement_timeout(db):
            async with db.transaction():
                if IS_POSTGRES:
                    await db.execute(_SET_STATEMENT_TIMEOUT_PG_SQL)
                    written = await db.fetch_one(_UPSERT_OFFER_PG_SQL, params)
                else:
                    written = await db.fetch_one(_UPSERT_OFFER_SQLITE_SQL, params)
        elif IS_POSTGRES:
            written = await db.fetch_one(_UPSERT_OFFER_PG_SQL, params)
        else:
            written = await db.fetch_one(_UPSERT_OFFER_SQLITE_SQL, params)
        return written is not None
    except Exception as exc:
        if is_undefined_table_error(exc):
            logger.warning(
                "agent_observed_url_offers: table missing on upsert; skipping (error_type=%s)",
                type(exc).__name__,
            )
            return None
        raise


async def find_fresh_offers_by_url(
    *,
    canonical_url: str,
    market_country: str,
    currency: str,
    min_observed_at: int,
    limit: int = DEFAULT_QUERY_LIMIT,
    db: Any = None,
) -> List[Dict[str, Any]]:
    """Return fresh observed offer rows matching exact normalized `canonical_url` + market + currency."""
    params = {
        "canonical_url": str(canonical_url),
        "market_country": str(market_country).upper(),
        "currency": str(currency).upper(),
        "min_observed_at": int(min_observed_at),
        "limit": max(1, min(int(limit), 100)),
    }
    db = database if db is None else db
    try:
        if _supports_statement_timeout(db):
            async with db.transaction():
                if IS_POSTGRES:
                    await db.execute(_SET_STATEMENT_TIMEOUT_PG_SQL)
                    rows = await db.fetch_all(_SELECT_BY_URL_PG_SQL, params)
                else:
                    rows = await db.fetch_all(_SELECT_BY_URL_SQLITE_SQL, params)
        elif IS_POSTGRES:
            rows = await db.fetch_all(_SELECT_BY_URL_PG_SQL, params)
        else:
            rows = await db.fetch_all(_SELECT_BY_URL_SQLITE_SQL, params)
        return [dict(r) for r in rows or []]
    except Exception as exc:
        if is_undefined_table_error(exc):
            logger.warning(
                "agent_observed_url_offers: table missing on url read; returning empty (error_type=%s)",
                type(exc).__name__,
            )
            return []
        raise


async def find_fresh_offers_by_gtin(
    *,
    gtin14: str,
    market_country: str,
    currency: str,
    min_observed_at: int,
    limit: int = DEFAULT_QUERY_LIMIT,
    db: Any = None,
) -> List[Dict[str, Any]]:
    """Return fresh observed offer rows matching exact validated `gtin14` + market + currency."""
    params = {
        "gtin14": str(gtin14),
        "market_country": str(market_country).upper(),
        "currency": str(currency).upper(),
        "min_observed_at": int(min_observed_at),
        "limit": max(1, min(int(limit), 100)),
    }
    db = database if db is None else db
    try:
        if _supports_statement_timeout(db):
            async with db.transaction():
                if IS_POSTGRES:
                    await db.execute(_SET_STATEMENT_TIMEOUT_PG_SQL)
                    rows = await db.fetch_all(_SELECT_BY_GTIN_PG_SQL, params)
                else:
                    rows = await db.fetch_all(_SELECT_BY_GTIN_SQLITE_SQL, params)
        elif IS_POSTGRES:
            rows = await db.fetch_all(_SELECT_BY_GTIN_PG_SQL, params)
        else:
            rows = await db.fetch_all(_SELECT_BY_GTIN_SQLITE_SQL, params)
        return [dict(r) for r in rows or []]
    except Exception as exc:
        if is_undefined_table_error(exc):
            logger.warning(
                "agent_observed_url_offers: table missing on gtin read; returning empty (error_type=%s)",
                type(exc).__name__,
            )
            return []
        raise


async def find_fresh_offers_by_url_and_variant(
    *,
    canonical_url: str,
    variant_id: str,
    market_country: str,
    currency: str,
    min_observed_at: int,
    limit: int = 5,
    db: Any = None,
) -> List[Dict[str, Any]]:
    """Return fresh observed offer rows matching exact `(canonical_url, variant_id)` + market + currency."""
    params = {
        "canonical_url": str(canonical_url),
        "variant_id": str(variant_id),
        "market_country": str(market_country).upper(),
        "currency": str(currency).upper(),
        "min_observed_at": int(min_observed_at),
        "limit": max(1, min(int(limit), 20)),
    }
    db = database if db is None else db
    try:
        if _supports_statement_timeout(db):
            async with db.transaction():
                if IS_POSTGRES:
                    await db.execute(_SET_STATEMENT_TIMEOUT_PG_SQL)
                    rows = await db.fetch_all(_SELECT_BY_URL_VARIANT_PG_SQL, params)
                else:
                    rows = await db.fetch_all(_SELECT_BY_URL_VARIANT_SQLITE_SQL, params)
        elif IS_POSTGRES:
            rows = await db.fetch_all(_SELECT_BY_URL_VARIANT_PG_SQL, params)
        else:
            rows = await db.fetch_all(_SELECT_BY_URL_VARIANT_SQLITE_SQL, params)
        return [dict(r) for r in rows or []]
    except Exception as exc:
        if is_undefined_table_error(exc):
            logger.warning(
                "agent_observed_url_offers: table missing on url-variant read; returning empty (error_type=%s)",
                type(exc).__name__,
            )
            return []
        raise


async def find_fresh_offers_by_gtin_and_variant(
    *,
    gtin14: str,
    variant_id: str,
    market_country: str,
    currency: str,
    min_observed_at: int,
    limit: int = 5,
    db: Any = None,
) -> List[Dict[str, Any]]:
    """Return fresh observed offer rows matching exact `(gtin14, variant_id)` + market + currency."""
    params = {
        "gtin14": str(gtin14),
        "variant_id": str(variant_id),
        "market_country": str(market_country).upper(),
        "currency": str(currency).upper(),
        "min_observed_at": int(min_observed_at),
        "limit": max(1, min(int(limit), 20)),
    }
    db = database if db is None else db
    try:
        if _supports_statement_timeout(db):
            async with db.transaction():
                if IS_POSTGRES:
                    await db.execute(_SET_STATEMENT_TIMEOUT_PG_SQL)
                    rows = await db.fetch_all(_SELECT_BY_GTIN_VARIANT_PG_SQL, params)
                else:
                    rows = await db.fetch_all(_SELECT_BY_GTIN_VARIANT_SQLITE_SQL, params)
        elif IS_POSTGRES:
            rows = await db.fetch_all(_SELECT_BY_GTIN_VARIANT_PG_SQL, params)
        else:
            rows = await db.fetch_all(_SELECT_BY_GTIN_VARIANT_SQLITE_SQL, params)
        return [dict(r) for r in rows or []]
    except Exception as exc:
        if is_undefined_table_error(exc):
            logger.warning(
                "agent_observed_url_offers: table missing on gtin-variant read; returning empty (error_type=%s)",
                type(exc).__name__,
            )
            return []
        raise


__all__ = [
    "DEFAULT_FRESHNESS_SECONDS",
    "DEFAULT_QUERY_LIMIT",
    "GUARD_PREFILTER_CAP",
    "SQLITE_CREATE_TABLE_SQL",
    "STATEMENT_TIMEOUT_MS",
    "TABLE",
    "fetch_catalog_gtin_candidates",
    "fetch_catalog_url_candidates",
    "fetch_external_url_candidates",
    "find_fresh_offers_by_gtin",
    "find_fresh_offers_by_gtin_and_variant",
    "find_fresh_offers_by_url",
    "find_fresh_offers_by_url_and_variant",
    "is_connected_merchant_host",
    "is_sqlite_fixture_missing_table",
    "is_table_missing_error",
    "is_undefined_table_error",
    "upsert_observed_offer",
]

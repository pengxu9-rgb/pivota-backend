"""Stored WooCommerce checkout-link proofs: one row per catalog (product_key, sku_key). Migration 315.

WHY THIS EXISTS. The A2A rail buys a WooCommerce store's product through its `/checkout-link/`
(services.outbound_links_service.build_woo_checkout_link). Whether that is safe for one product -- the
store's own product id, the product for sale at our price, a card gateway offered, the link landing on
checkout with our click id -- is what services.woo_checkout_link_preflight reads from the store's public
Store API. A purchase must never call the store, so a proof job (a later change) stores the preflight's
answer here, and the A2A create path's WooCommerce branch (routes/agent_commerce_woo_cart.py) reads it.

WHO CREATES IT. `fetch_proofs()` calls `ensure_table()`, and only from that branch, which runs only while
A2A_WOO_CHECKOUT_LINK_ENABLED is on and the host is in A2A_WOO_MERCHANTS: with the flag off no request
path creates the table. An empty table reads as "no proof", which refuses the purchase.

Migrations do not self-apply in prod; `ensure_table()` runs the same CREATE at first use (the
db/enrichment_cart_variant_proofs.py pattern). db/migrations/315_woo_checkout_link_proofs.sql is the
record; tests/test_woo_checkout_link_proofs_postgres.py checks through the catalog that the two build the
same table.

TWO DIALECT DIFFERENCES. The currency CHECK is a regex on Postgres, which SQLite cannot parse; the SQLite
build (tests only) spells the same rule with GLOB. And SQLite has no schemas, so its build names the table
without `public.`. A test pins that these are the only differences.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from db._ddl_guard import apply_ddl_statements, reset_ddl_state
from db.database import IS_POSTGRES
from db.schema_guard import guarded_statements

logger = logging.getLogger(__name__)

TABLE = "woo_checkout_link_proofs"

#: The one verdict a purchase may rely on (services.woo_checkout_link_preflight.Verdict.ELIGIBLE).
VERDICT_ELIGIBLE = "ELIGIBLE"
#: The most proof rows read for one product: more is not one product a buyer can be sure of.
MAX_PROOFS_PER_PRODUCT = 50

_DDL_READY = False
_DDL_LOCK = asyncio.Lock()

POSTGRES_CURRENCY_CHECK = "currency ~ '^[A-Z]{3}$'"
SQLITE_CURRENCY_CHECK = "currency GLOB '[A-Z][A-Z][A-Z]'"

# Mirrors db/migrations/315_woo_checkout_link_proofs.sql, character for character inside the statement
# (tests/test_woo_checkout_link_proofs.py compares them).
_CREATE_POSTGRES = """
    CREATE TABLE IF NOT EXISTS public.woo_checkout_link_proofs (
      product_key     TEXT NOT NULL,
      sku_key         TEXT NOT NULL,
      shop_host       TEXT NOT NULL CHECK (length(shop_host) >= 1 AND length(shop_host) <= 255),
      woo_product_id  TEXT NOT NULL CHECK (
        length(woo_product_id) >= 1 AND length(woo_product_id) <= 20 AND ltrim(woo_product_id, '0123456789') = ''
        AND woo_product_id NOT LIKE '0%'
      ),
      product_type    TEXT,
      verdict         TEXT NOT NULL,
      price_minor     BIGINT CHECK (price_minor IS NULL OR price_minor >= 0),
      currency        TEXT CHECK (currency IS NULL OR currency ~ '^[A-Z]{3}$'),
      card_available  BOOLEAN,
      checked_at      TIMESTAMPTZ NOT NULL,
      created_at      TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
      updated_at      TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
      CONSTRAINT ck_woo_checkout_link_proofs_eligible_has_evidence CHECK (
        verdict <> 'ELIGIBLE' OR (
          price_minor IS NOT NULL AND price_minor > 0 AND currency IS NOT NULL
          AND card_available IS NOT NULL AND card_available = TRUE
          AND product_type IS NOT NULL AND product_type IN ('simple', 'variation')
        )
      ),
      PRIMARY KEY (product_key, sku_key)
    )
    """
#: SQLite has no schemas: its build names the table bare. The only other difference is the currency rule.
POSTGRES_TABLE_NAME = f"public.{TABLE}"
_CREATE_SQLITE = (_CREATE_POSTGRES.replace(POSTGRES_CURRENCY_CHECK, SQLITE_CURRENCY_CHECK)
                  .replace(f"EXISTS {POSTGRES_TABLE_NAME} (", f"EXISTS {TABLE} ("))
if "public." in _CREATE_SQLITE:  # the anchor moved: fail at import, not in a test DB
    raise RuntimeError("the SQLite build still names a schema")

_DDL_STATEMENTS = guarded_statements([_CREATE_POSTGRES] if IS_POSTGRES else [_CREATE_SQLITE])

_DDL_LABEL = "ensure_woo_checkout_link_proofs"

#: One catalog read before any DDL: does the table exist, and is this transaction read-only. Postgres
#: refuses `CREATE TABLE IF NOT EXISTS` in a read-only transaction even when the table exists
#: (db/enrichment_cart_variant_proofs.py, `_PROBE_POSTGRES`).
_PROBE_POSTGRES = f"""
    SELECT to_regclass('public.{TABLE}') IS NOT NULL AS table_exists,
           current_setting('transaction_read_only') = 'on' AS read_only
"""

_READY, _ABSENT, _FAILED = "ready", "absent", "failed"


async def _ensure() -> str:
    global _DDL_READY
    if _DDL_READY:
        return _READY
    async with _DDL_LOCK:
        if _DDL_READY:
            return _READY
        from db.database import database

        if IS_POSTGRES:
            probe = await database.fetch_one(_PROBE_POSTGRES)
            if probe["table_exists"]:
                _DDL_READY = True
                return _READY
            if probe["read_only"]:
                return _ABSENT
        _DDL_READY = await apply_ddl_statements(
            _DDL_STATEMENTS, label=_DDL_LABEL, logger=logger, execute=database.execute,
        )
    return _READY if _DDL_READY else _FAILED


async def ensure_table() -> bool:
    """Create the table if it is missing. True once it is known to exist; memoized only after success.
    Inside a read-only transaction it never runs DDL: a missing table is False."""
    return await _ensure() == _READY


#: Every proof of one product, the columns the reader checks, nothing inferred. Bounded one past the cap
#: so the reader can tell "too many" from "exactly the cap".
_SELECT_PROOFS_SQL = f"""
    SELECT product_key, sku_key, shop_host, woo_product_id, product_type, verdict,
           price_minor, currency, card_available, checked_at
      FROM woo_checkout_link_proofs
     WHERE product_key = :product_key
     ORDER BY sku_key
     LIMIT {MAX_PROOFS_PER_PRODUCT + 1}
"""

#: After a failed `ensure_table()` on the request path, how long the reader answers "no proof" without
#: trying the DDL again (the enrichment reader's rule).
FETCH_DDL_RETRY_SECONDS = 60.0
_FETCH_DDL_FAILED_AT: Optional[float] = None


async def fetch_proofs(product_key: str) -> List[Dict[str, Any]]:
    """Every proof row of `product_key` (at most MAX_PROOFS_PER_PRODUCT + 1), as plain dicts, sku_key
    order. [] when there is none AND when the table cannot be created: a proof nobody can read is a
    missing proof, which the reader refuses. A failed `ensure_table()` is remembered for
    FETCH_DDL_RETRY_SECONDS. A database error on the probe or the SELECT propagates, as every other read
    on the purchase path does."""
    global _DDL_READY, _FETCH_DDL_FAILED_AT
    from db.database import database

    if (_FETCH_DDL_FAILED_AT is not None and not _DDL_READY
            and time.monotonic() - _FETCH_DDL_FAILED_AT < FETCH_DDL_RETRY_SECONDS):
        if not IS_POSTGRES or not (await database.fetch_one(_PROBE_POSTGRES))["table_exists"]:
            return []
        _DDL_READY = True
    state = await _ensure()
    if state == _FAILED:
        _FETCH_DDL_FAILED_AT = time.monotonic()
        return []
    if state == _ABSENT:
        return []
    _FETCH_DDL_FAILED_AT = None
    rows = await database.fetch_all(_SELECT_PROOFS_SQL, {"product_key": product_key})
    return [_as_read(dict(row)) for row in rows]


def _as_read(row: Dict[str, Any]) -> Dict[str, Any]:
    """SQLite (tests only) stores a BOOLEAN as 0/1: read back as the bool Postgres returns, so the reader's
    `is True` means the same on both. Any other value is left as it is (and is not usable)."""
    value = row.get("card_available")
    if type(value) is int and value in (0, 1):
        row["card_available"] = bool(value)
    return row


_SQLITE_PRESENT = f"SELECT count(*) AS n FROM sqlite_master WHERE type = 'table' AND name = '{TABLE}'"


async def table_present() -> bool:
    """Whether the table exists, by a catalog read only: NEVER DDL. The proof job (jobs/woo_checkout_link_proof.py)
    requires it before contacting any store, so in production the table is only ever built by the 315 kit, as
    the kit's role, and never first by an app process."""
    from db.database import database

    if IS_POSTGRES:
        return bool((await database.fetch_one(_PROBE_POSTGRES))["table_exists"])
    return bool((await database.fetch_one(_SQLITE_PRESENT))["n"])


#: The writer. A proof is replaced whole: every column but the key and created_at takes the new run's value.
_UPSERT_SQL = f"""
    INSERT INTO {TABLE} (product_key, sku_key, shop_host, woo_product_id, product_type, verdict,
                         price_minor, currency, card_available, checked_at)
    VALUES (:product_key, :sku_key, :shop_host, :woo_product_id, :product_type, :verdict,
            :price_minor, :currency, :card_available, :checked_at)
    ON CONFLICT (product_key, sku_key) DO UPDATE SET
           shop_host = excluded.shop_host, woo_product_id = excluded.woo_product_id,
           product_type = excluded.product_type, verdict = excluded.verdict,
           price_minor = excluded.price_minor, currency = excluded.currency,
           card_available = excluded.card_available, checked_at = excluded.checked_at,
           updated_at = CURRENT_TIMESTAMP
"""
_VERDICT_TOKEN = re.compile(r"[A-Z][A-Z_]{0,39}")
_WOO_ID = re.compile(r"[1-9][0-9]{0,19}")
_CURRENCY = re.compile(r"[A-Z]{3}")


def proof_row(*, product_key: str, sku_key: str, shop_host: str, woo_product_id: str, product_type: Optional[str],
              verdict: str, price_minor: Optional[int], currency: Optional[str], card_available: Optional[bool],
              checked_at: datetime) -> Dict[str, Any]:
    """The row `upsert_proof` writes, checked by the table's own rules first (a ValueError names the field), so
    a bad row never reaches the database. An ELIGIBLE row needs all its evidence."""
    def bad(field: str) -> ValueError:
        return ValueError(f"woo proof row: {field}")

    for name, value in (("product_key", product_key), ("sku_key", sku_key)):
        if not isinstance(value, str) or not value or value != value.strip():
            raise bad(name)
    if not isinstance(shop_host, str) or not 1 <= len(shop_host) <= 255:
        raise bad("shop_host")
    if not isinstance(woo_product_id, str) or not _WOO_ID.fullmatch(woo_product_id):
        raise bad("woo_product_id")
    if not isinstance(verdict, str) or not _VERDICT_TOKEN.fullmatch(verdict):
        raise bad("verdict")
    if price_minor is not None and (type(price_minor) is not int or price_minor < 0):
        raise bad("price_minor")
    if currency is not None and (not isinstance(currency, str) or not _CURRENCY.fullmatch(currency)):
        raise bad("currency")
    if card_available is not None and type(card_available) is not bool:
        raise bad("card_available")
    if product_type is not None and (not isinstance(product_type, str) or not product_type):
        raise bad("product_type")
    if not isinstance(checked_at, datetime) or checked_at.tzinfo is None:
        raise bad("checked_at")
    if verdict == VERDICT_ELIGIBLE and not (
        price_minor is not None and price_minor > 0 and currency is not None and card_available is True
        and product_type in ("simple", "variation")
    ):
        raise bad("eligible_without_evidence")
    return {"product_key": product_key, "sku_key": sku_key, "shop_host": shop_host, "woo_product_id": woo_product_id,
            "product_type": product_type, "verdict": verdict, "price_minor": price_minor, "currency": currency,
            "card_available": card_available, "checked_at": checked_at.astimezone(timezone.utc)}


async def upsert_proof(**fields: Any) -> None:
    """Write one proof (see `proof_row`). No DDL: a missing table is the database's error, which the job counts
    as a failed record. A database error propagates."""
    from db.database import database

    await database.execute(_UPSERT_SQL, proof_row(**fields))


def _reset_for_tests() -> None:
    global _DDL_READY, _FETCH_DDL_FAILED_AT
    _DDL_READY = False
    _FETCH_DDL_FAILED_AT = None
    reset_ddl_state(_DDL_LABEL)


__all__: List[str] = [
    "TABLE", "VERDICT_ELIGIBLE", "MAX_PROOFS_PER_PRODUCT", "ensure_table", "fetch_proofs", "proof_row",
    "table_present", "upsert_proof",
]

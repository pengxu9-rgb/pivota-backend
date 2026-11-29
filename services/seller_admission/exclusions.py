"""A person's exclusion of a seller (ADR-033 S4, Amendment 3 items 1, 2, 7 and 8): the dry run, the write, the lift.

Behind routes/admin_seller_exclusions.py, which is dark (SELLER_EXCLUSION_WRITE) and admin sign-in only.

THE DRY RUN says what an exclusion would touch, read-only (Amendment 3 item 2):

  active_seed_rows      external_product_seeds rows with status 'active' whose domain resolves to the key
  unsuppressed_offers   catalog_offers rows with no suppression_reason whose source_domain does
  catalog_products      catalog_products rows whose source_domain does
  issued_links_7d       surface_click_events rows (one per link issued, services.commerce_attribution_service
                        .issue_clicks) issued in the last ISSUED_LINK_WINDOW_DAYS days whose destination does
  open_checkouts        a2a_rail_purchases and reap_agentic_purchases rows not in a terminal state whose
                        merchant_domain does

and `over_backmark_cap`: seed rows, offers and catalog products together above BACKMARK_CAP_ROWS. A count whose
table cannot be read is None and is named in `unavailable`; it is never read as zero.

How a row's domain is read. A seed: its `domain` column, else the host of `canonical_url`, else of
`destination_url` (a destination can be a tracking link; the canonical URL is the store's page). An offer: its
own `source_domain`, else its product's. A link: `dest_domain`, else the host of `destination_url`. Each is
reduced with seller_registrable_domain, in Python, after a portable LIKE narrows the candidates, so the count
is the same on SQLite and Postgres and needs no database function. A row with no domain is not counted here:
which seller it belongs to is the exclusion mark's question (phase 1 P3), answered by merchant id.

Brand. For a brand key other than '*', a seed counts when the seller_brand_key of its seed_data brand
(`brand`, else `product.brand`) is the key; an offer or a product when that of its product's `brand` is. Links
and checkouts carry no brand, so for a single brand they are the counts for the whole domain: an upper bound.

THE WRITE stores one `excluded` record with the wildcard market (Amendment 3 item 1) and the reviewer taken
from the admin token. It refuses, each with its own code (EXCLUSION_REFUSALS). It marks no stored row: that is
P3's job, under BACKMARK_CAP_ROWS.

THE LIFT withdraws the record. Nothing is ever deleted (migration 303 refuses DELETE).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence

import db.database as _db_core
from db.database import database
from services.offer_seller_identity import is_known_retailer
from services.seller_admission.brand_key import WILDCARD_BRAND, seller_brand_key
from services.seller_admission.constants import BACKMARK_CAP_ROWS
from services.seller_admission.domain import is_international_domain, seller_registrable_domain

logger = logging.getLogger(__name__)

TABLE = "seller_admissions"
EXCLUDED = "excluded"
#: Amendment 3 item 1: every exclusion carries the wildcard market in phase 1.
EVERY_MARKET = "*"

#: A redirect link is valid for seven days (services.outbound_links_service.make_redirect_token's default TTL),
#: so a link issued longer ago than this no longer works whatever the record says.
ISSUED_LINK_WINDOW_DAYS = 7

#: Terminal states of both purchase ledgers, spelled in the two statements below as literals (the SQL prepare
#: gate follows plain module constants, not f-strings). tests/test_seller_admission_exclusions.py holds them equal
#: to db.a2a_rail_ledger.TERMINAL_STATES and db.reap_agentic_ledger.TERMINAL_STATES.
TERMINAL_PURCHASE_STATES = frozenset({"completed", "failed", "refused", "expired"})

COUNT_KEYS = (
    "active_seed_rows",
    "unsuppressed_offers",
    "catalog_products",
    "issued_links_7d",
    "open_checkouts",
)
#: The counts that are stored rows the exclusion mark (P3) would write, and so count against BACKMARK_CAP_ROWS.
MARKED_ROW_KEYS = ("active_seed_rows", "unsuppressed_offers", "catalog_products")

#: Every refusal code the write can answer, in the order it checks them.
EXCLUSION_REFUSALS = (
    "brand_request_waits_for_counsel",  # owner question 8; Amendment 3 item 2
    "international_domain",  # Amendment 3 item 8
    "unregistrable_domain",  # S1: no registrable domain, no key
    "empty_brand_key",  # S1: an empty brand key is never written
    "known_retailer_host",  # Amendment 3 item 2: known retailers, and the marketplaces among them
    "key_mismatch_database",  # Amendment 3 item 7 (Postgres only)
    "live_record_exists",  # migration 303: one live record per key
    "stale_confirm_counts",  # Amendment 3 item 2: the write shows what it touches, and is confirmed on that
)


class ExclusionRefused(Exception):
    """The write (or the dry run) refuses, with one code from EXCLUSION_REFUSALS."""

    def __init__(self, code: str, message: str, **detail: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail


class RecordNotFound(Exception):
    pass


class NotLiftable(Exception):
    """The record exists but is not a live exclusion."""


@dataclass(frozen=True)
class ExclusionKey:
    selling_domain: str
    brand_key: str  # a seller_brand_key, or WILDCARD_BRAND


def exclusion_key(domain: Any, brand: Any) -> ExclusionKey:
    """The record key for a domain and a brand ('*' for every brand), or ExclusionRefused."""
    selling_domain = seller_registrable_domain(domain)
    if selling_domain is None:
        raise ExclusionRefused("unregistrable_domain", "the domain has no registrable domain to key the record on")
    if isinstance(brand, str) and brand.strip() == WILDCARD_BRAND:
        return ExclusionKey(selling_domain, WILDCARD_BRAND)
    key = seller_brand_key(brand)
    if key is None:
        raise ExclusionRefused("empty_brand_key", "the brand has no brand key (S1: an empty key is never written)")
    return ExclusionKey(selling_domain, key)


# ── the counts ─────────────────────────────────────────────────────────────────────────────────────────────

# Only the two brand fields of seed_data are read: a whole seed_data per candidate row would be megabytes on a
# large store. The JSON path is each engine's own.
_SEED_CANDIDATES_SQL_POSTGRES = """
SELECT id, domain, canonical_url, destination_url,
       seed_data ->> 'brand' AS brand, seed_data -> 'product' ->> 'brand' AS product_brand
FROM external_product_seeds
WHERE status = 'active'
  AND (lower(coalesce(domain, '')) LIKE :like
       OR lower(coalesce(canonical_url, '')) LIKE :like
       OR lower(coalesce(destination_url, '')) LIKE :like)
"""
_SEED_CANDIDATES_SQL_SQLITE = """
SELECT id, domain, canonical_url, destination_url,
       json_extract(seed_data, '$.brand') AS brand, json_extract(seed_data, '$.product.brand') AS product_brand
FROM external_product_seeds
WHERE status = 'active'
  AND (lower(coalesce(domain, '')) LIKE :like
       OR lower(coalesce(canonical_url, '')) LIKE :like
       OR lower(coalesce(destination_url, '')) LIKE :like)
"""

_OFFER_CANDIDATES_SQL = """
SELECT co.offer_id, co.source_domain AS offer_domain, cp.source_domain AS product_domain, cp.brand
FROM catalog_offers co
LEFT JOIN catalog_products cp ON cp.product_key = co.product_key
WHERE co.suppression_reason IS NULL
  AND (lower(coalesce(co.source_domain, '')) LIKE :like
       OR lower(coalesce(cp.source_domain, '')) LIKE :like)
"""

_PRODUCT_CANDIDATES_SQL = """
SELECT product_key, source_domain, brand
FROM catalog_products
WHERE lower(coalesce(source_domain, '')) LIKE :like
"""

# The window is computed by the database's own clock, in its own dialect.
_LINK_CANDIDATES_SQL_POSTGRES = """
SELECT click_id, dest_domain, destination_url
FROM surface_click_events
WHERE COALESCE(issued_at, created_at) >= CURRENT_TIMESTAMP - (CAST(:days AS INTEGER) * INTERVAL '1 day')
  AND (lower(coalesce(dest_domain, '')) LIKE :like OR lower(coalesce(destination_url, '')) LIKE :like)
"""
_LINK_CANDIDATES_SQL_SQLITE = """
SELECT click_id, dest_domain, destination_url
FROM surface_click_events
WHERE COALESCE(issued_at, created_at) >= datetime('now', '-' || CAST(:days AS INTEGER) || ' days')
  AND (lower(coalesce(dest_domain, '')) LIKE :like OR lower(coalesce(destination_url, '')) LIKE :like)
"""

_A2A_OPEN_CANDIDATES_SQL = """
SELECT id, merchant_domain FROM a2a_rail_purchases
WHERE state NOT IN ('completed', 'failed', 'refused', 'expired')
  AND lower(coalesce(merchant_domain, '')) LIKE :like
"""
_REAP_OPEN_CANDIDATES_SQL = """
SELECT id, merchant_domain FROM reap_agentic_purchases
WHERE state NOT IN ('completed', 'failed', 'refused', 'expired')
  AND lower(coalesce(merchant_domain, '')) LIKE :like
"""


def _like(selling_domain: str) -> str:
    # A candidate filter only: every row it lets through is judged again in Python, so a '_' in the domain
    # (a LIKE wildcard) can only widen the candidates, never the count.
    return f"%{selling_domain.lower()}%"


def _first_present(*values: Any) -> Optional[str]:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value
    return None


def _brand_matches(key: ExclusionKey, brand: Any) -> bool:
    return key.brand_key == WILDCARD_BRAND or seller_brand_key(brand) == key.brand_key


def _domain_matches(key: ExclusionKey, domain: Any) -> bool:
    return domain is not None and seller_registrable_domain(domain) == key.selling_domain


# Every statement is passed to `database.*` as a module constant at the call site, and the dialect split is an
# `if IS_POSTGRES:` statement, so tests/test_repo_sql_prepare_postgres.py can follow and plan each one.


def _dicts(rows: Any) -> List[Mapping[str, Any]]:
    return [dict(row) for row in rows]


async def _count_seeds(key: ExclusionKey) -> int:
    values = {"like": _like(key.selling_domain)}
    if _db_core.IS_POSTGRES:
        rows = _dicts(await database.fetch_all(_SEED_CANDIDATES_SQL_POSTGRES, values))
    else:
        rows = _dicts(await database.fetch_all(_SEED_CANDIDATES_SQL_SQLITE, values))
    return sum(
        1
        for row in rows
        if _domain_matches(key, _first_present(row.get("domain"), row.get("canonical_url"), row.get("destination_url")))
        and _brand_matches(key, _first_present(row.get("brand"), row.get("product_brand")))
    )


async def _count_offers(key: ExclusionKey) -> int:
    rows = _dicts(await database.fetch_all(_OFFER_CANDIDATES_SQL, {"like": _like(key.selling_domain)}))
    return sum(
        1
        for row in rows
        if _domain_matches(key, _first_present(row.get("offer_domain"), row.get("product_domain")))
        and _brand_matches(key, row.get("brand"))
    )


async def _count_products(key: ExclusionKey) -> int:
    rows = _dicts(await database.fetch_all(_PRODUCT_CANDIDATES_SQL, {"like": _like(key.selling_domain)}))
    return sum(
        1 for row in rows if _domain_matches(key, row.get("source_domain")) and _brand_matches(key, row.get("brand"))
    )


async def _count_links(key: ExclusionKey) -> int:
    values = {"like": _like(key.selling_domain), "days": ISSUED_LINK_WINDOW_DAYS}
    if _db_core.IS_POSTGRES:
        rows = _dicts(await database.fetch_all(_LINK_CANDIDATES_SQL_POSTGRES, values))
    else:
        rows = _dicts(await database.fetch_all(_LINK_CANDIDATES_SQL_SQLITE, values))
    return sum(1 for row in rows if _domain_matches(key, _first_present(row.get("dest_domain"), row.get("destination_url"))))


async def _count_open_checkouts(key: ExclusionKey) -> int:
    values = {"like": _like(key.selling_domain)}
    rows = _dicts(await database.fetch_all(_A2A_OPEN_CANDIDATES_SQL, values))
    rows += _dicts(await database.fetch_all(_REAP_OPEN_CANDIDATES_SQL, values))
    return sum(1 for row in rows if _domain_matches(key, row.get("merchant_domain")))


_COUNTERS = {
    "active_seed_rows": _count_seeds,
    "unsuppressed_offers": _count_offers,
    "catalog_products": _count_products,
    "issued_links_7d": _count_links,
    "open_checkouts": _count_open_checkouts,
}


async def count_touched(key: ExclusionKey) -> Dict[str, Any]:
    """What an exclusion on `key` would touch. Read-only."""
    counts: Dict[str, Optional[int]] = {}
    unavailable: List[str] = []
    for name in COUNT_KEYS:
        try:
            counts[name] = await _COUNTERS[name](key)
        except Exception:  # noqa: BLE001 - a table this host does not have is reported, never read as zero
            logger.warning("seller exclusion dry run: %s could not be counted", name, exc_info=True)
            counts[name] = None
            unavailable.append(name)
    marked = sum(counts[name] or 0 for name in MARKED_ROW_KEYS)
    return {
        "counts": counts,
        "unavailable": unavailable,
        "rows_to_mark": marked,
        "backmark_cap_rows": BACKMARK_CAP_ROWS,
        "over_backmark_cap": marked > BACKMARK_CAP_ROWS,
    }


def _write_blockers(domain: Any, key: ExclusionKey) -> List[str]:
    """The refusals the write would answer that the dry run can already see (it never writes)."""
    blockers = []
    if is_international_domain(domain):
        blockers.append("international_domain")
    if _known_retailer(domain, key):
        blockers.append("known_retailer_host")
    return blockers


def _known_retailer(domain: Any, key: ExclusionKey) -> bool:
    # Both the host as given and its registrable domain: the list matches by suffix, so a listed subdomain is
    # caught on the host and a listed registrable domain on either.
    return is_known_retailer(str(domain or "")) or is_known_retailer(key.selling_domain)


async def _live_record_id(key: ExclusionKey) -> Optional[int]:
    row = await database.fetch_one(_LIVE_RECORD_SQL, {"d": key.selling_domain, "b": key.brand_key, "m": EVERY_MARKET})
    return int(row["id"]) if row else None


_LIVE_RECORD_SQL = """
SELECT id FROM seller_admissions
WHERE selling_domain = :d AND brand_key = :b AND market = :m AND withdrawn_at IS NULL
"""


async def dry_run(domain: Any, brand: Any) -> Dict[str, Any]:
    key = exclusion_key(domain, brand)
    touched = await count_touched(key)
    blockers = _write_blockers(domain, key)
    try:
        live = await _live_record_id(key)
    except Exception:  # noqa: BLE001 - before migration 303 is applied there is no record to find
        logger.warning("seller exclusion dry run: the admission table could not be read", exc_info=True)
        live = None
        blockers.append("admission_table_unreadable")
    if live is not None:
        blockers.append("live_record_exists")
    return {
        "key": {"selling_domain": key.selling_domain, "brand_key": key.brand_key, "market": EVERY_MARKET},
        **touched,
        "live_record_id": live,
        "write_would_refuse": blockers,
        "issued_link_window_days": ISSUED_LINK_WINDOW_DAYS,
    }


# ── the write ──────────────────────────────────────────────────────────────────────────────────────────────

_DB_KEYS_SQL = "SELECT seller_registrable_domain(:d) AS domain_key, seller_brand_key(:b) AS brand_key"

_INSERT_SQL_POSTGRES = """
INSERT INTO seller_admissions (
    selling_domain, brand_key, market, tier, evidence, reviewer, owner_go_ref, decided_at, created_at, updated_at
) VALUES (
    :d, :b, :m, 'excluded', CAST(:evidence AS JSONB), :reviewer, :go, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP,
    CURRENT_TIMESTAMP
)
RETURNING id
"""
_INSERT_SQL_SQLITE = """
INSERT INTO seller_admissions (
    selling_domain, brand_key, market, tier, evidence, reviewer, owner_go_ref, decided_at, created_at, updated_at
) VALUES (
    :d, :b, :m, 'excluded', :evidence, :reviewer, :go, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
)
RETURNING id
"""


async def _database_keys_agree(domain: Any, brand: Any, key: ExclusionKey) -> Optional[Dict[str, Any]]:
    """Postgres only: the database copies' keys for the same input. None when they agree."""
    row = await database.fetch_one(
        _DB_KEYS_SQL, {"d": str(domain), "b": None if key.brand_key == WILDCARD_BRAND else str(brand)}
    )
    db_domain = row["domain_key"] if row else None
    db_brand = row["brand_key"] if row else None
    mismatch = {}
    if db_domain != key.selling_domain:
        mismatch["selling_domain"] = {"code": key.selling_domain, "database": db_domain}
    if key.brand_key != WILDCARD_BRAND and db_brand != key.brand_key:
        mismatch["brand_key"] = {"code": key.brand_key, "database": db_brand}
    return mismatch or None


def _is_unique_violation(exc: Exception) -> bool:
    text = f"{type(exc).__name__} {exc}".lower()
    return "unique" in text or "ux_seller_admissions_live_key" in text


async def write_exclusion(
    *,
    domain: Any,
    brand: Any,
    evidence: Sequence[Mapping[str, Any]],
    owner_go_ref: str,
    confirm_counts: Mapping[str, Any],
    requested_by_brand: bool,
    reviewer: str,
) -> Dict[str, Any]:
    """Store one live `excluded` record for (domain, brand, every market), or raise ExclusionRefused."""
    if requested_by_brand:
        raise ExclusionRefused(
            "brand_request_waits_for_counsel",
            "an exclusion a brand requests waits for counsel (owner question 8, Amendment 3 item 2)",
        )
    if is_international_domain(domain):
        raise ExclusionRefused(
            "international_domain",
            "an exclusion for an international domain is refused in phase 1 (Amendment 3 item 8)",
        )
    key = exclusion_key(domain, brand)
    if _known_retailer(domain, key):
        raise ExclusionRefused(
            "known_retailer_host", "a known-retailer or marketplace host is not excluded this way (Amendment 3 item 2)"
        )
    if _db_core.IS_POSTGRES:
        mismatch = await _database_keys_agree(domain, brand, key)
        if mismatch:
            raise ExclusionRefused(
                "key_mismatch_database",
                "the code and the database spell this key differently (Amendment 3 item 7)",
                mismatch=mismatch,
            )
    live = await _live_record_id(key)
    if live is not None:
        raise ExclusionRefused("live_record_exists", "a live record already holds this key", record_id=live)
    touched = await count_touched(key)
    if dict(confirm_counts) != touched["counts"]:
        raise ExclusionRefused(
            "stale_confirm_counts",
            "confirm_counts is not what a fresh dry run counts; run the dry run again and confirm its counts",
            counts=touched["counts"],
        )
    values = {
        "d": key.selling_domain,
        "b": key.brand_key,
        "m": EVERY_MARKET,
        "evidence": json.dumps(list(evidence), sort_keys=True),
        "reviewer": reviewer,
        "go": owner_go_ref,
    }
    try:
        if _db_core.IS_POSTGRES:
            row = await database.fetch_one(_INSERT_SQL_POSTGRES, values)
        else:
            row = await database.fetch_one(_INSERT_SQL_SQLITE, values)
    except Exception as exc:  # noqa: BLE001 - only the live-key race is a refusal; anything else propagates
        if _is_unique_violation(exc):
            raise ExclusionRefused("live_record_exists", "a live record already holds this key") from exc
        raise
    return {
        "record_id": int(row["id"]),
        "key": {"selling_domain": key.selling_domain, "brand_key": key.brand_key, "market": EVERY_MARKET},
        "tier": EXCLUDED,
        "reviewer": reviewer,
        "owner_go_ref": owner_go_ref,
        **touched,
        "rows_marked": 0,  # phase 1 P3 marks the stored rows
    }


# ── the lift ───────────────────────────────────────────────────────────────────────────────────────────────

_LIFT_SQL = """
UPDATE seller_admissions
SET withdrawn_at = CURRENT_TIMESTAMP,
    withdrawn_by = :by,
    withdraw_reason = :reason,
    withdraw_owner_go_ref = :go,
    updated_at = CURRENT_TIMESTAMP
WHERE id = :id AND tier = 'excluded' AND withdrawn_at IS NULL
RETURNING id
"""

_RECORD_SQL = """
SELECT id, selling_domain, brand_key, market, tier, withdrawn_at FROM seller_admissions WHERE id = :id
"""


async def lift_exclusion(*, record_id: int, owner_go_ref: str, reason: str, actor: str) -> Dict[str, Any]:
    row = await database.fetch_one(_LIFT_SQL, {"id": record_id, "by": actor, "reason": reason, "go": owner_go_ref})
    if row is None:
        existing = await database.fetch_one(_RECORD_SQL, {"id": record_id})
        if existing is None:
            raise RecordNotFound(record_id)
        raise NotLiftable(record_id)
    record = dict(await database.fetch_one(_RECORD_SQL, {"id": record_id}))
    return {
        "record_id": int(record["id"]),
        "key": {
            "selling_domain": record["selling_domain"],
            "brand_key": record["brand_key"],
            "market": record["market"],
        },
        "withdrawn_by": actor,
        "withdraw_reason": reason,
        "withdraw_owner_go_ref": owner_go_ref,
    }

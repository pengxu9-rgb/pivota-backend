"""A person's exclusion of a seller (ADR-033 S4, Amendment 3 items 1, 2, 7 and 8): the dry run, the write, the lift.

Behind routes/admin_seller_exclusions.py, which is dark (SELLER_EXCLUSION_WRITE) and admin sign-in only.

REFUSALS COME FIRST. The dry run and the write check every refusal they can (EXCLUSION_REFUSALS, in that order)
before they count anything, so a bad domain never reaches a table scan. The write then refuses on what only a
count can tell: a count that cannot be read, and counts that are not the ones confirmed.

THE DRY RUN says what an exclusion would touch, read-only (Amendment 3 item 2), counted in SQL:

  active_seed_rows      external_product_seeds rows with status 'active'
  unsuppressed_offers   catalog_offers rows with no suppression_reason
  catalog_products      catalog_products rows
  issued_links_7d       surface_click_events rows (one per link issued, services.commerce_attribution_service
                        .issue_clicks) issued in the ISSUED_LINK_WINDOW_DAYS days up to `as_of`
  open_checkouts        a2a_rail_purchases and reap_agentic_purchases rows open at `as_of`: created by then,
                        and not in a terminal state or reaching one only after it

whose host is the key's selling domain or a subdomain of it. That is the same as "whose registrable domain is the
key", because a key is never itself a suffix (services/seller_admission/domain.py). The host is read from one
column per table: a seed's `domain`, an offer's own `source_domain` else its product's, a product's
`source_domain`, a link's `dest_domain`, a purchase's `merchant_domain`. A row whose column is empty is not
counted: which seller it belongs to is the exclusion mark's question (phase 1 P3), answered by merchant id. A
column holding a host with a port or a trailing dot is not matched either.

Brand. For a brand key other than '*', the seed, offer and product counts are grouped by the row's brand in SQL
(a seed's seed_data `brand`, else `product.brand`; an offer's product's `brand`), and a group counts when its
seller_brand_key is the key. Links and checkouts carry no brand, so for one brand they are the whole domain's:
an upper bound.

`rows_to_mark` (seeds, offers and products together) and `over_backmark_cap` (against BACKMARK_CAP_ROWS) are None
when any of those three counts is None; a count that cannot be read is never read as zero.

`as_of` anchors the two counts that move on their own (links, checkouts). The dry run returns it; the write
echoes it and is refused when it is older than AS_OF_MAX_AGE or in the future, so a seller with live traffic can
still be confirmed on one set of numbers.

THE WRITE stores one `excluded` record with the wildcard market (Amendment 3 item 1) and the reviewer taken
from the admin token. It marks no stored row: that is P3's job, under BACKMARK_CAP_ROWS. A row the database
itself refuses (a CHECK, a NOT NULL) is the named refusal `record_refused_by_database`, never a retry.

THE LIFT withdraws the record. Nothing is ever deleted (migration 303 refuses DELETE).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence

import db.database as _db_core
from db.database import database
from services.offer_seller_identity import is_known_retailer
from services.seller_admission.brand_key import WILDCARD_BRAND, is_version_dependent, seller_brand_key
from services.seller_admission.constants import BACKMARK_CAP_ROWS
from services.seller_admission.domain import (
    is_international_domain,
    is_seller_suffix,
    is_valid_seller_host,
    seller_registrable_domain,
)

logger = logging.getLogger(__name__)

TABLE = "seller_admissions"
EXCLUDED = "excluded"
#: Amendment 3 item 1: every exclusion carries the wildcard market in phase 1.
EVERY_MARKET = "*"

#: A redirect link is valid for seven days (services.outbound_links_service.make_redirect_token's default TTL),
#: so a link issued longer ago than this no longer works whatever the record says.
ISSUED_LINK_WINDOW_DAYS = 7

#: How old the dry run's `as_of` may be when the write echoes it, and how far ahead of this host's clock.
AS_OF_MAX_AGE = timedelta(minutes=15)
AS_OF_MAX_SKEW = timedelta(seconds=5)

#: Terminal states of both purchase ledgers, spelled in the statements below as literals (the SQL prepare gate
#: follows plain module constants, not f-strings). tests/test_seller_admission_exclusions.py holds them equal to
#: db.a2a_rail_ledger.TERMINAL_STATES and db.reap_agentic_ledger.TERMINAL_STATES.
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

#: Every refusal, in the order it is checked. Those before "counts_unavailable" are checked before anything is counted.
EXCLUSION_REFUSALS = (
    "brand_request_waits_for_counsel",  # owner question 8; Amendment 3 item 2
    "international_domain",  # Amendment 3 item 8
    "invalid_host",  # not a well-formed public host name (and so no wildcard can reach a LIKE)
    "shared_platform_host",  # a public suffix or a shared hosting platform given alone: no seller
    "unregistrable_domain",  # S1: no registrable domain, no key
    "version_dependent_brand",  # the code copies give no key: the copies' Unicode versions can read it differently
    "empty_brand_key",  # S1: an empty brand key is never written
    "brand_normalises_to_wildcard",  # only a literal '*' means every brand
    "known_retailer_host",  # Amendment 3 item 2: known retailers, and the marketplaces among them
    "key_mismatch_database",  # Amendment 3 item 7 (Postgres only)
    "live_record_exists",  # migration 303: one live record per key
    "stale_as_of",  # the write: the dry run it confirms is too old, or in the future
    "counts_unavailable",  # the write: a count could not be read, so nothing can be confirmed
    "stale_confirm_counts",  # the write: Amendment 3 item 2, confirmed on what a fresh count gives
    "record_refused_by_database",  # a CHECK or other integrity rule refused the row
)
#: Refusals that say the request was well formed but the state did not allow it (HTTP 409); the rest are 422.
STATE_REFUSALS = frozenset({"live_record_exists", "stale_as_of", "counts_unavailable", "stale_confirm_counts"})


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
    """The record key for a domain and a brand (a literal '*' for every brand), or ExclusionRefused."""
    if is_international_domain(domain):
        raise ExclusionRefused(
            "international_domain",
            "an exclusion for an international domain is refused in phase 1 (Amendment 3 item 8)",
        )
    if not is_valid_seller_host(domain):
        raise ExclusionRefused(
            "invalid_host",
            "the domain is not a well-formed host name (labels of a-z, 0-9 and '-', an alphabetic top-level domain)",
        )
    if is_seller_suffix(domain):
        raise ExclusionRefused(
            "shared_platform_host",
            "the host is a public suffix or a shared hosting platform; exclude one tenant's own host instead",
        )
    selling_domain = seller_registrable_domain(domain)
    if selling_domain is None:
        raise ExclusionRefused("unregistrable_domain", "the domain has no registrable domain to key the record on")
    if brand == WILDCARD_BRAND:
        return ExclusionKey(selling_domain, WILDCARD_BRAND)
    if is_version_dependent(brand):
        raise ExclusionRefused(
            "version_dependent_brand",
            "the brand holds a character newer than Unicode 14.0 (or U+0295 or U+1171E), whose key the code copies and the "
            "database can read differently; it has no key in this version",
        )
    key = seller_brand_key(brand)
    if key is None:
        raise ExclusionRefused("empty_brand_key", "the brand has no brand key (S1: an empty key is never written)")
    if key == WILDCARD_BRAND:
        raise ExclusionRefused(
            "brand_normalises_to_wildcard",
            "this brand's key is '*', which means every brand; send a literal '*' to exclude every brand",
        )
    return ExclusionKey(selling_domain, key)


def _known_retailer(domain: Any, key: ExclusionKey) -> bool:
    # Both the host as given and its registrable domain: the list matches by suffix, so a listed subdomain is
    # caught on the host and a listed registrable domain on either.
    return is_known_retailer(str(domain or "")) or is_known_retailer(key.selling_domain)


_LIVE_RECORD_SQL = """
SELECT id FROM seller_admissions
WHERE selling_domain = :d AND brand_key = :b AND market = :m AND withdrawn_at IS NULL
"""

_DB_KEYS_SQL = "SELECT seller_registrable_domain(:d) AS domain_key, seller_brand_key(:b) AS brand_key"


async def _live_record_id(key: ExclusionKey) -> Optional[int]:
    row = await database.fetch_one(_LIVE_RECORD_SQL, {"d": key.selling_domain, "b": key.brand_key, "m": EVERY_MARKET})
    return int(row["id"]) if row else None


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


async def check_refusals(domain: Any, brand: Any, *, requested_by_brand: bool = False) -> ExclusionKey:
    """Every refusal that needs no count, in EXCLUSION_REFUSALS order. Returns the key, or raises."""
    if requested_by_brand:
        raise ExclusionRefused(
            "brand_request_waits_for_counsel",
            "an exclusion a brand requests waits for counsel (owner question 8, Amendment 3 item 2)",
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
    return key


# ── the counts ─────────────────────────────────────────────────────────────────────────────────────────────
# Each statement is passed to `database.*` as a module constant at its call site, and the dialect split is an
# `if IS_POSTGRES:` statement, so tests/test_repo_sql_prepare_postgres.py follows and plans every one. Every LIKE
# pattern is escaped (_like_suffix) and says ESCAPE '\' explicitly.

_SEED_COUNTS_SQL_POSTGRES = """
SELECT coalesce(nullif(seed_data ->> 'brand', ''), seed_data -> 'product' ->> 'brand') AS brand, COUNT(*) AS n
FROM external_product_seeds
WHERE status = 'active'
  AND (lower(trim(domain)) = :d OR lower(trim(domain)) LIKE :sub ESCAPE '\\')
GROUP BY 1
"""
_SEED_COUNTS_SQL_SQLITE = """
SELECT coalesce(nullif(json_extract(seed_data, '$.brand'), ''), json_extract(seed_data, '$.product.brand')) AS brand,
       COUNT(*) AS n
FROM external_product_seeds
WHERE status = 'active'
  AND (lower(trim(domain)) = :d OR lower(trim(domain)) LIKE :sub ESCAPE '\\')
GROUP BY 1
"""

_OFFER_COUNTS_SQL = """
SELECT cp.brand AS brand, COUNT(*) AS n
FROM catalog_offers co
LEFT JOIN catalog_products cp ON cp.product_key = co.product_key
WHERE co.suppression_reason IS NULL
  AND (lower(trim(coalesce(nullif(trim(co.source_domain), ''), cp.source_domain))) = :d
       OR lower(trim(coalesce(nullif(trim(co.source_domain), ''), cp.source_domain))) LIKE :sub ESCAPE '\\')
GROUP BY cp.brand
"""

_PRODUCT_COUNTS_SQL = """
SELECT brand, COUNT(*) AS n
FROM catalog_products
WHERE lower(trim(source_domain)) = :d OR lower(trim(source_domain)) LIKE :sub ESCAPE '\\'
GROUP BY brand
"""

_LINK_COUNT_SQL = """
SELECT COUNT(*) AS n
FROM surface_click_events
WHERE (lower(trim(dest_domain)) = :d OR lower(trim(dest_domain)) LIKE :sub ESCAPE '\\')
  AND COALESCE(issued_at, created_at) > :since
  AND COALESCE(issued_at, created_at) <= :as_of
"""

_A2A_OPEN_COUNT_SQL = """
SELECT COUNT(*) AS n FROM a2a_rail_purchases
WHERE (lower(trim(merchant_domain)) = :d OR lower(trim(merchant_domain)) LIKE :sub ESCAPE '\\')
  AND created_at <= :as_of
  AND (state NOT IN ('completed', 'failed', 'refused', 'expired') OR terminal_at > :as_of)
"""
_REAP_OPEN_COUNT_SQL = """
SELECT COUNT(*) AS n FROM reap_agentic_purchases
WHERE (lower(trim(merchant_domain)) = :d OR lower(trim(merchant_domain)) LIKE :sub ESCAPE '\\')
  AND created_at <= :as_of
  AND (state NOT IN ('completed', 'failed', 'refused', 'expired') OR terminal_at > :as_of)
"""


def like_escape(text: str) -> str:
    """`text` as a LIKE literal under ESCAPE '\\': the escape character itself, '%' and '_' are escaped."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _host_values(key: ExclusionKey) -> Dict[str, str]:
    return {"d": key.selling_domain, "sub": "%." + like_escape(key.selling_domain)}


def _db_time(moment: datetime) -> Any:
    """A UTC instant as each engine compares it: Postgres takes the datetime; SQLite stores naive UTC text."""
    if _db_core.IS_POSTGRES:
        return moment
    return moment.astimezone(timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S.%f")


def _sum_groups(key: ExclusionKey, rows: Sequence[Any]) -> int:
    total = 0
    for row in rows:
        row = dict(row)
        if key.brand_key == WILDCARD_BRAND or seller_brand_key(row.get("brand")) == key.brand_key:
            total += int(row["n"])
    return total


async def _count_seeds(key: ExclusionKey, as_of: datetime) -> int:
    if _db_core.IS_POSTGRES:
        rows = await database.fetch_all(_SEED_COUNTS_SQL_POSTGRES, _host_values(key))
    else:
        rows = await database.fetch_all(_SEED_COUNTS_SQL_SQLITE, _host_values(key))
    return _sum_groups(key, rows)


async def _count_offers(key: ExclusionKey, as_of: datetime) -> int:
    return _sum_groups(key, await database.fetch_all(_OFFER_COUNTS_SQL, _host_values(key)))


async def _count_products(key: ExclusionKey, as_of: datetime) -> int:
    return _sum_groups(key, await database.fetch_all(_PRODUCT_COUNTS_SQL, _host_values(key)))


async def _count_links(key: ExclusionKey, as_of: datetime) -> int:
    values = {
        **_host_values(key),
        "since": _db_time(as_of - timedelta(days=ISSUED_LINK_WINDOW_DAYS)),
        "as_of": _db_time(as_of),
    }
    return int(await database.fetch_val(_LINK_COUNT_SQL, values))


async def _count_open_checkouts(key: ExclusionKey, as_of: datetime) -> int:
    values = {**_host_values(key), "as_of": _db_time(as_of)}
    a2a = int(await database.fetch_val(_A2A_OPEN_COUNT_SQL, values))
    reap = int(await database.fetch_val(_REAP_OPEN_COUNT_SQL, values))
    return a2a + reap


_COUNTERS = {
    "active_seed_rows": _count_seeds,
    "unsuppressed_offers": _count_offers,
    "catalog_products": _count_products,
    "issued_links_7d": _count_links,
    "open_checkouts": _count_open_checkouts,
}


async def count_touched(key: ExclusionKey, as_of: datetime) -> Dict[str, Any]:
    """What an exclusion on `key` would touch, as of `as_of`. Read-only."""
    counts: Dict[str, Optional[int]] = {}
    unavailable: List[str] = []
    for name in COUNT_KEYS:
        try:
            counts[name] = await _COUNTERS[name](key, as_of)
        except Exception:  # noqa: BLE001 - a table this host cannot read is reported, never read as zero
            logger.warning("seller exclusion dry run: %s could not be counted", name, exc_info=True)
            counts[name] = None
            unavailable.append(name)
    marked = [counts[name] for name in MARKED_ROW_KEYS]
    rows_to_mark = None if any(value is None for value in marked) else sum(marked)
    return {
        "counts": counts,
        "unavailable": unavailable,
        "rows_to_mark": rows_to_mark,
        "backmark_cap_rows": BACKMARK_CAP_ROWS,
        "over_backmark_cap": None if rows_to_mark is None else rows_to_mark > BACKMARK_CAP_ROWS,
    }


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


async def dry_run(domain: Any, brand: Any, *, requested_by_brand: bool = False) -> Dict[str, Any]:
    key = await check_refusals(domain, brand, requested_by_brand=requested_by_brand)
    as_of = _now()
    touched = await count_touched(key, as_of)
    return {
        "key": {"selling_domain": key.selling_domain, "brand_key": key.brand_key, "market": EVERY_MARKET},
        "as_of": _iso(as_of),
        **touched,
        "issued_link_window_days": ISSUED_LINK_WINDOW_DAYS,
    }


# ── the write ──────────────────────────────────────────────────────────────────────────────────────────────

# `origin` is named: migration 304 drops its default, so a row that names no origin is refused. A person writes this
# one (the reviewer is the admin token's person).
_INSERT_SQL_POSTGRES = """
INSERT INTO seller_admissions (
    selling_domain, brand_key, market, tier, origin, evidence, reviewer, owner_go_ref, decided_at, created_at,
    updated_at
) VALUES (
    :d, :b, :m, 'excluded', 'person', CAST(:evidence AS JSONB), :reviewer, :go, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP,
    CURRENT_TIMESTAMP
)
RETURNING id
"""
_INSERT_SQL_SQLITE = """
INSERT INTO seller_admissions (
    selling_domain, brand_key, market, tier, origin, evidence, reviewer, owner_go_ref, decided_at, created_at,
    updated_at
) VALUES (
    :d, :b, :m, 'excluded', 'person', :evidence, :reviewer, :go, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP,
    CURRENT_TIMESTAMP
)
RETURNING id
"""


def _is_unique_violation(exc: Exception) -> bool:
    text = f"{type(exc).__name__} {exc}".lower()
    return "uniqueviolation" in text or "unique constraint" in text or "ux_seller_admissions_live_key" in text


def _is_integrity_violation(exc: Exception) -> bool:
    """A rule of the table refused the row: CHECK, NOT NULL, or any other integrity error (both engines)."""
    text = f"{type(exc).__name__} {exc}".lower()
    return any(marker in text for marker in (
        "checkviolation", "check constraint", "notnullviolation", "not null constraint", "integrityerror",
        "integrityconstraintviolation",
    ))


def _database_refusal(exc: Exception) -> ExclusionRefused:
    return ExclusionRefused(
        "record_refused_by_database",
        "the database refused the record under one of its rules; this does not succeed on retry",
        rule=str(exc).splitlines()[0][:300] if str(exc) else type(exc).__name__,
    )


def _as_utc(moment: datetime) -> datetime:
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def _check_as_of(as_of: datetime, now: datetime) -> datetime:
    as_of = _as_utc(as_of)
    if as_of > now + AS_OF_MAX_SKEW or now - as_of > AS_OF_MAX_AGE:
        raise ExclusionRefused(
            "stale_as_of",
            f"as_of must be a dry run's own, from the last {int(AS_OF_MAX_AGE.total_seconds() // 60)} minutes",
            as_of=_iso(as_of),
            now=_iso(now),
        )
    return as_of


def _confirmed(confirm_counts: Any, counts: Mapping[str, int]) -> bool:
    """True only when confirm_counts names exactly the counted keys, each with the same integer."""
    if not isinstance(confirm_counts, Mapping) or set(confirm_counts) != set(COUNT_KEYS):
        return False
    for name in COUNT_KEYS:
        value = confirm_counts[name]
        if isinstance(value, bool) or not isinstance(value, int) or value != counts[name]:
            return False
    return True


async def write_exclusion(
    *,
    domain: Any,
    brand: Any,
    evidence: Sequence[Mapping[str, Any]],
    owner_go_ref: str,
    confirm_counts: Any,
    as_of: datetime,
    requested_by_brand: bool,
    reviewer: str,
) -> Dict[str, Any]:
    """Store one live `excluded` record for (domain, brand, every market), or raise ExclusionRefused."""
    key = await check_refusals(domain, brand, requested_by_brand=requested_by_brand)
    as_of = _check_as_of(as_of, _now())
    touched = await count_touched(key, as_of)
    if touched["unavailable"]:
        raise ExclusionRefused(
            "counts_unavailable",
            "a count could not be read, so what the exclusion touches cannot be confirmed",
            unavailable=touched["unavailable"],
        )
    if not _confirmed(confirm_counts, touched["counts"]):
        raise ExclusionRefused(
            "stale_confirm_counts",
            "confirm_counts is not what a fresh count gives at as_of; run the dry run again and confirm its counts",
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
    except Exception as exc:  # noqa: BLE001 - the table's own refusals are named; anything else propagates
        if _is_unique_violation(exc):
            raise ExclusionRefused("live_record_exists", "a live record already holds this key") from exc
        if _is_integrity_violation(exc):
            raise _database_refusal(exc) from exc
        raise
    return {
        "record_id": int(row["id"]),
        "key": {"selling_domain": key.selling_domain, "brand_key": key.brand_key, "market": EVERY_MARKET},
        "tier": EXCLUDED,
        "reviewer": reviewer,
        "owner_go_ref": owner_go_ref,
        "as_of": _iso(as_of),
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
    try:
        row = await database.fetch_one(_LIFT_SQL, {"id": record_id, "by": actor, "reason": reason, "go": owner_go_ref})
    except Exception as exc:  # noqa: BLE001 - the table's own refusals are named; anything else propagates
        if _is_integrity_violation(exc):
            raise _database_refusal(exc) from exc
        raise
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

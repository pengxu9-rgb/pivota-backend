"""A person's exclusion of a seller, honoured where the backend shows or uses a seller (ADR-033 S6 "Exclusion, at
emit" and "Exclusion, at use"; S12 `SELLER_EXCLUSION`; Amendment 3 items 1, 5 and 6; phase 1 P4).

THE SWITCH. `SELLER_EXCLUSION` (env, read at request time; on: "on", "true", "1", "yes"; anything else is off).
Off, nothing here reads the database and every SQL fragment below is the EMPTY string, so every statement that
carries one is byte for byte the statement it was before P4 (migration 307, which adds the mark column, is not
applied in production yet, and a statement naming the column would fail there). ON REQUIRES 307 APPLIED: the
fragments name `excluded_by_admission_id`.

WHAT "EXCLUDED" MEANS HERE. Exclusion only: a live `excluded` record of seller_admissions (P1, migration 303). Held
and withdrawn admissions, and the served tiers, are another session's migration 304 and `seller_may_show`. When 304
lands, `is_seller_excluded` becomes a thin wrapper over `seller_may_show` in its own small PR, with a parity test
then; nothing here builds it.

THREE WAYS A SELLER IS FOUND, one per kind of point:

  stored rows         the mark (`<alias>.excluded_by_admission_id IS NULL`, P3's column, set by migration 307's
                      trigger and back-mark): `seed_exclusion_clause`, `offer_exclusion_clause`,
                      `product_exclusion_clause`, and `mark_is_null` for SQLAlchemy Core statements. Placed before
                      every LIMIT, window and cut of the statement it joins.
  a seller in hand    `is_seller_excluded(domain, merchant_id, brand, market)` and its batch form `excluded_flags`:
                      on Postgres ONE call of migration 303's `seller_exclusion_for_row` per batch (unnest), on SQLite
                      the code copy (services/seller_admission/row_keys.exclusion_for_row) over the live records,
                      which tests/test_seller_admission_m4_postgres.py holds equal to the function. The domain is
                      keyed first as a stored row's is (row_keys.row_domain_key: the registrable domain, and never an
                      affiliate network's tracking host), so a candidate and its stored row get the same answer.
  a connected merchant (products_cache, which has no mark column): `connected_filter`, from the SNAPSHOT: the
                      covered merchant ids of the live records, plus every merchant whose store domain
                      (merchant_stores.domain, merchant_onboarding.store_url / mcp_shop_domain) keys, by
                      seller_registrable_domain, to an excluded domain. A brand-scoped record also compares the
                      product's brand (product_data brand, else vendor) by seller_brand_key.

THE SNAPSHOT. The live records and that merchant map, held in process and refreshed at most every
SNAPSHOT_REFRESH_SECONDS (60 s): an exclusion reaches a connected merchant's cards within a minute. While the
snapshot is fresh and holds no record, a display check reads nothing more (the common case: no exclusion exists).
It is also the last-known-good copy a check falls back to when a live read fails, for SNAPSHOT_FALLBACK_SECONDS
(15 minutes).

FAILURE POLICY (decision D5; Amendment 3 item 6; the controller's 2026-11-29 rules for checkout):

  display points and link redemption   a live read that fails or takes longer than LIVE_READ_TIMEOUT_SECONDS
                                       decides from a snapshot younger than 15 minutes (counted
                                       `snapshot_fallback`); with none, it serves as today and counts the miss
                                       (`display_unreadable`, `redirect_unreadable`). Fail OPEN.
  checkout creation                    the live read has the same bound (300 ms). On a failure or a timeout, a
                                       snapshot younger than 15 minutes decides: it refuses only a seller it holds,
                                       and the fallback is counted (`checkout_snapshot_fallback`). Only with NO usable
                                       snapshot (a cold start with the database unreachable) is the request refused
                                       as unavailable, and only that request (`checkout_unavailable`). Fail CLOSED.

WHAT A BUYER OR AN AGENT SEES. The two refusal texts (REFUSAL_MESSAGES):

  seller_excluded            "This seller is not available through Pivota."
  seller_check_unavailable   "We could not confirm that this seller is available. Try again in a moment."

and, per point, the status and the body the route sends (the app's middleware/error_handler then wraps every JSON
error >= 400 in its {"status": "error", "error": {"code", "message", "details"}, "detail"} envelope, keeping the
status; `error.code` is CONFLICT for 409 and EXTERNAL_SERVICE_ERROR for 503):

  GET /r, an excluded seller's link              410 {"detail": "SELLER_EXCLUDED"}; no redirect
  GET /r, the check unreadable / no seller       302 to the destination, as today (counted)
  Reap and A2A purchase, prepare, resume,        409 {"error": "seller_excluded"}, or 503
    cart link (agent_commerce_reap)                {"error": "seller_check_unavailable"}: that envelope carries the
                                                   code only (docs/reap_agentic_routes.md)
  storefront hand-off record and cart referral   409 / 503 {"error": <code>, "message": <text>}
  /agent/v1/orders/create, /checkout/acp-session,  409 / 503 HTTPException detail {"error": <code>, "message": <text>}
    /agent/v2/orders, /payments/checkout-sessions,
    /agent/v1/commerce /checkouts
  checkout, the check unreadable, a snapshot     as if the check had been read: 409 for a seller the snapshot
    younger than 15 minutes                      holds; any other seller checks out
  a display point, excluded                      the seller is absent (no card, no offer, no link); a by-id
                                                 product read answers its own not-found (404)
  a display point, the check unreadable          served as today (counted)

COUNTERS. `COUNTS` (a collections.Counter, per process) and one log line per event, `seller_exclusion.<name>`:
hidden (rows or candidates a check removed), snapshot_refresh_failed, snapshot_fallback, display_unreadable,
redirect_refused, redirect_unreadable, redirect_unresolved, checkout_refused, checkout_snapshot_fallback,
checkout_unavailable.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple

import db.database as _db_core
from services.seller_admission import row_keys
from services.seller_admission.brand_key import WILDCARD_BRAND, seller_brand_key
from services.seller_admission.domain import seller_registrable_domain

logger = logging.getLogger(__name__)

FLAG_ENV = "SELLER_EXCLUSION"
_ON = frozenset({"on", "true", "1", "yes"})

#: The mark column migration 307 adds to the three stored-row tables.
MARK_COLUMN = "excluded_by_admission_id"

SNAPSHOT_REFRESH_SECONDS = 60.0
SNAPSHOT_FALLBACK_SECONDS = 15 * 60.0
#: A failed snapshot refresh is not retried for this long, so a database outage costs one bounded read per window,
#: not one per request.
SNAPSHOT_RETRY_SECONDS = 5.0
#: The bound on every live read (display, redirect and checkout alike).
LIVE_READ_TIMEOUT_SECONDS = 0.3
#: How long one live answer for one key is reused (display points only; checkout always reads).
VERDICT_CACHE_SECONDS = 10.0
_VERDICT_CACHE_MAX = 4096

SELLER_EXCLUDED = "seller_excluded"
SELLER_CHECK_UNAVAILABLE = "seller_check_unavailable"
REFUSAL_STATUS = {SELLER_EXCLUDED: 409, SELLER_CHECK_UNAVAILABLE: 503}
REFUSAL_MESSAGES = {
    SELLER_EXCLUDED: "This seller is not available through Pivota.",
    SELLER_CHECK_UNAVAILABLE: "We could not confirm that this seller is available. Try again in a moment.",
}
#: The /r answer for an excluded seller's link (the route's own convention: an upper-case detail code).
REDIRECT_REFUSAL_STATUS = 410
REDIRECT_REFUSAL_DETAIL = "SELLER_EXCLUDED"

COUNTS: "Counter[str]" = Counter()


def seller_exclusion_enabled() -> bool:
    """SELLER_EXCLUSION, read now (never cached: a flip takes effect on the next request)."""
    return (os.getenv(FLAG_ENV) or "").strip().lower() in _ON


def _count(name: str, n: int = 1, **fields: Any) -> None:
    COUNTS[name] += n
    level = logging.INFO if name == "hidden" else logging.WARNING
    logger.log(level, "seller_exclusion.%s n=%s %s", name, n,
               " ".join(f"{k}={v}" for k, v in sorted(fields.items()) if v is not None))


# ── the stored-row mark: SQL fragments ──────────────────────────────────────────────────────────────────────────


def mark_clause(alias: str, *, prefix: str = " ") -> str:
    """`<prefix>AND <alias>.excluded_by_admission_id IS NULL` with the switch on; the EMPTY string off, so a
    statement that carries it is byte for byte what it was before."""
    if not seller_exclusion_enabled():
        return ""
    return f"{prefix}AND {alias}.{MARK_COLUMN} IS NULL"


def seed_exclusion_clause() -> str:
    """The seed serving lanes' fragment, beside services.external_seed_search.build_seed_quarantine_anti_join
    (whose expressions name the table un-aliased). SERVING ONLY: never in the quarantine fragment itself, whose
    non-serving users (the relgraph freshness refresh, the referral-readiness refresh queue, the orders API, the
    census scripts) must keep seeing every seed."""
    return mark_clause("external_product_seeds", prefix="\n                  ")


def offer_exclusion_clause(alias: str = "o", *, prefix: str = "\n          ") -> str:
    return mark_clause(alias, prefix=prefix)


def product_exclusion_clause(alias: str = "cp", *, prefix: str = "\n        ") -> str:
    return mark_clause(alias, prefix=prefix)


def mark_is_null(table: Any):
    """The mark as a SQLAlchemy Core conjunct for `table` (a Table or an alias): `<name>.excluded_by_admission_id IS
    NULL`. The backend's Table objects do not carry the column (migration 307 owns it: schema-guard-exempt), so it is
    a literal column. Callers add it only with the switch on."""
    from sqlalchemy import literal_column

    return literal_column(f"{table.name}.{MARK_COLUMN}").is_(None)


# ── a seller in hand ────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SellerRef:
    """What a point knows of a seller. `domain` may be a host, a URL or a registrable domain; it is keyed as a stored
    row's domain is (row_keys.row_domain_key), so an affiliate tracking host is no domain. `brand` None matches only
    a wildcard-brand record; `market` None matches only a wildcard-market one (every phase-1 record is: Amendment 3
    item 1)."""

    domain: Optional[str] = None
    merchant_id: Optional[str] = None
    brand: Optional[str] = None
    market: Optional[str] = None

    def domain_key(self) -> Optional[str]:
        return row_keys.row_domain_key((self.domain,)) if self.domain else None

    def key(self) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
        mid = (str(self.merchant_id).strip() or None) if self.merchant_id is not None else None
        return (self.domain_key(), mid, self.brand if isinstance(self.brand, str) else None,
                self.market if isinstance(self.market, str) else None)


def seed_brand(seed_data: Any) -> Optional[str]:
    """A seed's brand as migration 307 reads it (row_keys.SEED_BRAND_PATHS), for a token's `seller_brand`."""
    return row_keys.seed_row_brand(seed_data)


def seed_row_ref(row: Mapping[str, Any]) -> SellerRef:
    """A seed row's (or a seed-shaped candidate's) seller, read as migration 307's seed row function reads it."""
    seed_data = row.get("seed_data")
    seller_ref = row.get("seller_ref")
    return SellerRef(
        domain=(row_keys.seed_row_domain_key(row.get("domain"), row.get("canonical_url"), row.get("destination_url"))
                or row_keys.row_domain_key((row.get("url"),))),
        merchant_id=(seller_ref.strip() or None) if isinstance(seller_ref, str) else None,
        brand=row_keys.seed_row_brand(seed_data),
        market=row_keys.seed_row_market(row.get("price_currency"), seed_data),
    )


@dataclass(frozen=True)
class ExclusionSnapshot:
    records: Tuple[Mapping[str, Any], ...]
    #: merchant id -> ((record id, brand key, market), ...): the records that cover that connected merchant, by a
    #: covered merchant id or by its store domain.
    merchant_records: Mapping[str, Tuple[Tuple[int, str, str], ...]]
    loaded_at: float

    def age(self, now: Optional[float] = None) -> float:
        return (time.monotonic() if now is None else now) - self.loaded_at

    @property
    def empty(self) -> bool:
        return not self.records


_LIVE_RECORDS_SQL = (
    "SELECT id, selling_domain, brand_key, market, covered_merchant_ids FROM seller_admissions "
    "WHERE tier = 'excluded' AND withdrawn_at IS NULL ORDER BY id"
)
_MERCHANT_STORE_DOMAINS_SQL = (
    "SELECT merchant_id, domain FROM merchant_stores WHERE merchant_id IS NOT NULL AND domain IS NOT NULL"
)
_MERCHANT_ONBOARDING_DOMAINS_SQL = (
    "SELECT merchant_id, store_url, mcp_shop_domain FROM merchant_onboarding WHERE merchant_id IS NOT NULL"
)
_ONE_MERCHANT_STORE_DOMAINS_SQL = (
    "SELECT domain FROM merchant_stores WHERE merchant_id = :mid AND domain IS NOT NULL"
)
_ONE_MERCHANT_ONBOARDING_DOMAINS_SQL = (
    "SELECT store_url, mcp_shop_domain FROM merchant_onboarding WHERE merchant_id = :mid"
)


def _db(db: Any) -> Any:
    return db if db is not None else _db_core.database


def _record_view(row: Any) -> Dict[str, Any]:
    r = dict(row)
    return {
        "id": int(r["id"]),
        "selling_domain": r["selling_domain"],
        "brand_key": r["brand_key"],
        "market": r["market"],
        "covered_merchant_ids": row_keys._merchant_ids(r.get("covered_merchant_ids")),
        "tier": "excluded",
        "withdrawn_at": None,
    }


def _merchant_map(records: Sequence[Mapping[str, Any]],
                  merchant_domains: Iterable[Tuple[str, Any]]) -> Dict[str, Tuple[Tuple[int, str, str], ...]]:
    by_domain: Dict[str, List[Mapping[str, Any]]] = {}
    out: Dict[str, List[Tuple[int, str, str]]] = {}
    for record in records:
        by_domain.setdefault(record["selling_domain"], []).append(record)
        for mid in record["covered_merchant_ids"]:
            out.setdefault(str(mid), []).append((record["id"], record["brand_key"], record["market"]))
    for mid, value in merchant_domains:
        if not mid or not isinstance(value, str):
            continue
        key = seller_registrable_domain(value)
        for record in by_domain.get(key or "", ()):
            entry = (record["id"], record["brand_key"], record["market"])
            if entry not in out.setdefault(str(mid), []):
                out[str(mid)].append(entry)
    return {mid: tuple(entries) for mid, entries in out.items()}


async def _merchant_domain_rows(db: Any) -> List[Tuple[str, Any]]:
    pairs: List[Tuple[str, Any]] = []
    for row in await db.fetch_all(_MERCHANT_STORE_DOMAINS_SQL):
        r = dict(row)
        pairs.append((str(r["merchant_id"]), r["domain"]))
    for row in await db.fetch_all(_MERCHANT_ONBOARDING_DOMAINS_SQL):
        r = dict(row)
        pairs.append((str(r["merchant_id"]), r.get("store_url")))
        pairs.append((str(r["merchant_id"]), r.get("mcp_shop_domain")))
    return pairs


async def load_snapshot(db: Any = None) -> ExclusionSnapshot:
    """Read the live records, and (only when there is one) the connected merchants' store domains. Raises on any
    failure: a snapshot that could not read the merchant map would miss a connected merchant."""
    db = _db(db)
    records = tuple(_record_view(r) for r in await db.fetch_all(_LIVE_RECORDS_SQL))
    merchant_records: Mapping[str, Tuple[Tuple[int, str, str], ...]] = {}
    if records:
        merchant_records = _merchant_map(records, await _merchant_domain_rows(db))
    return ExclusionSnapshot(records=records, merchant_records=merchant_records, loaded_at=time.monotonic())


@dataclass
class _State:
    snapshot: Optional[ExclusionSnapshot] = None
    last_failed_at: Optional[float] = None
    refreshing: bool = False
    verdicts: Dict[Tuple[Any, ...], Tuple[float, Optional[int]]] = field(default_factory=dict)


_STATE = _State()


def reset_state() -> None:
    """Test hook: drop the snapshot, the verdict cache and the counters."""
    global _STATE
    _STATE = _State()
    COUNTS.clear()


def cached_snapshot() -> Optional[ExclusionSnapshot]:
    return _STATE.snapshot


async def current_snapshot(*, db: Any = None, timeout: float = LIVE_READ_TIMEOUT_SECONDS,
                           now: Optional[float] = None) -> Optional[ExclusionSnapshot]:
    """The snapshot, refreshed when it is older than SNAPSHOT_REFRESH_SECONDS (one bounded read; a failure keeps the
    old one, which may then be stale: callers check its age). None when there has never been one."""
    state = _STATE
    ts = time.monotonic() if now is None else now
    snap = state.snapshot
    if snap is not None and snap.age(ts) < SNAPSHOT_REFRESH_SECONDS:
        return snap
    if state.refreshing or (state.last_failed_at is not None and ts - state.last_failed_at < SNAPSHOT_RETRY_SECONDS):
        return snap
    state.refreshing = True
    try:
        fresh = await asyncio.wait_for(load_snapshot(db), timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - a refresh that fails keeps the last-known-good copy
        state.last_failed_at = time.monotonic() if now is None else now
        _count("snapshot_refresh_failed", error=type(exc).__name__)
        return snap
    finally:
        state.refreshing = False
    state.snapshot = fresh
    state.last_failed_at = None
    state.verdicts.clear()
    return fresh


def _usable(snap: Optional[ExclusionSnapshot], now: Optional[float] = None) -> bool:
    return snap is not None and snap.age(now) < SNAPSHOT_FALLBACK_SECONDS


def _brand_covers(record_brand: str, brand: Optional[str]) -> bool:
    key = (seller_brand_key(brand) if isinstance(brand, str) else None) or WILDCARD_BRAND
    return record_brand in (key, WILDCARD_BRAND)


def _market_covers(record_market: str, market: Optional[str]) -> bool:
    key = market.strip().upper() if isinstance(market, str) else "*"
    return record_market in (key, "*")


def snapshot_record_for(snap: ExclusionSnapshot, ref: SellerRef, *, include_connected: bool = False) -> Optional[int]:
    """The lowest live record id the snapshot says covers `ref`, or None: seller_exclusion_for_row's rule
    (row_keys.exclusion_for_row), plus, with `include_connected`, the connected-merchant map."""
    domain_key, mid, brand, market = ref.key()
    rid = row_keys.exclusion_for_row(snap.records, domain_key, brand, market, mid)
    if include_connected and mid is not None:
        for record_id, record_brand, record_market in snap.merchant_records.get(mid, ()):
            if _brand_covers(record_brand, brand) and _market_covers(record_market, market):
                rid = record_id if rid is None else min(rid, record_id)
    return rid


# The live read. ONE statement for a batch: migration 303's function over the batch's keys (unnest WITH ORDINALITY
# keeps the answers in the keys' order). Postgres only; SQLite reads the records and applies the code copy.
_FOR_ROWS_SQL = """
SELECT k.i AS i, seller_exclusion_for_row(k.d, k.b, k.m, k.mid) AS rid
  FROM unnest(CAST(:d AS TEXT[]), CAST(:b AS TEXT[]), CAST(:m AS TEXT[]), CAST(:mid AS TEXT[]))
       WITH ORDINALITY AS k(d, b, m, mid, i)
 ORDER BY k.i
"""


async def _live_record_ids(keys: Sequence[Tuple[Optional[str], ...]], db: Any) -> List[Optional[int]]:
    if not keys:
        return []
    if _db_core.IS_POSTGRES:
        rows = await db.fetch_all(_FOR_ROWS_SQL, {
            "d": [k[0] for k in keys], "mid": [k[1] for k in keys],
            "b": [k[2] for k in keys], "m": [k[3] for k in keys],
        })
        out: List[Optional[int]] = [None] * len(keys)
        for row in rows:
            r = dict(row)
            out[int(r["i"]) - 1] = int(r["rid"]) if r["rid"] is not None else None
        return out
    records = [_record_view(r) for r in await db.fetch_all(_LIVE_RECORDS_SQL)]
    return [row_keys.exclusion_for_row(records, k[0], k[2], k[3], k[1]) for k in keys]


@dataclass(frozen=True)
class SellerVerdict:
    excluded: bool
    record_id: Optional[int]
    #: flag_off | no_exclusions | live | cached | snapshot_fallback | unavailable
    source: str


_NOT_EXCLUDED_OFF = SellerVerdict(False, None, "flag_off")


async def excluded_verdicts(refs: Sequence[SellerRef], *, surface: str, db: Any = None,
                            timeout: float = LIVE_READ_TIMEOUT_SECONDS) -> List[SellerVerdict]:
    """A display point's check, for a batch: one live read for the keys not answered in the last
    VERDICT_CACHE_SECONDS, none at all while the snapshot is fresh and empty. Fails OPEN (see the module docstring)."""
    if not refs:
        return []
    if not seller_exclusion_enabled():
        return [_NOT_EXCLUDED_OFF] * len(refs)
    db = _db(db)
    snap = await current_snapshot(db=db, timeout=timeout)
    if snap is not None and snap.empty and snap.age() < SNAPSHOT_REFRESH_SECONDS:
        return [SellerVerdict(False, None, "no_exclusions")] * len(refs)
    keys = [ref.key() for ref in refs]
    now = time.monotonic()
    answers: Dict[Tuple[Any, ...], Tuple[Optional[int], str]] = {}
    missing: List[Tuple[Any, ...]] = []
    for key in keys:
        hit = _STATE.verdicts.get(key)
        if hit is not None and now - hit[0] < VERDICT_CACHE_SECONDS:
            answers[key] = (hit[1], "cached")
        elif key not in missing:
            missing.append(key)
    if missing:
        try:
            ids = await asyncio.wait_for(_live_record_ids(missing, db), timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - display fails open, from the snapshot when there is one
            if _usable(snap):
                _count("snapshot_fallback", len(missing), surface=surface, error=type(exc).__name__)
                for key, ref in zip(keys, refs):
                    if key in missing and key not in answers:
                        answers[key] = (snapshot_record_for(snap, ref), "snapshot_fallback")
            else:
                _count("display_unreadable", len(missing), surface=surface, error=type(exc).__name__)
                for key in missing:
                    answers[key] = (None, "unavailable")
        else:
            if len(_STATE.verdicts) > _VERDICT_CACHE_MAX:
                _STATE.verdicts.clear()
            for key, rid in zip(missing, ids):
                answers[key] = (rid, "live")
                _STATE.verdicts[key] = (now, rid)
    return [SellerVerdict(answers[k][0] is not None, answers[k][0], answers[k][1]) for k in keys]


async def excluded_flags(refs: Sequence[SellerRef], *, surface: str, db: Any = None) -> List[bool]:
    return [v.excluded for v in await excluded_verdicts(refs, surface=surface, db=db)]


async def is_seller_excluded(domain: Optional[str] = None, merchant_id: Optional[str] = None,
                             brand: Optional[str] = None, market: Optional[str] = None, *,
                             surface: str = "unspecified", db: Any = None) -> bool:
    """True when a live `excluded` record covers this seller: `seller_exclusion_for_row(domain, brand, market,
    merchant_id)` on Postgres (the domain keyed as a stored row's is first), the code copy on SQLite. A display
    point's check: an unreadable check answers False (served) and is counted.

    When another session's migration 304 lands, this becomes a call to `seller_may_show` (its own small PR, with a
    parity test); held and withdrawn admissions are not this function's question."""
    [verdict] = await excluded_verdicts([SellerRef(domain, merchant_id, brand, market)], surface=surface, db=db)
    return verdict.excluded


async def drop_excluded_seed_rows(rows: Sequence[Any], *, surface: str,
                                  as_dict: Callable[[Any], Mapping[str, Any]] = dict) -> List[Any]:
    """`rows` without the seeds an exclusion covers (seed rows, or seed-shaped candidates). The same list object,
    untouched, with the switch off."""
    if not seller_exclusion_enabled() or not rows:
        return rows  # type: ignore[return-value]
    flags = await excluded_flags([seed_row_ref(as_dict(r) or {}) for r in rows], surface=surface)
    kept = [r for r, excluded in zip(rows, flags) if not excluded]
    if len(kept) != len(rows):
        _count("hidden", len(rows) - len(kept), surface=surface)
    return kept


# ── connected merchants (products_cache) ────────────────────────────────────────────────────────────────────────


def product_brand(product: Any) -> Optional[str]:
    """A connected product's brand: product_data `brand`, else `vendor` (StandardProduct carries vendor)."""
    for name in ("brand", "vendor"):
        value = product.get(name) if isinstance(product, Mapping) else getattr(product, name, None)
        if isinstance(value, str) and value.strip():
            return value
    return None


ConnectedPredicate = Callable[[Optional[str], Optional[str]], bool]


async def connected_filter(*, surface: str, db: Any = None) -> Optional[ConnectedPredicate]:
    """A predicate `(merchant_id, brand) -> excluded` from the snapshot, or None when there is nothing to filter
    (the switch off, no live exclusion, or no usable snapshot: the last is counted and serves, fail open)."""
    if not seller_exclusion_enabled():
        return None
    snap = await current_snapshot(db=db)
    if not _usable(snap):
        _count("display_unreadable", surface=surface, error="no_snapshot")
        return None
    assert snap is not None
    if snap.age() >= SNAPSHOT_REFRESH_SECONDS:
        _count("snapshot_fallback", surface=surface)
    if snap.empty:
        return None

    def _excluded(merchant_id: Optional[str], brand: Optional[str]) -> bool:
        mid = str(merchant_id or "").strip()
        if not mid:
            return False
        return snapshot_record_for(snap, SellerRef(merchant_id=mid, brand=brand), include_connected=True) is not None

    return _excluded


def _cache_row_parts(row: Any, default_merchant_id: Optional[str] = None) -> Tuple[Optional[str], Any]:
    r = dict(row) if not isinstance(row, Mapping) else row
    data = r.get("product_data")
    if isinstance(data, str):
        import json

        try:
            data = json.loads(data)
        except ValueError:
            data = None
    mid = r.get("merchant_id")
    if mid is None and isinstance(data, Mapping):
        mid = data.get("merchant_id")
    if mid is None:
        mid = default_merchant_id
    return (str(mid) if mid is not None else None), (data if isinstance(data, Mapping) else {})


async def drop_excluded_cache_rows(rows: Sequence[Any], *, surface: str,
                                   merchant_id: Optional[str] = None) -> List[Any]:
    """products_cache rows (any shape with `product_data`, and `merchant_id` or product_data's) without those of an
    excluded connected merchant. The same list object, untouched, with the switch off or nothing to filter."""
    if not rows:
        return rows  # type: ignore[return-value]
    predicate = await connected_filter(surface=surface)
    if predicate is None:
        return rows  # type: ignore[return-value]
    kept = []
    for row in rows:
        mid, data = _cache_row_parts(row, merchant_id)
        if not predicate(mid, product_brand(data)):
            kept.append(row)
    if len(kept) != len(rows):
        _count("hidden", len(rows) - len(kept), surface=surface)
    return kept


async def drop_excluded_products(products: Sequence[Any], *, surface: str) -> List[Any]:
    """Connected product dicts / StandardProducts (merchant_id + brand) without an excluded merchant's."""
    if not products:
        return products  # type: ignore[return-value]
    predicate = await connected_filter(surface=surface)
    if predicate is None:
        return products  # type: ignore[return-value]
    kept = []
    for product in products:
        mid = product.get("merchant_id") if isinstance(product, Mapping) else getattr(product, "merchant_id", None)
        if not predicate(mid, product_brand(product)):
            kept.append(product)
    if len(kept) != len(products):
        _count("hidden", len(products) - len(kept), surface=surface)
    return kept


def snapshot_excludes_card(card: Any, hosts: Sequence[str], *, surface: str) -> bool:
    """SYNC, from the snapshot only (a backstop inside a synchronous filter): does a live record cover this card,
    by any of its storefront hosts or its merchant? False with the switch off, no snapshot, or one older than
    SNAPSHOT_FALLBACK_SECONDS (counted: fail open)."""
    if not seller_exclusion_enabled():
        return False
    snap = _STATE.snapshot
    if not _usable(snap):
        _count("display_unreadable", surface=surface, error="no_snapshot")
        return False
    assert snap is not None
    if snap.empty:
        return False
    mid = card.get("merchant_id") if isinstance(card, Mapping) else getattr(card, "merchant_id", None)
    brand = product_brand(card)
    for host in list(hosts) or [None]:
        ref = SellerRef(domain=host, merchant_id=str(mid) if mid else None, brand=brand)
        if snapshot_record_for(snap, ref, include_connected=True) is not None:
            return True
    return False


# ── use: checkout creation (fail closed) ────────────────────────────────────────────────────────────────────────


class SellerRefused(Exception):
    """A checkout refused by this module: `code` is SELLER_EXCLUDED or SELLER_CHECK_UNAVAILABLE."""

    def __init__(self, code: str, record_id: Optional[int] = None) -> None:
        super().__init__(REFUSAL_MESSAGES[code])
        self.code = code
        self.status = REFUSAL_STATUS[code]
        self.message = REFUSAL_MESSAGES[code]
        self.record_id = record_id


async def _merchant_store_domains(merchant_id: str, db: Any) -> List[str]:
    out: List[str] = []
    for row in await db.fetch_all(_ONE_MERCHANT_STORE_DOMAINS_SQL, {"mid": merchant_id}):
        out.append(dict(row)["domain"])
    for row in await db.fetch_all(_ONE_MERCHANT_ONBOARDING_DOMAINS_SQL, {"mid": merchant_id}):
        r = dict(row)
        out.extend(v for v in (r.get("store_url"), r.get("mcp_shop_domain")) if isinstance(v, str))
    return out


async def _checkout_live_record(ref: SellerRef, db: Any) -> Optional[int]:
    domain_key, mid, brand, market = ref.key()
    keys = [(domain_key, mid, brand, market)]
    if mid is not None:
        for value in await _merchant_store_domains(mid, db):
            key = row_keys.row_domain_key((value,))
            if key is not None and key != domain_key:
                keys.append((key, mid, brand, market))
    ids = [rid for rid in await _live_record_ids(keys, db) if rid is not None]
    return min(ids) if ids else None


async def checkout_verdict(ref: SellerRef, *, surface: str, db: Any = None,
                           timeout: float = LIVE_READ_TIMEOUT_SECONDS) -> SellerVerdict:
    """Checkout creation's check: always a live read (bounded by `timeout`), of the seller's domain and of a
    connected merchant's store domains and covered ids. Raises SellerRefused(SELLER_CHECK_UNAVAILABLE) only when the
    read fails and no usable snapshot exists; see the module docstring."""
    if not seller_exclusion_enabled():
        return _NOT_EXCLUDED_OFF
    db = _db(db)
    try:
        rid = await asyncio.wait_for(_checkout_live_record(ref, db), timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - the snapshot decides, else this one request is refused
        snap = _STATE.snapshot
        if _usable(snap):
            assert snap is not None
            _count("checkout_snapshot_fallback", surface=surface, error=type(exc).__name__)
            rid = snapshot_record_for(snap, ref, include_connected=True)
            return SellerVerdict(rid is not None, rid, "snapshot_fallback")
        _count("checkout_unavailable", surface=surface, error=type(exc).__name__)
        raise SellerRefused(SELLER_CHECK_UNAVAILABLE) from exc
    snap = _STATE.snapshot
    if snap is None or snap.age() >= SNAPSHOT_REFRESH_SECONDS:
        _refresh_in_background(db)
    return SellerVerdict(rid is not None, rid, "live")


def _refresh_in_background(db: Any) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(current_snapshot(db=db))
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


_BACKGROUND: set = set()


async def require_seller_not_excluded(*, domain: Optional[str] = None, merchant_id: Optional[str] = None,
                                      brand: Optional[str] = None, market: Optional[str] = None,
                                      surface: str, db: Any = None) -> SellerVerdict:
    """Checkout creation: returns the verdict when the seller may be bought from, raises SellerRefused otherwise
    (SELLER_EXCLUDED, 409; SELLER_CHECK_UNAVAILABLE, 503). A no-op with the switch off."""
    verdict = await checkout_verdict(SellerRef(domain, merchant_id, brand, market), surface=surface, db=db)
    if verdict.excluded:
        _count("checkout_refused", surface=surface, record=verdict.record_id)
        raise SellerRefused(SELLER_EXCLUDED, verdict.record_id)
    return verdict


def refusal_body(exc: SellerRefused) -> Dict[str, Any]:
    """{"error": code, "message": text}: the `{"error": ...}` envelope of the checkout routes."""
    return {"error": exc.code, "message": exc.message}


def http_exception(exc: SellerRefused):
    """The refusal as a FastAPI HTTPException (for the routes whose errors are `{"detail": ...}`)."""
    from fastapi import HTTPException

    return HTTPException(status_code=exc.status, detail=refusal_body(exc))


# ── use: link redemption (fail open) ────────────────────────────────────────────────────────────────────────────


#: The keys a redirect token's ctx carries the seller under (P4 stamps the first two; merchant_id predates it).
TOKEN_SELLER_DOMAIN_KEY = "seller_domain"
TOKEN_SELLER_BRAND_KEY = "seller_brand"


def token_seller_ctx(*, destination_url: Optional[str] = None, shop_domain: Optional[str] = None,
                     brand: Optional[str] = None) -> Dict[str, str]:
    """The seller fields a NEW redirect token's ctx carries, where known, with the switch on ({} off, so a token
    minted off is byte for byte what it was): the seller's registrable domain (never an affiliate tracking host)
    and its brand. The merchant id rides as before (`merchant_id`)."""
    if not seller_exclusion_enabled():
        return {}
    out: Dict[str, str] = {}
    key = row_keys.row_domain_key((shop_domain, destination_url))
    if key:
        out[TOKEN_SELLER_DOMAIN_KEY] = key
    if isinstance(brand, str) and brand.strip():
        out[TOKEN_SELLER_BRAND_KEY] = brand.strip()
    return out


def redirect_refs(payload: Mapping[str, Any]) -> List[SellerRef]:
    """The sellers a redirect token can be resolved to, in order: the ctx merchant id (covered ids and the
    connected-merchant map), then seller_ref, then the seller's domain (the ctx's own, else the destination host
    unless it is an affiliate tracking host). Brand from the ctx; none matches only a wildcard-brand record."""
    ctx = payload.get("ctx") if isinstance(payload.get("ctx"), Mapping) else {}
    brand = ctx.get(TOKEN_SELLER_BRAND_KEY) or ctx.get("brand")
    brand = brand if isinstance(brand, str) else None
    refs: List[SellerRef] = []
    for mid_key in ("merchant_id", "merchantId"):
        mid = ctx.get(mid_key)
        if isinstance(mid, str) and mid.strip():
            refs.append(SellerRef(merchant_id=mid.strip(), brand=brand))
            break
    seller_ref = ctx.get("seller_ref")
    if isinstance(seller_ref, str) and seller_ref.strip():
        refs.append(SellerRef(merchant_id=seller_ref.strip(), brand=brand))
    domain = ctx.get(TOKEN_SELLER_DOMAIN_KEY)
    domain_key = row_keys.row_domain_key((domain, payload.get("dest")))
    if domain_key:
        refs.append(SellerRef(domain=domain_key, brand=brand))
    return refs


async def redirect_verdict(payload: Mapping[str, Any], *, db: Any = None) -> SellerVerdict:
    """/r's check. Fails OPEN: an unreadable check redirects and is counted; a token it cannot resolve to any seller
    is counted and redirected, never stopped."""
    if not seller_exclusion_enabled():
        return _NOT_EXCLUDED_OFF
    refs = redirect_refs(payload)
    if not refs:
        _count("redirect_unresolved")
        return SellerVerdict(False, None, "unresolved")
    verdicts = await excluded_verdicts(refs, surface="redirect", db=db)
    connected = await connected_filter(surface="redirect", db=db)
    for ref, verdict in zip(refs, verdicts):
        if verdict.excluded:
            return verdict
        if connected is not None and ref.merchant_id and connected(ref.merchant_id, ref.brand):
            snap = _STATE.snapshot
            rid = snapshot_record_for(snap, ref, include_connected=True) if snap is not None else None
            return SellerVerdict(True, rid, "snapshot")
    if any(v.source == "unavailable" for v in verdicts):
        _count("redirect_unreadable")
        return SellerVerdict(False, None, "unavailable")
    return SellerVerdict(False, None, verdicts[0].source if verdicts else "live")

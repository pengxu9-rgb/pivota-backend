"""A person's exclusion of a seller, honoured where the backend shows or uses a seller (ADR-033 S6 "Exclusion, at
emit" and "Exclusion, at use"; S12 `SELLER_EXCLUSION`; Amendment 3 items 1, 5 and 6; phase 1 P4).

THE SWITCH. `SELLER_EXCLUSION` (env, read at request time; on: "on", "true", "1", "yes"; anything else is off).
Off, only mandatory live checkout checks (dynamic AgenPaz) read the database. Every SQL fragment below is
the EMPTY string, so every statement that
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

THE SNAPSHOT. The live records and that merchant map, held in process. ONE refresh runs at a time, as its own task
bounded by SNAPSHOT_LOAD_TIMEOUT_SECONDS; a caller that needs it waits at most LIVE_READ_TIMEOUT_SECONDS for it and
never cancels it. It is started once the copy is SNAPSHOT_REFRESH_AHEAD_SECONDS old, so a busy process never serves
from a copy older than SNAPSHOT_MAX_AGE_SECONDS (60 s): an exclusion reaches a connected merchant's cards within a
minute. While the copy is that fresh and holds no record, a display check reads nothing more (the common case: no
exclusion exists). Checkout also keeps it as its last-known-good copy, for SNAPSHOT_FALLBACK_SECONDS (15 minutes).

FAILURE POLICY (decision D5; Amendment 3 item 6; the controller's 2026-11-29 rules for checkout):

  display points and link redemption   fail OPEN: a live read that fails or takes longer than
                                       LIVE_READ_TIMEOUT_SECONDS, or a connected-merchant snapshot older than 60 s
                                       that could not be refreshed, serves as today and is counted
                                       (`display_unreadable`, `redirect_unreadable`). The old snapshot decides
                                       nothing here.
  checkout creation                    fail CLOSED, without breaking checkout for every seller: the live read has
                                       the same 300 ms bound. On a failure or a timeout, a snapshot younger than 15
                                       minutes decides: it refuses only a seller it holds, and the fallback is
                                       counted (`checkout_snapshot_fallback`). With NO usable snapshot (a cold
                                       start with the database unreachable) that request, and only that request, is
                                       refused as unavailable (`checkout_unavailable`).
  a worker before a send (A2A rail,    fail CLOSED and live only (`worker=True`): the live read gets
    the Reap purchase worker)          WORKER_LIVE_READ_TIMEOUT_SECONDS (5 s) and the snapshot NEVER decides, so an
                                       exclusion made since the copy loaded is never paid. A failed read is
                                       SELLER_CHECK_UNAVAILABLE: the row is held and asked again next tick, never
                                       refused or failed for it.

THE BRAND AT CHECKOUT. A brand-scoped record needs the item's brand. A lane that knows its items hands a loader for
it (`brands`), which is called inside the same bound and only when a live brand-scoped record covers the seller. A
loader that FAILS, or a live read that times out before calling it, is a check that could not be read: there the
snapshot's wildcard-brand records still decide, but a brand-scoped record covering the seller makes it
SELLER_CHECK_UNAVAILABLE (never SELLER_EXCLUDED: the record may name another brand). An item with genuinely no brand matches only a wildcard-brand record, as
a stored row does (row_keys). A lane that knows no item (the storefront hand-off and referral) checks the seller's
wildcard records only.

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
    /agent/v1/commerce /checkouts, /agent/v1/
    checkout /intents, /external-platform, /acp
  ACP session complete                           502 acp_order_create_failed, naming the refusal (that service
                                                   wraps every order-create refusal)
  checkout, the check unreadable, a snapshot     as if the check had been read: 409 for a seller the snapshot
    younger than 15 minutes                      holds; 503 when only the unread brand could decide; any other
                                                 seller checks out (a worker never uses the snapshot)
  a display point, excluded                      the seller is absent (no card, no offer, no link); a by-id
                                                 product read answers its own not-found (404)
  a display point, the check unreadable          served as today (counted)

COUNTERS. `COUNTS` (a collections.Counter, per process) and one log line per event, `seller_exclusion.<name>`:
hidden (rows or candidates a check removed), snapshot_refresh_failed, display_unreadable,
redirect_refused, redirect_unreadable, redirect_unresolved, checkout_refused, checkout_snapshot_fallback,
checkout_unavailable.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import db.database as _db_core
from services.seller_admission import row_keys
from services.seller_admission.brand_key import WILDCARD_BRAND, seller_brand_key
from services.seller_admission.domain import seller_registrable_domain

logger = logging.getLogger(__name__)

FLAG_ENV = "SELLER_EXCLUSION"
#: New links carry their seller with SELLER_EXCLUSION on, or with this alone: a stage to turn on a link's lifetime
#: (seven days) before it, so that at the flip no live link is untraceable. Off by default; stops nothing by itself.
LINK_FIELDS_ENV = "SELLER_LINK_FIELDS"
_ON = frozenset({"on", "true", "1", "yes"})

#: The mark column migration 307 adds to the three stored-row tables.
MARK_COLUMN = "excluded_by_admission_id"

SNAPSHOT_MAX_AGE_SECONDS = 60.0
SNAPSHOT_REFRESH_AHEAD_SECONDS = 45.0
SNAPSHOT_LOAD_TIMEOUT_SECONDS = 5.0
SNAPSHOT_FALLBACK_SECONDS = 15 * 60.0
#: A failed snapshot refresh is not retried for this long, so a database outage costs one bounded read per window,
#: not one per request.
SNAPSHOT_RETRY_SECONDS = 5.0
#: The bound on every live read on a request (display, redirect and checkout alike).
LIVE_READ_TIMEOUT_SECONDS = 0.3
#: A worker's bound (the A2A rail and the Reap purchase worker, `worker=True`): no request waits on it, so it reads
#: live for up to this long and NEVER decides from the snapshot. A read that fails is SELLER_CHECK_UNAVAILABLE.
WORKER_LIVE_READ_TIMEOUT_SECONDS = 5.0
#: A display check that cannot be read is counted every time, but warns at most once per surface in this window.
UNREADABLE_WARN_EVERY_SECONDS = 60.0
_RATE_LIMITED_WARNINGS = frozenset({"display_unreadable"})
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


def link_fields_enabled() -> bool:
    return seller_exclusion_enabled() or (os.getenv(LINK_FIELDS_ENV) or "").strip().lower() in _ON


_LAST_WARNED: Dict[Tuple[str, str], float] = {}


def _count(name: str, n: int = 1, **fields: Any) -> None:
    COUNTS[name] += n
    level = logging.INFO if name == "hidden" else logging.WARNING
    if name in _RATE_LIMITED_WARNINGS:
        # Every unreadable display check is counted; a per-request WARNING would flood the log during an outage.
        key, now = (name, str(fields.get("surface"))), time.monotonic()
        last = _LAST_WARNED.get(key)
        if last is not None and now - last < UNREADABLE_WARN_EVERY_SECONDS:
            level = logging.DEBUG
        else:
            _LAST_WARNED[key] = now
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


def sku_has_unmarked_offer_clause(sku_alias: str) -> str:
    """`AND EXISTS (an unsuppressed, unmarked offer of the SKU)`, for a candidate list cut before its offers are
    joined; "" off."""
    mark = mark_clause("qo")
    return (f"AND EXISTS (SELECT 1 FROM catalog_offers qo WHERE qo.sku_key = {sku_alias}.sku_key "
            f"AND qo.suppressed_at IS NULL{mark})") if mark else ""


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
    refresh: Optional["asyncio.Task"] = None
    verdicts: Dict[Tuple[Any, ...], Tuple[float, Optional[int]]] = field(default_factory=dict)


_STATE = _State()


def reset_state() -> None:
    """Test hook: drop the snapshot, the verdict cache, the counters and the warning windows."""
    global _STATE
    _STATE = _State()
    COUNTS.clear()
    _LAST_WARNED.clear()


def cached_snapshot() -> Optional[ExclusionSnapshot]:
    return _STATE.snapshot


def _own_task(coro: Any) -> "asyncio.Task":
    """`coro` as a task in an EMPTY context, so it takes its own pooled connection. `databases` keeps a request's
    connection in a context variable, which a plain task inherits: a bounded read cut short on that connection would
    abort the transaction the request may be in (prepare's is one), and a refresh would hold it past the request."""
    return asyncio.get_running_loop().create_task(coro, context=contextvars.Context())


async def _refresh(state: _State, db: Any) -> None:
    started = time.monotonic()
    try:
        fresh = await asyncio.wait_for(load_snapshot(db), timeout=SNAPSHOT_LOAD_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 - a refresh that fails keeps the last-known-good copy
        state.last_failed_at = time.monotonic()
        _count("snapshot_refresh_failed", error=type(exc).__name__)
        return
    # Aged from when its read STARTED: what it cannot have seen is anything written after that.
    state.snapshot = ExclusionSnapshot(fresh.records, fresh.merchant_records, started)
    state.last_failed_at = None
    state.verdicts.clear()


def _start_refresh(db: Any) -> Optional["asyncio.Task"]:
    """The one refresh task: the running one, a new one, or None within SNAPSHOT_RETRY_SECONDS of a failure."""
    state = _STATE
    loop = asyncio.get_running_loop()
    task = state.refresh
    if task is not None and not task.done() and task.get_loop() is loop:
        return task
    if state.last_failed_at is not None and time.monotonic() - state.last_failed_at < SNAPSHOT_RETRY_SECONDS:
        return None
    state.refresh = _own_task(_refresh(state, db))
    return state.refresh


async def current_snapshot(*, db: Any = None,
                           timeout: float = LIVE_READ_TIMEOUT_SECONDS) -> Optional[ExclusionSnapshot]:
    """The snapshot: as it is while younger than SNAPSHOT_REFRESH_AHEAD_SECONDS; with a refresh started behind it
    until SNAPSHOT_MAX_AGE_SECONDS; after that (or with none) the refresh is waited for, at most `timeout`, and what
    is there then is returned, however old: callers check its age. None when there has never been one."""
    snap = _STATE.snapshot
    if snap is not None and snap.age() < SNAPSHOT_REFRESH_AHEAD_SECONDS:
        return snap
    task = _start_refresh(db)
    if snap is not None and snap.age() < SNAPSHOT_MAX_AGE_SECONDS:
        return snap
    if task is not None:
        await asyncio.wait({task}, timeout=timeout)  # never cancels it: every waiter shares it
    return _STATE.snapshot


def _fresh(snap: Optional[ExclusionSnapshot]) -> bool:
    return snap is not None and snap.age() < SNAPSHOT_MAX_AGE_SECONDS


def _usable(snap: Optional[ExclusionSnapshot]) -> bool:
    return snap is not None and snap.age() < SNAPSHOT_FALLBACK_SECONDS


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
    #: flag_off | no_exclusions | live | cached | snapshot | snapshot_fallback | unresolved | unavailable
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
    if _fresh(snap) and snap.empty:  # type: ignore[union-attr]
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
            ids = await asyncio.wait_for(_own_task(_live_record_ids(missing, db)), timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - display fails open (Amendment 3 item 6)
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
    if not _fresh(snap):
        _count("display_unreadable", surface=surface, error="no_snapshot")
        return None
    assert snap is not None
    if not snap.merchant_records:
        return None

    def _excluded(merchant_id: Optional[str], brand: Optional[str]) -> bool:
        mid = str(merchant_id or "").strip()
        if not mid:
            return False
        return snapshot_record_for(snap, SellerRef(merchant_id=mid, brand=brand), include_connected=True) is not None

    return _excluded


#: A products_cache row's brand in SQL, as `product_brand` reads it.
_CACHE_BRAND_SQL = "coalesce(nullif(btrim({a}product_data->>'brand'), ''), {a}product_data->>'vendor')"


async def connected_sql(*, surface: str, alias: str = "", db: Any = None) -> Tuple[str, Dict[str, Any]]:
    """(SQL, binds) that drops an excluded connected merchant's products_cache rows INSIDE a Postgres statement, so
    before its LIMIT: ("", {}) with the switch off, no connected merchant excluded, or no fresh snapshot (counted),
    so the statement is then byte for byte what it was. `drop_excluded_cache_rows` still runs after the read."""
    if not seller_exclusion_enabled():
        return "", {}
    snap = await current_snapshot(db=db)
    if not _fresh(snap):
        _count("display_unreadable", surface=surface, error="no_snapshot")
        return "", {}
    assert snap is not None
    every: Set[str] = set()
    by_brand: Set[Tuple[str, str]] = set()
    for mid, entries in snap.merchant_records.items():
        for _record_id, brand_key, market in entries:
            if market != "*":
                continue
            if brand_key == WILDCARD_BRAND:
                every.add(mid)
            else:
                by_brand.add((mid, brand_key))
    a = f"{alias}." if alias else ""
    clause, binds = "", {}
    if every:
        clause += f" AND NOT ({a}merchant_id = ANY(CAST(:sx_merchants AS TEXT[])))"
        binds["sx_merchants"] = sorted(every)
    if by_brand:
        brand = _CACHE_BRAND_SQL.format(a=a)
        clause += (f" AND NOT ({a}merchant_id = ANY(CAST(:sx_brand_merchants AS TEXT[])) AND "
                   f"({a}merchant_id || chr(31) || coalesce(seller_brand_key({brand}), '')) "
                   "= ANY(CAST(:sx_brand_pairs AS TEXT[])))")
        binds["sx_brand_merchants"] = sorted({mid for mid, _ in by_brand})
        binds["sx_brand_pairs"] = sorted(f"{mid}\x1f{brand_key}" for mid, brand_key in by_brand)
    return clause, binds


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


async def drop_excluded_products(products: Sequence[Any], *, surface: str,
                                 merchant_id: Optional[str] = None) -> List[Any]:
    """Connected product dicts / StandardProducts (merchant_id + brand) without an excluded merchant's."""
    if not products:
        return products  # type: ignore[return-value]
    predicate = await connected_filter(surface=surface)
    if predicate is None:
        return products  # type: ignore[return-value]
    kept = []
    for product in products:
        mid = product.get("merchant_id") if isinstance(product, Mapping) else getattr(product, "merchant_id", None)
        # Either id: a cached payload may carry an older merchant id than the merchant it was read for.
        if not any(predicate(m, product_brand(product)) for m in (mid, merchant_id) if m):
            kept.append(product)
    if len(kept) != len(products):
        _count("hidden", len(products) - len(kept), surface=surface)
    return kept


def snapshot_excludes_card(card: Any, hosts: Sequence[str], *, surface: str) -> bool:
    """SYNC, from the snapshot only (a backstop inside a synchronous filter): does a live record cover this card,
    by any of its storefront hosts or its merchant? False with the switch off; with no snapshot younger than
    SNAPSHOT_MAX_AGE_SECONDS it is False and counted (fail open)."""
    if not seller_exclusion_enabled():
        return False
    snap = _STATE.snapshot
    if not _fresh(snap):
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


#: Loads the brands of the items a checkout names; raising means the check could not be read.
BrandLoader = Callable[[], Awaitable[Sequence[Optional[str]]]]


def _records_covering(records: Sequence[Mapping[str, Any]], domains: Set[str], mid: Optional[str]) -> bool:
    """Whether any brand-scoped record covers this seller, by domain or covered merchant id, whatever the brand."""
    return any(
        r["brand_key"] != WILDCARD_BRAND
        and (r["selling_domain"] in domains or (mid is not None and mid in r["covered_merchant_ids"]))
        for r in records
    )


async def _checkout_live_record(ref: SellerRef, brands: Optional[BrandLoader], db: Any) -> Optional[int]:
    """The lowest live record covering this seller: its domain, its merchant id among the covered ids (its own key:
    the row function reads a merchant id only where there is no domain), and a connected merchant's store domains."""
    domain_key, mid, brand, market = ref.key()
    domains: Set[str] = {domain_key} if domain_key else set()
    if mid is not None:
        for value in await _merchant_store_domains(mid, db):
            key = row_keys.row_domain_key((value,))
            if key is not None:
                domains.add(key)
    wanted: List[Optional[str]] = [brand]
    if brands is not None:
        records = [_record_view(r) for r in await db.fetch_all(_LIVE_RECORDS_SQL)]
        if _records_covering(records, domains, mid):
            wanted = [brand, *(b if isinstance(b, str) else None for b in await brands())]
    keys: List[Tuple[Optional[str], ...]] = []
    for item_brand in dict.fromkeys(wanted):
        keys.extend((d, None, item_brand, market) for d in sorted(domains))
        if mid is not None:
            keys.append((None, mid, item_brand, market))
    ids = [rid for rid in await _live_record_ids(keys, db) if rid is not None]
    return min(ids) if ids else None


def _snapshot_brand_scoped_covers(snap: ExclusionSnapshot, domain_key: Optional[str], mid: Optional[str],
                                  market: Optional[str]) -> bool:
    """Whether the snapshot holds a BRAND-SCOPED record covering this seller in this market (by domain, or by the
    connected-merchant map): one that only the items' brand could rule in or out."""
    if domain_key is not None and any(
            r["brand_key"] != WILDCARD_BRAND and r["selling_domain"] == domain_key and _market_covers(r["market"], market)
            for r in snap.records):
        return True
    return any(record_brand != WILDCARD_BRAND and _market_covers(record_market, market)
               for _rid, record_brand, record_market in snap.merchant_records.get(mid or "", ()))


def _snapshot_checkout_record(snap: ExclusionSnapshot, ref: SellerRef, brand_unknown: bool) -> Optional[int]:
    """The fallback's answer: the lowest record the snapshot says covers this seller, for its brand and market.

    With the items' brand NOT read (`brand_unknown`: a lane handed a loader, and the live read that would have called
    it failed), a brand-scoped record covering the seller can be neither ruled in nor out, since it may name another
    brand: SellerRefused(SELLER_CHECK_UNAVAILABLE), never SELLER_EXCLUDED. A wildcard-brand record still decides."""
    domain_key, mid, brand, market = ref.key()
    candidates = [snapshot_record_for(snap, SellerRef(domain=domain_key, brand=brand, market=market),
                                      include_connected=False) if domain_key else None,
                  snapshot_record_for(snap, SellerRef(merchant_id=mid, brand=brand, market=market),
                                      include_connected=True) if mid else None]
    ids = [rid for rid in candidates if rid is not None]
    if ids:
        return min(ids)  # a wildcard-brand record (or one for the brand in hand) refuses whatever the items' brand
    if brand_unknown and _snapshot_brand_scoped_covers(snap, domain_key, mid, market):
        raise SellerRefused(SELLER_CHECK_UNAVAILABLE)
    return None


async def checkout_verdict(ref: SellerRef, *, surface: str, brands: Optional[BrandLoader] = None, db: Any = None,
                           timeout: float = LIVE_READ_TIMEOUT_SECONDS,
                           snapshot_fallback: bool = True, require_live: bool = False) -> SellerVerdict:
    """Checkout creation's check: always a live read, bounded by `timeout` with everything it needs inside. When that
    fails, a usable snapshot decides if `snapshot_fallback` (a request: see `_snapshot_checkout_record`); without
    one, or with `snapshot_fallback` False (a worker), it raises SellerRefused(SELLER_CHECK_UNAVAILABLE).
    With `require_live`, the rollout switch and snapshot are both irrelevant, even on a web request."""
    if require_live:
        snapshot_fallback = False
    elif not seller_exclusion_enabled():
        return _NOT_EXCLUDED_OFF
    db = _db(db)
    # Keep the last-known-good copy warm behind the request (never waited for): a process that only checks out
    # has one to fall back to.
    snap = _STATE.snapshot
    if not require_live and (snap is None or snap.age() >= SNAPSHOT_REFRESH_AHEAD_SECONDS):
        _start_refresh(db)
    try:
        rid = await asyncio.wait_for(_own_task(_checkout_live_record(ref, brands, db)), timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - the snapshot decides, else this one request is refused
        snap = _STATE.snapshot
        if snapshot_fallback and _usable(snap):
            assert snap is not None
            try:
                rid = _snapshot_checkout_record(snap, ref, brand_unknown=brands is not None)
            except SellerRefused:
                _count("checkout_unavailable", surface=surface, error=type(exc).__name__, reason="brand_unread")
                raise SellerRefused(SELLER_CHECK_UNAVAILABLE) from exc
            _count("checkout_snapshot_fallback", surface=surface, error=type(exc).__name__)
            return SellerVerdict(rid is not None, rid, "snapshot_fallback")
        _count("checkout_unavailable", surface=surface, error=type(exc).__name__,
               reason="required_live" if require_live else (None if snapshot_fallback else "worker_live_only"))
        raise SellerRefused(SELLER_CHECK_UNAVAILABLE) from exc
    return SellerVerdict(rid is not None, rid, "live")


_CATALOG_PRODUCT_BRAND_SQL = "SELECT brand FROM catalog_products WHERE product_key = :product_key"
_CACHE_PRODUCT_SQL = (
    "SELECT product_data FROM products_cache WHERE merchant_id = :mid AND platform_product_id = :pid"
)


def catalog_product_brand(product_key: Optional[str], *, db: Any = None) -> Optional[BrandLoader]:
    """The loader of one catalog product's brand, or None when there is no product yet."""
    if not product_key:
        return None

    async def _load() -> Sequence[Optional[str]]:
        return [await _db(db).fetch_val(_CATALOG_PRODUCT_BRAND_SQL, {"product_key": product_key})]

    return _load


def _item_product_id(item: Any) -> Optional[str]:
    value = item.get("product_id") or item.get("id") if isinstance(item, Mapping) else (
        getattr(item, "product_id", None) or getattr(item, "id", None))
    text = str(value or "").strip()
    return text or None


def connected_item_brands(merchant_id: Optional[str], items: Any, *, db: Any = None) -> Optional[BrandLoader]:
    """The loader of a connected merchant's items' brands, from products_cache (an expired row's brand too); None
    when no item names a product."""
    pids = sorted({pid for pid in (_item_product_id(i) for i in (items or ())) if pid})
    if not merchant_id or not pids:
        return None

    async def _load() -> Sequence[Optional[str]]:
        out: List[Optional[str]] = []
        for pid in pids:
            for row in await _db(db).fetch_all(_CACHE_PRODUCT_SQL, {"mid": merchant_id, "pid": pid}):
                out.append(product_brand(_cache_row_parts(row)[1]))
        return out

    return _load


async def require_seller_not_excluded(*, domain: Optional[str] = None, merchant_id: Optional[str] = None,
                                      brand: Optional[str] = None, market: Optional[str] = None,
                                      brands: Optional[BrandLoader] = None,
                                      surface: str, db: Any = None, worker: bool = False,
                                      require_live: bool = False) -> SellerVerdict:
    """Checkout creation: returns the verdict when the seller may be bought from, raises SellerRefused otherwise
    (SELLER_EXCLUDED, 409; SELLER_CHECK_UNAVAILABLE, 503). A no-op with the switch off unless the caller
    requires live enforcement (dynamic AgenPaz, independent of the shared rollout).

    `worker=True` (the A2A rail and the Reap purchase worker, right before a send that leads to money): the live read
    gets WORKER_LIVE_READ_TIMEOUT_SECONDS and the snapshot never decides, so a seller excluded since the copy loaded
    is never paid, and one slow read never ends a purchase: it is SELLER_CHECK_UNAVAILABLE, and the row is held."""
    verdict = await checkout_verdict(
        SellerRef(domain, merchant_id, brand, market), surface=surface, brands=brands, db=db,
        timeout=WORKER_LIVE_READ_TIMEOUT_SECONDS if worker else LIVE_READ_TIMEOUT_SECONDS,
        snapshot_fallback=not worker, require_live=require_live)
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


#: The keys a redirect token's ctx carries the seller under (merchant_id predates them).
TOKEN_SELLER_DOMAIN_KEY = "seller_domain"
TOKEN_SELLER_BRAND_KEY = "seller_brand"


def token_seller_ctx(*, destination_url: Optional[str] = None, domain: Optional[str] = None,
                     brand: Optional[str] = None) -> Dict[str, str]:
    """The seller fields a NEW redirect token's ctx carries, where known: the registrable domain (never an affiliate
    tracking host's) and the brand. The merchant id rides as before (`merchant_id`). {} with both SELLER_EXCLUSION
    and SELLER_LINK_FIELDS off, so a token, and the click context it writes, is byte for byte what it was."""
    if not link_fields_enabled():
        return {}
    out: Dict[str, str] = {}
    key = row_keys.row_domain_key((domain, destination_url))
    if key:
        out[TOKEN_SELLER_DOMAIN_KEY] = key
    if isinstance(brand, str) and brand.strip():
        out[TOKEN_SELLER_BRAND_KEY] = brand.strip()
    return out


def seed_token_ctx(row: Mapping[str, Any]) -> Dict[str, str]:
    """token_seller_ctx for a seed row (or a seed-shaped candidate): the domain and brand its mark is keyed on."""
    domain = row_keys.seed_row_domain_key(row.get("domain"), row.get("canonical_url"), row.get("destination_url"))
    return token_seller_ctx(domain=domain, destination_url=row.get("url"),
                            brand=row_keys.seed_row_brand(row.get("seed_data")))


def redirect_refs(payload: Mapping[str, Any]) -> List[SellerRef]:
    """The sellers a redirect token can be resolved to, in order: the ctx merchant id (covered ids and the
    connected-merchant map), then seller_ref, then the seller's domain (the ctx's own, and the destination host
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
    domains = [row_keys.row_domain_key((value,)) for value in (ctx.get(TOKEN_SELLER_DOMAIN_KEY), payload.get("dest"))]
    refs.extend(SellerRef(domain=key, brand=brand) for key in dict.fromkeys(domains) if key)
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
    for verdict in verdicts:
        if verdict.excluded:
            return verdict
    unreadable = any(v.source == "unavailable" for v in verdicts)
    if any(ref.merchant_id for ref in refs):  # a connected merchant is also found by its store domain
        snap = await current_snapshot(db=db)
        if _fresh(snap):
            assert snap is not None
            for ref in refs:
                rid = snapshot_record_for(snap, ref, include_connected=True) if ref.merchant_id else None
                if rid is not None:
                    return SellerVerdict(True, rid, "snapshot")
        else:
            unreadable = True
    if unreadable:
        _count("redirect_unreadable")
        return SellerVerdict(False, None, "unavailable")
    return SellerVerdict(False, None, "live")

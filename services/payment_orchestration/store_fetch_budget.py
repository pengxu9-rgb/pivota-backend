"""One outbound budget for every store read and post the AgenPaz product-link lanes make, shared by web and worker.

WHAT IT LIMITS. Three counters, each a GCRA bucket (a reserved "next free" instant, no stored burst beyond its
tolerance), held in the database so every web and worker instance shares them:
  * FIRST SIGHT, per store host (www folded): at most one first-sight check of a store we hold no live verdict
    for, per `AGENPAZ_STORE_FIRST_SIGHT_SECONDS` (default 600). `agenpaz_eligibility.clear` (web only, never the
    worker) marks the host as needing one (`need_first_sight`); it is charged with the FIRST store request the
    same scope then makes to that host, so a path that reads no store (an indexed item) spends none;
  * REQUESTS, per store host: at most `AGENPAZ_STORE_HOST_PER_MINUTE` (default 12) store requests a minute,
    web and worker together. The web may use only the first `per_minute - AGENPAZ_STORE_HOST_WORKER_RESERVE`
    (default reserve 4) of them, so a purchase the buyer already approved is not starved by new previews;
  * FETCHES, per agent: at most `AGENPAZ_STORE_AGENT_PER_HOUR` (default 120) store requests an hour on an
    agent's web calls. The worker's requests for that agent's purchases are COUNTED against it (charged
    without the check): a purchase already admitted is never refused for its agent's hourly count.

WHERE THE COUNTERS LIVE. Rows of `crawl_egress_pacer` (migration 251, db/crawl_egress_pacer), the table the
crawl's Shopify-edge pacer already keeps its shared schedule in, under bucket names of their own
(`store_check:first:<host>`, `store_check:host:<host>`, `store_check:agent:<agent>`). The edge pacer reads and
writes only its own bucket ("shopify_edge") by primary key, so these rows never touch it. No migration.

A REFUSAL is `StoreCheckRateLimited` (a PurchaseRefused, reason `store_check_rate_limited`) carrying
`retry_after` whole seconds; the routes answer 429 with a Retry-After header (routes/agent_commerce_reap._refused).
Nothing is fetched after a refusal. The counters a refused take would have charged are left as they were: all
of one take's buckets are charged in one transaction, or none.

UNCOUNTABLE IS REFUSED. A database error, or a missing table, refuses (retry after 30 s) and logs; it never
lets a request out unmetered.

THE CALLER'S SCOPE. Which agent, and whether this is the worker, come from `scope` (a ContextVar) set at the
route and worker step entries. A fetch with no scope is charged to its host only, with the web's limit.

A ROW THAT LOOKS POISONED HEALS. A "next free" instant further out than twice the bucket's whole window (a
lowered dial, a clock step) restarts at now instead of refusing for hours.
"""
from __future__ import annotations

import contextvars
import logging
import math
import os
from dataclasses import dataclass, field
from typing import Any, Optional

from db.database import IS_POSTGRES, database
from services.reap_agentic_purchase import PurchaseRefused

logger = logging.getLogger(__name__)

REASON = "store_check_rate_limited"
PREFIX = "store_check:"
DB_FAILURE_RETRY_SECONDS = 30

FIRST_SIGHT_SECONDS = "AGENPAZ_STORE_FIRST_SIGHT_SECONDS"
HOST_PER_MINUTE = "AGENPAZ_STORE_HOST_PER_MINUTE"
HOST_WORKER_RESERVE = "AGENPAZ_STORE_HOST_WORKER_RESERVE"
AGENT_PER_HOUR = "AGENPAZ_STORE_AGENT_PER_HOUR"

#: name -> (default, lowest, highest). Zero, negative, NaN or unparsable is a typo: the default, logged.
_DIALS = {
    FIRST_SIGHT_SECONDS: (600, 60, 86400),
    HOST_PER_MINUTE: (12, 1, 120),
    HOST_WORKER_RESERVE: (4, 0, 119),
    AGENT_PER_HOUR: (120, 1, 10000),
}


class StoreCheckRateLimited(PurchaseRefused):
    def __init__(self, retry_after: int, detail: str = "") -> None:
        super().__init__(REASON, detail)
        self.retry_after = max(1, int(retry_after))


@dataclass
class Scope:
    agent_id: Optional[str] = None
    worker: bool = False
    pending: set = field(default_factory=set)  # hosts whose next request is a first sight
    first_sight: set = field(default_factory=set)  # hosts this scope charged a first sight for


scope: contextvars.ContextVar[Optional[Scope]] = contextvars.ContextVar("store_fetch_budget_scope", default=None)


def enter(agent_id: Optional[str], *, worker: bool = False) -> contextvars.Token:
    """Name the caller for every fetch that follows in this context. No I/O."""
    return scope.set(Scope(str(agent_id) if agent_id else None, worker))


def leave(token: contextvars.Token) -> None:
    scope.reset(token)


def dial(name: str) -> int:
    default, low, high = _DIALS[name]
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0 or (value == 0 and name != HOST_WORKER_RESERVE):
        logger.error("store_fetch_budget: %s=%r is not usable; using %s", name, raw, default)
        return default
    return int(min(high, max(low, math.ceil(value))))


def fold(host: str) -> str:
    return str(host or "").strip().lower().rstrip(".").removeprefix("www.")


@dataclass(frozen=True)
class _Charge:
    bucket: str
    interval: float  # seconds one unit moves the bucket's next free instant
    tolerance: float  # how far ahead of now the next free instant may already be, for this caller
    window: float  # the bucket's whole window; twice it is the poison horizon
    force: bool = False  # charged without the check (counted, never refused)
    units: int = 1


_NOW_PG = "CAST(EXTRACT(EPOCH FROM now()) AS DOUBLE PRECISION)"
_NOW_SQLITE = "((julianday('now') - 2440587.5) * 86400.0)"
_BASE = "CASE WHEN p.next_free_epoch > {now} + CAST(:heal AS DOUBLE PRECISION) THEN {now} ELSE {greatest}(p.next_free_epoch, {now}) END"
_TAKE = """
    INSERT INTO crawl_egress_pacer AS p (bucket, next_free_epoch, leases, updated_at)
    VALUES (:bucket, {now} + CAST(:span AS DOUBLE PRECISION), 1, CURRENT_TIMESTAMP)
    ON CONFLICT (bucket) DO UPDATE
       SET next_free_epoch = {base} + CAST(:span AS DOUBLE PRECISION),
           leases = p.leases + 1,
           updated_at = CURRENT_TIMESTAMP
     {where}
    RETURNING next_free_epoch
    """
_CHECK = "WHERE {base} + CAST(:span AS DOUBLE PRECISION) - {now} <= CAST(:limit AS DOUBLE PRECISION)"
_READ = "SELECT next_free_epoch, {now} AS db_now FROM crawl_egress_pacer WHERE bucket = :bucket"


def _sql(template: str, *, checked: bool = True) -> str:
    now, greatest = (_NOW_PG, "GREATEST") if IS_POSTGRES else (_NOW_SQLITE, "MAX")
    base = _BASE.format(now=now, greatest=greatest)
    where = _CHECK.format(base=base, now=now) if checked else ""
    return template.format(now=now, base=base, where=where)


async def _take(charges: list[_Charge], db: Any = None) -> None:
    """Charge every bucket by its units, all or none. Raises StoreCheckRateLimited. `db` is this process's pool
    unless a test names another instance's."""
    db = database if db is None else db
    refused: Optional[float] = None
    try:
        from db import crawl_egress_pacer

        await crawl_egress_pacer.ensure_table()
        async with db.transaction():
            for charge in sorted(charges, key=lambda c: c.bucket):
                span = charge.interval * charge.units
                params = {"bucket": charge.bucket, "span": span, "heal": 2 * charge.window}
                if charge.force:
                    await db.fetch_one(_sql(_TAKE, checked=False), params)
                    continue
                # Admitted while the LAST unit of this charge starts within the caller's tolerance of now. A charge
                # larger than the whole tolerance is admitted only on an idle bucket.
                limit = max(charge.tolerance + charge.interval, span)
                row = await db.fetch_one(_sql(_TAKE), {**params, "limit": limit})
                if row is None:
                    state = await db.fetch_one(_sql(_READ), {"bucket": charge.bucket})
                    ahead = float(state["next_free_epoch"]) - float(state["db_now"]) if state else charge.interval
                    refused = max(1.0, min(ahead, 2 * charge.window) + span - limit)
                    raise _Rollback()
    except _Rollback:
        pass
    except Exception as exc:  # noqa: BLE001 - uncountable: refused, never unmetered
        logger.error("store_fetch_budget: budget unreadable error_type=%s; refused", type(exc).__name__)
        raise StoreCheckRateLimited(DB_FAILURE_RETRY_SECONDS, "budget_unreadable") from None
    if refused is not None:
        raise StoreCheckRateLimited(math.ceil(refused))


class _Rollback(Exception):
    pass


def _host_charge(host: str, worker: bool, units: int) -> _Charge:
    per_minute = dial(HOST_PER_MINUTE)
    reserve = min(dial(HOST_WORKER_RESERVE), per_minute - 1)
    allowed = per_minute if worker else per_minute - reserve
    interval = 60.0 / per_minute
    return _Charge(PREFIX + "host:" + fold(host), interval, (allowed - 1) * interval, 60.0, units=units)


def _agent_charge(agent_id: str, worker: bool, units: int) -> _Charge:
    per_hour = dial(AGENT_PER_HOUR)
    interval = 3600.0 / per_hour
    return _Charge(PREFIX + "agent:" + agent_id, interval, (per_hour - 1) * interval, 3600.0, force=worker,
                   units=units)


def _first_sight_charge(key: str) -> _Charge:
    seconds = float(dial(FIRST_SIGHT_SECONDS))
    return _Charge(PREFIX + "first:" + key, seconds, 0.0, seconds)


async def spend(host: str, units: int = 1) -> None:
    """Before `units` requests to `host`. Raises StoreCheckRateLimited; returns when they may go out. The first
    request after `need_first_sight` also charges the host's first-sight bucket, in the same all-or-none take."""
    if type(units) is not int or units < 1:
        raise ValueError("units")
    current = scope.get()
    worker = bool(current and current.worker)
    key = fold(host)
    charges = [_host_charge(host, worker, units)]
    if current is not None and current.agent_id:
        charges.append(_agent_charge(current.agent_id, worker, units))
    first = current is not None and key in current.pending and key not in current.first_sight
    if first:
        charges.append(_first_sight_charge(key))
    await _take(charges)
    if first:
        current.first_sight.add(key)


def need_first_sight(host: str) -> None:
    """The caller holds no live verdict for `host`: this scope's next request to it is a first-sight check. No
    I/O. Outside a scope it does nothing (only the routes and the worker open scopes)."""
    current = scope.get()
    if current is not None and not current.worker:
        current.pending.add(fold(host))


def took_first_sight(host: str) -> bool:
    current = scope.get()
    return bool(current is not None and fold(host) in current.first_sight)

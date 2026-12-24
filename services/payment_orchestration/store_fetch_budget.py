"""One outbound budget for every store read and post the AgenPaz product-link lanes make, shared by web and worker.

WHAT IT LIMITS. Separate counters, each a GCRA bucket (a reserved "next free" instant, no stored burst beyond its
tolerance), held in the database so every web and worker instance shares them:
  * FIRST SIGHT, per store host (www folded): at most one first-sight check of a store we hold no live verdict
    for, per `AGENPAZ_STORE_FIRST_SIGHT_SECONDS` (default 600). `agenpaz_eligibility.clear` (web only, never the
    worker) marks the host as needing one (`need_first_sight`); it is charged with the FIRST store request the
    same scope then makes to that host, so a path that reads no store (an indexed item) spends none;
  * REQUESTS, per store host: at most `AGENPAZ_STORE_HOST_PER_MINUTE` (default 12) store requests a minute,
    web and worker together (the shared host bucket). THE WORKER'S RESERVE IS A RATE, NOT A BURST: the web is
    also charged to a web-only bucket of its own at `per_minute - AGENPAZ_STORE_HOST_WORKER_RESERVE` (default
    reserve 4) a minute, so however long previews run at full rate, `reserve` requests a minute of the shared
    bucket stay free for purchases the buyer already approved (a guest cart's 6 included);
  * FETCHES, per agent: at most `AGENPAZ_STORE_AGENT_PER_HOUR` (default 120) store requests an hour on an
    agent's web calls. The worker's requests for that agent's purchases are COUNTED against it (charged
    without the check): a purchase already admitted is never refused for its agent's hourly count;
  * FIRST SIGHTS, per agent: at most `AGENPAZ_STORE_AGENT_FIRST_SIGHTS_PER_HOUR` (default 30) first-sight
    checks an hour, so one agent cannot lock many stores' first-sight slots.

BROWSING. Reads and optional catalog comparisons have separate agent counters. Both still pay the shared
host and web limits. Their combined share leaves native verification capacity, even during sustained browsing.
At a host without a verdict, product reads (across every agent) have a first-sight bucket of their own: they may
burst to `AGENPAZ_STORE_READ_FIRST_BURST` (default 3) back to back and refill one per
`AGENPAZ_STORE_READ_FIRST_SECONDS` (unset: `AGENPAZ_STORE_FIRST_SIGHT_SECONDS`). The purchase first-sight rule and
worker reserve do not change, whatever these two dials say.

A FIRST SIGHT IS KEPT ONLY WHEN THE STORE ANSWERED. Charged with the request, it is given back
(`refund_first_sight`) when the request failed on our side before the store sent any answer (no connection, our
timeout before its headers): the store's slot is not locked by our own failure.

WHERE THE COUNTERS LIVE. Rows of `crawl_egress_pacer` (migration 251, db/crawl_egress_pacer), the table the
crawl's Shopify-edge pacer already keeps its shared schedule in, under bucket names of their own
(`store_check:first:<host>`, `store_check:host:<host>`, `store_check:agent:<agent>`). The edge pacer reads and
writes only its own bucket ("shopify_edge") by primary key, so these rows never touch it. No migration.

A REFUSAL is `StoreCheckRateLimited` (a PurchaseRefused, reason `store_check_rate_limited`) carrying
`retry_after` whole seconds; the routes answer 429 with a Retry-After header (routes/agent_commerce_reap._refused).
Nothing is fetched after a refusal. The counters a refused take would have charged are left as they were: all
of one take's buckets are charged in one transaction, or none. A take slower than `TAKE_TIMEOUT_SECONDS` is a
refusal too (a retry, never the store's or the item's fault); the callers charge BEFORE their own read timeout.

UNCOUNTABLE IS REFUSED. A database error, or a missing table, refuses (retry after 30 s) and logs; it never
lets a request out unmetered.

THE CALLER'S SCOPE. Which agent, and whether this is the worker, come from `scope` (a ContextVar) set at the
route and worker step entries. A fetch with no scope is charged to its host only, with the web's limit.

ONE AT A TIME. A worker that steps several purchases at once asks for it (`one_at_a_time`): its requests to one store
then wait for each other (`turn`), because a store that takes them one by one may refuse two that arrive together. The
wait is nobody's fault: whoever times several requests together takes the turn first, around them all.

A ROW THAT LOOKS POISONED HEALS. A "next free" instant further out than the heal horizon (twice the bucket's
whole window, and never less than its tolerance plus the largest charge) restarts at now instead of refusing for
hours. A charge made without the check (the worker's, on its agent) never fills a row past that horizon (it is
capped just inside it): however many purchases the worker runs, the agent's hour is never reset by them.
"""
from __future__ import annotations

import asyncio
import contextvars
from contextlib import asynccontextmanager, contextmanager
import logging
import math
import os
import weakref
from dataclasses import dataclass, field
from typing import Any, Optional

from db.database import IS_POSTGRES, database
from services.reap_agentic_purchase import PurchaseRefused

logger = logging.getLogger(__name__)

REASON = "store_check_rate_limited"
PREFIX = "store_check:"
DB_FAILURE_RETRY_SECONDS = 30
#: The largest one take may be (a guest cart, a2a_rail_worker.GUEST_CART_REQUESTS). Every bucket's heal horizon is at
#: least its tolerance plus this many units, so a whole cart never reads as a poisoned row.
LARGEST_UNITS = 6
TAKE_TIMEOUT_SECONDS = 2.0

FIRST_SIGHT_SECONDS = "AGENPAZ_STORE_FIRST_SIGHT_SECONDS"
HOST_PER_MINUTE = "AGENPAZ_STORE_HOST_PER_MINUTE"
HOST_WORKER_RESERVE = "AGENPAZ_STORE_HOST_WORKER_RESERVE"
AGENT_PER_HOUR = "AGENPAZ_STORE_AGENT_PER_HOUR"
AGENT_FIRST_SIGHTS_PER_HOUR = "AGENPAZ_STORE_AGENT_FIRST_SIGHTS_PER_HOUR"
READ_FIRST_SECONDS = "AGENPAZ_STORE_READ_FIRST_SECONDS"
READ_FIRST_BURST = "AGENPAZ_STORE_READ_FIRST_BURST"

#: name -> (default, lowest, highest). Zero, negative, NaN or unparsable is a typo: the default, logged. A default
#: of None is the value of the dial `_FALLBACK` names for it.
_DIALS = {
    FIRST_SIGHT_SECONDS: (600, 60, 86400),
    HOST_PER_MINUTE: (12, 1, 120),
    HOST_WORKER_RESERVE: (4, 0, 119),
    AGENT_PER_HOUR: (120, 1, 10000),
    AGENT_FIRST_SIGHTS_PER_HOUR: (30, 1, 1000),
    READ_FIRST_SECONDS: (None, 1, 86400),
    READ_FIRST_BURST: (3, 1, 120),
}
_FALLBACK = {READ_FIRST_SECONDS: FIRST_SIGHT_SECONDS}


class StoreCheckRateLimited(PurchaseRefused):
    def __init__(self, retry_after: int, detail: str = "") -> None:
        super().__init__(REASON, detail)
        self.retry_after = max(1, int(retry_after))


class DiagnosticCapacity(StoreCheckRateLimited):
    """Only an exhausted optional probe may be skipped. Database failures still refuse."""


@dataclass
class Scope:
    agent_id: Optional[str] = None
    worker: bool = False
    product_read: bool = False
    diagnostic: bool = False
    promotion: bool = False
    spare: bool = False  # an optional request that only a mostly idle store's budget may serve
    pending: set = field(default_factory=set)  # hosts whose next request is a first sight
    first_sight: set = field(default_factory=set)  # hosts this scope charged a first sight for
    one_at_a_time: bool = False  # its requests to a store wait for the other such scopes' (`turn`)
    turns: set = field(default_factory=set)  # hosts whose turn this scope has


scope: contextvars.ContextVar[Optional[Scope]] = contextvars.ContextVar("store_fetch_budget_scope", default=None)


def enter(agent_id: Optional[str], *, worker: bool = False, product_read: bool = False,
          one_at_a_time: bool = False) -> contextvars.Token:
    """Name the caller for every fetch that follows in this context. No I/O."""
    return scope.set(Scope(str(agent_id) if agent_id else None, worker, product_read, one_at_a_time=one_at_a_time))


#: host -> its turn, while a scope holds or waits for it.
_TURNS: "weakref.WeakValueDictionary[str, asyncio.Lock]" = weakref.WeakValueDictionary()


@asynccontextmanager
async def turn(host: str):
    """This process's turn at `host`, for a scope that asked for one at a time. Every other caller, and a scope that has
    the turn already, goes straight on. `metered` takes it before a request is charged and timed: a wait for it is neither.
    A caller with a clock of its own over several requests takes it before that clock starts (the worker's seller check,
    shopify_link_evidence.worker_seller_cause; the guest cart, a2a_rail)."""
    current, key = scope.get(), fold(host)
    if current is None or not current.one_at_a_time or key in current.turns:
        yield
        return
    lock = _TURNS.get(key)
    if lock is None:
        lock = _TURNS[key] = asyncio.Lock()
    async with lock:
        current.turns.add(key)
        try:
            yield
        finally:
            current.turns.discard(key)


@contextmanager
def catalog_comparison():
    """Isolate purchase diagnostics, leaving the native request's pending first sight intact."""
    parent = scope.get()
    if parent and (parent.worker or parent.product_read):
        raise ValueError("purchase comparison outside web preview")
    token = scope.set(Scope(parent.agent_id if parent else None, diagnostic=True))
    try:
        yield
    finally:
        scope.reset(token)


@contextmanager
def promotion_comparison():
    """Optional page hints share the catalog diagnostic allowance, including on an admitted product read."""
    parent = scope.get()
    if not parent or not parent.agent_id or parent.worker or parent.diagnostic:
        raise ValueError("outside a web preview")
    token = scope.set(Scope(parent.agent_id, diagnostic=True, promotion=True))
    try:
        yield
    finally:
        scope.reset(token)


@contextmanager
def cart_comparison(agent_id: str):
    """The preview's optional cart (cart_check): the comparison allowance, and little more than half of its burst. That
    leaves room for what one preview already asks (an option list or a catalog, the item, its page), and repeated
    previews of a store lose the cart before they lose an answer. Entered in a context of its own."""
    token = scope.set(Scope(str(agent_id), diagnostic=True, spare=True))
    try:
        yield
    finally:
        scope.reset(token)


def _lane():
    current = scope.get()
    if not current or current.worker:
        return ""
    return "read_" if current.product_read else ("ucp_" if current.diagnostic else "")


def leave(token: contextvars.Token) -> None:
    scope.reset(token)


def dial(name: str) -> int:
    default, low, high = _DIALS[name]
    if default is None:
        default = dial(_FALLBACK[name])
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
# A charge made without the check (the worker's, on its agent) counts, never refused, and never pushes the row past
# its heal horizon: a row a force charge filled stays refused until it drains, never reads as poisoned and resets.
_TAKE_FORCE = """
    INSERT INTO crawl_egress_pacer AS p (bucket, next_free_epoch, leases, updated_at)
    VALUES (:bucket, {now} + {least}(CAST(:span AS DOUBLE PRECISION), CAST(:cap AS DOUBLE PRECISION)), 1,
            CURRENT_TIMESTAMP)
    ON CONFLICT (bucket) DO UPDATE
       SET next_free_epoch = {least}({base} + CAST(:span AS DOUBLE PRECISION), {now} + CAST(:cap AS DOUBLE PRECISION)),
           leases = p.leases + 1,
           updated_at = CURRENT_TIMESTAMP
    RETURNING next_free_epoch
    """
_CHECK = "WHERE {base} + CAST(:span AS DOUBLE PRECISION) - {now} <= CAST(:limit AS DOUBLE PRECISION)"
_READ = "SELECT next_free_epoch, {now} AS db_now FROM crawl_egress_pacer WHERE bucket = :bucket"


def _sql(template: str, *, checked: bool = True) -> str:
    now, greatest, least = (_NOW_PG, "GREATEST", "LEAST") if IS_POSTGRES else (_NOW_SQLITE, "MAX", "MIN")
    base = _BASE.format(now=now, greatest=greatest)
    where = _CHECK.format(base=base, now=now) if checked else ""
    return template.format(now=now, base=base, where=where, least=least)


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
                params = {"bucket": charge.bucket, "span": span, "heal": _heal(charge)}
                if charge.force:
                    params["cap"] = _heal(charge) - charge.interval
                    await db.fetch_one(_sql(_TAKE_FORCE, checked=False), params)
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
        if _lane() == "ucp_":
            raise DiagnosticCapacity(1)
        raise StoreCheckRateLimited(math.ceil(await _longest_wait(charges, db, refused)))


async def _longest_wait(charges: list[_Charge], db: Any, first: float) -> float:
    """After a refusal (rolled back): the wait until EVERY bucket of the take would admit it, so a Retry-After is
    not answered by another refusal. The first refusal's wait when the buckets cannot be read."""
    longest = first
    try:
        for charge in charges:
            if charge.force:
                continue
            state = await db.fetch_one(_sql(_READ), {"bucket": charge.bucket})
            if state is None:
                continue
            span = charge.interval * charge.units
            ahead = max(0.0, float(state["next_free_epoch"]) - float(state["db_now"]))
            if ahead > _heal(charge):
                continue  # this row heals at the next take
            longest = max(longest, ahead + span - max(charge.tolerance + charge.interval, span))
    except Exception as exc:  # noqa: BLE001 - the first refusal's wait stands
        logger.warning("store_fetch_budget: retry not widened error_type=%s", type(exc).__name__)
    return max(1.0, longest)


class _Rollback(Exception):
    pass


def _heal(charge: _Charge) -> float:
    """How far ahead a bucket's next free instant may be before the row reads as poisoned: twice its window, and
    never less than its tolerance plus the largest take (a whole guest cart) and one unit."""
    return max(2 * charge.window, charge.tolerance + (LARGEST_UNITS + 1) * charge.interval)


def _host_charges(host: str, worker: bool, units: int) -> list[_Charge]:
    """The shared host bucket (web and worker, `per_minute`), and for the web its own bucket at the web's rate
    (`per_minute - reserve`): the worker's reserve holds however long the web runs at its full rate."""
    per_minute = dial(HOST_PER_MINUTE)
    reserve = min(dial(HOST_WORKER_RESERVE), per_minute - 1)
    interval = 60.0 / per_minute
    allowed = per_minute if worker else per_minute - reserve
    # On the shared bucket the web stops `reserve` units short of its burst; its own bucket caps its rate.
    shared = _Charge(PREFIX + "host:" + fold(host), interval, (allowed - 1) * interval, 60.0, units=units)
    if worker:
        return [shared]
    web_interval = 60.0 / allowed
    if not _lane():
        return [shared, _Charge(PREFIX + "web:" + fold(host), web_interval,
                                (allowed - 1) * web_interval, 60.0, units=units)]
    # Constrain the burst on the shared rows AND the sustained rate on a
    # browsing-only row. Do not reserve by giving web extra host capacity.
    # With just one web slot no split is possible. Leave it available
    # for a real read or a purchase and skip comparisons entirely.
    share = max(1, allowed - max(1, allowed // 3))
    if allowed == 1 and _lane() == "ucp_":
        raise DiagnosticCapacity(60)
    if units > share:
        if _lane() == "ucp_":
            raise DiagnosticCapacity(60)
        raise StoreCheckRateLimited(60)
    browse_interval = 60.0 / share
    burst = min(share, share // 2 + 1) if scope.get().spare else share
    return [_Charge(PREFIX + "host:" + fold(host), interval, (burst - 1) * interval, 60.0, units=units),
            _Charge(PREFIX + "web:" + fold(host), web_interval, (burst - 1) * web_interval, 60.0, units=units),
            _Charge(PREFIX + "browse:" + fold(host), browse_interval, (burst - 1) * browse_interval,
                    60.0, units=units)]


def _agent_charge(agent_id: str, worker: bool, units: int) -> _Charge:
    per_hour = dial(AGENT_PER_HOUR)
    interval = 3600.0 / per_hour
    return _Charge(PREFIX + _lane() + "agent:" + agent_id, interval, (per_hour - 1) * interval, 3600.0, force=worker,
                   units=units)


def _first_sight_charge(key: str) -> _Charge:
    # A catalog lookup must not consume the following checkout verification slot.
    lane = _lane()
    if lane == "read_":
        seconds = float(dial(READ_FIRST_SECONDS))
        return _Charge(PREFIX + lane + "first:" + key, seconds, (dial(READ_FIRST_BURST) - 1) * seconds, seconds)
    seconds = float(dial(FIRST_SIGHT_SECONDS))
    return _Charge(PREFIX + lane + "first:" + key, seconds, 0.0, seconds)


def _agent_first_sight_charge(agent_id: str) -> _Charge:
    per_hour = dial(AGENT_FIRST_SIGHTS_PER_HOUR)
    interval = 3600.0 / per_hour
    return _Charge(PREFIX + _lane() + "agentfirst:" + agent_id, interval, (per_hour - 1) * interval, 3600.0)


async def spend(host: str, units: int = 1) -> None:
    """Before `units` requests to `host`. Raises StoreCheckRateLimited; returns when they may go out. The first
    request after `need_first_sight` also charges the host's first-sight bucket, in the same all-or-none take."""
    if type(units) is not int or not 1 <= units <= LARGEST_UNITS:
        raise ValueError("units")
    current = scope.get()
    worker = bool(current and current.worker)
    key = fold(host)
    charges = _host_charges(host, worker, units)
    if current is not None and current.agent_id:
        charges.append(_agent_charge(current.agent_id, worker, units))
    first = current is not None and key in current.pending and key not in current.first_sight
    if first:
        charges.append(_first_sight_charge(key))
        if current.agent_id:
            charges.append(_agent_first_sight_charge(current.agent_id))
    try:
        await asyncio.wait_for(_take(charges), timeout=TAKE_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        logger.error("store_fetch_budget: budget take timed out; refused")
        raise StoreCheckRateLimited(DB_FAILURE_RETRY_SECONDS, "budget_slow") from None
    if first:
        current.first_sight.add(key)


_REFUND = """UPDATE crawl_egress_pacer SET next_free_epoch = next_free_epoch - CAST(:span AS DOUBLE PRECISION),
                                    updated_at = CURRENT_TIMESTAMP
              WHERE bucket = :bucket"""


async def refund_first_sight(host: str) -> None:
    """The request this scope charged a first sight with failed on OUR side before the store answered: give the
    store's first-sight slot (and the agent's first-sight count) back, and leave the host pending so the next
    request is the first sight. Nothing when no first sight was charged. Never raises."""
    current = scope.get()
    key = fold(host)
    if current is None or key not in current.first_sight:
        return
    current.first_sight.discard(key)
    charges = [_first_sight_charge(key)]
    if current.agent_id:
        charges.append(_agent_first_sight_charge(current.agent_id))
    try:
        async with database.transaction():
            for charge in charges:
                await database.execute(_REFUND, {"bucket": charge.bucket, "span": charge.interval})
    except Exception as exc:  # noqa: BLE001 - a lost refund only delays the store's next first sight
        logger.warning("store_fetch_budget: first sight not refunded error_type=%s", type(exc).__name__)


async def metered(host: str, read: Any, timeout: float, units: int = 1) -> Any:
    """Charge `units` requests to `host`, THEN run `read(answered)` within `timeout`: a slow budget is a 429 retry,
    never the read's timeout. `read` calls `answered()` once the store sent any answer (its status line); when it
    fails before that, a first sight THIS request charged is refunded (`refund_first_sight`). One that an earlier
    request of this scope charged stays: the store answered that request."""
    async with turn(host):
        return await _metered(host, read, timeout, units)


async def _metered(host: str, read: Any, timeout: float, units: int) -> Any:
    current = scope.get()
    earlier = current is not None and fold(host) in current.first_sight
    await spend(host, units)
    seen: list = []
    try:
        return await asyncio.wait_for(read(lambda: seen.append(True)), timeout=timeout)
    except BaseException:
        if not seen and not earlier:
            await refund_first_sight(host)
        raise


def need_first_sight(host: str) -> None:
    """The caller holds no live verdict for `host`: this scope's next request to it is a first-sight check. No
    I/O. Outside a scope it does nothing (only the routes and the worker open scopes)."""
    current = scope.get()
    if current is not None and not current.worker:
        current.pending.add(fold(host))


def took_first_sight(host: str) -> bool:
    current = scope.get()
    return bool(current is not None and fold(host) in current.first_sight)

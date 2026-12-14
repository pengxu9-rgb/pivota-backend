"""READ-ONLY flag-off and flag-on counts for INDEX_ELIGIBLE_RECALL (ADR-033 phase 1, P10).

What the flag changes, whichever way it is set where this runs (it is on in prod web today, so this
measures what the lane adds and displaces now, and what turning it off would take away). The flag turns on the OFFER-FREE citable lane (citation-only rows, never buyable). It reaches only
surfaces that do not run in strict serving mode:
  * citation_search  /agent/v1/citation/search: empty with the flag off; the lane's rows with it on.
  * pivot_query      /v1/pivot/query at the request defaults (limit 20, external fallback on).
  * agent_search     the backend agent search when the caller names NO commerce surface: the same
                     search at agent search's own limit and switches (canonical_sig mode off). The
                     gateway always names one, so gateway traffic stays strict and is not measured.
For each query this runs every surface with the flag off, then on, in the SAME image and the same
read-only transaction, and reports per surface: rows the lane adds, buyable items the added rows push
out of the returned page (the merge cuts to the limit after sorting), lane failures (the search
swallows them, so they are counted from its log line) and the time each call took.

Writes nothing: every pooled connection is opened with default_transaction_read_only=on, and the
work runs in one READ ONLY transaction, each call in its own savepoint. The statement timeout is
the pool's own, from DB_STATEMENT_TIMEOUT_SECONDS: pass the web service's value so the lane is timed
under the ceiling it would serve under. For the same reason mount web's CITABLE_TOKEN_MATCH and
PIVOT_CANONICAL_TOKEN_MATCH the way web mounts them (secret references): the run never prints an
environment value, only whether each is set.

It runs as an INLINE program on the current image (main):
  ENV_VARS=PIVOTA_ENV=staging,EXPECT_DB=<the database name>,DB_STATEMENT_TIMEOUT_SECONDS=<web's>,DB_COMMAND_TIMEOUT_SECONDS=600 \\
    bash scripts/ops/run_oneoff_job.sh -c "$(cat scripts/ops/index_eligible_recall_counts.py)"
Staging first, then production (pg CPU gate first). RECALL_COUNT_QUERIES, optional, is a
semicolon-separated list (at most 50); unset means the generic list below. No at-sign anywhere in
this file: run_oneoff_job.sh picks its --args delimiter from a fixed set.

Output: `GATE_OPEN {json}` only once every precondition holds (staging or production env, the
expected database, a statement timeout, read-only pooled connections and transaction), then one
`QUERY {json}` line per query, one `SUMMARY {json}` line and `DONE`. A failed precondition prints
`GATE_CLOSED <reason>` and exits 3 before any search runs. Exit 4 when any call raised.
"""

import asyncio
import contextvars
import json
import logging
import os
import sys
import time

# `python scripts/ops/<this>.py` puts scripts/ops/ on sys.path, and `python -c` has no __file__.
# /app is the image's repo root.
try:
    _REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
except NameError:
    _REPO_ROOT = "/app"
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

FLAG = "INDEX_ELIGIBLE_RECALL"
ALLOWED_ENVS = ("staging", "production")
MAX_QUERIES = 50
MAX_QUERY_CHARS = 200
#: Generic shopping words only: no store, brand or person (both repos are public).
DEFAULT_QUERIES = (
    "moisturizer", "sunscreen", "shampoo", "lipstick", "perfume", "face serum",
    "running shoes", "backpack", "headphones", "coffee beans", "yoga mat", "scented candle",
)
SURFACES = ("citation_search", "pivot_query", "agent_search")
#: Switches the searches read. Reported as set or not, never by value.
TOKEN_MATCH_ENVS = ("CITABLE_TOKEN_MATCH", "PIVOT_CANONICAL_TOKEN_MATCH")
#: The search logs this, and returns no citable rows, when the lane raises.
LANE_FAILED = "pivot_citable_lane_failed"


class GateClosed(Exception):
    pass


def parse_queries(raw):
    """`RECALL_COUNT_QUERIES`: split on ';', trimmed, blanks and repeats dropped, at most 50. A query
    over 200 characters is refused, not cut. Unset or blank: the generic list."""
    if raw is None or not str(raw).strip():
        return list(DEFAULT_QUERIES)
    out = []
    for part in str(raw).split(";"):
        q = part.strip()
        if not q or q in out:
            continue
        if len(q) > MAX_QUERY_CHARS:
            raise GateClosed("a query is over %d characters" % MAX_QUERY_CHARS)
        out.append(q)
    if not out:
        return list(DEFAULT_QUERIES)
    if len(out) > MAX_QUERIES:
        raise GateClosed("more than %d queries" % MAX_QUERIES)
    return out


def is_citable(item):
    return (getattr(item, "match_explanation", None) or {}).get("lane") == "citable_canonical"


def item_key(item):
    expl = getattr(item, "match_explanation", None) or {}
    product = getattr(item, "product", None)
    return (
        str(getattr(product, "product_key", None) or "").strip()
        or str(expl.get("content_key") or "").strip()
        or None
    )


def compare_pages(off_items, on_items):
    """What the flag changed in one returned page. `buyable_displaced`: buyable items in the flag-off
    page that the flag-on page no longer has (keys compared; an item with no key is counted by
    position only through the totals)."""
    off_buyable = [i for i in off_items if not is_citable(i)]
    on_buyable = [i for i in on_items if not is_citable(i)]
    on_keys = {item_key(i) for i in on_buyable} - {None}
    return {
        "off_total": len(off_items),
        "on_total": len(on_items),
        "off_citable": sum(1 for i in off_items if is_citable(i)),
        "on_citable": sum(1 for i in on_items if is_citable(i)),
        "off_buyable": len(off_buyable),
        "on_buyable": len(on_buyable),
        "buyable_displaced": sum(1 for i in off_buyable if item_key(i) is not None and item_key(i) not in on_keys),
    }


def percentile(values, pct):
    """Nearest rank. None for no values."""
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    rank = max(1, -(-pct * len(vals) // 100))
    return vals[int(rank) - 1]


def summarize(per_query):
    summary = {}
    for surface in SURFACES:
        rows = [q[surface] for q in per_query if surface in q]
        off_ms = [r.get("off_ms") for r in rows]
        on_ms = [r.get("on_ms") for r in rows]
        summary[surface] = {
            "queries": len(rows),
            "queries_with_citable": sum(1 for r in rows if (r.get("on_citable") or 0) > 0),
            "citable_total": sum(r.get("on_citable") or 0 for r in rows),
            "buyable_displaced_total": sum(r.get("buyable_displaced") or 0 for r in rows),
            "queries_with_displacement": sum(1 for r in rows if (r.get("buyable_displaced") or 0) > 0),
            "lane_failures": sum(r.get("lane_failures") or 0 for r in rows),
            "errors": sum(1 for r in rows if r.get("error")),
            "off_ms": {"p50": percentile(off_ms, 50), "p95": percentile(off_ms, 95), "max": percentile(off_ms, 100)},
            "on_ms": {"p50": percentile(on_ms, 50), "p95": percentile(on_ms, 95), "max": percentile(on_ms, 100)},
        }
    return summary


class _LaneFailures(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.count = 0

    def emit(self, record):
        if record.getMessage() == LANE_FAILED:
            self.count += 1


def _set_flag(on):
    os.environ[FLAG] = "1" if on else "0"


def check_env():
    """Every precondition that needs no database. Returns (env, expected database name)."""
    env = (os.getenv("PIVOTA_ENV") or "").strip()
    if env not in ALLOWED_ENVS:
        raise GateClosed("PIVOTA_ENV is not staging or production")
    expect_db = (os.getenv("EXPECT_DB") or "").strip()
    if not expect_db:
        raise GateClosed("EXPECT_DB unset: name the database this run must read")
    url = (os.getenv("DATABASE_URL") or "").strip()
    if not url.startswith(("postgresql", "postgres://")):
        raise GateClosed("DATABASE_URL is not a Postgres URL")
    try:
        timeout_s = float(os.getenv("DB_STATEMENT_TIMEOUT_SECONDS") or 0)
    except ValueError:
        timeout_s = 0
    if timeout_s <= 0:
        raise GateClosed("DB_STATEMENT_TIMEOUT_SECONDS unset: refusing to run without a statement timeout")
    return env, expect_db


def make_pool_read_only(database):
    """Every connection the pool opens starts with default_transaction_read_only=on: a module that
    takes its own connection outside this run's transaction cannot write either."""
    options = getattr(getattr(database, "_backend", None), "_options", None)
    if not isinstance(options, dict):
        raise GateClosed("the database library changed: no backend options to make read-only")
    settings = dict(options.get("server_settings") or {})
    settings["default_transaction_read_only"] = "on"
    options["server_settings"] = settings


async def _timed(database, call):
    """One call in its own savepoint. Returns (result, ms, error).

    A call that RAISES is an error (recorded, never raised: one bad query does not end the run). A
    call that answers although a statement inside it failed (the search swallows its lane's failure,
    a statement timeout included) leaves the savepoint aborted: its answer is kept, as serving, which
    runs each statement on its own, would serve it. Every savepoint is rolled back."""
    savepoint = database.transaction()
    await savepoint.start()
    started = time.perf_counter()
    try:
        result = await call()
    except Exception as exc:
        await savepoint.rollback()
        return None, round((time.perf_counter() - started) * 1000.0, 1), type(exc).__name__
    ms = round((time.perf_counter() - started) * 1000.0, 1)
    await savepoint.rollback()  # read-only, so nothing to keep; and it is the one end an aborted savepoint takes
    return result, ms, None


async def measure_query(database, query, *, agent_limit, agent_include_external, agent_include_incentives):
    from models.catalog import PivotQueryRequest
    from services import pivot_query_service as pqs

    out = {"query": query}
    handler = _LaneFailures()
    pqs_logger = logging.getLogger(pqs.__name__)
    pqs_logger.addHandler(handler)
    try:
        # citation_search: the route returns nothing with the flag off and runs no SQL.
        _set_flag(True)
        rows, ms, err = await _timed(
            database, lambda: pqs._fetch_citable_canonical_rows(query=query, merchant_id=None, limit=20))
        out["citation_search"] = {"off_total": 0, "on_total": len(rows or []), "on_citable": len(rows or []),
                                  "buyable_displaced": 0, "off_ms": 0.0, "on_ms": ms, "error": err,
                                  "lane_failures": 0}

        shapes = {
            "pivot_query": dict(query=query),
            "agent_search": dict(query=query, limit=agent_limit, include_external=agent_include_external,
                                 include_incentives=agent_include_incentives, strict_serving_mode=False),
        }
        for surface, kwargs in shapes.items():
            _set_flag(False)
            off, off_ms, off_err = await _timed(database, lambda: pqs.search_pivot_catalog(PivotQueryRequest(**kwargs)))
            _set_flag(True)
            before = handler.count
            on, on_ms, on_err = await _timed(database, lambda: pqs.search_pivot_catalog(PivotQueryRequest(**kwargs)))
            row = compare_pages(off.items if off else [], on.items if on else [])
            row.update(off_ms=off_ms, on_ms=on_ms, error=off_err or on_err, lane_failures=handler.count - before)
            out[surface] = row
    finally:
        pqs_logger.removeHandler(handler)
    return out


async def run(database, queries, *, env, expect_db, emit=print):
    from routes.agent_shop_gateway import (
        PIVOT_MULTI_LIMIT_MULTIPLIER,
        PIVOT_MULTI_SERVE_INCLUDE_EXTERNAL,
        PIVOT_MULTI_SERVE_INCLUDE_INCENTIVES,
    )

    # Agent search's own page: limit 20, page 1, times its multiplier, at most 100.
    agent_limit = min(max(20 * PIVOT_MULTI_LIMIT_MULTIPLIER, 20), 100)
    original = os.environ.get(FLAG)
    tx = database.transaction(readonly=True)
    await tx.start()
    try:
        if await database.fetch_val("SHOW transaction_read_only") != "on":
            raise GateClosed("transaction is not read-only")
        db_name = await database.fetch_val("SELECT current_database()")
        if db_name != expect_db:
            raise GateClosed("connected database is not EXPECT_DB")
        # A connection outside this transaction must be read-only too. `databases` keeps the task's
        # connection in a ContextVar that a child task COPIES, so the check runs in an empty context:
        # that takes a different pooled connection, not this transaction's.
        outside = asyncio.create_task(database.fetch_val("SHOW transaction_read_only"), context=contextvars.Context())
        if await outside != "on":
            raise GateClosed("pooled connections are not read-only")
        emit("GATE_OPEN " + json.dumps({
            "env": env, "db": db_name, "queries": len(queries),
            # Whether set, never the value: these may be mounted from Secret Manager.
            **{name.lower() + "_set": bool((os.getenv(name) or "").strip()) for name in TOKEN_MATCH_ENVS},
            "statement_timeout": await database.fetch_val("SHOW statement_timeout"),
            "agent_limit": agent_limit, "agent_include_external": bool(PIVOT_MULTI_SERVE_INCLUDE_EXTERNAL),
        }, sort_keys=True), flush=True)
        per_query = []
        for q in queries:
            row = await measure_query(
                database, q, agent_limit=agent_limit,
                agent_include_external=bool(PIVOT_MULTI_SERVE_INCLUDE_EXTERNAL),
                agent_include_incentives=bool(PIVOT_MULTI_SERVE_INCLUDE_INCENTIVES))
            per_query.append(row)
            emit("QUERY " + json.dumps(row, sort_keys=True), flush=True)
        summary = summarize(per_query)
        emit("SUMMARY " + json.dumps(summary, sort_keys=True), flush=True)
        emit("DONE", flush=True)
        return summary
    finally:
        await tx.rollback()
        if original is None:
            os.environ.pop(FLAG, None)
        else:
            os.environ[FLAG] = original


async def main():
    try:
        env, expect_db = check_env()
        queries = parse_queries(os.getenv("RECALL_COUNT_QUERIES"))
    except GateClosed as closed:
        print("GATE_CLOSED " + str(closed), flush=True)
        return 3
    from db.database import database

    try:
        make_pool_read_only(database)
    except GateClosed as closed:
        print("GATE_CLOSED " + str(closed), flush=True)
        return 3
    await database.connect()
    try:
        summary = await run(database, queries, env=env, expect_db=expect_db)
    except GateClosed as closed:
        print("GATE_CLOSED " + str(closed), flush=True)
        return 3
    finally:
        await database.disconnect()
    return 4 if any(s["errors"] for s in summary.values()) else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

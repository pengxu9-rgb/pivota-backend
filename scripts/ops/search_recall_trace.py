"""Name the step inside the backend search that lost a known product.

The gateway's scripts/recall-trace names the stage that lost each product. For the ones missing from
this backend's answer, this script replays the same request through the real POST
/agent/v2/products/search route, in this process, and watches the product through it. The search code
is unchanged. Only the database can be reached, so no merchant store is called.

    python scripts/ops/search_recall_trace.py --set set.jsonl --rows rows.jsonl --out backend.jsonl

DATABASE_URL must name a role that can only read, and the script stops if the role can write. Every
session is also opened read-only, but a statement can turn that off, so it is only the second line.

--rows is the gateway tracer's output; only the products it found missing from this backend's answer
are replayed, and only requests made to the route above. The rest are counted under "skipped".
--override changes a request field, to compare two settings: --override '{"fast_mode": true}'.
Search flags come from the environment, so run it with the service's own.

--out holds queries and product ids: keep it private. Only counts are printed. The exit code is 1 when
any search failed or none ran.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import re
import socket
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI, HTTPException, Request

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

STAGES = {
    "returned": "Returned on replay, so the first miss came from timing or a cache",
    "error": "The search, or a read inside it, failed",
    "timeout": "A read ran out of time or a source was down",
    "outside_batch": "Matched, but outside the batch that was read",
    "too_deep": "Not among the first 5,000 matches; whether it matches was not checked",
    "held_back": "Matches, but a serving rule such as its currency keeps it out",
    "no_match": "A listing that no recall query matches",
    "not_recalled": "Not read; the reason could not be checked",
    "not_searched": "No listing or connected store was read",
    "build": "Read, then dropped while its search card was built",
    "load_filter": "Built, then dropped before ranking",
    "ranking": "Loaded, then filtered out or ranked below the page",
    "inconclusive": "Missed while our own guard was refusing something search asked for",
}
DEEP = 5000
ROUTE = "/agent/v2/products/search"
STATEMENT_MS = 20_000  # the server ends any statement after this, whatever holds it up
POOL_MAX = 5
INCOMPLETE = ("query_timeout", "deadline_exhausted", "pool_exhausted", "source_unavailable", "title_probe_timeout")
ID_FIELDS = ("id", "product_id", "external_product_id", "external_seed_id", "platform_product_id",
             "source_product_id", "attached_product_key", "product_key", "pivota_signature_id", "content_key")
URL_FIELDS = ("canonical_url", "destination_url", "url", "product_url", "external_redirect_url")


def page_of(value: Any) -> str:
    """The page, without query, fragment, www or a trailing slash."""
    try:
        parts = urlsplit(str(value))
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    return (host[4:] if host.startswith("www.") else host) + parts.path.rstrip("/") if host else ""


def matcher(product: Dict[str, Any]) -> Callable[[Any], bool]:
    ids = {str(v).strip() for v in product.get("ids") or [] if v}
    pages = {p for p in map(page_of, product.get("urls") or []) if "/" in p}
    if not ids and not pages:
        raise ValueError("a known product needs an id or a page address")

    def is_it(row: Any) -> bool:
        get = row.get if isinstance(row, dict) else lambda name: getattr(row, name, None)
        ref = get("product_ref")
        if isinstance(ref, dict) and is_it(ref):
            return True
        return any(str(get(f) or "").strip() in ids for f in ID_FIELDS if get(f)) or any(
            page_of(get(f)) in pages for f in URL_FIELDS if isinstance(get(f), str))

    return is_it


def position(rows: Any, is_it: Callable[[Any], bool]) -> int:
    return next((i for i, row in enumerate(rows or [], 1) if is_it(row)), 0)


def classify(steps: List[Dict[str, Any]], *, returned: int, error: Optional[str] = None,
             probe: Optional[Dict[str, Any]] = None) -> str:
    if returned:
        return "returned"
    # A read that failed proves nothing about the product, whatever the others found.
    if error or any(s.get("failed") for s in steps):
        return "error"
    seen = {s["step"] for s in steps if s["position"]}
    reads = [s for s in steps if s["step"] in {"title", "listings", "connected", "cached"}]
    if seen & {"loaded", "connected", "cached"}:
        return "ranking"
    if "built" in seen:
        return "load_filter"
    if seen & {"title", "listings"}:
        return "build"
    if any(s.get("incomplete") for s in reads):
        return "timeout"
    if not reads:
        return "not_searched"
    if not probe:
        return "not_recalled"
    if probe["position"]:
        return "outside_batch"
    if probe.get("held_by"):
        return "held_back"
    if not probe["checked"]:
        return "not_recalled"
    return "too_deep" if probe.get("too_deep") else "no_match"


def _timed_out(exc: BaseException) -> bool:
    return isinstance(exc, (TimeoutError, asyncio.TimeoutError)) or getattr(exc, "sqlstate", None) in {"57014", "55P03"}


REFUSED: Counter = Counter()  # addresses this process was not allowed to reach


class Watch:
    """Records where one product appears, by wrapping the names the route calls."""

    def __init__(self) -> None:
        self.is_it: Optional[Callable[[Any], bool]] = None
        self.listing = False
        self.steps: List[Dict[str, Any]] = []
        self.reads: List[Dict[str, Any]] = []
        self.undo: List[tuple] = []
        self.before: Counter = Counter()

    def start(self, product: Dict[str, Any]) -> None:
        self.is_it, self.steps, self.reads = matcher(product), [], []
        self.listing = product.get("source") == "listing"
        self.before = REFUSED.copy()

    def guard(self) -> Optional[Dict[str, Any]]:
        """What our own guard refused. Earlier refusals count: a source that keeps failing stops being asked."""
        return {"hosts": sorted(REFUSED - self.before), "earlier": bool(self.before)} if REFUSED else None

    def note(self, step: str, rows: Any, **extra: Any) -> None:
        if self.is_it:
            rows = rows if isinstance(rows, list) else []
            self.steps.append({"step": step, "rows": len(rows), "position": position(rows, self.is_it), **extra})

    def replace(self, module: Any, name: str, value: Any) -> None:
        self.undo.append((module, name, getattr(module, name)))
        setattr(module, name, value)

    def wrap(self, module: Any, name: str, step: str, after: Callable[[Any, Dict[str, Any], int], None]) -> None:
        real = getattr(module, name)

        async def watched(*args: Any, **kwargs: Any) -> Any:
            started = time.perf_counter()
            try:
                result = await real(*args, **kwargs)
            except Exception as exc:
                # The route goes on without a source that failed, so it has to be noted here.
                if not (isinstance(exc, HTTPException) and exc.status_code < 500):
                    self.note(step, [], **({"incomplete": True} if _timed_out(exc) else {"failed": type(exc).__name__}))
                raise
            after(result, kwargs, int((time.perf_counter() - started) * 1000))
            return result

        self.replace(module, name, watched)

    def install(self, api: Any, seeds: Any) -> None:
        def listings(result: Any, asked: Dict[str, Any], ms: int) -> None:
            state = {"incomplete": any(result.get(k) for k in INCOMPLETE), **({"failed": "table_missing"} if result.get("table_missing") else {})}
            if not result.get("title_matched"):  # that page is already noted as "title"
                self.reads.append(asked)
                self.note("listings", result.get("rows"), ms=ms, limit=asked.get("limit"), **state)

        def store(result: Any, _asked: Dict[str, Any], ms: int) -> None:
            # A live read that fails, as every one does here, falls back to the cache without saying so in an error.
            self.note("connected", result[0], ms=ms, incomplete=bool(result[2]) or "realtime_" in str(result[1]) or "fallback" in str(result[1]))

        self.wrap(seeds, "_title_page", "title", lambda r, _asked, ms: self.note("title", r[0], ms=ms, capped=r[1]))
        self.wrap(api, "fetch_external_seed_rows", "listings", listings)
        self.wrap(api, "_build_external_seed_search_candidates", "built", lambda r, _asked, ms: self.note("built", r, ms=ms))
        self.wrap(api, "_load_external_seed_products_with_cache", "loaded", lambda r, _asked, ms: self.note("loaded", r, ms=ms))
        self.wrap(api, "verify_merchant_active", "connected", lambda _r, _asked, _ms: None)
        self.wrap(api, "get_products_hybrid", "connected", store)
        self.wrap(api, "_search_products_fast_mode", "cached",
                  lambda r, _asked, ms: self.note("cached", r.get("ranked_candidates") or r.get("products"), ms=ms))
        # It only fills the cache for a later search, and its reads would be noted against the wrong product.
        self.replace(api, "_schedule_external_seed_cache_refresh", lambda **_kwargs: False)

    def restore(self) -> None:
        for module, name, real in reversed(self.undo):
            setattr(module, name, real)
        self.undo = []

    async def probe(self, seeds: Any) -> Dict[str, Any]:
        """The same recall statements, read deeper, with only the columns needed to spot the product. When
        none finds it, they run again with the serving rules lifted, to tell "does not match" from "held back"."""
        async def deep(asked: Dict[str, Any], **more: Any) -> Dict[str, Any]:
            result = await seeds.fetch_external_seed_rows(**{
                **asked, "limit": DEEP, "offset": 0, "include_total_count": False, "title_page_end": 0,
                "deadline": None, "read_window": None, "query_timeout_seconds": 15.0, **more})
            rows = result.get("rows") or []
            return {"limit": asked.get("limit"), "position": position(rows, self.is_it), "full": len(rows) >= DEEP,
                    "checked": not (result.get("table_missing") or any(result.get(k) for k in INCOMPLETE))}

        def summary(reads: List[Dict[str, Any]]) -> Dict[str, Any]:
            hits = [r["position"] for r in reads if r["position"]]
            return {"position": min(hits, default=0), "checked": bool(reads) and all(r["checked"] for r in reads),
                    "too_deep": any(r["full"] for r in reads)}

        lifted = Watch()
        lifted.replace(seeds, "EXTERNAL_SEED_SERVING_SELECT_LIST", "id, external_product_id, canonical_url, destination_url, attached_product_key")
        try:
            reads = [await deep(asked) for asked in self.reads]
            found: Dict[str, Any] = {**summary(reads), "reads": reads}
            if found["position"] or not found["checked"]:
                return found
            lifted.replace(seeds, "SEED_SERVING_CURRENCY_CLAUSE", "CAST(:serving_currency AS text) IS NOT NULL")
            for rule in ("currency", "another serving rule"):
                more: Dict[str, Any] = {}
                if rule != "currency":
                    lifted.replace(seeds, "SEED_SUPPRESSED_PRODUCT_ANTI_JOIN", "")
                    lifted.replace(seeds, "build_seed_quarantine_anti_join", lambda: "")
                    lifted.replace(seeds, "seed_exclusion_clause", lambda: "")
                    more = {"market": None, "only_unattached": False}
                again = summary([await deep(a, serving_market=a.get("serving_market") or a.get("market"), **more) for a in self.reads])
                if again["position"]:
                    return {**found, "held_by": rule}
                found["checked"] = found["checked"] and again["checked"]
                found["too_deep"] = found["too_deep"] or again["too_deep"]
            # Connected stores are read without the search words, so a listing read cannot settle their products.
            found["checked"] = found["checked"] and self.listing
            return found
        finally:
            lifted.restore()


def database_addresses(url: str) -> set:
    """Where the database is: (address, port) pairs, or the path of its local socket."""
    parts = urlsplit(url)
    query = parse_qs(parts.query)
    host, port = (query.get("host") or [parts.hostname or "localhost"])[0], int((query.get("port") or [parts.port or 5432])[0])
    if host.startswith("/"):
        return {f"{host}/.s.PGSQL.{port}"}
    return {(info[4][0], port) for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}


def fence_network(database_url: str) -> Callable[[], None]:
    """Refuse every connection except the database. The port counts: a proxy on this machine would
    otherwise carry a call anywhere."""
    allowed = database_addresses(database_url)
    for name in [n for n in os.environ if re.fullmatch(r"(?:(?:https?|all|no|grpc|wss?|socks5?|ftp)_)?proxy", n, re.I)]:
        del os.environ[name]
    real = {name: getattr(socket.socket, name) for name in ("connect", "connect_ex")}

    def guard(name: str) -> Callable[..., Any]:
        def connect(self: socket.socket, address: Any) -> Any:
            to = tuple(address[:2]) if isinstance(address, tuple) else os.fsdecode(address)
            if to not in allowed:
                REFUSED[":".join(map(str, to)) if isinstance(to, tuple) else to] += 1
                raise ConnectionRefusedError("recall trace: host not allowed")
            return real[name](self, address)
        return connect

    for name in real:
        setattr(socket.socket, name, guard(name))
    return lambda: [setattr(socket.socket, name, f) for name, f in real.items()] and None


def read_only_sessions() -> Callable[[], None]:
    """Every database session this process opens refuses writes and ends a slow statement. Set while
    connecting, so RESET ALL returns to it."""
    import asyncpg

    real, options = (asyncpg.create_pool, asyncpg.connect), os.environ.get("PGOPTIONS")

    def bounded(open_: Callable[..., Any], pool: bool) -> Callable[..., Any]:
        def opened(*args: Any, **kwargs: Any) -> Any:
            settings = dict(kwargs.get("server_settings") or {})
            own = int(settings.get("statement_timeout") or 0)
            kwargs["server_settings"] = {**settings, "default_transaction_read_only": "on",
                                         "statement_timeout": str(min(own or STATEMENT_MS, STATEMENT_MS))}
            if pool:
                kwargs.update(min_size=1, max_size=min(int(kwargs.get("max_size") or POOL_MAX), POOL_MAX))
            return open_(*args, **kwargs)
        return opened

    asyncpg.create_pool, asyncpg.connect = bounded(real[0], True), bounded(real[1], False)
    os.environ["PGOPTIONS"] = f"-c default_transaction_read_only=on -c statement_timeout={STATEMENT_MS}"  # for libpq drivers

    def undo() -> None:
        asyncpg.create_pool, asyncpg.connect = real
        os.environ.pop("PGOPTIONS", None)
        if options is not None:
            os.environ["PGOPTIONS"] = options

    return undo


# True when this role, or any role it may switch to, could change data here. A replica cannot be written at all.
CAN_WRITE = """
SELECT NOT pg_is_in_recovery() AND EXISTS (
  SELECT 1 FROM pg_roles r
  WHERE pg_has_role(r.oid, 'MEMBER') AND (
    EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE left(n.nspname, 3) <> 'pg_' AND n.nspname <> 'information_schema' AND CASE
              WHEN c.relkind = 'S' THEN has_sequence_privilege(r.oid, c.oid, 'USAGE, UPDATE')
              WHEN c.relkind IN ('r', 'p', 'v', 'f') THEN has_table_privilege(r.oid, c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE')
                OR has_any_column_privilege(r.oid, c.oid, 'INSERT, UPDATE')
              ELSE FALSE END)
    OR EXISTS (SELECT 1 FROM pg_namespace n WHERE left(n.nspname, 3) <> 'pg_' AND has_schema_privilege(r.oid, n.oid, 'CREATE'))))
"""


def load_jobs(products: Iterable[Dict[str, Any]], rows: Iterable[Dict[str, Any]],
              override: Dict[str, Any]) -> tuple[List[Dict[str, Any]], Counter]:
    """One replay per request the gateway made for a product this backend did not return, and a count of
    the requests that cannot be replayed here."""
    known, jobs, seen, skipped = {p["id"]: p for p in products}, [], set(), Counter()
    for row in rows:
        if (row.get("seen_as") or row.get("stage")) != "backend":
            continue
        if row.get("product") not in known:
            skipped["product not in the set"] += 1
            continue
        for step in row.get("steps") or []:
            if step.get("step") != "backend":
                continue
            request = step.get("request") or {}
            body, url = request.get("body"), str(request.get("url") or "no address")
            if url != ROUTE or not isinstance(body, dict):
                skipped[url if url != ROUTE else "no body"] += 1
                continue
            body = {**body, **override}
            # The context names the buyer's country, so it stays. Its request id and label do not make a new search.
            context = body.get("request_context")
            key = (row["product"], json.dumps({**body, "request_context": context.get("country") if isinstance(context, dict) else None}, sort_keys=True))
            if key not in seen:
                seen.add(key)
                jobs.append({"product": known[row["product"]], "kind": row.get("kind"), "group": row.get("group"), "body": body})
    return jobs, skipped


async def _settle(before: set) -> None:
    """Ends whatever a search left running, so nothing is noted against the next one."""
    left = [t for t in asyncio.all_tasks() - before if not t.done()]
    for task in left:
        task.cancel()
    if left:
        await asyncio.wait(left, timeout=5)


async def replay(jobs: List[Dict[str, Any]], *, pause: float = 0.25, max_minutes: float = 30.0, job_seconds: float = 60.0,
                 on_row: Callable[[Dict[str, Any]], None] = lambda row: None) -> List[Dict[str, Any]]:
    import httpx

    from db.database import database
    from routes import agent_api, agent_v2
    from routes.agent_auth import AgentContext, get_agent_context
    from services import external_seed_search

    app, watch, out = FastAPI(), Watch(), []
    app.include_router(agent_v2.router)

    async def caller(request: Request) -> AgentContext:
        return AgentContext({"agent_id": "recall-trace", "agent_name": "recall-trace"}, request)

    app.dependency_overrides[get_agent_context] = caller
    stop_at = time.monotonic() + max_minutes * 60

    async def within(work: Any) -> Any:
        # The transport below has no time limit of its own.
        return await asyncio.wait_for(work, timeout=max(0.01, min(job_seconds, stop_at - time.monotonic())))

    await database.connect()
    try:
        if str(await database.fetch_val("SHOW default_transaction_read_only")) != "on":
            raise RuntimeError("the database session is not read-only")
        if await database.fetch_val(CAN_WRITE) is not False:
            raise RuntimeError("the database role can write; use one that can only read")
        watch.install(agent_api, external_seed_search)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://recall-trace", timeout=None) as client:
            for job in jobs:
                if time.monotonic() >= stop_at:
                    break
                agent_api._EXTERNAL_SEED_SEARCH_CACHE.clear()
                watch.start(job["product"])
                before = asyncio.all_tasks()
                started, error, late, products = time.perf_counter(), None, False, []
                try:
                    response = await within(client.post(ROUTE, json=job["body"]))
                    if response.status_code == 200:
                        products = response.json().get("products") or []
                    else:
                        error = f"http_{response.status_code}"
                except asyncio.TimeoutError:
                    late = True
                except Exception as exc:  # noqa: BLE001 - one failed search is a result, not the end of the run
                    error = type(exc).__name__
                ms, steps = int((time.perf_counter() - started) * 1000), list(watch.steps)
                await _settle(before)
                if late and time.monotonic() >= stop_at:
                    break  # cut short by the run's own limit, which says nothing about the search
                rank = position(products, watch.is_it)
                stage, probe = "timeout" if late else classify(steps, returned=rank, error=error), None
                if stage == "not_recalled":
                    try:
                        probe = await within(watch.probe(external_seed_search))
                    except Exception as exc:  # noqa: BLE001 - leaves the stage as "not checked"
                        probe = {"position": 0, "checked": False, "error": type(exc).__name__}
                    stage = classify(steps, returned=rank, error=error, probe=probe)
                guard = watch.guard()
                named = {"stage": "inconclusive", "seen_as": stage} if guard and stage != "returned" else {"stage": stage}
                row = {"product": job["product"]["id"], "group": job["group"], "kind": job["kind"], "query": job["body"].get("query"),
                       **named, "rank": rank, "returned": len(products), "ms": ms, "steps": steps,
                       **({"probe": probe} if probe else {}), **({"error": error} if error else {}), **({"guard": guard} if guard else {})}
                out.append(row)
                on_row(row)
                await asyncio.sleep(pause)
    finally:
        watch.restore()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(database.disconnect(), timeout=10)
    return out


def summarize(rows: List[Dict[str, Any]], planned: int, skipped: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
    """Counts only, so it is safe for a job log."""
    table: Dict[str, Counter] = {}
    seen_as = Counter(row["seen_as"] for row in rows if row.get("seen_as"))
    for row in rows:
        for group in ("all", row["group"]):
            table.setdefault(f"{row['kind']}/{group}", Counter())[row["stage"]] += 1
    return {"event": "backend_recall_trace_summary", "replayed": len(rows), "planned": planned,
            "complete": len(rows) == planned, "skipped": dict(skipped or {}),
            "table": {k: dict(v.most_common()) for k, v in sorted(table.items())}, "seen_as": dict(seen_as.most_common()),
            "refused": dict(REFUSED), "stages": STAGES,
            "title_search": os.getenv("AGENT_EXTERNAL_SEED_TITLE_PROBE_ENABLED", "")}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--set", required=True, help="known products, one JSON object a line")
    parser.add_argument("--rows", required=True, help="the gateway tracer's rows")
    parser.add_argument("--out", required=True, help="where the rows go; they hold queries, so keep the file private")
    parser.add_argument("--override", default="{}", help="request fields to change, as JSON")
    parser.add_argument("--pause", type=float, default=0.25)
    parser.add_argument("--max-minutes", type=float, default=30.0)
    parser.add_argument("--job-seconds", type=float, default=60.0, help="the longest one search, or one depth check, may take")
    args = parser.parse_args(argv)

    def lines(name: str) -> List[Dict[str, Any]]:
        return [json.loads(line) for line in Path(name).read_text().splitlines() if line.strip()]

    jobs, skipped = load_jobs(lines(args.set), lines(args.rows), json.loads(args.override))
    undo = [fence_network(os.environ["DATABASE_URL"]), read_only_sessions()]
    # The last resort, should something ignore being cancelled.
    alarm = threading.Timer(args.max_minutes * 60 + 60, os._exit, (3,))
    alarm.daemon = True
    alarm.start()
    quiet = logging.root.manager.disable
    logging.disable(logging.CRITICAL)  # the search logs its queries
    try:
        with os.fdopen(os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as target, open(os.devnull, "w") as nowhere:
            with contextlib.redirect_stdout(nowhere):
                rows = asyncio.run(replay(jobs, pause=args.pause, max_minutes=args.max_minutes, job_seconds=args.job_seconds,
                                          on_row=lambda row: print(json.dumps(row), file=target, flush=True)))
    finally:
        alarm.cancel()
        logging.disable(quiet)
        for put_back in undo:
            put_back()
    print("RECALL_SUMMARY " + json.dumps(summarize(rows, len(jobs), skipped)), flush=True)
    failed = any((row.get("seen_as") or row["stage"]) == "error" for row in rows)
    return 1 if failed or not rows else 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Name the step inside the backend search that lost a known product.

The gateway's scripts/recall-trace names the stage that lost each product. For the ones missing from
this backend's answer, this script replays the same request through the real POST
/agent/v2/products/search route, in this process, and watches the product through it. The search code
is unchanged. Every database session is read-only and only the database can be reached, so nothing is
written, no merchant store is called, and no search is logged as demand. Use a database role that can
only read: the session setting is the second line, since a statement can turn it off.

    python scripts/ops/search_recall_trace.py --set set.jsonl --rows rows.jsonl

--rows is the gateway tracer's output; only the products it found missing from this backend's answer
are replayed. --override
changes a request field, to compare two settings: --override '{"fast_mode": true}'.
Search flags come from the environment, so run it with the service's own.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import socket
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI, Request

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

STAGES = {
    "returned": "Returned on replay, so the first miss came from timing or a cache",
    "error": "The search failed",
    "timeout": "A read ran out of time or a source was down",
    "outside_batch": "Matched, but outside the batch that was read",
    "no_match": "No recall query matches it",
    "not_recalled": "Not read; the reason was not checked",
    "not_searched": "No listing or connected store was read",
    "build": "Read, then dropped while its search card was built",
    "load_filter": "Built, then dropped before ranking",
    "ranking": "Loaded, then filtered out or ranked below the page",
    "inconclusive": "Missed while our own guard was refusing something search asked for",
}
DEEP = 5000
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
    if error:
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
    return "outside_batch" if probe["position"] else "no_match" if probe["checked"] else "not_recalled"


REFUSED: Counter = Counter()  # addresses this process was not allowed to reach


class Watch:
    """Records where one product appears, by wrapping the names the route calls."""

    def __init__(self) -> None:
        self.is_it: Optional[Callable[[Any], bool]] = None
        self.steps: List[Dict[str, Any]] = []
        self.reads: List[Dict[str, Any]] = []
        self.undo: List[tuple] = []
        self.before: Counter = Counter()

    def start(self, product: Dict[str, Any]) -> None:
        self.is_it, self.steps, self.reads = matcher(product), [], []
        self.before = REFUSED.copy()

    def guard(self) -> Optional[Dict[str, Any]]:
        """What our own guard refused. Earlier refusals count: a source that keeps failing stops being asked."""
        return {"hosts": sorted(REFUSED - self.before), "earlier": bool(self.before)} if REFUSED else None

    def note(self, step: str, rows: Any, **extra: Any) -> None:
        if self.is_it:
            rows = rows if isinstance(rows, list) else []
            self.steps.append({"step": step, "rows": len(rows), "position": position(rows, self.is_it), **extra})

    def wrap(self, module: Any, name: str, after: Callable[[Any, Dict[str, Any], int], None]) -> None:
        real = getattr(module, name)

        async def watched(*args: Any, **kwargs: Any) -> Any:
            started = time.perf_counter()
            result = await real(*args, **kwargs)
            after(result, kwargs, int((time.perf_counter() - started) * 1000))
            return result

        self.undo.append((module, name, real))
        setattr(module, name, watched)

    def install(self, api: Any, seeds: Any) -> None:
        def listings(result: Any, asked: Dict[str, Any], ms: int) -> None:
            incomplete = any(result.get(k) for k in ("query_timeout", "table_missing", "deadline_exhausted", "pool_exhausted"))
            if not result.get("title_matched"):  # that page is already noted as "title"
                self.reads.append(asked)
                self.note("listings", result.get("rows"), ms=ms, limit=asked.get("limit"), incomplete=incomplete)

        self.wrap(seeds, "_title_page", lambda r, _asked, ms: self.note("title", r[0], ms=ms, capped=r[1]))
        self.wrap(api, "fetch_external_seed_rows", listings)
        self.wrap(api, "_build_external_seed_search_candidates", lambda r, _asked, ms: self.note("built", r, ms=ms))
        self.wrap(api, "_load_external_seed_products_with_cache", lambda r, _asked, ms: self.note("loaded", r, ms=ms))
        self.wrap(api, "get_products_hybrid", lambda r, _asked, ms: self.note("connected", r[0], ms=ms, incomplete=bool(r[2])))
        self.wrap(api, "_search_products_fast_mode",
                  lambda r, _asked, ms: self.note("cached", r.get("ranked_candidates") or r.get("products"), ms=ms))

    def restore(self) -> None:
        for module, name, real in reversed(self.undo):
            setattr(module, name, real)
        self.undo = []

    async def probe(self, seeds: Any) -> Dict[str, Any]:
        """The same recall statements, read deeper, with only the columns needed to spot the product."""
        columns, seeds.EXTERNAL_SEED_SERVING_SELECT_LIST = (
            seeds.EXTERNAL_SEED_SERVING_SELECT_LIST, "id, external_product_id, canonical_url, destination_url, attached_product_key")
        reads: List[Dict[str, Any]] = []
        try:
            for asked in self.reads:
                result = await seeds.fetch_external_seed_rows(**{
                    **asked, "limit": DEEP, "offset": 0, "include_total_count": False, "title_page_end": 0,
                    "deadline": None, "read_window": None, "query_timeout_seconds": 15.0})
                reads.append({"limit": asked.get("limit"), "position": position(result.get("rows"), self.is_it),
                              "checked": not (result.get("query_timeout") or result.get("table_missing"))})
        finally:
            seeds.EXTERNAL_SEED_SERVING_SELECT_LIST = columns
        hits = [r["position"] for r in reads if r["position"]]
        return {"position": min(hits, default=0), "checked": bool(reads) and all(r["checked"] for r in reads), "reads": reads}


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


def read_only_sessions() -> None:
    """Every database session this process opens refuses writes. Set while connecting, so RESET ALL returns to it."""
    import asyncpg

    def read_only(real: Callable[..., Any]) -> Callable[..., Any]:
        def opened(*args: Any, **kwargs: Any) -> Any:
            kwargs["server_settings"] = {**(kwargs.get("server_settings") or {}), "default_transaction_read_only": "on"}
            return real(*args, **kwargs)
        return opened

    asyncpg.create_pool, asyncpg.connect = read_only(asyncpg.create_pool), read_only(asyncpg.connect)
    os.environ["PGOPTIONS"] = "-c default_transaction_read_only=on"  # for libpq drivers


def load_jobs(products: Iterable[Dict[str, Any]], rows: Iterable[Dict[str, Any]], override: Dict[str, Any]) -> List[Dict[str, Any]]:
    """One replay per request the gateway made for a product this backend did not return."""
    known, jobs, seen = {p["id"]: p for p in products}, [], set()
    for row in rows:
        if (row.get("seen_as") or row.get("stage")) != "backend" or row.get("product") not in known:
            continue
        for step in row.get("steps") or []:
            body = (step.get("request") or {}).get("body")
            if step.get("step") != "backend" or not isinstance(body, dict):
                continue
            body = {**{k: v for k, v in body.items() if k != "request_context"}, **override}
            key = (row["product"], json.dumps(body, sort_keys=True))
            if key not in seen:
                seen.add(key)
                jobs.append({"product": known[row["product"]], "kind": row.get("kind"), "group": row.get("group"), "body": body})
    return jobs


async def replay(jobs: List[Dict[str, Any]], *, pause: float = 0.25, max_minutes: float = 30.0,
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
    path = next(r.path for r in app.routes if r.path.endswith("/products/search") and "POST" in getattr(r, "methods", ()))
    await database.connect()
    try:
        if str(await database.fetch_val("SHOW default_transaction_read_only")) != "on":
            raise RuntimeError("the database session is not read-only")
        watch.install(agent_api, external_seed_search)
        stop_at = time.monotonic() + max_minutes * 60
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://recall-trace") as client:
            for job in jobs:
                if time.monotonic() > stop_at:
                    break
                agent_api._EXTERNAL_SEED_SEARCH_CACHE.clear()
                watch.start(job["product"])
                started, error, products = time.perf_counter(), None, []
                try:
                    response = await client.post(path, json=job["body"], timeout=60)
                    if response.status_code == 200:
                        products = response.json().get("products") or []
                    else:
                        error = f"http_{response.status_code}"
                except Exception as exc:  # noqa: BLE001 - one failed search is a result, not the end of the run
                    error = type(exc).__name__
                ms, steps = int((time.perf_counter() - started) * 1000), watch.steps
                rank = position(products, watch.is_it)
                stage, probe = classify(steps, returned=rank, error=error), None
                if stage == "not_recalled":
                    try:
                        probe = await watch.probe(external_seed_search)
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
        await database.disconnect()
    return out


def summarize(rows: List[Dict[str, Any]], planned: int) -> Dict[str, Any]:
    """Counts only, so it is safe for a job log."""
    table: Dict[str, Counter] = {}
    seen_as = Counter(row["seen_as"] for row in rows if row.get("seen_as"))
    for row in rows:
        for group in ("all", row["group"]):
            table.setdefault(f"{row['kind']}/{group}", Counter())[row["stage"]] += 1
    return {"event": "backend_recall_trace_summary", "replayed": len(rows), "planned": planned,
            "table": {k: dict(v.most_common()) for k, v in sorted(table.items())}, "seen_as": dict(seen_as.most_common()),
            "refused": dict(REFUSED), "stages": STAGES,
            "title_search": os.getenv("AGENT_EXTERNAL_SEED_TITLE_PROBE_ENABLED", "")}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--set", required=True, help="known products, one JSON object a line")
    parser.add_argument("--rows", required=True, help="the gateway tracer's rows")
    parser.add_argument("--override", default="{}", help="request fields to change, as JSON")
    parser.add_argument("--out", default="-")
    parser.add_argument("--pause", type=float, default=0.25)
    parser.add_argument("--max-minutes", type=float, default=30.0)
    args = parser.parse_args(argv)

    def lines(name: str) -> List[Dict[str, Any]]:
        return [json.loads(line) for line in Path(name).read_text().splitlines() if line.strip()]

    jobs = load_jobs(lines(args.set), lines(args.rows), json.loads(args.override))
    fence_network(os.environ["DATABASE_URL"])
    read_only_sessions()
    target = sys.stdout if args.out == "-" else os.fdopen(os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w")

    def write(row: Dict[str, Any]) -> None:
        print(("RECALL_ROW " if args.out == "-" else "") + json.dumps(row), file=target, flush=True)

    rows = asyncio.run(replay(jobs, pause=args.pause, max_minutes=args.max_minutes, on_row=write))
    print("RECALL_SUMMARY " + json.dumps(summarize(rows, len(jobs))), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

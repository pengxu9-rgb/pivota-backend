"""Name the step inside the backend search that lost a known product.

The gateway's scripts/recall-trace names the stage that lost each product. For the ones missing from
this backend's answer, this script replays the same request through the real POST
/agent/v2/products/search route, in this process, and watches the product through it. The search code
is unchanged. Only the database can be reached, so no merchant store is called.

    python scripts/ops/search_recall_trace.py --set set.jsonl --rows rows.jsonl --out backend.jsonl

DATABASE_URL must name a role that can only read, and can read every table in SEARCH_TABLES: the script
stops otherwise. Every session is also opened read-only, but a statement can turn that off, so it is only
the second line. The search hides many database errors, so they are recorded where the statement runs.

--rows is the gateway tracer's output; only the products it found missing from this backend's answer
are replayed, and only requests made to the route above. The rest are counted under "skipped".
--override changes a request field, to compare two settings: --override '{"fast_mode": true}'.
Search flags come from the environment, so run it with the service's own.

--out holds queries and product ids: keep it private. Only counts are printed. The exit code is 1 when
any search, or any read behind one, failed, or when none ran.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import contextvars
import ipaddress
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
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterable, List, Optional
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI, HTTPException, Request

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

STAGES = {
    "returned": "Returned on replay, so the first miss came from timing or a cache",
    "error": "The search, or a read inside it, failed",
    "timeout": "A read ran out of time or a source was down",
    "outside_batch": "Matched, but outside the batch that was read",
    "title_page": "Within the batch, but a page of title matches was returned instead of reading it",
    "too_deep": "Matched, but past the first 5,000 matches",
    "held_back": "The words match, but a serving rule keeps it out; the row's probe names the rule",
    "no_match": "A listing whose words no recall query matches, whatever the serving rules",
    "not_in_table": "No row in the listing table has its ids or page",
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
# What a search reads with the default switches, and with seller exclusion or the public seed lookup on. A table
# missing here is still caught when it is read.
SEARCH_TABLES = (
    "external_product_seeds", "catalog_products", "catalog_skus", "catalog_offers", "catalog_source_quarantine",
    "catalog_offer_incentive_links", "catalog_payment_incentives", "catalog_incentive_rules",
    "outbound_link_allowed_domains", "merchant_onboarding", "merchant_stores", "products_cache",
    "product_enrichment", "product_quality_snapshot", "seller_admissions")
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


def known_as(product: Dict[str, Any]) -> Dict[str, List[str]]:
    return {"ids": sorted({str(v).strip() for v in product.get("ids") or [] if v}),
            "pages": sorted({p for p in map(page_of, product.get("urls") or []) if "/" in p})}


def matcher(product: Dict[str, Any]) -> Callable[[Any], bool]:
    ids, pages = map(set, known_as(product).values())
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


READS = {"title", "listings", "connected", "cached"}


def position(rows: Any, is_it: Callable[[Any], bool]) -> int:
    return next((i for i, row in enumerate(rows or [], 1) if is_it(row)), 0)


def classify(steps: List[Dict[str, Any]], *, returned: int, error: Optional[str] = None,
             probe: Optional[Dict[str, Any]] = None) -> str:
    if returned:
        return "returned"
    steps = [s for s in steps if s.get("failed") or not s.get("late")]
    seen = {s["step"] for s in steps if s.get("position")}
    reads = [s for s in steps if s["step"] in READS]
    reached = 2 if seen & {"loaded", "connected", "cached"} else 1 if "built" in seen else 0 if seen & READS else -1

    def matters(step: Dict[str, Any]) -> bool:
        """Could what went wrong here have lost this product? Not once it was past this step, and building
        cards cannot lose a product that no read returned."""
        where = step.get("during") if step["step"] == "database" else step["step"]
        if where == "store_checks":  # they only concern store products, once those are read
            return bool(seen & {"connected", "cached"}) and "loaded" not in seen
        level = 0 if where in READS else {"built": 1, "loaded": 2}.get(where, 3)
        return level > reached and not (level == 1 and reached < 0)

    # A read that failed proves nothing about the product, whatever the others found. Building a card can
    # fail for another product's row, which says nothing about this one.
    if error or any(s.get("failed") and (s["step"] != "built" or matters(s)) for s in steps):
        return "error"
    if any(s.get("incomplete") and matters(s) for s in steps):
        return "timeout"
    if reached >= 0:
        return ("build", "load_filter", "ranking")[reached]
    if not reads:
        return "not_searched"
    if not probe:
        return "not_recalled"
    if probe["position"]:
        return "title_page" if probe.get("title_page") else "outside_batch"
    if not probe["checked"]:
        return "not_recalled"
    return probe["reason"]


def _timed_out(exc: BaseException) -> bool:
    return isinstance(exc, (TimeoutError, asyncio.TimeoutError)) or getattr(exc, "sqlstate", None) in {"57014", "55P03"}


LOOKUP = "lookup of "
REFUSED: Counter = Counter()  # addresses and names this process was not allowed to reach
DURING: contextvars.ContextVar = contextvars.ContextVar("recall_trace_step", default=None)  # the step a statement runs in
WRITES = re.compile(r"\s*(?:insert|update|delete|merge|truncate|create|alter|drop|grant|refresh|with\b.*\b(?:insert\s+into|delete\s+from|update\s+\S+\s+set))\b", re.I | re.S)


# Something is missing, or not allowed. Other errors can quote a value, which may be a word of the query.
NAMES_AN_OBJECT = {"42P01", "42703", "42704", "42883", "3F000", "42501"}


def _named(exc: BaseException) -> str:
    """The kind of database error and the table it names, never a value from the statement."""
    on = getattr(exc, "sqlstate", None) in NAMES_AN_OBJECT and re.search(r"(?:relation|table|view|schema|sequence|function|column) \"?([\w.]+)", str(exc))
    return type(exc).__name__ + (f" on {on.group(1)}" if on else "")


class Watch:
    """Records where one product appears, by wrapping the names the route calls."""

    def __init__(self) -> None:
        self.is_it: Optional[Callable[[Any], bool]] = None
        self.listing = False
        self.known: Dict[str, List[str]] = {"ids": [], "pages": []}
        self.steps: List[Dict[str, Any]] = []
        self.reads: List[Dict[str, Any]] = []
        self.titled: List[Dict[str, Any]] = []  # reads answered by a page of title matches alone
        self.answered = False
        self.undo: List[tuple] = []
        self.before: Counter = Counter()

    def start(self, product: Dict[str, Any]) -> None:
        self.is_it, self.steps, self.reads, self.titled, self.answered = matcher(product), [], [], [], False
        self.known = known_as(product)
        # The gateway's sampler says "listing", "unattached" (a listing with no catalog row) or "connected".
        self.listing = product.get("source") in ("listing", "unattached")
        self.before = REFUSED.copy()

    def guard(self) -> Optional[Dict[str, Any]]:
        """What our own guard refused. Earlier refusals count: a source that keeps failing stops being asked."""
        return {"hosts": sorted(REFUSED - self.before), "earlier": bool(self.before)} if REFUSED else None

    def note(self, step: str, rows: Any, **extra: Any) -> None:
        if self.is_it:
            rows = rows if isinstance(rows, list) else []
            self.add({"step": step, "rows": len(rows), "position": position(rows, self.is_it), **extra})

    def add(self, step: Dict[str, Any]) -> None:
        """What happens once the page is cut can no longer lose a product."""
        self.steps.append({**step, "late": True} if self.answered else step)

    def replace(self, module: Any, name: str, value: Any) -> None:
        self.undo.append((module, name, getattr(module, name)))
        setattr(module, name, value)

    def watch_statements(self) -> None:
        """Note every read the database refused or did not finish, at the driver: the search code turns many
        of these into an empty answer. A refused write is the guard at work, and loses no product."""
        from asyncpg.connection import Connection
        from databases.backends.postgres import PostgresConnection

        def watched(real: Callable[..., Any]) -> Callable[..., Any]:
            async def run(connection: Any, *args: Any, **kwargs: Any) -> Any:
                try:
                    return await real(connection, *args, **kwargs)
                except BaseException as exc:
                    self.broken(exc, args[0] if args else "")
                    raise
            return run

        for owner, name in ((Connection, "execute"), (Connection, "_do_execute"), (PostgresConnection, "acquire")):
            self.replace(owner, name, watched(getattr(owner, name)))

    def broken(self, exc: BaseException, statement: Any) -> None:
        during = DURING.get()
        if not self.is_it or (isinstance(statement, str) and WRITES.match(statement)):
            return
        if isinstance(exc, asyncio.CancelledError):
            # Enough cards were built, or their time ran out; the builder's own numbers say which.
            state = {} if during == "built" else {"incomplete": True}
        elif _timed_out(exc):
            state = {"incomplete": True}
        else:
            state = {"failed": _named(exc)}
        if state:
            self.add({"step": "database", "during": during, **state})

    def inside(self, module: Any, name: str, step: str) -> None:
        """Name the step that this call's statements belong to."""
        real = getattr(module, name)

        async def named(*args: Any, **kwargs: Any) -> Any:
            token = DURING.set(step)
            try:
                return await real(*args, **kwargs)
            finally:
                DURING.reset(token)

        self.replace(module, name, named)

    def carry_step(self, module: Any) -> None:
        """This module runs some reads in an empty context, for a connection of their own. Keep the step's name there."""
        def empty() -> contextvars.Context:
            context = contextvars.Context()
            context.run(DURING.set, DURING.get())
            return context

        self.replace(module, "contextvars", SimpleNamespace(**{**vars(contextvars), "Context": empty}))

    def watch_answer(self, v2: Any, api: Any) -> None:
        search, offers = v2.agent_v1_search_products, api.enrich_product_cards_with_payment_offers

        async def searched(*args: Any, **kwargs: Any) -> Any:
            try:
                return await search(*args, **kwargs)
            finally:
                self.answered = True

        async def with_offers(*args: Any, **kwargs: Any) -> Any:
            self.answered = True  # the page is already cut, and offers are only added to it
            return await offers(*args, **kwargs)

        self.replace(v2, "agent_v1_search_products", searched)
        self.replace(api, "enrich_product_cards_with_payment_offers", with_offers)

    def wrap(self, module: Any, name: str, step: str, after: Callable[[Any, Dict[str, Any], int], None]) -> None:
        real = getattr(module, name)

        async def watched(*args: Any, **kwargs: Any) -> Any:
            started = time.perf_counter()
            if step == "built" and kwargs.get("metrics") is None:
                kwargs["metrics"] = {}
            token = DURING.set(step)
            try:
                result = await real(*args, **kwargs)
            except asyncio.CancelledError:
                self.note(step, [], incomplete=True)
                raise
            except Exception as exc:
                # The route goes on without a source that failed, so it has to be noted here.
                if not (isinstance(exc, HTTPException) and exc.status_code < 500):
                    self.note(step, [], **({"incomplete": True} if _timed_out(exc) else {"failed": type(exc).__name__}))
                raise
            finally:
                DURING.reset(token)
            after(result, kwargs, int((time.perf_counter() - started) * 1000))
            return result

        self.replace(module, name, watched)

    def install(self, v2: Any, api: Any, seeds: Any) -> None:
        def listings(result: Any, asked: Dict[str, Any], ms: int) -> None:
            state = {"incomplete": any(result.get(k) for k in INCOMPLETE), **({"failed": "table_missing"} if result.get("table_missing") else {})}
            if result.get("title_matched"):  # that page is already noted as "title"
                self.titled.append(asked)
            else:
                self.reads.append(asked)
                self.note("listings", result.get("rows"), ms=ms, limit=asked.get("limit"), **state)

        def store(result: Any, _asked: Dict[str, Any], ms: int) -> None:
            # A live read that fails, as every one does here, falls back to the cache without saying so in an error.
            source = str(result[1])
            self.note("connected", result[0], ms=ms, **({"failed": "source_error"} if source == "error" else
                      {"incomplete": bool(result[2]) or "realtime_" in source or "fallback" in source}))

        def cards(result: Any, asked: Dict[str, Any], ms: int) -> None:
            # It drops a row it could not build, and stops at its time budget, without saying so in its answer.
            counts = asked["metrics"]
            broke = counts.get("build_exception_reasons")
            self.note("built", result, ms=ms, incomplete=any(counts.get(k) for k in ("budget_exhausted", "deadline_exhausted", "build_deadline_skips")),
                      **({"failed": ", ".join(sorted(broke))} if broke else {}))

        self.wrap(seeds, "_title_page", "title", lambda r, _asked, ms: self.note("title", r[0], ms=ms, capped=r[1]))
        self.wrap(api, "fetch_external_seed_rows", "listings", listings)
        self.wrap(api, "_build_external_seed_search_candidates", "built", cards)
        self.wrap(api, "_load_external_seed_products_with_cache", "loaded", lambda r, _asked, ms: self.note("loaded", r, ms=ms))
        self.wrap(api, "verify_merchant_active", "connected", lambda _r, _asked, _ms: None)
        self.wrap(api, "get_products_hybrid", "connected", store)
        self.wrap(api, "_search_products_fast_mode", "cached",
                  lambda r, _asked, ms: self.note("cached", r.get("ranked_candidates") or r.get("products"), ms=ms))
        self.inside(api, "hydrate_quality_and_enrichment", "store_checks")
        self.inside(api._seller_exclusion, "connected_filter", "store_checks")
        for module in (seeds, api._seller_exclusion):
            self.carry_step(module)
        self.watch_answer(v2, api)
        # It only fills the cache for a later search, and its reads would be noted against the wrong product.
        self.replace(api, "_schedule_external_seed_cache_refresh", lambda **_kwargs: False)
        self.watch_statements()

    def restore(self) -> None:
        for module, name, real in reversed(self.undo):
            setattr(module, name, real)
        self.undo = []

    async def probe(self, seeds: Any) -> Dict[str, Any]:
        """Why the recall statements did not return the product. First they are read deeper. Then the product's
        own rows are looked up, and the same statements run on those rows alone: with the serving rules, with
        none, and with one at a time. Only the columns needed to spot the product are read."""
        short = Watch()
        short.replace(seeds, "EXTERNAL_SEED_SERVING_SELECT_LIST", "id, external_product_id, canonical_url, destination_url, attached_product_key")

        async def read(asked: Dict[str, Any], **more: Any) -> Dict[str, Any]:
            result = await seeds.fetch_external_seed_rows(**{
                **asked, "limit": DEEP, "offset": 0, "include_total_count": False, "title_page_end": 0,
                "deadline": None, "read_window": None, "query_timeout_seconds": 15.0, **more})
            return {"limit": asked.get("limit"), "offset": asked.get("offset") or 0, "position": position(result.get("rows"), self.is_it),
                    "checked": not (result.get("table_missing") or any(result.get(k) for k in INCOMPLETE))}

        found: Dict[str, Any] = {"position": 0, "checked": False, "reads": []}
        asks = self.reads or self.titled

        async def matched(rows: List[str], lifted: set) -> bool:
            """Do the statements return one of these rows, with these rules lifted?"""
            hit = False
            for asked in asks:
                more: Dict[str, Any] = {"only_unattached": False} if "attached" in lifted else {}
                if "currency" in lifted:
                    more["serving_market"] = "US"  # any market with a known currency
                got = await read(asked, database=_OnlyRows(asked["database"], rows, _lifts(seeds, asked, lifted)), **more)
                found["checked"] = found["checked"] and got["checked"]
                hit = hit or bool(got["position"])
            return hit

        try:
            reads = [await read(asked) for asked in asks]
            found.update(position=min((r["position"] for r in reads if r["position"]), default=0),
                         checked=bool(reads) and all(r["checked"] for r in reads), reads=reads)
            if not self.reads and any(r["offset"] < r["position"] <= r["offset"] + int(r["limit"] or 0) for r in reads):
                found["title_page"] = True
            if found["position"] or not found["checked"]:
                return found
            if not self.listing:
                # A connected store is read without the search words, so its products' listings, if they have any,
                # cannot say why the store's own read missed them.
                found["checked"] = False
                return found
            rows = await self.own_rows(asks[0]["database"])
            every = set(RULES)
            if not rows:
                found["reason"] = "not_in_table"
            elif await matched(rows, set()):
                found["reason"] = "too_deep"
            elif not await matched(rows, every):
                found["reason"] = "no_match"
            else:
                holds = [rule for rule in RULES if not await matched(rows, every - {rule})]
                if not holds or not await matched(rows, set(holds)):
                    holds.append("different rules on different rows")
                found.update(reason="held_back", held_by=holds)
            return found
        finally:
            short.restore()

    async def own_rows(self, database: Any) -> List[str]:
        """The listing rows that carry one of the product's ids or its page, whatever their state."""
        pages = ["%" + re.sub(r"([\\%_])", r"\\\1", page) + "%" for page in self.known["pages"]]
        rows = await database.fetch_all(
            "SELECT id, external_product_id, canonical_url, destination_url, attached_product_key FROM external_product_seeds"
            " WHERE id = ANY(CAST(:ids AS text[])) OR external_product_id = ANY(CAST(:ids AS text[]))"
            " OR attached_product_key = ANY(CAST(:ids AS text[]))"
            " OR canonical_url ILIKE ANY(CAST(:pages AS text[])) OR destination_url ILIKE ANY(CAST(:pages AS text[]))",
            {"ids": self.known["ids"], "pages": pages})
        return [row["id"] for row in map(dict, rows) if self.is_it(row)]


# Every serving rule of the listing query, besides the search words.
RULES = ("status", "market", "attached", "currency", "suppressed", "quarantined", "excluded seller")


def _lifts(seeds: Any, asked: Dict[str, Any], lifted: set) -> List[tuple]:
    """(text of the rule in the statement, what replaces it) for each rule to lift. The binds stay in use."""
    texts = {"status": ("status = :status", "CAST(:status AS text) IS NOT NULL"),
             "currency": (seeds.SEED_SERVING_CURRENCY_CLAUSE, "CAST(:serving_currency AS text) IS NOT NULL"),
             "suppressed": (seeds.SEED_SUPPRESSED_PRODUCT_ANTI_JOIN, ""),
             "quarantined": (seeds.build_seed_quarantine_anti_join(), ""),
             "excluded seller": (seeds.seed_exclusion_clause(), "")}
    if str(asked.get("market") or "").strip():
        texts["market"] = ("market = :market", "CAST(:market AS text) IS NOT NULL")
    return [texts[rule] for rule in RULES if rule in lifted and rule in texts and texts[rule][0].strip()]


class _OnlyRows:
    """The database, with the listing statement narrowed to some rows and some of its rules lifted."""

    def __init__(self, database: Any, rows: List[str], lifts: List[tuple]) -> None:
        self._database, self._lifts = database, lifts
        # Hex, so nothing in an id can end the string or read as a bind.
        self._ids = ", ".join(f"convert_from(decode('{row.encode().hex()}', 'hex'), 'UTF8')" for row in rows)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._database, name)

    async def fetch_all(self, statement: str, values: Any = None) -> Any:
        whole = r"(FROM external_product_seeds\s+WHERE )"
        for text in [old for old, _ in self._lifts]:
            if statement.count(text) != 1:
                raise RuntimeError("the listing statement no longer has a rule this check lifts")
        for old, new in self._lifts:
            statement = statement.replace(old, new)
        statement, changed = re.subn(whole, rf"\1external_product_seeds.id IN ({self._ids}) AND ", statement)
        if changed != 1:
            raise RuntimeError("the listing statement is not the one this check narrows")
        return await self._database.fetch_all(statement, values)


def database_host(url: str) -> tuple[str, int]:
    try:
        parts = urlsplit(url)
        if "@" in parts.path + parts.query + parts.fragment:
            raise ValueError
        query = parse_qs(parts.query)
        return (query.get("host") or [parts.hostname or "localhost"])[0], int((query.get("port") or [parts.port or 5432])[0])
    except ValueError:  # its message can quote the address, which holds the password
        raise RuntimeError("DATABASE_URL cannot be read; percent-encode the special characters in its password") from None


def database_addresses(url: str) -> set:
    """Where the database is: (address, port) pairs, or the path of its local socket."""
    host, port = database_host(url)
    if host.startswith("/"):
        return {f"{host}/.s.PGSQL.{port}"}
    return {(info[4][0], port) for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}


def fence_network(database_url: str) -> Callable[[], None]:
    """Refuse every connection except the database, and every name lookup but its own. The port counts: a
    proxy on this machine would otherwise carry a call anywhere."""
    allowed, names = database_addresses(database_url), {database_host(database_url)[0].lower(), "localhost", ""}
    for name in [n for n in os.environ if re.fullmatch(r"(?:(?:https?|all|no|grpc|wss?|socks5?|ftp)_)?proxy", n, re.I)]:
        del os.environ[name]
    real = [(socket.socket, name, getattr(socket.socket, name)) for name in ("connect", "connect_ex")]
    lookups = [(socket, name, getattr(socket, name)) for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr")]

    def guard(call: Callable[..., Any]) -> Callable[..., Any]:
        def connect(self: socket.socket, address: Any) -> Any:
            to = tuple(address[:2]) if isinstance(address, tuple) else os.fsdecode(address)
            if to not in allowed:
                REFUSED[":".join(map(str, to)) if isinstance(to, tuple) else to] += 1
                raise ConnectionRefusedError("recall trace: host not allowed")
            return call(self, address)
        return connect

    def known_only(call: Callable[..., Any]) -> Callable[..., Any]:
        def lookup(host: Any, *args: Any, **kwargs: Any) -> Any:
            asked = (host.decode("ascii", "replace") if isinstance(host, (bytes, bytearray)) else str(host or "")).lower()
            try:
                ipaddress.ip_address(asked.split("%")[0])  # an address needs no lookup
            except ValueError:
                if asked not in names:
                    REFUSED[LOOKUP + asked] += 1
                    raise socket.gaierror(socket.EAI_NONAME, "recall trace: name not allowed") from None
            return call(host, *args, **kwargs)
        return lookup

    for owner, name, call in real:
        setattr(owner, name, guard(call))
    for owner, name, call in lookups:
        setattr(owner, name, known_only(call))
    return lambda: [setattr(owner, name, call) for owner, name, call in real + lookups] and None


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


# True when this role, or any role it may switch to, could change data here. A replica's data cannot be changed,
# but a program on its server can still be run. TEMP that every role has by default is not counted: a read-only
# session cannot create a table with it.
CAN_WRITE = """
SELECT EXISTS (
  SELECT 1 FROM pg_roles r
  WHERE pg_has_role(r.oid, 'MEMBER') AND (
    r.rolsuper OR r.rolname IN ('pg_execute_server_program', 'pg_write_server_files')
    OR NOT pg_is_in_recovery() AND (
      r.rolcreaterole
      OR EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                 WHERE left(n.nspname, 3) <> 'pg_' AND n.nspname <> 'information_schema' AND (c.relowner = r.oid OR CASE
                   WHEN c.relkind = 'S' THEN has_sequence_privilege(r.oid, c.oid, 'USAGE, UPDATE')
                   WHEN c.relkind IN ('r', 'p', 'v', 'f') THEN has_table_privilege(r.oid, c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE')
                     OR has_any_column_privilege(r.oid, c.oid, 'INSERT, UPDATE')
                   ELSE FALSE END))
      OR EXISTS (SELECT 1 FROM pg_namespace n WHERE left(n.nspname, 3) <> 'pg_' AND has_schema_privilege(r.oid, n.oid, 'CREATE'))
      OR has_database_privilege(r.oid, current_database(), 'CREATE')
      OR EXISTS (SELECT 1 FROM pg_database d, aclexplode(d.datacl) a
                 WHERE d.datname = current_database() AND a.grantee = r.oid AND a.privilege_type = 'TEMPORARY'))))
"""
# The tables a search reads that exist but that this role may not read.
UNREADABLE = """
SELECT string_agg(t, ', ' ORDER BY t) FROM unnest(CAST(:tables AS text[])) t
WHERE to_regclass(t) IS NOT NULL AND NOT has_table_privilege(to_regclass(t), 'SELECT')
"""


def load_jobs(products: Iterable[Dict[str, Any]], rows: Iterable[Dict[str, Any]],
              override: Dict[str, Any]) -> tuple[List[Dict[str, Any]], Counter]:
    """One replay per request the gateway made for a product this backend did not return, and a count of
    the requests that cannot be replayed here."""
    known, jobs, seen, skipped = {p.get("id"): p for p in products}, [], set(), Counter()
    for row in rows:
        if (row.get("seen_as") or row.get("stage")) != "backend":
            continue
        if row.get("product") not in known:
            skipped["product not in the set"] += 1
            continue
        if not any(known_as(known[row["product"]]).values()):
            skipped["product without an id or a page"] += 1
            continue
        for step in row.get("steps") or []:
            if step.get("step") != "backend":
                continue
            request = step.get("request") or {}
            body, url = request.get("body"), str(request.get("url") or "no address").split("?")[0]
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
        if unreadable := await database.fetch_val(UNREADABLE, {"tables": list(SEARCH_TABLES)}):
            raise RuntimeError(f"the database role cannot read: {unreadable}")
        watch.install(agent_v2, agent_api, external_seed_search)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://recall-trace", timeout=None) as client:
            for job in jobs:
                if time.monotonic() >= stop_at:
                    break
                agent_api._EXTERNAL_SEED_SEARCH_CACHE.clear()
                agent_api._seller_exclusion.reset_state()  # after a failed read it does not ask again for a while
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
                        probe = {"position": 0, "checked": False, "error": type(exc).__name__, "failed": not _timed_out(exc)}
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
    refused: Counter = Counter()
    for name, count in REFUSED.items():  # a store's name stays in the rows
        refused["name lookups" if name.startswith(LOOKUP) else name] += count
    broken = Counter(s["failed"] for row in rows for s in row.get("steps") or [] if s.get("failed"))
    seen_as = Counter(row["seen_as"] for row in rows if row.get("seen_as"))
    for row in rows:
        for group in ("all", row["group"]):
            table.setdefault(f"{row['kind']}/{group}", Counter())[row["stage"]] += 1
    return {"event": "backend_recall_trace_summary", "replayed": len(rows), "planned": planned,
            "complete": len(rows) == planned, "skipped": dict(skipped or {}),
            "table": {k: dict(v.most_common()) for k, v in sorted(table.items())}, "seen_as": dict(seen_as.most_common()),
            "failed_reads": dict(broken.most_common()), "refused": dict(refused), "stages": STAGES,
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
            os.fchmod(target.fileno(), 0o600)  # the mode above is only for a new file
            with contextlib.redirect_stdout(nowhere):
                rows = asyncio.run(replay(jobs, pause=args.pause, max_minutes=args.max_minutes, job_seconds=args.job_seconds,
                                          on_row=lambda row: print(json.dumps(row), file=target, flush=True)))
    finally:
        alarm.cancel()
        logging.disable(quiet)
        for put_back in undo:
            put_back()
    print("RECALL_SUMMARY " + json.dumps(summarize(rows, len(jobs), skipped)), flush=True)
    # Also when the product was found: a read that failed there can lose the next one.
    failed = any("error" in (row["stage"], row.get("seen_as")) or (row.get("probe") or {}).get("failed")
                 or any(s.get("failed") for s in row["steps"]) for row in rows)
    return 1 if failed or not rows else 0


if __name__ == "__main__":
    raise SystemExit(main())

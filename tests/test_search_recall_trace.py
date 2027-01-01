"""scripts/ops/search_recall_trace.py: which step of the real search lost a known product."""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import http.server
import json
import logging
import os
import re
import socket
import threading
import time
import traceback
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from scripts.ops import search_recall_trace as trace


@pytest.fixture(autouse=True)
def _nothing_refused_yet():
    trace.REFUSED.clear()
    yield
    trace.REFUSED.clear()


def _step(name, position=0, **extra):
    return {"step": name, "rows": 80, "position": position, **extra}


def test_a_product_is_recognised_by_any_id_or_by_its_page():
    is_it = trace.matcher({"ids": ["ext_1", "prod_1"], "urls": ["https://www.shop.example/p/one/?utm=x"]})
    for row in ({"product_id": "ext_1"}, {"attached_product_key": "prod_1"}, {"product_ref": {"product_id": "ext_1"}},
                {"canonical_url": "https://shop.example/p/one?variant=2"}):
        assert is_it(row), row
    for row in ({"product_id": "ext_2"}, {"canonical_url": "https://shop.example/p/two"}, {}, None):
        assert not is_it(row), row
    with pytest.raises(ValueError):
        trace.matcher({"ids": [], "urls": ["https://shop.example/"]})


def test_each_step_is_named_by_the_last_place_the_product_appeared():
    miss, hit = _step("listings"), _step("listings", 7)
    built, loaded = _step("built", 7), _step("loaded", 7)
    cases = {
        "returned": trace.classify([miss], returned=3),
        "error": trace.classify([hit], returned=0, error="http_500"),
        "timeout": trace.classify([_step("listings", incomplete=True)], returned=0),
        "outside_batch": trace.classify([miss], returned=0, probe={"position": 474, "checked": True}),
        "title_page": trace.classify([_step("title")], returned=0, probe={"position": 5, "checked": True, "title_page": True}),
        **{reason: trace.classify([miss], returned=0, probe={"position": 0, "checked": True, "reason": reason})
           for reason in ("no_match", "too_deep", "held_back", "not_in_table")},
        "not_recalled": trace.classify([miss], returned=0, probe={"position": 0, "checked": False}),
        "not_searched": trace.classify([], returned=0),
        "build": trace.classify([hit, _step("built"), _step("loaded")], returned=0),
        "load_filter": trace.classify([hit, built, _step("loaded")], returned=0),
        "ranking": trace.classify([hit, built, loaded], returned=0),
    }
    assert {k: v for k, v in cases.items() if k != v} == {}
    assert set(cases) | {"inconclusive"} == set(trace.STAGES)
    assert trace.classify([_step("connected", 4)], returned=0) == "ranking"
    assert trace.classify([_step("title", 4)], returned=0) == "build"
    # A failed read proves nothing, whatever another one found.
    assert trace.classify([hit, _step("built", failed="KeyError")], returned=0) == "error"
    assert trace.classify([_step("listings", failed="UndefinedColumnError")], returned=0) == "error"
    assert trace.classify([miss], returned=0, probe={"position": 0, "checked": False, "reason": "no_match"}) == "not_recalled"
    # One that did not finish matters only where it could have lost this product.
    late = lambda step, **extra: _step(step, incomplete=True, **extra)  # noqa: E731
    for steps, stage in (([hit, late("built")], "timeout"), ([hit, late("connected")], "build"), ([miss, late("built")], "not_recalled"),
                         ([hit, built, late("built")], "load_filter"), ([hit, built, loaded, late("listings")], "ranking"),
                         ([miss, _step("built", failed="ValueError")], "not_recalled"), ([hit, built, _step("built", failed="ValueError")], "load_filter"),
                         ([hit, late("database", during="built")], "timeout"), ([hit, built, loaded, late("database", during="built")], "ranking"),
                         ([hit, built, loaded, late("database", during=None)], "timeout"), ([miss, late("database", during="connected")], "timeout"),
                         ([hit, built, loaded, _step("database", during="connected", failed="X")], "error"),
                         ([hit, late("database", during="title"), late("title"), built, loaded], "ranking"), ([miss, late("database", during="title")], "timeout"),
                         # The store products' own checks can only lose a store product, once it was read.
                         ([hit, built, loaded, late("database", during="store_checks")], "ranking"), ([hit, late("database", during="store_checks")], "build"),
                         ([miss, late("database", during="store_checks")], "not_recalled"), ([_step("connected", 3), late("database", during="store_checks")], "timeout"),
                         ([_step("cached", 3), late("database", during="store_checks")], "timeout"),
                         ([_step("connected", 3), hit, built, loaded, late("database", during="store_checks")], "ranking"),
                         # Once the page is cut nothing can lose a product, but a failure there still counts.
                         ([hit, built, loaded, late("database", during=None, late=True)], "ranking"), ([_step("connected", 3), late("database", during=None, late=True)], "ranking"),
                         ([miss, late("built", late=True), _step("loaded", 7, late=True)], "not_recalled"), ([hit, built, loaded, _step("database", failed="X", late=True)], "error")):
        assert trace.classify(steps, returned=0) == stage, steps


def test_only_this_routes_misses_are_replayed_and_the_rest_are_counted():
    def row(stage, query, url=trace.ROUTE, **context):
        return {"product": "k1", "stage": stage, "kind": "title", "group": "other", "steps": [{"step": "backend", "request": {
            "url": url, "body": {"query": query, "request_context": {"channel": "recall-trace", **context}} if query else None}}]}

    rows = [row("backend", "a", request_id="1"), row("backend", "a", request_id="2"), row("backend", "a", country="SG"), row("backend", "b"),
            row("found", "c"), {**row("backend", "d"), "product": "gone"}, {**row("inconclusive", "e"), "seen_as": "backend"},
            {**row("inconclusive", "f"), "seen_as": "policy"}, {**row("backend", "h"), "product": "k2"}, row("backend", None, "/agent/v1/products/search?query=private"), row("backend", "g", "/agent/shop/v1/invoke")]
    jobs, skipped = trace.load_jobs([{"id": "k1", "ids": ["p1"]}, {"id": "k2", "ids": [], "urls": ["https://shop.example/"]}, {"ids": ["p3"]}], rows, {"fast_mode": True})
    # A search that names its country only in the context keeps it, or it would be answered as US.
    assert [(j["body"]["query"], j["body"]["request_context"].get("country"), j["body"]["fast_mode"]) for j in jobs] == [
        ("a", None, True), ("a", "SG", True), ("b", None, True), ("e", None, True)]
    assert skipped == {"product not in the set": 1, "product without an id or a page": 1, "/agent/v1/products/search": 1, "/agent/shop/v1/invoke": 1}
    got = trace.summarize([], len(jobs), skipped)
    assert got["skipped"] == dict(skipped) and got["complete"] is False


async def test_a_source_that_failed_or_fell_back_is_noted(monkeypatch):
    async def fails(*_args, **_kwargs):
        raise shape

    async def store(*_args, **_kwargs):
        return [], source, None

    async def listings(**_kwargs):
        return {"rows": [], **flags}

    async def nothing(*_args, **_kwargs):
        return []

    async def cards(*_args, metrics=None, **_kwargs):
        metrics.update(counts)  # given even when the search passes none
        return []

    api, v2, sellers = _route(fetch_external_seed_rows=listings, _build_external_seed_search_candidates=cards, _load_external_seed_products_with_cache=nothing,
                              verify_merchant_active=fails, get_products_hybrid=store, _search_products_fast_mode=nothing)
    seeds, watch, before = SimpleNamespace(_title_page=fails, contextvars=contextvars), trace.Watch(), (dict(vars(api)), dict(vars(v2)), dict(vars(sellers)))
    watch.install(v2, api, seeds)

    async def named(call):
        watch.start({"ids": ["p"], "source": "listing"})
        try:
            await call()
        except Exception as exc:  # noqa: BLE001
            assert exc is shape, "the search sees the same failure"
        return trace.classify(watch.steps, returned=0)

    cancelled = type("QueryCanceledError", (Exception,), {"sqlstate": "57014"})()
    for shape, stage in ((RuntimeError(), "error"), (TimeoutError(), "timeout"), (cancelled, "timeout"), (HTTPException(500), "error"), (HTTPException(404), "not_searched")):
        assert await named(api.verify_merchant_active) == stage, shape
    shape = RuntimeError()
    assert await named(seeds._title_page) == "error"
    shape = asyncio.CancelledError()  # the search gave up waiting for it
    with pytest.raises(asyncio.CancelledError):
        await named(api.verify_merchant_active)
    assert trace.classify(watch.steps, returned=0) == "timeout"
    for counts, stage in (({}, "build"), ({"budget_exhausted": True}, "timeout"), ({"deadline_exhausted": True}, "timeout"),
                          ({"build_deadline_skips": 2}, "timeout"), ({"build_exception_reasons": {"KeyError": 1}}, "error")):
        watch.start({"ids": ["p"], "source": "listing"})
        watch.note("listings", [{"id": "p"}])
        await api._build_external_seed_search_candidates()
        assert trace.classify(watch.steps, returned=0) == stage, counts
    # The live store read is refused here, so its cached answer is not the whole store.
    for source, stage in (("realtime_with_cache_fallback", "timeout"), ("cache_fallback", "timeout"),
                          ("realtime_budget_exhausted_stale_cache", "timeout"), ("cache", "not_recalled"), ("realtime", "not_recalled"), ("error", "error")):
        assert await named(api.get_products_hybrid) == stage, source
    for flag, stage in [(name, "timeout") for name in trace.INCOMPLETE] + [("table_missing", "error"), ("title_capped", "not_recalled")]:
        flags = {flag: True}
        assert await named(api.fetch_external_seed_rows) == stage, flag
    assert api._schedule_external_seed_cache_refresh() is False, "no refresh is started for a later search"
    watch.restore()
    assert (vars(api), vars(v2), vars(sellers), seeds.contextvars) == (*before, contextvars)


def _route(**replaced):
    """Stand-ins for the names the watch wraps, each answering nothing."""
    async def nothing(*_args, **_kwargs):
        return None

    names = ("fetch_external_seed_rows", "_build_external_seed_search_candidates", "_load_external_seed_products_with_cache", "verify_merchant_active", "get_products_hybrid",
             "_search_products_fast_mode", "_schedule_external_seed_cache_refresh", "hydrate_quality_and_enrichment", "enrich_product_cards_with_payment_offers")
    sellers = SimpleNamespace(connected_filter=replaced.pop("connected_filter", nothing), contextvars=contextvars)
    v2 = SimpleNamespace(agent_v1_search_products=replaced.pop("agent_v1_search_products", nothing))
    return SimpleNamespace(**{**dict.fromkeys(names, nothing), **replaced}, _seller_exclusion=sellers), v2, sellers


async def test_a_read_that_ran_out_of_time_carries_the_step_it_belongs_to():
    timed_out = type("QueryCanceledError", (Exception,), {"sqlstate": "57014"})()

    async def cut(*_args, **_kwargs):
        watch.broken(timed_out, "SELECT 1")

    def alone(module):
        async def run(*_args, **_kwargs):  # in an empty context, as the title read and the sellers' refresh do
            await asyncio.create_task(cut(), context=module.contextvars.Context())
            return [], False
        return run

    async def search(*_args, **_kwargs):
        await cut()
        await api.hydrate_quality_and_enrichment()
        await api._seller_exclusion.connected_filter()
        await seeds._title_page()
        if offers:
            await api.enrich_product_cards_with_payment_offers()
        if breaks:
            raise RuntimeError

    api, v2, sellers = _route(hydrate_quality_and_enrichment=cut, enrich_product_cards_with_payment_offers=cut, agent_v1_search_products=search)
    seeds, watch = SimpleNamespace(contextvars=contextvars), trace.Watch()
    sellers.connected_filter, seeds._title_page = alone(sellers), alone(seeds)
    watch.install(v2, api, seeds)
    try:
        for offers, breaks in ((True, False), (False, False), (False, True)):
            watch.start({"ids": ["p"], "source": "listing"})
            with pytest.raises(RuntimeError) if breaks else contextlib.nullcontext():
                await v2.agent_v1_search_products()
            await cut()
            # What comes after the offers, or after the search itself, is late.
            assert [(s["during"], s.get("late", False)) for s in watch.steps if s["step"] == "database"] == [
                (None, False), ("store_checks", False), ("store_checks", False), ("title", False), *[(None, True)] * (2 if offers else 1)]
    finally:
        watch.restore()
    assert trace.DURING.get() is None


def test_only_missing_objects_and_refusals_are_named():
    def error(message, state=None):
        return type("Broken", (Exception,), {"sqlstate": state})(message)

    for message, state in (('relation "seeds" does not exist', "42P01"), ('column "seeds" does not exist', "42703"), ("function seeds(text) does not exist", "42883"),
                           ("permission denied for table seeds", "42501"), ('schema "seeds" does not exist', "3F000")):
        assert trace._named(error(message, state)) == "Broken on seeds"
    # Any other message can quote a value: here, words of the query.
    for state in (None, "22021", "22P02", "23505"):
        assert trace._named(error("invalid input for query argument $1: 'steel table zebrawood \\ud83d'", state)) == "Broken"


async def test_the_statement_the_depth_check_narrows_must_be_the_one_it_knows():
    async def sent(statement, _values):
        return [statement]

    for statement, right in (("SELECT 1 FROM external_product_seeds WHERE x", True), ("SELECT 1 FROM external_product_seeds AS s WHERE x", False),
                             ("SELECT 1 FROM external_product_seeds WHERE x UNION SELECT 1 FROM external_product_seeds WHERE y", False)):
        narrowed = trace._OnlyRows(SimpleNamespace(fetch_all=sent), ["s1"], [])
        if right:
            assert "external_product_seeds.id IN (" in (await narrowed.fetch_all(statement))[0]
        else:
            with pytest.raises(RuntimeError, match="not the one this check narrows"):
                await narrowed.fetch_all(statement)


# The product is row 7. The batch is the rows after the offset, up to the limit.
@pytest.mark.parametrize("title,limit,offset,stage", [
    (True, 80, 0, "title_page"), (True, 6, 0, "outside_batch"), (True, 7, 0, "title_page"), (False, 80, 0, "outside_batch"),
    (True, 5, 2, "title_page"), (True, 4, 2, "outside_batch"), (True, 80, 6, "title_page"), (True, 80, 7, "outside_batch")])
async def test_the_depth_check_reads_afresh_and_says_when_a_title_page_hid_the_product(title, limit, offset, stage):
    asked = []

    async def listings(**kwargs):
        asked.append(kwargs)
        return {"rows": [{"id": f"s{i}"} for i in range(1, 8)]} if len(asked) > 1 else {"rows": [], "title_matched": title}

    api, v2, _ = _route(fetch_external_seed_rows=listings)
    seeds, watch = SimpleNamespace(contextvars=contextvars, fetch_external_seed_rows=listings, EXTERNAL_SEED_SERVING_SELECT_LIST="", _title_page=listings), trace.Watch()
    watch.install(v2, api, seeds)
    try:
        watch.start({"ids": ["s7"], "source": "listing"})
        await api.fetch_external_seed_rows(limit=limit, offset=offset, title_page_end=20, deadline=time.perf_counter() - 5, read_window=object(), include_total_count=True,
                                           query_timeout_seconds=0.3, query="bottle")
        probe = await watch.probe(seeds)
    finally:
        watch.restore()
    # The search's own time limit is spent by now, so the check has its own.
    assert asked[1] == {"limit": trace.DEEP, "offset": 0, "title_page_end": 0, "deadline": None, "read_window": None, "include_total_count": False,
                        "query_timeout_seconds": 15.0, "query": "bottle"}
    assert probe["position"] == 7 and trace.classify([_step("title" if title else "listings")], returned=0, probe=probe) == stage


async def test_the_depth_check_never_repeats_an_earlier_searchs_reads():
    async def listings(**kwargs):
        return {"rows": [{"id": "s1"}], "title_matched": kwargs["title"]}

    api, v2, _ = _route(fetch_external_seed_rows=listings)
    seeds, watch = SimpleNamespace(contextvars=contextvars, fetch_external_seed_rows=listings, EXTERNAL_SEED_SERVING_SELECT_LIST="", _title_page=listings), trace.Watch()
    watch.install(v2, api, seeds)
    try:
        for title in (True, False):
            watch.start({"ids": ["s1"], "source": "listing"})
            await api.fetch_external_seed_rows(limit=5, title=title)
            assert (await watch.probe(seeds))["position"] == 1
            watch.start({"ids": ["s1"], "source": "listing"})
            probe = await watch.probe(seeds)
            assert (probe["reads"], probe["position"], probe["checked"]) == ([], 0, False)
    finally:
        watch.restore()


async def test_what_a_search_leaves_running_is_ended():
    before = asyncio.all_tasks()
    left = asyncio.create_task(asyncio.sleep(60))
    await trace._settle(before)
    assert left.cancelled() and asyncio.current_task() in before


def test_the_summary_holds_counts_never_a_query():
    rows = [{"kind": "title", "group": g, "stage": s, "query": "Private Words"} for g, s in (("beauty", "ranking"), ("other", "ranking"))]
    got = trace.summarize(rows, 3)
    assert got["table"]["title/all"] == {"ranking": 2} and got["planned"] == 3 and got["replayed"] == 2
    assert "Private" not in json.dumps(got)


def test_only_the_database_can_be_reached(tmp_path):
    with socket.socket() as server, socket.socket() as other:
        for s in (server, other):
            s.bind(("127.0.0.1", 0))
            s.listen(1)
        undo = trace.fence_network(f"postgresql://u@127.0.0.1:{server.getsockname()[1]}/x")
        try:
            for name in ("connect", "connect_ex"):
                for family, address in ((socket.AF_INET, ("203.0.113.9", 443)), (socket.AF_INET, other.getsockname()),
                                        (socket.AF_UNIX, "/tmp/recall-other.sock")):
                    with socket.socket(family) as sock, pytest.raises(ConnectionRefusedError, match="not allowed"):
                        getattr(sock, name)(address)
            with socket.socket() as sock:
                sock.connect(server.getsockname())
        finally:
            undo()
    assert trace.REFUSED["203.0.113.9:443"] == 2 and trace.REFUSED["/tmp/recall-other.sock"] == 2
    assert "guard" not in socket.socket.connect.__qualname__


def test_only_the_databases_own_name_is_looked_up(monkeypatch):
    asked = []
    names = ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr")
    for name in names:
        monkeypatch.setattr(socket, name, lambda host, *_a, **_k: asked.append(host) or [(0, 0, 0, "", ("203.0.113.5", 5432))])
    faked = [getattr(socket, name) for name in names]
    undo = trace.fence_network("postgresql://u@db.example/x")
    asked.clear()
    try:
        for name in names:
            for host in ("private-store.example", b"private-store.example"):
                with pytest.raises(socket.gaierror, match="not allowed"):
                    getattr(socket, name)(host, *([443] if name == "getaddrinfo" else []))
        for host in ("db.example", "DB.example", "203.0.113.9", "::1", "localhost", None):
            socket.getaddrinfo(host, 1)
    finally:
        undo()
    assert asked == ["db.example", "DB.example", "203.0.113.9", "::1", "localhost", None]
    assert trace.REFUSED == {"lookup of private-store.example": 8} and [getattr(socket, name) for name in names] == faked
    printed = trace.summarize([], 0)
    assert printed["refused"] == {"name lookups": 8} and "private-store" not in json.dumps(printed)


@pytest.mark.parametrize("password", ["zebra/9", "9/zebra", "zebra?9", "zebra#9", "9/x/zebra", "zebra[", "zebra\u2100"])
def test_a_password_that_breaks_the_address_is_not_quoted(password):
    with pytest.raises(RuntimeError) as told:
        trace.fence_network(f"postgresql://u:{password}@db.example/x")
    assert "percent-encode" in str(told.value) and "zebra" not in "".join(traceback.format_exception(told.value))


def test_the_database_address_is_exact():
    assert trace.database_addresses("postgresql://u@127.0.0.1/x") == {("127.0.0.1", 5432)}
    assert trace.database_addresses("postgresql://u@/x?host=/cloudsql/a:b:c") == {"/cloudsql/a:b:c/.s.PGSQL.5432"}


def test_a_proxy_on_this_machine_carries_nothing(monkeypatch):
    import httpx

    carried = []

    class Proxy(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            carried.append(self.path)
            self.send_response(200)
            self.end_headers()

        do_CONNECT = do_GET

        def log_message(self, *_args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Proxy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    via, names = f"http://127.0.0.1:{server.server_port}", ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")
    for name in names:
        monkeypatch.setenv(name, via)
    undo = trace.fence_network("postgresql://u@127.0.0.1:1/x")
    try:
        assert not [name for name in names if name in os.environ]
        for proxy in (None, via):  # cleared, then asked for by name
            for scheme in ("http", "https"):
                with httpx.Client(proxy=proxy, timeout=2) as client, pytest.raises(httpx.ConnectError):
                    client.get(f"{scheme}://127.0.0.2/")  # the suite's own guard lets loopback by
    finally:
        undo()
        server.shutdown()
        server.server_close()
    assert carried == []
    assert trace.REFUSED[via[7:]] == 2 and trace.REFUSED.total() == 4


@pytest.fixture()
def shop(monkeypatch):
    """The real route over a fake table of 300 bottles, newest first. Returns the reads it was asked for."""
    from db.database import database
    from routes import agent_api
    from services import external_seed_search

    async def nothing(*_args, **_kwargs):
        return None

    async def state(query, *_args, **_kwargs):
        return {trace.CAN_WRITE: shop.can_write, trace.UNREADABLE: shop.unreadable}.get(query, shop.read_only)

    async def rows_of(query, values=None, **_kwargs):
        # The only row the depth check looks up that no read returns.
        return [{"id": "s901", "external_product_id": "ext_901"}] if "ILIKE ANY" in str(query) and values["ids"] == ["ext_901"] else []

    asked = []

    async def seeds(**kwargs):
        asked.append(kwargs)
        if shop.on_read:
            await shop.on_read(kwargs)
        rows = [{"id": f"s{i}", "external_product_id": f"ext_{i}", "market": "US", "title": f"Steel Water Bottle {i}",
                 "canonical_url": f"https://shop.example/p/{i}", "destination_url": f"https://shop.example/p/{i}", "domain": "shop.example",
                 "price_amount": 20.0, "price_currency": "USD", "availability": "in_stock", "status": "active", "image_url": None,
                 "seed_data": {"title": f"Steel Water Bottle {i}"}} for i in range(300)]
        return {"rows": rows[: kwargs["limit"]], "total_count": 300, "query_ms": 1, "query_timeout": False, "table_missing": False}

    shop.read_only, shop.can_write, shop.unreadable, shop.on_read = "on", False, None, None
    monkeypatch.setattr(database, "connect", nothing)
    monkeypatch.setattr(database, "disconnect", nothing)
    monkeypatch.setattr(database, "fetch_val", state)
    monkeypatch.setattr(database, "fetch_all", rows_of)
    monkeypatch.setattr(database, "fetch_one", nothing)
    monkeypatch.setattr(database, "execute", nothing)
    monkeypatch.setattr(database, "execute_many", nothing)
    monkeypatch.setattr(agent_api, "fetch_external_seed_rows", seeds)
    monkeypatch.setattr(external_seed_search, "fetch_external_seed_rows", seeds)
    monkeypatch.setattr(agent_api, "AGENT_EXTERNAL_SEED_CACHE_ENABLED", True)
    return asked


def _jobs(*numbers):
    return [{"product": {"id": f"k{n}", "ids": [f"ext_{n}"], "source": "listing"}, "group": "other", "kind": "title",
             "body": {"query": "steel water bottle", "market": "US", "limit": 20, "search_all_merchants": True}} for n in numbers]


def test_the_real_route_names_the_step(shop):
    from routes import agent_api
    from services import external_seed_search

    before = (agent_api.fetch_external_seed_rows, agent_api._load_external_seed_products_with_cache,
              external_seed_search.EXTERNAL_SEED_SERVING_SELECT_LIST)
    rows = asyncio.run(trace.replay(_jobs(2, 60, 250, 900, 901), pause=0))
    assert [(r["stage"], r["error"] if "error" in r else None) for r in rows] == [
        ("returned", None), ("ranking", None), ("outside_batch", None), ("not_in_table", None), ("no_match", None)]
    assert rows[2]["probe"]["position"] == 251 and rows[2]["returned"] == 20
    assert [s["step"] for s in rows[0]["steps"]] == ["listings", "built", "loaded"]
    # The same words four times: each search read again, none was answered by the listing cache.
    assert all(any(s["step"] == "listings" for s in r["steps"]) for r in rows)
    assert before == (agent_api.fetch_external_seed_rows, agent_api._load_external_seed_products_with_cache,
                      external_seed_search.EXTERNAL_SEED_SERVING_SELECT_LIST), "everything is put back"


def test_a_miss_is_not_blamed_on_search_when_our_guard_refused_something(shop, monkeypatch):
    from routes import agent_api

    real, asked = agent_api._build_external_seed_search_candidates, []

    async def also_asks_elsewhere(*args, **kwargs):
        asked.append(1)
        if len(asked) == 2:
            with socket.socket() as sock, pytest.raises(ConnectionRefusedError):
                sock.connect(("127.0.0.2", 443))
        return await real(*args, **kwargs)

    monkeypatch.setattr(agent_api, "_build_external_seed_search_candidates", also_asks_elsewhere)
    undo = trace.fence_network("postgresql://u@127.0.0.1:1/x")
    try:
        rows = asyncio.run(trace.replay(_jobs(250, 251, 900, 2), pause=0))
    finally:
        undo()
    assert [(r["stage"], r.get("seen_as")) for r in rows] == [
        ("outside_batch", None), ("inconclusive", "outside_batch"), ("inconclusive", "not_in_table"), ("returned", None)]
    assert [r.get("guard") for r in rows] == [None, {"hosts": ["127.0.0.2:443"], "earlier": False}] + [{"hosts": [], "earlier": True}] * 2
    got = trace.summarize(rows, 4)
    assert got["seen_as"] == {"outside_batch": 1, "not_in_table": 1} and got["refused"] == {"127.0.0.2:443": 1}


def test_it_refuses_a_session_or_a_role_that_could_write_or_not_read(shop):
    for name, value, message in (("read_only", "off", "not read-only"), ("can_write", True, "role can write"), ("can_write", None, "role can write"),
                                 ("unreadable", "products_cache", "cannot read: products_cache")):
        fake = globals()["shop"]
        before = getattr(fake, name)
        setattr(fake, name, value)
        with pytest.raises(RuntimeError, match=message):
            asyncio.run(trace.replay(_jobs(2), pause=0))
        setattr(fake, name, before)
    assert shop == []


def _slow(numbers):
    """Reads hang, as they do behind a locked table, for the searches at these places."""
    count = []

    async def on_read(_asked):
        count.append(1)
        if len(count) in numbers:
            await asyncio.sleep(60)
    return on_read


@pytest.fixture
def replay_deadlines(shop, monkeypatch):
    # Test replay's 4s job and 5s run limits. The route's separate 800ms card
    # budget can truncate the healthy search before it builds the 61st listing.
    from routes import agent_api

    monkeypatch.setattr(agent_api, "AGENT_EXTERNAL_SEED_GENERAL_BUDGET_MS", 5000)


def test_a_stuck_search_ends_at_its_own_limit_and_the_next_one_runs(replay_deadlines):
    globals()["shop"].on_read = _slow({1})
    started = time.monotonic()
    rows = asyncio.run(trace.replay(_jobs(2, 60), pause=0, job_seconds=4.0))
    assert [r["stage"] for r in rows] == ["timeout", "ranking"] and time.monotonic() - started < 40
    assert rows[1]["returned"] == 20


def test_a_stuck_search_does_not_outlast_the_run(replay_deadlines):
    globals()["shop"].on_read = _slow({2})
    started = time.monotonic()
    rows = asyncio.run(trace.replay(_jobs(60, 2, 60), pause=0, max_minutes=5 / 60))
    # The search that was cut short is not blamed, and nothing starts after the limit.
    assert [r["stage"] for r in rows] == ["ranking"] and time.monotonic() - started < 40
    assert trace.summarize(rows, 3)["complete"] is False


def test_a_stuck_depth_check_ends_too_and_is_not_an_answer(replay_deadlines):
    globals()["shop"].on_read = _slow({2})  # the search itself read once
    started = time.monotonic()
    [row] = asyncio.run(trace.replay(_jobs(901), pause=0, job_seconds=4.0))
    assert row["stage"] == "not_recalled" and row["probe"]["checked"] is False and not row["probe"]["failed"]
    assert time.monotonic() - started < 40


def test_a_failed_depth_check_is_not_an_answer_and_fails_the_run(shop, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u@127.0.0.1:1/x")

    async def second_breaks(_asked, count=[]):  # noqa: B006
        count.append(1)
        if len(count) == 2:
            raise RuntimeError("permission denied")

    globals()["shop"].on_read = second_breaks
    code, out = _run(tmp_path, 901)
    row = json.loads(out.read_text())
    assert code == 1 and row["stage"] == "not_recalled" and row["probe"]["error"] == "RuntimeError"


@pytest.mark.parametrize("flag", trace.INCOMPLETE + ("table_missing",))
@pytest.mark.parametrize("full", [0, 1, 2])  # how many reads finish first: none, the deep one, or the next too
async def test_a_depth_check_that_was_cut_short_is_not_an_answer(flag, full):
    done = []

    async def cut(**_kwargs):
        done.append(1)
        return {"rows": [], flag: len(done) > full}

    async def own(*_args):
        return [{"id": "s1", "external_product_id": "p"}]

    watch = trace.Watch()
    watch.start({"ids": ["p"], "source": "listing"})
    watch.reads.append({"limit": 80, "database": SimpleNamespace(fetch_all=own)})
    probe = await watch.probe(SimpleNamespace(fetch_external_seed_rows=cut, EXTERNAL_SEED_SERVING_SELECT_LIST="", SEED_SERVING_CURRENCY_CLAUSE="",
                                              SEED_SUPPRESSED_PRODUCT_ANTI_JOIN="", build_seed_quarantine_anti_join=str, seed_exclusion_clause=str))
    assert len(done) == (3 if full else 1)
    assert probe["checked"] is False and trace.classify([_step("listings")], returned=0, probe=probe) == "not_recalled"


def test_what_one_search_leaves_running_is_not_noted_against_the_next(shop):
    from routes import agent_api

    async def stray():
        await next_one.wait()
        await agent_api._load_external_seed_products_with_cache()

    async def leave_one(_asked, left=[]):  # noqa: B006
        if not left:
            left.append(asyncio.create_task(stray()))
        else:
            next_one.set()
            await asyncio.sleep(0.5)

    next_one = asyncio.Event()
    globals()["shop"].on_read = leave_one
    rows = asyncio.run(trace.replay(_jobs(2, 2), pause=0))
    assert [[s["step"] for s in r["steps"]] for r in rows] == [["listings", "built", "loaded"]] * 2


def _run(tmp_path, *numbers, extra=()):
    jobs = _jobs(*numbers)
    (tmp_path / "set.jsonl").write_text("".join(json.dumps(j["product"]) + "\n" for j in jobs))
    (tmp_path / "rows.jsonl").write_text("".join(json.dumps({"product": j["product"]["id"], "stage": "backend", "kind": "title", "group": "other", "steps": [
        {"step": "backend", "request": {"url": trace.ROUTE, "body": j["body"]}}]}) + "\n" for j in jobs))
    out = tmp_path / "out.jsonl"
    code = trace.main(["--set", str(tmp_path / "set.jsonl"), "--rows", str(tmp_path / "rows.jsonl"), "--out", str(out), "--pause", "0", *extra])
    return code, out


def test_the_command_guards_the_whole_run_and_prints_only_counts(shop, tmp_path, monkeypatch, capsys):
    import asyncpg

    monkeypatch.setenv("DATABASE_URL", "postgresql://u@127.0.0.1:1/x")
    during, normal = [], (socket.socket.connect, asyncpg.create_pool, asyncpg.connect, logging.root.manager.disable, os.environ.get("PGOPTIONS"))

    async def look(asked):
        print("a stray print about", asked["query"])
        logging.getLogger("search").error("query %s", asked["query"])
        with socket.socket() as sock:
            try:
                sock.connect(("127.0.0.2", 443))
            except OSError as exc:
                during.append(str(exc))
        trace.REFUSED.clear()
        during.extend("bounded" in f.__qualname__ for f in (asyncpg.create_pool, asyncpg.connect))
        during.append(os.environ.get("PGOPTIONS"))
        during.append(logging.root.manager.disable)
        during.append([(a.seconds, a.stops, a.state) for a in alarms])

    class Alarm:
        def __init__(self, seconds, stops, args):
            self.seconds, self.stops, self.state = seconds, (stops, args), "made"
            alarms.append(self)

        def start(self):
            self.state = "started"

        def cancel(self):
            self.state = "cancelled"

    alarms = []
    monkeypatch.setattr(trace.threading, "Timer", Alarm)
    globals()["shop"].on_read = look
    (tmp_path / "out.jsonl").write_text("an older run\n")
    (tmp_path / "out.jsonl").chmod(0o644)
    code, out = _run(tmp_path, 60)
    assert code == 0 and during == ["recall trace: host not allowed", True, True, "-c default_transaction_read_only=on -c statement_timeout=20000", logging.CRITICAL,
                                    [(30 * 60 + 60, (os._exit, (3,)), "started")]]
    assert [a.state for a in alarms] == ["cancelled"]
    assert normal == (socket.socket.connect, asyncpg.create_pool, asyncpg.connect, logging.root.manager.disable, os.environ.get("PGOPTIONS")), "all put back"
    printed = capsys.readouterr()
    assert printed.out.startswith("RECALL_SUMMARY {") and printed.out.count("\n") == 1
    assert "steel water" not in (printed.out + printed.err).lower()
    assert json.loads(out.read_text())["stage"] == "ranking" and out.stat().st_mode & 0o777 == 0o600
    with pytest.raises(SystemExit):
        trace.main(["--set", "a", "--rows", "b"])
    # A new file is private from the moment it exists.
    out.unlink()
    globals()["shop"].on_read = None
    monkeypatch.setattr(os, "fchmod", lambda *_args: None)
    assert _run(tmp_path, 60)[1].stat().st_mode & 0o777 == 0o600


def test_no_search_starts_once_the_time_is_up(shop, monkeypatch):
    began, real = [], trace.Watch.start
    monkeypatch.setattr(trace.Watch, "start", lambda self, product: (began.append(product), real(self, product)) and None)
    assert asyncio.run(trace.replay(_jobs(2, 60), pause=0, max_minutes=0)) == [] and began == []


def test_the_command_fails_when_a_read_failed_or_nothing_ran(shop, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u@127.0.0.1:1/x")

    async def broken(_asked):
        raise RuntimeError("column does not exist")

    globals()["shop"].on_read = broken
    code, out = _run(tmp_path, 60, 2)
    assert code == 1 and [json.loads(line)["stage"] for line in out.read_text().splitlines()] == ["error", "error"]
    assert _run(tmp_path)[0] == 1


@pytest.mark.parametrize("row,code", [
    ({"stage": "ranking"}, 0), ({"stage": "timeout"}, 0), ({"stage": "error"}, 1), ({"stage": "inconclusive", "seen_as": "error"}, 1),
    ({"stage": "inconclusive", "seen_as": "timeout"}, 0), ({"stage": "returned", "steps": [{"step": "database", "failed": "X"}]}, 1),
])
def test_the_exit_code_says_whether_every_read_worked(shop, tmp_path, monkeypatch, capsys, row, code):
    async def replayed(*_args, **_kwargs):
        return [{"kind": "title", "group": "other", "steps": [], **row}]

    monkeypatch.setenv("DATABASE_URL", "postgresql://u@127.0.0.1:1/x")
    monkeypatch.setattr(trace, "replay", replayed)
    assert _run(tmp_path, 2)[0] == code


def test_the_start_check_names_every_table_a_search_reads(shop, monkeypatch):
    from db.database import database
    from services import outbound_links_service

    monkeypatch.setattr(outbound_links_service, "_ALLOWED_DOMAIN_CACHE", {})  # another test may have filled it
    for switch in ("SELLER_EXCLUSION", "AGENT_V2_PUBLIC_SEED_LOOKUP_ENABLED"):
        monkeypatch.setenv(switch, "1")
    sent, item = [], {"id": "c1", "platform": "shopify", "merchant_id": "m1", "title": "Steel Bottle", "price": 20.0, "currency": "USD",
                      "inventory_quantity": 5, "in_stock": True, "status": "active"}

    async def one(query, *_args, **_kwargs):
        sent.append(str(query))
        return {"merchant_id": "m1", "status": "active"} if "merchant_onboarding" in str(query) else None

    async def many(query, *_args, **_kwargs):
        sent.append(str(query))
        return [{"product_data": item}] if "FROM products_cache" in str(query) else []

    monkeypatch.setattr(database, "fetch_one", one)
    monkeypatch.setattr(database, "fetch_all", many)
    store = {**_jobs(2)[0], "body": {"query": "steel bottle", "market": "US", "limit": 5, "merchant_id": "m1"}}
    rows = asyncio.run(trace.replay([*_jobs(2), store], pause=0))
    assert [s["step"] for s in rows[1]["steps"]][:1] == ["connected"]
    read = {name.lower() for name in re.findall(r"\b(?:FROM|JOIN)\s+(?:public\.)?([a-z_]+)", "\n".join(sent), re.I)}
    assert {"outbound_link_allowed_domains", "merchant_onboarding", "merchant_stores", "products_cache", "seller_admissions"} <= read <= set(trace.SEARCH_TABLES)


async def test_only_the_ordinary_read_is_repeated_when_both_ran():
    asked = []

    async def listings(**kwargs):
        asked.append(kwargs)
        return {"rows": [{"id": "s7"}]} if len(asked) > 2 else {"rows": [], "title_matched": len(asked) == 1}

    api, v2, _ = _route(fetch_external_seed_rows=listings)
    seeds, watch = SimpleNamespace(contextvars=contextvars, fetch_external_seed_rows=listings, EXTERNAL_SEED_SERVING_SELECT_LIST="", _title_page=listings), trace.Watch()
    watch.install(v2, api, seeds)
    try:
        watch.start({"ids": ["s7"], "source": "listing"})
        for query in ("title page, then dropped", "ordinary"):
            await api.fetch_external_seed_rows(limit=80, query=query)
        probe = await watch.probe(seeds)
    finally:
        watch.restore()
    assert [a["query"] for a in asked[2:]] == ["ordinary"] and "title_page" not in probe


def test_the_excluded_sellers_are_read_again_for_every_search(shop, monkeypatch):
    from db.database import database

    monkeypatch.setenv("AGENT_V2_PUBLIC_SEED_LOOKUP_ENABLED", "1")
    refused, real = [], database.fetch_all

    async def many(query, *args, **kwargs):
        if "seller_admissions" in str(query):
            refused.append(1)
            raise RuntimeError("permission denied")
        return await real(query, *args, **kwargs)

    monkeypatch.setattr(database, "fetch_all", many)
    asyncio.run(trace.replay(_jobs(2, 60, 2), pause=0))
    assert len(refused) == 3, "a failure is not remembered for the next search"


def test_store_checks_that_ran_out_of_time_do_not_hide_a_listings_rank(shop, monkeypatch):
    from db.database import database
    from routes import agent_api

    current, real, listed = [], trace.Watch.start, database.fetch_all
    monkeypatch.setattr(trace.Watch, "start", lambda self, product: (current.append(self), real(self, product)) and None)

    async def many(query, *args, **kwargs):
        return [{"merchant_id": "m1"}] if "merchant_onboarding" in str(query) else await listed(query, *args, **kwargs)

    async def store(*_args, **_kwargs):
        items = [{"id": f"c{i}", "product_id": f"c{i}", "platform": "shopify", "merchant_id": "m1", "title": f"Steel Water Bottle c{i}", "price": 20.0, "currency": "USD",
                  "inventory_quantity": 5, "in_stock": True, "status": "active"} for i in range(40)]
        return [SimpleNamespace(**item, model_dump=lambda item=item: dict(item)) for item in items], "cache", None

    async def active(*_args, **_kwargs):
        return {"merchant_id": "m1", "status": "active"}

    async def slow(_features):
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError as exc:  # as the driver reports it
            current[-1].broken(exc, "SELECT content_quality_score")
            raise

    monkeypatch.setenv("AGENT_RANKING_HYDRATE_TIMEOUT_S", "0.2")
    monkeypatch.setattr(database, "fetch_all", many)
    for name, stand_in in (("verify_merchant_active", active), ("get_products_hybrid", store), ("hydrate_quality_and_enrichment", slow)):
        monkeypatch.setattr(agent_api, name, stand_in)
    jobs = _jobs(60, 1)
    jobs[1]["product"].update(ids=["c39"], source="connected")
    rows = asyncio.run(trace.replay(jobs, pause=0))
    assert all(any(s.get("during") == "store_checks" and s.get("incomplete") for s in r["steps"]) for r in rows)
    assert [r["stage"] for r in rows] == ["ranking", "timeout"]

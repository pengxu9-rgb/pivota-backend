"""scripts/ops/search_recall_trace.py: which step of the real search lost a known product."""
from __future__ import annotations

import asyncio
import http.server
import json
import logging
import os
import socket
import threading
import time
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
        "no_match": trace.classify([miss], returned=0, probe={"position": 0, "checked": True}),
        "too_deep": trace.classify([miss], returned=0, probe={"position": 0, "checked": True, "too_deep": True}),
        "held_back": trace.classify([miss], returned=0, probe={"position": 0, "checked": True, "held_by": "currency"}),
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
    assert trace.classify([miss], returned=0, probe={"position": 0, "checked": False, "too_deep": True}) == "not_recalled"


def test_only_this_routes_misses_are_replayed_and_the_rest_are_counted():
    def row(stage, query, url=trace.ROUTE, **context):
        return {"product": "k1", "stage": stage, "kind": "title", "group": "other", "steps": [{"step": "backend", "request": {
            "url": url, "body": {"query": query, "request_context": {"channel": "recall-trace", **context}} if query else None}}]}

    rows = [row("backend", "a", request_id="1"), row("backend", "a", request_id="2"), row("backend", "a", country="SG"), row("backend", "b"),
            row("found", "c"), {**row("backend", "d"), "product": "gone"}, {**row("inconclusive", "e"), "seen_as": "backend"},
            {**row("inconclusive", "f"), "seen_as": "policy"}, row("backend", None, "/agent/v1/products/search"), row("backend", "g", "/agent/shop/v1/invoke")]
    jobs, skipped = trace.load_jobs([{"id": "k1", "ids": ["p1"]}], rows, {"fast_mode": True})
    # A search that names its country only in the context keeps it, or it would be answered as US.
    assert [(j["body"]["query"], j["body"]["request_context"].get("country"), j["body"]["fast_mode"]) for j in jobs] == [
        ("a", None, True), ("a", "SG", True), ("b", None, True), ("e", None, True)]
    assert skipped == {"product not in the set": 1, "/agent/v1/products/search": 1, "/agent/shop/v1/invoke": 1}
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

    api = SimpleNamespace(fetch_external_seed_rows=listings, _build_external_seed_search_candidates=nothing, _load_external_seed_products_with_cache=nothing,
                          verify_merchant_active=fails, get_products_hybrid=store, _search_products_fast_mode=nothing, _schedule_external_seed_cache_refresh=nothing)
    seeds, watch, before = SimpleNamespace(_title_page=fails), trace.Watch(), dict(vars(api))
    watch.install(api, seeds)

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
    # The live store read is refused here, so its cached answer is not the whole store.
    for source, stage in (("realtime_with_cache_fallback", "timeout"), ("cache_fallback", "timeout"), ("cache", "not_recalled"), ("realtime", "not_recalled")):
        assert await named(api.get_products_hybrid) == stage, source
    for flag, stage in [(name, "timeout") for name in trace.INCOMPLETE] + [("table_missing", "error"), ("title_capped", "not_recalled")]:
        flags = {flag: True}
        assert await named(api.fetch_external_seed_rows) == stage, flag
    assert api._schedule_external_seed_cache_refresh() is False, "no refresh is started for a later search"
    watch.restore()
    assert vars(api) == before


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

    async def none(*_args, **_kwargs):
        return []

    async def state(query, *_args, **_kwargs):
        return shop.can_write if query == trace.CAN_WRITE else shop.read_only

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

    shop.read_only, shop.can_write, shop.on_read = "on", False, None
    monkeypatch.setattr(database, "connect", nothing)
    monkeypatch.setattr(database, "disconnect", nothing)
    monkeypatch.setattr(database, "fetch_val", state)
    monkeypatch.setattr(database, "fetch_all", none)
    monkeypatch.setattr(database, "fetch_one", nothing)
    monkeypatch.setattr(database, "execute", nothing)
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
    rows = asyncio.run(trace.replay(_jobs(2, 60, 250, 900), pause=0))
    assert [(r["stage"], r["error"] if "error" in r else None) for r in rows] == [
        ("returned", None), ("ranking", None), ("outside_batch", None), ("no_match", None)]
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
        ("outside_batch", None), ("inconclusive", "outside_batch"), ("inconclusive", "no_match"), ("returned", None)]
    assert [r.get("guard") for r in rows] == [None, {"hosts": ["127.0.0.2:443"], "earlier": False}] + [{"hosts": [], "earlier": True}] * 2
    got = trace.summarize(rows, 4)
    assert got["seen_as"] == {"outside_batch": 1, "no_match": 1} and got["refused"] == {"127.0.0.2:443": 1}


def test_it_refuses_a_session_or_a_role_that_could_write(shop):
    for name, value, message in (("read_only", "off", "not read-only"), ("can_write", True, "role can write"), ("can_write", None, "role can write")):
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


def test_a_stuck_search_ends_at_its_own_limit_and_the_next_one_runs(shop):
    globals()["shop"].on_read = _slow({1})
    started = time.monotonic()
    rows = asyncio.run(trace.replay(_jobs(2, 60), pause=0, job_seconds=1.0))
    assert [r["stage"] for r in rows] == ["timeout", "ranking"] and time.monotonic() - started < 10


def test_a_stuck_search_does_not_outlast_the_run(shop):
    globals()["shop"].on_read = _slow({2})
    started = time.monotonic()
    rows = asyncio.run(trace.replay(_jobs(60, 2, 60), pause=0, max_minutes=1.5 / 60))
    # The search that was cut short is not blamed, and nothing starts after the limit.
    assert [r["stage"] for r in rows] == ["ranking"] and time.monotonic() - started < 10
    assert trace.summarize(rows, 3)["complete"] is False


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

    globals()["shop"].on_read = look
    code, out = _run(tmp_path, 60)
    assert code == 0 and during == ["recall trace: host not allowed", True, True]
    assert normal == (socket.socket.connect, asyncpg.create_pool, asyncpg.connect, logging.root.manager.disable, os.environ.get("PGOPTIONS")), "all put back"
    printed = capsys.readouterr()
    assert printed.out.startswith("RECALL_SUMMARY {") and printed.out.count("\n") == 1
    assert "steel water" not in (printed.out + printed.err).lower()
    assert json.loads(out.read_text())["stage"] == "ranking" and out.stat().st_mode & 0o777 == 0o600
    with pytest.raises(SystemExit):
        trace.main(["--set", "a", "--rows", "b"])


def test_the_command_fails_when_a_read_failed_or_nothing_ran(shop, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u@127.0.0.1:1/x")

    async def broken(_asked):
        raise RuntimeError("column does not exist")

    globals()["shop"].on_read = broken
    code, out = _run(tmp_path, 60, 2)
    assert code == 1 and [json.loads(line)["stage"] for line in out.read_text().splitlines()] == ["error", "error"]
    assert _run(tmp_path)[0] == 1

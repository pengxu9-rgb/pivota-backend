"""scripts/ops/search_recall_trace.py: which step of the real search lost a known product."""
from __future__ import annotations

import asyncio
import http.server
import json
import os
import socket
import threading

import pytest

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


def test_only_backend_misses_are_replayed_once_and_without_the_callers_label():
    def row(stage, query):
        return {"product": "k1", "stage": stage, "kind": "title", "group": "other", "steps": [
            {"step": "backend", "request": {"body": {"query": query, "request_context": {"channel": "recall-trace"}}}}]}

    rows = [row("backend", "a"), row("backend", "a"), row("backend", "b"), row("found", "c"), {**row("backend", "d"), "product": "gone"},
            {**row("inconclusive", "b"), "seen_as": "backend"}, {**row("inconclusive", "e"), "seen_as": "backend"}, {**row("inconclusive", "f"), "seen_as": "policy"}]
    jobs = trace.load_jobs([{"id": "k1", "ids": ["p1"]}], rows, {"fast_mode": True})
    assert [j["body"] for j in jobs] == [{"query": q, "fast_mode": True} for q in "abe"]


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

    async def read_only(*_args, **_kwargs):
        return shop.read_only

    asked = []

    async def seeds(**kwargs):
        asked.append(kwargs)
        rows = [{"id": f"s{i}", "external_product_id": f"ext_{i}", "market": "US", "title": f"Steel Water Bottle {i}",
                 "canonical_url": f"https://shop.example/p/{i}", "destination_url": f"https://shop.example/p/{i}", "domain": "shop.example",
                 "price_amount": 20.0, "price_currency": "USD", "availability": "in_stock", "status": "active", "image_url": None,
                 "seed_data": {"title": f"Steel Water Bottle {i}"}} for i in range(300)]
        return {"rows": rows[: kwargs["limit"]], "total_count": 300, "query_ms": 1, "query_timeout": False, "table_missing": False}

    shop.read_only = "on"
    monkeypatch.setattr(database, "connect", nothing)
    monkeypatch.setattr(database, "disconnect", nothing)
    monkeypatch.setattr(database, "fetch_val", read_only)
    monkeypatch.setattr(database, "fetch_all", none)
    monkeypatch.setattr(database, "fetch_one", nothing)
    monkeypatch.setattr(database, "execute", nothing)
    monkeypatch.setattr(agent_api, "fetch_external_seed_rows", seeds)
    monkeypatch.setattr(external_seed_search, "fetch_external_seed_rows", seeds)
    monkeypatch.setattr(agent_api, "AGENT_EXTERNAL_SEED_CACHE_ENABLED", True)
    return asked


def _jobs(*numbers):
    return [{"product": {"id": f"k{n}", "ids": [f"ext_{n}"]}, "group": "other", "kind": "title",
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


def test_it_refuses_a_session_that_could_write(shop, monkeypatch):
    globals()["shop"].read_only = "off"
    with pytest.raises(RuntimeError, match="not read-only"):
        asyncio.run(trace.replay(_jobs(2), pause=0))
    assert shop == []

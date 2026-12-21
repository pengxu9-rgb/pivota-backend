"""Exercise actual transaction isolation, checkout pressure and server cancellation.

Use the same disposable, per-process schema and six migrations as the serving
currency gate. No external database is needed when running the SQLite suite.
"""

import asyncio
import json
import time

import databases
import pytest

from test_external_seed_serving_currency_postgres import (
    _IS_PG, _SCHEMA, _fetch, _ids, _load, _url, scoped_db,  # noqa: F401
)

pytestmark = pytest.mark.skipif(not _IS_PG, reason="requires a disposable PostgreSQL database")


def _one_slot():
    return databases.Database(_url(), min_size=1, max_size=1, server_settings={"search_path": _SCHEMA})


@pytest.mark.parametrize("title", [False, True])
async def test_request_checkout_deadline_respects_a_busy_caller(scoped_db, title):
    await _load(scoped_db)
    async with _one_slot() as db:
        async with db.transaction():
            pid = await db.fetch_val("SELECT pg_backend_pid()")
            # A plain await inherits the parent transaction unless the read isolates itself.
            result = await asyncio.wait_for(
                _fetch(db, market="US", query="hydrating serum", title_page_end=5 if title else 0,
                       include_total_count=False, deadline=time.perf_counter() + 0.15),
                timeout=1.5,
            )
            assert result["pool_exhausted"] and result["query_timeout"] and not result["rows"]
            assert result["pool_wait_ms"] > 0
            assert result["timeout_phase"] == "pool"
            assert await db.fetch_val("SELECT pg_backend_pid()") == pid
        # The timed-out waiter must leave its slot and the session usable.
        retry = await _fetch(db, market="US", deadline=time.perf_counter() + 2)
        assert _ids(retry) == ["us_usd", "us_usd_padded"] and retry["total_count"] == 2
        assert await db.fetch_val("SELECT pg_backend_pid()") == pid


@pytest.mark.parametrize("slow", ["page", "count", "title"])
async def test_server_cancels_the_statement_without_a_second_read(scoped_db, monkeypatch, slow):
    await _load(scoped_db)
    async with _one_slot() as db:
        before = await db.fetch_val("SHOW statement_timeout")
        pid = await db.fetch_val("SELECT pg_backend_pid()")
        original = db.fetch_all
        observed = []
        cancellations = []

        async def sleep_sql():
            try:
                return await original("SELECT pg_sleep(4)")
            except Exception as exc:
                cancellations.append(getattr(exc, "sqlstate", None))
                raise

        async def page(sql, params):
            observed.append("title" if "title_term_0" in sql else "page")
            if slow == observed[-1]:
                return await sleep_sql()
            return await original(sql, params)

        async def count(sql, params):
            observed.append("count")
            return await sleep_sql()

        with monkeypatch.context() as local:
            local.setattr(db, "fetch_all", page)
            local.setattr(db, "fetch_one", count)
            result = await asyncio.wait_for(
                _fetch(db, market="US", query="hydrating serum", title_page_end=5 if slow == "title" else 0,
                       include_total_count=slow == "count", deadline=time.perf_counter() + 0.4),
                timeout=2.5,
            )
        assert observed == (["page", "count"] if slow == "count" else [slow])
        assert cancellations == ["57014"]
        assert result["timeout_phase"] == slow + "_sql"
        assert result["timing_ms"][slow + "_sql"] > 0
        assert result["deadline_exhausted"] and result["query_timeout"] and not result["rows"]
        assert await db.fetch_val("SHOW statement_timeout") == before
        assert await db.fetch_val("SELECT pg_backend_pid()") == pid


async def test_deadline_does_not_bypass_market_or_quarantine(scoped_db):
    await _load(scoped_db, quarantined_domain="us_usd.example")
    async with scoped_db.transaction():
        await scoped_db.execute("SET LOCAL statement_timeout = 7000")
        for title in [False, True]:
            result = await _fetch(scoped_db, market="US", query="hydrating serum", title_page_end=5 if title else 0,
                                  include_total_count=not title, deadline=time.perf_counter() + 2)
            assert _ids(result) == ["us_usd_padded"] and result["total_count"] == 1
            assert bool(result.get("title_matched")) is title
            assert not result["query_timeout"]
            assert await scoped_db.fetch_val("SHOW statement_timeout") == "7s"


async def test_guarded_ordinary_page_preserves_json_and_compact_recall(scoped_db):
    await _load(scoped_db, quarantined_domain="us_usd.example")
    recall = {
        "alias_tokens": ["aquatwilightjasmine"],
        "ingredient_tokens": ["niacinamide"],
        "retrieval_title": "cocoa moon milk",
        "retrieval_summary": "silk lavender soap",
    }
    # Every row matches, including wrong-market, wrong-currency and blocked rows.
    await scoped_db.execute(
        "UPDATE external_product_seeds SET seed_data = CAST(:data AS jsonb)",
        {"data": json.dumps({"derived": {"recall": recall}})},
    )
    for query in (
        "aqua twilight jasmine", "fresh niacinamide balm", "cocoa moon milk",
        "silk lavender soap", "nordic hydrating cream", "missing blue pen",
        "aqua twilight jasmine aquatwilightjasmine", "fresh niacinamide balm freshniacinamidebalm",
    ):
        matches = [] if query == "missing blue pen" else ["us_usd_padded"]
        for guarded in (False, True):
            page = await _fetch(
                scoped_db, market="US", query=query,
                deadline=time.perf_counter() + 2 if guarded else None,
            )
            assert not page["query_timeout"]
            assert _ids(page) == matches, (query, guarded)
            assert page["total_count"] == len(matches)


async def test_busy_discovery_leaves_room_for_a_separate_transaction(scoped_db, monkeypatch):
    """Exercise the actual pool and admission. No merchant or payment traffic."""
    from db.database import database_kwargs
    from routes import agent_api
    from services import discovery_budget as budget

    await _load(scoped_db)
    monkeypatch.setenv("AGENT_DISCOVERY_BUDGET_ENABLED", "1")
    monkeypatch.setenv("AGENT_DISCOVERY_DB_RESERVE", "1")
    monkeypatch.setenv("AGENT_DISCOVERY_SEED_MAX_INFLIGHT", "4")
    monkeypatch.setenv("AGENT_DISCOVERY_SEED_TOTAL_MS", "5000")
    monkeypatch.setitem(database_kwargs, "max_size", 2)
    monkeypatch.setattr(budget, "admission", budget.Admission())
    async with databases.Database(_url(), min_size=2, max_size=2, server_settings={"search_path": _SCHEMA}) as db:
        started, resume = asyncio.Event(), asyncio.Event()
        original = db.fetch_all

        async def pause_on_first_statement(sql, values):
            assert await db.fetch_val("SELECT pg_backend_pid()")
            started.set()
            await resume.wait()
            return await original(sql, values)

        monkeypatch.setattr(db, "fetch_all", pause_on_first_statement)

        async def read(*, budget, metrics_out, **kwargs):
            page = await _fetch(db, market="US", include_total_count=False, deadline=budget.deadline)
            assert not page["query_timeout"]
            return page["rows"]

        monkeypatch.setattr(agent_api, "_load_external_seed_products_for_search", read)

        async def load(name, metrics):
            return await agent_api._run_seed_load(
                budget=budget.for_search(name), metrics_out=metrics, request_market="US", cache_key=name,
            )

        first = asyncio.create_task(load("first", {}))
        try:
            await asyncio.wait_for(started.wait(), 2)
            results = [{} for _ in range(12)]
            assert not any(await asyncio.gather(*(load(str(i), item) for i, item in enumerate(results))))
            assert all(item["budget_reason"] == "capacity" for item in results)
            async with asyncio.timeout(2):
                async with db.transaction():
                    assert await db.fetch_val("SELECT 1") == 1
        finally:
            resume.set()
            await first
        assert budget.admission.total == 0
        assert len(await load("next", {})) == 2


async def test_exact_empty_predicate_only_elides_a_duplicate_in_this_load(scoped_db, monkeypatch):
    from services.external_seed_search import SeedReadWindow
    await _load(scoped_db, quarantined_domain="us_usd.example")
    original = scoped_db.fetch_all
    observed = []

    async def count(sql, params):
        observed.append("title" if "title_term_0" in sql else "ordinary")
        return await original(sql, params)

    monkeypatch.setattr(scoped_db, "fetch_all", count)
    window = SeedReadWindow()
    args = {
        "market": "US", "query": "lilac willow basket", "limit": 5, "deadline": time.perf_counter() + 4,
        "read_window": window, "include_total_count": False,
    }
    miss = await _fetch(scoped_db, **args)
    assert not miss["rows"] and not miss["query_timeout"]
    second = await _fetch(scoped_db, **dict(args, limit=120, prefer_terms=["basket"]))
    assert second["skipped_equivalent"] and observed == ["ordinary"]
    # The expansion has the same number of bind parameters, but a different
    # value. It must still execute, observing market, currency and exclusions.
    different = await _fetch(scoped_db, **dict(args, query="lilac hydrating basket"))
    assert _ids(different) == ["us_usd_padded"]
    await _fetch(scoped_db, **dict(args, market="JP"))
    await _fetch(scoped_db, **dict(args, include_seed_data_text_match=True))
    await _fetch(scoped_db, **dict(args, offset=10))
    await _fetch(scoped_db, **dict(args, read_window=SeedReadWindow()))
    assert observed == ["ordinary"] * 6

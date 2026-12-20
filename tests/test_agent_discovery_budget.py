"""Exercise the real v2 response, cache and stage scheduler without contacting stores."""
import asyncio
import time
from collections import OrderedDict
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import BackgroundTasks, Request

from routes import agent_api as api, agent_v2
from services import discovery_budget as budget


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    from db.database import database_kwargs
    monkeypatch.setitem(database_kwargs, "max_size", 16)
    monkeypatch.setattr(budget, "admission", budget.Admission())
    monkeypatch.setenv("AGENT_DISCOVERY_BUDGET_ENABLED", "1")
    for key in ("SEED_TOTAL_MS", "SEED_MAX_INFLIGHT", "SEED_PER_AGENT",
                "SEED_REFRESH_MAX_INFLIGHT", "DB_RESERVE"):
        monkeypatch.delenv("AGENT_DISCOVERY_" + key, raising=False)
    monkeypatch.setattr(api, "_EXTERNAL_SEED_SEARCH_CACHE", OrderedDict())
    monkeypatch.setattr(api, "_EXTERNAL_SEED_SEARCH_CACHE_INFLIGHT", {})
    monkeypatch.setattr(api, "AGENT_EXTERNAL_SEED_CACHE_ENABLED", True)
    monkeypatch.setattr(api, "AGENT_EXTERNAL_SEED_CACHE_FIRST_SCREEN_ONLY", True)
    monkeypatch.setenv("EXTERNAL_SEED_THIN_CACHE_REFRESH_FLOOR", "0")
    monkeypatch.setattr(api, "_ensure_brand_dictionary_loaded", AsyncMock())
    monkeypatch.setattr(api, "database", SimpleNamespace(fetch_all=AsyncMock(return_value=[])))
    monkeypatch.setattr(api, "enrich_product_cards_with_payment_offers", AsyncMock(side_effect=lambda items, **k: items))
    monkeypatch.setattr(api, "fetch_external_seed_rows", AsyncMock(return_value={"rows": [], "query_timeout": True}))
    monkeypatch.setattr(budget, "record_catalog_upstream_fallback", Mock())
    yield
    assert not api._EXTERNAL_SEED_SEARCH_CACHE_INFLIGHT
    assert not budget.admission.agents and not budget.admission.keys
    assert budget.admission.total == budget.admission.refreshes == 0


ARGS = dict(
    req=None, query="Glass water bottle", market="US", query_semantic_class="default",
    limit=24, build_budget_ms=None, build_concurrency=None, include_seed_data_text_match=False,
    normalized_seed_strategy="unified_relevance", normalized_catalog_surface="all", page_offset=0,
)


async def load(**overrides):
    metrics = {}
    rows = await api._load_external_seed_products_with_cache(**dict(ARGS, **overrides), metrics_out=metrics)
    return rows, metrics


@pytest.mark.parametrize("flag", [None, "0", "true", "invalid"])
async def test_disabled_keeps_count_and_legacy_fallback(monkeypatch, flag):
    if flag is None:
        monkeypatch.delenv("AGENT_DISCOVERY_BUDGET_ENABLED")
    else:
        monkeypatch.setenv("AGENT_DISCOVERY_BUDGET_ENABLED", flag)
    monkeypatch.setenv("SEED_STAGE_A_LEAN_TIMEOUT_RESCUE", "1")
    monkeypatch.setattr(api, "AGENT_EXTERNAL_SEED_CACHE_ENABLED", False)
    assert budget.for_search() is None
    _, metrics = await load()
    assert metrics["stage_a_lean_rescue_attempted"] and metrics["stage_b_attempted"]
    assert "budget_reason" not in metrics
    calls = api.fetch_external_seed_rows.await_args_list
    assert calls[0].kwargs["include_total_count"]
    assert all("deadline" not in c.kwargs for c in calls)


@pytest.mark.parametrize("fast", [False, True])
@pytest.mark.parametrize("title", ["0", "1"])
@pytest.mark.parametrize("reason", ["capacity", "pool", "sql_timeout"])
async def test_retryable_v2_metadata_and_no_fallback_or_refresh(monkeypatch, fast, title, reason):
    from db.database import database_kwargs
    monkeypatch.setenv("AGENT_EXTERNAL_SEED_TITLE_PROBE_ENABLED", title)
    if reason == "capacity":
        monkeypatch.setitem(database_kwargs, "max_size", 2)
    elif reason == "pool":
        api.fetch_external_seed_rows.return_value.update(pool_exhausted=True, pool_wait_ms=23)
    req = Request({"type": "http", "query_string": b"", "headers": []})
    response = await agent_v2.search_products_v2(
        req, agent_v2.SearchProductsRequest(query="Glass water bottle", limit=5, fast_mode=fast, market="US"),
        BackgroundTasks(), context=None,
    )
    md = response["metadata"]
    health = md["route_health"]
    assert not response["products"]
    assert md["external_seed_query_timeout"] and health["external_seed_query_timeout"]
    assert health["external_seed_budget_reason"] == reason
    assert health["external_seed_budget_exhausted"]
    assert not health["external_seed_stage_b_attempted"]
    if reason == "pool":
        assert health["external_seed_pool_wait_ms"] == 23 and health["external_seed_pool_exhausted"]
    assert api.fetch_external_seed_rows.await_count == (0 if reason == "capacity" else 1)
    assert not api._EXTERNAL_SEED_SEARCH_CACHE


@pytest.mark.parametrize("offset,cache", [(0, True), (12, True), (0, False)])
async def test_including_uncached_and_later_pages_share_one_total_budget(monkeypatch, offset, cache):
    monkeypatch.setattr(api, "AGENT_EXTERNAL_SEED_CACHE_ENABLED", cache)
    plan = budget.for_search("a")
    api.fetch_external_seed_rows.side_effect = [
        {"rows": [], "query_ms": 11, "pool_wait_ms": 5},
        {"rows": [], "query_ms": 12, "pool_wait_ms": 2, "query_timeout": True},
    ]
    rows, metrics = await load(budget=plan, page_offset=offset, enable_broad_fallback=True)
    assert not rows and metrics["query_timeout"] and metrics["stage_b_timeout"]
    assert metrics["query_ms"] == 23 and metrics["pool_wait_ms"] == 7
    calls = api.fetch_external_seed_rows.await_args_list
    assert [c.kwargs["deadline"] for c in calls] == [plan.deadline] * 2
    assert not any(c.kwargs["include_total_count"] for c in calls)
    assert not api._EXTERNAL_SEED_SEARCH_CACHE


async def test_exhausted_before_second_fetch(monkeypatch):
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(budget, "time", SimpleNamespace(perf_counter=clock))

    async def first(**kwargs):
        clock.return_value += 2
        return {"rows": []}

    api.fetch_external_seed_rows.side_effect = first
    rows, metrics = await load()
    assert not rows and metrics["budget_reason"] == "deadline"
    api.fetch_external_seed_rows.assert_awaited_once()


async def test_broad_failure_never_poisons_partial_primary(monkeypatch):
    api.fetch_external_seed_rows.side_effect = [
        {"rows": [{"id": "a", "external_product_id": "a"}]},
        {"rows": [], "query_timeout": True, "pool_exhausted": True},
    ]
    monkeypatch.setattr(api, "_build_external_seed_product", AsyncMock(return_value={"id": "a"}))
    rows, metrics = await load(brand_query_detected=True, brand_prefer_terms=["other"])
    assert rows == [{"id": "a"}] and metrics["budget_reason"] == "pool"
    assert metrics["query_timeout"] and not api._EXTERNAL_SEED_SEARCH_CACHE
    assert api.fetch_external_seed_rows.await_count == 2


async def test_cancellation_releases_permit_and_different_agents_progress(monkeypatch):
    started = asyncio.Event()

    async def paused(**kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setenv("AGENT_DISCOVERY_SEED_PER_AGENT", "1")
    api.fetch_external_seed_rows.side_effect = paused
    task = asyncio.create_task(load(budget=budget.for_search("a")))
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        _, metrics = await load(query="Other", budget=budget.for_search("a"))
        assert metrics["budget_reason"] == "agent_capacity"
        api.fetch_external_seed_rows.side_effect = None
        _, metrics = await load(budget=budget.for_search("b"))
        assert metrics["budget_reason"] == "sql_timeout"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert api.fetch_external_seed_rows.await_count == 2


@pytest.mark.parametrize("offset,cache", [(0, True), (15, True), (0, False)])
async def test_duplicate_query_is_shed_without_sharing_links(monkeypatch, offset, cache):
    monkeypatch.setattr(api, "AGENT_EXTERNAL_SEED_CACHE_ENABLED", cache)
    started = asyncio.Event()
    release = asyncio.Event()

    async def pause(**kwargs):
        started.set()
        await release.wait()
        return {"rows": [], "query_timeout": True}

    api.fetch_external_seed_rows.side_effect = pause
    task = asyncio.create_task(load(page_offset=offset))
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        rows, metrics = await load(page_offset=offset)
        assert not rows and metrics["budget_reason"] == "duplicate"
    finally:
        release.set()
        await task
    api.fetch_external_seed_rows.assert_awaited_once()


async def test_deadline_also_bounds_build_and_waits_for_cleanup(monkeypatch):
    stopped = asyncio.Event()

    async def slow(**kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            assert budget.admission.total == 1
            stopped.set()

    monkeypatch.setattr(api, "_build_external_seed_product", slow)
    api.fetch_external_seed_rows.return_value = {"rows": [{"id": "one", "external_product_id": "one"}]}
    rows, metrics = await asyncio.wait_for(load(
        budget=replace(budget.for_search(), deadline=time.perf_counter()+0.1),
        build_budget_ms=0, brand_query_detected=True,
    ), timeout=1)
    assert stopped.is_set()
    assert not rows and metrics["query_timeout"]
    assert not api._EXTERNAL_SEED_SEARCH_CACHE


async def test_on_off_agent_and_market_cache_separation(monkeypatch):
    async def rows(**kwargs):
        return [{"id": "stored"}]

    loader = AsyncMock(side_effect=rows)
    monkeypatch.setattr(api, "_load_external_seed_products_for_search", loader)
    for actor, market in [("a", "US"), ("b", "US"), ("a", None)]:
        for expected_hit in (False, True):
            _, metrics = await load(budget=budget.for_search(actor), market=market)
            assert metrics["cache_hit"] is expected_hit
    monkeypatch.setenv("AGENT_DISCOVERY_BUDGET_ENABLED", "0")
    assert not (await load())[1]["cache_hit"]
    assert loader.await_count == 4


async def test_refresh_cap_and_cancellation_before_first_instruction(monkeypatch):
    monkeypatch.setenv("EXTERNAL_SEED_THIN_CACHE_REFRESH_FLOOR", "6")
    loader = AsyncMock(return_value=[{"id": "ready"}])
    monkeypatch.setattr(api, "_load_external_seed_products_for_search", loader)
    for q in ("first", "second"):
        await load(query=q)
    first, m = await load(query="first")
    assert first and m["thin_cache_refresh_scheduled"]
    second, m = await load(query="second")
    assert second and not m["thin_cache_refresh_scheduled"]
    (job,) = api._EXTERNAL_SEED_SEARCH_CACHE_INFLIGHT.values()
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert loader.await_count == 2


async def test_refresh_carries_original_deadline_and_preserves_cache(monkeypatch):
    monkeypatch.setenv("EXTERNAL_SEED_THIN_CACHE_REFRESH_FLOOR", "6")
    loader = AsyncMock(return_value=[{"id": "ready"}])
    monkeypatch.setattr(api, "_load_external_seed_products_for_search", loader)
    await load()
    plan = budget.for_search()

    async def partial(*, metrics_out, budget, **kwargs):
        assert budget.deadline == plan.deadline
        metrics_out["budget_exhausted"] = True
        return [{"id": "partial"}]

    loader.side_effect = partial
    _, metrics = await load(budget=plan)
    assert metrics["thin_cache_refresh_scheduled"]
    (job,) = api._EXTERNAL_SEED_SEARCH_CACHE_INFLIGHT.values()
    await job
    key = next(iter(api._EXTERNAL_SEED_SEARCH_CACHE))
    assert api._get_cached_external_seed_products(key) == [{"id": "ready"}]
    budget.record_catalog_upstream_fallback.assert_called_once_with(reason="seed_refresh_build_incomplete")


async def test_hot_cache_serves_at_capacity_but_no_refresh(monkeypatch):
    monkeypatch.setenv("EXTERNAL_SEED_THIN_CACHE_REFRESH_FLOOR", "6")
    monkeypatch.setattr(api, "_load_external_seed_products_for_search", AsyncMock(return_value=[{"id": "cached"}]))
    await load()
    plan = replace(budget.for_search(), capacity=0)
    rows, metrics = await load(budget=plan)
    assert rows == [{"id": "cached"}] and metrics["cache_hit"]
    assert not metrics["thin_cache_refresh_scheduled"]
    rows, metrics = await load(budget=plan, query="not cached")
    assert not rows and metrics["budget_reason"] == "capacity"


async def test_complete_miss_does_not_launch_duplicate_read():
    api.fetch_external_seed_rows.return_value = {"rows": []}
    rows, metrics = await load()
    assert not rows and not metrics["query_timeout"] and "budget_reason" not in metrics
    assert api.fetch_external_seed_rows.await_count == 2
    assert not api._EXTERNAL_SEED_SEARCH_CACHE_INFLIGHT


async def test_setup_failure_on_expansion_does_not_discard_primary_or_trigger_retry(monkeypatch):
    api.fetch_external_seed_rows.side_effect = [
        {"rows": [{"id": "a", "external_product_id": "a"}]},
        RuntimeError("database setup failed"),
    ]
    monkeypatch.setattr(api, "_build_external_seed_product", AsyncMock(return_value={"id": "a"}))
    rows, metrics = await load()
    assert rows == [{"id": "a"}] and metrics["budget_reason"] == "unavailable"
    assert api.fetch_external_seed_rows.await_count == 2
    assert not api._EXTERNAL_SEED_SEARCH_CACHE
    budget.record_catalog_upstream_fallback.assert_called_once_with(reason="seed_load_unavailable")


async def test_last_slot_reserved_for_foreground_and_zero_refresh_cap(monkeypatch):
    monkeypatch.setenv("EXTERNAL_SEED_THIN_CACHE_REFRESH_FLOOR", "6")
    monkeypatch.setattr(api, "_load_external_seed_products_for_search", AsyncMock(return_value=[{"id": "cached"}]))
    await load()
    for plan in (replace(budget.for_search(), capacity=1), replace(budget.for_search(), refresh_capacity=0)):
        _, m = await load(budget=plan)
        assert not m["thin_cache_refresh_scheduled"]
        assert not api._EXTERNAL_SEED_SEARCH_CACHE_INFLIGHT


@pytest.mark.parametrize("pool,cap,builders", [(2, 0, 1), (4, 2, 1), (6, 4, 1), (20, 4, 4)])
def test_reserved_headroom_also_limits_per_request_builders(monkeypatch, pool, cap, builders):
    from db.database import database_kwargs
    monkeypatch.setitem(database_kwargs, "max_size", pool)
    plan = budget.for_search()
    assert (plan.capacity, plan.builders_per_load) == (cap, builders)
    assert plan.capacity * plan.builders_per_load <= pool - 2


async def test_parallel_card_builds_respect_the_protected_pool_share(monkeypatch):
    from db.database import database_kwargs
    monkeypatch.setitem(database_kwargs, "max_size", 6)
    rows = [{"id": str(i), "title": "glass water bottle"} for i in range(4)]
    monkeypatch.setattr(api, "fetch_external_seed_rows", AsyncMock(return_value={"rows": rows}))
    peak = active = 0

    async def build(**kwargs):
        nonlocal peak, active
        active += 1
        peak = max(active, peak)
        try:
            await asyncio.sleep(0)
            return kwargs["seed_row"]
        finally:
            active -= 1

    monkeypatch.setattr(api, "_build_external_seed_product", build)
    products, _ = await load(limit=4, build_concurrency=8)
    assert len(products) == 4
    assert peak == 1 and active == 0

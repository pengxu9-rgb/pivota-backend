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
async def test_incomplete_v2_metadata_and_no_fallback_or_refresh(monkeypatch, fast, title, reason):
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
    for source in (md, health):
        assert source["external_seed_incomplete"]
        assert source["external_seed_query_timeout"] is (reason != "capacity")
        assert source["external_seed_executed"] is (reason != "capacity")
        assert source["external_seed_skip_reason"] == ("overloaded" if reason == "capacity" else "query_timeout")
        assert source["external_seed_budget_reason"] == reason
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
    plan = budget.for_search("direct-agent")
    task = asyncio.create_task(load(page_offset=offset, budget=plan))
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        rows, metrics = await load(page_offset=offset, budget=plan)
        assert not rows and metrics["budget_reason"] == "duplicate"
        assert not metrics["executed"] and not metrics["query_timeout"]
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


async def test_refresh_gets_independent_admission_deadline_and_preserves_cache(monkeypatch):
    monkeypatch.setenv("EXTERNAL_SEED_THIN_CACHE_REFRESH_FLOOR", "6")
    loader = AsyncMock(return_value=[{"id": "ready"}])
    monkeypatch.setattr(api, "_load_external_seed_products_for_search", loader)
    await load()
    plan = budget.for_search(caller_deadline=time.perf_counter() - 1)
    assert plan.remaining_ms() == 0
    admitted = time.perf_counter()
    observed = []

    async def partial(*, metrics_out, budget, **kwargs):
        observed.append(budget.deadline)
        metrics_out["budget_exhausted"] = True
        return [{"id": "partial"}]

    loader.side_effect = partial
    _, metrics = await load(budget=plan)
    assert metrics["thin_cache_refresh_scheduled"]
    (job,) = api._EXTERNAL_SEED_SEARCH_CACHE_INFLIGHT.values()
    await job
    assert len(observed) == 1
    assert admitted + plan.duration_s <= observed[0] <= time.perf_counter() + plan.duration_s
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
        ConnectionError("database setup failed"),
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


@pytest.mark.parametrize("actor", [
    None, "", "agent_internal_trusted_abc", "agent_982b1ea2df866206", "trusted_gateway_alias",
])
async def test_shared_gateway_and_anonymous_traffic_are_globally_bounded_but_not_one_buyer(monkeypatch, actor):
    monkeypatch.setenv("ISSUING_ASSERTION_VOUCHER_AGENT_IDS", "trusted_gateway_alias")
    monkeypatch.setenv("AGENT_DISCOVERY_SEED_PER_AGENT", "1")
    monkeypatch.setenv("AGENT_DISCOVERY_SEED_MAX_INFLIGHT", "2")
    both = asyncio.Event()
    release = asyncio.Event()
    started = 0

    async def wait_for_both(**kwargs):
        nonlocal started
        started += 1
        if started == 2:
            both.set()
        await release.wait()
        return {"rows": [], "query_timeout": True}

    api.fetch_external_seed_rows.side_effect = wait_for_both
    tasks = [asyncio.create_task(load(budget=budget.for_search(actor))) for _ in range(2)]
    try:
        await asyncio.wait_for(both.wait(), timeout=1)
        assert budget.admission.total == 2 and not budget.admission.keys
        rows, m = await load(budget=budget.for_search(actor))
        assert not rows and m["budget_reason"] == "capacity"
        assert not m["query_timeout"] and not m["executed"] and m["skip_reason"] == "overloaded"
    finally:
        release.set()
        await asyncio.gather(*tasks)
    assert api.fetch_external_seed_rows.await_count == 2


def test_builtin_gateway_is_shared_even_without_configuration(monkeypatch):
    monkeypatch.delenv("ISSUING_ASSERTION_VOUCHER_AGENT_IDS", raising=False)
    assert budget.for_search("agent_982b1ea2df866206").shared
    assert not budget.for_search("direct-agent").shared


@pytest.mark.parametrize("exc", [TypeError("broken field"), AssertionError("bad binding"), RuntimeError("bad query")])
async def test_programming_errors_surface_instead_of_becoming_unavailable(exc):
    api.fetch_external_seed_rows.side_effect = exc
    with pytest.raises(type(exc)):
        await load()
    assert not api._EXTERNAL_SEED_SEARCH_CACHE
    assert api.fetch_external_seed_rows.await_count == 1


async def test_a_complete_page_at_the_deadline_is_still_complete(monkeypatch):
    clock = Mock(return_value=12.0)
    monkeypatch.setattr(budget, "time", SimpleNamespace(perf_counter=clock))
    plan = budget.for_search()
    async def complete(**kwargs):
        clock.return_value = plan.deadline
        return [{"id": "resolved"}]
    monkeypatch.setattr(api, "_load_external_seed_products_for_search", complete)
    rows, m = await load(budget=plan)
    assert rows and m["executed"] and not m["query_timeout"] and not m.get("budget_reason")
    assert (await load(budget=plan))[1]["cache_hit"]


@pytest.mark.parametrize("error,window,cacheable", [
    (ValueError("malformed record"), 2, True),
    (ValueError("malformed record"), 3, False),
    (ConnectionError("source unavailable"), 2, False),
    (TypeError("broken builder"), 2, False),
])
async def test_isolated_malformed_surplus_row_preserves_full_page_and_diagnostics(monkeypatch, error, window, cacheable):
    async def build(*, seed_row, **kwargs):
        if seed_row["id"] == "bad":
            raise error
        return {"id": seed_row["id"]}

    monkeypatch.setattr(api, "_build_external_seed_product", build)
    api.fetch_external_seed_rows.return_value = {
        "rows": [{"id": item, "external_product_id": item} for item in ("a", "bad", "b")],
    }
    plan = budget.for_search(window_end=window)
    rows, metrics = await load(budget=plan, brand_query_detected=True)
    assert sorted(row["id"] for row in rows) == ["a", "b"]
    assert metrics["build_exception_reasons"] == {type(error).__name__.lower(): 1}
    assert not metrics["query_timeout"]
    assert bool(api._EXTERNAL_SEED_SEARCH_CACHE) is cacheable
    if cacheable:
        assert not metrics.get("budget_reason")
        again, m = await load(budget=plan, brand_query_detected=True)
        assert again == rows and m["cache_hit"] and m["build_exception_reasons"] == metrics["build_exception_reasons"]
        # A larger requested window cannot consume the first page as complete.
        _, m = await load(budget=replace(plan, window_end=3), brand_query_detected=True)
        assert not m["cache_hit"] and m["budget_reason"] == "build_incomplete"
    else:
        assert metrics["budget_reason"] == "build_incomplete"


def test_inner_deadline_respects_earlier_caller_and_configured_bounds(monkeypatch):
    monkeypatch.setenv("AGENT_DISCOVERY_SEED_TOTAL_MS", "9000")
    assert budget.for_search(started=10, caller_deadline=11.2).deadline == pytest.approx(11.1)
    assert budget.for_search(started=10, caller_deadline=35).deadline == 19
    assert budget.for_search(started=10, caller_deadline=9).remaining_ms() == 0


async def test_scoped_sdk_keeps_a_guarded_empty_page_without_legacy_fallback(monkeypatch):
    from db.database import database_kwargs
    from routes import agent_sdk_fixed as sdk

    monkeypatch.setitem(database_kwargs, "max_size", 2)
    monkeypatch.setattr(sdk, "database", SimpleNamespace(fetch_one=AsyncMock(return_value=None)))
    for event in ("record_decision_event", "resolve_card_identities", "record_decision_candidates", "record_exposure_events"):
        monkeypatch.setattr("services.agent_decision_event_store." + event, AsyncMock())
    req = Request({"type": "http", "query_string": b"", "headers": []})
    result = await sdk.search_products(
        req=req, background_tasks=BackgroundTasks(), merchant_id=api.EXTERNAL_SEED_MERCHANT_ID,
        merchant_ids=None, search_all_merchants=True, query="Glass water bottle", market="US",
        serving_market=None, catalog_surface=None, in_stock_only=None, limit=5, offset=0,
        allow_external_seed=True, external_seed_strategy="legacy", allow_stale_cache=True,
        fast_mode=False, context=None,
    )
    assert not result["products"]
    assert result["metadata"]["external_seed_incomplete"]
    assert result["metadata"]["external_seed_skip_reason"] == "overloaded"
    sdk.database.fetch_one.assert_not_awaited()
    api.fetch_external_seed_rows.assert_not_awaited()


@pytest.mark.parametrize("timeout", [True, False])
async def test_resolve_preserves_incomplete_scoped_search_and_skips_global_retry(monkeypatch, timeout):
    markers = {
        "external_seed_incomplete": True, "external_seed_query_timeout": timeout,
        "external_seed_skip_reason": "query_timeout" if timeout else "overloaded",
        "external_seed_budget_reason": "sql_timeout" if timeout else "capacity",
    }
    search = AsyncMock(return_value={"products": [], "metadata": markers})
    monkeypatch.setattr(api, "agent_search_products", search)
    req = Request({"type": "http", "query_string": b"", "headers": []})
    started = time.perf_counter()
    monkeypatch.setenv("AGENT_RESOLVE_SEARCH_TIMEOUT_S", "1.2")
    result = await api.agent_resolve_products(
        req=req, merchant_id=api.EXTERNAL_SEED_MERCHANT_ID, product_id=None, sku_id=None,
        query="Glass water bottle", limit=5, context=SimpleNamespace(can_access_merchant=lambda mid: True),
    )
    assert not result["candidates"]
    assert result["reason_code"] == ("UPSTREAM_TIMEOUT" if timeout else "UPSTREAM_ERROR")
    assert markers.items() <= result["metadata"].items()
    search.assert_awaited_once()
    assert started + 1.2 <= search.await_args.kwargs["seed_caller_deadline"] <= time.perf_counter() + 1.2


async def test_expired_outer_deadline_prevents_search_with_no_checkout():
    req = Request({"type": "http", "query_string": b"", "headers": []})
    result = await api.agent_search_products(
        req=req, background_tasks=BackgroundTasks(), query="Glass water bottle", market="US",
        seed_caller_deadline=time.perf_counter() - 1, limit=5, context=None,
    )
    api.fetch_external_seed_rows.assert_not_awaited()
    m = result["metadata"]
    assert m["external_seed_incomplete"] and m["external_seed_budget_reason"] == "deadline"
    assert m["external_seed_query_timeout"] and not m["external_seed_executed"]


@pytest.mark.parametrize("override,expected", [
    ({}, 1),
    ({"expansion_terms": ["flask", "bottle"]}, 2),
    ({"include_seed_data_text_match": True}, 2),
    ({"page_offset": 10}, 2),
    ({"query": "water bottle"}, 2),  # phrase binds differ
])
async def test_real_empty_predicate_skips_only_a_proven_repeated_read(monkeypatch, override, expected):
    from services.external_seed_search import fetch_external_seed_rows
    monkeypatch.setattr(api, "fetch_external_seed_rows", fetch_external_seed_rows)
    monkeypatch.setattr(api, "AGENT_EXTERNAL_SEED_CACHE_ENABLED", False)
    rows, metrics = await load(**override)
    assert not rows and not metrics["query_timeout"]
    assert api.database.fetch_all.await_count == expected
    assert metrics.get("expansion_skipped_equivalent", False) == (expected == 1)
    assert metrics["stage_b_attempted"] == (expected == 2)
    # No database predicate or result is shared across buyers.
    await load(**override)
    assert api.database.fetch_all.await_count == 2 * expected


@pytest.mark.parametrize("result", [None, {}, {"rows": None}, {"rows": [None]}, {"rows": [{}]}])
async def test_missing_or_corrupt_result_never_creates_a_cached_negative(result):
    api.fetch_external_seed_rows.return_value = result
    rows, metrics = await load(enable_broad_fallback=True)
    assert rows == [] and metrics["budget_reason"] == "unavailable"
    assert not metrics["query_timeout"] and not metrics["stage_b_attempted"]
    api.fetch_external_seed_rows.assert_awaited_once()
    assert not api._EXTERNAL_SEED_SEARCH_CACHE


@pytest.mark.parametrize("exc", [ConnectionError("unavailable"), ValueError("invalid")])
async def test_title_verification_failure_never_starts_a_second_page(monkeypatch, exc):
    api.fetch_external_seed_rows.return_value = {
        "title_matched": True, "rows": [{"id": "a", "external_product_id": "a"}],
    }
    monkeypatch.setattr(api, "_build_external_seed_product", AsyncMock(side_effect=exc))
    products, metrics = await load(title_page_end=3, enable_broad_fallback=True)
    assert not products and metrics["budget_reason"] == "build_incomplete"
    assert not metrics["query_timeout"] and not metrics["stage_b_attempted"]
    api.fetch_external_seed_rows.assert_awaited_once()
    assert not api._EXTERNAL_SEED_SEARCH_CACHE


@pytest.mark.parametrize("capped", [True, False])
async def test_a_bad_title_is_not_surplus_at_the_end_of_a_capped_prefix(monkeypatch, capped):
    api.fetch_external_seed_rows.return_value = {
        "title_matched": True, "title_capped": capped,
        "rows": [{"id": key, "external_product_id": key} for key in ["ok", "bad"]],
    }
    monkeypatch.setattr(api, "_build_external_seed_product", AsyncMock(side_effect=[
        {"id": "ok", "title": ARGS["query"]}, ValueError("invalid"),
    ]))
    rows, metrics = await load(budget=budget.for_search(window_end=1), title_page_end=1)
    assert [r["id"] for r in rows] == ["ok"]
    assert metrics.get("budget_reason") == ("build_incomplete" if capped else None)
    assert bool(api._EXTERNAL_SEED_SEARCH_CACHE) is not capped
    api.fetch_external_seed_rows.assert_awaited_once()


@pytest.mark.parametrize("fast", [True, False])
async def test_v2_sql_timeout_is_distinct_from_pool_and_budget_expiry(fast):
    api.fetch_external_seed_rows.return_value = {
        "rows": [], "query_timeout": True, "deadline_exhausted": True, "pool_wait_ms": 10,
        "timeout_phase": "title_sql", "timing_ms": {"setup": 2, "title_sql": 340, "private": 2},
    }
    request = Request({"type": "http", "query_string": b"", "headers": []})
    response = await agent_v2.search_products_v2(
        request, agent_v2.SearchProductsRequest(query="Glass water bottle", limit=5, fast_mode=fast, market="US"),
        BackgroundTasks(), context=None,
    )
    health = response["metadata"]["route_health"]
    assert health["external_seed_budget_reason"] == "sql_timeout"
    assert health["external_seed_timeout_phase"] == "title_sql"
    timings = health["external_seed_timing_ms"]
    assert (timings["pool"], timings["setup"], timings["title_sql"]) == (10, 2, 340)
    assert timings["page_sql"] == timings["count_sql"] == timings["expansion"] == 0
    assert "private" not in timings


async def test_expansion_and_broadening_are_timed_independently():
    api.fetch_external_seed_rows.side_effect = [
        {"rows": [], "query_ms": 18, "timing_ms": {"page_sql": 14, "setup": 1}, "pool_wait_ms": 3},
        {"rows": [], "query_ms": 27, "timing_ms": {"page_sql": 25, "setup": 2}},
        {"rows": [], "query_ms": 45, "timing_ms": {"page_sql": 42, "setup": 3}},
    ]
    rows, metrics = await load(enable_broad_fallback=True, expansion_terms=["spout"])
    assert not rows and metrics["query_ms"] == 90
    spans = metrics["timing_ms"]
    assert (spans["expansion"], spans["broadening"]) == (27, 45)
    assert (spans["setup"], spans["page_sql"]) == (6, 81)
    assert metrics["pool_wait_ms"] == 3

import asyncio
from unittest.mock import AsyncMock

import pytest


@pytest.mark.asyncio
async def test_external_seed_cache_hit_serves_first_screen_without_live_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import routes.agent_api as agent_api_module

    monkeypatch.setattr(agent_api_module, "AGENT_EXTERNAL_SEED_CACHE_ENABLED", True)
    monkeypatch.setattr(agent_api_module, "AGENT_EXTERNAL_SEED_CACHE_FIRST_SCREEN_ONLY", True)

    agent_api_module._EXTERNAL_SEED_SEARCH_CACHE.clear()
    agent_api_module._EXTERNAL_SEED_SEARCH_CACHE_INFLIGHT.clear()

    cache_key = agent_api_module._build_external_seed_cache_key(
        query="ipsa toner",
        market="US",
        strategy="supplement_internal_first",
        surface="beauty",
        limit=20,
        hard_rule_prune=bool(agent_api_module.SEARCH_EXTERNAL_HARD_RULE_PRUNE),
    )
    cache_key = agent_api_module._scope_seed_cache_key(
        cache_key, budget=agent_api_module.discovery_budget.for_search(), req=None, limit=20,
    )
    cached_item = {
        "id": "ext_cache_1",
        "product_id": "ext_cache_1",
        "merchant_id": "external_seed",
        "source": "external_seed",
        "title": "Cached external seed",
    }
    agent_api_module._put_cached_external_seed_products(cache_key, [cached_item])

    live_loader = AsyncMock(return_value=[cached_item])
    monkeypatch.setattr(agent_api_module, "_load_external_seed_products_for_search", live_loader)

    metrics = {}
    products = await agent_api_module._load_external_seed_products_with_cache(
        req=None,
        query="ipsa toner",
        # The key above is built for a request that NAMED "US". A market-less request keys a
        # separate entry (its minted tokens must not be stamped observed) — see
        # tests/test_purchase_gate_market_not_defaulted.py.
        market="US",
        query_semantic_class="default",
        limit=20,
        build_budget_ms=400,
        build_concurrency=4,
        include_seed_data_text_match=False,
        normalized_seed_strategy="supplement_internal_first",
        normalized_catalog_surface="beauty",
        page_offset=0,
        metrics_out=metrics,
    )

    assert len(products) == 1
    assert products[0]["product_id"] == "ext_cache_1"
    assert metrics.get("executed") is False
    assert metrics.get("skip_reason") == "cache_hit"
    assert metrics.get("cache_hit") is True
    assert int(metrics.get("rows_built") or 0) == 1
    live_loader.assert_not_awaited()


@pytest.mark.asyncio
async def test_external_seed_cache_miss_sync_fills_before_async_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import routes.agent_api as agent_api_module

    monkeypatch.setattr(agent_api_module, "AGENT_EXTERNAL_SEED_CACHE_ENABLED", True)
    monkeypatch.setattr(agent_api_module, "AGENT_EXTERNAL_SEED_CACHE_FIRST_SCREEN_ONLY", True)

    agent_api_module._EXTERNAL_SEED_SEARCH_CACHE.clear()
    agent_api_module._EXTERNAL_SEED_SEARCH_CACHE_INFLIGHT.clear()

    refreshed_item = {
        "id": "ext_refresh_1",
        "product_id": "ext_refresh_1",
        "merchant_id": "external_seed",
        "source": "external_seed",
        "title": "Refreshed external seed",
    }
    live_loader = AsyncMock(return_value=[refreshed_item])
    monkeypatch.setattr(agent_api_module, "_load_external_seed_products_for_search", live_loader)

    metrics = {}
    products = await agent_api_module._load_external_seed_products_with_cache(
        req=None,
        query="fenty gloss",
        market="US",  # the key asserted below is the named-US key
        query_semantic_class="default",
        limit=20,
        build_budget_ms=400,
        build_concurrency=4,
        include_seed_data_text_match=False,
        normalized_seed_strategy="supplement_internal_first",
        normalized_catalog_surface="beauty",
        page_offset=0,
        metrics_out=metrics,
    )

    assert len(products) == 1
    assert products[0]["product_id"] == "ext_refresh_1"
    assert metrics.get("executed") is True
    assert metrics.get("skip_reason") == "cache_miss_sync_filled"
    assert metrics.get("cache_hit") is False
    assert len(agent_api_module._EXTERNAL_SEED_SEARCH_CACHE_INFLIGHT) == 0

    cache_key = agent_api_module._build_external_seed_cache_key(
        query="fenty gloss",
        market="US",
        strategy="supplement_internal_first",
        surface="beauty",
        limit=20,
        hard_rule_prune=bool(agent_api_module.SEARCH_EXTERNAL_HARD_RULE_PRUNE),
    )
    cache_key = agent_api_module._scope_seed_cache_key(
        cache_key, budget=agent_api_module.discovery_budget.for_search(), req=None, limit=20,
    )
    cached = agent_api_module._get_cached_external_seed_products(cache_key)
    assert isinstance(cached, list)
    assert len(cached) == 1
    assert cached[0]["product_id"] == "ext_refresh_1"
    assert live_loader.await_count >= 1


@pytest.mark.asyncio
async def test_external_seed_cache_miss_empty_beauty_result_does_not_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import routes.agent_api as agent_api_module

    monkeypatch.setattr(agent_api_module, "AGENT_EXTERNAL_SEED_CACHE_ENABLED", True)
    monkeypatch.setattr(agent_api_module, "AGENT_EXTERNAL_SEED_CACHE_FIRST_SCREEN_ONLY", True)

    agent_api_module._EXTERNAL_SEED_SEARCH_CACHE.clear()
    agent_api_module._EXTERNAL_SEED_SEARCH_CACHE_INFLIGHT.clear()

    live_loader = AsyncMock(return_value=[])
    monkeypatch.setattr(agent_api_module, "_load_external_seed_products_for_search", live_loader)
    monkeypatch.setattr(agent_api_module, "_schedule_external_seed_cache_refresh", lambda **kwargs: None)

    metrics = {}
    products = await agent_api_module._load_external_seed_products_with_cache(
        req=None,
        query="best sunscreen for oily skin",
        query_semantic_class="beauty",
        limit=20,
        build_budget_ms=400,
        build_concurrency=4,
        include_seed_data_text_match=False,
        normalized_seed_strategy="unified_relevance",
        normalized_catalog_surface="beauty",
        page_offset=0,
        metrics_out=metrics,
    )

    assert products == []
    assert metrics.get("cache_hit") is False
    cache_key = agent_api_module._build_external_seed_cache_key(
        query="best sunscreen for oily skin",
        market="US",
        strategy="unified_relevance",
        surface="beauty",
        query_semantic_class="beauty",
        limit=20,
        hard_rule_prune=bool(agent_api_module.SEARCH_EXTERNAL_HARD_RULE_PRUNE),
    )
    cache_key = agent_api_module._scope_seed_cache_key(
        cache_key, budget=agent_api_module.discovery_budget.for_search(), req=None, limit=20,
    )
    assert agent_api_module._get_cached_external_seed_products(cache_key) is None
    live_loader.assert_awaited()


@pytest.mark.asyncio
async def test_external_seed_empty_cache_refreshes_for_unified_relevance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import routes.agent_api as agent_api_module

    monkeypatch.setattr(agent_api_module, "AGENT_EXTERNAL_SEED_CACHE_ENABLED", True)
    monkeypatch.setattr(agent_api_module, "AGENT_EXTERNAL_SEED_CACHE_FIRST_SCREEN_ONLY", True)

    agent_api_module._EXTERNAL_SEED_SEARCH_CACHE.clear()
    agent_api_module._EXTERNAL_SEED_SEARCH_CACHE_INFLIGHT.clear()

    cache_key = agent_api_module._build_external_seed_cache_key(
        query="lip balm",
        market="US",
        strategy="unified_relevance",
        surface="beauty",
        query_semantic_class="default",
        limit=20,
        hard_rule_prune=bool(agent_api_module.SEARCH_EXTERNAL_HARD_RULE_PRUNE),
    )
    cache_key = agent_api_module._scope_seed_cache_key(
        cache_key, budget=agent_api_module.discovery_budget.for_search(), req=None, limit=20,
    )
    agent_api_module._put_cached_external_seed_products(cache_key, [])

    refreshed_item = {
        "id": "ext_refresh_lip_1",
        "product_id": "ext_refresh_lip_1",
        "merchant_id": "external_seed",
        "source": "external_seed",
        "title": "Barrier Repair Lip Balm",
    }
    live_loader = AsyncMock(return_value=[refreshed_item])
    monkeypatch.setattr(agent_api_module, "_load_external_seed_products_for_search", live_loader)

    metrics = {}
    products = await agent_api_module._load_external_seed_products_with_cache(
        req=None,
        query="lip balm",
        market="US",  # the key seeded above is the named-US key
        query_semantic_class="default",
        limit=20,
        build_budget_ms=400,
        build_concurrency=4,
        include_seed_data_text_match=False,
        normalized_seed_strategy="unified_relevance",
        normalized_catalog_surface="beauty",
        page_offset=0,
        metrics_out=metrics,
    )

    assert len(products) == 1
    assert products[0]["product_id"] == "ext_refresh_lip_1"
    assert metrics.get("executed") is True
    assert metrics.get("skip_reason") == "cache_miss_sync_filled"
    assert metrics.get("cache_hit") is False
    cached = agent_api_module._get_cached_external_seed_products(cache_key)
    assert isinstance(cached, list)
    assert len(cached) == 1
    assert cached[0]["product_id"] == "ext_refresh_lip_1"
    live_loader.assert_awaited()


@pytest.mark.asyncio
async def test_brand_broad_fallback_triggers_when_strict_rows_have_no_brand_relevance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import routes.agent_api as agent_api_module

    strict_rows = [
        {
            "id": "seed_strict_1",
            "external_product_id": "seed_strict_1",
            "market": "US",
            "title": "Generic beauty serum",
            "destination_url": "https://example.com/serum",
            "seed_data": {"brand": "Generic"},
        }
    ]
    broad_rows = [
        {
            "id": "seed_broad_1",
            "external_product_id": "seed_broad_1",
            "market": "CA",
            "title": "Fenty Beauty Eau de Parfum",
            "destination_url": "https://example.com/fenty",
            "seed_data": {"brand": "Fenty Beauty"},
        }
    ]

    calls = []

    async def fake_fetch_external_seed_rows(**kwargs):
        calls.append(dict(kwargs))
        if len(calls) == 1:
            return {
                "rows": strict_rows,
                "total_count": len(strict_rows),
                "query_ms": 5,
                "query_timeout": False,
                "table_missing": False,
            }
        return {
            "rows": broad_rows,
            "total_count": len(broad_rows),
            "query_ms": 6,
            "query_timeout": False,
            "table_missing": False,
        }

    async def fake_build_external_seed_product(
        *, req, seed_row, allowed_domains, metrics_out=None, request_market=None, for_search=False
    ):
        return {
            "id": str(seed_row.get("external_product_id")),
            "product_id": str(seed_row.get("external_product_id")),
            "merchant_id": "external_seed",
            "source": "external_seed",
            "title": str(seed_row.get("title") or ""),
            "seed_data": seed_row.get("seed_data") or {},
        }

    monkeypatch.setattr(agent_api_module, "fetch_external_seed_rows", fake_fetch_external_seed_rows)
    monkeypatch.setattr(agent_api_module, "dedupe_external_seed_rows", lambda rows, limit: list(rows)[:limit])
    monkeypatch.setattr(agent_api_module, "get_allowed_domains_for_market", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent_api_module, "_build_external_seed_product", fake_build_external_seed_product)

    metrics = {}
    products = await agent_api_module._load_external_seed_products_for_search(
        req=None,
        query="fenty beauty",
        limit=20,
        page_offset=0,
        build_budget_ms=200,
        build_concurrency=2,
        include_seed_data_text_match=True,
        enable_broad_fallback=True,
        brand_terms=["fenty beauty"],
        brand_required_terms=["fenty"],
        brand_prefer_terms=["fenty beauty"],
        brand_query_detected=True,
        metrics_out=metrics,
    )

    assert len(products) == 1
    assert products[0]["product_id"] == "seed_broad_1"
    assert metrics.get("brand_strict_rows") == 1
    assert metrics.get("brand_relevant_rows") == 0
    assert metrics.get("broad_scope_fallback_used") is True
    assert metrics.get("broad_scope_rows_fetched") == 1
    # Broad brand fallback expands recall terms, but it must stay inside the
    # requested/default market. Dropping the market here can leak CA offers
    # into a US result page (and was the source of the SG cross-market bug).
    assert calls
    assert all(call.get("market") == "US" for call in calls)

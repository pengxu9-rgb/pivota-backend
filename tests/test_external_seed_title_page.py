"""Execute the first-page SQL, including pre-limit seller, suppression and market gates."""
import asyncio
import json
import sqlite3
import time
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services import external_seed_search as seeds


class Corpus:
    url = "sqlite:///:memory:"

    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            f"CREATE TABLE external_product_seeds ({seeds.EXTERNAL_SEED_SERVING_SELECT_LIST}, excluded_by_admission_id)"
        )
        self.conn.execute("CREATE TABLE catalog_products (product_key, suppressed_at)")
        self.conn.execute("CREATE TABLE catalog_source_quarantine (match_type, match_value, state, expires_at)")
        self.calls = []
        self.semantic_results = []

    def add(self, title, *, data=None, **fields):
        row = dict(status="active", market="US", price_currency="USD", domain="shop.example",
                   title=title, seed_data=json.dumps(data or {}))
        row.update(fields)
        row["id"] = row["external_product_id"] = str(self.conn.total_changes + 1)
        row["destination_url"] = "https://shop.example/products/" + row["id"]
        columns = ", ".join(row)
        values = ", ".join(":" + k for k in row)
        self.conn.execute(f"INSERT INTO external_product_seeds ({columns}) VALUES ({values})", row)
        return row["id"]

    async def fetch_all(self, sql, values=None):
        if "FROM external_product_seeds" not in sql:
            return []
        self.calls.append((sql, values))
        # The ordinary semantic query uses PostgreSQL JSON operators. In tests
        # expecting a miss it stands for an empty pre-existing retrieval lane.
        if "retrieval_summary" in sql:
            return self.semantic_results.pop(0) if self.semantic_results else []
        return self.conn.execute(sql, values).fetchall()


@pytest.fixture
def clock(monkeypatch):
    """The seed lookup's own clock, moved only by a test. The title probe may spend 0.27 s, so on the real clock a
    runner that stalls that long fails any test expecting a title match. Only this module's clock is replaced:
    asyncio's timeouts stay real."""
    fake = SimpleNamespace(now=time.perf_counter())
    monkeypatch.setattr(seeds, "time", SimpleNamespace(perf_counter=lambda: fake.now))
    return fake


@pytest.fixture
def corpus(clock):
    db = Corpus()
    yield db
    db.conn.close()


async def fetch(db, query, **overrides):
    args = dict(database=db, query=query, market="US", limit=24, only_unattached=False,
                title_page_end=1, include_total_count=False)
    return await seeds.fetch_external_seed_rows(**{**args, **overrides})


@pytest.mark.parametrize("query,title", [
    ("GripCast Garden Trowel", "GripCast Garden Trowel"),
    ("Silicone Wheel – Rolling Pin with Contoured Handles", "Silicone Wheel - Rolling Pin with Contoured Handles"),
    ("Coupe Sprint diecast 1/32", "Coupe Sprint 2025 1/32 model diecast"),
    ("water bottle", "Lightweight Water Bottle"),
    ("water water bottle", "Lightweight Water Bottle"),
])
async def test_title_conjunction_beats_partial_hits_without_a_count(corpus, query, title):
    for distractor in ("Garden fork", "Waterproof Bottleneck", "Coupe Sprint 1/24 diecast", "Rolling Pin"):
        corpus.add(distractor)
    expected = corpus.add(title)
    out = await fetch(corpus, query)
    assert [r["id"] for r in out["rows"]] == [expected]
    assert out["title_matched"] and not out["query_timeout"]
    assert len(corpus.calls) == 1
    sql, params = corpus.calls[0]
    assert "WHERE status = 'active'" in sql
    assert sql.count("LOWER(title) LIKE :title_term_") >= 2
    assert "COUNT(" not in sql and "seed_data->" not in sql and "CAST(seed_data" not in sql
    assert query not in sql
    assert len({v for k, v in params.items() if k.startswith("title_term_")}) >= 2


@pytest.mark.parametrize("stall,in_time", [(0.26, True), (0.27, False)])
async def test_title_probe_may_spend_a_third_of_the_default_window(corpus, clock, monkeypatch, stall, in_time):
    corpus.add("Lightweight Water Bottle")
    page = seeds._bounded_seed_page

    async def stalled(*args, **kwargs):
        clock.now += stall  # after the probe's deadline is set, before its first check
        return await page(*args, **kwargs)

    monkeypatch.setattr(seeds, "_bounded_seed_page", stalled)
    out = await fetch(corpus, "water bottle")
    assert bool(out.get("title_matched")) == in_time
    assert bool(out.get("title_probe_timeout")) == (not in_time)
    # A late probe runs no title SQL; ordinary recall still answers.
    assert ["title_term_0" in sql for sql, _ in corpus.calls] == [in_time]
    assert not out["query_timeout"]


async def test_title_and_actual_brand_only_no_url_or_description_match(corpus):
    corpus.add("Liquid Blush Serum", domain="willow.example", data={"description": "Willow"})
    corpus.add("Liquid Blush Serum", data={"brand": "Willowrose"})
    corpus.add("Willow Liquid Blush Serum", data={"title": "Different product"})
    expected = corpus.add("Liquid Blush Serum", data={"brand": "wIlLoW"})
    out = await fetch(corpus, "WILLOW Liquid Blush Serum")
    assert [r["id"] for r in out["rows"]] == [expected]
    assert len(corpus.calls) == 1


@pytest.mark.parametrize("marker", ["• #", "#"])
async def test_option_words_must_belong_to_one_variant_or_title(corpus, marker):
    corpus.add("Liquid Blush Serum", data={"variants": [{"title": "#01 Cherry"}, {"title": "#02 Fig"}]})
    corpus.add("Liquid Blush Serum", data={"variants": [{"title": "#1 Fig"}]})
    corpus.add("Liquid Blush Serum")
    expected = corpus.add("Liquid Blush Serum", data={"variants": [{"title": "#01 Fig", "variant_id": "00045"}]})
    out = await fetch(corpus, f"Liquid Blush Serum {marker}01 Fig")
    assert [r["id"] for r in out["rows"]] == [expected]
    assert "variant_id" not in out["rows"][0]  # retrieval never selects a purchase variant
    assert len(corpus.calls) == 1


async def test_before_limit_exclusions_and_currency_inside_requested_partition(corpus, monkeypatch):
    monkeypatch.setenv("SELLER_EXCLUSION", "on")
    title = "Glass water bottle"
    corpus.conn.execute("INSERT INTO catalog_products VALUES ('hidden','2025-02-02')")
    corpus.conn.execute("INSERT INTO catalog_source_quarantine VALUES ('domain','hidden.example','active',NULL)")
    expected = corpus.add(title, price_currency=" sgd ", attached_product_key="eligible")
    for _ in range(20):
        for changes in ({"market":"SG"}, {"status":"inactive"}, {"attached_product_key":"hidden"},
                        {"excluded_by_admission_id":"mark"}, {"domain":"www.hidden.example"},
                        {"price_currency":"USD"}, {"price_currency":None}):
            corpus.add(title, **{"price_currency": "SGD", **changes})
    result = await fetch(corpus, "water bottle", limit=1, serving_market="SG")
    assert [r["id"] for r in result["rows"]] == [expected]
    assert len(corpus.calls) == 1
    assert not (await fetch(corpus, "water bottle", serving_market="SG", only_unattached=True))["rows"]
    assert (await fetch(corpus, "water bottle", serving_market="ZZ"))["serving_currency_unknown"]


async def test_exact_title_first_and_row_budget(corpus):
    expected = corpus.add("Water Bottle")
    for n in range(110):
        corpus.add(f"Water Bottle {n}")
    out = await fetch(corpus, "water bottle", limit=300)
    assert len(out["rows"]) == 64
    assert out["rows"][0]["id"] == expected
    assert corpus.calls[0][1]["limit"] == 64


@pytest.mark.parametrize("query,params", [
    ("rose rose", {}), ("water bottle", {"offset": 12}), ("oil", {}),
    ("water bottle", {"use_required_terms_filter": True, "required_terms": ["glass"]}),
    ("water bottle", {"title_page_end": 0}),
])
async def test_no_shortcut_on_nonselective_or_scoped_requests(corpus, query, params):
    out = await fetch(corpus, query, **params)
    assert not out.get("title_matched")
    assert len(corpus.calls) == 1
    assert "retrieval_summary" in corpus.calls[0][0]


async def test_miss_keeps_existing_semantic_lookup(corpus):
    corpus.add("Natural moisturizer", data={"description": "alpine herb"})
    out = await fetch(corpus, "alpine herb")
    assert not out.get("title_matched")
    assert len(corpus.calls) == 2
    assert "retrieval_summary" in corpus.calls[-1][0]


@pytest.mark.parametrize("size", ["1.5oz", "1.5 oz"])
async def test_numeric_units_cannot_be_borrowed_from_another_size(corpus, size):
    corpus.add("Instant Blush Serum 1.5ml 2oz")
    corpus.add("Instant Blush Serum 5 oz")
    expected = corpus.add("Instant Blush Serum 1.5 oz")
    out = await fetch(corpus, "Blush Serum " + size)
    assert [r["id"] for r in out["rows"]] == [expected]


@pytest.fixture
def loader(corpus, monkeypatch):
    from routes import agent_api as api

    monkeypatch.setattr(api, "database", corpus)
    monkeypatch.setattr(api, "AGENT_EXTERNAL_SEED_CACHE_ENABLED", False)
    monkeypatch.setattr(api, "_ensure_brand_dictionary_loaded", AsyncMock())
    monkeypatch.setattr(api, "enrich_product_cards_with_payment_offers", AsyncMock(side_effect=lambda items, **k: items))
    monkeypatch.setattr(api, "should_block_external_referral_runtime", AsyncMock(return_value=(False, "ok")))
    monkeypatch.setattr(api, "make_redirect_token", lambda *a, **k: "test")
    monkeypatch.setattr(api, "_request_base_url", lambda req: "https://shop.example")
    return api


@pytest.mark.parametrize("brand", [True, False])
async def test_usable_product_skips_both_expansion_and_brand_broadening(corpus, loader, brand):
    corpus.add("Glass Water Bottle")
    metrics = {}
    products = await loader._load_external_seed_products_for_search(
        req=None, query="glass water bottle", market="US", limit=6, title_page_end=2, metrics_out=metrics,
        enable_broad_fallback=True, brand_query_detected=brand, brand_terms=["glass"],
    )
    assert [p["title"] for p in products] == ["Glass Water Bottle"], metrics
    loader.should_block_external_referral_runtime.assert_awaited_once()
    assert len(corpus.calls) == 1
    assert metrics["stage_a_rows"] == 1
    assert not metrics["stage_b_attempted"] and not metrics["broad_fallback_used"]


@pytest.mark.parametrize("rejection", ["runtime", "domain", "brand", "profile"])
async def test_rejected_candidates_do_not_suppress_fallback(corpus, loader, monkeypatch, rejection):
    corpus.add("Glass Water Bottle")
    corpus.add("Pure Water Bottle")
    rows = list(map(dict, corpus.conn.execute("SELECT * FROM external_product_seeds")))
    corpus.semantic_results = [[rows[0]], rows]
    if rejection == "runtime":
        loader.should_block_external_referral_runtime.side_effect = [(True, "destination_dead"), (False, "ok")]
    if rejection == "domain":
        monkeypatch.setattr(loader, "is_destination_domain_allowed", lambda **k: "/1" not in k["destination_url"])
    if rejection == "profile":
        monkeypatch.setattr(loader, "_passes_retrieval_profile_filter", lambda p, profile: "Pure" in p["title"])
    metrics = {}
    products = await loader._load_external_seed_products_for_search(
        req=None, query="glass water bottle", market="US", limit=6, title_page_end=2, metrics_out=metrics,
        brand_query_detected=rejection == "brand", brand_terms=["pure"],
    )
    assert [p["title"] for p in products] == ["Pure Water Bottle"], metrics
    assert loader.should_block_external_referral_runtime.await_count == 2
    assert len(corpus.calls) == 3
    assert metrics["broad_fallback_used"] if rejection == "brand" else metrics["stage_b_attempted"]


async def test_all_blocked_yields_nothing_after_broad_fallback(corpus, loader):
    corpus.add("Glass Water Bottle")
    rows = list(map(dict, corpus.conn.execute("SELECT * FROM external_product_seeds")))
    corpus.semantic_results = [rows, rows]
    loader.should_block_external_referral_runtime.return_value = (True, "destination_dead")
    metrics = {}
    products = await loader._load_external_seed_products_for_search(
        req=None, query="glass water bottle", market="US", limit=6, title_page_end=2, metrics_out=metrics,
        enable_broad_fallback=True, brand_query_detected=True, brand_terms=["glass"],
    )
    assert not products
    loader.should_block_external_referral_runtime.assert_awaited_once()
    assert len(corpus.calls) == 3
    assert metrics["broad_fallback_used"]
    assert metrics["build_drop_reasons"]["blocked_referral_runtime"] == 1
    assert not loader._should_cache_external_seed_result(products=products, metrics=metrics)


async def test_full_recall_does_not_reuse_a_narrow_title_cache_entry(corpus, loader, monkeypatch):
    monkeypatch.setattr(loader, "AGENT_EXTERNAL_SEED_CACHE_ENABLED", True)
    monkeypatch.setattr(loader, "_EXTERNAL_SEED_SEARCH_CACHE", OrderedDict())
    corpus.add("Glass Water Bottle")
    corpus.add("Pure Water Bottle")
    rows = list(map(dict, corpus.conn.execute("SELECT * FROM external_product_seeds")))
    corpus.semantic_results = [rows, rows]
    args = dict(
        req=None, query="glass water bottle", market="US", query_semantic_class="default",
        limit=6, build_budget_ms=None, build_concurrency=None, include_seed_data_text_match=False,
        normalized_seed_strategy="unified_relevance", normalized_catalog_surface="all", page_offset=0,
    )
    narrow = await loader._load_external_seed_products_with_cache(**args, title_page_end=2)
    assert [p["title"] for p in narrow] == ["Glass Water Bottle"]
    assert len(corpus.calls) == 1
    full = await loader._load_external_seed_products_with_cache(**args, title_page_end=0)
    assert {p["title"] for p in full} == {"Glass Water Bottle", "Pure Water Bottle"}
    assert len(loader._EXTERNAL_SEED_SEARCH_CACHE) == 2


async def test_probe_timeout_does_not_consume_the_full_search_window(corpus, monkeypatch):
    async def slow(sql, values):
        if "retrieval_summary" not in sql:
            await asyncio.sleep(5)
        return []
    monkeypatch.setattr(corpus, "fetch_all", slow)
    result = await asyncio.wait_for(fetch(corpus, "slow query", query_timeout_seconds=0.15), timeout=0.8)
    assert not result.get("title_matched") and not result["query_timeout"]
    assert result["title_probe_timeout"]


async def test_title_does_not_begin_a_transaction_when_the_pool_is_busy(corpus):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def connection():
        await asyncio.sleep(5)
        yield

    corpus.url = "postgresql://db.example/catalog"
    corpus.is_connected = True
    corpus.connection = connection
    corpus.transaction = AsyncMock()
    corpus.execute = AsyncMock()
    result = await asyncio.wait_for(fetch(corpus, "Water Bottle", query_timeout_seconds=0.15), timeout=0.8)
    assert result["pool_exhausted"] and result["query_timeout"] and not result["rows"]
    corpus.transaction.assert_not_called()
    corpus.execute.assert_not_awaited()
    assert not corpus.calls


@pytest.mark.parametrize("reason", ["query_timeout", "budget_exhausted"])
@pytest.mark.parametrize("filled", [False, True])
@pytest.mark.parametrize("title_page_end", [0, 5])
@pytest.mark.parametrize("protected", [False, True])
async def test_incomplete_page_is_neither_cached_nor_retried(loader, monkeypatch, reason, filled, title_page_end, protected):
    monkeypatch.setenv("AGENT_DISCOVERY_BUDGET_ENABLED", "1" if protected else "0")
    from unittest.mock import Mock

    async def partial(*, metrics_out, **kwargs):
        metrics_out[reason] = True
        return [{"id": "partial"}] if filled else []

    cache = OrderedDict()
    refresh = Mock()
    monkeypatch.setattr(loader, "_load_external_seed_products_for_search", partial)
    monkeypatch.setattr(loader, "_schedule_external_seed_cache_refresh", refresh)
    monkeypatch.setattr(loader, "AGENT_EXTERNAL_SEED_CACHE_ENABLED", True)
    monkeypatch.setattr(loader, "_EXTERNAL_SEED_SEARCH_CACHE", cache)
    products = await loader._load_external_seed_products_with_cache(
        req=None, query="Water Bottle", market="US", query_semantic_class="default",
        limit=24, build_budget_ms=None, build_concurrency=None, include_seed_data_text_match=False,
        normalized_seed_strategy="unified_relevance", normalized_catalog_surface="all", page_offset=0,
        title_page_end=title_page_end,
    )
    assert bool(products) == filled
    if title_page_end or protected:
        assert not cache
        refresh.assert_not_called()
    else:
        assert bool(cache) == filled
        assert refresh.call_count == (0 if filled else 1)


@pytest.mark.parametrize("reason", ["query_timeout", "budget_exhausted", "title_query_exhausted"])
async def test_incomplete_background_page_preserves_the_existing_cache(loader, monkeypatch, reason):
    async def partial(*, metrics_out, **kwargs):
        metrics_out[reason] = True
        return [{"id": "partial"}]

    cache = OrderedDict()
    tasks = {}
    monkeypatch.setattr(loader, "_load_external_seed_products_for_search", partial)
    monkeypatch.setattr(loader, "_EXTERNAL_SEED_SEARCH_CACHE", cache)
    monkeypatch.setattr(loader, "_EXTERNAL_SEED_SEARCH_CACHE_INFLIGHT", tasks)
    loader._put_cached_external_seed_products("test", [{"id": "complete"}])
    assert loader._schedule_external_seed_cache_refresh(
        cache_key="test", req=None, query="Water Bottle", market="US", query_semantic_class="default",
        limit=24, build_budget_ms=None, build_concurrency=None, include_seed_data_text_match=False,
        page_offset=0, enable_broad_fallback=False, expansion_terms=None, brand_terms=None,
        brand_required_terms=None, brand_prefer_terms=None, brand_query_detected=False, title_page_end=5,
    )
    await tasks["test"]
    assert not tasks
    assert loader._get_cached_external_seed_products("test") == [{"id": "complete"}]


async def test_ordinary_recall_after_slow_title_can_serve_but_cannot_populate_the_cache(corpus, loader, monkeypatch):
    corpus.add("Water Bottle")
    rows = list(map(dict, corpus.conn.execute("SELECT * FROM external_product_seeds")))
    cache = OrderedDict()
    monkeypatch.setattr(loader, "AGENT_EXTERNAL_SEED_CACHE_ENABLED", True)
    monkeypatch.setattr(loader, "_EXTERNAL_SEED_SEARCH_CACHE", cache)
    monkeypatch.setattr(loader, "fetch_external_seed_rows", AsyncMock(side_effect=[
        {"rows": rows, "query_timeout": False, "title_probe_timeout": True},
        {"rows": [], "query_timeout": False},
    ]))
    products = await loader._load_external_seed_products_with_cache(
        req=None, query="Water Bottle", market="US", query_semantic_class="default",
        limit=24, build_budget_ms=None, build_concurrency=None, include_seed_data_text_match=False,
        normalized_seed_strategy="unified_relevance", normalized_catalog_surface="all", page_offset=0,
        title_page_end=5,
    )
    assert [p["title"] for p in products] == ["Water Bottle"]
    assert not cache


@pytest.fixture
def v2_search(loader, monkeypatch):
    from fastapi import BackgroundTasks, Request
    from routes import agent_v2
    from services import agent_decision_event_store

    monkeypatch.setenv("AGENT_EXTERNAL_SEED_TITLE_PROBE_ENABLED", "1")
    monkeypatch.delenv("AGENT_V2_PUBLIC_SEED_LOOKUP_ENABLED", raising=False)
    for name in ("record_decision_candidates", "record_decision_event", "record_exposure_events", "resolve_card_identities"):
        monkeypatch.setattr(agent_decision_event_store, name, AsyncMock())

    async def search(limit, offset=0, fast_mode=False, query="Water Bottle"):
        body = agent_v2.SearchProductsRequest(
            query=query, limit=limit, offset=offset, fast_mode=fast_mode, market="US"
        )
        return await agent_v2.search_products_v2(
            Request({"type": "http", "query_string": b"", "headers": []}), body, BackgroundTasks(), context=None
        )
    return search


@pytest.mark.parametrize("fast", [True, False])
async def test_exhausted_pool_surfaces_as_timeout_without_a_second_attempt(loader, v2_search, monkeypatch, fast):
    fetch_rows = AsyncMock(return_value={"rows": [], "query_timeout": True, "pool_exhausted": True})
    monkeypatch.setattr(loader, "fetch_external_seed_rows", fetch_rows)
    result = await v2_search(5, fast_mode=fast)
    health = result["metadata"]["route_health"]
    assert health["external_seed_query_timeout"] and health["external_seed_pool_exhausted"]
    fetch_rows.assert_awaited_once()


def _normalize_request_observations(result):
    # Timing and decision IDs vary between invocations. Keep every key, and all
    # other values (including ordering, pagination, offers and stage traces).
    metadata = result["metadata"]
    assert metadata["decision_id"] == metadata["decision_layer"]["decision_id"]
    metadata["decision_id"] = metadata["decision_layer"]["decision_id"] = "<request>"
    for obj in (metadata, metadata["route_health"]):
        for key in obj:
            if key.endswith("_ms"):
                obj[key] = 0
    return result


@pytest.mark.parametrize("title,lookup", [
    (None, None), ("0", "0"), ("invalid", "invalid"), ("1", "0"), ("0", "1"), ("1", "1"),
])
@pytest.mark.parametrize("protected", [False, True])
async def test_independent_rollout_and_main_response(corpus, loader, v2_search, monkeypatch, title, lookup, protected):
    monkeypatch.setenv("AGENT_DISCOVERY_BUDGET_ENABLED", "1" if protected else "0")
    from services.seller_admission import exclusion_check

    for name, value in (("AGENT_EXTERNAL_SEED_TITLE_PROBE_ENABLED", title),
                        ("AGENT_V2_PUBLIC_SEED_LOOKUP_ENABLED", lookup)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    snapshot = exclusion_check.ExclusionSnapshot((), {}, time.monotonic())
    refresh = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(exclusion_check, "current_snapshot", refresh)
    monkeypatch.setenv("SELLER_EXCLUSION", "off")
    corpus.add("Water Bottle", canonical_url="https://shop.example/products/1", price_amount=12)
    corpus.add("Outdoor Flask", canonical_url="https://shop.example/products/2", price_amount=18)
    rows = list(map(dict, corpus.conn.execute("SELECT * FROM external_product_seeds")))
    corpus.semantic_results = [rows[:1], rows]
    corpus.fetch_one = AsyncMock(return_value={"total_count": 2})
    loader.should_block_external_referral_runtime.return_value = (False, SimpleNamespace(status="healthy"))
    result = await v2_search(5)
    if protected:
        spans = result["metadata"]["route_health"].pop("external_seed_timing_ms")
        assert set(spans) == {
            "pool", "setup", "title_sql", "title_match", "page_sql", "count_sql",
            "expansion", "broadening", "build", "filter",
        }
        assert all(type(v) is int and v >= 0 for v in spans.values())
    result = _normalize_request_observations(result)
    assert refresh.await_count == (1 if lookup == "1" else 0)
    for p in result["products"]:
        if lookup == "1":
            assert p.pop("canonical_url") == f"https://shop.example/products/{p['product_id']}"
            assert p.pop("merchant_domain") == "shop.example"
        else:
            assert "canonical_url" not in p and "merchant_domain" not in p
    if title == "1":
        assert [p["product_id"] for p in result["products"]] == ["1"]
        assert len(corpus.calls) == 1 and "title_term_0" in corpus.calls[0][0]
        corpus.fetch_one.assert_not_awaited()
    else:
        assert len(corpus.calls) == 2 and all("title_term_0" not in q for q, _ in corpus.calls)
        if protected:
            corpus.fetch_one.assert_not_awaited()
            # Only the timing diagnostics may differ on a complete protected page.
            assert result["metadata"]["route_health"].pop("external_seed_pool_wait_ms") == 0
        else:
            assert corpus.fetch_one.await_count == 2
        # Captured by running this corpus through main 249ce17ea, before
        # either rollout. Never regenerate from the feature branch itself.
        baseline = Path(__file__).parent / "fixtures" / "external_seed_title_page_main.json"
        assert result == json.loads(baseline.read_text())


@pytest.mark.parametrize("size", [64, 100, 200])
async def test_v2_large_pages_keep_ordinary_recall_and_has_more(corpus, loader, v2_search, size, monkeypatch):
    # This checks pagination on a complete build. The real-time card build
    # cutoff can stop collection after one task on a busy runner. Zero disables
    # only that cutoff for this test. Budget exhaustion is tested separately.
    monkeypatch.setattr(loader, "AGENT_EXTERNAL_SEED_GENERAL_BUDGET_MS", 0)
    for i in range(205):
        corpus.add(f"Water Bottle {i}")
    corpus.semantic_results = [list(map(dict, corpus.conn.execute("SELECT * FROM external_product_seeds")))]
    result = await v2_search(size)
    assert len(result["products"]) == size
    assert len({p["product_id"] for p in result["products"]}) == size
    assert result["pagination"]["has_more"]
    assert any("retrieval_summary" in sql for sql, _ in corpus.calls)
    assert all("title_term_0" not in sql for sql, _ in corpus.calls)


@pytest.mark.parametrize("size,fast", [(5, False), (20, False), (20, True)])
async def test_v2_small_continuations_slice_the_same_prefix_once(corpus, v2_search, size, fast):
    for i in range(100):
        corpus.add(f"Water Bottle {i}")
    expected = [r[0] for r in corpus.conn.execute("SELECT id FROM external_product_seeds ORDER BY id DESC")]
    for offset in (0, size):
        result = await v2_search(size, offset=offset, fast_mode=fast)
        assert [p["product_id"] for p in result["products"]] == expected[offset:offset + size]
        assert result["pagination"]["has_more"]
    assert len(corpus.calls) == 2
    assert all(params["offset"] == 0 for _, params in corpus.calls)


async def test_saturated_prefix_with_too_few_survivors_falls_through(corpus, loader):
    for i in range(100):
        corpus.add(f"Water Bottle {i}")
    loader.should_block_external_referral_runtime.side_effect = lambda row, **kw: (int(row["id"]) > 10, "ok")
    corpus.semantic_results = [list(map(dict, corpus.conn.execute("SELECT * FROM external_product_seeds LIMIT 10")))]
    products = await loader._load_external_seed_products_for_search(
        req=None, query="water bottle", limit=80, title_page_end=20
    )
    assert len(products) == 10
    assert "retrieval_summary" in corpus.calls[1][0]


@pytest.mark.parametrize("reason,displayed", [
    ("snapshot_text", ["Default"]), ("verification_hold", []), ("duplicate_id", ["#02 Cherry"]),
])
async def test_option_removed_from_displayed_card_does_not_short_circuit(corpus, loader, monkeypatch, reason, displayed):
    # A raw variant is not guaranteed to survive the normal serving gates.
    data = {"variants": [{"id": "a", "title": "#01 Fig"}]}
    if reason == "snapshot_text":
        data = {"snapshot": json.dumps(data)}
    elif reason == "verification_hold":
        monkeypatch.setattr(loader, "external_referral_live_verification_reasons", lambda status: ["unverified"])
    else:
        data["variants"].insert(0, {"id": "a", "title": "#02 Cherry"})
    corpus.add("Liquid Blush Serum", data=data)
    rows = list(map(dict, corpus.conn.execute("SELECT * FROM external_product_seeds")))
    corpus.semantic_results = [rows, rows]
    metrics = {}
    products = await loader._load_external_seed_products_for_search(
        req=None, query="Liquid Blush Serum #01 Fig", limit=24, title_page_end=5, metrics_out=metrics
    )
    assert metrics["stage_b_attempted"]
    assert len(corpus.calls) == 3
    assert products and [v["title"] for v in products[0]["variants"]] == displayed


async def test_title_budget_exhaustion_cannot_cache_empty(corpus, loader, monkeypatch):
    async def slow(*args, **kwargs):
        await asyncio.sleep(5)
    monkeypatch.setattr(loader, "_build_external_seed_product", slow)
    corpus.add("Water Bottle")
    metrics = {}
    products = await loader._load_external_seed_products_for_search(
        req=None, query="water bottle", limit=24, title_page_end=5, metrics_out=metrics, build_budget_ms=10
    )
    assert not products and metrics["budget_exhausted"] and metrics["build_ms"] > 0
    assert metrics["rows_fetched"] == metrics["candidate_rows"] == 1
    assert not loader._should_cache_external_seed_result(products=products, metrics=metrics)
    assert len(corpus.calls) == 1


async def test_broad_fallback_time_includes_title_and_initial_recall(corpus, loader, monkeypatch):
    corpus.add("Glass Water Bottle")
    corpus.add("Pure Water Bottle")
    rows = list(map(dict, corpus.conn.execute("SELECT * FROM external_product_seeds")))
    monkeypatch.setattr(loader, "fetch_external_seed_rows", AsyncMock(side_effect=[
        {"title_matched": True, "rows": rows[:1], "query_ms": 10},
        {"rows": [], "query_ms": 20},
        {"rows": rows[1:], "query_ms": 30},
    ]))
    metrics = {}
    products = await loader._load_external_seed_products_for_search(
        req=None, query="glass water bottle", limit=24, title_page_end=5, metrics_out=metrics,
        brand_query_detected=True, brand_terms=["pure"],
    )
    assert [p["title"] for p in products] == ["Pure Water Bottle"]
    assert metrics["query_ms"] == 60


async def test_major_offset_preserves_normal_sql_cursor(corpus):
    result = await fetch(corpus, "water bottle", offset=60, title_page_end=65, limit=100)
    assert not result.get("title_matched")
    assert len(corpus.calls) == 1 and corpus.calls[0][1]["offset"] == 60
    assert "retrieval_summary" in corpus.calls[0][0]


async def test_separate_mixed_case_vendor_survives_card_check(corpus, loader):
    corpus.add("Liquid Blush Serum", data={"vendor": "WiLlOw"})
    products = await loader._load_external_seed_products_for_search(
        req=None, query="willow liquid blush serum", limit=24, title_page_end=5,
        brand_query_detected=True, brand_terms=["willow"],
    )
    assert [p["vendor"] for p in products] == ["WiLlOw"]
    assert len(corpus.calls) == 1


@pytest.mark.parametrize("connected", [False, True])
async def test_title_read_uses_local_timeout_only_on_a_connected_postgres_pool(corpus, connected):
    from contextlib import asynccontextmanager
    calls = []

    @asynccontextmanager
    async def transaction(*, force_rollback):
        assert force_rollback is True
        calls.append("transaction")
        yield

    corpus.url = "postgresql://db.example/catalog"
    corpus.is_connected = connected
    corpus.transaction = transaction
    corpus.execute = AsyncMock()
    corpus.add("Garden Trowel")
    result = await fetch(corpus, "Garden Trowel")
    assert result["title_matched"] and len(corpus.calls) == 1
    assert calls == (["transaction"] if connected else [])
    if connected:
        corpus.execute.assert_awaited_once()
        assert corpus.execute.await_args.args[0].startswith("SET LOCAL statement_timeout = ")
    else:
        corpus.execute.assert_not_awaited()


@pytest.mark.parametrize("brand,enabled,offset,want", [
    (True, "1", 0, 5), (True, "1", 5, 10), (False, "1", 0, 0),
    (True, "0", 0, 0), (True, "1", 60, 0),
])
async def test_brand_title_lookup_is_independent_and_windowed(loader, v2_search, monkeypatch, brand, enabled, offset, want):
    monkeypatch.setenv("AGENT_EXTERNAL_SEED_TITLE_PROBE_ENABLED", "0")
    monkeypatch.setenv("AGENT_EXTERNAL_SEED_BRAND_TITLE_ENABLED", enabled)
    monkeypatch.setattr(loader, "_detect_brand_query", lambda *_: {
        "brand_like": brand, "brand_terms": ["water"] if brand else [],
    })
    read = AsyncMock(return_value=[])
    monkeypatch.setattr(loader, "_load_external_seed_products_with_cache", read)
    await v2_search(5, offset=offset)
    assert read.await_args.kwargs["title_page_end"] == want


@pytest.mark.parametrize("scope,brands,matched", [
    ("brand_strict", ["willow beauty"], True),
    ("brand_strict", ["willow", "willow beauty"], True),
    ("brand_strict", ["other beauty"], False),
    ("brand_strict", None, False),
    ("default", ["willow beauty"], False),
])
async def test_multiword_brand_is_only_removed_from_title_anchors(corpus, scope, brands, matched):
    corpus.add("Cloud Blush", data={"brand": "Willow Beauty Lab"})
    corpus.add("Cloud Blush", data={"brand": "Other Beauty", "description": "Willow Beauty"})
    expected = corpus.add("Cloud Blush", data={"brand": "Willow Beauty"})
    out = await fetch(corpus, "Willow Beauty Cloud Blush", scope=scope, title_brand_terms=brands)
    assert bool(out.get("title_matched")) == matched
    if matched:
        assert [r["id"] for r in out["rows"]] == [expected]
        assert len(corpus.calls) == 1


async def test_brand_only_and_single_product_token_keep_ordinary_recall(corpus):
    for query in ("Willow Beauty", "Willow Beauty Blush"):
        before = len(corpus.calls)
        out = await fetch(corpus, query, scope="brand_strict", title_brand_terms=["willow beauty"])
        assert not out.get("title_matched")
        assert len(corpus.calls) == before + 1
        assert "title_term_0" not in corpus.calls[-1][0]


@pytest.mark.parametrize("query,enabled,ranked,offset,want", [
    ("Nimbus X1 camera", "1", "1", 0, 5),
    ("Nimbus X1 camera", "1", "1", 5, 10),
    ("Nimbus X1 camera", "1", "1", 60, 0),
    ("Nimbus X1 camera", "0", "1", 0, 0),
    ("Nimbus X1 camera", "1", "0", 0, 0),
    ("Nimbus X1", "1", "1", 0, 0),
    ("camera drone", "1", "1", 0, 0),
    ("eye patch 4g", "1", "1", 0, 0),
])
async def test_short_model_title_needs_two_anchors_and_a_bounded_window(
    loader, v2_search, monkeypatch, query, enabled, ranked, offset, want,
):
    monkeypatch.setenv("AGENT_EXTERNAL_SEED_TITLE_PROBE_ENABLED", "0")
    monkeypatch.setenv("AGENT_EXTERNAL_SEED_WORD_RANK_ENABLED", ranked)
    monkeypatch.setenv("AGENT_EXTERNAL_SEED_INDEXED_METADATA_ENABLED", enabled)
    monkeypatch.setattr(loader, "_detect_brand_query", lambda *_: {"brand_like": False, "brand_terms": []})
    read = AsyncMock(return_value=[])
    monkeypatch.setattr(loader, "_load_external_seed_products_with_cache", read)
    await v2_search(5, offset=offset, query=query)
    assert read.await_args.kwargs["title_page_end"] == want


async def test_short_model_title_never_accepts_a_different_model(corpus):
    corpus.add("Nimbus X10 Camera")
    corpus.add("Nimbus X2 Camera")
    expected = corpus.add("Nimbus X1 Camera")
    out = await fetch(corpus, "Nimbus X1 Camera")
    assert out["title_matched"] and [r["id"] for r in out["rows"]] == [expected]

"""Execute the first-page SQL, including pre-limit seller, suppression and market gates."""
import asyncio
import json
import sqlite3
from collections import OrderedDict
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
def corpus():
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


@pytest.fixture
def v2_search(loader, monkeypatch):
    from fastapi import BackgroundTasks, Request
    from routes import agent_v2
    from services import agent_decision_event_store

    for name in ("record_decision_candidates", "record_decision_event", "record_exposure_events", "resolve_card_identities"):
        monkeypatch.setattr(agent_decision_event_store, name, AsyncMock())

    async def search(limit, offset=0, fast_mode=False):
        body = agent_v2.SearchProductsRequest(
            query="Water Bottle", limit=limit, offset=offset, fast_mode=fast_mode, market="US"
        )
        return await agent_v2.search_products_v2(
            Request({"type": "http", "query_string": b"", "headers": []}), body, BackgroundTasks(), context=None
        )
    return search


@pytest.mark.parametrize("size", [64, 100, 200])
async def test_v2_large_pages_keep_ordinary_recall_and_has_more(corpus, v2_search, size):
    for i in range(205):
        corpus.add(f"Water Bottle {i}")
    corpus.semantic_results = [list(map(dict, corpus.conn.execute("SELECT * FROM external_product_seeds")))]
    result = await v2_search(size)
    assert len(result["products"]) == size
    assert result["pagination"]["has_more"]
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
    async def transaction():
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

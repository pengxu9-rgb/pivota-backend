"""AGENT_EXTERNAL_SEED_WORD_RANK_ENABLED: sort seed reads by query words matched before recency.

The WHERE keeps a row with ANY query word. Newest first, the row limit then cuts an old listing that has all of
them. tests/test_external_seed_word_rank_postgres.py runs the statement; this file holds the off path to what it was
and the on path to every read the loader makes.
"""
from unittest.mock import AsyncMock

import pytest

import routes.agent_api as agent_api
from services import external_seed_search as seeds

SWITCH = "AGENT_EXTERNAL_SEED_WORD_RANK_ENABLED"
WAS = "ORDER BY brand_term_hit DESC, created_at DESC, id DESC"
RANKED = "ORDER BY brand_term_hit DESC, query_words_hit DESC, created_at DESC, id DESC"


class Recorder:
    def __init__(self):
        self.sql, self.values = [], []

    async def fetch_all(self, query, values=None):
        self.sql.append(str(query))
        self.values.append(dict(values or {}))
        return []

    async def fetch_one(self, query, values=None):
        self.sql.append(str(query))
        self.values.append(dict(values or {}))
        return {"total_count": 0}


async def read(query="garden trowel", **kw):
    db = Recorder()
    await seeds.fetch_external_seed_rows(
        **{"database": db, "market": "US", "query": query, "limit": 24, "only_unattached": False, **kw})
    return db


@pytest.mark.parametrize("off", [None, ""])
async def test_without_a_rank_query_the_statement_and_binds_do_not_change(off):
    plain, given = await read(), await read(rank_query=off)
    assert (plain.sql, plain.values) == (given.sql, given.values)
    assert WAS in plain.sql[0]
    assert "query_words_hit" not in plain.sql[0] and not [k for k in plain.values[0] if k.startswith("word_")]


async def test_words_sort_after_the_brand_and_before_recency_without_loading_seed_data():
    off, on = await read(), await read(rank_query="garden trowel")
    assert RANKED in on.sql[0]
    ranked = on.sql[0].split("AS brand_term_hit,", 1)[1].split("AS query_words_hit", 1)[0]
    assert "seed_data" not in ranked and "LOWER(title) LIKE :word_1" in ranked
    assert {k: v for k, v in on.values[0].items() if k.startswith("word_")} == {
        "word_0": "%garden%", "word_1": "%trowel%"}
    # What may be returned is the same: the filters and the count are untouched.
    where = lambda sql: sql.split("FROM external_product_seeds", 1)[1].split("ORDER BY", 1)[0]
    assert where(on.sql[0]) == where(off.sql[0])
    assert (on.sql[1], on.values[1]) == (off.sql[1], off.values[1])


@pytest.mark.parametrize("query", ["the for with", "口红", "  ", "100% \\ _ '\" ;", "é" * 300, " ".join(f"w{i}" for i in range(400))])
async def test_odd_queries_build_a_complete_order(query):
    db = await read(query=query, rank_query=query)
    assert "created_at DESC, id DESC" in db.sql[0]
    bound = set(seeds.re.findall(r"(?<!:):([a-z_0-9]+)", db.sql[0]))
    assert bound == set(db.values[0])
    assert len([k for k in db.values[0] if k.startswith("word_")]) <= 8


def row(name):
    return {"id": name, "external_product_id": name, "market": "US", "title": name,
            "destination_url": f"https://shop.example/{name}", "seed_data": {"brand": "Example"}}


async def load(monkeypatch, answers, **kw):
    """The real loader over scripted reads. Returns the reads it asked for and the listings it kept, in order."""
    calls, answers = [], list(answers)

    async def fetch(**args):
        calls.append(args)
        return {"rows": [], "total_count": 0, "query_ms": 1, "query_timeout": False, "table_missing": False,
                **(answers.pop(0) if answers else {})}

    async def build(*, req, seed_row, **_):
        return {"id": seed_row["id"], "product_id": seed_row["id"], "merchant_id": "external_seed",
                "source": "external_seed", "title": seed_row["title"], "seed_data": seed_row["seed_data"]}

    monkeypatch.setattr(agent_api, "fetch_external_seed_rows", fetch)
    monkeypatch.setattr(agent_api, "get_allowed_domains_for_market", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent_api, "_build_external_seed_product", build)
    out = await agent_api._load_external_seed_products_for_search(**{
        "req": None, "query": "garden trowel", "limit": 3, "build_budget_ms": 2000, "build_concurrency": 1,
        "expansion_terms": ["hand tool"], "enable_broad_fallback": True, **kw})
    return calls, [p["id"] for p in out]


# main read empty -> expansion empty -> broad fallback; main read timed out -> lean rescue
PATHS = {"expansion and fallback": [{}, {}, {"rows": [row("a")]}],
         "timeout rescue": [{"query_timeout": True}, {"rows": [row(n) for n in "abc"]}, {}]}


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("switch", [None, "0", "1"])
async def test_every_read_of_the_loader_is_ranked_or_none_is(monkeypatch, path, switch):
    monkeypatch.delenv(SWITCH, raising=False)
    if switch is not None:
        monkeypatch.setenv(SWITCH, switch)
    calls, _ = await load(monkeypatch, PATHS[path])
    assert len(calls) >= 2
    if switch == "1":
        # The shopper's words, never the expansion's.
        assert [c.get("rank_query") for c in calls] == ["garden trowel"] * len(calls)
    else:
        assert not [c for c in calls if "rank_query" in c]


def lean(call):
    return bool(call.get("fast_multiterm"))


def hit(name, words=1):
    return {**row(name), "query_words_hit": words}


FULL = [hit(n) for n in "abc"]


@pytest.fixture
def no_expansion(monkeypatch):
    """A page of three is too short for the loader, which then adds an expansion read. Leave that out."""
    monkeypatch.setattr(agent_api, "_resolve_external_seed_stage_b_min_rows", lambda **_: 0)


@pytest.mark.parametrize("switch, brand, title_end, first_is_lean", [
    ("1", False, 0, True),             # ranked: the lean page is the page
    ("0", False, 0, False),            # off: today's read
    ("1", True, 0, False),             # a recognised brand ranks on seed_data
    ("1", False, 40, False),           # the title pass keeps its own order of reads
])
async def test_only_a_ranked_search_without_a_brand_reads_the_lean_page_first(no_expansion, monkeypatch, switch, brand, title_end, first_is_lean):
    monkeypatch.setenv(SWITCH, switch)
    kw = {"brand_query_detected": True, "brand_terms": ["garden"], "brand_prefer_terms": ["garden"]} if brand else {}
    calls, kept = await load(monkeypatch, [{"rows": FULL}], limit=3, title_page_end=title_end, enable_broad_fallback=False, **kw)
    assert [lean(c) for c in calls][0] is first_is_lean and kept == ["a", "b", "c"]
    assert not any(lean(c) for c in calls[1:]) and (brand or len(calls) == 1)


async def test_a_full_lean_page_asks_for_no_total_and_needs_none(no_expansion, monkeypatch):
    monkeypatch.setenv(SWITCH, "1")
    calls, kept = await load(monkeypatch, [{"rows": FULL, "total_count": None}], page_offset=6)
    assert len(calls) == 1 and calls[0]["include_total_count"] is False and calls[0]["offset"] == 6
    assert kept == ["a", "b", "c"]


@pytest.mark.parametrize("page", [FULL[:2], [*FULL[:2], hit("c", 0)], [*FULL[:2], row("c")], []])
async def test_a_page_the_lean_read_cannot_fill_comes_from_the_main_read_in_the_time_left(no_expansion, monkeypatch, page):
    monkeypatch.setenv(SWITCH, "1")
    calls, kept = await load(monkeypatch, [{"rows": page, "query_ms": 700}, {"rows": [hit(n) for n in "xyz"]}], page_offset=3)
    assert [lean(c) for c in calls] == [True, False] and kept == ["x", "y", "z"]
    assert calls[1]["query_timeout_seconds"] == pytest.approx(calls[0]["query_timeout_seconds"] - 0.7)
    same = lambda c: {k: v for k, v in c.items() if k not in {
        "fast_multiterm", "lean_where_min_tokens", "include_total_count", "query_timeout_seconds"}}
    assert same(calls[0]) == same(calls[1])


async def test_a_lean_read_that_times_out_is_not_repeated_and_leaves_no_time_for_the_main_read(monkeypatch):
    monkeypatch.setenv(SWITCH, "1")
    calls, _ = await load(monkeypatch, [{"query_timeout": True, "query_ms": 2000}, {}], enable_broad_fallback=False)
    assert [lean(c) for c in calls] == [True, False] and calls[1]["query"] != "garden trowel"  # the expansion


@pytest.mark.parametrize("main, want", [
    ({"query_timeout": True}, ["a", "b"]),                          # timed out empty: keep the direct matches
    ({"query_timeout": True, "rows": [hit("m")]}, ["m"]),
    ({"rows": []}, []),                                             # it finished: its answer stands
])
async def test_direct_matches_survive_a_main_read_that_times_out(no_expansion, monkeypatch, main, want):
    monkeypatch.setenv(SWITCH, "1")
    metrics = {}
    calls, kept = await load(monkeypatch, [{"rows": FULL[:2], "query_ms": 5}, {**main, "query_ms": 1995}],
                             expansion_terms=None, enable_broad_fallback=False, metrics_out=metrics)
    assert [lean(c) for c in calls][:2] == [True, False] and kept == want
    assert metrics["query_ms"] >= 2000


async def test_off_a_timed_out_main_read_is_still_rescued(no_expansion, monkeypatch):
    monkeypatch.setenv(SWITCH, "0")
    calls, kept = await load(monkeypatch, [{"query_timeout": True}, {"rows": FULL}])
    assert [lean(c) for c in calls] == [False, True] and kept == ["a", "b", "c"]


async def test_a_direct_match_is_not_pushed_out_by_expanded_words(monkeypatch):
    answers = [{"rows": [row("direct")]}, {"rows": [row("x1"), row("x2"), row("x3")]}]
    monkeypatch.setenv(SWITCH, "1")
    calls, kept = await load(monkeypatch, [{}, *answers])  # the lean read, then the same two
    assert len(calls) == 3 and "direct" in kept and len(kept) == 3
    monkeypatch.delenv(SWITCH)
    _, kept = await load(monkeypatch, answers)
    assert "direct" not in kept  # today's order, unchanged while the switch is off


async def test_a_ranked_page_never_answers_for_an_unranked_one(monkeypatch):
    keys = []
    monkeypatch.setattr(agent_api, "_get_cached_external_seed_products", lambda key: keys.append(key) or [])
    monkeypatch.setattr(agent_api, "_load_external_seed_products_for_search", AsyncMock(return_value=[]))
    for value in ("0", "1"):
        monkeypatch.setenv(SWITCH, value)
        await agent_api._load_external_seed_products_with_cache(
            req=None, query="garden trowel", market="US", limit=24, page_offset=0, query_semantic_class="default",
            build_budget_ms=2000, build_concurrency=1, include_seed_data_text_match=False,
            normalized_seed_strategy="unified_relevance", normalized_catalog_surface="agent_api")
    assert len(set(keys)) == 2 and keys[1] == keys[0] + "|words"


@pytest.mark.parametrize("query", [
    "garden trowel", "no serum", "serum or toner", "cream and toner", "oil free",
    "for dark skin", "refill with serum", "one two three four five six seven eight nine cream",
])
async def test_ambiguous_or_unscored_type_keeps_word_order(query):
    assert seeds._requested_product_pattern(query) is None


async def test_product_type_is_rank_only_and_keeps_brand_first():
    db = Recorder()
    db.url = "postgresql://localhost/fixture"
    for ranking in [None, "serum for sensitive skin"]:
        await seeds.fetch_external_seed_rows(
            database=db, market="US", query="serum for sensitive skin", rank_query=ranking,
            limit=8, only_unattached=False, prefer_terms=["Example"],
        )
    off, on = [sql for sql in db.sql if "ORDER BY brand_term_hit" in sql]
    assert "requested_product" not in off
    assert "ORDER BY brand_term_hit DESC, CASE WHEN title ~* :requested_product" in on
    assert "END DESC, query_words_hit DESC, created_at DESC, id DESC" in on
    assert off.split("FROM external_product_seeds")[1].split("ORDER BY")[0] == (
        on.split("FROM external_product_seeds")[1].split("ORDER BY")[0]
    )


@pytest.mark.parametrize("query,broad", [
    ("sunscreen for dark skin no white cast", True), ("daily SPF 50 cream", True),
    ("serum for fine lines", False), ("foundation for dark skin warm undertone", False),
    ("spf 50", False),
])
async def test_only_ranked_broad_postgres_lean_pages_fold(query, broad):
    for pg, fast, rank in [(True, True, query), (False, True, query), (True, False, query), (True, True, None)]:
        db = Recorder()
        db.url = "postgresql://localhost/fixture" if pg else "sqlite:///fixture"
        await seeds.fetch_external_seed_rows(database=db, market="US", query=query, rank_query=rank,
                                             limit=8, only_unattached=False, fast_multiterm=fast,
                                             lean_where_min_tokens=1 if fast else None)
        applied = bool(broad and pg and fast and rank)
        assert ("CROSS JOIN LATERAL" in db.sql[0]) == applied
        assert ("LIKE ANY (ARRAY[" in db.sql[0]) == applied
        assert ("inline_terms.title_fold LIKE :word_0" in db.sql[0]) == applied


@pytest.mark.parametrize("ranked", ["0", "1"])
@pytest.mark.parametrize("timeout", [False, True])
async def test_suppress_expansion_preserves_only_the_ordinary_primary_reads(monkeypatch, ranked, timeout):
    monkeypatch.setenv(SWITCH, ranked)
    monkeypatch.setenv("AGENT_EXTERNAL_SEED_SKIP_ORDINARY_EXPANSION", "1")
    metrics = {}
    direct = {"query_timeout": timeout, "rows": [] if timeout else [row("direct")]}
    calls, kept = await load(monkeypatch, [direct, direct], enable_broad_fallback=False, metrics_out=metrics)
    assert all(c["query"] == "garden trowel" and c["limit"] == 3 for c in calls)
    assert not metrics.get("stage_b_attempted")
    assert kept == ([] if timeout else ["direct"])
    assert metrics["query_timeout"] == timeout


@pytest.mark.parametrize("brand", [True, False])
async def test_only_ordinary_cache_keys_change_when_expansion_is_suppressed(monkeypatch, brand):
    keys = []
    monkeypatch.setattr(agent_api, "_get_cached_external_seed_products", lambda key: keys.append(key) or [])
    monkeypatch.setattr(agent_api, "_load_external_seed_products_for_search", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent_api, "_schedule_external_seed_cache_refresh", lambda **kw: False)
    for enabled in ("0", "1", "0"):
        monkeypatch.setenv("AGENT_EXTERNAL_SEED_SKIP_ORDINARY_EXPANSION", enabled)
        await agent_api._load_external_seed_products_with_cache(
            req=None, query="garden trowel", market="US", limit=24, page_offset=0, query_semantic_class="default",
            build_budget_ms=2000, build_concurrency=1, include_seed_data_text_match=False, brand_query_detected=brand,
            normalized_seed_strategy="unified_relevance", normalized_catalog_surface="agent_api")
    assert keys[0] == keys[2]
    assert keys[1] == keys[0] + ("" if brand else "|no-expansion")


async def test_suppress_ordinary_expansion_keeps_brand_lookup_recovery(monkeypatch):
    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.setenv("AGENT_EXTERNAL_SEED_SKIP_ORDINARY_EXPANSION", "1")
    calls, _ = await load(monkeypatch, [{"query_timeout": True}, {"rows": FULL}],
                          brand_query_detected=True, brand_terms=["garden"])
    assert [lean(c) for c in calls[:2]] == [False, True]
    assert all(c["scope"] in {"brand_strict", "brand_broad"} for c in calls)


INDEXED_METADATA = "AGENT_EXTERNAL_SEED_INDEXED_METADATA_ENABLED"


@pytest.mark.parametrize("enabled", [False, True])
async def test_indexed_metadata_only_completes_a_short_ranked_page(no_expansion, monkeypatch, enabled):
    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.setenv(INDEXED_METADATA, "1" if enabled else "0")
    calls, kept = await load(monkeypatch, [
        {"rows": FULL[:2], "query_ms": 80},
        {"rows": FULL},
    ], query="x1 camera")
    assert kept == ["a", "b", "c"]
    assert len(calls) == 2 and not calls[0].get("light")
    assert bool(calls[1].get("light")) == enabled
    assert calls[1]["include_total_count"] is not enabled
    assert calls[1]["query_timeout_seconds"] == pytest.approx(calls[0]["query_timeout_seconds"] - .08)


async def test_indexed_metadata_timeout_keeps_direct_matches(no_expansion, monkeypatch):
    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.setenv(INDEXED_METADATA, "1")
    calls, kept = await load(monkeypatch, [{"rows": FULL[:2]}, {"query_timeout": True}], query="x1 camera")
    assert calls[1]["light"] and kept == ["a", "b"]


@pytest.mark.parametrize("brand, ranked", [(False, True), (True, True), (False, False)])
async def test_metadata_cache_isolation(monkeypatch, brand, ranked):
    monkeypatch.setenv(SWITCH, "1" if ranked else "0")
    keys = []
    monkeypatch.setattr(agent_api, "_get_cached_external_seed_products", lambda key: keys.append(key) or [])
    monkeypatch.setattr(agent_api, "_load_external_seed_products_for_search", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent_api, "_schedule_external_seed_cache_refresh", lambda **kw: False)
    for enabled in ("0", "1", "0"):
        monkeypatch.setenv(INDEXED_METADATA, enabled)
        await agent_api._load_external_seed_products_with_cache(
            req=None, query="x1 camera", market="US", limit=24, page_offset=0, query_semantic_class="default",
            build_budget_ms=2000, build_concurrency=1, include_seed_data_text_match=False, brand_query_detected=brand,
            normalized_seed_strategy="unified_relevance", normalized_catalog_surface="agent_api")
    assert keys[0] == keys[2]
    assert (keys[1] != keys[0]) == (ranked and not brand)


async def test_model_probe_misses_keep_indexed_recall_and_ordinary_expansion(monkeypatch):
    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.setenv(INDEXED_METADATA, "1")
    monkeypatch.setenv("AGENT_EXTERNAL_SEED_SKIP_ORDINARY_EXPANSION", "0")
    calls, kept = await load(monkeypatch, [{}, {"rows": FULL}], query="Nimbus X1 camera", title_page_end=2)
    assert len(calls) == 2 and kept == ["a", "b", "c"]
    assert calls[0]["title_page_end"] == 2 and calls[0]["light"] and not calls[0]["include_total_count"]
    assert not calls[1].get("light") and calls[1]["query"] != calls[0]["query"]

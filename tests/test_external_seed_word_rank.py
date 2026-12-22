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


async def test_a_direct_match_is_not_pushed_out_by_expanded_words(monkeypatch):
    answers = [{"rows": [row("direct")]}, {"rows": [row("x1"), row("x2"), row("x3")]}]
    monkeypatch.setenv(SWITCH, "1")
    calls, kept = await load(monkeypatch, answers)
    assert len(calls) == 2 and "direct" in kept and len(kept) == 3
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

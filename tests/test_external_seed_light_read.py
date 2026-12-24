"""AGENT_EXTERNAL_SEED_LIGHT_READ_ENABLED: a search for something we do not hold ends in "nothing", not in a timeout.

The usual read unpacks seed_data (about 34 KB) up to four times for each row a word brings in, and the wider reads after
it do so again with a time limit each. tests/test_external_seed_light_read_postgres.py runs the statement and compares
its rows with the usual one's; this file holds the order of the reads, their shared time limit and what is said when
one is cut off.
"""
import re

import pytest

import routes.agent_api as agent_api
from services import external_seed_search as seeds
from tests.test_external_seed_word_rank import lean, load, read, row

SWITCH = "AGENT_EXTERNAL_SEED_LIGHT_READ_ENABLED"
CUT_OFF = {"query_timeout": True}


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.delenv("AGENT_EXTERNAL_SEED_WORD_RANK_ENABLED", raising=False)


def rows(names):
    return {"rows": [row(n) for n in names]}


async def test_off_nothing_changes(monkeypatch):
    plain, given = await read(), await read(light=False)
    assert (plain.sql, plain.values) == (given.sql, given.values) and "search_text" not in plain.sql[0]
    monkeypatch.setenv(SWITCH, "0")
    calls, _ = await load(monkeypatch, [])
    assert [lean(c) for c in calls] == [False, False, False] and not [c for c in calls if "light" in c]
    assert calls[0]["include_total_count"] is True
    metrics = {}
    _, found = await load(monkeypatch, [{}, CUT_OFF, rows("x")], metrics_out=metrics)
    assert found == ["x"] and metrics["query_timeout"] is False, "today a later read that finds something hides it"
    monkeypatch.delenv(SWITCH)
    calls, _ = await load(monkeypatch, [])
    assert not [c for c in calls if "light" in c]


@pytest.mark.parametrize("query", ["garden trowel", "the for with", "口红", "100% \\ _ '\" ;", "é" * 300, "new-york 50% off"])
@pytest.mark.parametrize("whole", [False, True])
async def test_every_value_is_bound_and_a_reusable_plan_can_take_the_index(query, whole):
    db = await read(query=query, light=True, prefer_terms=["garden"], include_seed_data_text_match=whole)
    bound = set(re.findall(r"(?<!:):([a-z_0-9]+)", db.sql[0]))
    assert bound == set(db.values[0])
    # The index holds active rows only. A bound status hides that from a plan made for any status.
    assert "status = 'active'" in db.sql[0] and "status" not in db.values[0]
    gate = db.sql[0].split("AND (search_text LIKE", 1)[1].split(") AND ", 1)[0]
    assert "seed_data" not in gate
    if whole:
        assert "seed_data" not in db.sql[0].split("AS brand_term_hit", 1)[1].split("ORDER BY", 1)[0]


async def test_the_titles_read_stays_the_lean_read():
    only_titles = dict(fast_multiterm=True, lean_where_min_tokens=1)
    usual, light = await read(**only_titles), await read(**only_titles, light=True)
    assert light.sql[0] == usual.sql[0].replace("status = :status", "status = 'active'")


@pytest.mark.parametrize("query, phrase", [("garden trowel", False), ("trowel", False), ("口红", True), ("a\\\\b trowel", True), ("%", True)])
async def test_the_whole_phrase_is_left_out_only_where_a_word_says_the_same(query, phrase):
    assert ((await read(query=query, light=True)).values[0].get("q_like") == f"%{query}%") is phrase


@pytest.mark.parametrize("query", ["", "  "])
async def test_a_page_without_a_search_is_read_as_before(monkeypatch, query):
    calls, found = await load(monkeypatch, [rows("abc")], query=query)
    assert [lean(c) for c in calls] == [False] and "light" not in calls[0] and found == ["a", "b", "c"]
    assert calls[0]["include_total_count"] is True


async def test_a_page_the_titles_fill_needs_no_other_read(monkeypatch):
    monkeypatch.setattr(agent_api, "_resolve_external_seed_stage_b_min_rows", lambda **_: 0)
    calls, found = await load(monkeypatch, [rows("abc")])
    assert [lean(c) for c in calls] == [True] and found == ["a", "b", "c"]
    assert calls[0]["light"] is True and calls[0]["include_total_count"] is False


@pytest.mark.parametrize("main, found", [
    ("xay", ["a", "x", "y"]),     # a full page of loose matches does not cut the product that has the word in its name
    ("xyz", ["a", "x", "y"]),
    ("xa", ["x", "a"]),           # nothing was cut: the main read as it is
])
async def test_the_main_read_follows_when_titles_do_not_fill_the_page(monkeypatch, main, found):
    metrics = {}
    calls, got = await load(monkeypatch, [rows("a"), rows(main)], expansion_terms=["garden", "gardentrowel"], metrics_out=metrics)
    assert [lean(c) for c in calls[:2]] == [True, False] and got == found
    assert calls[1]["light"] is True and metrics["rows_fetched"] == len(found)
    assert calls[1]["include_total_count"] is False, "nothing reads the count, and it repeats the whole read"


async def test_nothing_held_is_two_finished_reads_and_no_timeout(monkeypatch):
    metrics = {}
    calls, found = await load(monkeypatch, [], enable_broad_fallback=False, metrics_out=metrics,
                              expansion_terms=["garden", "trowel", "gardentrowel"])
    assert [lean(c) for c in calls] == [True, False] and found == []
    assert metrics["query_timeout"] is False and metrics["stage_b_attempted"] is False
    assert metrics["skip_reason"] == "no_seed_candidates"


async def test_an_expansion_with_other_words_still_reads_and_stays_behind(monkeypatch):
    calls, found = await load(monkeypatch, [rows("a"), rows("a"), rows("xy")], expansion_terms=["hand tool"])
    assert [c["query"] for c in calls] == ["garden trowel"] * 2 + ["garden trowel gardentrowel hand tool handtool"]
    assert found == ["a", "x", "y"]


# Which read is cut off, and what the search has by then.
@pytest.mark.parametrize("answers, found", [
    ([CUT_OFF], []),
    ([rows("a"), CUT_OFF], ["a"]),
    ([{}, CUT_OFF], []),
    ([{}, {}, CUT_OFF], []),
    ([{}, {}, {}, CUT_OFF], []),
    ([rows("a"), CUT_OFF, rows("x")], ["a", "x"]),
    ([{}, CUT_OFF, {}, rows("x")], ["x"]),
])
async def test_a_read_that_was_cut_off_is_said_to_be(monkeypatch, answers, found):
    metrics = {}
    _, got = await load(monkeypatch, answers, metrics_out=metrics)
    assert got == found and metrics["query_timeout"] is True and metrics["skip_reason"] == "query_timeout"
    assert agent_api._external_seed_fill_reason_from_metrics(metrics, default=None) == "external_seed_query_timeout"


@pytest.mark.parametrize("light, sent, limits", [("1", 2, [2.0, 1.0]), ("0", 3, [2.0, 3.0, 4.0])])
async def test_all_reads_share_one_time_limit(monkeypatch, light, sent, limits):
    monkeypatch.setenv(SWITCH, light)
    for name, value in (("STAGE_A_QUERY", 2.0), ("STAGE_B_QUERY", 3.0), ("QUERY", 4.0)):
        monkeypatch.setattr(agent_api, f"AGENT_EXTERNAL_SEED_{name}_TIMEOUT_SECONDS", value)
    monkeypatch.setenv("SEED_STAGE_A_LEAN_TIMEOUT_RESCUE", "0")
    now = [100.0]
    monkeypatch.setattr(agent_api.time, "perf_counter", lambda: now[0])
    asked = []

    async def fetch(**args):
        asked.append(round(args["query_timeout_seconds"], 2))
        now[0] += args["query_timeout_seconds"]
        return {"rows": [], "total_count": 0, "query_ms": 1, "query_timeout": True, "table_missing": False}

    monkeypatch.setattr(agent_api, "fetch_external_seed_rows", fetch)
    metrics = {}
    out = await agent_api._load_external_seed_products_for_search(
        req=None, query="garden trowel", limit=3, build_budget_ms=2000, build_concurrency=1,
        expansion_terms=["hand tool"], enable_broad_fallback=True, metrics_out=metrics)
    assert out == [] and asked == limits and len(asked) == sent and metrics["query_timeout"] is True


async def test_a_read_there_was_no_time_left_for_counts_as_cut_off(monkeypatch):
    monkeypatch.setattr(agent_api, "AGENT_EXTERNAL_SEED_STAGE_B_QUERY_TIMEOUT_SECONDS", 3.0)
    now, sent = [100.0], []
    monkeypatch.setattr(agent_api.time, "perf_counter", lambda: now[0])

    async def fetch(**args):
        sent.append(args["query"])
        now[0] += 1.49
        return {"rows": [], "total_count": 0, "query_ms": 1490, "query_timeout": False, "table_missing": False}

    monkeypatch.setattr(agent_api, "fetch_external_seed_rows", fetch)
    metrics = {}
    out = await agent_api._load_external_seed_products_for_search(
        req=None, query="garden trowel", limit=3, build_budget_ms=2000, build_concurrency=1,
        expansion_terms=["hand tool"], enable_broad_fallback=True, metrics_out=metrics)
    assert out == [] and len(sent) == 2 and metrics["query_timeout"] is True
    assert [r["timeout"] for r in metrics["reads"]] == [False, False, True, True]


async def test_the_line_in_the_log_has_times_and_counts_and_not_the_search(monkeypatch):
    lines = []
    monkeypatch.setattr(agent_api.logger, "info", lambda text, *args: lines.append(text % args))
    monkeypatch.setattr(agent_api, "AGENT_EXTERNAL_SEED_CACHE_ENABLED", True)
    monkeypatch.setattr(agent_api, "_EXTERNAL_SEED_SEARCH_CACHE", type(agent_api._EXTERNAL_SEED_SEARCH_CACHE)())
    monkeypatch.setattr(agent_api, "_schedule_external_seed_cache_refresh", lambda **_: False)

    async def fetch(**args):
        return {"rows": [], "total_count": 0, "query_ms": 7, "query_timeout": not args.get("fast_multiterm"),
                "table_missing": False}

    monkeypatch.setattr(agent_api, "fetch_external_seed_rows", fetch)
    keys = []
    monkeypatch.setattr(agent_api, "_get_cached_external_seed_products", lambda key: keys.append(key))
    ask = dict(req=None, query="garden trowel", market="US", query_semantic_class="default", limit=24,
               build_budget_ms=None, build_concurrency=None, include_seed_data_text_match=False,
               normalized_seed_strategy="unified_relevance", normalized_catalog_surface="all", page_offset=0)
    assert await agent_api._load_external_seed_products_with_cache(**ask) == []
    assert lines == ["external seed read light=True reads=titles:7ms/0 main:7ms/0/timeout build_ms=0 rows_built=0 timeout=True"]
    monkeypatch.setenv(SWITCH, "0")
    await agent_api._load_external_seed_products_with_cache(**ask)
    assert keys[0] == keys[1] + "|light"

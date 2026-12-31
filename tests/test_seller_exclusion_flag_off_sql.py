"""ADR-033 P4: with SELLER_EXCLUSION off, every SQL statement P4 changed is byte for byte the statement it was.

Migration 307 (the mark column) is not applied in production yet, so a statement that NAMES the column would fail
there: the predicate's text must be left out, not just made true. tests/fixtures/seller_exclusion_flag_off_sql_v1.json
holds each changed statement as the tree P4 started from (f51f18019) builds it (tests/seller_exclusion_sql_render.py
says how each is rendered), with the two retired Surratt keys added to the four catalog offer NOT IN
lists independently of the seller-exclusion flag. This file renders the same statements in this tree with the switch off and compares
them, character for character. It also holds:

  * the site list is complete: every literal that carries a P4 fragment is pinned, and no pinned one lost it;
    the four sites added on 2026-12-09 (agent_api's two /products/resolve catalog reads, the assembler's seed-by-id
    read, the citable recall lane) were checked against main e6c6ee76f's own literals, which they render to;
  * each fragment is "" with the switch off and names the mark with it on;
  * with the switch on, each driven statement is the flag-off statement plus the mark, and nothing else.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import seller_exclusion_sql_render as render  # noqa: E402

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "seller_exclusion_flag_off_sql_v1.json"
GOLDEN = json.loads(FIXTURE.read_text("utf-8"))
MARK = "excluded_by_admission_id"


@pytest.fixture(autouse=True)
def _flag_off(monkeypatch):
    monkeypatch.delenv("SELLER_EXCLUSION", raising=False)


@pytest.mark.parametrize("relpath", sorted(GOLDEN["literals"]))
def test_flag_off_each_changed_literal_is_the_pre_p4_text(relpath):
    """Both ways: a changed literal that is not the base tree's text, and a pinned one that lost its fragment."""
    assert render.fragment_texts()[relpath] == GOLDEN["literals"][relpath]
    assert not any(MARK in text or "sx_" in text for text in GOLDEN["literals"][relpath])


def test_the_pin_holds_every_changed_literal():
    assert {k: len(v) for k, v in GOLDEN["literals"].items()} == {
        "routes/agent_shop_gateway.py": 14, "routes/agent_api.py": 6, "services/agent_pdp_view_assembler.py": 4,
        "services/pivot_query_service.py": 8}


def test_flag_off_each_driven_statement_is_the_pre_p4_text():
    now = render.driven_statements()
    assert now == GOLDEN["driven"]
    assert not any(MARK in text for text in now.values())


@pytest.mark.parametrize("value", ["", "off", "false", "0", "no", "enforce"])
def test_each_fragment_is_empty_with_the_switch_off(monkeypatch, value):
    from services.external_seed_search import seed_exclusion_clause
    from services.seller_admission import exclusion_check as sx

    monkeypatch.setenv("SELLER_EXCLUSION", value)
    assert seed_exclusion_clause() == ""
    assert sx.offer_exclusion_clause("o") == ""
    assert sx.product_exclusion_clause("cp") == ""
    assert sx.mark_clause("seed") == ""
    assert sx.sku_has_unmarked_offer_clause("s") == ""


async def test_the_products_cache_clause_is_empty_off_and_with_nothing_excluded(monkeypatch):
    from services.seller_admission import exclusion_check as sx

    sx.reset_state()
    try:
        assert await sx.connected_sql(surface="t") == ("", {})
        monkeypatch.setenv("SELLER_EXCLUSION", "on")
        import time

        sx._STATE.snapshot = sx.ExclusionSnapshot((), {}, time.monotonic())
        assert await sx.connected_sql(surface="t") == ("", {})
    finally:
        sx.reset_state()


@pytest.mark.parametrize("value", ["on", "true", "1", "yes", " ON "])
def test_each_fragment_names_the_mark_with_the_switch_on(monkeypatch, value):
    from services.external_seed_search import seed_exclusion_clause
    from services.seller_admission import exclusion_check as sx

    monkeypatch.setenv("SELLER_EXCLUSION", value)
    assert seed_exclusion_clause().strip() == "AND external_product_seeds.excluded_by_admission_id IS NULL"
    assert sx.offer_exclusion_clause("o").strip() == "AND o.excluded_by_admission_id IS NULL"
    assert sx.product_exclusion_clause("cp").strip() == "AND cp.excluded_by_admission_id IS NULL"


def test_flag_on_the_driven_statements_add_the_mark_and_nothing_else(monkeypatch):
    off = render.driven_statements()
    monkeypatch.setenv("SELLER_EXCLUSION", "on")
    import asyncio

    on = asyncio.run(render._driven())
    assert set(on) == set(off)
    for key in off:
        assert MARK in on[key], key
        stripped = (on[key]
                    .replace("\n                  AND external_product_seeds.excluded_by_admission_id IS NULL", "")
                    .replace("\n                       AND o.excluded_by_admission_id IS NULL", "")
                    .replace(" AND o.excluded_by_admission_id IS NULL", "")
                    .replace("\n        AND cp.excluded_by_admission_id IS NULL", "")
                    .replace(" AND catalog_products.excluded_by_admission_id IS NULL", ""))
        assert stripped == off[key], key


def test_the_mark_comes_before_the_limit_and_the_window(monkeypatch):
    monkeypatch.setenv("SELLER_EXCLUSION", "on")
    from routes import agent_shop_gateway as gw

    sql = gw._catalog_offers_statement("", "", resolved_only=False)
    assert sql.index("o.excluded_by_admission_id IS NULL") < sql.index(") base")
    assert sql.index("o.excluded_by_admission_id IS NULL") < sql.rindex("LIMIT")

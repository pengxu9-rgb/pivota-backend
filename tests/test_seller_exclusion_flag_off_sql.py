"""ADR-033 P4: with SELLER_EXCLUSION off, every SQL statement P4 changed is byte for byte the statement it was.

Migration 307 (the mark column) is not applied in production yet, so a statement that NAMES the column would fail
there: the predicate's text must be left out, not just made true. tests/fixtures/seller_exclusion_flag_off_sql_v1.json
holds each changed statement as the tree P4 started from (f51f18019) builds it (tests/seller_exclusion_sql_render.py
says how each is rendered); this file renders the same statements in this tree with the switch off and compares
them, character for character. It also holds:

  * the site list is complete: every literal that carries a P4 fragment is pinned, and no pinned one lost it;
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


def test_the_pinned_sites_are_exactly_the_literals_that_carry_a_fragment():
    assert render.fragment_sites() == GOLDEN["sites"]


@pytest.mark.parametrize("key", sorted(GOLDEN["statements"]))
def test_flag_off_each_changed_statement_is_the_pre_p4_text(key):
    now = render.render_all(GOLDEN["sites"])
    assert now[key] == GOLDEN["statements"][key]
    assert MARK not in now[key]


def test_every_statement_was_rendered():
    assert set(render.render_all(GOLDEN["sites"])) == set(GOLDEN["statements"])


@pytest.mark.parametrize("value", ["", "off", "false", "0", "no", "enforce"])
def test_each_fragment_is_empty_with_the_switch_off(monkeypatch, value):
    from services.external_seed_search import seed_exclusion_clause
    from services.seller_admission import exclusion_check as sx

    monkeypatch.setenv("SELLER_EXCLUSION", value)
    assert seed_exclusion_clause() == ""
    assert sx.offer_exclusion_clause("o") == ""
    assert sx.product_exclusion_clause("cp") == ""
    assert sx.mark_clause("seed") == ""
    assert sx.token_seller_ctx(destination_url="https://www.examplestore.test/p") == {}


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
                    .replace("\n        AND cp.excluded_by_admission_id IS NULL", "")
                    .replace(" AND catalog_products.excluded_by_admission_id IS NULL", ""))
        assert stripped == off[key], key


def test_the_mark_comes_before_the_limit_and_the_window(monkeypatch):
    monkeypatch.setenv("SELLER_EXCLUSION", "on")
    from routes import agent_shop_gateway as gw

    sql = gw._catalog_offers_statement("", "", resolved_only=False)
    assert sql.index("o.excluded_by_admission_id IS NULL") < sql.index(") base")
    assert sql.index("o.excluded_by_admission_id IS NULL") < sql.rindex("LIMIT")

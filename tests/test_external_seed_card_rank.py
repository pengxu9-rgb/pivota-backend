from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import BackgroundTasks, Request

from services.external_seed_card_rank import rerank_external_cards


def card(title, description="", source="external_seed"):
    return dict(title=title, description=description, source=source, id=title, product_id=title,
                merchant_id=source, currency="USD", price=10, in_stock=True)


def rank(cards, query):
    rerank_external_cards(cards, query, lambda c: c["source"] == "external_seed")


@pytest.mark.parametrize("query,right,detail,plain,wrong", [
    ("serum for fine lines", "Smoothing Serum", "Visibly softens fine lines", "Plain Serum", "Fine Lines Mask"),
    ("foundation for dark skin warm undertone", "Soft Foundation", "Dark skin with warm undertones", "Plain Foundation", "Dark Spot Serum"),
    ("dark spot serum", "Targeted Serum", "Helps with discoloration", "Plain Serum", "Dark Spot Cream"),
    ("face oil for dry skin", "Facial Oil", "For dry skin", "Face Oil", "Face Oil-Free Moisturizer for Dry Skin"),
    ("sheet mask for dull skin", "Brightening Sheet-Mask", "", "Sheet Mask", "Radiance Clay Mask"),
    ("gentle cleanser for eczema prone skin", "Gentle Cleanser", "For eczema prone skin", "Foam Cleanser", "Gentle Eczema Cream"),
    ("retinol night cream", "Recovery Night Cream", "Contains retinol", "Night Cream", "Night Cream Brush"),
    ("concealer medium warm", "Concealer Medium Warm", "", "Concealer", "Medium Warm Foundation"),
    ("vitamin c eye cream", "Vitamin C Eye Cream", "", "Eye Cream", "Vitamin C Face Cream"),
])
def test_type_then_attributes_then_existing_order(query, right, detail, plain, wrong):
    good = card(right, detail)
    weak = card(plain)
    cards = [card(wrong), weak, good]
    rank(cards, query)
    assert cards[0] is good and cards[1] is weak and cards[2]["title"] == wrong


def test_source_positions_exact_title_and_stable_ties():
    internal = card("Internal", source="shopify")
    cards = [card("Wrinkle Mask"), internal, card("A Serum"), card("B Serum"),
             card("Serum for fine lines"), card("Fine Lines Serum")]
    before = deepcopy(cards)
    rank(cards, "serum for fine lines")
    assert [item["title"] for item in cards] == [
        "Serum for fine lines", "Internal", "Fine Lines Serum", "A Serum", "B Serum", "Wrinkle Mask"]
    assert cards[1] is internal
    assert sorted(cards, key=lambda c: c["id"]) == sorted(before, key=lambda c: c["id"])


def test_full_coverage_then_title_and_negation():
    cards = [card("Retinol-free Night Cream"), card("Night Cream", "Without retinol"),
             card("B Night Cream", "Retinol"), card("A Retinol Night Cream")]
    rank(cards, "retinol night cream")
    assert [c["title"] for c in cards] == [
        "A Retinol Night Cream", "B Night Cream", "Retinol-free Night Cream", "Night Cream"]
    shade = [card("Warm Foundation", "Wash with warm water to remove dark spots"),
             card("Foundation for dark skin"), card("Deep Foundation", "Dark skin, warm undertone")]
    rank(shade, "foundation for dark skin warm undertone")
    assert [c["title"] for c in shade] == ["Deep Foundation", "Foundation for dark skin", "Warm Foundation"]


@pytest.mark.parametrize("query", ["no serum", "serum or toner", "foundation brush holder", "gardening", ""])
def test_no_explicit_type_keeps_order(query):
    cards = [card("Mask"), card("Serum"), card("Toner"), card("Foundation")]
    before = deepcopy(cards)
    rank(cards, query)
    assert cards == before


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("fast", [False, True])
async def test_route_reranks_before_cutting_pages(monkeypatch, enabled, fast):
    from routes import agent_api as api

    sorter = Mock(wraps=rerank_external_cards)
    monkeypatch.setattr(api, "rerank_external_cards", sorter)
    monkeypatch.setenv("AGENT_EXTERNAL_SEED_WORD_RANK_ENABLED", str(int(enabled)))
    monkeypatch.setattr(api, "_detect_brand_query", lambda _: {})
    monkeypatch.setattr(api, "_ensure_brand_dictionary_loaded", AsyncMock())
    monkeypatch.setattr(api, "log_agent_request", AsyncMock())
    monkeypatch.setattr(api.database, "fetch_all", AsyncMock(return_value=[]))
    monkeypatch.setattr(api, "_load_external_seed_products_with_cache", AsyncMock(side_effect=lambda **kw: [
        card("Fine Lines Eye Mask"), card("Plain Serum"), card("A Serum", "Targets wrinkles")]))
    ctx = SimpleNamespace(agent_id="qa", allowed_merchants=None, can_access_merchant=lambda mid: True)
    titles = []
    for offset in [0, 1]:
        req = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b""})
        result = await api.agent_search_products(
            req=req, background_tasks=BackgroundTasks(), query="serum for fine lines", context=ctx,
            limit=1, offset=offset, market="US", serving_market="US", fast_mode=fast,
            search_all_merchants=fast, external_seed_only=not fast, external_seed_strategy="unified_relevance")
        titles += [c["title"] for c in result["products"]]
    assert sorter.call_count == (2 if enabled else 0)
    if enabled:
        assert titles == ["A Serum", "Plain Serum"]
    else:
        assert titles[0] != "A Serum"

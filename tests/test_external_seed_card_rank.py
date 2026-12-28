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


@pytest.mark.parametrize("query,kind,negative,positive", [
    ("serum for sensitive skin", "Serum", "Not recommended for sensitive skin", "Recommended for sensitive skin"),
    ("foundation for oily skin", "Foundation", "Unsuitable for oily skin", "Suitable for oily skin"),
    ("serum with retinol", "Serum", "Does not contain retinol", "Contains retinol"),
    ("serum with retinol", "Serum", "Doesn’t contain any retinol", "Contains a small amount of retinol"),
    ("serum with retinol", "Serum", "Free from added retinol", "No fragrance. Contains retinol"),
    ("serum with retinol", "Serum", "Without fragrance, retinol or alcohol", "No fragrance, contains retinol"),
    ("serum for sensitive skin", "Serum", "Not for oily or sensitive skin", "Not for oily skin, suitable for sensitive skin"),
    ("serum for sensitive skin", "Serum", "Unsuitable for dry, oily or sensitive skin", "Not for oily skin but recommended for sensitive skin"),
    ("serum for dry skin", "Serum", "Not especially suitable for very dry skin", "Not for oily skin; for dry skin"),
    ("serum for dark spots", "Serum", "Not intended to help with discoloration", "Helps with discoloration"),
    ("sunscreen with no white cast", "Sunscreen", "Does not promise no white cast", "Leaves no white cast"),
])
def test_attribute_evidence_respects_polarity(query, kind, negative, positive):
    plain = card("Plain " + kind)
    denied = card("Other " + kind, negative)
    supported = card("Third " + kind, positive)
    cards = [plain, denied, supported]
    rank(cards, query)
    assert cards == [supported, plain, denied]


@pytest.mark.parametrize("title,description", [
    ("Sensitive Skin Serum", "Not recommended for sensitive skin"),
    ("Serum for Sensitive Skin", "Unsuitable for sensitive skin"),
    ("Serum", "Sensitive formula. Not suitable for sensitive skin."),
    ("Serum", "Not recommended for sensitive skin. Tested on sensitive skin."),
    ("Serum", "Tested on sensitive skin. Not recommended for sensitive skin."),
    ("Serum not intended for sensitive skin", "Sensitive skin"),
])
def test_denial_blocks_repeated_alias_or_title_boost(title, description):
    plain = card("Original Serum")
    cards = [plain, card(title, description)]
    rank(cards, "serum for sensitive skin")
    assert cards[0] is plain


def test_excluded_query_attribute_does_not_promote_its_presence():
    plain = card("Original Serum")
    cards = [plain, card("Other Serum", "Contains retinol")]
    rank(cards, "serum for dry skin that does not contain retinol")
    assert cards[0] is plain


@pytest.mark.parametrize("query,title,detail", [
    ("Serum for sensitive skin", "Serum for sensitive skin", "Not for sensitive or oily skin."),
    ("Serum for oily skin", "Serum for oily skin", "Not for oily or combination skin."),
    ("serum with retinol for sensitive skin", "Serum with retinol", "Not for sensitive or oily skin."),
    ("serum with retinol for sensitive skin", "Serum", "Contains retinol. Not for sensitive or oily skin."),
    ("serum for sensitive skin", "Serum", "Tested on sensitive skin. Not for sensitive or oily skin."),
    ("serum for sensitive skin", "Serum", "Not for sensitive or oily skin. Tested on sensitive skin."),
    ("serum with retinol", "Serum", "No parabens and retinol."),
    ("serum with retinol", "Serum", "Does not contain oils and include retinol."),
])
def test_coordinated_exclusions_cannot_revive_a_bonus(query, title, detail):
    plain = card("Plain Serum")
    cards = [plain, card(title, detail)]
    rank(cards, query)
    assert cards[0] is plain


@pytest.mark.parametrize("query,detail", [
    ("serum for sensitive skin", "No fragrance and suitable for sensitive skin."),
    ("serum for sensitive skin", "No fragrance, ideal for sensitive skin."),
    ("serum for sensitive skin", "Contains no alcohol and is suitable for sensitive skin."),
    ("serum with retinol", "No parabens, enriched with retinol."),
    ("serum with retinol", "Does not contain oils, includes retinol."),
    ("serum with retinol", "No parabens and contains retinol."),
    ("serum with no white cast for sensitive skin", "Suitable for sensitive skin."),
    ("serum for sensitive skin", "Leaves no white cast for sensitive skin."),
])
def test_new_predicate_ends_previous_exclusion(query, detail):
    supported = card("Other Serum", detail)
    cards = [card("Plain Serum"), supported]
    rank(cards, query)
    assert cards[0] is supported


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

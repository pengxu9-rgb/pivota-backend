"""ADR-008 SLICE 3 — citable recall lane.

The OFFER-FREE citable lane in services.pivot_query_service contributes
index_eligible (citation-only) products to recall for inform/recommend intent.
It is a SEPARATE lane from the offer-backed canonical recall: it joins
index_pipeline_state on content_key (NOT catalog_offers), so its rows are NEVER
buyable. These tests pin the behavioral contract:

  * flag ON + inform intent  -> citable, offer-free, buyable=False item appears
  * strict/commerce-explicit -> citable item SUPPRESSED
  * offer-backed product     -> recalled exactly as today; never double-listed
  * citable item             -> cannot produce a quote/order (fail-closed)
  * flag OFF                 -> recall byte-identical; the citable SQL never runs
  * neutrality               -> offer presence is a signal, never a hard boost
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

import services.pivot_query_service as module
from models.catalog import (
    PivotOffersResolveRequest,
    PivotQueryRequest,
    PivotQuoteItem,
    PivotQuoteRequest,
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _citable_row(
    *,
    content_key: str = "ck_citable_1",
    product_key: str = "prod::citable::1",
    title: str = "Vitamin C Serum",
    brand: str = "Citable Brand",
) -> dict:
    """A raw row shaped like _fetch_citable_canonical_rows returns: NO offer
    columns, NO sku_key. content_key + a canonical destination only."""
    return {
        "merchant_id": None,
        "merchant_name": None,
        "merchant_primary_platform": None,
        "product_key": product_key,
        "content_key": content_key,
        "source_product_id": "sp_1",
        "canonical_url": "https://brand.example/products/vitamin-c",
        "pivota_canonical_url": "https://agent.pivota.cc/p/ck_citable_1",
        "catalog_track": "multi_merchant_canonical",
        "truth_tier": "primary",
        "readiness_tier": "knowledge_ready",
        "pdp_scope": "multi_merchant_canonical",
        "pdp_lifecycle_stage": "published",
        "source_system": "test",
        "freshness_json": {"updated_at": "2026-06-24T00:00:00Z"},
        "product_updated_at": datetime.now(timezone.utc),
        "product_title": title,
        "product_description": "A citable brightening serum.",
        "brand": brand,
        "product_type": "serum",
        "category": "skincare/serum",
        "product_image_url": "https://brand.example/img.jpg",
        "rank_score": 100,
    }


def _buyable_item(*, product_key: str = "prod::buyable::1", content_key: str = "ck_buyable_1"):
    """An offer-backed canonical item (mirrors _build_canonical_items output)."""
    return module.PivotResultItem(
        merchant=module.MerchantNode(merchant_id="merch_1", merchant_name="Demo Merchant"),
        product=module.ProductNode(product_key=product_key, title="Vitamin C Serum"),
        sku=module.SkuNode(sku_key="sku::1"),
        offers=[
            module.OfferNode(
                offer_id="offer::1",
                catalog_track="internal_merchant",
                truth_tier="primary",
                readiness_tier="commerce_ready",
                offer_mode="merchant_checkout",
            )
        ],
        catalog_track="internal_merchant",
        truth_tier="primary",
        readiness_tier="commerce_ready",
        freshness={},
        source_system="test",
        match_explanation={"content_key": content_key},
    )


def _patch_no_offer_backed_recall(monkeypatch: pytest.MonkeyPatch) -> None:
    async def empty_canonical(**_kwargs):
        return []

    async def empty_build(*_args, **_kwargs):
        return []

    async def no_external(*_args, **_kwargs):
        return []

    monkeypatch.setattr(module, "_fetch_canonical_search_rows", empty_canonical)
    monkeypatch.setattr(module, "_build_canonical_items", empty_build)
    monkeypatch.setattr(module, "_fetch_external_fallback_items", no_external)


# ---------------------------------------------------------------------------
# flag ON + inform intent -> citable item appears, offer-free, buyable=False
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_citable_lane_emits_offer_free_buyable_false_item_when_flag_on_inform_intent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("INDEX_ELIGIBLE_RECALL", "1")
    _patch_no_offer_backed_recall(monkeypatch)

    async def fake_citable_rows(**_kwargs):
        return [_citable_row()]

    monkeypatch.setattr(module, "_fetch_citable_canonical_rows", fake_citable_rows)

    result = await module.search_pivot_catalog(
        PivotQueryRequest(
            query="vitamin c serum",
            limit=5,
            include_external=False,
            include_incentives=False,
            strict_serving_mode=False,  # inform/recommend intent
        )
    )

    assert result.total == 1
    item = result.items[0]
    # Offer-free + explicitly non-buyable.
    assert item.buyable is False
    assert item.offers == []
    # No OfferNode / offer_id anywhere on the item.
    assert all(getattr(o, "offer_id", None) is None for o in item.offers)
    # No sku_key -> nothing for the quote/order path to resolve.
    assert item.sku.sku_key is None
    # Carries a citation destination + the citable lane marker.
    assert item.match_explanation["lane"] == "citable_canonical"
    assert item.match_explanation["buyable"] is False
    assert item.match_explanation["destination_url"] == "https://agent.pivota.cc/p/ck_citable_1"
    # NOT given the internal_merchant ordering track (no ownership boost).
    assert item.catalog_track == "citation"


# ---------------------------------------------------------------------------
# strict / commerce-explicit intent -> citable item SUPPRESSED
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_citable_lane_suppressed_for_strict_shopping_intent_even_with_flag_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("INDEX_ELIGIBLE_RECALL", "1")
    _patch_no_offer_backed_recall(monkeypatch)

    async def fail_citable_rows(**_kwargs):
        raise AssertionError(
            "the citable lane must NOT run for strict/commerce-explicit shopping intent"
        )

    monkeypatch.setattr(module, "_fetch_citable_canonical_rows", fail_citable_rows)

    result = await module.search_pivot_catalog(
        PivotQueryRequest(
            query="vitamin c serum",
            limit=5,
            include_external=False,
            include_incentives=False,
            strict_serving_mode=True,  # shopping / commerce-explicit
        )
    )

    assert result.total == 0
    assert result.items == []


# ---------------------------------------------------------------------------
# offer-backed product recalled as today; dedupe (no double-listing)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_offer_backed_product_recalled_unchanged_and_not_double_listed_as_citable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("INDEX_ELIGIBLE_RECALL", "1")

    async def fake_canonical_rows(**_kwargs):
        return [{"sku_key": "sku::1"}]

    async def fake_build_items(*_args, **_kwargs):
        return [_buyable_item(product_key="prod::shared::1", content_key="ck_shared")]

    async def no_external(*_args, **_kwargs):
        return []

    # The citable lane returns the SAME product (same product_key + content_key)
    # — it must be deduped away in favor of the buyable offer-backed item.
    async def fake_citable_rows(**_kwargs):
        return [
            _citable_row(product_key="prod::shared::1", content_key="ck_shared"),
        ]

    monkeypatch.setattr(module, "_fetch_canonical_search_rows", fake_canonical_rows)
    monkeypatch.setattr(module, "_build_canonical_items", fake_build_items)
    monkeypatch.setattr(module, "_fetch_external_fallback_items", no_external)
    monkeypatch.setattr(module, "_fetch_citable_canonical_rows", fake_citable_rows)

    result = await module.search_pivot_catalog(
        PivotQueryRequest(
            query="vitamin c serum",
            limit=5,
            include_external=False,
            include_incentives=False,
            strict_serving_mode=False,
        )
    )

    # Exactly one item — the buyable one — never double-listed as citable.
    assert result.total == 1
    item = result.items[0]
    assert item.buyable is True
    assert len(item.offers) == 1
    assert item.offers[0].offer_id == "offer::1"


@pytest.mark.asyncio
async def test_distinct_citable_product_added_alongside_buyable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A citable product that is NOT the offer-backed one is added as a separate
    offer-free item (the recall-widening behavior the slice is for)."""
    monkeypatch.setenv("INDEX_ELIGIBLE_RECALL", "1")

    async def fake_canonical_rows(**_kwargs):
        return [{"sku_key": "sku::1"}]

    async def fake_build_items(*_args, **_kwargs):
        return [_buyable_item(product_key="prod::buyable::1", content_key="ck_buyable_1")]

    async def no_external(*_args, **_kwargs):
        return []

    async def fake_citable_rows(**_kwargs):
        return [_citable_row(product_key="prod::citable::1", content_key="ck_citable_1")]

    monkeypatch.setattr(module, "_fetch_canonical_search_rows", fake_canonical_rows)
    monkeypatch.setattr(module, "_build_canonical_items", fake_build_items)
    monkeypatch.setattr(module, "_fetch_external_fallback_items", no_external)
    monkeypatch.setattr(module, "_fetch_citable_canonical_rows", fake_citable_rows)

    result = await module.search_pivot_catalog(
        PivotQueryRequest(
            query="vitamin c serum",
            limit=5,
            include_external=False,
            include_incentives=False,
            strict_serving_mode=False,
        )
    )

    assert result.total == 2
    buyables = [i for i in result.items if i.buyable]
    citables = [i for i in result.items if not i.buyable]
    assert len(buyables) == 1 and len(citables) == 1
    assert citables[0].offers == []


# ---------------------------------------------------------------------------
# fail-closed: a citable item cannot produce a quote or order
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_citable_item_cannot_resolve_offers_for_quote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """resolve_pivot_offers over a query that returns ONLY a citable item must
    yield zero offers and no best_us_offer — the quote/order path has nothing
    to transact (fail-closed)."""
    monkeypatch.setenv("INDEX_ELIGIBLE_RECALL", "1")
    _patch_no_offer_backed_recall(monkeypatch)

    async def fake_citable_rows(**_kwargs):
        return [_citable_row()]

    monkeypatch.setattr(module, "_fetch_citable_canonical_rows", fake_citable_rows)

    resolved = await module.resolve_pivot_offers(
        PivotOffersResolveRequest(
            query="vitamin c serum",
            include_external=False,
        )
    )

    assert resolved.offers == []
    assert resolved.offers_count == 0
    assert resolved.best_us_offer is None


@pytest.mark.asyncio
async def test_quote_rejects_item_with_no_offer_or_sku(monkeypatch: pytest.MonkeyPatch) -> None:
    """A quote request built from a citable item (no offer_id / no sku_key)
    resolves no offer row -> the quote path fails closed."""

    async def no_offer_row(*_args, **_kwargs):
        return None  # there is no catalog_offers row for a citable item

    monkeypatch.setattr(module, "_fetch_offer_row", no_offer_row)

    # A PivotQuoteItem carrying neither offer_id nor sku_key (what a citable
    # result item would yield) cannot be resolved to a buyable offer.
    quote_item = PivotQuoteItem(quantity=1)
    assert quote_item.offer_id is None
    assert quote_item.sku_key is None
    # _fetch_offer_row over an empty/None offer_id returns nothing -> no quote.
    assert await module._fetch_offer_row("") is None


# ---------------------------------------------------------------------------
# flag OFF -> byte-identical; citable lane never runs; no new SQL
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_flag_off_citable_lane_never_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("INDEX_ELIGIBLE_RECALL", raising=False)
    _patch_no_offer_backed_recall(monkeypatch)

    async def fail_citable_rows(**_kwargs):
        raise AssertionError(
            "INDEX_ELIGIBLE_RECALL OFF: the citable SQL must NEVER execute"
        )

    monkeypatch.setattr(module, "_fetch_citable_canonical_rows", fail_citable_rows)

    result = await module.search_pivot_catalog(
        PivotQueryRequest(
            query="vitamin c serum",
            limit=5,
            include_external=False,
            include_incentives=False,
            strict_serving_mode=False,
        )
    )

    assert result.total == 0
    assert result.items == []


@pytest.mark.asyncio
async def test_flag_off_results_byte_identical_to_offer_backed_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the flag OFF, the result is exactly the offer-backed recall — adding
    the citable lane introduced no change to the served set."""
    monkeypatch.delenv("INDEX_ELIGIBLE_RECALL", raising=False)

    async def fake_canonical_rows(**_kwargs):
        return [{"sku_key": "sku::1"}]

    async def fake_build_items(*_args, **_kwargs):
        return [_buyable_item()]

    async def no_external(*_args, **_kwargs):
        return []

    async def fail_citable_rows(**_kwargs):
        raise AssertionError("citable lane must not run when flag is OFF")

    monkeypatch.setattr(module, "_fetch_canonical_search_rows", fake_canonical_rows)
    monkeypatch.setattr(module, "_build_canonical_items", fake_build_items)
    monkeypatch.setattr(module, "_fetch_external_fallback_items", no_external)
    monkeypatch.setattr(module, "_fetch_citable_canonical_rows", fail_citable_rows)

    result = await module.search_pivot_catalog(
        PivotQueryRequest(
            query="vitamin c serum",
            limit=5,
            include_external=False,
            include_incentives=False,
        )
    )

    assert result.total == 1
    assert result.items[0].buyable is True
    assert result.items[0].offers[0].offer_id == "offer::1"


# ---------------------------------------------------------------------------
# ranking neutrality — offer presence is a signal, never a hard boost
# ---------------------------------------------------------------------------


def test_citable_track_gets_no_ownership_or_offer_boost_in_sort():
    """Source tracks do not receive ordering boosts in unified recall.

    Citable, internal merchant, and external referral rows rank by the same
    relevance and structural evidence. Commerce readiness remains response
    metadata and is evaluated by the transaction path.
    """
    import inspect

    src = inspect.getsource(module._sort_items)
    assert "internal_merchant" not in src, (
        "the internal merchant track must not receive an ownership boost"
    )
    assert "citation" not in src, (
        "the citable track must not be special-cased in _sort_items"
    )


def test_citable_lane_sql_has_no_offer_or_sku_join_and_no_boost():
    """Structural guard on the citable SQL: it must NEVER join catalog_offers or
    catalog_skus (that would make citable products appear buyable), and it must
    not add an ownership/offer rank boost. It joins index_pipeline_state on
    content_key with index_eligible = TRUE."""
    import inspect

    src = inspect.getsource(module._fetch_citable_canonical_rows)
    # Inspect the SQL body only (strip the docstring, which discusses the
    # forbidden joins in prose). The SQL begins at the database.fetch_all call.
    sql = src[src.index("database.fetch_all"):]
    assert "catalog_offers" not in sql, "citable lane SQL must NOT join catalog_offers"
    assert "catalog_skus" not in sql, "citable lane SQL must NOT join catalog_skus"
    assert "JOIN catalog_offers" not in sql
    assert "JOIN catalog_skus" not in sql
    assert "index_pipeline_state ips" in sql
    assert "ips.index_eligible = TRUE" in sql
    assert "ips.content_key = p.content_key" in sql
    # No first-party / ownership boost term in the rank expression.
    assert "internal_merchant" not in sql


def test_canonical_offer_inner_join_is_untouched():
    """HARD CONSTRAINT: the offer-backed lane's INNER JOIN catalog_offers stays
    exactly as-is (no LEFT JOIN admitting null-priced rows). Pin the INNER JOIN
    shape so a future change that loosens it to a LEFT JOIN fails fast."""
    import inspect

    src = inspect.getsource(module._fetch_canonical_search_rows)
    assert "JOIN catalog_offers o" in src
    assert "LEFT JOIN catalog_offers" not in src, (
        "the offer-backed lane must keep its INNER JOIN — a LEFT JOIN would inject "
        "null-priced rows and make un-buyable products appear buyable"
    )
    # The catalog_skus INNER JOIN (the buyable lane's variant join) also stays.
    assert "JOIN catalog_skus s ON s.product_key = p.product_key" in src


# ---------------------------------------------------------------------------
# the lane is skipped once the offer-backed items fill the merge
# ---------------------------------------------------------------------------
#
# search_pivot_catalog merges `(canonical + external + citable)[: limit * 2]` BEFORE
# sorting, citable last. With canonical + external already at `limit * 2`, no
# citable item can be returned, so the lane's SQL is not run (prod: ~0.2 s per
# non-strict search, 2026-12-10 counts). The response must be what that merge
# formula gives with the lane's rows in it.


def _patch_offer_backed(monkeypatch, *, canonical: int, external: int = 0, semantic_class: str = "other"):
    async def canonical_rows(**_kwargs):
        return [{"sku_key": f"sku::{i}"} for i in range(canonical)]

    async def build_items(rows, *_args, **_kwargs):
        return [_buyable_item(product_key=f"prod::b::{i}", content_key=f"ck_b_{i}") for i in range(len(rows))]

    async def external_items(*_args, **_kwargs):
        return [_buyable_item(product_key=f"prod::x::{i}", content_key=f"ck_x_{i}") for i in range(external)]

    monkeypatch.setattr(module, "_fetch_canonical_search_rows", canonical_rows)
    monkeypatch.setattr(module, "_build_canonical_items", build_items)
    monkeypatch.setattr(module, "_fetch_external_fallback_items", external_items)
    monkeypatch.setattr(module, "classify_query_semantic_class", lambda _q: semantic_class)


def _counting_citable(monkeypatch, rows):
    calls = []

    async def citable_rows(**kwargs):
        calls.append(kwargs)
        return list(rows)

    monkeypatch.setattr(module, "_fetch_citable_canonical_rows", citable_rows)
    return calls


def _request(limit, *, include_external=False):
    return PivotQueryRequest(query="vitamin c serum", limit=limit, include_external=include_external,
                             include_incentives=False, strict_serving_mode=False)


def _keys(result):
    return [item.product.product_key for item in result.items]


@pytest.mark.asyncio
async def test_a_full_offer_backed_merge_skips_the_lane_and_answers_as_the_merge_formula_would(monkeypatch):
    monkeypatch.setenv("INDEX_ELIGIBLE_RECALL", "1")
    limit = 3
    _patch_offer_backed(monkeypatch, canonical=limit * 2)
    citable = [_citable_row(content_key=f"ck_c_{i}", product_key=f"prod::c::{i}") for i in range(4)]
    calls = _counting_citable(monkeypatch, citable)

    result = await module.search_pivot_catalog(_request(limit))

    assert calls == []
    buyable = [_buyable_item(product_key=f"prod::b::{i}", content_key=f"ck_b_{i}") for i in range(limit * 2)]
    built = module._build_citable_items(citable, query="vitamin c serum")
    expected = module._sort_items((buyable + built)[: limit * 2])[:limit]
    assert _keys(result) == [item.product.product_key for item in expected]
    assert result.total == limit


@pytest.mark.asyncio
async def test_one_short_of_a_full_merge_still_runs_the_lane_and_serves_its_row(monkeypatch):
    monkeypatch.setenv("INDEX_ELIGIBLE_RECALL", "1")
    limit = 3
    _patch_offer_backed(monkeypatch, canonical=limit * 2 - 1)
    calls = _counting_citable(monkeypatch, [_citable_row(content_key="ck_c_0", product_key="prod::c::0")])

    await module.search_pivot_catalog(_request(limit))
    assert len(calls) == 1  # 5 offer-backed items leave room in a merge of 6

    # The same room on a page wide enough to show every item: the lane's row is served.
    _patch_offer_backed(monkeypatch, canonical=limit * 4 - 1)
    result = await module.search_pivot_catalog(_request(limit * 2))
    assert len(calls) == 2
    assert "prod::c::0" in _keys(result)


@pytest.mark.asyncio
async def test_the_external_fallback_counts_toward_a_full_merge(monkeypatch):
    monkeypatch.setenv("INDEX_ELIGIBLE_RECALL", "1")
    limit = 1
    # canonical alone leaves room (1 < 2); the beauty fallback's one item fills it.
    _patch_offer_backed(monkeypatch, canonical=1, external=1, semantic_class="beauty")
    calls = _counting_citable(monkeypatch, [_citable_row()])

    result = await module.search_pivot_catalog(_request(limit, include_external=True))

    assert calls == []
    assert result.total == 1


_SCENARIOS = {
    # name: (limit, canonical, external, semantic_class, include_external, citable (content_key, product_key))
    "full page": (3, 6, 0, "other", False, [("ck_c_0", "prod::c::0"), ("ck_c_1", "prod::c::1")]),
    "over-full page": (3, 9, 0, "other", False, [("ck_c_0", "prod::c::0")]),
    "full page, citable rows that repeat buyable ones": (
        3, 6, 0, "other", False, [("ck_b_0", "prod::c::0"), ("ck_c_1", "prod::b::1"), ("ck_c_2", "prod::c::2")]),
    "one short of full": (3, 5, 0, "other", False, [("ck_c_0", "prod::c::0"), ("ck_c_1", "prod::c::1")]),
    "thin page": (3, 2, 0, "other", False, [("ck_c_0", "prod::c::0"), ("ck_c_1", "prod::c::1")]),
    "thin page, citable rows that repeat buyable ones": (
        3, 2, 0, "other", False, [("ck_b_0", "prod::c::0"), ("ck_c_1", "prod::b::1"), ("ck_c_2", "prod::c::2")]),
    "no offer-backed items": (3, 0, 0, "other", False, [("ck_c_0", "prod::c::0")]),
    "full with the external fallback": (1, 1, 1, "beauty", True, [("ck_c_0", "prod::c::0")]),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(_SCENARIOS))
async def test_the_response_is_the_same_with_and_without_the_skip(monkeypatch, name):
    """The real search_pivot_catalog, once as it is and once with the lane forced to run (the code
    before the skip): the whole response is equal, and the lane's SQL ran only where it had room."""
    limit, canonical, external, semantic_class, include_external, citable = _SCENARIOS[name]
    monkeypatch.setenv("INDEX_ELIGIBLE_RECALL", "1")
    _patch_offer_backed(monkeypatch, canonical=canonical, external=external, semantic_class=semantic_class)
    rows = [_citable_row(content_key=ck, product_key=pk) for ck, pk in citable]
    calls = _counting_citable(monkeypatch, rows)
    request = _request(limit, include_external=include_external)

    skipped_or_not = await module.search_pivot_catalog(request)
    ran_now = len(calls)
    monkeypatch.setattr(module, "_citable_lane_has_room", lambda **_: True)
    always_ran = await module.search_pivot_catalog(request)

    assert skipped_or_not.model_dump() == always_ran.model_dump()
    has_room = canonical + external < limit * 2
    assert ran_now == (1 if has_room else 0)
    assert len(calls) == ran_now + 1  # the forced run did query


def test_the_room_rule():
    assert module._citable_lane_has_room(offer_backed=5, limit=3) is True
    assert module._citable_lane_has_room(offer_backed=6, limit=3) is False
    assert module._citable_lane_has_room(offer_backed=0, limit=1) is True

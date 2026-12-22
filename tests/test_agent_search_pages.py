"""Page 2 of a search starts where page 1 ended.

The listing read used to skip `offset` rows and the page cut then skipped `offset` more, so a shopper paging
through results never saw the products in between, and a short list came back empty after promising more.
The search runs through its own route and loader here; only the table read and the card builder are stand-ins.
"""
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

import routes.agent_api as api

LIMIT = 20


@pytest.fixture
def client():
    from main import app

    return TestClient(app)


@pytest.fixture
def table(monkeypatch):
    """A listings table of `size` rows, newest first, and every read made of it."""
    reads = []
    state = {"size": 0}

    async def fetch(**kw):
        reads.append((kw["offset"], kw["limit"]))
        rows = [{"id": f"s{i:03d}", "external_product_id": f"ext_{i:03d}", "title": f"Garden trowel {i:03d}",
                 "seed_data": {}} for i in range(state["size"])]
        return {"rows": rows[kw["offset"]:kw["offset"] + kw["limit"]], "total_count": len(rows), "query_ms": 1,
                "query_timeout": False, "table_missing": False}

    async def build(*, seed_row, **_):
        return {"id": seed_row["external_product_id"], "product_id": seed_row["external_product_id"],
                "merchant_id": "external_seed", "source": "external_seed", "title": seed_row["title"],
                "description": "", "price": 9.0, "currency": "USD", "in_stock": True}

    async def nothing(*_, **__):
        return []

    monkeypatch.setattr(api, "fetch_external_seed_rows", fetch)
    monkeypatch.setattr(api, "_build_external_seed_product", build)
    monkeypatch.setattr(api.database, "fetch_all", nothing)
    monkeypatch.setattr(api, "log_agent_request", AsyncMock(return_value=None))
    api._EXTERNAL_SEED_SEARCH_CACHE.clear()
    yield state, reads
    api._EXTERNAL_SEED_SEARCH_CACHE.clear()


def page(client, offset, *, fast, limit=LIMIT, query="garden trowel"):
    api._EXTERNAL_SEED_SEARCH_CACHE.clear()  # each page may be answered by another server
    answer = client.get(
        "/agent/v1/products/search",
        params={"query": query, "market": "US", "limit": limit, "offset": offset, "search_all_merchants": "true",
                "fast_mode": "true" if fast else "false", "allow_external_seed": "true",
                "external_seed_strategy": "unified_relevance"},
        headers={"X-API-Key": "test-api-key"},
    )
    assert answer.status_code == 200, answer.text
    body = answer.json()
    return [p["product_id"] for p in body["products"]], body["pagination"]


@pytest.mark.parametrize("fast", [True, False])
@pytest.mark.parametrize("size", [30, 60, 200])
def test_pages_follow_on_without_gaps_or_repeats(client, table, fast, size):
    table[0]["size"] = size
    seen, offset, more = [], 0, True
    while more:
        ids, pagination = page(client, offset, fast=fast)
        assert ids, f"page at {offset} is empty after the page before it promised more"
        seen += ids
        offset, more = offset + LIMIT, pagination["has_more"]
    assert sorted(seen) == [f"ext_{i:03d}" for i in range(min(size, LIMIT * 4))]
    assert pagination["total_count"] == len(seen)


@pytest.mark.parametrize("fast", [True, False])
def test_the_first_four_pages_read_the_same_rows(client, table, fast):
    table[0]["size"] = 200
    for offset in (0, 20, 40, 60):
        page(client, offset, fast=fast)
    assert set(table[1]) == {(0, LIMIT * 4)}


@pytest.mark.parametrize("fast", [True, False])
def test_a_page_past_the_first_read_is_still_answered(client, table, fast):
    table[0]["size"] = 200
    ids, _ = page(client, 100, fast=fast)
    assert len(ids) == LIMIT and (0, 120) in table[1]


@pytest.mark.parametrize("limit,offset,unified,brand,rows", [
    # The first page reads what it always did.
    (20, 0, True, False, 80), (20, 0, False, False, 40), (5, 0, True, False, 24), (100, 0, True, False, 300),
    (20, 0, True, True, 180), (100, 0, True, True, 300),
    # Later pages read the same rows until the page ends past them, and never more than the ceiling.
    (20, 60, True, False, 80), (20, 80, True, False, 100), (20, 40, False, False, 60), (20, 400, True, False, 300),
    (20, 100, True, True, 180),
])
def test_rows_read_for_a_page(limit, offset, unified, brand, rows):
    assert api._seed_pool_limit(limit=limit, offset=offset, unified=unified, brand=brand) == rows

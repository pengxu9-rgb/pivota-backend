"""The word-ranked seed read on real Postgres, through the statement production runs.

    DATABASE_URL=postgresql://localhost/pivota_dialect_check \\
        .venv/bin/python -m pytest tests/test_external_seed_word_rank_postgres.py

The case is an older listing with every query word, behind more newer listings with one of the words than the row
limit takes. Same scratch schema as
tests/test_external_seed_serving_currency_postgres.py, so `public` is never touched.
"""
from __future__ import annotations

import time

import pytest

from tests.test_external_seed_serving_currency_postgres import _IS_PG, scoped_db  # noqa: F401 - the fixture

pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL (see the module docstring)")

QUERY = "stainless steel water bottle"
INSERT = """INSERT INTO external_product_seeds (id, external_product_id, market, destination_url, canonical_url, domain,
        title, price_amount, price_currency, status, seed_data, created_at)
    VALUES (:id, :id, 'US', :url, :url, :domain, :title, 10, :currency, :status, CAST(:seed AS jsonb),
        now() - make_interval(days => CAST(:age AS integer)))"""


async def add(db, name, title, *, age, currency="USD", status="active", domain="shop.example", seed="{}"):
    await db.execute(INSERT, {"id": name, "url": f"https://{domain}/products/{name}", "domain": domain, "title": title,
                              "currency": currency, "status": status, "seed": seed, "age": age})


async def read(db, *, ranked, **kw):
    from services.external_seed_search import fetch_external_seed_rows

    out = await fetch_external_seed_rows(**{
        "database": db, "market": "US", "query": QUERY, "limit": 24, "only_unattached": False,
        "query_timeout_seconds": 10.0, "rank_query": QUERY if ranked else None, **kw})
    assert not out["query_timeout"] and not out["table_missing"]
    return [r["id"] for r in out["rows"]], out["total_count"]


async def crowd(db, n=60):
    for i in range(n):
        await add(db, f"n{i:03}", ["Water Lip Tint", "Steel Nail File", "Spray Bottle"][i % 3], age=1)


async def test_an_old_full_match_survives_the_cut(scoped_db):  # noqa: F811
    await crowd(scoped_db)
    await add(scoped_db, "bottle", "Water Bottle - Stainless Steel", age=300)
    today, total = await read(scoped_db, ranked=False)
    assert len(today) == 24 and "bottle" not in today
    ranked, ranked_total = await read(scoped_db, ranked=True)
    assert ranked[0] == "bottle" and len(ranked) == 24 and ranked_total == total


@pytest.mark.parametrize("deadline", [False, True])
async def test_the_guarded_read_ranks_too(scoped_db, deadline):  # noqa: F811
    await crowd(scoped_db)
    await add(scoped_db, "bottle", "Water Bottle - Stainless Steel", age=300)
    kw = {"deadline": time.perf_counter() + 20, "include_total_count": False} if deadline else {}
    assert (await read(scoped_db, ranked=True, **kw))[0][0] == "bottle"


async def test_the_best_match_is_still_held_to_every_serving_rule(scoped_db):  # noqa: F811
    await crowd(scoped_db, 6)
    title = "Stainless Steel Water Bottle"
    await add(scoped_db, "singapore", title, age=2, currency="SGD")
    await add(scoped_db, "unpriced", title, age=2, currency=None)
    await add(scoped_db, "retired", title, age=2, status="inactive")
    await add(scoped_db, "quarantined", title, age=2, domain="blocked.example")
    await scoped_db.execute("INSERT INTO catalog_source_quarantine (match_type, match_value, state, created_by)"
                            " VALUES ('domain', 'blocked.example', 'active', 'test')")
    rows, _ = await read(scoped_db, ranked=True)
    assert sorted(rows) == [f"n{i:03}" for i in range(6)]
    assert sorted(rows) == sorted((await read(scoped_db, ranked=False))[0])


async def test_a_listing_matched_only_by_its_ingredients_is_still_returned(scoped_db):  # noqa: F811
    seed = '{"derived": {"recall": {"ingredient_tokens": ["adenosine"]}}}'
    await add(scoped_db, "cream", "Firming Cream", age=200, seed=seed)
    await add(scoped_db, "named", "Adenosine Ampoule", age=300)
    rows, _ = await read(scoped_db, ranked=True, query="adenosine", rank_query="adenosine")
    assert rows == ["named", "cream"]


async def test_pages_do_not_overlap_when_ranks_tie(scoped_db):  # noqa: F811
    await crowd(scoped_db)
    first, _ = await read(scoped_db, ranked=True)
    second, _ = await read(scoped_db, ranked=True, offset=24)
    assert len(first) == len(second) == 24 and not set(first) & set(second)


@pytest.mark.parametrize("query", ["the for with", "口红", "100% \\ _ ' \" ; --", "é" * 300, " ".join(f"w{i}" for i in range(400))])
async def test_odd_queries_run(scoped_db, query):  # noqa: F811
    await crowd(scoped_db, 3)
    await read(scoped_db, ranked=True, query=query, rank_query=query)


@pytest.mark.parametrize("limit", [5, 24])
async def test_walking_the_pages_shows_every_listing_once_in_the_main_reads_order(scoped_db, monkeypatch, limit):  # noqa: F811
    """The loader answers some pages from the lean read and others from the main read. Together they are one list."""
    import routes.agent_api as agent_api

    await crowd(scoped_db, 40)
    for i in range(20):  # found only through seed_data: ranked last, and never on a lean page
        await add(scoped_db, f"deep{i:02}", f"Kitchen Item {i}", age=i % 3,
                  seed='{"derived": {"recall": {"retrieval_summary": "a stainless steel water bottle"}}}')
    for i in range(6):
        await add(scoped_db, f"full{i}", "Stainless Steel Water Bottle", age=200)
    want, total = await read(scoped_db, ranked=True, limit=500)
    assert total == len(want) == 66 and want[:6] == [f"full{i}" for i in reversed(range(6))]

    reads, real = [], agent_api.fetch_external_seed_rows

    async def fetch(**args):
        reads.append("lean" if args.get("fast_multiterm") else "main")
        return await real(**args)

    async def build(*, req, seed_row, **_):
        return {"id": seed_row["id"], "product_id": seed_row["id"], "merchant_id": "external_seed",
                "source": "external_seed", "title": seed_row["title"], "seed_data": {}}

    async def no_domains(*_, **__):
        return []

    monkeypatch.setenv("AGENT_EXTERNAL_SEED_WORD_RANK_ENABLED", "1")
    monkeypatch.setattr(agent_api, "database", scoped_db)
    monkeypatch.setattr(agent_api, "fetch_external_seed_rows", fetch)
    monkeypatch.setattr(agent_api, "get_allowed_domains_for_market", no_domains)
    monkeypatch.setattr(agent_api, "_build_external_seed_product", build)
    monkeypatch.setattr(agent_api, "_resolve_external_seed_stage_b_min_rows", lambda **_: 0)
    seen = []
    for offset in range(0, 66, limit):
        page = await agent_api._load_external_seed_products_for_search(
            req=None, query=QUERY, market="US", limit=limit, page_offset=offset, build_budget_ms=5000, build_concurrency=1)
        assert sorted(p["id"] for p in page) == sorted(want[offset:offset + limit])
        seen += [p["id"] for p in page]
    assert sorted(seen) == sorted(want) and len(set(seen)) == 66
    assert reads[0] == "lean" and "main" in reads and reads.count("lean") > reads.count("main")


@pytest.mark.parametrize("query,product,other", [
    ("foundation for dark skin warm undertone", "Silky Foundation", "Warm Dark Skin Spot Cream"),
    ("serum for fine lines", "Daily Serum", "Fine Lines Eye Mask"),
    ("sheet mask for dull skin", "Hydrating Sheet-Mask", "Dull Skin Eye Mask"),
    ("face oil for dry skin", "Facial Oil", "Oil-free Face Cream for Dry Skin"),
    ("retinol night cream", "Night Cream", "Retinol Night Eye Mask"),
    ("gentle cleanser for eczema prone skin", "Foaming Cleanser", "Gentle Eczema Prone Skin Lotion"),
    ("foundation", "Matte Foundation", "Foundation Brush"),
])
@pytest.mark.parametrize("fast", [True, False])
async def test_type_before_benefits(scoped_db, query, product, other, fast):
    from tests.test_external_seed_light_read_postgres import GATEWAY_057

    for statement in GATEWAY_057:
        await scoped_db.execute(statement)
    await add(scoped_db, "old", product, age=100)
    await add(scoped_db, "new", other, age=1)
    kw = dict(query=query, rank_query=query, light=True, fast_multiterm=fast, lean_where_min_tokens=1)
    first, count = await read(scoped_db, ranked=True, limit=1, **kw)
    second, _ = await read(scoped_db, ranked=True, limit=1, offset=1, **kw)
    assert first == ["old"] and second == ["new"]
    original, original_count = await read(scoped_db, ranked=False, query=query, light=True)
    assert original == ["new", "old"] and original_count == count


@pytest.mark.parametrize("query", ["sunscreen for dark skin no white cast", "daily SPF 50 cream"])
async def test_broad_inline_plan_preserves_order_count_and_pages(scoped_db, monkeypatch, query):
    from services import external_seed_search as seeds

    for i, title in enumerate(["Daily SPF 50 Cream", "Sunscreen - Dark Skin", "No White Cast Sunscreen",
                               "Daily SPF", "Unrelated", "White Cream", "Summer Sunscreen"]):
        await add(scoped_db, f"p{i}", title, age=i)
    await add(scoped_db, "excluded", query, age=1, currency="CAD")
    kw = dict(query=query, rank_query=query, fast_multiterm=True, lean_where_min_tokens=1)
    actual, count = await read(scoped_db, ranked=True, **kw)
    second, total = await read(scoped_db, ranked=True, offset=1, limit=2, **kw)
    assert len(actual) >= 3 and "excluded" not in actual and second == actual[1:3]
    assert total == count == len(actual)
    monkeypatch.setattr(seeds, "_broad_inline_read", lambda _: False)
    assert await read(scoped_db, ranked=True, **kw) == (actual, count)


async def test_card_and_database_type_boundaries_agree(scoped_db):
    import re
    from services.external_seed_search import _requested_product_pattern

    titles = ["Face Oil", "Facial-Oil", "face oil-free", "oilier", "Night cream", "Night cream brush",
              "Serum", "Serums", "Serum mask", "Foundation", "Foundation brush", "Eyeshadow", "Concealer"]
    for query in ("face oil for dry skin", "night cream", "serum", "foundation shade for olive skin",
                  "gold shimmer eyeshadow", "concealer medium warm"):
        pg = _requested_product_pattern(query)
        python = re.compile(_requested_product_pattern(query, postgres=False), re.IGNORECASE)
        rows = await scoped_db.fetch_all(
            "SELECT title ~* :pattern FROM unnest(CAST(:titles AS text[])) AS u(title)",
            {"pattern": pg, "titles": titles},
        )
        assert [r[0] for r in rows] == [bool(python.search(title)) for title in titles]


async def test_brand_title_first_checks_whole_brand_and_currency(scoped_db):  # noqa: F811
    from services.external_seed_search import fetch_external_seed_rows
    query = "Willow Beauty Cloud Blush"
    await add(scoped_db, "wrong", "Cloud Blush", age=2, seed='{"brand":"Willow Beauty Labs"}')
    await add(scoped_db, "currency", "Cloud Blush", age=2, currency="SGD", seed='{"brand":"Willow Beauty"}')
    await add(scoped_db, "wanted", "Cloud Blush", age=40, seed='{"brand":"Willow Beauty"}')
    out = await fetch_external_seed_rows(
        database=scoped_db, query=query, rank_query=query, market="US", limit=180, offset=0, only_unattached=False,
        scope="brand_strict", title_page_end=10, include_total_count=False, title_brand_terms=["willow beauty"],
        prefer_terms=["willow beauty"], include_seed_data_text_match=True, query_timeout_seconds=10.0)
    assert out["title_matched"] and not out["query_timeout"]
    assert [row["id"] for row in out["rows"]] == ["wanted"]

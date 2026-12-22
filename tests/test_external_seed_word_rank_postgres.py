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

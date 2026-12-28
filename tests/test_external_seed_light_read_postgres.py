"""The light seed read on real Postgres: the usual read's rows, in its order, by an index and without unpacking seed_data.

    DATABASE_URL=postgresql://localhost/pivota_dialect_check \\
        .venv/bin/python -m pytest tests/test_external_seed_light_read_postgres.py

Same scratch schema as tests/test_external_seed_serving_currency_postgres.py, plus `search_text` as the gateway's
migration 057 fills it (PIVOTA-Agent src/db/migrations/057_eps_search_text_column.sql).
"""
from __future__ import annotations

import json
import re

import pytest

from tests.test_external_seed_serving_currency_postgres import _IS_PG, scoped_db  # noqa: F401 - the fixture

pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL (see the module docstring)")

# 057 joins every alias list; one is enough here.
GATEWAY_057 = ("CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public",
    "ALTER TABLE external_product_seeds ADD COLUMN IF NOT EXISTS search_text text NOT NULL DEFAULT ''",
    """CREATE FUNCTION seed_search_text() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
  NEW.search_text := lower(concat_ws(E'\\n', NEW.title, NEW.domain, NEW.canonical_url, NEW.destination_url,
    NEW.seed_data->'derived'->'recall'->>'retrieval_title', NEW.seed_data->'derived'->'recall'->>'retrieval_summary',
    NEW.seed_data->'derived'->'recall'->>'retrieval_body', NEW.seed_data->>'brand', NEW.seed_data->>'category',
    NEW.seed_data#>>'{derived,recall,ingredient_tokens}', concat_ws(' ', NEW.seed_data#>>'{derived,recall,alias_tokens}',
    NEW.seed_data#>>'{search_aliases}'))); RETURN NEW; END $$""",
    "CREATE TRIGGER seed_search_text BEFORE INSERT OR UPDATE ON external_product_seeds FOR EACH ROW EXECUTE FUNCTION seed_search_text()",
    "CREATE INDEX seed_search_text_trgm ON external_product_seeds USING gin (search_text public.gin_trgm_ops) WHERE status = 'active'")
INSERT = """INSERT INTO external_product_seeds (id, external_product_id, market, destination_url, canonical_url, domain,
        title, price_amount, price_currency, status, seed_data, created_at)
    VALUES (:id, :id, 'US', :destination, :canonical, :domain, :title, 10, :currency, :status, CAST(:seed AS jsonb),
        now() - make_interval(days => CAST(:age AS integer)))"""

# Every place the word may stand. The usual read finds the first eight.
INLINE = {"title": "Trowel Set", "domain": "trowel.example", "canonical": "https://shop.example/trowel", "destination": "https://shop.example/TROWEL"}
RECALL = {"retrieval_title": "Hand TROWEL", "retrieval_summary": "A trowel\nfor pots", "ingredient_tokens": ["steel", "trowel"], "alias_tokens": ["garden_trowel"]}
WIDER = {"retrieval_body": "Comes with a trowel"}
ELSEWHERE = {"brand": "Trowel & Co", "category": "Trowels", "search_aliases": ["trowels"]}
NOWHERE = {"image_url": "https://img.example/trowel.jpg"}


async def add(db, name, *, age, seed=None, currency="USD", status="active", **inline):
    await db.execute(INSERT, {"id": name, "title": f"Item {name}", "domain": "shop.example", "canonical": f"https://shop.example/p/{name}",
                              "destination": f"https://shop.example/p/{name}", "seed": json.dumps(seed or {}), "age": age,
                              "currency": currency, "status": status, **inline})


@pytest.fixture
async def shelf(scoped_db):  # noqa: F811
    for statement in GATEWAY_057:
        await scoped_db.execute(statement)
    age = 0
    for name, value in INLINE.items():
        age += 1; await add(scoped_db, name, age=age, **{name: value})
    for name, value in {**RECALL, **WIDER}.items():
        age += 1; await add(scoped_db, name, age=age, seed={"derived": {"recall": {name: value}}})
    for name, value in {**ELSEWHERE, **NOWHERE}.items():
        age += 1; await add(scoped_db, name, age=age, seed={name: value})
    await add(scoped_db, "plain", age=1, title="Garden Hose")
    await add(scoped_db, "odd", age=2, title="50% Off Crème_Brûlée 口红 a\\b", seed={"derived": "not an object"})
    await add(scoped_db, "retired", age=1, title="Trowel", status="inactive")
    await add(scoped_db, "singapore", age=1, title="Trowel", currency="SGD")
    return scoped_db


async def read(db, query, *, light, **kw):
    from services.external_seed_search import fetch_external_seed_rows

    out = await fetch_external_seed_rows(**{"database": db, "market": "US", "query": query, "limit": 40,
                                            "only_unattached": False, "query_timeout_seconds": 10.0, "light": light, **kw})
    assert not out["query_timeout"] and not out["table_missing"]
    return [(r["id"], r["brand_term_hit"]) for r in out["rows"]], out["total_count"]


async def test_every_place_the_usual_read_looks_and_no_other(shelf):
    found, total = await read(shelf, "trowel", light=True)
    assert [name for name, _ in found] == [*INLINE, *RECALL] and total == 8


SHAPES = [{}, {"prefer_terms": ["trowel", "steel"]}, {"rank_query": "garden trowel"}, {"limit": 3, "offset": 2},
          {"scope": "brand_strict", "prefer_terms": ["garden"], "limit": 4}, {"required_terms": ["trowel"], "use_required_terms_filter": True}]


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("query", ["trowel", "garden trowel", "steel", "hand trowel for pots", "the with", "50% off", "crème_brûlée",
                                   "口红", "a\\b", "trowel garden trowels", "tro_el", "nothing here"])
async def test_the_usual_rows_in_the_usual_order(shelf, query, shape):
    assert await read(shelf, query, light=True, **shape) == await read(shelf, query, light=False, **shape)


async def test_the_widest_read_takes_brand_category_text_and_aliases_too(shelf):
    whole = {"include_seed_data_text_match": True, "prefer_terms": ["trowel"]}
    light, _ = await read(shelf, "trowel", light=True, **whole)
    usual, _ = await read(shelf, "trowel", light=False, **whole)
    assert [name for name, _ in light] == [*INLINE, *RECALL, *WIDER, *ELSEWHERE] and {hit for _, hit in light} == {1}
    # The one thing it gives up: a word that stands only in a field no search is meant to read.
    assert [r for r in usual if r not in light] == [("image_url", 1)]


@pytest.mark.parametrize("mode", ["force_generic_plan", "force_custom_plan"])
async def test_the_index_answers_under_both_kinds_of_plan(shelf, mode):
    """A busy connection keeps one plan for every search. With the status as a value, that plan reads the whole table."""
    from sqlalchemy import text
    from sqlalchemy.dialects.postgresql import pypostgresql

    from services import external_seed_search as seeds

    await shelf.execute("""INSERT INTO external_product_seeds (id, external_product_id, market, destination_url, canonical_url,
        domain, title, price_amount, price_currency, status, seed_data, created_at)
        SELECT 'x' || g, 'x' || g, 'US', 'https://a.example/' || g, 'https://a.example/' || g, 'a.example', md5(g::text), 10, 'USD',
        'active', '{}', now() FROM generate_series(1, 4000) g""")
    await shelf.execute("ANALYZE external_product_seeds")

    class Statement:
        async def fetch_all(self, sql, values):
            built = text(str(sql)).bindparams(**values).compile(dialect=pypostgresql.dialect(paramstyle="pyformat"))
            names = sorted(built.params)
            self.sql = built.string % {name: f"${i}" for i, name in enumerate(names, 1)}
            self.values = [built.params[name] for name in names]
            return []

    asked = Statement()
    await seeds.fetch_external_seed_rows(database=asked, market="US", query="garden trowel", limit=80, only_unattached=False,
                                         include_total_count=False, light=True)
    async with shelf.connection() as connection:
        raw = connection.raw_connection
        async with raw.transaction():
            await raw.execute(f"SET LOCAL plan_cache_mode = {mode}")
            statement = await raw.prepare(asked.sql)
            plan = json.dumps(await statement.explain(*asked.values))
    assert "seed_search_text_trgm" in plan and not re.search(r'"Seq Scan", [^{}]*"Relation Name": "external_product_seeds"', plan)


@pytest.mark.parametrize("query", ["x1 trowel", "x1", "garden trowel", "x1 camera", "trowel", "crème x1", "50% x1"])
@pytest.mark.parametrize("offset", [0, 2])
async def test_indexed_completion_equals_full_word_ranked_page(shelf, query, offset):
    from services.external_seed_search import fetch_external_seed_rows

    await add(shelf, "model", age=15, title="X1 Camera")
    for i, field in enumerate(RECALL):
        await add(shelf, f"metadata{i}", age=0, seed={"derived": {"recall": {field: "Camera X1"}}})
    await add(shelf, "body_only", age=0, seed={"derived": {"recall": {"retrieval_body": "X1"}}})
    await add(shelf, "wrong", age=0, currency="SGD", seed={"derived": {"recall": {"alias_tokens": "X1"}}})
    await add(shelf, "inactive", age=0, status="inactive", seed={"derived": {"recall": {"retrieval_summary": "X1"}}})
    args = dict(database=shelf, market="US", query=query, rank_query=query, limit=7, offset=offset,
                include_total_count=False, only_unattached=False, query_timeout_seconds=5.0)
    full = await fetch_external_seed_rows(**args)
    result = await fetch_external_seed_rows(**args, light=True)
    assert not full["query_timeout"] and not result["query_timeout"]
    assert [(r["id"], r["query_words_hit"]) for r in result["rows"]] == [
        (r["id"], r["query_words_hit"]) for r in full["rows"]]
    assert not {"inactive", "wrong", "body_only"} & {r["id"] for r in result["rows"]}

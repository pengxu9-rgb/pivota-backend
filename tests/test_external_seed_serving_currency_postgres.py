"""The seed serving-currency conjunct, executed on the production dialect.

    DATABASE_URL=postgresql://localhost/pivota_dialect_check \\
        .venv/bin/python -m pytest tests/test_external_seed_serving_currency_postgres.py

tests/test_external_seed_serving_currency.py proves the rule on SQLite. This file proves what
SQLite cannot: that Postgres plans `upper(trim(coalesce(price_currency, ''))) = :serving_currency`
with a BOUND currency against the real TEXT column (the #1588 class -- a bind Postgres cannot type
is invisible to SQLite), inside the `SET LOCAL statement_timeout` transaction prod takes, beside
the quarantine anti-join and the recall text clause.

ISOLATION. The dialect gate runs every file against ONE database, so this file never touches
`public`: it creates a per-process scratch schema, applies the REAL migrations there (the table
under test is 044 + 169 + 200, the anti-joins' tables are 134 and 058 + 135) through a connection whose
search_path is that schema ALONE, and drops it at teardown.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")

pytestmark = pytest.mark.skipif(
    not _IS_PG,
    reason="needs a Postgres DATABASE_URL — see the module docstring for the one-line setup",
)

_MIGRATIONS = Path(__file__).resolve().parent.parent / "db/migrations"
_TABLE_MIGRATIONS = (
    "044_external_product_seeds.sql",
    "169_external_product_seeds_seller_ref.sql",
    "200_external_seed_destination_liveness.sql",
    "134_catalog_source_quarantine.sql",
    # catalog_products + its suppressed_at: the suppressed-product anti-join's table.
    "058_catalog_core.sql",
    "135_catalog_product_sku_stale_suppression.sql",
)
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_SCHEMA = f"seed_serving_currency_test_{os.getpid()}"


def _assert_throwaway_database() -> None:
    dbname = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not any(m in dbname or m in DATABASE_URL for m in _SAFE_DB_MARKERS):
        pytest.skip(f"refusing to create scratch schemas in database {dbname!r} — throwaway only")


def _url() -> str:
    # The form prod's `database` carries (db.database._normalize_database_url): a plain
    # postgresql:// URL is what makes fetch_external_seed_rows take its SET LOCAL path.
    url = DATABASE_URL
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    return url


@pytest.fixture()
async def scoped_db():
    import databases

    from db.sql_migrations import split_statements

    _assert_throwaway_database()
    admin = databases.Database(_url())
    await admin.connect()
    await admin.execute(f"DROP SCHEMA IF EXISTS {_SCHEMA} CASCADE")
    await admin.execute(f"CREATE SCHEMA {_SCHEMA}")
    scoped = databases.Database(_url(), server_settings={"search_path": _SCHEMA})
    await scoped.connect()
    try:
        for name in _TABLE_MIGRATIONS:
            for statement in split_statements((_MIGRATIONS / name).read_text()):
                if statement.strip().rstrip(";").upper() in {"BEGIN", "COMMIT"}:
                    continue
                await scoped.execute(statement)
        yield scoped
    finally:
        await scoped.disconnect()
        await admin.execute(f"DROP SCHEMA IF EXISTS {_SCHEMA} CASCADE")
        await admin.disconnect()


# The prod shapes measured 2026-09-26 (see tests/test_external_seed_serving_currency.py).
CORPUS = [
    ("us_usd", "US", "USD"),
    ("us_usd_padded", "US", " usd "),
    ("us_sgd", "US", "SGD"),
    ("us_gbp", "US", "GBP"),
    ("us_aud", "US", "AUD"),
    ("us_jpy", "US", "JPY"),
    ("us_null", "US", None),
    ("us_blank", "US", ""),
    ("jp_jpy", "JP", "JPY"),
    ("kr_krw", "KR", "KRW"),
]


async def _load(db, *, quarantined_domain=None):
    for sid, market, currency in CORPUS:
        await db.execute(
            "INSERT INTO external_product_seeds (id, external_product_id, market, destination_url,"
            " domain, title, price_amount, price_currency, status)"
            " VALUES (:id, :id, :market, :url, :domain, 'hydrating serum', 10, :currency, 'active')",
            {
                "id": sid,
                "market": market,
                "url": f"https://{sid}.example/products/serum",
                "domain": f"{sid}.example",
                "currency": currency,
            },
        )
    if quarantined_domain:
        await db.execute(
            "INSERT INTO catalog_source_quarantine (match_type, match_value, state, created_by)"
            " VALUES ('domain', :d, 'active', 'test')",
            {"d": quarantined_domain},
        )


async def _fetch(db, **kw):
    from services.external_seed_search import fetch_external_seed_rows

    kw.setdefault("query", "serum")
    kw.setdefault("limit", 50)
    kw.setdefault("only_unattached", False)
    kw.setdefault("include_total_count", True)
    kw.setdefault("query_timeout_seconds", 5.0)
    return await fetch_external_seed_rows(database=db, **kw)


def _ids(result):
    return sorted(r["id"] for r in result["rows"])


@pytest.mark.asyncio
async def test_the_prod_path_is_the_one_under_test(scoped_db):
    from services.external_seed_search import _database_supports_statement_timeout

    assert _database_supports_statement_timeout(scoped_db), (
        "the scoped connection must take fetch_external_seed_rows' SET LOCAL path, as prod does"
    )


@pytest.mark.asyncio
async def test_title_pool_exhaustion_stops_retries_and_releases_the_waiter(scoped_db, monkeypatch):
    import contextvars
    from collections import OrderedDict
    from unittest.mock import Mock

    import databases
    from routes import agent_api as api

    await _load(scoped_db)
    cache, refresh = OrderedDict(), Mock()
    monkeypatch.setattr(api, "_EXTERNAL_SEED_SEARCH_CACHE", cache)
    monkeypatch.setattr(api, "AGENT_EXTERNAL_SEED_CACHE_ENABLED", True)
    monkeypatch.setattr(api, "AGENT_EXTERNAL_SEED_STAGE_A_QUERY_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setattr(api, "_schedule_external_seed_cache_refresh", refresh)
    monkeypatch.setenv("SEED_STAGE_A_LEAN_TIMEOUT_RESCUE", "1")
    async with databases.Database(_url(), min_size=1, max_size=1, server_settings={"search_path": _SCHEMA}) as db:
        monkeypatch.setattr(api, "database", db)
        async with db.connection():
            pid = await db.fetch_val("SELECT pg_backend_pid()")
            metrics = {}
            pending = api._load_external_seed_products_with_cache(
                req=None, query="hydrating serum", market="US", query_semantic_class="default",
                limit=24, build_budget_ms=None, build_concurrency=None, include_seed_data_text_match=False,
                normalized_seed_strategy="unified_relevance", normalized_catalog_surface="all", page_offset=0,
                enable_broad_fallback=True, title_page_end=5, metrics_out=metrics,
            )
            # Neither probe nor normal recall can borrow the slot held here.
            task = asyncio.create_task(pending, context=contextvars.Context())
            assert await asyncio.wait_for(task, timeout=1.5) == []
            assert metrics["query_timeout"] and metrics["pool_exhausted"]
            assert not metrics["stage_a_lean_rescue_attempted"] and not metrics["stage_b_attempted"]
            assert not metrics["broad_fallback_used"] and not cache
            refresh.assert_not_called()
        assert await asyncio.wait_for(db.fetch_val("SELECT pg_backend_pid()"), timeout=1.5) == pid
        hit = await _fetch(db, market="US", query="hydrating serum", title_page_end=5, include_total_count=False)
        assert hit["title_matched"] and _ids(hit) == ["us_usd", "us_usd_padded"]


@pytest.mark.asyncio
async def test_parallel_title_reads_never_share_a_request_transaction(scoped_db, monkeypatch):
    """Child tasks inherit the request context. The probe must not borrow its transaction."""
    await _load(scoped_db)
    fetch_all = scoped_db.fetch_all
    pids = set()
    both = asyncio.Event()

    async def overlap(query, values):
        if "title_term_0" in query:
            pids.add(await scoped_db.fetch_val("SELECT pg_backend_pid()"))
            if len(pids) == 2:
                both.set()
            await asyncio.wait_for(both.wait(), timeout=2)
        return await fetch_all(query, values)

    monkeypatch.setattr(scoped_db, "fetch_all", overlap)
    async with scoped_db.transaction():
        parent = await scoped_db.fetch_val("SELECT pg_backend_pid()")
        results = await asyncio.gather(*(
            _fetch(scoped_db, market="US", query="hydrating serum", title_page_end=5, include_total_count=False)
            for _ in range(2)
        ))
        assert len(pids) == 2 and parent not in pids
        assert all(r["title_matched"] and _ids(r) == ["us_usd", "us_usd_padded"] for r in results)
        assert await scoped_db.fetch_val("SELECT pg_backend_pid()") == parent


@pytest.mark.asyncio
async def test_postgres_title_timeout_rolls_back_before_ordinary_recall(scoped_db, monkeypatch):
    """A server-side timeout must leave the same connection fit for the normal query."""
    await _load(scoped_db)
    fetch_all = scoped_db.fetch_all
    caught = []

    async def slow_title(query, values):
        if "title_term_0" not in query:
            return await fetch_all(query, values)
        try:
            return await fetch_all("SELECT pg_sleep(2)")
        except Exception as exc:
            caught.append(getattr(exc, "sqlstate", None))
            raise

    async with scoped_db.connection():
        before = await scoped_db.fetch_val("SHOW statement_timeout")
        args = dict(market="US", query="hydrating serum", title_page_end=5, include_total_count=False)
        async with scoped_db.transaction():
            await scoped_db.execute("SET LOCAL statement_timeout = 4000")
            hit = await _fetch(scoped_db, **args)
            assert hit["title_matched"] and _ids(hit) == ["us_usd", "us_usd_padded"]
            # Even a successful probe leaves its caller's transaction alone.
            assert await scoped_db.fetch_val("SHOW statement_timeout") == "4s"
        monkeypatch.setattr(scoped_db, "fetch_all", slow_title)
        miss = await _fetch(scoped_db, **args)
        assert caught == ["57014"]  # query cancelled by PostgreSQL
        assert not miss.get("title_matched") and not miss["query_timeout"]
        assert _ids(miss) == _ids(hit)
        assert await scoped_db.fetch_val("SHOW statement_timeout") == before


@pytest.mark.asyncio
async def test_a_us_read_serves_usd_and_refuses_sgd_gbp_aud_jpy_and_no_currency(scoped_db):
    await _load(scoped_db)
    result = await _fetch(scoped_db, market="US")
    assert result["query_timeout"] is False and result["table_missing"] is False
    assert _ids(result) == ["us_usd", "us_usd_padded"]
    assert result["total_count"] == 2


@pytest.mark.asyncio
async def test_the_unpartitioned_multi_lane_read_is_usd_for_a_market_less_request(scoped_db):
    await _load(scoped_db)
    result = await _fetch(scoped_db, market=None, serving_market=None)
    assert _ids(result) == ["us_usd", "us_usd_padded"]


@pytest.mark.asyncio
async def test_a_jp_buyer_on_the_unpartitioned_lane_gets_jpy(scoped_db):
    await _load(scoped_db)
    result = await _fetch(scoped_db, market=None, serving_market="JP")
    assert _ids(result) == ["jp_jpy", "us_jpy"]


@pytest.mark.asyncio
async def test_the_lean_and_text_scan_shapes_plan_with_the_conjunct(scoped_db):
    """Stage A's lean WHERE and stage B's seed_data text scan are different statements."""
    await _load(scoped_db)
    lean = await _fetch(
        scoped_db, market=None, query="hydrating serum", lean_where_min_tokens=2, fast_multiterm=True
    )
    scan = await _fetch(scoped_db, market=None, include_seed_data_text_match=True)
    assert _ids(lean) == ["us_usd", "us_usd_padded"]
    assert _ids(scan) == ["us_usd", "us_usd_padded"]


@pytest.mark.asyncio
async def test_the_quarantine_anti_join_still_composes(scoped_db):
    await _load(scoped_db, quarantined_domain="us_usd.example")
    result = await _fetch(scoped_db, market=None)
    assert _ids(result) == ["us_usd_padded"]
    assert result["total_count"] == 1


@pytest.mark.asyncio
async def test_a_seed_on_a_suppressed_product_is_refused_on_the_prod_path(scoped_db):
    """SEED_SUPPRESSED_PRODUCT_ANTI_JOIN inside the SET LOCAL transaction, against the real
    VARCHAR(255) product_key and TIMESTAMPTZ suppressed_at. Page and count alike."""
    await _load(scoped_db)
    for key, suppressed in (("prod::withdrawn", True), ("prod::live", False)):
        await scoped_db.execute(
            "INSERT INTO catalog_products (product_key, merchant_id, platform, source_product_id,"
            " title, suppressed_at) VALUES (:k, 'm', 'shopify', :k, 't',"
            " CASE WHEN :s THEN CURRENT_TIMESTAMP ELSE NULL END)",
            {"k": key, "s": suppressed},
        )
    await scoped_db.execute(
        "UPDATE external_product_seeds SET attached_product_key = 'prod::withdrawn' WHERE id = 'us_usd'"
    )
    await scoped_db.execute(
        "UPDATE external_product_seeds SET attached_product_key = 'prod::live' WHERE id = 'us_usd_padded'"
    )
    for shape in ({}, {"query": "hydrating serum", "lean_where_min_tokens": 2, "fast_multiterm": True}):
        result = await _fetch(scoped_db, market=None, **shape)
        assert result["query_timeout"] is False and result["table_missing"] is False
        assert _ids(result) == ["us_usd_padded"]
        assert result["total_count"] == 1

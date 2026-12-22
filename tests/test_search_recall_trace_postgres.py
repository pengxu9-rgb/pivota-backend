"""scripts/ops/search_recall_trace.py on real Postgres: the session refuses writes, and the depth
check finds a listing past the rows a search reads.

    DATABASE_URL=postgresql://localhost/pivota_dialect_check python -m pytest tests/test_search_recall_trace_postgres.py
"""
from __future__ import annotations

import pytest

from scripts.ops import search_recall_trace as trace
from tests.test_external_seed_serving_currency_postgres import _url, pytestmark, scoped_db  # noqa: F401


async def test_every_session_refuses_writes(monkeypatch):
    import asyncpg
    import databases

    for name in ("create_pool", "connect"):
        monkeypatch.setattr(asyncpg, name, getattr(asyncpg, name))  # put back afterwards
    monkeypatch.setenv("PGOPTIONS", "")
    trace.read_only_sessions()
    database = databases.Database(_url())
    await database.connect()
    direct = await asyncpg.connect(_url())
    try:
        assert await database.fetch_val("SHOW default_transaction_read_only") == "on"
        with pytest.raises(asyncpg.exceptions.ReadOnlySQLTransactionError):
            await database.execute("CREATE TABLE recall_trace_must_not_exist (id INT)")
        for lift in ("RESET ALL", "DISCARD ALL"):
            await direct.execute(lift)
            with pytest.raises(asyncpg.exceptions.ReadOnlySQLTransactionError):
                await direct.execute("CREATE TABLE recall_trace_must_not_exist (id INT)")
    finally:
        await direct.close()
        await database.disconnect()


async def test_the_depth_check_finds_a_listing_past_the_rows_read(scoped_db):  # noqa: F811
    from services import external_seed_search as seeds

    await scoped_db.execute(
        "INSERT INTO external_product_seeds (id, external_product_id, market, destination_url, domain, title,"
        " price_amount, price_currency, status, created_at)"
        " SELECT 's' || i, 'ext_' || i, 'US', 'https://shop.example/p/' || i, 'shop.example', 'Steel Water Bottle ' || i,"
        " 20, 'USD', 'active', now() - i * interval '1 minute' FROM generate_series(1, 120) i")
    watch, columns = trace.Watch(), seeds.EXTERNAL_SEED_SERVING_SELECT_LIST
    asked = dict(database=scoped_db, market="US", query="steel water bottle", limit=20, only_unattached=False)
    for wanted, position in (("ext_90", 90), ("ext_999", 0)):
        watch.start({"ids": [wanted]})
        result = await seeds.fetch_external_seed_rows(**asked)
        assert len(result["rows"]) == 20 and not trace.position(result["rows"], watch.is_it)
        watch.reads.append(asked)
        probe = await watch.probe(seeds)
        assert (probe["position"], probe["checked"]) == (position, True)
        assert trace.classify([{"step": "listings", "position": 0}], returned=0, probe=probe) == ("outside_batch" if position else "no_match")
    assert seeds.EXTERNAL_SEED_SERVING_SELECT_LIST == columns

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

    monkeypatch.setattr(trace, "STATEMENT_MS", 1500)
    undo = trace.read_only_sessions()
    database = databases.Database(_url())
    await database.connect()
    direct = await asyncpg.connect(_url())
    slower = None
    try:
        # A statement cannot outlast the limit, whatever it waits for, and a tighter limit is kept.
        for run in (database.execute, direct.execute):
            with pytest.raises(asyncpg.exceptions.QueryCanceledError):
                await run("SELECT pg_sleep(30)")
        slower = await asyncpg.connect(_url(), server_settings={"statement_timeout": "300"})
        assert await slower.fetchval("SHOW statement_timeout") == "300ms"
        assert database._backend._pool.get_max_size() <= trace.POOL_MAX
        assert await database.fetch_val("SHOW default_transaction_read_only") == "on"
        with pytest.raises(asyncpg.exceptions.ReadOnlySQLTransactionError):
            await database.execute("CREATE TABLE recall_trace_must_not_exist (id INT)")
        for lift in ("RESET ALL", "DISCARD ALL"):
            await direct.execute(lift)
            with pytest.raises(asyncpg.exceptions.ReadOnlySQLTransactionError):
                await direct.execute("CREATE TABLE recall_trace_must_not_exist (id INT)")
    finally:
        undo()
        if slower:
            await slower.close()
        await direct.close()
        await database.disconnect()


async def test_a_role_that_can_write_is_recognised():
    import asyncpg

    db = await asyncpg.connect(_url())
    check = db.transaction()
    await check.start()
    try:
        assert await db.fetchval(trace.CAN_WRITE) is True, "the tests' own role can write"
        await db.execute("""
            CREATE ROLE recall_trace_test_reader NOINHERIT; CREATE ROLE recall_trace_test_writer;
            REVOKE CREATE ON SCHEMA public FROM PUBLIC;
            CREATE SCHEMA recall_role; CREATE TABLE recall_role.t (a INT, b INT); CREATE SEQUENCE recall_role.s;
            GRANT USAGE ON SCHEMA recall_role TO recall_trace_test_reader, recall_trace_test_writer; GRANT SELECT ON recall_role.t TO recall_trace_test_reader
        """)
        for grant, revoke in ((None, None),
                              ("GRANT INSERT ON recall_role.t TO recall_trace_test_reader", "REVOKE INSERT ON recall_role.t FROM recall_trace_test_reader"),
                              ("GRANT UPDATE (b) ON recall_role.t TO recall_trace_test_reader", "REVOKE UPDATE (b) ON recall_role.t FROM recall_trace_test_reader"),
                              ("GRANT USAGE ON SEQUENCE recall_role.s TO recall_trace_test_reader", "REVOKE USAGE ON SEQUENCE recall_role.s FROM recall_trace_test_reader"),
                              ("GRANT CREATE ON SCHEMA recall_role TO recall_trace_test_reader", "REVOKE CREATE ON SCHEMA recall_role FROM recall_trace_test_reader"),
                              # It could switch to a role that writes.
                              ("GRANT DELETE ON recall_role.t TO recall_trace_test_writer; GRANT recall_trace_test_writer TO recall_trace_test_reader", "REVOKE recall_trace_test_writer FROM recall_trace_test_reader")):
            if grant:
                await db.execute(grant)
            await db.execute("SET LOCAL ROLE recall_trace_test_reader")
            assert await db.fetchval(trace.CAN_WRITE) is bool(grant), grant
            await db.execute("RESET ROLE")
            if revoke:
                await db.execute(revoke)
    finally:
        await check.rollback()
        await db.close()


async def test_the_depth_check_says_why_a_listing_was_not_read(scoped_db, monkeypatch):  # noqa: F811
    from services import external_seed_search as seeds

    await scoped_db.execute(
        "INSERT INTO external_product_seeds (id, external_product_id, market, destination_url, domain, title,"
        " price_amount, price_currency, status, created_at)"
        " SELECT 's' || i, 'ext_' || i, 'US', 'https://shop.example/p/' || i, 'shop.example', 'Steel Water Bottle ' || i,"
        " 20, 'USD', 'active', now() - i * interval '1 minute' FROM generate_series(1, 120) i")
    names = ("EXTERNAL_SEED_SERVING_SELECT_LIST", "SEED_SERVING_CURRENCY_CLAUSE", "SEED_SUPPRESSED_PRODUCT_ANTI_JOIN", "build_seed_quarantine_anti_join",
             "seed_exclusion_clause")
    watch, before = trace.Watch(), [getattr(seeds, n) for n in names]
    await scoped_db.execute("UPDATE external_product_seeds SET price_currency = 'SGD' WHERE external_product_id = 'ext_91'")
    await scoped_db.execute("UPDATE external_product_seeds SET market = 'SG' WHERE external_product_id = 'ext_92'")
    asked = dict(database=scoped_db, market="US", query="steel water bottle", limit=20, only_unattached=False)

    async def look(wanted, source="listing"):
        watch.start({"ids": [wanted], "source": source})
        result = await seeds.fetch_external_seed_rows(**asked)
        assert len(result["rows"]) == 20 and not trace.position(result["rows"], watch.is_it)
        watch.reads.append(asked)
        probe = await watch.probe(seeds)
        return probe, trace.classify([{"step": "listings", "position": 0}], returned=0, probe=probe)

    probe, stage = await look("ext_90")
    assert (probe["position"], stage) == (90, "outside_batch")
    assert (await look("ext_999"))[1] == "no_match"
    # The words match, but the listing is not sold in this buyer's currency, or market.
    for wanted, rule in (("ext_91", "currency"), ("ext_92", "another serving rule")):
        probe, stage = await look(wanted)
        assert (probe["held_by"], stage) == (rule, "held_back")
    # A store's product is read without the search words, so a listing read cannot say it does not match.
    assert (await look("ext_999", "connected"))[1] == "not_recalled"
    monkeypatch.setattr(trace, "DEEP", 60)
    assert (await look("ext_90"))[1] == "too_deep"
    assert before == [getattr(seeds, n) for n in names], "every rule is put back"

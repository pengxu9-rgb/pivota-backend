"""scripts/ops/search_recall_trace.py on real Postgres: the session refuses writes, and the depth
check finds a listing past the rows a search reads.

    DATABASE_URL=postgresql://localhost/pivota_dialect_check python -m pytest tests/test_search_recall_trace_postgres.py
"""
from __future__ import annotations

import re

import pytest

from scripts.ops import search_recall_trace as trace
from tests.test_search_recall_trace import _route
from tests.test_external_seed_serving_currency_postgres import _url, pytestmark, scoped_db  # noqa: F401


async def test_every_session_refuses_writes(monkeypatch):
    import asyncpg
    import databases

    monkeypatch.setattr(trace, "STATEMENT_MS", 1500)
    undo = trace.read_only_sessions()
    database = databases.Database(_url())
    await database.connect()
    direct = await asyncpg.connect(_url())
    others = []
    try:
        # A statement cannot outlast the limit, whatever it waits for, and a tighter limit is kept.
        for run in (database.execute, direct.execute):
            with pytest.raises(asyncpg.exceptions.QueryCanceledError):
                await run("SELECT pg_sleep(30)")
        # The service sets a limit of its own, which can be longer, or none at all.
        for own, kept in (("300", "300ms"), ("60000", "1500ms"), ("0", "1500ms")):
            other = await asyncpg.connect(_url(), server_settings={"statement_timeout": own})
            others.append(other)
            assert await other.fetchval("SHOW statement_timeout") == kept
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
        for other in others:
            await other.close()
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
            GRANT USAGE ON SCHEMA recall_role TO recall_trace_test_reader, recall_trace_test_writer; GRANT SELECT ON recall_role.t TO recall_trace_test_reader;
            CREATE VIEW recall_role.v AS SELECT a FROM recall_role.t; CREATE TABLE recall_role.owned (a INT);
            CREATE FOREIGN DATA WRAPPER recall_trace_test_fdw; CREATE SERVER recall_trace_test_server FOREIGN DATA WRAPPER recall_trace_test_fdw;
            CREATE FOREIGN TABLE recall_role.f (a INT) SERVER recall_trace_test_server
        """)
        name = await db.fetchval("SELECT quote_ident(current_database())")
        for grant, revoke in ((None, None),
                              ("GRANT INSERT ON recall_role.t TO recall_trace_test_reader", "REVOKE INSERT ON recall_role.t FROM recall_trace_test_reader"),
                              ("GRANT UPDATE (b) ON recall_role.t TO recall_trace_test_reader", "REVOKE UPDATE (b) ON recall_role.t FROM recall_trace_test_reader"),
                              ("GRANT USAGE ON SEQUENCE recall_role.s TO recall_trace_test_reader", "REVOKE USAGE ON SEQUENCE recall_role.s FROM recall_trace_test_reader"),
                              ("GRANT CREATE ON SCHEMA recall_role TO recall_trace_test_reader", "REVOKE CREATE ON SCHEMA recall_role FROM recall_trace_test_reader"),
                              ("GRANT INSERT ON recall_role.v TO recall_trace_test_reader", "REVOKE INSERT ON recall_role.v FROM recall_trace_test_reader"),
                              ("GRANT INSERT ON recall_role.f TO recall_trace_test_reader", "REVOKE INSERT ON recall_role.f FROM recall_trace_test_reader"),
                              ("ALTER TABLE recall_role.owned OWNER TO recall_trace_test_reader; REVOKE ALL ON recall_role.owned FROM recall_trace_test_reader",
                               "ALTER TABLE recall_role.owned OWNER TO CURRENT_USER"),
                              (f"GRANT CREATE ON DATABASE {name} TO recall_trace_test_reader", f"REVOKE CREATE ON DATABASE {name} FROM recall_trace_test_reader"),
                              (f"GRANT TEMP ON DATABASE {name} TO recall_trace_test_reader", f"REVOKE TEMP ON DATABASE {name} FROM recall_trace_test_reader"),
                              ("GRANT pg_execute_server_program TO recall_trace_test_reader", "REVOKE pg_execute_server_program FROM recall_trace_test_reader"),
                              ("GRANT pg_write_server_files TO recall_trace_test_reader", "REVOKE pg_write_server_files FROM recall_trace_test_reader"),
                              ("ALTER ROLE recall_trace_test_reader CREATEROLE", "ALTER ROLE recall_trace_test_reader NOCREATEROLE"),
                              # It could switch to a role that writes.
                              ("GRANT DELETE ON recall_role.t TO recall_trace_test_writer; GRANT recall_trace_test_writer TO recall_trace_test_reader", "REVOKE recall_trace_test_writer FROM recall_trace_test_reader")):
            if grant:
                await db.execute(grant)
            await db.execute("SET LOCAL ROLE recall_trace_test_reader")
            assert await db.fetchval(trace.CAN_WRITE) is bool(grant), grant
            await db.execute("RESET ROLE")
            if revoke:
                await db.execute(revoke)
        # On a replica no table can change, so only what reaches past the tables counts. Its server says it is one.
        await db.execute("""
            CREATE SCHEMA recall_replica; GRANT USAGE ON SCHEMA recall_replica TO recall_trace_test_reader; CREATE ROLE recall_trace_test_super SUPERUSER;
            CREATE FUNCTION recall_replica.pg_is_in_recovery() RETURNS boolean LANGUAGE sql AS 'SELECT true';
            GRANT INSERT ON recall_role.t TO recall_trace_test_reader
        """)
        for here, grant, writes in (("pg_catalog, public", None, True), ("recall_replica, pg_catalog, public", None, False),
                                    ("recall_replica, pg_catalog, public", "pg_execute_server_program", True), ("recall_replica, pg_catalog, public", "recall_trace_test_super", True)):
            if grant:
                await db.execute(f"GRANT {grant} TO recall_trace_test_reader")
            await db.execute(f"SET LOCAL search_path = {here}")
            await db.execute("SET LOCAL ROLE recall_trace_test_reader")
            assert await db.fetchval(trace.CAN_WRITE) is writes, (here, grant)
            await db.execute("RESET ROLE")
            if grant:
                await db.execute(f"REVOKE {grant} FROM recall_trace_test_reader")
        await db.execute("SET LOCAL search_path = pg_catalog, public; REVOKE INSERT ON recall_role.t FROM recall_trace_test_reader")
        # Everyone may use TEMP by default. That alone does not make a role a writer.
        await db.execute(f"GRANT TEMP ON DATABASE {name} TO PUBLIC")
        await db.execute("SET LOCAL ROLE recall_trace_test_reader")
        assert await db.fetchval(trace.CAN_WRITE) is False
        await db.execute("RESET ROLE")
        # A table it may not read is named; one that does not exist here is not.
        await db.execute("SET LOCAL ROLE recall_trace_test_reader")
        assert await db.fetchval(trace.UNREADABLE.replace(":tables", "$1"), ["recall_role.t", "recall_role.owned", "recall_role.none", "recall_role.v"]) == "recall_role.owned, recall_role.v"
        assert await db.fetchval(trace.UNREADABLE.replace(":tables", "$1"), ["recall_role.t", "recall_role.none"]) is None
    finally:
        await check.rollback()
        await db.close()


async def test_a_read_the_database_refused_is_noted_whoever_hides_it():
    import asyncio
    import contextvars
    from types import SimpleNamespace

    import asyncpg
    import databases

    admin = await asyncpg.connect(_url())
    database = databases.Database(_url(), min_size=1, max_size=1, server_settings={"default_transaction_read_only": "on", "statement_timeout": "400"})
    await database.connect()

    async def store(*_args, **_kwargs):
        try:  # as the search does: an error becomes an empty answer
            return await database.fetch_all("SELECT a FROM recall_trace_test_none"), "cache", None
        except Exception:  # noqa: BLE001
            return [], "cache", None

    async def none(*_args, **_kwargs):
        return []

    api, v2, _ = _route(get_products_hybrid=store)
    watch = trace.Watch()
    watch.install(v2, api, SimpleNamespace(_title_page=none, contextvars=contextvars))
    try:
        # Each statement is noted with the step it ran in, and only while that step runs.
        watch.start({"ids": ["p"]})
        await api.get_products_hybrid("m", 1, "a")
        with pytest.raises(asyncpg.exceptions.UndefinedTableError):
            await database.fetch_all("SELECT a FROM recall_trace_test_none")
        assert [(s["step"], s.get("during"), s.get("failed")) for s in watch.steps] == [
            ("database", "connected", "UndefinedTableError on recall_trace_test_none"), ("connected", None, None),
            ("database", None, "UndefinedTableError on recall_trace_test_none")]
        assert trace.classify(watch.steps, returned=0) == "error"
        # A plain statement, and a connection that never came: the pool here holds one.
        async with database.connection() as held:
            watch.start({"ids": ["p"]})
            with pytest.raises(asyncpg.exceptions.DivisionByZeroError):
                await held.raw_connection.execute("SELECT 1 / 0")
            assert watch.steps == [{"step": "database", "during": None, "failed": "DivisionByZeroError"}]
            watch.start({"ids": ["p"]})
            waiting = asyncio.create_task(database.fetch_all("SELECT 1"), context=contextvars.Context())  # else it shares the held one
            await asyncio.wait([waiting], timeout=0.2)
            waiting.cancel()
            await asyncio.wait([waiting])
            assert watch.steps == [{"step": "database", "during": None, "incomplete": True}]
        await admin.execute("DROP TABLE IF EXISTS recall_trace_test_hidden; CREATE TABLE recall_trace_test_hidden (a INT)")
        denied = admin.transaction()
        # The driver and the server quote the values they refuse, which can be words of the query.
        for statement, value, kind in (("SELECT :q", "steel table zebrawood \ud83d", "DataError"), ("SELECT CAST(:q AS text)::int", "column zebrawood", "InvalidTextRepresentationError")):
            watch.start({"ids": ["p"]})
            with pytest.raises(Exception, match="zebrawood"):
                await database.fetch_all(statement, {"q": value})
            assert watch.steps == [{"step": "database", "during": None, "failed": kind}]
        for during, statement, noted in (
            ("connected", "SELECT a FROM recall_trace_test_hidden", None),
            ("connected", "SELECT a FROM recall_trace_test_none", {"failed": "UndefinedTableError on recall_trace_test_none"}),
            ("built", "SELECT 1 / 0, 'secret words'", {"failed": "DivisionByZeroError"}),
            ("loaded", "SELECT pg_sleep(30)", {"incomplete": True}),
            # The search records what it served. That write is refused, and it loses no product.
            (None, "INSERT INTO recall_trace_test_hidden VALUES (1)", None),
            (None, "  WITH x AS (SELECT 1) INSERT INTO recall_trace_test_hidden SELECT 1", None),
            (None, "UPDATE recall_trace_test_hidden SET a = 1", None),
        ):
            for call in (database.fetch_all, database.fetch_one, database.fetch_val, database.execute):
                watch.start({"ids": ["p"]})
                token = trace.DURING.set(during)
                try:
                    await call(statement)
                except Exception:  # noqa: BLE001 - as the search does
                    pass
                finally:
                    trace.DURING.reset(token)
                assert watch.steps == ([{"step": "database", "during": during, **noted}] if noted else []), (statement, call.__name__)
        # A table another session holds.
        await denied.start()
        await admin.execute("LOCK TABLE recall_trace_test_hidden IN ACCESS EXCLUSIVE MODE")
        watch.start({"ids": ["p"]})
        with pytest.raises(asyncpg.exceptions.QueryCanceledError):
            await database.fetch_all("SELECT a FROM recall_trace_test_hidden")
        await denied.rollback()
        assert watch.steps == [{"step": "database", "during": None, "incomplete": True}]
        # Given up on by the search itself. While cards are built that is normal: enough of them were ready.
        for during, noted in (("connected", True), ("built", False)):
            watch.start({"ids": ["p"]})
            token = trace.DURING.set(during)
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(database.fetch_all("SELECT pg_sleep(30)"), timeout=0.1)
            trace.DURING.reset(token)
            assert bool(watch.steps) is noted
    finally:
        watch.restore()
        await admin.execute("DROP TABLE IF EXISTS recall_trace_test_hidden")
        await admin.close()
        await database.disconnect()
    assert "watched" not in asyncpg.connection.Connection._do_execute.__qualname__


async def test_the_depth_check_says_why_a_listing_was_not_read(scoped_db, monkeypatch):  # noqa: F811
    from services import external_seed_search as seeds

    await scoped_db.execute(
        "INSERT INTO external_product_seeds (id, external_product_id, market, destination_url, domain, title,"
        " price_amount, price_currency, status, created_at)"
        " SELECT 's' || i, 'ext_' || i, 'US', 'https://shop.example/p/' || i, 'shop.example', 'Steel Water Bottle ' || i,"
        " 20, 'USD', 'active', now() - i * interval '1 minute' FROM generate_series(1, 120) i")
    await scoped_db.execute("ALTER TABLE external_product_seeds ADD COLUMN IF NOT EXISTS excluded_by_admission_id TEXT")
    monkeypatch.setenv("SELLER_EXCLUSION", "1")
    names = ("EXTERNAL_SEED_SERVING_SELECT_LIST", "SEED_SERVING_CURRENCY_CLAUSE", "SEED_SUPPRESSED_PRODUCT_ANTI_JOIN", "build_seed_quarantine_anti_join",
             "seed_exclusion_clause")
    watch, before = trace.Watch(), [getattr(seeds, n) for n in names]
    await scoped_db.execute("UPDATE external_product_seeds SET price_currency = 'SGD' WHERE external_product_id = 'ext_91'")
    await scoped_db.execute("UPDATE external_product_seeds SET market = 'SG' WHERE external_product_id = 'ext_92'")
    listing = dict(database=scoped_db, market="US", query="steel water bottle", limit=20, only_unattached=False)

    sent, real = [], scoped_db.fetch_all

    found = []

    async def keep(statement, *args, **kwargs):
        sent.append(str(statement))
        rows = await real(statement, *args, **kwargs)
        if "ILIKE ANY" in str(statement):
            found.append(len(rows))
        return rows

    monkeypatch.setattr(scoped_db, "fetch_all", keep)

    async def look(wanted, source="listing", **changed):
        product = {"urls": [wanted]} if "://" in wanted else {"ids": [wanted]}
        watch.start({**product, "source": source})
        asked = {**listing, **changed}
        result = await seeds.fetch_external_seed_rows(**asked)
        assert (changed or len(result["rows"]) == 20) and not trace.position(result["rows"], watch.is_it)
        watch.reads.append(asked)
        probe = await watch.probe(seeds)
        return probe, trace.classify([{"step": "listings", "position": 0}], returned=0, probe=probe)

    probe, stage = await look("ext_90")
    assert (probe["position"], stage) == (90, "outside_batch")
    assert (await look("ext_999"))[1] == "not_in_table"
    # A page is its own row only: not the pages below it, and not those its signs would match as a pattern.
    found.clear()
    for page, rows in (("https://shop.example/p", 120), ("https://shop.example/p/9_", 0), ("https://shop.example/p/%", 0)):
        assert (await look(page))[1] == "not_in_table"
        assert found.pop() == rows
    assert (await look("ext_91", query="zebra crossing"))[1] == "no_match"
    # The words match, and each rule that keeps the listing out is named, alone or together.
    for number, change in ((93, "status = 'inactive'"), (94, "attached_product_key = 'gone'"), (95, "domain = 'held.example', destination_url = 'https://held.example/p/95'"),
                           (96, "excluded_by_admission_id = 'x'"), (97, "status = 'inactive', price_currency = NULL"), (98, "id = 'it''s :limit 100%_ \\', status = 'inactive'")):
        await scoped_db.execute(f"UPDATE external_product_seeds SET {change.replace(':', chr(92) + ':')} WHERE external_product_id = 'ext_{number}'")
    await scoped_db.execute("INSERT INTO catalog_products (product_key, merchant_id, platform, source_product_id, title, suppressed_at) VALUES ('gone', 'm', 'x', 'p', 't', now())")
    await scoped_db.execute("INSERT INTO catalog_source_quarantine (match_type, match_value, reason, state, created_by) VALUES ('domain', 'held.example', 'test', 'active', 'test')")
    for wanted, rules, changed in (
        ("ext_91", ["currency"], {}), ("ext_92", ["market"], {}), ("ext_93", ["status"], {}), ("ext_94", ["suppressed"], {}), ("ext_95", ["quarantined"], {}),
        ("ext_96", ["excluded seller"], {}), ("ext_97", ["status", "currency"], {}), ("ext_98", ["status"], {}),
        ("ext_94", ["attached", "suppressed"], {"only_unattached": True}), ("ext_90", ["market", "currency"], {"market": "DE"}),
        ("ext_90", ["currency"], {"market": None, "serving_market": "DE"}), ("https://www.held.example/p/95/?ref=1", ["quarantined"], {}), ("gone", ["suppressed"], {}),
    ):
        probe, stage = await look(wanted, **changed)
        assert (probe.get("held_by"), stage) == (rules, "held_back"), wanted
    await scoped_db.execute("UPDATE external_product_seeds SET destination_url = 'https://shop.example/p/a' || chr(92) || 'b', status = 'inactive' WHERE external_product_id = 'ext_99'")
    probe, stage = await look("https://shop.example/p/a\\b")
    assert (probe.get("held_by"), stage, found.pop()) == (["status"], "held_back", 1)
    # Two rows of one product, each held by status and by a rule of its own: lifting the shared one is not enough.
    await scoped_db.execute("UPDATE external_product_seeds SET attached_product_key = 'both', status = 'inactive' WHERE external_product_id IN ('ext_100', 'ext_101')")
    await scoped_db.execute("UPDATE external_product_seeds SET market = 'SG' WHERE external_product_id = 'ext_100'")
    await scoped_db.execute("UPDATE external_product_seeds SET domain = 'held.example' WHERE external_product_id = 'ext_101'")
    for wanted, rules in (("both", ["status", "different rules on different rows"]), ("ext_100", ["status", "market"]), ("ext_101", ["status", "quarantined"])):
        assert (await look(wanted))[0]["held_by"] == rules
    # A listing with no catalog row is a listing too: the sampler calls it "unattached".
    for wanted, changed, reason, rules in (("ext_93", {}, "held_back", ["status"]), ("ext_95", {}, "held_back", ["quarantined"]), ("ext_90", {"market": "DE"}, "held_back", ["market", "currency"]),
                                           ("ext_89", {"query": "zebra crossing"}, "no_match", None), ("ext_999", {}, "not_in_table", None), ("ext_90", {}, "outside_batch", None)):
        assert await look(wanted, **changed) == await look(wanted, "unattached", **changed)
        probe, stage = await look(wanted, "unattached", **changed)
        assert (stage, probe.get("held_by")) == (reason, rules), wanted
    # A store's product is read without the search words, so its listing cannot say why it was missed.
    for wanted in ("ext_999", "ext_93", "ext_94", "both"):
        probe, stage = await look(wanted, "connected")
        assert (stage, probe["checked"], "held_by" in probe) == ("not_recalled", False, False)
    assert (await look("ext_90", "connected"))[1] == "outside_batch"
    monkeypatch.setattr(trace, "DEEP", 60)
    assert (await look("ext_90"))[1] == "too_deep"
    assert (await look("ext_90", "connected"))[1] == "not_recalled"
    assert before == [getattr(seeds, n) for n in names], "every rule is put back"
    read = {name.lower() for name in re.findall(r"\b(?:FROM|JOIN)\s+([a-z_]+)", "\n".join(sent), re.I)}
    assert {"external_product_seeds", "catalog_products", "catalog_source_quarantine"} <= read <= set(trace.SEARCH_TABLES)


async def test_a_rule_this_check_cannot_find_is_not_an_answer(scoped_db, monkeypatch):  # noqa: F811
    from services import external_seed_search as seeds

    await scoped_db.execute("INSERT INTO external_product_seeds (id, external_product_id, market, destination_url, domain, title, price_amount, price_currency, status)"
                            " VALUES ('s1', 'ext_1', 'US', 'https://shop.example/p/1', 'shop.example', 'Steel Water Bottle', 20, 'USD', 'inactive')")
    watch = trace.Watch()
    watch.start({"ids": ["ext_1"], "source": "listing"})
    watch.reads.append(dict(database=scoped_db, market="US", query="steel water bottle", limit=20, only_unattached=False))
    real = trace._lifts
    monkeypatch.setattr(trace, "_lifts", lambda *args: [("status = :state", "TRUE")] if args[2] else real(*args))
    with pytest.raises(RuntimeError, match="no longer has a rule"):
        await watch.probe(seeds)


async def test_a_title_read_that_ran_out_of_time_does_not_hide_the_listings(scoped_db, monkeypatch):  # noqa: F811
    from routes import agent_api, agent_v2
    from services import external_seed_search as seeds

    await scoped_db.execute("INSERT INTO external_product_seeds (id, external_product_id, market, destination_url, domain, title, price_amount, price_currency, status)"
                            " SELECT 's' || i, 'ext_' || i, 'US', 'https://shop.example/p/' || i, 'shop.example', 'Steel Water Bottle ' || i, 20, 'USD', 'active' FROM generate_series(1, 30) i")
    real, watch = seeds._title_page, trace.Watch()
    monkeypatch.setattr(seeds, "_title_page", lambda **asked: real(**{**asked, "gates": asked["gates"] + " AND pg_sleep(2)::text IS NOT NULL"}))
    watch.install(agent_v2, agent_api, seeds)
    try:
        watch.start({"ids": ["ext_7"], "source": "listing"})
        result = await agent_api.fetch_external_seed_rows(database=scoped_db, market="US", query="steel water bottle", limit=30, only_unattached=False,
                                                          title_page_end=20, include_total_count=False, query_timeout_seconds=5.0)
        # The title read has a connection, and so a context, of its own. Its statement is still known as one.
        assert len(result["rows"]) == 30 and [(s["step"], s.get("during"), bool(s.get("incomplete"))) for s in watch.steps] == [
            ("database", "title", True), ("title", None, True), ("listings", None, True)]
        for step in ("built", "loaded"):
            watch.note(step, result["rows"])
        assert trace.classify(watch.steps, returned=0) == "ranking"
    finally:
        watch.restore()
    import contextvars

    assert seeds.contextvars is contextvars

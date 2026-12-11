"""SHOP_PAY_RAIL_SCHEMA_ENABLED on real Postgres (ADR-036): a deploy never applies migration 316 by itself.

With the flag off, the real boot (db/schema_guard.ensure_required_schema_light) issues no DDL on agent_purchases or on
the Shop Pay tables: 316 is applied by its kit under its own go. With it on, the same boot builds what 316 builds (the
positive control: the boot really reaches both heals), and a boot after that issues no DDL on them either. Every DDL
command is seen by an event trigger, on every connection, whatever the module that runs it.

    DATABASE_URL=postgresql://postgres@localhost:5432/spflag_test_dialect_check \\
        python -m pytest tests/test_shop_pay_rail_schema_flag_postgres.py
"""
from __future__ import annotations

import os
import uuid

import pytest

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")

_SAFE_DB_MARKERS = ("_test", "dialect_check")
_DROP = "DROP TABLE IF EXISTS public.shop_pay_purchases, public.shop_pay_rail_worker_heartbeat, public.agent_purchases"
_ENV = "SHOP_PAY_RAIL_SCHEMA_ENABLED"


_TABLES_316 = frozenset({"public.agent_purchases", "public.shop_pay_purchases", "public.shop_pay_rail_worker_heartbeat"})
_GUARD_FUNCTION = "public.shop_pay_purchases_guard()"


def _ours(rel: str, ident: str) -> bool:
    """A DDL command's object is one of 316's: one of its three tables, or an index, constraint or trigger ON one of
    them (read by the table it is on, never by its name), or the guard function."""
    return rel in _TABLES_316 or ident == _GUARD_FUNCTION


#: The table a DDL command's object is on: the table itself, an index's table, a constraint's or a trigger's.
_REL_OF = """
    (SELECT n.nspname || '.' || c.relname FROM pg_catalog.pg_class c
       JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
      WHERE c.oid = CASE r.classid
          WHEN 'pg_catalog.pg_class'::regclass THEN coalesce(
              (SELECT i.indrelid FROM pg_catalog.pg_index i WHERE i.indexrelid = r.objid), r.objid)
          WHEN 'pg_catalog.pg_constraint'::regclass THEN
              (SELECT k.conrelid FROM pg_catalog.pg_constraint k WHERE k.oid = r.objid)
          WHEN 'pg_catalog.pg_trigger'::regclass THEN
              (SELECT t.tgrelid FROM pg_catalog.pg_trigger t WHERE t.oid = r.objid)
      END)"""


@pytest.fixture
async def db(monkeypatch):
    from db.database import database

    from tests.test_shop_pay_rail_ledger_postgres import _parent_268

    dbname = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not any(m in dbname for m in _SAFE_DB_MARKERS):
        pytest.skip(f"refusing to drop tables and add an event trigger in {dbname!r}; throwaway only")
    tag = uuid.uuid4().hex[:10]
    seen, fn, trigger = f"public.ddl_seen_{tag}", f"public.ddl_record_{tag}", f"ddl_record_{tag}"
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    try:
        await database.execute(_DROP)
        # The parent as production has it: 268's lists, 264's indexes.
        await _parent_268(database)
        await database.execute(f"CREATE TABLE {seen} (tag text, ident text, rel text)")
        await database.execute(
            f"CREATE FUNCTION {fn}() RETURNS event_trigger LANGUAGE plpgsql AS $f$ DECLARE r record; BEGIN "
            f"FOR r IN SELECT * FROM pg_event_trigger_ddl_commands() LOOP "
            f"INSERT INTO {seen} VALUES (r.command_tag, coalesce(r.object_identity, ''), coalesce({_REL_OF}, '')); "
            f"END LOOP; END $f$")
        await database.execute(f"CREATE EVENT TRIGGER {trigger} ON ddl_command_end EXECUTE FUNCTION {fn}()")

        async def ours():
            rows = await database.fetch_all(f"SELECT tag, ident, rel FROM {seen}")
            await database.execute(f"DELETE FROM {seen}")
            return sorted((r["tag"], r["ident"]) for r in rows if _ours(r["rel"], r["ident"]))

        yield database, ours
    finally:
        try:
            await database.execute(f"DROP EVENT TRIGGER IF EXISTS {trigger}")
            await database.execute(f"DROP FUNCTION IF EXISTS {fn}()")
            await database.execute(f"DROP TABLE IF EXISTS {seen}")
            await database.execute(_DROP)
        finally:
            if not was_connected and database.is_connected:
                await database.disconnect()


async def _defs(database):
    rows = await database.fetch_all(
        "SELECT conname, pg_get_constraintdef(oid) AS d, convalidated FROM pg_constraint "
        "WHERE conrelid = to_regclass('public.agent_purchases') AND contype = 'c' ORDER BY conname")
    return [tuple(r.values()) for r in rows]


async def _shop_pay_tables(database):
    return await database.fetch_val(
        "SELECT count(*) FROM pg_class WHERE relname IN ('shop_pay_purchases', 'shop_pay_rail_worker_heartbeat') "
        "AND relnamespace = 'public'::regnamespace")


async def test_a_boot_with_the_flag_off_issues_no_ddl_on_316s_tables_and_with_it_on_builds_them(db, monkeypatch):
    import db.agent_purchase_ledger as purchases
    from db.schema_guard import ensure_required_schema_light

    database, ours = db
    # The recorder reads an object by the table it is on, not by its name (F8 of the 12-11 review): an index named
    # for nothing of 316's, on the parent, is seen; one on another table is not.
    await database.execute("CREATE INDEX zz_probe_unnamed ON public.agent_purchases (id)")
    await database.execute("CREATE TABLE public.zz_probe_other_shop_pay_ (id int)")
    await database.execute("CREATE INDEX zz_probe_other_idx ON public.zz_probe_other_shop_pay_ (id)")
    assert await ours() == [("CREATE INDEX", "public.zz_probe_unnamed")]
    await database.execute("DROP TABLE public.zz_probe_other_shop_pay_")
    await database.execute("DROP INDEX public.zz_probe_unnamed")
    before = await _defs(database)
    assert any("'a2a'" in d and "shop_pay" not in d for _, d, _ in before), before

    monkeypatch.delenv(_ENV, raising=False)
    await ensure_required_schema_light()
    assert await ours() == []
    assert await _defs(database) == before
    assert await _shop_pay_tables(database) == 0

    monkeypatch.setenv(_ENV, "false")
    await ensure_required_schema_light()
    assert await ours() == []

    # The positive control: the same boot, the flag on, does reach both heals.
    monkeypatch.setenv(_ENV, "true")
    await ensure_required_schema_light()
    built = await ours()
    assert ("ALTER TABLE", "public.agent_purchases") in built, built
    assert ("CREATE TABLE", "public.shop_pay_purchases") in built, built
    assert ("CREATE TABLE", "public.shop_pay_rail_worker_heartbeat") in built, built
    assert ("CREATE INDEX", "public.uq_shop_pay_purchases_store_checkout") in built, built
    assert ("CREATE FUNCTION", _GUARD_FUNCTION) in built, built
    assert [t for t, i in built if t == "CREATE TRIGGER"] == ["CREATE TRIGGER"], built
    after = {name: (d, valid) for name, d, valid in await _defs(database)}
    assert after["ck_agent_purchases_rail"] == (purchases._RAIL_CHECK_PG_DEF, True)
    assert after["ck_agent_purchases_executor"] == (purchases._EXECUTOR_CHECK_PG_DEF, True)
    assert await _shop_pay_tables(database) == 2

    # 316 is built: the next boot, flag on, issues no DDL on it; nor does one with the flag off again.
    await ensure_required_schema_light()
    assert await ours() == []
    monkeypatch.delenv(_ENV)
    await ensure_required_schema_light()
    assert await ours() == []


async def test_production_never_applies_316_at_boot_even_with_the_flag_on(db, monkeypatch, caplog):
    """The flag turned on before 316's kit has run: production's real boot issues no DDL on 316's tables or the
    parent (a deploy or a flag flip never takes a table lock for a hand-applied migration) and logs an ERROR for the
    parent's CHECKs and for the rail's tables. Off production the same boot builds them (the positive control), and
    production's boot after that is quiet."""
    import logging

    from db.schema_guard import ensure_required_schema_light

    database, ours = db
    before = await _defs(database)
    monkeypatch.setenv("PIVOTA_ENV", "production")
    monkeypatch.setenv(_ENV, "true")
    with caplog.at_level(logging.ERROR):
        await ensure_required_schema_light()
    assert await ours() == []
    assert await _defs(database) == before
    assert await _shop_pay_tables(database) == 0
    errors = sorted(r.name for r in caplog.records if r.levelno == logging.ERROR and "316" in r.getMessage())
    assert errors == ["db.agent_purchase_ledger", "db.shop_pay_rail_ledger"], [r.getMessage() for r in caplog.records]

    monkeypatch.setenv("PIVOTA_ENV", "staging")
    await ensure_required_schema_light()
    built = await ours()
    assert ("ALTER TABLE", "public.agent_purchases") in built and ("CREATE TABLE", "public.shop_pay_purchases") in built

    monkeypatch.setenv("PIVOTA_ENV", "production")
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        await ensure_required_schema_light()
    assert await ours() == []
    assert not [r for r in caplog.records if r.levelno == logging.ERROR and "316" in r.getMessage()]

    # Each part of 316 is read, not only the first: the guard trigger dropped, then the parent's executor CHECK put
    # back to 268's (its rail CHECK still 316's). Each is an ERROR from its own module, and still no DDL.
    def logged():
        return sorted(r.name for r in caplog.records if r.levelno == logging.ERROR and "316" in r.getMessage())

    await database.execute("DROP TRIGGER trg_shop_pay_purchases_guard ON public.shop_pay_purchases")
    await ours()
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        await ensure_required_schema_light()
    assert await ours() == [] and logged() == ["db.shop_pay_rail_ledger"]

    executor_268 = {name: d for name, d, _ in before}["ck_agent_purchases_executor"]
    await database.execute("ALTER TABLE public.agent_purchases DROP CONSTRAINT ck_agent_purchases_executor")
    await database.execute(f"ALTER TABLE public.agent_purchases ADD CONSTRAINT ck_agent_purchases_executor {executor_268}")
    await ours()
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        await ensure_required_schema_light()
    assert await ours() == [] and logged() == ["db.agent_purchase_ledger", "db.shop_pay_rail_ledger"]

    # And the other way round: the executor CHECK 316's again (a staging boot heals both), the rail CHECK 268's.
    monkeypatch.setenv("PIVOTA_ENV", "staging")
    await ensure_required_schema_light()
    await ours()
    monkeypatch.setenv("PIVOTA_ENV", "production")
    rail_268 = {name: d for name, d, _ in before}["ck_agent_purchases_rail"]
    await database.execute("ALTER TABLE public.agent_purchases DROP CONSTRAINT ck_agent_purchases_rail")
    await database.execute(f"ALTER TABLE public.agent_purchases ADD CONSTRAINT ck_agent_purchases_rail {rail_268}")
    await ours()
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        await ensure_required_schema_light()
    assert await ours() == [] and logged() == ["db.agent_purchase_ledger"]

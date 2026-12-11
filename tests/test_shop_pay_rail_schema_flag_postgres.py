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


def _ours(ident: str) -> bool:
    """A DDL command's object is one of 316's: the three tables, or an index or constraint on them."""
    return "agent_purchases" in ident or "shop_pay_" in ident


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
        await database.execute(f"CREATE TABLE {seen} (tag text, ident text)")
        await database.execute(
            f"CREATE FUNCTION {fn}() RETURNS event_trigger LANGUAGE plpgsql AS $f$ DECLARE r record; BEGIN "
            f"FOR r IN SELECT * FROM pg_event_trigger_ddl_commands() LOOP "
            f"INSERT INTO {seen} VALUES (r.command_tag, coalesce(r.object_identity, '')); END LOOP; END $f$")
        await database.execute(f"CREATE EVENT TRIGGER {trigger} ON ddl_command_end EXECUTE FUNCTION {fn}()")

        async def ours():
            rows = await database.fetch_all(f"SELECT tag, ident FROM {seen}")
            await database.execute(f"DELETE FROM {seen}")
            return sorted((r["tag"], r["ident"]) for r in rows if _ours(r["ident"]))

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

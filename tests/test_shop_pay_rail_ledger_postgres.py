"""db/shop_pay_rail_ledger and migration 316 on real Postgres (ADR-036).

What only Postgres shows: that migration 316 (the file, as the gated one-off applies it) and the boot heal build the
SAME schema (columns, indexes, constraint definitions as PostgreSQL prints them back), on a parent table in 268's
shape; that the money CHECKs hold on PG when the writers are bypassed; that the file holds under an empty
search_path; that the down file refuses while any Shop Pay purchase exists and restores 268's lists once none does;
and that a real pg_dump and pg_restore brings every constraint back as it was.

    DATABASE_URL=postgresql://postgres@localhost:5432/shoppay_test_dialect_check \\
        python -m pytest tests/test_shop_pay_rail_ledger_postgres.py
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests.test_a2a_rail_held_wait_close_postgres import _pg_bin

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")

_ROOT = Path(__file__).resolve().parent.parent
_UP = _ROOT / "db/migrations/316_shop_pay_rail_ledger.sql"
_DOWN = _ROOT / "db/migrations/down/316_shop_pay_rail_ledger_down.sql"
_SAFE_DB_MARKERS = ("_test", "dialect_check")
_DROP = "DROP TABLE IF EXISTS public.shop_pay_purchases, public.shop_pay_rail_worker_heartbeat, public.agent_purchases"

AGENT, OWNER = "agent_shoppay_pg", "c" * 64
FP = "d" * 64
_TABLES = ("shop_pay_purchases", "shop_pay_rail_worker_heartbeat", "agent_purchases")

def _statements(path: Path):
    from db.sql_migrations import split_statements

    return split_statements(path.read_text("utf-8"))


def _parent_268_ddl() -> str:
    """The parent as 268 left it: the module's one CREATE TABLE with 268's lists (what 316 and the heal start from)."""
    import db.agent_purchase_ledger as purchases

    ddl = purchases._CREATE_TABLE_PG
    # 268's text as 264 and 268 wrote it (`rail IN`), not 316's `rail::text IN`.
    wide_rail, wide_executor = "rail::text IN ('reap', 'a2a', 'shop_pay')", "executor::text IN ('rail_managed', 'ucp_complete')"
    assert ddl.count(wide_rail) == 1 and ddl.count(wide_executor) == 1
    return ddl.replace(wide_rail, "rail IN ('reap', 'a2a')").replace(wide_executor, "executor IN ('rail_managed')")


async def _parent_268(db):
    import db.agent_purchase_ledger as purchases

    await db.execute(_parent_268_ddl())
    for statement in (purchases._CREATE_RAIL_INDEX, purchases._CREATE_OWNER_INDEX):
        await db.execute(statement)


async def _apply_316(db):
    for statement in _statements(_UP):
        await db.execute(statement)


@pytest.fixture(autouse=True)
async def db(monkeypatch):
    from db.database import database

    # The boot heal builds 316 only with SHOP_PAY_RAIL_SCHEMA_ENABLED on (its parity with the file is what is tested
    # here; tests/test_shop_pay_rail_schema_flag_postgres.py pins the boot with it off).
    monkeypatch.setenv("SHOP_PAY_RAIL_SCHEMA_ENABLED", "true")
    dbname = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not any(m in dbname for m in _SAFE_DB_MARKERS):
        pytest.skip(f"refusing to drop tables in {dbname!r}; throwaway only")
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    try:
        await database.execute(_DROP)
        await _parent_268(database)
        await _apply_316(database)
        yield database
    finally:
        try:
            await database.execute(_DROP)
        finally:
            if not was_connected and database.is_connected:
                await database.disconnect()


#: Columns, indexes and constraints of the three tables 316 touches, as PostgreSQL prints them back.
_SHAPE_SQL = {
    "columns": """
        SELECT table_name || '.' || column_name AS k,
               concat_ws(' | ', data_type, character_maximum_length, is_nullable, column_default) AS v
          FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name IN ('shop_pay_purchases', 'shop_pay_rail_worker_heartbeat',
                                                          'agent_purchases')""",
    "indexes": """
        SELECT indexname AS k, indexdef AS v FROM pg_catalog.pg_indexes
         WHERE schemaname = 'public' AND tablename IN ('shop_pay_purchases', 'shop_pay_rail_worker_heartbeat',
                                                       'agent_purchases')""",
    "constraints": """
        SELECT c.relname || '.' || k.conname AS k, pg_get_constraintdef(k.oid) || ' | ' || k.convalidated AS v
          FROM pg_catalog.pg_constraint k
          JOIN pg_catalog.pg_class c ON c.oid = k.conrelid
          JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'public' AND c.relname IN ('shop_pay_purchases', 'shop_pay_rail_worker_heartbeat',
                                                      'agent_purchases')""",
}


async def _shape(db):
    return {part: {r["k"]: r["v"] for r in await db.fetch_all(sql)} for part, sql in _SHAPE_SQL.items()}


# ── the file and the heal ────────────────────────────────────────────────────────────────────────


async def test_316_and_the_boot_heal_build_the_same_schema(db):
    import db.agent_purchase_ledger as purchases
    import db.shop_pay_rail_ledger as ledger

    migrated = await _shape(db)
    assert len(migrated["constraints"]) >= 12 and "shop_pay_purchases.ck_shop_pay_purchases_token_ends" in \
        migrated["constraints"]
    # The heal's guards compare with exactly what PostgreSQL prints for the migrated CHECKs.
    assert migrated["constraints"]["agent_purchases.ck_agent_purchases_rail"] == purchases._RAIL_CHECK_PG_DEF + " | true"
    assert migrated["constraints"]["agent_purchases.ck_agent_purchases_executor"] == \
        purchases._EXECUTOR_CHECK_PG_DEF + " | true"

    await db.execute(_DROP)
    await _parent_268(db)
    await db.execute("INSERT INTO public.agent_purchases (id, rail, executor, rail_purchase_id) "
                     "VALUES ('pp_before316', 'a2a', 'rail_managed', 'ap_before316')")
    await purchases.ensure_agent_purchase_schema()
    await ledger.ensure_shop_pay_rail_schema()
    assert await _shape(db) == migrated
    # The heal kept the row and runs again as a no-op.
    await purchases.ensure_agent_purchase_schema()
    await ledger.ensure_shop_pay_rail_schema()
    assert await _shape(db) == migrated
    assert (await db.fetch_one("SELECT COUNT(*) AS n FROM public.agent_purchases"))["n"] == 1


async def test_316_runs_twice_and_holds_under_an_empty_search_path(db):
    from db.database import database

    await _apply_316(db)
    before = await _shape(db)
    await db.execute(_DROP)
    await _parent_268(db)
    async with database.connection() as conn:
        async with conn.transaction():
            await conn.execute("SET LOCAL search_path = ''")
            for statement in _statements(_UP):
                await conn.execute(statement)
    assert await _shape(db) == before


# ── the money CHECKs, on Postgres, through the writers and around them ──────────────────────────


async def _awaiting_pay_tapped():
    import db.shop_pay_rail_ledger as ledger

    row = await ledger.create_purchase(agent_id=AGENT, agent_user_ref_hash=OWNER, merchant_domain="brand.example",
                                       checkout_url="https://brand.example/cart/1:1", market="US", currency="USD",
                                       our_price_minor=4650)
    claimed = [r for r in await ledger.claim_due_purchases("w1") if r["id"] == row["id"]]
    assert claimed
    for to_state in ("awaiting_shop_login", "building_checkout"):
        row = await ledger.transition_as_holder(row["id"], "w1", from_states=[row["state"]], to_state=to_state)
    assert await ledger.record_checkout_once_as_holder(row["id"], "w1", store_checkout_id="gid_1",
                                                       store_total_minor=5023)
    row = await ledger.transition_as_holder(row["id"], "w1", from_states=["building_checkout"], to_state="awaiting_pay",
                                            buyer_action_kind="pay_confirm")
    assert await ledger.record_pay_confirm(row["id"], AGENT, OWNER, total_minor=5023, currency="USD",
                                           instrument_label="Shop Pay · Visa ending 4242", checkout_fingerprint=FP,
                                           terms_version="t1")
    return row


async def test_the_money_rules_hold_on_postgres(db):
    import asyncpg
    import db.shop_pay_rail_ledger as ledger

    row = await _awaiting_pay_tapped()
    dsn = DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")
    raw = await asyncpg.connect(dsn)
    try:
        for sql in (
            "UPDATE public.shop_pay_purchases SET state = 'completing' WHERE id = $1",
            "UPDATE public.shop_pay_purchases SET complete_started_at = now() WHERE id = $1",
            "UPDATE public.shop_pay_purchases SET state = 'completed' WHERE id = $1",
            "UPDATE public.shop_pay_purchases SET buyer_token_ciphertext = 'tc1.k.x', terminal_at = now() WHERE id = $1",
        ):
            with pytest.raises(asyncpg.CheckViolationError):
                await raw.execute(sql, row["id"])
        got = await ledger.begin_complete_as_holder(row["id"], "w1", checkout_fingerprint=FP)
        assert got["state"] == "completing" and got["complete_started_at"] is not None
        for state in ("refused", "expired", "awaiting_pay"):
            with pytest.raises(asyncpg.CheckViolationError):
                await raw.execute("UPDATE public.shop_pay_purchases SET state = $2 WHERE id = $1", row["id"], state)
    finally:
        await raw.close()
    done = await ledger.transition_as_holder(row["id"], "w1", from_states=["completing"], to_state="completed",
                                             merchant_order_id="gid_order_1")
    assert done["state"] == "completed" and done["buyer_token_ciphertext"] is None
    assert done["terminal_at"].tzinfo is not None


async def test_the_heartbeat_on_postgres(db):
    import db.shop_pay_rail_ledger as ledger

    assert await ledger.worker_is_alive() is False
    await ledger.record_worker_heartbeat()
    assert await ledger.worker_is_alive() is True
    assert await ledger.worker_is_alive(max_age_seconds=1) is True


# ── the down file ────────────────────────────────────────────────────────────────────────────────


async def test_316_down_refuses_while_a_shop_pay_purchase_exists_and_restores_268_once_none_does(db):
    import db.shop_pay_rail_ledger as ledger

    narrow = await _shape(db)
    await ledger.create_purchase(agent_id=AGENT, agent_user_ref_hash=OWNER, merchant_domain="brand.example",
                                 checkout_url="https://brand.example/cart/1:1", market="US", currency="USD",
                                 our_price_minor=4650)
    with pytest.raises(Exception, match="316 down refused: public.shop_pay_purchases"):
        await db.execute(_DOWN.read_text("utf-8"))
    await db.execute("DELETE FROM public.shop_pay_purchases")
    await db.execute("INSERT INTO public.agent_purchases (id, rail, executor, rail_purchase_id) "
                     "VALUES ('pp_sp', 'shop_pay', 'ucp_complete', 'sp_000000000000000000000000')")
    with pytest.raises(Exception, match="316 down refused: public.agent_purchases"):
        await db.execute(_DOWN.read_text("utf-8"))
    assert await _shape(db) == narrow

    await db.execute("DELETE FROM public.agent_purchases")
    await db.execute(_DOWN.read_text("utf-8"))
    after = await _shape(db)
    assert not [k for k in after["columns"] if k.startswith("shop_pay_")]
    await db.execute(_DROP)
    await _parent_268(db)
    assert await _shape(db) == after, "the down file leaves the parent as 268 did"
    await _apply_316(db)
    assert await _shape(db) == narrow


# ── a real dump and restore ──────────────────────────────────────────────────────────────────────


async def test_316_survives_a_real_pg_dump_and_pg_restore(db):
    import asyncpg

    row = await _awaiting_pay_tapped()
    before = await _shape(db)
    server = int((await db.fetch_one("SHOW server_version_num"))["server_version_num"]) // 10000
    bin_dir = _pg_bin(server)
    if bin_dir is None:
        pytest.skip(f"needs pg_dump and pg_restore of the server's major ({server}); set PG_BIN_DIR")
    dump, restore = os.path.join(bin_dir, "pg_dump"), os.path.join(bin_dir, "pg_restore")
    dsn = DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")
    base, _, name = dsn.rpartition("/")
    name = name.split("?")[0]
    dst = f"{name}_316dst"
    admin = await asyncpg.connect(f"{base}/postgres")
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.execute(f'CREATE DATABASE "{dst}"')
        tables = [arg for t in _TABLES for arg in ("-t", f"public.{t}")]
        blob = subprocess.run([dump, "-Fc", "--no-owner", "--no-privileges", *tables, f"{base}/{name}"],
                              capture_output=True, check=True).stdout
        done = subprocess.run([restore, "--exit-on-error", "--no-owner", "--no-privileges", "-d", f"{base}/{dst}"],
                              input=blob, capture_output=True)
        assert done.returncode == 0, done.stderr.decode()[-2000:]
        conn = await asyncpg.connect(f"{base}/{dst}")
        try:
            after = {part: {r["k"]: r["v"] for r in await conn.fetch(sql)} for part, sql in _SHAPE_SQL.items()}
            # A restored copy (DR, a sandbox built from a dump, the verify kits) prints every constraint as the migrated
            # database does, or a shape check on the copy reads "another shape" and refuses.
            differs = {f"{part}.{k}": (before[part].get(k), after[part].get(k)) for part in before
                       for k in set(before[part]) | set(after[part]) if before[part].get(k) != after[part].get(k)}
            assert differs == {}
            assert await conn.fetchval("SELECT pay_checkout_fingerprint FROM public.shop_pay_purchases WHERE id = $1",
                                       row["id"]) == FP
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute("UPDATE public.shop_pay_purchases SET state = 'completed' WHERE id = $1", row["id"])
        finally:
            await conn.close()
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.close()

"""Migration 342 (the stated payment method on both partner rails' purchase rows) on real Postgres.

What only Postgres shows: that the file, as its gated one-off applies it (scripts/ops/apply_parted_migration.py), adds
exactly the nullable VARCHAR(32) both ledgers write, runs twice, holds under an empty search_path and refuses a column
of another shape with that table unchanged; that a create's write works on it and rolls back whole without it; that the
down file is one statement, refuses while either rail's purchases state a method and drops both columns otherwise; and
that a real pg_dump and pg_restore brings the columns back as they were.

    DATABASE_URL=postgresql://postgres@localhost:5432/method_test_dialect_check \\
        python -m pytest tests/test_stated_payment_method_migration_postgres.py

THIS MODULE MUST NOT IMPORT `main` (the gate runs every test_*_postgres.py in one process).
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests.test_a2a_rail_held_wait_close_postgres import _pg_bin
from tests.test_vic_checkout_migration_postgres import _IS_PG, _a_row, _ROOT, _run, _SAFE_DB_MARKERS, _url, DATABASE_URL

pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")

_UP = _ROOT / "db/migrations/342_stated_payment_method.sql.disabled"
_DOWN = _ROOT / "db/migrations/down/342_stated_payment_method_down.sql"
TABLES = ("a2a_rail_purchases", "reap_agentic_purchases")
BUILT = "character varying | 32 | YES"
_COLUMN_SQL = """
    SELECT concat_ws(' | ', data_type, character_maximum_length, is_nullable, column_default) AS v
      FROM information_schema.columns
     WHERE table_schema = 'public' AND table_name = '{t}' AND column_name = 'stated_payment_method'"""


@pytest.fixture
async def db():
    from db.database import database
    from db.schema_guard import ensure_required_schema_light

    dbname = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not any(m in dbname for m in _SAFE_DB_MARKERS):
        pytest.skip(f"refusing to change tables in {dbname!r}; throwaway only")
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()

    async def _without():
        for table in TABLES:
            await database.execute(f"ALTER TABLE IF EXISTS {table} DROP COLUMN IF EXISTS stated_payment_method")

    try:
        await ensure_required_schema_light()
        await _without()
        yield database
    finally:
        try:
            await database.execute("DELETE FROM a2a_rail_purchases WHERE agent_id = 'agent_m'")
            await _without()
        finally:
            if not was_connected and database.is_connected:
                await database.disconnect()


async def _columns(db):
    rows = [await db.fetch_one(_COLUMN_SQL.format(t=t)) for t in TABLES]
    return [row["v"] if row else None for row in rows]


def test_342_is_hand_applied_one_part_a_table_and_never_read_at_boot():
    from db.sql_migrations import list_hand_applied_migration_files, list_migration_files, split_parts, split_statements

    text = _UP.read_text("utf-8")
    assert text.startswith("-- HAND-APPLIED ONLY") and "schema-guard-exempt:" in text
    assert [p[:2] for p in split_parts(text)] == [
        ("1-a2a_rail_purchases", "transaction"), ("2-reap_agentic_purchases", "transaction")]
    assert _UP.name in {Path(f).name for f in list_hand_applied_migration_files(str(_ROOT))}
    assert _UP.name not in {Path(f).name for f in list_migration_files(str(_ROOT))}
    down = "\n".join(line for line in _DOWN.read_text("utf-8").splitlines() if not line.startswith("--"))
    assert len([s for s in split_statements(down) if s.strip()]) == 1 and down.strip().startswith("DO $down$")


async def test_no_boot_heal_builds_it_on_postgres(db):
    from db.schema_guard import ensure_required_schema_light

    await ensure_required_schema_light()
    assert await _columns(db) == [None, None]


async def test_342_adds_both_columns_runs_twice_and_holds_under_an_empty_search_path(db):
    code, printed = _run(_UP)
    assert code == 0, printed
    assert await _columns(db) == [BUILT, BUILT]
    assert _run(_UP)[0] == 0 and await _columns(db) == [BUILT, BUILT]
    for table in TABLES:
        await db.execute(f"ALTER TABLE {table} DROP COLUMN stated_payment_method")
    code, printed = _run(_UP, options="-c search_path=")
    assert code == 0, printed
    assert await _columns(db) == [BUILT, BUILT]


@pytest.mark.parametrize("table", TABLES)
@pytest.mark.parametrize("shape", ["TEXT", "VARCHAR(32) NOT NULL DEFAULT ''", 'VARCHAR(32) COLLATE "C"',
                                   "VARCHAR(32) CHECK (stated_payment_method = 'card:visa')"])
async def test_342_refuses_a_column_of_another_shape(db, table, shape):
    await db.execute(f"ALTER TABLE {table} ADD COLUMN stated_payment_method {shape}")
    before = (await _columns(db))[TABLES.index(table)]
    code, printed = _run(_UP)
    assert code != 0 and "342 refused" in printed, printed
    assert (await _columns(db))[TABLES.index(table)] == before


async def test_the_ledger_writes_it_on_a_purchase_just_opened_only_and_raises_without_it(db):
    import db.a2a_rail_ledger as ledger

    pid = await _a_row(db)
    with pytest.raises(Exception):
        await ledger.record_stated_method(pid, "card:visa")
    assert _run(_UP)[0] == 0
    await ledger.record_stated_method(pid, "card:visa")
    assert (await ledger.get_purchase_internal(pid))["stated_payment_method"] == "card:visa"
    await db.execute("UPDATE a2a_rail_purchases SET state = 'quoting' WHERE id = :i", {"i": pid})
    with pytest.raises(RuntimeError):
        await ledger.record_stated_method(pid, "card:mastercard")


async def test_the_reap_ledgers_write_is_valid_on_postgres(db):
    import db.reap_agentic_ledger as ledger

    assert _run(_UP)[0] == 0
    with pytest.raises(RuntimeError):  # prepared and run; no such purchase
        await ledger.record_stated_method("rp_" + "0" * 24, "card:visa")


async def test_342_down_refuses_while_a_method_is_stated_and_then_drops_both(db):
    assert _run(_UP)[0] == 0
    pid = await _a_row(db)
    await db.execute("UPDATE a2a_rail_purchases SET stated_payment_method = 'card:visa' WHERE id = :i", {"i": pid})
    code, printed = _run(_DOWN)
    assert code != 0 and "342 down refused" in printed, printed
    assert await _columns(db) == [BUILT, BUILT]
    await db.execute("UPDATE a2a_rail_purchases SET stated_payment_method = NULL WHERE id = :i", {"i": pid})
    code, printed = _run(_DOWN, options="-c default_transaction_isolation=serializable")
    assert code != 0 and "READ COMMITTED" in printed, printed
    code, printed = _run(_DOWN, options="-c search_path=")
    assert code == 0, printed
    assert await _columns(db) == [None, None]
    assert _run(_DOWN)[0] == 0, "on absent columns it changes nothing and succeeds"


async def test_342_survives_a_real_pg_dump_and_pg_restore(db):
    import asyncpg

    assert _run(_UP)[0] == 0
    pid = await _a_row(db)
    await db.execute("UPDATE a2a_rail_purchases SET stated_payment_method = 'card:visa' WHERE id = :i", {"i": pid})
    server = int((await db.fetch_one("SHOW server_version_num"))["server_version_num"]) // 10000
    bin_dir = _pg_bin(server)
    if bin_dir is None:
        pytest.skip(f"needs pg_dump and pg_restore of the server's major ({server}); set PG_BIN_DIR")
    base, _, name = _url().rpartition("/")
    name, _, query = name.partition("?")
    query = f"?{query}" if query else ""
    dst = f"{name}_342dst"
    admin = await asyncpg.connect(f"{base}/postgres{query}")
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.execute(f'CREATE DATABASE "{dst}"')
        wanted = [arg for table in TABLES for arg in ("-t", f"public.{table}")]
        blob = subprocess.run([os.path.join(bin_dir, "pg_dump"), "-Fc", "--no-owner", "--no-privileges", *wanted,
                               f"{base}/{name}{query}"], capture_output=True, check=True).stdout
        done = subprocess.run([os.path.join(bin_dir, "pg_restore"), "--no-owner", "--no-privileges",
                               "-d", f"{base}/{dst}{query}"], input=blob, capture_output=True)
        conn = await asyncpg.connect(f"{base}/{dst}{query}")
        try:
            assert [(await conn.fetchrow(_COLUMN_SQL.format(t=t)))["v"] for t in TABLES] == [BUILT, BUILT], done.stderr
            assert await conn.fetchval("SELECT stated_payment_method FROM public.a2a_rail_purchases WHERE id = $1", pid) == "card:visa"
        finally:
            await conn.close()
        assert _run(_UP, url=f"{base}/{dst}{query}")[0] == 0
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.close()

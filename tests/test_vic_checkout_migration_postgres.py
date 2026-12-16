"""Migration 328 (the limit fence's column on a2a_rail_purchases, PR 4) on real Postgres.

What only Postgres shows: that the file, as its gated one-off applies it (scripts/ops/apply_parted_migration.py),
adds exactly the nullable VARCHAR(16) the ledger reads, runs twice, holds under an empty search_path and refuses a
column of another shape with nothing changed; that the down file is one statement, refuses while any row is paid from
a limit or outside READ COMMITTED and drops the column otherwise; and that a real pg_dump and pg_restore brings the
column back as it was.

    DATABASE_URL=postgresql://postgres@localhost:5432/vic_test_dialect_check \\
        python -m pytest tests/test_vic_checkout_migration_postgres.py

THIS MODULE MUST NOT IMPORT `main` (the gate runs every test_*_postgres.py in one process).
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
_UP = _ROOT / "db/migrations/328_a2a_rail_payment_mode.sql.disabled"
_DOWN = _ROOT / "db/migrations/down/328_a2a_rail_payment_mode_down.sql"
_RUNNER = _ROOT / "scripts/ops/apply_parted_migration.py"
_SAFE_DB_MARKERS = ("_test", "dialect_check")
_COLUMN_SQL = """
    SELECT concat_ws(' | ', data_type, character_maximum_length, is_nullable, column_default) AS v
      FROM information_schema.columns
     WHERE table_schema = 'public' AND table_name = 'a2a_rail_purchases' AND column_name = 'payment_mode'"""


def _url() -> str:
    return DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")


def _runner():
    import importlib.util

    spec = importlib.util.spec_from_file_location("apply_parted_migration", _RUNNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(path: Path, *, options: str = "", url: str = ""):
    from urllib.parse import quote

    url = url or _url()
    if options:
        url = f"{url}{'&' if '?' in url else '?'}options={quote(options)}"
    lines = []
    code = _runner().run([str(path), "--apply"], url=url, out=lines.append)
    return code, "\n".join(lines)


@pytest.fixture
async def db():
    from db.a2a_rail_ledger import ensure_a2a_rail_schema
    from db.database import database

    dbname = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not any(m in dbname for m in _SAFE_DB_MARKERS):
        pytest.skip(f"refusing to change tables in {dbname!r}; throwaway only")
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    try:
        await database.execute("DROP TABLE IF EXISTS a2a_rail_purchases")
        await ensure_a2a_rail_schema()
        yield database
    finally:
        try:
            await database.execute("DROP TABLE IF EXISTS a2a_rail_purchases")
        finally:
            if not was_connected and database.is_connected:
                await database.disconnect()


async def _column(db):
    row = await db.fetch_one(_COLUMN_SQL)
    return row["v"] if row else None


async def _a_row(db, mode=None):
    import db.a2a_rail_ledger as ledger

    row = await ledger.create_purchase(
        agent_id="agent_m", agent_user_ref_hash="a" * 64, merchant_domain="merchant.example",
        checkout_url="https://merchant.example/cart/1:1", currency="USD", our_price_minor=1000,
        buyer_email="buyer@example.test", shipping_address={"country": "US"})
    if mode:
        await db.execute("UPDATE a2a_rail_purchases SET payment_mode = :m WHERE id = :i", {"m": mode, "i": row["id"]})
    return row["id"]


def test_328_is_hand_applied_one_part_and_never_read_by_the_boot_runner():
    from db.sql_migrations import list_hand_applied_migration_files, list_migration_files, split_parts

    text = _UP.read_text("utf-8")
    assert text.startswith("-- HAND-APPLIED ONLY") and "schema-guard-exempt:" in text
    assert [p[0] for p in split_parts(text)] == ["1-column"]
    assert _UP.name in {Path(f).name for f in list_hand_applied_migration_files(str(_ROOT))}
    assert _UP.name not in {Path(f).name for f in list_migration_files(str(_ROOT))}
    import db.a2a_rail_ledger as ledger

    # Never on the boot heal: no startup path takes ACCESS EXCLUSIVE for it.
    assert "payment_mode" not in ledger._HEAL_CARD_NEW_COLUMN_PG
    assert all(column != "payment_mode" for column, _ in ledger._HEALED_COLUMNS_SQLITE)


def test_the_down_file_is_one_statement():
    from db.sql_migrations import split_statements

    body = "\n".join(line for line in _DOWN.read_text("utf-8").splitlines() if not line.startswith("--"))
    assert len([s for s in split_statements(body) if s.strip()]) == 1
    assert body.strip().startswith("DO $down$")


async def test_328_adds_the_column_runs_twice_and_holds_under_an_empty_search_path(db):
    assert await _column(db) is None
    code, printed = _run(_UP)
    assert code == 0, printed
    built = await _column(db)
    assert built == "character varying | 16 | YES"
    assert _run(_UP)[0] == 0 and await _column(db) == built
    await db.execute("ALTER TABLE a2a_rail_purchases DROP COLUMN payment_mode")
    code, printed = _run(_UP, options="-c search_path=")
    assert code == 0, printed
    assert await _column(db) == built


async def test_328_refuses_a_column_of_another_shape_and_changes_nothing(db):
    await db.execute("ALTER TABLE a2a_rail_purchases ADD COLUMN payment_mode TEXT")
    code, printed = _run(_UP)
    assert code != 0 and "328 refused" in printed, printed
    assert await _column(db) == "text | YES"  # concat_ws skips the NULL length


async def _column_comment(db):
    row = await db.fetch_one(
        "SELECT pg_catalog.col_description(a.attrelid, a.attnum) AS c FROM pg_catalog.pg_attribute a"
        " WHERE a.attrelid = pg_catalog.to_regclass('public.a2a_rail_purchases') AND a.attname = 'payment_mode'"
        " AND NOT a.attisdropped")
    return row["c"] if row else None


@pytest.mark.parametrize("case", ["missing_value", "collation_c", "check"])
async def test_328_refuses_a_column_the_ledger_would_misread_and_changes_nothing(db, case):
    # Each passes the type, NOT NULL and default test; each reads differently from the column 328 adds: a dropped
    # default leaves old rows reading it (a limit purchase that never chose a limit), another collation, a CHECK.
    if case == "missing_value":
        pid = await _a_row(db)
        await db.execute("ALTER TABLE a2a_rail_purchases ADD COLUMN payment_mode VARCHAR(16) DEFAULT 'limit'")
        await db.execute("ALTER TABLE a2a_rail_purchases ALTER COLUMN payment_mode DROP DEFAULT")
        assert (await db.fetch_one("SELECT payment_mode AS m FROM a2a_rail_purchases WHERE id = :i", {"i": pid}))["m"] == "limit"
    elif case == "collation_c":
        await db.execute('ALTER TABLE a2a_rail_purchases ADD COLUMN payment_mode VARCHAR(16) COLLATE "C"')
    else:
        await db.execute("ALTER TABLE a2a_rail_purchases ADD COLUMN payment_mode VARCHAR(16) CHECK (payment_mode = 'limit')")
    before = await _column(db)
    code, printed = _run(_UP)
    assert code != 0 and "328 refused" in printed, printed
    assert await _column(db) == before == "character varying | 16 | YES"
    assert await _column_comment(db) is None


async def test_328_on_a_database_without_the_table_skips_every_statement(db):
    await db.execute("DROP TABLE a2a_rail_purchases")
    code, printed = _run(_UP)
    assert code == 0, printed
    assert (await db.fetch_one("SELECT pg_catalog.to_regclass('public.a2a_rail_purchases') IS NULL AS gone"))["gone"]


async def test_328_down_refuses_while_a_limit_row_exists_and_drops_the_column(db):
    assert _run(_UP)[0] == 0
    pid = await _a_row(db, "limit")
    code, printed = _run(_DOWN)
    assert code != 0 and "328 down refused" in printed, printed
    assert await _column(db) is not None
    await db.execute("UPDATE a2a_rail_purchases SET payment_mode = NULL WHERE id = :i", {"i": pid})
    code, printed = _run(_DOWN, options="-c search_path=")
    assert code == 0, printed
    assert await _column(db) is None
    assert _run(_DOWN)[0] == 0, "the down file on an absent column changes nothing and succeeds"


@pytest.mark.parametrize("level", ["repeatable read", "serializable"])
async def test_328_down_refuses_outside_read_committed(db, level):
    assert _run(_UP)[0] == 0
    code, printed = _run(_DOWN, options="-c default_transaction_isolation=" + level.replace(" ", "\\ "))
    assert code != 0 and "328 down refused: run it in READ COMMITTED" in printed, printed
    assert await _column(db) is not None


async def test_328_survives_a_real_pg_dump_and_pg_restore(db):
    import asyncpg

    assert _run(_UP)[0] == 0
    await _a_row(db, "limit")
    before = await _column(db)
    server = int((await db.fetch_one("SHOW server_version_num"))["server_version_num"]) // 10000
    bin_dir = _pg_bin(server)
    if bin_dir is None:
        pytest.skip(f"needs pg_dump and pg_restore of the server's major ({server}); set PG_BIN_DIR")
    dump, restore = os.path.join(bin_dir, "pg_dump"), os.path.join(bin_dir, "pg_restore")
    base, _, name = _url().rpartition("/")
    name, _, query = name.partition("?")
    query = f"?{query}" if query else ""
    dst = f"{name}_328dst"
    admin = await asyncpg.connect(f"{base}/postgres{query}")
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.execute(f'CREATE DATABASE "{dst}"')
        blob = subprocess.run([dump, "-Fc", "--no-owner", "--no-privileges", "-t", "public.a2a_rail_purchases",
                               f"{base}/{name}{query}"], capture_output=True, check=True).stdout
        done = subprocess.run([restore, "--exit-on-error", "--no-owner", "--no-privileges", "-d",
                               f"{base}/{dst}{query}"], input=blob, capture_output=True)
        assert done.returncode == 0, done.stderr.decode()[-2000:]
        conn = await asyncpg.connect(f"{base}/{dst}{query}")
        try:
            assert (await conn.fetchrow(_COLUMN_SQL))["v"] == before
            assert await conn.fetchval("SELECT count(*) FROM public.a2a_rail_purchases WHERE payment_mode = 'limit'") == 1
        finally:
            await conn.close()
        # 328 on the restored copy finds its shape and changes nothing.
        assert _run(_UP, url=f"{base}/{dst}{query}")[0] == 0
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.close()

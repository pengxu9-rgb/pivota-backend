"""Migration 323 (the Shop Pay rail's stop rows, ADR-036 H5) and the begin's stop on real Postgres.

What only Postgres shows: that 323 (the file, as its gated one-off applies it) and the boot heal
(db/shop_pay_rail_stops, with SHOP_PAY_RAIL_SCHEMA_ENABLED on) build the SAME table; that the file runs twice, holds
under an empty search_path and refuses a table of another shape with nothing changed; that one active stop is all
the partial index admits and `stop_completes` answers None on the second; that the begin's own UPDATE refuses while a
stop is active and raises while the table is missing; that the down file is one statement, refuses while any stop row
exists or outside READ COMMITTED and drops the empty table; and that a real pg_dump and pg_restore brings the
table and its index back as they were, the one-active rule included.

    DATABASE_URL=postgresql://postgres@localhost:5432/shoppay_test_dialect_check \\
        python -m pytest tests/test_shop_pay_rail_stops_postgres.py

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
_UP = _ROOT / "db/migrations/323_shop_pay_rail_stops.sql.disabled"
_DOWN = _ROOT / "db/migrations/down/323_shop_pay_rail_stops_down.sql"
_RUNNER = _ROOT / "scripts/ops/apply_parted_migration.py"
_SAFE_DB_MARKERS = ("_test", "dialect_check")
_DROP = "DROP TABLE IF EXISTS public.shop_pay_rail_stops"


def _url() -> str:
    return DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")


def _runner():
    import importlib.util

    spec = importlib.util.spec_from_file_location("apply_parted_migration", _RUNNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(path: Path, *, options: str = ""):
    """A file as its kit applies it: scripts/ops/apply_parted_migration.py --apply."""
    from urllib.parse import quote

    url = _url()
    if options:
        url = f"{url}{'&' if '?' in url else '?'}options={quote(options)}"
    lines = []
    code = _runner().run([str(path), "--apply"], url=url, out=lines.append)
    return code, "\n".join(lines)


@pytest.fixture
async def db(monkeypatch):
    from db.database import database

    monkeypatch.setenv("SHOP_PAY_RAIL_SCHEMA_ENABLED", "true")
    dbname = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not any(m in dbname for m in _SAFE_DB_MARKERS):
        pytest.skip(f"refusing to drop tables in {dbname!r}; throwaway only")
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    try:
        await database.execute(_DROP)
        yield database
    finally:
        try:
            await database.execute(_DROP)
        finally:
            if not was_connected and database.is_connected:
                await database.disconnect()


_SHAPE_SQL = {
    "columns": """
        SELECT column_name AS k, concat_ws(' | ', data_type, character_maximum_length, is_nullable, column_default) AS v
          FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = 'shop_pay_rail_stops'""",
    "indexes": """
        SELECT indexname AS k, indexdef AS v FROM pg_catalog.pg_indexes
         WHERE schemaname = 'public' AND tablename = 'shop_pay_rail_stops'""",
    "constraints": """
        SELECT k.conname AS k, pg_catalog.pg_get_constraintdef(k.oid) AS v
          FROM pg_catalog.pg_constraint k
         WHERE k.conrelid = pg_catalog.to_regclass('public.shop_pay_rail_stops')""",
}


async def _shape(db):
    return {part: {r["k"]: r["v"] for r in await db.fetch_all(sql)} for part, sql in _SHAPE_SQL.items()}


# ── the file and the heal ────────────────────────────────────────────────────────────────────────

async def test_323_and_the_boot_heal_build_the_same_table(db):
    from db import shop_pay_rail_stops as stops

    code, printed = _run(_UP)
    assert code == 0, printed
    from_file = await _shape(db)
    assert set(from_file["columns"]) == {"stop_id", "scope", "stop_trigger", "reason", "purchase_id", "stopped_by",
                                         "created_at", "cleared_at", "cleared_by", "clear_note"}
    assert "WHERE (cleared_at IS NULL)" in from_file["indexes"]["uq_shop_pay_rail_stops_active"]
    await db.execute(_DROP)
    await stops.ensure_shop_pay_rail_stops_schema(postgres_build=True)
    assert await _shape(db) == from_file


async def test_the_heal_builds_nothing_when_told_not_to(db):
    from db import shop_pay_rail_stops as stops

    await stops.ensure_shop_pay_rail_stops_schema(postgres_build=False)
    assert (await db.fetch_one("SELECT to_regclass('public.shop_pay_rail_stops') AS t"))["t"] is None


async def test_323_runs_twice_and_holds_under_an_empty_search_path(db):
    code, printed = _run(_UP)
    assert code == 0, printed
    built = await _shape(db)
    code, printed = _run(_UP)
    assert code == 0, printed
    assert await _shape(db) == built
    await db.execute(_DROP)
    code, printed = _run(_UP, options="-c search_path=")
    assert code == 0, printed
    assert await _shape(db) == built


@pytest.mark.parametrize("ddl", [
    # A hand-made table: a column short.
    "CREATE TABLE public.shop_pay_rail_stops (stop_id VARCHAR(40) PRIMARY KEY, scope VARCHAR(16) NOT NULL)",
    # The right columns, no active-stop index and no CHECKs.
    """CREATE TABLE public.shop_pay_rail_stops (stop_id VARCHAR(40) PRIMARY KEY, scope VARCHAR(16) NOT NULL,
        stop_trigger VARCHAR(16) NOT NULL, reason VARCHAR(64) NOT NULL, purchase_id VARCHAR(40),
        stopped_by VARCHAR(128) NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now(), cleared_at TIMESTAMPTZ,
        cleared_by VARCHAR(128), clear_note VARCHAR(500))""",
])
async def test_323_refuses_a_table_of_another_shape_and_changes_nothing(db, ddl):
    await db.execute(ddl)
    before = await _shape(db)
    code, printed = _run(_UP)
    # A column short fails at the active-stop index (it names `cleared_at`); the rest at the shape check. Either
    # way the one part rolls back.
    assert code != 0 and ("323 refused" in printed or "cleared_at" in printed), printed
    assert await _shape(db) == before


def test_323_is_hand_applied_and_never_read_by_the_boot_runner():
    from db.sql_migrations import list_hand_applied_migration_files, list_migration_files

    assert _UP.name in [Path(p).name for p in list_hand_applied_migration_files(str(_ROOT))]
    assert _UP.name not in [Path(p).name for p in list_migration_files(str(_ROOT))]
    assert _UP.read_text("utf-8").startswith("-- HAND-APPLIED ONLY")


# ── what the table holds ─────────────────────────────────────────────────────────────────────────

async def test_one_active_stop_and_a_clear_names_a_person(db):
    import asyncpg

    from db import shop_pay_rail_stops as stops

    assert _run(_UP)[0] == 0
    first = await stops.stop_completes(stop_trigger="operator", reason="drill", stopped_by="ops-a")
    assert first is not None and await stops.complete_stopped() is True
    assert await stops.stop_completes(stop_trigger="amount_mismatch", reason="x", stopped_by="shop_pay_complete") is None
    with pytest.raises(asyncpg.UniqueViolationError):
        await db.execute("INSERT INTO public.shop_pay_rail_stops (stop_id, stop_trigger, reason, stopped_by) "
                         "VALUES ('sps_dup', 'operator', 'dup', 'ops')")
    with pytest.raises(asyncpg.CheckViolationError):
        await db.execute("UPDATE public.shop_pay_rail_stops SET cleared_at = now()")
    with pytest.raises(asyncpg.CheckViolationError):
        await db.execute("INSERT INTO public.shop_pay_rail_stops (stop_id, stop_trigger, reason, stopped_by, cleared_at) "
                         "VALUES ('sps_x', 'someone', 'y', 'ops', now())")
    cleared = await stops.clear_stop(cleared_by="ops-a", clear_note="drill over")
    assert cleared["stop_id"] == first["stop_id"] and await stops.complete_stopped() is False
    assert await stops.stop_completes(stop_trigger="operator", reason="again", stopped_by="ops-b") is not None


async def test_a_missing_table_reads_as_stopped(db):
    from db import shop_pay_rail_stops as stops

    assert await stops.complete_stopped() is True


# ── the begin's own statement ────────────────────────────────────────────────────────────────────

_PURCHASE = """
    INSERT INTO public.shop_pay_purchases (id, agent_id, agent_user_ref_hash, state, merchant_domain, checkout_url,
        product_key, quantity, market, currency, our_price_minor, consent_version, store_checkout_id, claimed_by,
        claimed_at, pay_confirmed_at, pay_total_minor, pay_currency, pay_instrument_label, pay_checkout_fingerprint,
        pay_terms_version)
    SELECT :id, 'agent_323_pg', :owner, 'awaiting_pay', 'brand.example', 'https://brand.example/cart/1:1',
        'pk', 1, 'US', 'USD', 1999, 'v1', :checkout, 'sp-323', now(), now(), 2599, 'USD', 'Shop Pay', :fp, 'v1'
"""


async def test_the_begin_refuses_under_a_stop_and_raises_without_the_table(db):
    """The journal's UPDATE reads the stop itself: no window between a check and the begin."""
    import asyncpg

    import db.shop_pay_rail_ledger as ledger
    from db import shop_pay_rail_stops as stops
    from tests.test_shop_pay_rail_ledger_postgres import _apply_316, _parent_268, _DROP as _DROP_316, _DROP_GUARD

    await db.execute(_DROP_316)
    await db.execute(_DROP_GUARD)
    try:
        await _parent_268(db)
        await _apply_316(db)  # 316, then 323: the kits' order
        columns = {r["column_name"] for r in await db.fetch_all(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'shop_pay_purchases'")}
        fp = "e" * 64
        ids = ["sp_" + "a" * 24, "sp_" + "b" * 24]
        for i, pid in enumerate(ids):
            sql = _PURCHASE if "product_key" in columns else _PURCHASE.replace("product_key, ", "").replace("'pk', ", "")
            await db.execute(sql, {"id": pid, "owner": "c" * 64, "checkout": f"gid://shopify/Checkout/323-{i}", "fp": fp})
        await stops.stop_completes(stop_trigger="operator", reason="pg", stopped_by="ops")
        assert await ledger.begin_complete_as_holder(ids[0], "sp-323", checkout_fingerprint=fp) is None
        assert (await ledger.get_purchase_internal(ids[0]))["state"] == "awaiting_pay"
        await stops.clear_stop(cleared_by="ops", clear_note="pg over")
        begun = await ledger.begin_complete_as_holder(ids[0], "sp-323", checkout_fingerprint=fp)
        assert begun is not None and begun["state"] == "completing"
        await db.execute(_DROP)
        with pytest.raises(asyncpg.UndefinedTableError):
            await ledger.begin_complete_as_holder(ids[1], "sp-323", checkout_fingerprint=fp)
        assert (await ledger.get_purchase_internal(ids[1]))["state"] == "awaiting_pay"
    finally:
        await db.execute(_DROP_316)
        await db.execute(_DROP_GUARD)


# ── the way back ─────────────────────────────────────────────────────────────────────────────────

def test_the_down_file_is_one_statement():
    from db.sql_migrations import split_statements

    body = "\n".join(line for line in _DOWN.read_text("utf-8").splitlines() if not line.startswith("--"))
    assert len([s for s in split_statements(body) if s.strip()]) == 1
    assert body.strip().startswith("DO $down$")


async def test_323_down_refuses_while_a_stop_row_exists_and_drops_the_empty_table(db):
    from db import shop_pay_rail_stops as stops

    assert _run(_UP)[0] == 0
    await stops.stop_completes(stop_trigger="operator", reason="kept", stopped_by="ops")
    await stops.clear_stop(cleared_by="ops", clear_note="cleared rows are records too")
    code, printed = _run(_DOWN)
    assert code != 0 and "323 down refused" in printed
    assert (await db.fetch_one("SELECT count(*) AS n FROM public.shop_pay_rail_stops"))["n"] == 1
    await db.execute("DELETE FROM public.shop_pay_rail_stops")
    code, printed = _run(_DOWN)
    assert code == 0, printed
    assert (await db.fetch_one("SELECT to_regclass('public.shop_pay_rail_stops') AS t"))["t"] is None
    code, printed = _run(_DOWN)
    assert code == 0, "the down file on an absent table changes nothing and succeeds"



@pytest.mark.parametrize("level", ["repeatable read", "serializable"])
async def test_323_down_refuses_outside_read_committed_and_keeps_the_table(db, level):
    """Under REPEATABLE READ or SERIALIZABLE the row check would read the snapshot taken before the LOCK and could miss
    a stop row committed just before it: the down file refuses there, even on an empty table, and drops nothing."""
    assert _run(_UP)[0] == 0
    code, printed = _run(_DOWN, options="-c default_transaction_isolation=" + level.replace(" ", "\\ "))
    assert code != 0 and "323 down refused: run it in READ COMMITTED" in printed, printed
    assert (await db.fetch_one("SELECT to_regclass('public.shop_pay_rail_stops') AS t"))["t"] is not None
    code, printed = _run(_DOWN, options="-c search_path=")
    assert code == 0, printed
    assert (await db.fetch_one("SELECT to_regclass('public.shop_pay_rail_stops') AS t"))["t"] is None

async def test_323_survives_a_real_pg_dump_and_pg_restore(db):
    import asyncpg

    from db import shop_pay_rail_stops as stops

    assert _run(_UP)[0] == 0
    await stops.stop_completes(stop_trigger="operator", reason="dumped", stopped_by="ops")
    before = await _shape(db)
    server = int((await db.fetch_one("SHOW server_version_num"))["server_version_num"]) // 10000
    bin_dir = _pg_bin(server)
    if bin_dir is None:
        pytest.skip(f"needs pg_dump and pg_restore of the server's major ({server}); set PG_BIN_DIR")
    dump, restore = os.path.join(bin_dir, "pg_dump"), os.path.join(bin_dir, "pg_restore")
    base, _, name = _url().rpartition("/")
    name = name.split("?")[0]
    dst = f"{name}_323dst"
    admin = await asyncpg.connect(f"{base}/postgres")
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.execute(f'CREATE DATABASE "{dst}"')
        blob = subprocess.run([dump, "-Fc", "--no-owner", "--no-privileges", "-t", "public.shop_pay_rail_stops",
                               f"{base}/{name}"], capture_output=True, check=True).stdout
        done = subprocess.run([restore, "--exit-on-error", "--no-owner", "--no-privileges", "-d", f"{base}/{dst}"],
                              input=blob, capture_output=True)
        assert done.returncode == 0, done.stderr.decode()[-2000:]
        conn = await asyncpg.connect(f"{base}/{dst}")
        try:
            after = {part: {r["k"]: r["v"] for r in await conn.fetch(sql)} for part, sql in _SHAPE_SQL.items()}
            assert after == before
            assert await conn.fetchval("SELECT count(*) FROM public.shop_pay_rail_stops WHERE cleared_at IS NULL") == 1
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute("INSERT INTO public.shop_pay_rail_stops (stop_id, stop_trigger, reason, stopped_by) "
                                   "VALUES ('sps_r', 'operator', 'r', 'ops')")
        finally:
            await conn.close()
        # 323 on the restored copy finds its shape and changes nothing.
        from urllib.parse import quote  # noqa: F401 - parity with _run

        lines = []
        assert _runner().run([str(_UP), "--apply"], url=f"{base}/{dst}", out=lines.append) == 0, lines
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.close()

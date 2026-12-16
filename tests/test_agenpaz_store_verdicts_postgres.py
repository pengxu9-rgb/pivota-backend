"""Migration 331 (agenpaz_store_verdicts) and the shared store budget on real Postgres.

What only Postgres shows: that 331 (the file, as its gated one-off applies it) runs twice, holds under an empty
search_path and refuses a table of another shape with nothing changed; that its CHECKs refuse a reason that is not
the store's; that the down file is one statement, refuses while a row exists or outside READ COMMITTED and drops the
empty table; that a real pg_dump and pg_restore brings the table back as it was; and that the budget holds across
INSTANCES: separate connection pools racing for one host's first sight get exactly one.

    DATABASE_URL=postgresql://postgres@localhost:5432/storecheck_test python -m pytest tests/test_agenpaz_store_verdicts_postgres.py

THIS MODULE MUST NOT IMPORT `main` (the gate runs every test_*_postgres.py in one process).
"""
from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from tests.test_a2a_rail_held_wait_close_postgres import _pg_bin

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")

_ROOT = Path(__file__).resolve().parent.parent
_UP = _ROOT / "db/migrations/331_agenpaz_store_verdicts.sql.disabled"
_DOWN = _ROOT / "db/migrations/down/331_agenpaz_store_verdicts_down.sql"
_RUNNER = _ROOT / "scripts/ops/apply_parted_migration.py"
_SAFE_DB_MARKERS = ("_test", "dialect_check")
_DROP = "DROP TABLE IF EXISTS public.agenpaz_store_verdicts"


def _url() -> str:
    return DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")


def _runner():
    import importlib.util

    spec = importlib.util.spec_from_file_location("apply_parted_migration", _RUNNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(path: Path, *, options: str = ""):
    from urllib.parse import quote

    url = _url()
    if options:
        url = f"{url}{'&' if '?' in url else '?'}options={quote(options)}"
    lines = []
    code = _runner().run([str(path), "--apply"], url=url, out=lines.append)
    return code, "\n".join(lines)


@pytest.fixture
async def db():
    from db.database import database

    dbname = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not any(m in dbname for m in _SAFE_DB_MARKERS):
        pytest.skip(f"refusing to drop tables in {dbname!r}; throwaway only")
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    try:
        await database.execute(_DROP)
        await database.execute("DELETE FROM crawl_egress_pacer WHERE bucket LIKE 'store_check:%'") \
            if await database.fetch_val("SELECT to_regclass('public.crawl_egress_pacer') IS NOT NULL") else None
        yield database
    finally:
        try:
            await database.execute(_DROP)
            if await database.fetch_val("SELECT to_regclass('public.crawl_egress_pacer') IS NOT NULL"):
                await database.execute("DELETE FROM crawl_egress_pacer WHERE bucket LIKE 'store_check:%'")
        finally:
            if not was_connected and database.is_connected:
                await database.disconnect()


_SHAPE_SQL = {
    "columns": """
        SELECT column_name AS k, concat_ws(' | ', data_type, character_maximum_length, is_nullable, column_default) AS v
          FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = 'agenpaz_store_verdicts'""",
    "constraints": """
        SELECT k.conname AS k, pg_catalog.pg_get_constraintdef(k.oid) AS v
          FROM pg_catalog.pg_constraint k
         WHERE k.conrelid = pg_catalog.to_regclass('public.agenpaz_store_verdicts')""",
}


async def _shape(db):
    return {part: {r["k"]: r["v"] for r in await db.fetch_all(sql)} for part, sql in _SHAPE_SQL.items()}


def test_331_is_hand_applied_and_never_read_by_the_boot_runner():
    from db.sql_migrations import is_hand_applied_migration, list_migration_files

    assert is_hand_applied_migration(str(_UP))
    assert _UP.name not in {Path(p).name for p in list_migration_files(str(_ROOT))}


async def test_331_runs_twice_and_holds_under_an_empty_search_path(db):
    code, printed = _run(_UP)
    assert code == 0, printed
    built = await _shape(db)
    assert set(built["columns"]) == {"store_host", "market_country", "verdict", "source", "reason", "product_ref",
                                     "checked_at"}
    code, printed = _run(_UP)
    assert code == 0, printed
    assert await _shape(db) == built
    await db.execute(_DROP)
    code, printed = _run(_UP, options="-c search_path=")
    assert code == 0, printed
    assert await _shape(db) == built


async def test_331_refuses_a_table_of_another_shape_and_changes_nothing(db):
    await db.execute("CREATE TABLE public.agenpaz_store_verdicts (store_host VARCHAR(253) PRIMARY KEY)")
    code, printed = _run(_UP)
    assert code != 0 and "331 refused" in printed, printed
    columns = await db.fetch_val("SELECT count(*) FROM information_schema.columns "
                                 "WHERE table_schema='public' AND table_name='agenpaz_store_verdicts'")
    assert columns == 1


@pytest.mark.parametrize("verdict,reason", [("negative", "timeout"), ("negative", "first_sight_passed"),
                                            ("positive", "card_not_accepted"), ("maybe", "login_required")])
async def test_the_table_refuses_a_reason_that_is_not_the_stores(db, verdict, reason):
    import asyncpg

    assert _run(_UP)[0] == 0
    with pytest.raises(asyncpg.CheckViolationError):
        await db.execute("INSERT INTO public.agenpaz_store_verdicts (store_host, market_country, verdict, source, reason)"
                         " VALUES ('shop.example', 'US', :v, 'checkout', :r)", {"v": verdict, "r": reason})


@pytest.mark.parametrize("ref,verdict,reason", [("short", "negative", "card_not_accepted"),
                                                ("0123456789abcdef", "negative", "login_required"),
                                                ("0123456789abcdef", "positive", "checkout_completed")])
async def test_an_item_row_holds_only_an_items_own_negative(db, ref, verdict, reason):
    import asyncpg

    assert _run(_UP)[0] == 0
    with pytest.raises(asyncpg.CheckViolationError):
        await db.execute("INSERT INTO public.agenpaz_store_verdicts (store_host, market_country, verdict, source, reason,"
                         " product_ref) VALUES ('shop.example', 'US', :v, 'checkout', :r, :p)",
                         {"v": verdict, "r": reason, "p": ref})


async def test_the_recorders_and_the_reader_on_the_applied_file(db):
    from db import agenpaz_store_verdicts as verdicts

    assert _run(_UP)[0] == 0
    assert await verdicts.record_negative("www.shop.example", "US", "card_not_accepted", source="first_sight",
                                          product="/products/one#1")
    assert await verdicts.standing("shop.example", "US") == verdicts.Standing()  # one item: not the store's yet
    assert await verdicts.record_negative("shop.example", "US", "card_not_accepted", source="first_sight",
                                          product="/products/one#1")
    assert await verdicts.standing("shop.example", "US") == verdicts.Standing()  # the same item again
    assert await verdicts.record_negative("shop.example", "US", "card_not_accepted", source="first_sight",
                                          product="/products/two#2")
    assert (await verdicts.standing("shop.example", "US")).negative == "card_not_accepted"
    await verdicts.record_positive("shop.example", "US", source="first_sight")
    assert (await verdicts.standing("shop.example", "US")).negative == "card_not_accepted"
    await db.execute("UPDATE public.agenpaz_store_verdicts SET checked_at = now() - interval '8 days'")
    assert await verdicts.standing("shop.example", "US") == verdicts.Standing()
    await verdicts.record_positive("shop.example", "US", source="first_sight")
    assert await verdicts.standing("shop.example", "US") == verdicts.Standing(positive=True)


def test_the_down_file_is_one_statement():
    from db.sql_migrations import split_statements

    body = "\n".join(line for line in _DOWN.read_text("utf-8").splitlines() if not line.startswith("--"))
    assert len([s for s in split_statements(body) if s.strip()]) == 1
    assert body.strip().startswith("DO $down$")


async def test_331_down_refuses_while_a_row_exists_and_drops_the_empty_table(db):
    from db import agenpaz_store_verdicts as verdicts

    assert _run(_UP)[0] == 0
    assert await verdicts.record_positive("shop.example", "US", source="checkout")
    code, printed = _run(_DOWN)
    assert code != 0 and "331 down refused" in printed
    await db.execute("DELETE FROM public.agenpaz_store_verdicts")
    code, printed = _run(_DOWN)
    assert code == 0, printed
    assert (await db.fetch_one("SELECT to_regclass('public.agenpaz_store_verdicts') AS t"))["t"] is None
    code, printed = _run(_DOWN)
    assert code == 0, "the down file on an absent table changes nothing and succeeds"


async def test_331_down_refuses_outside_read_committed(db):
    assert _run(_UP)[0] == 0
    code, printed = _run(_DOWN, options="-c default_transaction_isolation=repeatable\\ read")
    assert code != 0 and "331 down refused: run it in READ COMMITTED" in printed, printed
    assert (await db.fetch_one("SELECT to_regclass('public.agenpaz_store_verdicts') AS t"))["t"] is not None


async def test_331_survives_a_real_pg_dump_and_pg_restore(db):
    import asyncpg

    from db import agenpaz_store_verdicts as verdicts

    assert _run(_UP)[0] == 0
    assert await verdicts.record_negative("shop.example", "US", "login_required", source="checkout")
    before = await _shape(db)
    server = int((await db.fetch_one("SHOW server_version_num"))["server_version_num"]) // 10000
    bin_dir = _pg_bin(server)
    if bin_dir is None:
        pytest.skip(f"needs pg_dump and pg_restore of the server's major ({server}); set PG_BIN_DIR")
    dump, restore = os.path.join(bin_dir, "pg_dump"), os.path.join(bin_dir, "pg_restore")
    base, _, name = _url().rpartition("/")
    name = name.split("?")[0]
    dst = f"{name}_331dst"
    admin = await asyncpg.connect(f"{base}/postgres")
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.execute(f'CREATE DATABASE "{dst}"')
        blob = subprocess.run([dump, "-Fc", "--no-owner", "--no-privileges", "-t", "public.agenpaz_store_verdicts",
                               f"{base}/{name}"], capture_output=True, check=True).stdout
        done = subprocess.run([restore, "--exit-on-error", "--no-owner", "--no-privileges", "-d", f"{base}/{dst}"],
                              input=blob, capture_output=True)
        assert done.returncode == 0, done.stderr.decode()[-2000:]
        conn = await asyncpg.connect(f"{base}/{dst}")
        try:
            after = {part: {r["k"]: r["v"] for r in await conn.fetch(sql)} for part, sql in _SHAPE_SQL.items()}
            assert after == before
            assert await conn.fetchval("SELECT reason FROM public.agenpaz_store_verdicts") == "login_required"
        finally:
            await conn.close()
        lines = []
        assert _runner().run([str(_UP), "--apply"], url=f"{base}/{dst}", out=lines.append) == 0, lines
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.close()


async def test_the_budget_holds_across_instances(db):
    """Eight separate pools (eight instances) race for one host's first sight: exactly one gets it, the rest are
    refused with a Retry-After, and nothing the refused takes would have charged is left charged."""
    from databases import Database

    from db import crawl_egress_pacer
    from services.payment_orchestration import store_fetch_budget as budget

    await crawl_egress_pacer.ensure_table()
    pools = [Database(DATABASE_URL, min_size=1, max_size=1) for _ in range(8)]
    for pool in pools:
        await pool.connect()

    async def instance(pool):
        charges = [*budget._host_charges("race.example", False, 1), budget._agent_charge("agent_race", False, 1),
                   budget._first_sight_charge("race.example")]
        try:
            await budget._take(charges, db=pool)
            return None
        except budget.StoreCheckRateLimited as exc:
            return exc.retry_after

    try:
        results = await asyncio.gather(*(instance(p) for p in pools))
    finally:
        for pool in pools:
            await pool.disconnect()
    refused = [r for r in results if r is not None]
    assert results.count(None) == 1 and len(refused) == 7
    # A refused instance's transaction may have begun (its now()) before the admitted one committed: up to a second
    # more than the 600 s window, never less than the time really left.
    assert all(500 <= r <= 601 for r in refused), refused
    leases = {r["bucket"]: r["leases"] for r in await db.fetch_all(
        "SELECT bucket, leases FROM crawl_egress_pacer WHERE bucket LIKE 'store_check:%race%'")}
    assert leases == {"store_check:first:race.example": 1, "store_check:host:race.example": 1,
                      "store_check:web:race.example": 1, "store_check:agent:agent_race": 1}

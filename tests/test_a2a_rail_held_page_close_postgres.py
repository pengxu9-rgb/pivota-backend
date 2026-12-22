"""The held card page's close on Postgres: the SAME tests as tests/test_a2a_rail_held_page_close.py, and migration 341 itself.

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_dialect_check \\
        pytest tests/test_a2a_rail_held_page_close_postgres.py
"""

from __future__ import annotations

import os
import subprocess

import pytest

import db.a2a_rail_ledger as ledger
from db.database import database
from tests import test_a2a_rail_held_page_close as p
from tests.test_a2a_rail_held_page_close import *  # noqa: F401,F403 - the tests
from tests.test_a2a_rail_held_page_close import _audit, _db  # noqa: F401 - the autouse fixtures
from tests.test_a2a_rail_held_wait_close_postgres import _pg_bin

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_DBNAME = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]

pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME or m in DATABASE_URL for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)
OLD_CHECK = "a2a_rail_held_wait_close_audit_from_code_check"
PAGE_CODE = f"bound_sent:0:ask1:{p.HELD}"


async def _checks():
    return {r["conname"]: r["d"] for r in await database.fetch_all(
        "SELECT conname, pg_get_constraintdef(oid) AS d FROM pg_constraint WHERE contype = 'c' "
        "AND conrelid = to_regclass('public.a2a_rail_held_wait_close_audit')")}


async def _fresh_308():
    await database.execute(f"DROP TABLE public.{p.TABLE}")
    await p.h._apply_migration_308()


async def test_341_keeps_308_s_records_and_its_other_checks_and_applies_twice():
    await _fresh_308()
    before = await _checks()
    await p.h._insert_308(p.h._row_308())
    with pytest.raises(Exception, match=OLD_CHECK):
        await p.h._insert_308(p.h._row_308(purchase_id="ap_" + "2" * 24, from_code=PAGE_CODE, evidence_reference="r2",
                                           evidence_file_sha256="22" * 32))
    for _ in range(2):
        await p.apply_341()
        after = await _checks()
        assert {k: v for k, v in after.items() if k != ledger.HELD_PAGE_CLOSE_AUDIT_CHECK} == {
            k: v for k, v in before.items() if k != OLD_CHECK}
        assert len(after) == len(before)
    assert await p.h._records() == 1 and await ledger.held_wait_close_audit_ready() and await ledger.held_page_close_audit_ready()


async def test_341_refuses_a_table_with_another_check_on_the_code_and_changes_nothing():
    await _fresh_308()
    await database.execute(f"ALTER TABLE public.{p.TABLE} ADD CONSTRAINT ck_other CHECK (from_code <> 'x')")
    before = await _checks()
    with pytest.raises(Exception, match="341: unexpected CHECKs"):
        await p.apply_341()
    assert await _checks() == before and not await ledger.held_page_close_audit_ready()


async def test_341_down_restores_308_and_refuses_while_a_page_s_close_is_on_record():
    await _fresh_308()
    at_308 = await _checks()
    await p.apply_341()
    down = p.DOWN.read_text("utf-8")
    from tests.test_a2a_rail_decline_close import _split
    [statement] = _split(down.replace("$down$", "$fn$"))
    assert statement.startswith("DO $fn$")
    await p.h._insert_308(p.h._row_308())  # a consent wait's: no obstacle
    for _ in range(2):
        await database.execute(down)
        assert await _checks() == at_308 and not await ledger.held_page_close_audit_ready()
    await p.apply_341()
    await p.h._insert_308(p.h._row_308(purchase_id="ap_" + "2" * 24, from_code=PAGE_CODE, evidence_reference="r2",
                                       evidence_file_sha256="22" * 32))
    with pytest.raises(Exception, match="341 down refused"):
        await database.execute(down)
    assert await ledger.held_page_close_audit_ready() and await p.h._records() == 2
    await database.execute(f"DROP TABLE public.{p.TABLE}")
    await database.execute(down)  # no table: nothing to do


async def test_341_survives_a_real_pg_dump_and_pg_restore_into_an_empty_database():
    """pg_restore runs with an empty search_path: the CHECK comes back whole, with the record it guards."""
    import asyncpg

    server = int((await database.fetch_one("SHOW server_version_num"))["server_version_num"]) // 10000
    bin_dir = _pg_bin(server)
    if bin_dir is None:
        pytest.skip(f"needs pg_dump and pg_restore of the server's major ({server}); set PG_BIN_DIR")
    await p.h._insert_308(p.h._row_308(from_code=PAGE_CODE))
    base, _, name = DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://").rpartition("/")
    name = name.split("?")[0]
    copy = f"{name}_341dst"
    admin = await asyncpg.connect(f"{base}/postgres")
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{copy}"')
        await admin.execute(f'CREATE DATABASE "{copy}"')
        blob = subprocess.run([os.path.join(bin_dir, "pg_dump"), "-Fc", "--no-owner", "--no-privileges", "-t", f"public.{p.TABLE}",
                               f"{base}/{name}"], capture_output=True, check=True).stdout
        # A table's own dump leaves its trigger's function out: 308's test restores that; this one is the CHECK's.
        conn = await asyncpg.connect(f"{base}/{copy}")
        try:
            await conn.execute("CREATE FUNCTION public.prevent_a2a_rail_held_wait_close_audit_mutation() RETURNS trigger "
                               "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'append-only'; END $$")
            done = subprocess.run([os.path.join(bin_dir, "pg_restore"), "--exit-on-error", "--no-owner", "--no-privileges", "-d",
                                   f"{base}/{copy}"], input=blob, capture_output=True)
            assert done.returncode == 0, done.stderr.decode()[-2000:]
            assert await conn.fetchval(f"SELECT from_code FROM public.{p.TABLE}") == PAGE_CODE
            check = await conn.fetchval("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = $1 AND convalidated",
                                        ledger.HELD_PAGE_CLOSE_AUDIT_CHECK)
            assert check == (await _checks())[ledger.HELD_PAGE_CLOSE_AUDIT_CHECK]
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(f"INSERT INTO public.{p.TABLE} SELECT (jsonb_populate_record(t, '{{\"purchase_id\": \"ap_x\", "
                                   f"\"from_code\": \"worker_error\"}}')).* FROM public.{p.TABLE} t")
        finally:
            await conn.close()
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{copy}"')
        await admin.close()

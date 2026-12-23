"""Migration 343 (store_support_contacts) and its reader and writers on real Postgres.

What only Postgres shows: that 343 (the file, as its gated one-off applies it) runs twice, holds under an empty
search_path and refuses a table of another shape with nothing changed; that its CHECKs refuse a contact that is not
whole or of no known kind; that the down file is one statement, refuses while a row exists or outside READ COMMITTED and
drops the empty table; that a real pg_dump and pg_restore brings the table back as it was; and that the module's own
SQL runs there.

    DATABASE_URL=postgresql://postgres@localhost:5432/support_test python -m pytest tests/test_store_support_contacts_postgres.py

THIS MODULE MUST NOT IMPORT `main` (the gate runs every test_*_postgres.py in one process).
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

from tests import store_support_contact_cases as cases
from tests.test_a2a_rail_held_wait_close_postgres import _pg_bin
from tests.test_agenpaz_store_verdicts_postgres import _run, _runner, _url

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")

_UP, _DOWN = cases.UP, cases.DOWN
_SAFE_DB_MARKERS = ("_test", "dialect_check")
_DROP = "DROP TABLE IF EXISTS public.store_support_contacts"
HOST, HELP = "shop.example", "help@shop.example"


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
         WHERE table_schema = 'public' AND table_name = 'store_support_contacts'""",
    "constraints": """
        SELECT k.conname AS k, pg_catalog.pg_get_constraintdef(k.oid) AS v
          FROM pg_catalog.pg_constraint k
         WHERE k.conrelid = pg_catalog.to_regclass('public.store_support_contacts')""",
}


async def _shape(db):
    return {part: {r["k"]: r["v"] for r in await db.fetch_all(sql)} for part, sql in _SHAPE_SQL.items()}


def _contact(**change):
    from db.store_support_contacts import Contact

    return Contact(**{"email": HELP, "email_domain": "own", "email_role": "support", "email_page": "policy_contact",
                      "page_url": f"https://{HOST}/policies/contact-information", **change})


def test_343_is_hand_applied_and_never_read_by_the_boot_runner():
    from db.sql_migrations import is_hand_applied_migration, list_migration_files

    assert is_hand_applied_migration(str(_UP))
    assert _UP.name not in {Path(p).name for p in list_migration_files(str(cases.ROOT))}


async def test_343_runs_twice_and_holds_under_an_empty_search_path(db):
    code, printed = _run(_UP)
    assert code == 0, printed
    built = await _shape(db)
    assert set(built["columns"]) == set(cases.COLUMNS)
    code, printed = _run(_UP)
    assert code == 0, printed
    assert await _shape(db) == built
    await db.execute(_DROP)
    code, printed = _run(_UP, options="-c search_path=")
    assert code == 0, printed
    assert await _shape(db) == built


async def test_343_refuses_a_table_of_another_shape_and_changes_nothing(db):
    await db.execute("CREATE TABLE public.store_support_contacts (store_host VARCHAR(253) PRIMARY KEY)")
    code, printed = _run(_UP)
    assert code != 0 and "343 refused" in printed, printed
    assert set((await _shape(db))["columns"]) == {"store_host"}


@pytest.mark.parametrize("change", [
    {"store_host": "Shop.example"}, {"store_host": ""}, {"email_domain": "elsewhr"}, {"email_domain": ""},
    {"email_role": "boss"}, {"email": None}, {"email_domain": None}, {"email_role": None}, {"email_page": None},
    {"email": "not an address"}, {"page_url": "http://shop.example/contact"}, {"checked_at": None}])
async def test_the_table_refuses_a_contact_of_a_kind_never_given_out(db, change):
    import asyncpg

    assert _run(_UP)[0] == 0
    good = {"store_host": HOST, "email": HELP, "email_domain": "own", "email_role": "support", "email_page": "contact",
            "page_url": "https://shop.example/contact", "outcome": "email"}

    async def insert(values):
        checked = "NULL" if "checked_at" in change and values is not good else "now()"
        values = {k: v for k, v in values.items() if k != "checked_at"}
        await db.execute(f"INSERT INTO public.store_support_contacts ({', '.join(values)}, checked_at)"
                         f" VALUES ({', '.join(':' + k for k in values)}, {checked})", values)

    with pytest.raises(asyncpg.CheckViolationError):
        await insert({**good, **change})
    await insert(good)  # the same row without the one fault is taken


async def test_the_writers_and_the_reader_on_the_applied_file(db):
    from db import store_support_contacts as contacts

    assert _run(_UP)[0] == 0
    await contacts.save_try("WWW.Shop.example")
    assert await contacts.contact_for(HOST) is None
    assert (await contacts.tried())[HOST].outcome == "unread"
    await contacts.save_read(HOST, _contact(), outcome="email")
    got = await contacts.contact_for("www.shop.example")
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", got.pop("checked_at"))
    assert got == {"email": HELP, "page_url": f"https://{HOST}/policies/contact-information", "source": "store_page"}
    before = await cases.row(HOST)
    await contacts.save_try(HOST)
    after = await cases.row(HOST)
    assert after["checked_at"] == before["checked_at"] and after["email"] == HELP and after["outcome"] == "unread"
    await cases.age(HOST, 5, "tried_at")
    assert abs((await contacts.tried())[HOST].age_seconds - 5 * 86400) < 60
    await cases.age(HOST, 29.9, "checked_at")
    assert await contacts.contact_for(HOST) is not None
    await cases.age(HOST, 0.2, "checked_at")
    assert await contacts.contact_for(HOST) is None
    await contacts.save_read(HOST, contacts.Contact(), outcome="nothing")
    assert await contacts.contact_for(HOST) is None and (await cases.row(HOST))["email"] is None
    await contacts.save_read(HOST, _contact(), outcome="email")
    await db.execute("UPDATE public.store_support_contacts SET withheld_at = now()")
    await contacts.save_read(HOST, _contact(), outcome="email")
    assert await contacts.contact_for(HOST) is None


async def test_the_stores_with_an_order_are_the_completed_purchases(db):
    from jobs import store_support_contact_refresh as job

    rails = ("a2a_rail_purchases", "reap_agentic_purchases")
    missing = [r for r in rails if await db.fetch_val(f"SELECT to_regclass('public.{r}') IS NULL")]
    if missing != list(rails):
        # The real tables, from this gate's own schema: the statement must run on them.
        assert missing == [] and isinstance(await job._ordered_at(), list)
        return
    try:
        for rail in rails:
            await db.execute(f"CREATE TABLE public.{rail} (merchant_domain TEXT, state TEXT)")
        for rail, store, state in ((rails[0], HOST, "completed"), (rails[0], HOST, "completed"), (rails[0], "a.example", "failed"),
                                   (rails[0], None, "completed"), (rails[1], HOST, "completed"), (rails[1], "b.example", "processing"),
                                   (rails[1], "second.example", "completed")):
            await db.execute(f"INSERT INTO public.{rail} VALUES (:d, :s)", {"d": store, "s": state})
        assert sorted(await job._ordered_at()) == ["second.example", HOST]
    finally:
        for rail in rails:
            await db.execute(f"DROP TABLE IF EXISTS public.{rail}")


def test_the_down_file_is_one_statement():
    from db.sql_migrations import split_statements

    body = "\n".join(line for line in _DOWN.read_text("utf-8").splitlines() if not line.startswith("--"))
    assert len([s for s in split_statements(body) if s.strip()]) == 1
    assert body.strip().startswith("DO $down$")


async def test_343_down_refuses_while_a_row_exists_and_drops_the_empty_table(db):
    from db import store_support_contacts as contacts

    assert _run(_UP)[0] == 0
    await contacts.save_try(HOST)
    code, printed = _run(_DOWN)
    assert code != 0 and "343 down refused" in printed
    assert await cases.row(HOST) is not None
    await db.execute("DELETE FROM public.store_support_contacts")
    code, printed = _run(_DOWN)
    assert code == 0, printed
    assert await db.fetch_val("SELECT to_regclass('public.store_support_contacts') IS NULL")
    code, printed = _run(_DOWN)
    assert code == 0, "the down file on an absent table changes nothing and succeeds"


async def test_343_down_refuses_outside_read_committed(db):
    assert _run(_UP)[0] == 0
    code, printed = _run(_DOWN, options="-c default_transaction_isolation=repeatable\\ read")
    assert code != 0 and "343 down refused: run it in READ COMMITTED" in printed, printed
    assert await db.fetch_val("SELECT to_regclass('public.store_support_contacts') IS NOT NULL")


async def test_343_survives_a_real_pg_dump_and_pg_restore(db):
    import asyncpg

    from db import store_support_contacts as contacts

    assert _run(_UP)[0] == 0
    await contacts.save_read(HOST, _contact(), outcome="email")
    before = await _shape(db)
    server = int((await db.fetch_one("SHOW server_version_num"))["server_version_num"]) // 10000
    bin_dir = _pg_bin(server)
    if bin_dir is None:
        pytest.skip(f"needs pg_dump and pg_restore of the server's major ({server}); set PG_BIN_DIR")
    dump, restore = os.path.join(bin_dir, "pg_dump"), os.path.join(bin_dir, "pg_restore")
    base, _, name = _url().rpartition("/")
    name = name.split("?")[0]
    dst = f"{name}_343dst"
    admin = await asyncpg.connect(f"{base}/postgres")
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.execute(f'CREATE DATABASE "{dst}"')
        blob = subprocess.run([dump, "-Fc", "--no-owner", "--no-privileges", "-t", "public.store_support_contacts",
                               f"{base}/{name}"], capture_output=True, check=True).stdout
        done = subprocess.run([restore, "--exit-on-error", "--no-owner", "--no-privileges", "-d", f"{base}/{dst}"],
                              input=blob, capture_output=True)
        assert done.returncode == 0, done.stderr.decode()[-2000:]
        conn = await asyncpg.connect(f"{base}/{dst}")
        try:
            after = {part: {r["k"]: r["v"] for r in await conn.fetch(sql)} for part, sql in _SHAPE_SQL.items()}
            assert after == before
            assert await conn.fetchval("SELECT email FROM public.store_support_contacts") == HELP
        finally:
            await conn.close()
        lines = []
        assert _runner().run([str(_UP), "--apply"], url=f"{base}/{dst}", out=lines.append) == 0, lines
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.close()

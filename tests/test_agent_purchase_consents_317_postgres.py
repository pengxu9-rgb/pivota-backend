"""Migration 317 (the consent table admits the Shop Pay rail and its `wallet_sign_in` step) on real Postgres.

What only Postgres shows: that 317 (the file, as its gated one-off applies it, part by part) and the boot heal
(db/agent_purchase_consents, with SHOP_PAY_RAIL_SCHEMA_ENABLED on) build the SAME constraints, from a 293 table with
rows in it; that the heal changes nothing with that flag off; that the file holds under an empty search_path and runs
twice; that the down file refuses while any Shop Pay consent exists, refuses outside READ COMMITTED, and restores 293's
lists once none does, also under a plain `psql -f` with no flags; and that a real pg_dump and pg_restore brings both
CHECKs back printed exactly as the heal compares them.

    DATABASE_URL=postgresql://postgres@localhost:5432/shoppay317_test_dialect_check \\
        python -m pytest tests/test_agent_purchase_consents_317_postgres.py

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
_UP = _ROOT / "db/migrations/317_agent_purchase_consents_shop_pay.sql.disabled"
_DOWN = _ROOT / "db/migrations/down/317_agent_purchase_consents_shop_pay_down.sql"
_RUNNER = _ROOT / "scripts/ops/apply_parted_migration.py"
_SAFE_DB_MARKERS = ("_test", "dialect_check")
_DROP = "DROP TABLE IF EXISTS public.agent_purchase_consents"

_INSERT = """
    INSERT INTO public.agent_purchase_consents (id, rail, rail_purchase_id, agent_id, step, approval_epoch, terms_version,
        privacy_version, terms_url, privacy_url, evidence, offer_issued_at)
    VALUES (:id, :rail, :rid, 'agent_317_pg', :step, 0, 't1', 'p1', 'https://legal.example/terms',
        'https://legal.example/privacy', 'link_holder_on_pivota_page', now())
"""


def _url() -> str:
    return DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")


def _ddl_293() -> str:
    """The table as 289 + 293 left it: the module's CREATE with 289's rail list and 293's step list, in their spelling."""
    import db.agent_purchase_consents as consents

    ddl = consents._CREATE_TABLE_PG
    assert ddl.count(consents._STEP_CHECK) == 1 and ddl.count(consents._RAIL_CHECK) == 1
    return ddl.replace(consents._STEP_CHECK, consents._STEP_CHECK_293).replace(consents._RAIL_CHECK, consents._RAIL_CHECK_289)


async def _table_293(db, *, rows: bool = True):
    import db.agent_purchase_consents as consents

    await db.execute(_ddl_293())
    await db.execute(consents._CREATE_UNIQUE_INDEX)
    if rows:
        for i, (rail, step) in enumerate((("reap", "approval"), ("a2a", "card_binding"), ("a2a", "shipping_address"))):
            await db.execute(_INSERT, {"id": f"c317_{i}", "rail": rail, "rid": f"rid_317_{i}", "step": step})


def _runner():
    import importlib.util

    spec = importlib.util.spec_from_file_location("apply_parted_migration", _RUNNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(path: Path, *, options: str = ""):
    """A file as its kit applies it: scripts/ops/apply_parted_migration.py --apply, part by part."""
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
        await _table_293(database)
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
         WHERE table_schema = 'public' AND table_name = 'agent_purchase_consents'""",
    "indexes": """
        SELECT indexname AS k, indexdef AS v FROM pg_catalog.pg_indexes
         WHERE schemaname = 'public' AND tablename = 'agent_purchase_consents'""",
    "constraints": """
        SELECT k.conname AS k, pg_catalog.pg_get_constraintdef(k.oid) || ' | ' || k.convalidated AS v
          FROM pg_catalog.pg_constraint k
         WHERE k.conrelid = pg_catalog.to_regclass('public.agent_purchase_consents')""",
}


async def _shape(db):
    return {part: {r["k"]: r["v"] for r in await db.fetch_all(sql)} for part, sql in _SHAPE_SQL.items()}


async def _count(db) -> int:
    return (await db.fetch_one("SELECT COUNT(*) AS n FROM public.agent_purchase_consents"))["n"]


# ── the file and the heal ────────────────────────────────────────────────────────────────────────


async def test_317_and_the_boot_heal_build_the_same_table(db):
    import db.agent_purchase_consents as consents

    narrow = await _shape(db)
    code, printed = _run(_UP)
    assert code == 0, printed
    migrated = await _shape(db)
    assert migrated != narrow
    # The heal's guards compare with exactly what PostgreSQL prints for the migrated CHECKs, both validated.
    assert migrated["constraints"]["ck_agent_purchase_consents_rail"] == consents._RAIL_CHECK_PG_DEF + " | true"
    assert migrated["constraints"]["ck_agent_purchase_consents_step"] == consents._STEP_CHECK_PG_DEF + " | true"
    assert await _count(db) == 3

    # The heal, from the same 293 table with rows: the same shape, the rows kept, and a second boot a no-op.
    await db.execute(_DROP)
    await _table_293(db)
    await consents.ensure_agent_purchase_consents_schema()
    assert await _shape(db) == migrated and await _count(db) == 3
    await consents.ensure_agent_purchase_consents_schema()
    assert await _shape(db) == migrated
    # A new database: the module's CREATE alone is the same table.
    await db.execute(_DROP)
    await consents.ensure_agent_purchase_consents_schema()
    assert await _shape(db) == migrated
    # And from 289's table (no shipping step yet): 293's heal, then 317's.
    await db.execute(_DROP)
    await db.execute(_ddl_293().replace(consents._STEP_CHECK_293, consents._STEP_CHECK_289))
    await db.execute(consents._CREATE_UNIQUE_INDEX)
    await consents.ensure_agent_purchase_consents_schema()
    assert await _shape(db) == migrated


async def test_with_the_rails_table_flag_off_the_heal_leaves_293s_lists(db, monkeypatch):
    import db.agent_purchase_consents as consents

    narrow = await _shape(db)
    monkeypatch.delenv("SHOP_PAY_RAIL_SCHEMA_ENABLED")
    await consents.ensure_agent_purchase_consents_schema()
    assert await _shape(db) == narrow
    # ... and an applied 317 is never narrowed back by it (293's heal only looks for 'shipping_address').
    code, printed = _run(_UP)
    assert code == 0, printed
    wide = await _shape(db)
    await consents.ensure_agent_purchase_consents_schema()
    assert await _shape(db) == wide


async def test_317_runs_twice_and_holds_under_an_empty_search_path(db):
    code, printed = _run(_UP)
    assert code == 0, printed
    wide = await _shape(db)
    code, printed = _run(_UP)
    assert code == 0, printed
    assert await _shape(db) == wide
    await db.execute(_DROP)
    await _table_293(db)
    code, printed = _run(_UP, options="-c search_path=")
    assert code == 0, printed
    assert await _shape(db) == wide


@pytest.fixture
async def ddl_seen(db):
    """Every DDL command on agent_purchase_consents (or an index or constraint on it), on any connection, through an
    event trigger, as tests/test_shop_pay_rail_schema_flag_postgres.py sees 316's."""
    import uuid

    tag = uuid.uuid4().hex[:10]
    seen, fn, trigger = f"public.ddl_seen_{tag}", f"public.ddl_record_{tag}", f"ddl_record_{tag}"
    await db.execute(f"CREATE TABLE {seen} (tag text, ident text)")
    await db.execute(
        f"CREATE FUNCTION {fn}() RETURNS event_trigger LANGUAGE plpgsql AS $f$ DECLARE r record; BEGIN "
        f"FOR r IN SELECT * FROM pg_event_trigger_ddl_commands() LOOP "
        f"INSERT INTO {seen} VALUES (r.command_tag, coalesce(r.object_identity, '')); END LOOP; END $f$")
    await db.execute(f"CREATE EVENT TRIGGER {trigger} ON ddl_command_end EXECUTE FUNCTION {fn}()")

    async def ours():
        rows = await db.fetch_all(f"SELECT tag, ident FROM {seen} WHERE ident LIKE '%agent_purchase_consents%'")
        await db.execute(f"DELETE FROM {seen}")
        return sorted((r["tag"], r["ident"]) for r in rows)

    try:
        yield ours
    finally:
        await db.execute(f"DROP EVENT TRIGGER IF EXISTS {trigger}")
        await db.execute(f"DROP FUNCTION IF EXISTS {fn}()")
        await db.execute(f"DROP TABLE IF EXISTS {seen}")


async def test_production_never_applies_317_at_boot_and_refuses_shop_pay_consents_until_its_kit_does(
        db, ddl_seen, monkeypatch, caplog):
    """The flag on before the kit has applied 317: production's boot issues no DDL on the table, logs one ERROR, and
    the rail is offered no consent; a write of one is refused by the CHECK. Off production the same boot heals it
    (the positive control: the recorder sees the heal's DDL)."""
    import logging

    import db.agent_purchase_consents as consents

    narrow = await _shape(db)
    monkeypatch.setenv("PIVOTA_ENV", "production")
    with caplog.at_level(logging.ERROR, logger="db.agent_purchase_consents"):
        await consents.ensure_agent_purchase_consents_schema()
        await consents.ensure_agent_purchase_consents_schema()
    assert await ddl_seen() == []
    assert await _shape(db) == narrow
    errors = [r for r in caplog.records if r.levelno == logging.ERROR and "317" in r.getMessage()]
    assert len(errors) == 2, [r.getMessage() for r in caplog.records]  # one per boot
    assert await consents.shop_pay_consents_schema_ready() is False
    assert await consents.rail_purchase_for_agent("shop_pay", "sp_" + "a" * 24, "agent_317_pg") is None
    with pytest.raises(Exception):
        await db.execute(_INSERT, {"id": "c317_prod", "rail": "shop_pay", "rid": "sp_317_prod", "step": "wallet_sign_in"})
    assert await _count(db) == 3

    # Off production, the same boot heals it: the recorder does see DDL.
    monkeypatch.setenv("PIVOTA_ENV", "staging")
    await consents.ensure_agent_purchase_consents_schema()
    assert ("ALTER TABLE", "public.agent_purchase_consents") in await ddl_seen()
    assert await consents.shop_pay_consents_schema_ready() is True

    # Once it is in place (here by the heal; in production by the kit), production's boot reads it, quietly.
    monkeypatch.setenv("PIVOTA_ENV", "production")
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="db.agent_purchase_consents"):
        await consents.ensure_agent_purchase_consents_schema()
    assert await ddl_seen() == []
    assert not [r for r in caplog.records if r.levelno == logging.ERROR]
    await db.execute(_INSERT, {"id": "c317_prod", "rail": "shop_pay", "rid": "sp_317_prod", "step": "wallet_sign_in"})


async def test_317_applied_but_not_yet_validated_already_admits_the_rails_consents(db, monkeypatch):
    """The kit's first part alone (NOT VALID): the CHECKs already admit new rows, so the rail is ready."""
    import db.agent_purchase_consents as consents

    monkeypatch.setenv("PIVOTA_ENV", "production")
    for name in ("rail", "step"):
        await db.execute(f"ALTER TABLE agent_purchase_consents DROP CONSTRAINT ck_agent_purchase_consents_{name}")
    await db.execute(f"ALTER TABLE agent_purchase_consents ADD CONSTRAINT ck_agent_purchase_consents_rail "
                     f"CHECK ({consents._RAIL_CHECK}) NOT VALID")
    await db.execute(f"ALTER TABLE agent_purchase_consents ADD CONSTRAINT ck_agent_purchase_consents_step "
                     f"CHECK ({consents._STEP_CHECK}) NOT VALID")
    assert await consents.shop_pay_consents_schema_ready() is True


async def test_one_of_317s_two_checks_alone_is_not_ready(db, monkeypatch):
    """Either list widened without the other (a part that stopped half-way, or a hand edit) is not 317: the rail
    would be admitted with no step for it, or the step with no rail."""
    import db.agent_purchase_consents as consents

    for name, check in (("rail", consents._RAIL_CHECK), ("step", consents._STEP_CHECK)):
        await db.execute(_DROP)
        await _table_293(db, rows=False)
        await db.execute(f"ALTER TABLE agent_purchase_consents DROP CONSTRAINT ck_agent_purchase_consents_{name}")
        await db.execute(f"ALTER TABLE agent_purchase_consents ADD CONSTRAINT ck_agent_purchase_consents_{name} "
                         f"CHECK ({check})")
        assert await consents.shop_pay_consents_schema_ready() is False, name


async def test_the_readiness_read_gives_up_on_a_held_lock_and_answers_not_ready(db):
    """A boot (or a consent call) never waits behind the kit's own ALTER: under the heal lock_timeout it answers
    not ready (fail closed)."""
    import asyncio

    import asyncpg

    import db.agent_purchase_consents as consents

    holder = await asyncpg.connect(_url())
    try:
        await holder.execute("BEGIN; LOCK TABLE public.agent_purchase_consents IN ACCESS EXCLUSIVE MODE")
        assert await asyncio.wait_for(consents.shop_pay_consents_schema_ready(), timeout=5) is False
    finally:
        await holder.close()


def test_317_is_hand_applied_in_parts_and_never_read_by_the_boot_runner():
    from db.sql_migrations import is_hand_applied_migration, list_migration_files, split_parts

    assert is_hand_applied_migration(str(_UP))
    assert not [f for f in list_migration_files() if "317_" in os.path.basename(f)]
    parts = split_parts(_UP.read_text("utf-8"))
    assert [(name, mode) for name, mode, _ in parts] == [("1-checks", "transaction"), ("2-validate", "transaction")]
    _, _, checks = parts[0]
    assert checks[0] == "SET LOCAL lock_timeout = '500ms'" and checks[2].count(") NOT VALID;") == 2
    assert all("VALIDATE" not in st for st in checks)
    assert [st for st in parts[1][2] if "VALIDATE" in st] == [
        "ALTER TABLE public.agent_purchase_consents VALIDATE CONSTRAINT ck_agent_purchase_consents_rail",
        "ALTER TABLE public.agent_purchase_consents VALIDATE CONSTRAINT ck_agent_purchase_consents_step"]
    down = split_parts(_DOWN.read_text("utf-8"))
    assert [(name, mode, len(sts)) for name, mode, sts in down] == [("1-down", "transaction", 1)]


async def test_after_317_a_shop_pay_sign_in_consent_is_admitted_and_nothing_else_new_is(db):
    with pytest.raises(Exception, match="ck_agent_purchase_consents_rail"):
        await db.execute(_INSERT, {"id": "c317_sp", "rail": "shop_pay", "rid": "sp_317", "step": "wallet_sign_in"})
    code, printed = _run(_UP)
    assert code == 0, printed
    await db.execute(_INSERT, {"id": "c317_sp", "rail": "shop_pay", "rid": "sp_317", "step": "wallet_sign_in"})
    for rail, step, name in (("shop", "wallet_sign_in", "rail"), ("shop_pay", "wallet", "step")):
        with pytest.raises(Exception, match=f"ck_agent_purchase_consents_{name}"):
            await db.execute(_INSERT, {"id": f"c317_{rail}_{step}", "rail": rail, "rid": "sp_317x", "step": step})
    # Under an empty search_path (pg_restore's, a writer's with temp tables shadowing): the CHECKs call nothing.
    async with db.transaction():
        await db.execute("SET LOCAL search_path = ''")
        await db.execute(_INSERT, {"id": "c317_sp2", "rail": "shop_pay", "rid": "sp_317b", "step": "wallet_sign_in"})
    assert await _count(db) == 5


# ── the down file ────────────────────────────────────────────────────────────────────────────────


async def test_317_down_refuses_while_a_shop_pay_consent_exists_and_restores_293_once_none_does(db):
    narrow = await _shape(db)
    code, printed = _run(_UP)
    assert code == 0, printed
    wide = await _shape(db)
    await db.execute(_INSERT, {"id": "c317_sp", "rail": "shop_pay", "rid": "sp_317", "step": "wallet_sign_in"})
    code, printed = _run(_DOWN)
    assert code == 1 and "317 down refused: public.agent_purchase_consents holds Shop Pay consents" in printed, printed
    assert await _shape(db) == wide
    await db.execute("UPDATE public.agent_purchase_consents SET rail = 'a2a' WHERE id = 'c317_sp'")
    code, printed = _run(_DOWN)
    assert code == 1 and "holds wallet_sign_in consents" in printed, printed
    assert await _shape(db) == wide
    # Outside READ COMMITTED: refused before it looks.
    await db.execute("DELETE FROM public.agent_purchase_consents WHERE id = 'c317_sp'")
    code, printed = _run(_DOWN, options="-c default_transaction_isolation=repeatable\\ read")
    assert code == 1 and "run it under READ COMMITTED" in printed, printed
    assert await _shape(db) == wide

    code, printed = _run(_DOWN)
    assert code == 0, printed
    assert await _count(db) == 3
    # 293's lists in 293's spelling: what a fresh 293 table prints.
    restored = await _shape(db)
    await db.execute(_DROP)
    await _table_293(db, rows=False)
    assert await _shape(db) == restored == narrow


async def test_317_down_under_a_plain_psql_f_with_no_flags_narrows_nothing_after_a_refusal(db):
    import shutil

    code, printed = _run(_UP)
    assert code == 0, printed
    wide = await _shape(db)
    await db.execute(_INSERT, {"id": "c317_sp", "rail": "shop_pay", "rid": "sp_317", "step": "wallet_sign_in"})
    server = int((await db.fetch_one("SHOW server_version_num"))["server_version_num"]) // 10000
    bin_dir = _pg_bin(server)
    psql = os.path.join(bin_dir, "psql") if bin_dir else shutil.which("psql")
    if not psql:
        pytest.skip("needs psql")
    done = subprocess.run([psql, "-X", "-f", str(_DOWN), _url()], capture_output=True, text=True)
    assert "317 down refused" in done.stderr, done.stderr
    assert await _shape(db) == wide and await _count(db) == 4


# ── a real dump and restore ──────────────────────────────────────────────────────────────────────


async def test_317_survives_a_real_pg_dump_and_pg_restore(db):
    import asyncpg

    import db.agent_purchase_consents as consents

    code, printed = _run(_UP)
    assert code == 0, printed
    await db.execute(_INSERT, {"id": "c317_sp", "rail": "shop_pay", "rid": "sp_317", "step": "wallet_sign_in"})
    before = await _shape(db)
    server = int((await db.fetch_one("SHOW server_version_num"))["server_version_num"]) // 10000
    bin_dir = _pg_bin(server)
    if bin_dir is None:
        pytest.skip(f"needs pg_dump and pg_restore of the server's major ({server}); set PG_BIN_DIR")
    dump, restore = os.path.join(bin_dir, "pg_dump"), os.path.join(bin_dir, "pg_restore")
    base, _, name = _url().rpartition("/")
    name = name.split("?")[0]
    dst = f"{name}_317dst"
    admin = await asyncpg.connect(f"{base}/postgres")
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.execute(f'CREATE DATABASE "{dst}"')
        blob = subprocess.run([dump, "-Fc", "--no-owner", "--no-privileges", "-t", "public.agent_purchase_consents",
                               f"{base}/{name}"], capture_output=True, check=True).stdout
        done = subprocess.run([restore, "--exit-on-error", "--no-owner", "--no-privileges", "-d", f"{base}/{dst}"],
                              input=blob, capture_output=True)
        assert done.returncode == 0, done.stderr.decode()[-2000:]
        conn = await asyncpg.connect(f"{base}/{dst}")
        try:
            after = {part: {r["k"]: r["v"] for r in await conn.fetch(sql)} for part, sql in _SHAPE_SQL.items()}
            assert after == before
            assert await conn.fetchval("SELECT COUNT(*) FROM public.agent_purchase_consents") == 4
            # The heal's guards find nothing to do on the restored copy (its text is the one they compare with).
            for needed, _ddl in consents._HEAL_317:
                assert await conn.fetchval(f"SELECT {needed}") is False, needed
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(
                    "INSERT INTO public.agent_purchase_consents (id, rail, rail_purchase_id, agent_id, step, "
                    "terms_version, privacy_version, terms_url, privacy_url, evidence, offer_issued_at) VALUES "
                    "('x', 'shop_pay', 'sp_x', 'a', 'bogus', 't', 'p', 'u', 'u', 'link_holder_on_pivota_page', now())")
        finally:
            await conn.close()
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.close()

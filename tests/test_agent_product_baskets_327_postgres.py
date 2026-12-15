"""Migration 327 (the basket ledger, ADR-035 D7) as its kit applies it, on a throwaway PostgreSQL database: part by
part through scripts/ops/apply_parted_migration.py, twice; the down file refuses while any of its three tables holds a
row and drops them once all are empty; and a real pg_dump + pg_restore of the tables brings back the same columns,
constraints, indexes and rows, with every CHECK still enforced on the restored copy."""

import os
import subprocess
from pathlib import Path

import pytest

from tests.test_a2a_rail_held_wait_close_postgres import _pg_bin

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")

_ROOT = Path(__file__).resolve().parent.parent
_UP = _ROOT / "db/migrations/327_agent_product_baskets.sql.disabled"
_DOWN = _ROOT / "db/migrations/down/327_agent_product_baskets_down.sql"
_RUNNER = _ROOT / "scripts/ops/apply_parted_migration.py"
_SAFE_DB_MARKERS = ("_test", "dialect_check")
_TABLES = ("agent_product_baskets", "agent_product_basket_proofs", "agent_product_basket_stores")
_DROP = ("DROP TABLE IF EXISTS public.agent_product_basket_stores, public.agent_product_basket_proofs, "
         "public.agent_product_baskets")
_IN = "('agent_product_baskets', 'agent_product_basket_proofs', 'agent_product_basket_stores')"
_BSK = "bsk_" + "a" * 24

_ROWS = [
    f"""INSERT INTO public.agent_product_baskets (basket_id, agent_id, agent_user_ref_hash, client_reference,
        gateway_user_ref, phase, version, store_count, data, approved_at, line_set_digest, display_hash,
        total_limit_minor, consent_version, approval_expires_at, created_at, updated_at, expires_at)
        VALUES ('{_BSK}', 'agent_327_pg', repeat('b', 64), 'ref-327', 'usr_fixtureFixture01', 'placing', 5, 2,
        '{{"lines": []}}', 1200, repeat('c', 64), repeat('d', 64), 4160, 'agenpaz-basket-v1', 3000, 1000, 1300, 90000)""",
    f"""INSERT INTO public.agent_product_basket_proofs (presence_ref, basket_id, store_no, kind, limit_minor, created_at)
        VALUES ('vpk_basket_whole', '{_BSK}', 0, 'card_passkey', 4160, 1200),
               ('vpk_store_one_again', '{_BSK}', 1, 'card_passkey', 2240, 1250)""",
    f"""INSERT INTO public.agent_product_basket_stores (basket_id, store_no, merchant_domain, state, version, limit_minor,
        limit_approved_at, idempotency_key, purchase_id, reason, asked_minor, limit_presence_ref, updated_at) VALUES
        ('{_BSK}', 1, 'goods.example', 'placed', 4, 2240, 1250, 'bpk_' || repeat('1', 36), 'ap_' || repeat('1', 24),
         NULL, NULL, 'vpk_store_one_again', 1300),
        ('{_BSK}', 2, 'shop.example', 'paused', 4, 1920, 1200, 'bpk_' || repeat('2', 36), 'ap_' || repeat('2', 24),
         'over_limit', 2110, 'vpk_basket_whole', 1300)""",
]
# Rows the code never writes; each must be refused (on the source and on the restored copy).
_BAD = [
    "UPDATE public.agent_product_basket_stores SET asked_minor = 1900 WHERE store_no = 2",   # an ask not above its limit
    "UPDATE public.agent_product_basket_stores SET asked_minor = NULL WHERE store_no = 2",   # a pause without its ask
    "UPDATE public.agent_product_basket_stores SET asked_minor = 3000 WHERE store_no = 1",   # an ask on a placed store
    "UPDATE public.agent_product_baskets SET display_hash = NULL",                           # half an approval
    "UPDATE public.agent_product_basket_stores SET limit_presence_ref = NULL WHERE store_no = 2",  # a limit, no proof
    "UPDATE public.agent_product_basket_stores SET limit_presence_ref = 'vpk_not_written' WHERE store_no = 2",
    "INSERT INTO public.agent_product_basket_proofs (presence_ref, basket_id, store_no, kind, limit_minor, created_at) "
    f"VALUES ('vpk_basket_whole', '{_BSK}', 2, 'card_passkey', 1, 1)",                         # one proof twice
    "INSERT INTO public.agent_product_basket_proofs (presence_ref, basket_id, store_no, kind, limit_minor, created_at) "
    f"VALUES ('vpk_second_whole', '{_BSK}', 0, 'card_passkey', 1, 1)",                         # two basket approvals
    "INSERT INTO public.agent_product_basket_proofs (presence_ref, basket_id, store_no, kind, limit_minor, created_at) "
    f"VALUES ('vpk_partner_signed', '{_BSK}', 1, 'partner_signed', 1, 1)",                    # a kind not admitted
    "INSERT INTO public.agent_product_basket_proofs (presence_ref, basket_id, store_no, kind, limit_minor, created_at) "
    f"VALUES ('own_passkey_0001', '{_BSK}', 1, 'site_passkey', 1, 1)",                        # a passkey of our own
]

_SHAPE_SQL = {
    "columns": """
        SELECT table_name || '.' || column_name AS k,
               concat_ws(' | ', data_type, character_maximum_length, is_nullable, column_default) AS v
          FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name IN """ + _IN + """""",
    "indexes": """
        SELECT indexname AS k, indexdef AS v FROM pg_catalog.pg_indexes
         WHERE schemaname = 'public' AND tablename IN """ + _IN + """""",
    "constraints": """
        SELECT k.conrelid::regclass::text || ' ' || pg_catalog.pg_get_constraintdef(k.oid) AS k,
               k.contype::text || ' | ' || k.convalidated AS v
          FROM pg_catalog.pg_constraint k
         WHERE k.conrelid IN (pg_catalog.to_regclass('public.agent_product_baskets'),
                              pg_catalog.to_regclass('public.agent_product_basket_proofs'),
                              pg_catalog.to_regclass('public.agent_product_basket_stores'))""",
    "rows": """
        SELECT 'all' AS k, md5(string_agg(t, '|' ORDER BY t)) AS v FROM (
            SELECT b::text AS t FROM public.agent_product_baskets b
            UNION ALL SELECT p::text FROM public.agent_product_basket_proofs p
            UNION ALL SELECT s::text FROM public.agent_product_basket_stores s) x""",
}


def _url() -> str:
    return DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")


def _run(path: Path):
    """A file as its kit applies it: scripts/ops/apply_parted_migration.py --apply, part by part."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("apply_parted_migration", _RUNNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    lines = []
    code = module.run([str(path), "--apply"], url=_url(), out=lines.append)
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
        yield database
    finally:
        try:
            await database.execute(_DROP)
        finally:
            if not was_connected and database.is_connected:
                await database.disconnect()


async def _shape(conn_fetch):
    return {part: {r["k"]: r["v"] for r in await conn_fetch(sql)} for part, sql in _SHAPE_SQL.items()}


async def test_327_applies_twice_and_its_down_refuses_until_both_tables_are_empty(db):
    for _ in range(2):
        code, printed = _run(_UP)
        assert code == 0, printed
    for sql in _ROWS:
        await db.execute(sql)
    code, printed = _run(_DOWN)
    assert code != 0 and "327 down refused: agent_product_basket_stores is not empty" in printed, printed
    await db.execute("DELETE FROM public.agent_product_basket_stores")
    code, printed = _run(_DOWN)
    assert code != 0 and "327 down refused: agent_product_basket_proofs is not empty" in printed, printed
    await db.execute("DELETE FROM public.agent_product_basket_proofs")
    code, printed = _run(_DOWN)
    assert code != 0 and "327 down refused: agent_product_baskets is not empty" in printed, printed
    assert await db.fetch_val("SELECT count(*) FROM public.agent_product_baskets") == 1, "a refusal drops nothing"
    await db.execute("DELETE FROM public.agent_product_baskets")
    for _ in range(2):
        code, printed = _run(_DOWN)
        assert code == 0, printed
    assert await db.fetch_val("SELECT to_regclass('public.agent_product_baskets') IS NULL") is True


async def test_327_survives_a_real_pg_dump_and_pg_restore(db):
    import asyncpg

    code, printed = _run(_UP)
    assert code == 0, printed
    for sql in _ROWS:
        await db.execute(sql)
    for bad in _BAD:
        with pytest.raises(Exception):
            await db.execute(bad)
    before = await _shape(db.fetch_all)
    assert len(before["constraints"]) >= 19 and before["rows"]["all"]
    server = int((await db.fetch_one("SHOW server_version_num"))["server_version_num"]) // 10000
    bin_dir = _pg_bin(server)
    if bin_dir is None:
        pytest.skip(f"needs pg_dump and pg_restore of the server's major ({server}); set PG_BIN_DIR")
    dump, restore = os.path.join(bin_dir, "pg_dump"), os.path.join(bin_dir, "pg_restore")
    base, _, name = _url().rpartition("/")
    name = name.split("?")[0]
    dst = f"{name}_327dst"
    admin = await asyncpg.connect(f"{base}/postgres")
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.execute(f'CREATE DATABASE "{dst}"')
        blob = subprocess.run([dump, "-Fc", "--no-owner", "--no-privileges", *[f"--table=public.{t}" for t in _TABLES],
                               f"{base}/{name}"], capture_output=True, check=True).stdout
        done = subprocess.run([restore, "--exit-on-error", "--no-owner", "--no-privileges", "-d", f"{base}/{dst}"],
                              input=blob, capture_output=True)
        assert done.returncode == 0, done.stderr.decode()[-2000:]
        conn = await asyncpg.connect(f"{base}/{dst}")
        try:
            assert await _shape(conn.fetch) == before
            for bad in _BAD:
                with pytest.raises(asyncpg.IntegrityConstraintViolationError):
                    await conn.execute(bad)
        finally:
            await conn.close()
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.close()

"""Migration 312 (the sandbox provision service's tables), on Postgres.

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_dialect_check \\
        pytest tests/test_sandbox_provision_tables_migration_postgres.py

Each test runs against a throwaway database of its own (made from DATABASE_URL's server, dropped after), so the
files are applied exactly as the gated one-off applies them: the whole file, one simple-query batch, no runner.
Design: the portal -> sandbox provisioning design (2026-12-10).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_DBNAME = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]

pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME or m in DATABASE_URL for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)

_REPO = Path(__file__).resolve().parents[1]
UP_A = _REPO / "db/migrations/312_sandbox_provision_tables.sql"
DOWN_A = _REPO / "db/migrations/down/312_sandbox_provision_tables_down.sql"

AGENT = "agent_" + "a1" * 8
AGENT2 = "agent_" + "b2" * 8
OWNER = "c3" * 32
JTI = "jti_" + "d4" * 10
FP_A = "1a" * 32  # request fingerprints: sha256 hex of the op and its arguments
FP_B = "2b" * 32
_IDEM = ("INSERT INTO public.provision_idempotency (owner_ref, op, idempotency_key, agent_id, key_id, request_sha256) "
         "VALUES ($1, $2, $3, $4, $5, $6)")


def _dsn(name: str) -> str:
    base = DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://").rsplit("/", 1)[0]
    return f"{base}/{name}"


@pytest.fixture
async def db():
    """A fresh, empty database; dropped after the test, whatever happened."""
    import asyncpg

    name = f"{_DBNAME}_prov_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(_dsn("postgres"))
    await admin.execute(f'CREATE DATABASE "{name}"')
    conn = await asyncpg.connect(_dsn(name))
    try:
        yield conn, name
    finally:
        await conn.close()
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()


async def _apply(conn, *files):
    for f in files:
        await conn.execute(f.read_text("utf-8"))


def _pg_bin(major: int):
    """pg_dump/pg_restore/psql of the SERVER's major (as tests/test_a2a_rail_held_wait_close_postgres._pg_bin)."""
    which = shutil.which("pg_dump")
    for d in ([os.environ["PG_BIN_DIR"]] if os.environ.get("PG_BIN_DIR") else []) + [
            f"/usr/lib/postgresql/{major}/bin", f"/opt/homebrew/opt/postgresql@{major}/bin",
            f"/usr/local/opt/postgresql@{major}/bin"] + ([os.path.dirname(which)] if which else []):
        tools = [os.path.join(d, t) for t in ("pg_dump", "pg_restore", "psql")]
        if all(os.path.isfile(t) for t in tools) and all(f"(PostgreSQL) {major}." in subprocess.run(
                [t, "--version"], capture_output=True, text=True, timeout=10).stdout for t in tools):
            return d
    return None


async def _bin(conn):
    major = int(await conn.fetchval("SHOW server_version_num")) // 10000
    d = _pg_bin(major)
    if d is None:
        pytest.skip(f"needs pg_dump, pg_restore and psql of the server's major ({major}); set PG_BIN_DIR")
    return d


async def _exists(conn, regclass: str) -> bool:
    return await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", regclass)


async def _function_exists(conn, name: str) -> bool:
    return await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'public' AND p.proname = $1)", name)


_DEFS = """
SELECT 'con' AS k, c.relname || '.' || x.conname AS n, pg_catalog.pg_get_constraintdef(x.oid) AS d
  FROM pg_catalog.pg_constraint x JOIN pg_catalog.pg_class c ON c.oid = x.conrelid
  JOIN pg_catalog.pg_namespace s ON s.oid = c.relnamespace WHERE s.nspname = 'public'
UNION ALL SELECT 'idx', i.indexrelid::regclass::text, pg_catalog.pg_get_indexdef(i.indexrelid)
  FROM pg_catalog.pg_index i JOIN pg_catalog.pg_class c ON c.oid = i.indrelid
  JOIN pg_catalog.pg_namespace s ON s.oid = c.relnamespace WHERE s.nspname = 'public'
UNION ALL SELECT 'trg', t.tgname, pg_catalog.pg_get_triggerdef(t.oid)
  FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid
  JOIN pg_catalog.pg_namespace s ON s.oid = c.relnamespace WHERE s.nspname = 'public' AND NOT t.tgisinternal
UNION ALL SELECT 'fn', p.proname, pg_catalog.md5(p.prosrc) || ' ' || coalesce(array_to_string(p.proconfig, ','), '')
  FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace s ON s.oid = p.pronamespace WHERE s.nspname = 'public'
ORDER BY 1, 2"""


async def _defs(conn):
    """Every definition as PostgreSQL deparses it: what an exact-shape check (the apply kits) compares."""
    return [tuple(r) for r in await conn.fetch(_DEFS)]


# ── 312 ──────────────────────────────────────────────────────────────────────────────────────────────────────────

async def test_312_applies_twice_and_every_check_refuses_one_bad_field(db):
    import asyncpg

    conn, _ = db
    await _apply(conn, UP_A, UP_A)
    await conn.execute("INSERT INTO public.sandbox_agent_owners (agent_id, owner_ref) VALUES ($1, $2)", AGENT, OWNER)
    await conn.execute("INSERT INTO public.provision_requests (jti, owner_ref, op, exp) VALUES ($1, $2, 'key.list', now())",
                       JTI, OWNER)
    await conn.execute(_IDEM, OWNER, "key.create", "idem-0001", AGENT, 7, FP_A)
    await conn.execute(_IDEM, OWNER, "agent.create", "idem-0001", AGENT, None, FP_A)
    bad = [
        ("INSERT INTO public.sandbox_agent_owners (agent_id, owner_ref) VALUES ($1, $2)", ("agent_" + "A1" * 8, OWNER)),
        ("INSERT INTO public.sandbox_agent_owners (agent_id, owner_ref) VALUES ($1, $2)", ("agent_" + "a1" * 7, OWNER)),
        ("INSERT INTO public.sandbox_agent_owners (agent_id, owner_ref) VALUES ($1, $2)", (AGENT2, "user-42")),
        ("INSERT INTO public.provision_requests (jti, owner_ref, op, exp) VALUES ($1, $2, 'key.list', now())", ("short", OWNER)),
        ("INSERT INTO public.provision_requests (jti, owner_ref, op, exp) VALUES ($1, $2, 'key.list', now())",
         ("jti with space!!!!", OWNER)),
        ("INSERT INTO public.provision_requests (jti, owner_ref, op, exp) VALUES ($1, $2, 'agent.delete', now())",
         ("jti_" + "e5" * 10, OWNER)),
        (_IDEM, (OWNER, "key.revoke", "idem-0002", AGENT, None, FP_A)),
        (_IDEM, (OWNER, "key.create", "short", AGENT, 7, FP_A)),
        (_IDEM, (OWNER, "key.create", "idem-0003", AGENT, None, FP_A)),   # a made key names its key_id
        (_IDEM, (OWNER, "agent.create", "idem-0004", AGENT, 7, FP_A)),    # an agent.create names none
        (_IDEM, (OWNER, "key.create", "idem-0005", AGENT, 0, FP_A)),
        (_IDEM, (OWNER, "key.create", "idem-0006", AGENT, 7, "ak_test_" + "0" * 56)),
        (_IDEM, (OWNER, "key.create", "idem-0007", AGENT, 7, "1A" * 32)),
    ]
    for sql, args in bad:
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(sql, *args)
    with pytest.raises(asyncpg.NotNullViolationError):  # every record carries its request fingerprint
        await conn.execute(_IDEM, OWNER, "key.create", "idem-0008", AGENT, 7, None)
    with pytest.raises(asyncpg.UniqueViolationError):  # replay: the same jti twice
        await conn.execute("INSERT INTO public.provision_requests (jti, owner_ref, op, exp) VALUES ($1, $2, 'key.list', now())",
                           JTI, OWNER)
    with pytest.raises(asyncpg.UniqueViolationError):  # an idempotency key answers one result only
        await conn.execute(_IDEM, OWNER, "key.create", "idem-0001", AGENT2, 8, FP_B)


async def test_312_a_repeated_key_for_another_request_is_told_apart_by_its_fingerprint(db):
    """The review's case: idem-0001 made a key on agent A; the same key is sent again for agent B. The service writes
    with ON CONFLICT DO NOTHING, finds no row written, and reads the stored row: its agent_id and request_sha256 are
    A's, not B's, so the service refuses idempotency_key_reused (that refusal is the service's, tested with it). Here:
    the stored row is never overwritten, and it carries what tells the two requests apart."""
    conn, _ = db
    await _apply(conn, UP_A)
    await conn.execute(_IDEM, OWNER, "key.create", "idem-0001", AGENT, 7, FP_A)
    wrote = await conn.fetchval(_IDEM + " ON CONFLICT (owner_ref, op, idempotency_key) DO NOTHING RETURNING 1",
                                OWNER, "key.create", "idem-0001", AGENT2, 8, FP_B)
    assert wrote is None
    stored = await conn.fetchrow("SELECT agent_id, key_id, request_sha256 FROM public.provision_idempotency "
                                 "WHERE owner_ref = $1 AND op = 'key.create' AND idempotency_key = 'idem-0001'", OWNER)
    assert (stored["agent_id"], stored["key_id"], stored["request_sha256"]) == (AGENT, 7, FP_A)
    assert stored["request_sha256"] != FP_B
    # Another owner's identical key is its own row: idempotency never crosses owners.
    assert await conn.fetchval(_IDEM + " RETURNING 1", "e5" * 32, "key.create", "idem-0001", AGENT2, 8, FP_B) == 1


async def test_312_ownership_never_moves_even_under_an_empty_search_path(db):
    import asyncpg

    conn, _ = db
    await _apply(conn, UP_A)
    await conn.execute("INSERT INTO public.sandbox_agent_owners (agent_id, owner_ref) VALUES ($1, $2)", AGENT, OWNER)
    for path in ("public", "''"):
        async with conn.transaction():
            await conn.execute(f"SET LOCAL search_path = {path}")
            with pytest.raises(asyncpg.RaiseError, match="ownership never moves"):
                await conn.execute("UPDATE public.sandbox_agent_owners SET owner_ref = $1", "e5" * 32)
    # Removing a test agent's owner row is allowed (the provision role has no DELETE; an operator may).
    assert await conn.execute("DELETE FROM public.sandbox_agent_owners WHERE agent_id = $1", AGENT) == "DELETE 1"


async def test_312_a_temporary_twin_never_takes_an_owner_row(db):
    conn, _ = db
    await _apply(conn, UP_A)
    await conn.execute("CREATE TEMP TABLE sandbox_agent_owners (LIKE public.sandbox_agent_owners)")
    await conn.execute("INSERT INTO public.sandbox_agent_owners (agent_id, owner_ref) VALUES ($1, $2)", AGENT, OWNER)
    assert await conn.fetchval("SELECT count(*) FROM pg_temp.sandbox_agent_owners") == 0
    assert await conn.fetchval("SELECT count(*) FROM public.sandbox_agent_owners") == 1


async def test_312_down_refuses_while_an_owner_row_exists_then_drops_everything_once_empty(db):
    import asyncpg

    conn, _ = db
    down = DOWN_A.read_text("utf-8")
    await _apply(conn, UP_A)
    await conn.execute("INSERT INTO public.sandbox_agent_owners (agent_id, owner_ref) VALUES ($1, $2)", AGENT, OWNER)
    await conn.execute("INSERT INTO public.provision_requests (jti, owner_ref, op, exp) VALUES ($1, $2, 'key.list', now())",
                       JTI, OWNER)
    with pytest.raises(asyncpg.RaiseError, match="312 down refused: public.sandbox_agent_owners holds owner rows"):
        await conn.execute(down)
    for t in ("public.sandbox_agent_owners", "public.provision_requests", "public.provision_idempotency"):
        assert await _exists(conn, t), t
    assert await conn.fetchval("SELECT count(*) FROM public.provision_requests") == 1
    await conn.execute("DELETE FROM public.sandbox_agent_owners")
    for _ in range(2):  # empty: everything goes, and a second run is a no-op
        await conn.execute(down)
        for t in ("public.sandbox_agent_owners", "public.provision_requests", "public.provision_idempotency"):
            assert not await _exists(conn, t), t
        assert not await _function_exists(conn, "prevent_sandbox_agent_owner_update")


async def test_312_down_refuses_outside_read_committed(db):
    import asyncpg

    conn, _ = db
    await _apply(conn, UP_A)
    async with conn.transaction(isolation="repeatable_read"):
        with pytest.raises(asyncpg.RaiseError, match="312 down refused: run it in READ COMMITTED"):
            await conn.execute(DOWN_A.read_text("utf-8"))


async def test_312_down_refusal_holds_under_a_plain_psql_f(db):
    """`psql -X -f`, no -1, no ON_ERROR_STOP: a refusal in its own statement would be printed and then passed."""
    conn, name = db
    bin_dir = await _bin(conn)
    await _apply(conn, UP_A)
    await conn.execute("INSERT INTO public.sandbox_agent_owners (agent_id, owner_ref) VALUES ($1, $2)", AGENT, OWNER)
    done = subprocess.run([os.path.join(bin_dir, "psql"), "-X", "-d", _dsn(name), "-f", str(DOWN_A)],
                          capture_output=True, text=True, timeout=60)
    assert "312 down refused" in done.stderr
    for t in ("public.sandbox_agent_owners", "public.provision_requests", "public.provision_idempotency"):
        assert await _exists(conn, t), t
    assert await conn.fetchval("SELECT count(*) FROM public.sandbox_agent_owners") == 1


async def test_312_survives_a_real_pg_dump_and_pg_restore_into_an_empty_database(db):
    import asyncpg

    conn, name = db
    bin_dir = await _bin(conn)
    await _apply(conn, UP_A)
    await conn.execute("INSERT INTO public.sandbox_agent_owners (agent_id, owner_ref) VALUES ($1, $2)", AGENT, OWNER)
    await conn.execute("INSERT INTO public.provision_requests (jti, owner_ref, op, exp) VALUES ($1, $2, 'key.list', now())",
                       JTI, OWNER)
    await conn.execute(_IDEM, OWNER, "agent.create", "idem-0001", AGENT, None, FP_A)
    dst = f"{name}_dst"
    admin = await asyncpg.connect(_dsn("postgres"))
    try:
        await admin.execute(f'CREATE DATABASE "{dst}"')
        blob = subprocess.run([os.path.join(bin_dir, "pg_dump"), "-Fc", "--no-owner", "--no-privileges", _dsn(name)],
                              capture_output=True, check=True).stdout
        done = subprocess.run([os.path.join(bin_dir, "pg_restore"), "--exit-on-error", "--no-owner", "--no-privileges",
                               "-d", _dsn(dst)], input=blob, capture_output=True)
        assert done.returncode == 0, done.stderr.decode()[-2000:]
        other = await asyncpg.connect(_dsn(dst))
        try:
            # A restored copy reads exactly as the original: no definition is deparsed another way after the trip.
            assert await _defs(other) == await _defs(conn)
            for t in ("sandbox_agent_owners", "provision_requests", "provision_idempotency"):
                assert await other.fetchval(f"SELECT count(*) FROM public.{t}") == 1, t
            with pytest.raises(asyncpg.RaiseError, match="ownership never moves"):
                await other.execute("UPDATE public.sandbox_agent_owners SET owner_ref = $1", "e5" * 32)
            with pytest.raises(asyncpg.CheckViolationError):
                await other.execute("INSERT INTO public.sandbox_agent_owners (agent_id, owner_ref) VALUES ($1, 'x')", AGENT2)
        finally:
            await other.close()
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}" WITH (FORCE)')
        await admin.close()


async def test_312_the_guard_function_pins_its_search_path_and_refuses_even_a_zero_row_update(db):
    import asyncpg

    conn, _ = db
    await _apply(conn, UP_A)
    config = await conn.fetchval(
        "SELECT p.proconfig FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'public' AND p.proname = 'prevent_sandbox_agent_owner_update'")
    assert config == ["search_path=pg_catalog, pg_temp"]
    # A statement trigger: no row has to match for the refusal (an empty table refuses too).
    with pytest.raises(asyncpg.RaiseError, match="ownership never moves"):
        await conn.execute("UPDATE public.sandbox_agent_owners SET owner_ref = owner_ref WHERE false")


async def test_312_down_locks_before_it_looks_so_an_owner_row_committed_meanwhile_is_kept(db):
    """Session one inserts an owner row and holds its transaction open; the down starts in session two. Session one
    commits while the down waits. Locking first, the down then sees the row and refuses; looking first, it would have
    seen an empty table, waited only at the DROP, and dropped the row that had just been committed."""
    import asyncio

    import asyncpg

    conn, name = db
    await _apply(conn, UP_A)
    other = await asyncpg.connect(_dsn(name))
    watcher = await asyncpg.connect(_dsn(name))
    try:
        tx = conn.transaction()
        await tx.start()
        await conn.execute("INSERT INTO public.sandbox_agent_owners (agent_id, owner_ref) VALUES ($1, $2)", AGENT, OWNER)
        down = asyncio.create_task(other.execute(DOWN_A.read_text("utf-8")))
        for _ in range(200):  # until the down waits on a lock held by session one
            if await watcher.fetchval(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"):
                break
            await asyncio.sleep(0.02)
        await tx.commit()
        with pytest.raises(asyncpg.RaiseError, match="312 down refused: public.sandbox_agent_owners holds owner rows"):
            await down
        assert await conn.fetchval("SELECT count(*) FROM public.sandbox_agent_owners") == 1
        for t in ("public.provision_requests", "public.provision_idempotency"):
            assert await _exists(conn, t), t
    finally:
        await watcher.close()
        await other.close()


# ── both files───────────────────────────────────────────────────────────────────────────────────────────────────────

def test_every_name_in_both_files_is_schema_qualified():
    """pg_restore runs with an empty search_path: every table, index target, function and trigger target is public."""
    for f in (UP_A, DOWN_A):
        sql = re.sub(r"--[^\n]*", "", f.read_text("utf-8"))
        for m in re.finditer(r"\b(?:TABLE(?: IF (?:NOT )?EXISTS)?|ON|FUNCTION(?: IF EXISTS)?|EXECUTE FUNCTION|INTO|FROM)\s+"
                             r"([A-Za-z_][A-Za-z0-9_.]*)", sql):
            name = m.group(1)
            if name.upper() in {"EACH", "STATEMENT", "ROW"} or name.startswith(("pg_catalog.", "OLD.", "NEW.")):
                continue
            assert name.startswith("public."), (f.name, m.group(0))

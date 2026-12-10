"""Migration 313 (production's links from portal apps to sandbox agents), on Postgres.

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_dialect_check \\
        pytest tests/test_sandbox_agent_links_migration_postgres.py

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
UP_B = _REPO / "db/migrations/313_sandbox_agent_links.sql"
DOWN_B = _REPO / "db/migrations/down/313_sandbox_agent_links_down.sql"

AGENT = "agent_" + "a1" * 8
AGENT2 = "agent_" + "b2" * 8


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


# ── 313 ──────────────────────────────────────────────────────────────────────────────────────────────────────────

_LINK = ("INSERT INTO public.sandbox_agent_links (prod_agent_id, user_id, sandbox_agent_id) VALUES ($1, $2, $3) "
         "RETURNING id")


async def test_313_applies_twice_and_every_check_refuses_one_bad_field(db):
    import asyncpg

    conn, _ = db
    await _apply(conn, UP_B, UP_B)
    assert await conn.fetchval(_LINK, "agent_prodapp01", 42, AGENT)
    for args in (("", 42, AGENT2), ("x" * 51, 42, AGENT2), ("agent_prodapp02", 0, AGENT2),
                 ("agent_prodapp02", 42, "agent_" + "B2" * 8), ("agent_prodapp02", 42, "ak_test_" + "0" * 64)):
        with pytest.raises((asyncpg.CheckViolationError, asyncpg.StringDataRightTruncationError)):
            await conn.execute(_LINK, *args)
    # A link starts active: any other first status, or an unlink time on a new link, is refused by the guard.
    for cols, vals in (("status", "'deleted'"), ("status", "'unlinked'"),
                       ("status, unlinked_at", "'unlinked', now()"), ("unlinked_at", "now()")):
        with pytest.raises(asyncpg.RaiseError, match="a link starts active"):
            await conn.execute(f"INSERT INTO public.sandbox_agent_links (prod_agent_id, user_id, sandbox_agent_id, {cols}) "
                               f"VALUES ('agent_prodapp02', 42, $1, {vals})", AGENT2)
    # An unlink time before the link was made is refused by its CHECK (the guard lets the unlink itself through).
    link = await conn.fetchval("SELECT id FROM public.sandbox_agent_links WHERE sandbox_agent_id = $1", AGENT)
    with pytest.raises(asyncpg.CheckViolationError, match="ck_sandbox_agent_links_unlinked_after_created"):
        await conn.execute("UPDATE public.sandbox_agent_links SET status = 'unlinked', "
                           "unlinked_at = created_at - interval '1 second' WHERE id = $1", link)
    # An unlink must carry its time (the guard lets the status change through; the CHECK pairs the two).
    with pytest.raises(asyncpg.CheckViolationError, match="ck_sandbox_agent_links_unlinked_at"):
        await conn.execute("UPDATE public.sandbox_agent_links SET status = 'unlinked' WHERE id = $1", link)


async def test_313_one_active_link_per_app_and_a_sandbox_agent_is_never_reused(db):
    import asyncpg

    conn, _ = db
    await _apply(conn, UP_B)
    first = await conn.fetchval(_LINK, "agent_prodapp01", 42, AGENT)
    with pytest.raises(asyncpg.UniqueViolationError):  # a second active link for the same app
        await conn.execute(_LINK, "agent_prodapp01", 42, AGENT2)
    with pytest.raises(asyncpg.UniqueViolationError):  # the same sandbox agent for another app
        await conn.execute(_LINK, "agent_prodapp02", 43, AGENT)
    await conn.execute("UPDATE public.sandbox_agent_links SET status = 'unlinked', unlinked_at = now() WHERE id = $1", first)
    assert await conn.fetchval(_LINK, "agent_prodapp01", 42, AGENT2)  # unlinked: the app may get a new one
    with pytest.raises(asyncpg.UniqueViolationError):  # but the old sandbox agent is never given out again
        await conn.execute(_LINK, "agent_prodapp03", 44, AGENT)


async def test_313_only_active_to_unlinked_may_change_even_under_an_empty_search_path(db):
    import asyncpg

    conn, _ = db
    await _apply(conn, UP_B)
    link = await conn.fetchval(_LINK, "agent_prodapp01", 42, AGENT)
    changes = ("prod_agent_id = 'agent_other'", "user_id = 7", f"sandbox_agent_id = '{AGENT2}'",
               "created_at = created_at - interval '1 day'", "id = id + 1000")
    for path in ("public", "''"):
        for change in changes:
            async with conn.transaction():
                await conn.execute(f"SET LOCAL search_path = {path}")
                with pytest.raises(asyncpg.RaiseError, match="only active -> unlinked may change"):
                    await conn.execute(f"UPDATE public.sandbox_agent_links SET {change} WHERE id = $1", link)
    # The one allowed change does not carry another with it: each identity column refused alongside a real unlink.
    unlink = "status = 'unlinked', unlinked_at = now()"
    for change in changes:
        with pytest.raises(asyncpg.RaiseError, match="only active -> unlinked may change"):
            await conn.execute(f"UPDATE public.sandbox_agent_links SET {change}, {unlink} WHERE id = $1", link)
    await conn.execute("UPDATE public.sandbox_agent_links SET status = 'unlinked', unlinked_at = now() WHERE id = $1", link)
    for change in ("status = 'active', unlinked_at = NULL", "unlinked_at = now() + interval '1 hour'"):
        with pytest.raises(asyncpg.RaiseError, match="only active -> unlinked may change"):
            await conn.execute(f"UPDATE public.sandbox_agent_links SET {change} WHERE id = $1", link)


async def test_313_a_link_is_never_deleted_so_its_sandbox_agent_never_goes_to_another_app(db):
    """The review's case: delete a link, then insert the same sandbox agent for another app and user. Both DELETE
    (row by row, active or unlinked) and TRUNCATE are refused, under either search_path."""
    import asyncpg

    conn, _ = db
    await _apply(conn, UP_B)
    active = await conn.fetchval(_LINK, "agent_prodapp01", 42, AGENT)
    gone = await conn.fetchval(_LINK, "agent_prodapp02", 42, AGENT2)
    await conn.execute("UPDATE public.sandbox_agent_links SET status = 'unlinked', unlinked_at = now() WHERE id = $1", gone)
    for path in ("public", "''"):
        for link in (active, gone):
            async with conn.transaction():
                await conn.execute(f"SET LOCAL search_path = {path}")
                with pytest.raises(asyncpg.RaiseError, match="links are never deleted"):
                    await conn.execute("DELETE FROM public.sandbox_agent_links WHERE id = $1", link)
        async with conn.transaction():
            await conn.execute(f"SET LOCAL search_path = {path}")
            with pytest.raises(asyncpg.RaiseError, match="links are never deleted"):
                await conn.execute("TRUNCATE public.sandbox_agent_links")
    assert await conn.fetchval("SELECT count(*) FROM public.sandbox_agent_links") == 2
    with pytest.raises(asyncpg.UniqueViolationError):
        await conn.execute(_LINK, "agent_prodapp03", 77, AGENT2)
    # A zero-row DELETE fires no row trigger, so it changes nothing and is allowed: nothing to guard.
    assert await conn.execute("DELETE FROM public.sandbox_agent_links WHERE false") == "DELETE 0"


async def test_313_a_temporary_twin_never_takes_a_link(db):
    conn, _ = db
    await _apply(conn, UP_B)
    await conn.execute("CREATE TEMP TABLE sandbox_agent_links (LIKE public.sandbox_agent_links)")
    assert await conn.fetchval(_LINK, "agent_prodapp01", 42, AGENT)
    assert await conn.fetchval("SELECT count(*) FROM pg_temp.sandbox_agent_links") == 0
    assert await conn.fetchval("SELECT count(*) FROM public.sandbox_agent_links") == 1


async def test_313_down_refuses_while_any_link_exists_then_drops_everything_once_empty(db):
    import asyncpg

    conn, _ = db
    down = DOWN_B.read_text("utf-8")
    await _apply(conn, UP_B)
    link = await conn.fetchval(_LINK, "agent_prodapp01", 42, AGENT)
    await conn.execute("UPDATE public.sandbox_agent_links SET status = 'unlinked', unlinked_at = now() WHERE id = $1", link)
    with pytest.raises(asyncpg.RaiseError, match="313 down refused: public.sandbox_agent_links holds links"):
        await conn.execute(down)  # an unlinked link is still a record
    assert await _exists(conn, "public.sandbox_agent_links")
    # Only an operator can empty it: with the row guard switched off, in one transaction (the erasure one-off's shape).
    async with conn.transaction():
        await conn.execute("ALTER TABLE public.sandbox_agent_links DISABLE TRIGGER sandbox_agent_links_guard")
        await conn.execute("DELETE FROM public.sandbox_agent_links")
        await conn.execute("ALTER TABLE public.sandbox_agent_links ENABLE TRIGGER sandbox_agent_links_guard")
    for _ in range(2):
        await conn.execute(down)
        assert not await _exists(conn, "public.sandbox_agent_links")
        assert not await _function_exists(conn, "guard_sandbox_agent_link_change")


async def test_313_down_refuses_outside_read_committed(db):
    import asyncpg

    conn, _ = db
    await _apply(conn, UP_B)
    async with conn.transaction(isolation="serializable"):
        with pytest.raises(asyncpg.RaiseError, match="313 down refused: run it in READ COMMITTED"):
            await conn.execute(DOWN_B.read_text("utf-8"))


async def test_313_down_refusal_holds_under_a_plain_psql_f(db):
    conn, name = db
    bin_dir = await _bin(conn)
    await _apply(conn, UP_B)
    await conn.fetchval(_LINK, "agent_prodapp01", 42, AGENT)
    done = subprocess.run([os.path.join(bin_dir, "psql"), "-X", "-d", _dsn(name), "-f", str(DOWN_B)],
                          capture_output=True, text=True, timeout=60)
    assert "313 down refused" in done.stderr
    assert await conn.fetchval("SELECT count(*) FROM public.sandbox_agent_links") == 1
    assert await _function_exists(conn, "guard_sandbox_agent_link_change")


async def test_313_survives_a_real_pg_dump_and_pg_restore_into_an_empty_database(db):
    import asyncpg

    conn, name = db
    bin_dir = await _bin(conn)
    await _apply(conn, UP_B)
    link = await conn.fetchval(_LINK, "agent_prodapp01", 42, AGENT)
    await conn.execute("UPDATE public.sandbox_agent_links SET status = 'unlinked', unlinked_at = now() WHERE id = $1", link)
    await conn.fetchval(_LINK, "agent_prodapp01", 42, AGENT2)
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
            assert await other.fetchval("SELECT count(*) FROM public.sandbox_agent_links") == 2
            assert await other.fetchval("SELECT count(*) FROM public.sandbox_agent_links WHERE status = 'active'") == 1
            with pytest.raises(asyncpg.RaiseError, match="only active -> unlinked may change"):
                await other.execute("UPDATE public.sandbox_agent_links SET user_id = 7")
            with pytest.raises(asyncpg.RaiseError, match="links are never deleted"):
                await other.execute("DELETE FROM public.sandbox_agent_links")
            with pytest.raises(asyncpg.RaiseError, match="links are never deleted"):
                await other.execute("TRUNCATE public.sandbox_agent_links")
            with pytest.raises(asyncpg.UniqueViolationError):
                await other.execute(_LINK, "agent_prodapp01", 42, "agent_" + "f6" * 8)
            # The sequence came back past the restored ids: a new link gets a fresh id, not a collision.
            assert await other.fetchval(_LINK, "agent_prodapp09", 50, "agent_" + "f6" * 8) > 2
        finally:
            await other.close()
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}" WITH (FORCE)')
        await admin.close()


# ── both files───────────────────────────────────────────────────────────────────────────────────────────────────────

def test_every_name_in_both_files_is_schema_qualified():
    """pg_restore runs with an empty search_path: every table, index target, function and trigger target is public."""
    for f in (UP_B, DOWN_B):
        sql = re.sub(r"--[^\n]*", "", f.read_text("utf-8"))
        for m in re.finditer(r"\b(?:TABLE(?: IF (?:NOT )?EXISTS)?|ON|FUNCTION(?: IF EXISTS)?|EXECUTE FUNCTION|INTO|FROM)\s+"
                             r"([A-Za-z_][A-Za-z0-9_.]*)", sql):
            name = m.group(1)
            if name.upper() in {"EACH", "STATEMENT", "ROW"} or name.startswith(("pg_catalog.", "OLD.", "NEW.")):
                continue
            assert name.startswith("public."), (f.name, m.group(0))


async def test_313_the_guard_function_pins_its_search_path(db):
    conn, _ = db
    await _apply(conn, UP_B)
    config = await conn.fetchval(
        "SELECT p.proconfig FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'public' AND p.proname = 'guard_sandbox_agent_link_change'")
    assert config == ["search_path=pg_catalog, pg_temp"]


async def test_313_down_locks_before_it_looks_so_a_link_committed_meanwhile_is_kept(db):
    """Session one inserts a link and holds its transaction open; the down starts in session two. Session one commits
    while the down waits. Locking first, the down then sees the link and refuses; looking first, it would have seen an
    empty table, waited only at the DROP, and dropped the link that had just been committed."""
    import asyncio

    import asyncpg

    conn, name = db
    await _apply(conn, UP_B)
    other = await asyncpg.connect(_dsn(name))
    watcher = await asyncpg.connect(_dsn(name))
    try:
        tx = conn.transaction()
        await tx.start()
        await conn.fetchval(_LINK, "agent_prodapp01", 42, AGENT)
        down = asyncio.create_task(other.execute(DOWN_B.read_text("utf-8")))
        for _ in range(200):  # until the down waits on a lock held by session one
            if await watcher.fetchval(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"):
                break
            await asyncio.sleep(0.02)
        await tx.commit()
        with pytest.raises(asyncpg.RaiseError, match="313 down refused: public.sandbox_agent_links holds links"):
            await down
        assert await conn.fetchval("SELECT count(*) FROM public.sandbox_agent_links") == 1
    finally:
        await watcher.close()
        await other.close()

"""RUNBOOK 10a-role, step 5: what closes the schema-dump role after a run, against a real PostgreSQL.

    DATABASE_URL=postgresql://postgres@localhost:5432/pivota_sandbox_copy_test \\
      pytest tests/test_sandbox_runbook_dump_role_postgres.py

The statements are READ FROM THE RUNBOOK and run as written, with a throwaway role's name in place of the dump
role's (roles are cluster-wide). What no test can run is the owner's part: typing them, in order, on prod.
"""

from __future__ import annotations

import os
import re
import secrets
from pathlib import Path
from urllib.parse import urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
RUNBOOK = (ROOT / "infra/gcp/sandbox/RUNBOOK.md").read_text()
DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith(("postgresql://", "postgres://"))
needs_pg = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL (see docstring)")
if _IS_PG:
    _db = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not any(m in _db for m in ("dialect_check", "_test", "test_")):
        pytest.skip("throwaway database only", allow_module_level=True)

ROLE = "sandbox_schema_dump"


def _step5() -> str:
    a = RUNBOOK.index("5. afterwards, ALWAYS")
    return RUNBOOK[a:RUNBOOK.index("*10a-prod (**PROD**", a)]


def _statements():
    """{'5a': sql, ...} from step 5's fenced SQL, each statement under its own marker comment."""
    out = {}
    for block in re.findall(r"```sql\n(.*?)```", _step5(), re.S):
        for name, sql in re.findall(r"-- (5[a-z])\.[^\n]*\n([^;]+);", block):
            assert name not in out
            out[name] = " ".join(sql.split())
        assert block.count(";") == len(re.findall(r"-- 5[a-z]\.", block))  # nothing is run that is not read here
    return out


SQL = _statements()


def test_step_5_is_exactly_these_statements_in_this_order():
    assert list(SQL) == ["5a", "5c", "5d", "5e"]
    text = _step5()
    places = [text.index(p) for p in ("ALTER ROLE sandbox_schema_dump NOLOGIN PASSWORD NULL;",
                                      "gcloud secrets versions disable <n>", "pg_has_role('pg_signal_backend'",
                                      "pg_terminate_backend(pid, 10000)", "AS sessions")]
    assert places == sorted(places)  # NOLOGIN, the secret, may I, end them, how many are left


def test_the_words_that_stop_a_run_are_there():
    flat = " ".join(_step5().split())
    for must in ("until 5e is 0 in TWO reads at least 10 seconds apart", "Only then may anyone write that the role's access has ended",
                 "Not 0 after 3: STOP", "run no dump until it is explained", "outside a transaction",
                 "NOLOGIN ends no session that is already open", "if it fails, STOP there"):
        assert must in flat, must


def test_the_rollback_closes_the_role_the_same_way():
    a = RUNBOOK.index("**Rollback:** remove the secret grant")
    rollback = " ".join(RUNBOOK[a:a + 900].split())
    assert "ALL of step 5 above" in rollback and "end the role's sessions, two reads of 0" in rollback
    assert "`ALTER ROLE sandbox_schema_dump NOLOGIN;`, disable the run's secret version, delete" not in rollback


# ------------------------------------------------------------------ against a server
def _dsn(user, password):
    parts = urlsplit(DATABASE_URL)
    return "postgresql://%s:%s@%s%s" % (user, password, parts.netloc.rsplit("@", 1)[-1], parts.path)


@pytest.fixture
async def roles():
    import asyncpg

    admin = await asyncpg.connect(DATABASE_URL)
    tag = secrets.token_hex(4)
    names = {k: "sbx_d5_%s_%s" % (k, tag) for k in ("dump", "other", "signaller", "creator", "app")}
    password = secrets.token_hex(16)
    for k, name in names.items():
        await admin.execute("CREATE ROLE %s LOGIN %s PASSWORD '%s'" % (
            name, "CREATEROLE" if k == "creator" else "NOINHERIT" if k == "dump" else "", password))
    await admin.execute("GRANT pg_signal_backend TO %s" % names["signaller"])
    opened = []

    async def connect(who):
        conn = await asyncpg.connect(_dsn(names[who], password))
        opened.append(conn)
        return conn

    def step(name):
        return SQL[name].replace(ROLE, names["dump"])

    try:
        yield admin, connect, step, names
    finally:
        for conn in opened:
            conn.terminate()
        for name in names.values():
            await admin.execute("SELECT pg_terminate_backend(pid, 10000) FROM pg_stat_activity WHERE usename = $1", name)
            await admin.execute("DROP ROLE %s" % name)
        await admin.close()


@needs_pg
async def test_nologin_alone_leaves_an_open_session_its_access(roles):
    """The gap: after the old step 5 (NOLOGIN and the secret) the session still reads."""
    import asyncpg

    admin, connect, step, _ = roles
    session = await connect("dump")
    await admin.execute(step("5a"))
    assert await session.fetchval("SELECT 1") == 1
    assert (await admin.fetchrow(step("5e")))["sessions"] == 1
    with pytest.raises(asyncpg.InvalidAuthorizationSpecificationError):
        await connect("dump")  # and nothing new connects, which is why it goes first


@needs_pg
async def test_step_5_ends_every_session_of_the_role_and_no_other(roles):
    admin, connect, step, _ = roles
    import asyncio

    import asyncpg

    idle, busy, other = await connect("dump"), await connect("dump"), await connect("other")
    in_transaction = await connect("dump")
    await in_transaction.execute("BEGIN")
    sleeping = asyncio.ensure_future(busy.fetchval("SELECT pg_sleep(60)"))
    await asyncio.sleep(0.2)
    runner = await connect("signaller")
    await admin.execute(step("5a"))
    assert (await runner.fetchrow(step("5c")))["may_signal"] is True
    rows = await runner.fetch(step("5d"))
    assert len(rows) == 3 and all(r["ended"] for r in rows)  # waited for, not only asked
    assert (await runner.fetchrow(step("5e")))["sessions"] == 0
    for conn in (idle, in_transaction):
        with pytest.raises((asyncpg.PostgresConnectionError, asyncpg.InterfaceError, asyncpg.AdminShutdownError)):
            await conn.fetchval("SELECT 1")
    with pytest.raises((asyncpg.PostgresConnectionError, asyncpg.InterfaceError, asyncpg.AdminShutdownError)):
        await sleeping
    assert await other.fetchval("SELECT 1") == 1
    assert await runner.fetch(step("5d")) == []  # a second pass is safe
    role = await admin.fetchrow("SELECT rolcanlogin, (SELECT rolpassword FROM pg_authid a WHERE a.oid = r.oid) AS pw "
                                "FROM pg_roles r WHERE rolname = $1", roles[3]["dump"])
    assert role["rolcanlogin"] is False and role["pw"] is None


@needs_pg
@pytest.mark.parametrize("who", ["creator", "app"])
async def test_a_role_that_may_not_signal_is_told_so_before_it_tries(roles, who):
    """The app role, and an admin that can create roles. The session is still there, and 5e still says so."""
    import asyncpg

    admin, connect, step, _ = roles
    session = await connect("dump")
    runner = await connect(who)
    assert (await runner.fetchrow(step("5c")))["may_signal"] is False
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await runner.fetch(step("5d"))
    assert (await runner.fetchrow(step("5e")))["sessions"] == 1
    assert await session.fetchval("SELECT 1") == 1


@needs_pg
async def test_a_member_of_the_role_with_inheritance_may_signal_and_one_without_may_not(roles):
    admin, connect, step, names = roles
    await connect("dump")
    await admin.execute("GRANT %s TO %s" % (names["dump"], names["app"]))
    runner = await connect("app")
    assert (await runner.fetchrow(step("5c")))["may_signal"] is True
    await admin.execute("ALTER ROLE %s NOINHERIT" % names["signaller"])
    if int(await admin.fetchval("SHOW server_version_num")) < 160000:  # 16 records inheritance in each grant instead
        assert (await (await connect("signaller")).fetchrow(step("5c")))["may_signal"] is False
    assert all(r["ended"] for r in await runner.fetch(step("5d")))
    assert (await runner.fetchrow(step("5e")))["sessions"] == 0


@needs_pg
async def test_inside_a_transaction_the_count_is_a_snapshot(roles):
    """Why each is its own statement: a count read again in one transaction does not see the session end."""
    import asyncio

    admin, connect, step, _ = roles
    session = await connect("dump")
    async with admin.transaction():
        assert (await admin.fetchrow(step("5e")))["sessions"] == 1
        await session.close()
        second = await connect("signaller")
        for _try in range(50):
            if (await second.fetchrow(step("5e")))["sessions"] == 0:
                break
            await asyncio.sleep(0.1)
        assert (await second.fetchrow(step("5e")))["sessions"] == 0
        assert (await admin.fetchrow(step("5e")))["sessions"] == 1
    assert (await admin.fetchrow(step("5e")))["sessions"] == 0

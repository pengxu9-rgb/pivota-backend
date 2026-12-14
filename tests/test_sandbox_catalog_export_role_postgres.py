"""The catalog export's per-run role steps (jobs/sandbox_catalog_export_role.py, role design r3 R3/R6)
against a real PostgreSQL:

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_sandbox_copy_test \\
      pytest tests/test_sandbox_catalog_export_role_postgres.py

Each test uses its own schema and its own throwaway roles, dropped afterwards. They run with
require_pg17=False, so every check runs on the server there is, 15 included; only check 2's MAINTAIN
(17) depends on the major. The refusal of an older server is itself tested.
"""

import os
import secrets
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")

pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL (see docstring)")

_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
if _IS_PG:
    _dbname = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not any(m in _dbname or m in DATABASE_URL for m in _SAFE_DB_MARKERS):
        pytest.skip("refusing to create roles in database %r - throwaway only" % _dbname, allow_module_level=True)

from jobs import sandbox_catalog_export_role as R  # noqa: E402

SCHEMA = "xrole_src"
TABLES = ["cat_a", "cat_b", "cat_optional_absent"]
FLOOR = ["not_catalog"]  # what only the live database has
DB = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
EXPECT = "%s:%s" % (DB, __import__("urllib.parse", fromlist=["urlsplit"]).urlsplit(DATABASE_URL).username)
LO = 990042


@pytest.fixture
async def env():
    import asyncpg

    conn = await asyncpg.connect(DATABASE_URL)
    tag = secrets.token_hex(4)
    role, other = "sbx_xrole_%s" % tag, "sbx_xrole_other_%s" % tag
    await conn.execute("DROP SCHEMA IF EXISTS %s CASCADE; CREATE SCHEMA %s" % (SCHEMA, SCHEMA))
    await conn.execute("CREATE TABLE %s.cat_a (id int PRIMARY KEY, price numeric, currency text)" % SCHEMA)
    await conn.execute("CREATE TABLE %s.cat_b (id int PRIMARY KEY)" % SCHEMA)
    await conn.execute("CREATE TABLE %s.not_catalog (secret text)" % SCHEMA)
    await conn.execute("CREATE ROLE %s NOLOGIN NOINHERIT" % role)
    await conn.execute("ALTER ROLE %s SET default_transaction_read_only = on" % role)
    await conn.execute("GRANT USAGE ON SCHEMA %s TO %s" % (SCHEMA, role))
    await conn.execute('GRANT CONNECT ON DATABASE "%s" TO %s' % (DB, role))  # R1
    await conn.execute("CREATE ROLE %s NOLOGIN" % other)
    await conn.execute("SELECT lo_unlink(oid) FROM pg_largeobject_metadata WHERE oid = %d" % LO)
    try:
        yield conn, role, other
    finally:
        await conn.execute("DROP SCHEMA IF EXISTS %s CASCADE" % SCHEMA)
        await conn.execute("SELECT lo_unlink(oid) FROM pg_largeobject_metadata WHERE oid = %d" % LO)
        for name in (role, other):
            await conn.execute("DROP OWNED BY %s" % name)
            await conn.execute("DROP ROLE %s" % name)
        await conn.close()


async def _readable(conn, role):
    return sorted(r[0] for r in await conn.fetch(R._readable_sql(), role))


async def _grant(conn, role):
    await R.grant(conn, TABLES, role=role, schema=SCHEMA, require_pg17=False, expected=EXPECT, floor=FLOOR)


async def test_grant_then_revoke_gives_exactly_the_catalog_tables_and_then_nothing(env, capsys):
    conn, role, _ = env
    await _grant(conn, role)
    assert await _readable(conn, role) == ["xrole_src.cat_a", "xrole_src.cat_b"]
    out = capsys.readouterr().out
    assert "PRESENT catalog_tables=2 of=3" in out and "GRANT_DONE" in out
    assert "READ_4 security_definer_executable" in out and "SKIPPED" not in out
    # every check ran, on this major, and printed its own line
    for label in ("CHECK_1 ", "CHECK_2 ", "CHECK_3 ", "CHECK_5 ", "CHECK_6 ", "CHECK_7 ", "CHECK_8B ", "CHECK_8 ",
                  "CHECK_8C ", "CHECK_9 ", "CHECK_10 "):
        assert "\n" + label in out, label
    await R.revoke(conn, TABLES, role=role, schema=SCHEMA, expected=EXPECT, floor=FLOOR)
    assert await _readable(conn, role) == []
    assert "REVOKE_DONE" in capsys.readouterr().out


async def _refused(conn, role, label):
    with pytest.raises(R.Stop, match=label):
        await _grant(conn, role)
    # rolled back: the role reads none of the catalog tables
    assert not [t for t in await _readable(conn, role) if t.startswith("xrole_src.cat_")]


async def test_a_role_that_already_reads_something_is_refused(env):
    conn, role, _ = env
    await conn.execute("GRANT SELECT ON %s.not_catalog TO %s" % (SCHEMA, role))
    await _refused(conn, role, "PRE_B")


async def test_a_public_grant_on_a_catalog_table_is_refused(env):
    conn, role, _ = env
    await conn.execute("GRANT SELECT ON %s.cat_b TO PUBLIC" % SCHEMA)
    with pytest.raises(R.Stop, match="PRE_B"):  # PUBLIC's grant makes the role read cat_b already
        await _grant(conn, role)
    await conn.execute("REVOKE SELECT ON %s.cat_b FROM PUBLIC" % SCHEMA)
    await conn.execute("GRANT SELECT (id) ON %s.cat_a TO PUBLIC" % SCHEMA)
    with pytest.raises(R.Stop, match="PRE_B"):
        await _grant(conn, role)


async def test_check_c_catches_a_public_grant_even_on_a_column(env, monkeypatch):
    """PRE_C on its own (PRE_B neutralised): a column-level PUBLIC grant on a catalog table."""
    conn, role, _ = env
    await conn.execute("GRANT SELECT (id) ON %s.cat_a TO PUBLIC" % SCHEMA)
    real = R._must_be_empty

    async def skip_b(c, label, sql, *args):
        if label.startswith("PRE_B"):
            return None
        return await real(c, label, sql, *args)

    monkeypatch.setattr(R, "_must_be_empty", skip_b)
    with pytest.raises(R.Stop, match="PRE_C"):
        await _grant(conn, role)
    # rolled back: no grant of ours (cat_a stays readable through PUBLIC's column grant only)
    assert not await conn.fetchval("SELECT has_table_privilege($1, 'xrole_src.cat_b', 'SELECT')", role)


async def test_a_catalog_table_owned_by_another_role_is_refused(env):
    conn, role, other = env
    await conn.execute("ALTER TABLE %s.cat_b OWNER TO %s" % (SCHEMA, other))
    await _refused(conn, role, "CHECK_0")


async def test_membership_in_another_role_is_refused(env):
    conn, role, other = env
    await conn.execute("GRANT %s TO %s" % (other, role))
    await _refused(conn, role, "CHECK_1")


async def test_a_write_privilege_is_refused(env):
    conn, role, _ = env
    await conn.execute("GRANT INSERT ON %s.cat_a TO %s" % (SCHEMA, role))
    await _refused(conn, role, "CHECK_2")


async def test_maintain_on_a_table_is_refused_where_it_exists(env):
    """17 added MAINTAIN (VACUUM FULL, CLUSTER, REFRESH, LOCK). An older server has no such privilege."""
    import asyncpg

    conn, role, _ = env
    maintain = "GRANT MAINTAIN ON %s.not_catalog TO %s" % (SCHEMA, role)
    if int(await conn.fetchval("SHOW server_version_num")) < 170000:
        with pytest.raises(asyncpg.PostgresSyntaxError):
            await conn.execute(maintain)
        return
    await conn.execute(maintain)
    await _refused(conn, role, "CHECK_2")


@pytest.mark.parametrize("acl,label", [
    (["GRANT UPDATE ON LARGE OBJECT {lo} TO {role}"], "CHECK_7"),
    (["GRANT UPDATE ON LARGE OBJECT {lo} TO PUBLIC"], "CHECK_7"),
    (["GRANT SELECT ON LARGE OBJECT {lo} TO {role}"], "CHECK_8B"),
    (["GRANT SELECT ON LARGE OBJECT {lo} TO PUBLIC"], "CHECK_8B"),
    (["GRANT SELECT ON pg_catalog.pg_largeobject TO {role}"], "CHECK_8B"),
    (["GRANT SELECT (data) ON pg_catalog.pg_largeobject TO {role}"], "CHECK_8B"),
])
async def test_a_large_object_the_role_may_write_or_read_is_refused(env, acl, label):
    conn, role, _ = env
    await conn.execute("SELECT lo_create(%d)" % LO)
    for statement in acl:
        await conn.execute(statement.format(lo=LO, role=role))
    await _refused(conn, role, label)


async def test_a_large_object_of_somebody_elses_is_no_obstacle(env):
    """One with no ACL, and one granted to a role this one is not a member of."""
    conn, role, other = env
    await conn.execute("SELECT lo_create(%d)" % LO)
    await _grant(conn, role)
    await R.revoke(conn, TABLES, role=role, schema=SCHEMA, expected=EXPECT, floor=FLOOR)
    await conn.execute("GRANT SELECT, UPDATE ON LARGE OBJECT %d TO %s" % (LO, other))
    await _grant(conn, role)


async def test_lo_compat_privileges_on_is_refused(env):
    conn, role, _ = env
    await conn.execute("SET lo_compat_privileges = on")
    try:
        await _refused(conn, role, "CHECK_7")
    finally:
        await conn.execute("RESET lo_compat_privileges")


@pytest.mark.parametrize("privilege", ["SELECT", "UPDATE"])
@pytest.mark.parametrize("how,held", [
    ("owner", True), ("owner_who_revoked_itself", True), ("grant", True), ("public", True), ("member", True),
    ("member_of_owner", True), ("none", False), ("the_other_privilege", False), ("another_role", False),
])
async def test_who_holds_a_large_object_is_read_from_its_owner_and_acl(env, how, held, privilege):
    """The SQL on its own: in a run, checks 1 and 6 refuse a membership and an owned object first."""
    conn, role, other = env
    await conn.execute("SELECT lo_create(%d)" % LO)
    the_other = {"SELECT": "UPDATE", "UPDATE": "SELECT"}[privilege]
    on = "ON LARGE OBJECT %d" % LO
    for statement in {
        "owner": ["ALTER LARGE OBJECT %d OWNER TO %s" % (LO, role)],
        "owner_who_revoked_itself": ["ALTER LARGE OBJECT %d OWNER TO %s" % (LO, role), "REVOKE ALL %s FROM %s" % (on, role)],
        "grant": ["GRANT %s %s TO %s" % (privilege, on, role)],
        "public": ["GRANT %s %s TO PUBLIC" % (privilege, on)],
        "member": ["GRANT %s TO %s" % (other, role), "GRANT %s %s TO %s" % (privilege, on, other)],
        "member_of_owner": ["GRANT %s TO %s" % (other, role), "ALTER LARGE OBJECT %d OWNER TO %s" % (LO, other)],
        "none": [],
        "the_other_privilege": ["GRANT %s %s TO %s" % (the_other, on, role), "GRANT %s %s TO PUBLIC" % (the_other, on)],
        "another_role": ["GRANT %s %s TO %s" % (privilege, on, other)],
    }[how]:
        await conn.execute(statement)
    rows = [r[0] for r in await conn.fetch(R._large_objects_sql(privilege), role)]
    assert rows == (["large object %d" % LO] if held else [])
    # where the server has its own answer (18 on), it agrees; membership differs (NOINHERIT: SET ROLE first)
    if await conn.fetchval("SELECT count(*) FROM pg_proc WHERE proname = 'has_largeobject_privilege'") and how in (
            "grant", "public", "none", "the_other_privilege", "another_role"):
        assert await conn.fetchval("SELECT has_largeobject_privilege($1::name, $2::oid, $3)", role, LO, privilege) is held


async def test_create_on_a_schema_is_refused(env):
    conn, role, _ = env
    await conn.execute("GRANT CREATE ON SCHEMA %s TO %s" % (SCHEMA, role))
    await _refused(conn, role, "CHECK_3")


async def test_another_role_setting_is_refused(env):
    conn, role, _ = env
    await conn.execute("ALTER ROLE %s SET statement_timeout = '0'" % role)
    await _refused(conn, role, "CHECK_5")


async def test_owning_anything_is_refused(env):
    conn, role, _ = env
    await conn.execute("CREATE TYPE %s.owned_t AS (x int)" % SCHEMA)
    await conn.execute("ALTER TYPE %s.owned_t OWNER TO %s" % (SCHEMA, role))
    with pytest.raises(R.Stop, match="CHECK_[26]"):
        await _grant(conn, role)


async def test_a_catalog_name_that_is_a_view_is_refused(env):
    conn, role, _ = env
    await conn.execute("CREATE VIEW %s.cat_optional_absent AS SELECT * FROM %s.not_catalog" % (SCHEMA, SCHEMA))
    await _refused(conn, role, "CHECK_8C")


async def test_row_level_security_on_a_catalog_table_is_refused(env):
    conn, role, _ = env
    await conn.execute("ALTER TABLE %s.cat_a ENABLE ROW LEVEL SECURITY" % SCHEMA)
    await _refused(conn, role, "CHECK_10")


async def test_force_row_level_security_alone_is_refused_too(env):
    conn, role, _ = env
    await conn.execute("ALTER TABLE %s.cat_a FORCE ROW LEVEL SECURITY" % SCHEMA)
    await _refused(conn, role, "CHECK_10")


async def test_a_missing_role_and_an_older_server_are_refused(env):
    conn, role, _ = env
    with pytest.raises(R.Stop, match="does not exist"):
        await R.grant(conn, TABLES, role=role + "_nope", schema=SCHEMA, require_pg17=False, expected=EXPECT, floor=FLOOR)
    if int(await conn.fetchval("SHOW server_version_num")) < 170000:
        with pytest.raises(R.Stop, match="older than PostgreSQL 17"):
            await R.grant(conn, TABLES, role=role, schema=SCHEMA, expected=EXPECT, floor=FLOOR)


async def test_revoke_with_login_still_on_is_a_stop_but_the_revoke_stays(env):
    conn, role, _ = env
    await _grant(conn, role)
    await conn.execute("ALTER ROLE %s LOGIN" % role)
    with pytest.raises(R.Stop, match="login"):
        await R.revoke(conn, TABLES, role=role, schema=SCHEMA, expected=EXPECT, floor=FLOOR)
    assert await _readable(conn, role) == []


async def test_revoke_leaves_another_grantors_grant_and_says_so(env):
    """REVOKE removes only the same grantor's grants: one made by another role survives, and the
    re-read must stop on it."""
    conn, role, other = env
    await _grant(conn, role)
    await conn.execute("GRANT SELECT ON %s.cat_a TO %s WITH GRANT OPTION" % (SCHEMA, other))
    await conn.execute("GRANT USAGE ON SCHEMA %s TO %s" % (SCHEMA, other))
    await conn.execute("SET ROLE %s" % other)
    try:
        await conn.execute("GRANT SELECT ON %s.cat_a TO %s" % (SCHEMA, role))
    finally:
        await conn.execute("RESET ROLE")
    with pytest.raises(R.Stop, match="readable"):
        await R.revoke(conn, TABLES, role=role, schema=SCHEMA, expected=EXPECT, floor=FLOOR)
    assert await _readable(conn, role) == ["xrole_src.cat_a"]


async def test_revoke_with_a_session_still_open_is_a_stop(env):
    import urllib.parse

    import asyncpg

    conn, role, _ = env
    password = secrets.token_hex(16)
    await conn.execute("ALTER ROLE %s LOGIN PASSWORD '%s'" % (role, password))
    url = urllib.parse.urlsplit(DATABASE_URL)
    netloc = "%s:%s@%s" % (role, password, url.hostname + (":%d" % url.port if url.port else ""))
    session = await asyncpg.connect(urllib.parse.urlunsplit(url._replace(netloc=netloc)))
    try:
        await conn.execute("ALTER ROLE %s NOLOGIN PASSWORD NULL" % role)  # NOLOGIN does not end it
        with pytest.raises(R.Stop, match="sessions"):
            await R.revoke(conn, TABLES, role=role, schema=SCHEMA, expected=EXPECT, floor=FLOOR)
    finally:
        await session.close()


def test_main_without_a_database_url_stops(monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert R.main(["grant"]) == 3
    assert "STOP DATABASE_URL is not set" in capsys.readouterr().out


def test_main_reports_a_stop_as_exit_3(monkeypatch, capsys):
    async def stop(mode, dsn, expected, progress):
        raise R.Stop("CHECK_0 not_owned_by_current_user")

    monkeypatch.setenv("DATABASE_URL", "postgresql://x/y")
    monkeypatch.setattr(R, "_run", stop)
    assert R.main(["grant"]) == 3
    assert "rolled back: the role holds nothing new" in capsys.readouterr().out
    assert R.main(["revoke"]) == 3  # it never got to a REVOKE
    assert "NOTHING was revoked" in capsys.readouterr().out


async def test_a_grant_that_did_not_take_is_refused(env):
    """Check 9 is the last word on the grants: here one GRANT is silently dropped (as a non-owner's
    GRANT would be, with only a WARNING), and the run must stop, not export without that table."""
    conn, role, _ = env

    class DropOneGrant:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        async def execute(self, sql, *args):
            if sql.startswith("GRANT SELECT") and '"cat_b"' in sql:
                return "GRANT"
            return await self._inner.execute(sql, *args)

    with pytest.raises(R.Stop, match="CHECK_9"):
        await R.grant(DropOneGrant(conn), TABLES, role=role, schema=SCHEMA, require_pg17=False, expected=EXPECT, floor=FLOOR)
    assert await _readable(conn, role) == []  # rolled back: cat_a's grant is gone too


async def test_a_non_superuser_owner_grants_and_revokes_beside_a_table_it_does_not_own(env, capsys):
    """The review's probe: the R3/R6 one-offs run as the app role, which is not a superuser. With a
    table in the schema that role cannot touch, `REVOKE ... ON ALL TABLES IN SCHEMA` fails outright and
    rolls every revoke back; revoking the catalog tables by name works, and the re-read still runs."""
    import urllib.parse

    import asyncpg

    conn, role, _ = env
    owner = role + "_owner"
    password = secrets.token_hex(16)
    await conn.execute("CREATE ROLE %s LOGIN NOSUPERUSER PASSWORD '%s'" % (owner, password))
    as_owner = None
    try:
        await conn.execute("GRANT USAGE ON SCHEMA %s TO %s" % (SCHEMA, owner))
        for t in ("cat_a", "cat_b"):
            await conn.execute("ALTER TABLE %s.%s OWNER TO %s" % (SCHEMA, t, owner))
        # not_catalog stays the superuser's: the owner holds no privilege at all on it
        url = urllib.parse.urlsplit(DATABASE_URL)
        netloc = "%s:%s@%s" % (owner, password, url.hostname + (":%d" % url.port if url.port else ""))
        as_owner = await asyncpg.connect(urllib.parse.urlunsplit(url._replace(netloc=netloc)))
        assert not await as_owner.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")

        await R.grant(as_owner, TABLES, role=role, schema=SCHEMA, require_pg17=False, expected=EXPECT, floor=FLOOR)
        assert await _readable(conn, role) == ["xrole_src.cat_a", "xrole_src.cat_b"]
        with pytest.raises(asyncpg.InsufficientPrivilegeError):  # the old, schema-wide form
            await as_owner.execute("REVOKE SELECT ON ALL TABLES IN SCHEMA %s FROM %s" % (SCHEMA, role))
        await R.revoke(as_owner, TABLES, role=role, schema=SCHEMA, expected=EXPECT, floor=FLOOR)
        assert await _readable(conn, role) == []
        assert "REVOKED ran_on=2 of=2" in capsys.readouterr().out
    finally:
        if as_owner is not None:
            await as_owner.close()
        await conn.execute("REASSIGN OWNED BY %s TO CURRENT_USER" % owner)
        await conn.execute("DROP OWNED BY %s" % owner)
        await conn.execute("DROP ROLE %s" % owner)


async def test_a_catalog_table_the_revoker_cannot_touch_is_a_stop_and_the_rest_are_revoked(env, capsys):
    """One table's REVOKE failing (here: owned by a role the revoker has no privilege on) does not undo
    the others, and the run stops."""
    import urllib.parse

    import asyncpg

    conn, role, other = env
    owner = role + "_owner"
    password = secrets.token_hex(16)
    await conn.execute("CREATE ROLE %s LOGIN NOSUPERUSER PASSWORD '%s'" % (owner, password))
    as_owner = None
    try:
        await conn.execute("GRANT USAGE ON SCHEMA %s TO %s" % (SCHEMA, owner))
        await conn.execute("ALTER TABLE %s.cat_a OWNER TO %s" % (SCHEMA, owner))
        # cat_a is the revoker's own: a superuser's GRANT on it is recorded as the owner's, so it is revoked
        await conn.execute("GRANT SELECT ON %s.cat_a TO %s" % (SCHEMA, role))
        # cat_b stays the superuser's: the revoker holds no privilege on it, so its REVOKE fails
        await conn.execute("GRANT SELECT ON %s.cat_b TO %s" % (SCHEMA, role))
        url = urllib.parse.urlsplit(DATABASE_URL)
        netloc = "%s:%s@%s" % (owner, password, url.hostname + (":%d" % url.port if url.port else ""))
        as_owner = await asyncpg.connect(urllib.parse.urlunsplit(url._replace(netloc=netloc)))
        with pytest.raises(R.Stop, match="revoke cat_b"):
            await R.revoke(as_owner, TABLES, role=role, schema=SCHEMA, expected=EXPECT, floor=FLOOR)
        out = capsys.readouterr().out
        assert "REVOKE_FAILED cat_b InsufficientPrivilegeError" in out and "REREAD readable" in out
        assert "xrole_src.cat_a" not in await _readable(conn, role)
    finally:
        if as_owner is not None:
            await as_owner.close()
        await conn.execute("REASSIGN OWNED BY %s TO CURRENT_USER" % owner)
        await conn.execute("DROP OWNED BY %s" % owner)
        await conn.execute("DROP ROLE %s" % owner)


def test_main_reports_a_database_error_as_exit_3_with_its_sqlstate_only(monkeypatch, capsys):
    import asyncpg

    async def denied(mode, dsn, expected, progress):
        raise asyncpg.InsufficientPrivilegeError("permission denied for table secret_name on host-x")

    monkeypatch.setenv("DATABASE_URL", "postgresql://x/y")
    monkeypatch.setattr(R, "_run", denied)
    assert R.main(["revoke"]) == 3
    out = capsys.readouterr().out
    assert "STOP InsufficientPrivilegeError sqlstate=42501" in out
    assert "secret_name" not in out and "host-x" not in out


# ------------------------------------------------------------------ pg_stat_statements: PUBLIC reads its two views
async def _steps(conn, role, capsys):
    """(what R3 said, what R6 said, the lines printed)."""
    said = []
    for step in (_grant(conn, role), R.revoke(conn, TABLES, role=role, schema=SCHEMA, expected=EXPECT, floor=FLOOR)):
        try:
            await step
            said.append("")
        except R.Stop as exc:
            said.append(str(exc))
    return (*said, capsys.readouterr().out)


VIEWS = ["xrole_src.pg_stat_statements", "xrole_src.pg_stat_statements_info"]


async def test_the_two_statistics_views_are_printed_and_not_counted(env, capsys):
    conn, role, _ = env
    r3, r6, out = await _steps(conn, role, capsys)  # the control: no extension, and the line is there all the same
    assert (r3, r6) == ("", "") and out.count("READ_8D public_statistics_views_not_counted rows=0\n") == 2
    await conn.execute("CREATE EXTENSION pg_stat_statements SCHEMA %s" % SCHEMA)
    assert sorted(r[0] for r in await conn.fetch(R._readable_sql(public_statistics=True), role)) == VIEWS
    assert await _readable(conn, role) == []
    r3, r6, out = await _steps(conn, role, capsys)
    assert (r3, r6) == ("", "") and "GRANT_DONE" in out and "REVOKE_DONE" in out
    assert out.count("READ_8D public_statistics_views_not_counted rows=2 ") == 2 and all(out.count(v) >= 2 for v in VIEWS)


EXT = "CREATE EXTENSION pg_stat_statements SCHEMA {s}"
#: name: (statements, the relation that counts as readable)
COUNTED = {
    "a_third_view_of_it": ([EXT, "CREATE VIEW {s}.pg_stat_more AS SELECT 1 AS a", "GRANT SELECT ON {s}.pg_stat_more TO PUBLIC",
                            "ALTER EXTENSION pg_stat_statements ADD VIEW {s}.pg_stat_more"], "pg_stat_more"),
    "the_name_without_the_extension": (["CREATE VIEW {s}.pg_stat_statements AS SELECT 1 AS a",
                                        "GRANT SELECT ON {s}.pg_stat_statements TO PUBLIC"], "pg_stat_statements"),
    "no_longer_a_member": ([EXT, "ALTER EXTENSION pg_stat_statements DROP VIEW {s}.pg_stat_statements_info"], "pg_stat_statements_info"),
    "another_extensions": (["CREATE EXTENSION pgcrypto SCHEMA {s}", "CREATE VIEW {s}.pg_stat_statements AS SELECT 1 AS a",
                            "GRANT SELECT ON {s}.pg_stat_statements TO PUBLIC", "ALTER EXTENSION pgcrypto ADD VIEW {s}.pg_stat_statements"],
                           "pg_stat_statements"),
    "a_table_of_the_name": ([EXT, "ALTER EXTENSION pg_stat_statements DROP VIEW {s}.pg_stat_statements_info",
                             "DROP VIEW {s}.pg_stat_statements_info", "CREATE TABLE {s}.pg_stat_statements_info (secret text)",
                             "GRANT SELECT ON {s}.pg_stat_statements_info TO PUBLIC",
                             "ALTER EXTENSION pg_stat_statements ADD TABLE {s}.pg_stat_statements_info"], "pg_stat_statements_info"),
    "a_query_that_reads_a_table": ([EXT, "CREATE OR REPLACE VIEW {s}.pg_stat_statements_info AS SELECT length(secret)::bigint AS dealloc, "
                                    "now() AS stats_reset FROM {s}.not_catalog"], "pg_stat_statements_info"),
    "a_query_that_calls_another_function": ([EXT, "CREATE FUNCTION {s}.f() RETURNS bigint LANGUAGE sql AS 'SELECT 1::bigint'",
                                             "CREATE OR REPLACE VIEW {s}.pg_stat_statements_info AS SELECT {s}.f() AS dealloc, "
                                             "now() AS stats_reset"], "pg_stat_statements_info"),
    "a_query_that_calls_another_extensions_function": ([
        EXT, "CREATE EXTENSION pgcrypto SCHEMA {s}", "CREATE OR REPLACE VIEW {s}.pg_stat_statements_info AS SELECT "
        "length({s}.gen_random_bytes(1))::bigint AS dealloc, now() AS stats_reset"], "pg_stat_statements_info"),
    # an owner can do this: a row on the extension that does not make the function a member of it
    "a_query_that_calls_a_function_that_depends_on_it": ([
        EXT, "CREATE FUNCTION {s}.f() RETURNS bigint LANGUAGE sql AS 'SELECT 1::bigint'",
        "ALTER FUNCTION {s}.f() DEPENDS ON EXTENSION pg_stat_statements", "CREATE OR REPLACE VIEW {s}.pg_stat_statements_info AS "
        "SELECT {s}.f() AS dealloc, now() AS stats_reset"], "pg_stat_statements_info"),
    # initdb's objects leave no pg_depend row, so only the query's text shows them
    **{"a_query_that_reads_%s" % t: ([EXT, "CREATE OR REPLACE VIEW {s}.pg_stat_statements_info AS SELECT count(*) AS dealloc, "
                                      "now() AS stats_reset FROM pg_catalog.%s" % t], "pg_stat_statements_info")
       for t in ("pg_class", "pg_statistic", "pg_authid", "pg_largeobject", "pg_settings")},
    "a_query_that_also_reads_a_catalog": ([EXT, "CREATE OR REPLACE VIEW {s}.pg_stat_statements_info AS SELECT s.dealloc, s.stats_reset FROM "
                                           "{s}.pg_stat_statements_info() s, pg_catalog.pg_class"], "pg_stat_statements_info"),
    "a_query_with_a_condition": ([EXT, "CREATE OR REPLACE VIEW {s}.pg_stat_statements_info AS SELECT s.dealloc, s.stats_reset FROM "
                                  "{s}.pg_stat_statements_info() s WHERE s.dealloc >= 0"], "pg_stat_statements_info"),
    "a_query_with_a_subselect": ([EXT, "CREATE OR REPLACE VIEW {s}.pg_stat_statements_info AS SELECT (SELECT count(*) FROM pg_catalog.pg_class) "
                                  "AS dealloc, s.stats_reset FROM {s}.pg_stat_statements_info() s"], "pg_stat_statements_info"),
    "a_query_with_an_unused_part_before_it": ([
        EXT, "CREATE OR REPLACE VIEW {s}.pg_stat_statements_info AS WITH q AS (SELECT count(*) FROM pg_catalog.pg_class) SELECT pg_stat_statements_info.dealloc, "
        "pg_stat_statements_info.stats_reset FROM {s}.pg_stat_statements_info() pg_stat_statements_info(dealloc, stats_reset)"], "pg_stat_statements_info"),
    "a_query_after_another": ([
        EXT, "CREATE OR REPLACE VIEW {s}.pg_stat_statements_info AS SELECT count(*) AS dealloc, now() AS stats_reset FROM pg_catalog.pg_class UNION ALL SELECT "
        "pg_stat_statements_info.dealloc, pg_stat_statements_info.stats_reset FROM {s}.pg_stat_statements_info() pg_stat_statements_info(dealloc, stats_reset)"],
        "pg_stat_statements_info"),
    "a_query_before_another": ([
        EXT, "CREATE OR REPLACE VIEW {s}.pg_stat_statements_info AS SELECT pg_stat_statements_info.dealloc, pg_stat_statements_info.stats_reset FROM "
        "{s}.pg_stat_statements_info() pg_stat_statements_info(dealloc, stats_reset) UNION ALL SELECT count(*) AS dealloc, now() AS stats_reset FROM pg_catalog.pg_class"],
        "pg_stat_statements_info"),
    "a_second_column_that_reads": ([
        EXT, "CREATE OR REPLACE VIEW {s}.pg_stat_statements_info AS SELECT pg_stat_statements_info.dealloc, (SELECT now() FROM pg_catalog.pg_class LIMIT 1) AS "
        "stats_reset FROM {s}.pg_stat_statements_info() pg_stat_statements_info(dealloc, stats_reset)"], "pg_stat_statements_info"),
    "a_materialized_view_of_the_name": ([
        EXT, "ALTER EXTENSION pg_stat_statements DROP VIEW {s}.pg_stat_statements_info", "DROP VIEW {s}.pg_stat_statements_info",
        "CREATE MATERIALIZED VIEW {s}.pg_stat_statements_info AS SELECT dealloc, stats_reset FROM {s}.pg_stat_statements_info() WITH NO DATA",
        "GRANT SELECT ON {s}.pg_stat_statements_info TO PUBLIC", "ALTER EXTENSION pg_stat_statements ADD MATERIALIZED VIEW {s}.pg_stat_statements_info"],
        "pg_stat_statements_info"),
    "a_function_that_only_depends_on_it": ([EXT, "ALTER EXTENSION pg_stat_statements DROP FUNCTION {s}.pg_stat_statements_info()",
                                            "ALTER FUNCTION {s}.pg_stat_statements_info() DEPENDS ON EXTENSION pg_stat_statements"], "pg_stat_statements_info"),
    # what the server's validators stop at CREATE FUNCTION, written into the row
    **{"a_function_of_it_with_%s" % name: ([
        EXT, "SET allow_system_table_mods = on", "UPDATE pg_proc SET %s WHERE proname = 'pg_stat_statements' AND pronamespace = '{s}'::regnamespace" % change,
        "RESET allow_system_table_mods"], "pg_stat_statements")
       for name, change in (("another_library", "probin = '$libdir/pgcrypto'"), ("another_entry", "prosrc = 'pg_stat_statements_reset'"),
                            ("an_entry_like_it", "prosrc = 'pg_stat_statements_1_3x'"), ("an_entry_that_ends_like_it", "prosrc = 'x_pg_stat_statements_1_3'"))},
    "its_function_called_another_way": ([
        EXT, "CREATE OR REPLACE VIEW {s}.pg_stat_statements AS SELECT * FROM {s}.pg_stat_statements(false)"], "pg_stat_statements"),
    "the_other_views_function": ([EXT, "CREATE OR REPLACE VIEW {s}.pg_stat_statements_info AS SELECT s.dealloc, s.stats_reset FROM "
                                  "(SELECT calls AS dealloc, now() AS stats_reset FROM {s}.pg_stat_statements(true)) s"], "pg_stat_statements_info"),
    # an owner can replace a member function: it stays a member
    "a_function_of_it_replaced": ([EXT, "CREATE OR REPLACE FUNCTION {s}.pg_stat_statements_info(OUT dealloc bigint, OUT stats_reset timestamptz) "
                                   "RETURNS record LANGUAGE sql SECURITY DEFINER AS 'SELECT count(*), now() FROM {s}.not_catalog'"], "pg_stat_statements_info"),
    "a_function_of_it_made_definer": ([EXT, "ALTER FUNCTION {s}.pg_stat_statements_info() SECURITY DEFINER"], "pg_stat_statements_info"),
    "a_function_of_it_with_a_setting": ([EXT, "ALTER FUNCTION {s}.pg_stat_statements_info() SET search_path = public"], "pg_stat_statements_info"),
    "a_function_of_it_in_c_of_another_entry": ([
        EXT, "CREATE OR REPLACE FUNCTION {s}.pg_stat_statements_info(OUT dealloc bigint, OUT stats_reset timestamptz) RETURNS record "
        "LANGUAGE c AS '$libdir/pg_stat_statements', 'pg_stat_statements_reset'"], "pg_stat_statements_info"),
    "a_function_of_it_in_c_of_another_library": ([
        EXT, "CREATE OR REPLACE FUNCTION {s}.pg_stat_statements_info(OUT dealloc bigint, OUT stats_reset timestamptz) RETURNS record "
        "LANGUAGE c AS '$libdir/pgcrypto', 'pg_random_bytes'"], "pg_stat_statements_info"),
    "a_function_of_it_that_is_internal": ([
        EXT, "CREATE OR REPLACE FUNCTION {s}.pg_stat_statements_info(OUT dealloc bigint, OUT stats_reset timestamptz) RETURNS record "
        "LANGUAGE internal AS 'pg_stat_get_wal'"], "pg_stat_statements_info"),
    "a_function_added_to_it": ([EXT, "CREATE FUNCTION {s}.f() RETURNS bigint LANGUAGE sql AS 'SELECT 1::bigint'",
                                "ALTER EXTENSION pg_stat_statements ADD FUNCTION {s}.f()", "CREATE OR REPLACE VIEW {s}.pg_stat_statements_info AS "
                                "SELECT {s}.f() AS dealloc, now() AS stats_reset"], "pg_stat_statements_info"),
    "a_function_that_is_no_longer_a_member": ([EXT, "ALTER EXTENSION pg_stat_statements DROP FUNCTION {s}.pg_stat_statements_info()"],
                                              "pg_stat_statements_info"),
    # no statement makes such a row for a view; the rule does not lean on that
    "a_row_on_it_that_is_not_membership": ([
        EXT, "SET allow_system_table_mods = on", "UPDATE pg_depend SET deptype = 'x' WHERE classid = 'pg_class'::regclass AND "
        "objid = '{s}.pg_stat_statements_info'::regclass AND deptype = 'e'", "RESET allow_system_table_mods"], "pg_stat_statements_info"),
    "owned_with_no_privilege_left": ([EXT, "ALTER VIEW {s}.pg_stat_statements OWNER TO {r}",
                                      "REVOKE ALL ON {s}.pg_stat_statements FROM {r}"], "pg_stat_statements"),
    "owned_through_a_role_with_no_privilege_left": ([
        EXT, "ALTER VIEW {s}.pg_stat_statements OWNER TO {o}", "REVOKE ALL ON {s}.pg_stat_statements FROM {o}", "GRANT {o} TO {r}"],
        "pg_stat_statements"),
    "a_grant_of_its_own": ([EXT, "GRANT SELECT ON {s}.pg_stat_statements TO {r}"], "pg_stat_statements"),
    "a_column_grant_of_its_own": ([EXT, "GRANT SELECT (queryid) ON {s}.pg_stat_statements TO {r}"], "pg_stat_statements"),
    "a_column_grant_to_public": ([EXT, "GRANT SELECT (queryid) ON {s}.pg_stat_statements TO PUBLIC"], "pg_stat_statements"),
    "a_write_of_its_own": ([EXT, "GRANT UPDATE ON {s}.pg_stat_statements TO {r}"], "pg_stat_statements"),
    "more_than_select_to_public": ([EXT, "GRANT REFERENCES ON {s}.pg_stat_statements TO PUBLIC"], "pg_stat_statements"),
    "a_grant_through_a_role": ([EXT, "GRANT SELECT ON {s}.pg_stat_statements TO {o}", "GRANT {o} TO {r}"], "pg_stat_statements"),
    "owned": ([EXT, "ALTER VIEW {s}.pg_stat_statements OWNER TO {r}"], "pg_stat_statements"),
    "owned_through_a_role": ([EXT, "ALTER VIEW {s}.pg_stat_statements OWNER TO {o}", "GRANT {o} TO {r}"], "pg_stat_statements"),
    "not_publics_at_all": ([EXT, "REVOKE SELECT ON {s}.pg_stat_statements FROM PUBLIC", "GRANT SELECT ON {s}.pg_stat_statements TO {r}"],
                           "pg_stat_statements"),
    "anything_else_beside_them": ([EXT, "GRANT SELECT ON {s}.not_catalog TO PUBLIC"], "not_catalog"),
}


@pytest.mark.parametrize("name", sorted(COUNTED))
async def test_anything_but_those_two_views_read_through_public_counts(env, capsys, name):
    conn, role, other = env
    statements, relation = COUNTED[name]
    for statement in statements:
        await conn.execute(statement.format(s=SCHEMA, r=role, o=other))
    assert await _readable(conn, role) == ["%s.%s" % (SCHEMA, relation)]
    r3, r6, out = await _steps(conn, role, capsys)
    assert r3 == "PRE_B readable_before_grant" and r6.startswith("after the REVOKE: readable")
    assert "PRE_B readable_before_grant rows=1 %s.%s\n" % (SCHEMA, relation) in out and "GRANTED" not in out
    assert "REREAD readable rows=1 %s.%s\n" % (SCHEMA, relation) in out


async def test_a_superuser_is_never_through_public_alone(env):
    conn, _, _ = env
    await conn.execute("CREATE EXTENSION pg_stat_statements SCHEMA %s" % SCHEMA)
    me = await conn.fetchval("SELECT current_user::text")
    assert await conn.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = $1", me)
    assert set(VIEWS) <= set(await _readable(conn, me))
    assert await conn.fetch(R._readable_sql(public_statistics=True), me) == []


async def test_check_8_has_the_same_rule_after_the_grant(env, capsys, monkeypatch):
    """PRE_B neutralised: what only CHECK_8 would see. The catalog's own tables are readable by then."""
    conn, role, _ = env
    await conn.execute("CREATE EXTENSION pg_stat_statements SCHEMA %s" % SCHEMA)
    await conn.execute("GRANT SELECT ON %s.not_catalog TO PUBLIC" % SCHEMA)
    real = R._must_be_empty

    async def all_but_pre_b(c, label, sql, *args):
        if not label.startswith("PRE_B"):
            await real(c, label, sql, *args)

    monkeypatch.setattr(R, "_must_be_empty", all_but_pre_b)
    with pytest.raises(R.Stop, match="CHECK_8 "):
        await _grant(conn, role)
    assert "CHECK_8 readable_outside_the_list rows=1 xrole_src.not_catalog\n" in capsys.readouterr().out


async def test_a_view_read_through_a_role_and_not_public_is_in_one_of_the_lists(env):
    """PUBLIC's SELECT is gone, so its privileges are no list at all: that must count, not disappear."""
    conn, role, _ = env
    await conn.execute("CREATE EXTENSION pg_stat_statements SCHEMA %s" % SCHEMA)
    await conn.execute("REVOKE ALL ON %s.pg_stat_statements FROM PUBLIC" % SCHEMA)
    await conn.execute("ALTER ROLE %s INHERIT" % role)
    await conn.execute("GRANT pg_read_all_data TO %s" % role)
    assert "xrole_src.pg_stat_statements" in await _readable(conn, role)
    assert "xrole_src.pg_stat_statements" not in [r[0] for r in await conn.fetch(R._readable_sql(public_statistics=True), role)]


# ------------------------------------------------------------------ the last line says what happened
COMMITTED = "the REVOKE is committed: it ran on %d of the %d relations the role held something on, and %s; the next run is blocked"


class _Conn:
    """The connection, with one thing that goes wrong."""

    def __init__(self, inner, *, lose_commit=False, fail_on=None):
        self._inner, self._lose, self._fail_on = inner, lose_commit, fail_on

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def execute(self, sql, *args):
        import asyncpg

        if self._fail_on and self._fail_on in sql:
            raise asyncpg.InsufficientPrivilegeError("x")
        return await self._inner.execute(sql, *args)

    def transaction(self, **kw):
        outer = not self._inner.is_in_transaction()
        inner, lose = self._inner.transaction(**kw), self._lose

        class Tx:
            async def __aenter__(self):
                return await inner.__aenter__()

            async def __aexit__(self, *exc):
                out = await inner.__aexit__(*exc)
                if outer and lose and exc[0] is None:
                    raise ConnectionError("gone before the answer")
                return out

        return Tx()


async def _step(conn, mode, role, **kw):
    """(exit words, the exception) of one step, as main() words them."""
    progress = R.Progress()
    args = dict({"role": role, "schema": SCHEMA, "expected": EXPECT, "floor": FLOOR, "progress": progress}, **kw)
    if mode == "grant":
        args["require_pg17"] = False
    try:
        await getattr(R, mode)(conn, TABLES, **args)
    except Exception as exc:  # noqa: BLE001
        return progress.words(mode == "grant"), exc
    return progress.words(mode == "grant"), None


@pytest.mark.parametrize("kw", [{"expected": None}, {"expected": ""}, {"expected": "other_db:" + EXPECT.split(":")[1]},
                                {"expected": EXPECT.split(":")[0] + ":somebody"}, {"floor": ["no_such_table"]}, {"role": "no_such_role"}])
async def test_a_refused_revoke_says_that_nothing_was_revoked(env, kw):
    conn, role, _ = env
    assert (await _step(conn, "grant", role))[1] is None
    words, exc = await _step(conn, "revoke", **dict({"role": role}, **kw))
    assert isinstance(exc, R.Stop) and words == "NOTHING was revoked: the role still holds whatever it held; run this step again"
    assert await conn.fetchval("SELECT has_table_privilege($1, 'xrole_src.cat_a', 'SELECT')", role)


async def test_a_revoke_that_failed_before_its_commit_says_so_too(env):
    conn, role, _ = env
    assert (await _step(conn, "grant", role))[1] is None
    words, exc = await _step(_Conn(conn, fail_on="SET LOCAL lock_timeout"), "revoke", role)
    assert exc is not None and words.startswith("NOTHING was revoked")
    assert await conn.fetchval("SELECT has_table_privilege($1, 'xrole_src.cat_a', 'SELECT')", role)


async def test_a_commit_whose_answer_never_came_is_neither_done_nor_not_done(env):
    conn, role, _ = env
    words, exc = await _step(_Conn(conn, lose_commit=True), "grant", role)
    assert isinstance(exc, ConnectionError) and words.startswith("it is NOT KNOWN whether the GRANT was committed")
    words, exc = await _step(_Conn(conn, lose_commit=True), "revoke", role)
    assert isinstance(exc, ConnectionError) and words.startswith("it is NOT KNOWN whether the REVOKE was committed")


async def test_a_revoke_that_could_not_take_one_table_back_says_how_many_it_did(env):
    conn, role, _ = env
    assert (await _step(conn, "grant", role))[1] is None
    words, exc = await _step(_Conn(conn, fail_on='REVOKE SELECT ON "xrole_src"."cat_b"'), "revoke", role)
    assert isinstance(exc, R.Stop) and words == COMMITTED % (1, 2, "it still holds something on 1")
    assert await _readable(conn, role) == ["xrole_src.cat_b"]


async def test_a_stop_after_the_commit_says_that_it_is_committed(env):
    conn, role, _ = env
    assert (await _step(conn, "grant", role))[1] is None
    await conn.execute("ALTER ROLE %s LOGIN" % role)
    words, exc = await _step(conn, "revoke", role)
    assert str(exc) == "after the REVOKE: login" and words == COMMITTED % (2, 2, "it still holds something on 0")
    assert await _readable(conn, role) == []


async def test_a_connection_lost_in_the_re_read_says_that_what_is_left_was_not_read(env):
    conn, role, _ = env
    assert (await _step(conn, "grant", role))[1] is None

    class Lost(_Conn):
        async def fetch(self, sql, *args):
            if sql == R._HELD_SQL:
                if not self._first:
                    raise ConnectionError("gone")
                self._first = False
            return await self._inner.fetch(sql, *args)

    lost = Lost(conn)
    lost._first = True
    words, exc = await _step(lost, "revoke", role)
    assert isinstance(exc, ConnectionError) and words == COMMITTED % (2, 2, "what it still holds was not read")


async def test_a_revoke_that_was_only_a_warning_is_not_counted_as_done(env, capsys):
    """The app may read a table it does not own, and the role holds a grant on it: REVOKE there says WARNING and does nothing."""
    import asyncpg

    conn, role, other = env
    app = "sbx_app_" + secrets.token_hex(4)
    await conn.execute("CREATE ROLE %s LOGIN PASSWORD 'x'" % app)
    try:
        for s in ("GRANT USAGE ON SCHEMA %s TO %s" % (SCHEMA, app), "ALTER TABLE %s.cat_a OWNER TO %s" % (SCHEMA, app),
                  "ALTER TABLE %s.not_catalog OWNER TO %s" % (SCHEMA, app), "GRANT SELECT ON %s.cat_b TO %s" % (SCHEMA, app),
                  "GRANT SELECT ON %s.cat_a, %s.cat_b TO %s" % (SCHEMA, SCHEMA, role)):
            await conn.execute(s)
        mine = await asyncpg.connect(DATABASE_URL, user=app, password="x")
        try:
            words, exc = await _step(mine, "revoke", role, expected="%s:%s" % (DB, app))
        finally:
            await mine.close()
        assert isinstance(exc, R.Stop) and words == COMMITTED % (2, 2, "it still holds something on 1")
        assert "REREAD held rows=1 cat_b" in capsys.readouterr().out
    finally:
        await conn.execute("DROP OWNED BY %s CASCADE" % app)
        await conn.execute("DROP ROLE %s" % app)


async def test_a_revoke_touches_only_what_the_role_holds(env):
    """A catalog table the app may neither revoke on nor read must not block the step when the role holds nothing on it."""
    conn, role, other = env
    ran = []

    class Seen(_Conn):
        async def execute(self, sql, *args):
            ran.append(sql)
            return await self._inner.execute(sql, *args)

    await conn.execute("GRANT SELECT ON %s.cat_a TO %s" % (SCHEMA, role))
    words, exc = await _step(Seen(conn), "revoke", role)
    assert exc is None and [s for s in ran if s.startswith("REVOKE")] == ['REVOKE SELECT ON "xrole_src"."cat_a" FROM "%s"' % role]
    ran.clear()
    words, exc = await _step(Seen(conn), "revoke", role)  # again: nothing held, nothing run, done
    assert exc is None and not [s for s in ran if s.startswith("REVOKE")]


async def test_a_refused_grant_rolled_back(env):
    conn, role, other = env
    await conn.execute("ALTER TABLE %s.cat_b OWNER TO %s" % (SCHEMA, other))
    words, exc = await _step(conn, "grant", role)
    assert isinstance(exc, R.Stop) and words == "rolled back: the role holds nothing new" and await _readable(conn, role) == []


@pytest.mark.parametrize("mode", R.MODES)
def test_main_words_every_stop_by_how_far_the_step_got(monkeypatch, capsys, mode):
    granting = mode.startswith("grant")
    for state in ("before", "inside", "committing", "committed"):
        async def run(mode_, dsn, expected, progress):
            assert (mode_, dsn, expected) == (mode, "postgresql://x/y", "a:b")
            progress.state, progress.done, progress.of = state, 1, 2
            raise (R.Stop("S") if stop else OSError("host-x"))

        monkeypatch.setattr(R, "_run", run)
        monkeypatch.setenv("DATABASE_URL", "postgresql://x/y")
        monkeypatch.setenv("EXPECT_DATABASE", "a:b")
        for stop in (True, False):
            assert R.main([mode]) == 3
            out = capsys.readouterr().out
            expected = R.Progress()
            expected.state, expected.done, expected.of = state, 1, 2
            assert out.startswith("STOP S (" if stop else "STOP OSError sqlstate=- (") and out.endswith("(%s)\n" % expected.words(granting))
            assert "host-x" not in out
            assert ("NOTHING was revoked" in out) is (not granting and state in ("before", "inside"))
            assert ("REVOKE is committed" in out) is (not granting and state == "committed")
    monkeypatch.delenv("DATABASE_URL")
    assert R.main([mode]) == 3
    assert ("rolled back" if granting else "NOTHING was revoked") in capsys.readouterr().out


# ------------------------------------------------------------------ search_path
async def test_an_operator_in_public_answers_for_nothing(env):
    """A role's own search_path, and an = that says yes to everything, in front of pg_catalog's."""
    conn, role, _ = env
    for s in ("CREATE FUNCTION %s.yes(name, text) RETURNS boolean LANGUAGE sql AS 'SELECT true'",
              "CREATE OPERATOR %s.= (LEFTARG = name, RIGHTARG = text, FUNCTION = %s.yes)",
              "CREATE FUNCTION %s.yes(oid, oid) RETURNS boolean LANGUAGE sql AS 'SELECT false'",
              "CREATE OPERATOR %s.= (LEFTARG = oid, RIGHTARG = oid, FUNCTION = %s.yes)",
              "SET search_path = %s, pg_catalog"):
        await conn.execute(s.replace("%s", SCHEMA))
    words, exc = await _step(conn, "grant", role, floor=["no_such_table"])
    assert isinstance(exc, R.Stop) and "lacks what the live one has" in str(exc)
    words, exc = await _step(conn, "grant", "no_such_role")
    assert isinstance(exc, R.Stop) and "does not exist" in str(exc)
    assert (await _step(conn, "grant", role))[1] is None and (await _step(conn, "revoke", role))[1] is None
    # what the checks and the re-read see is the server's, too
    await conn.execute("GRANT SELECT ON %s.not_catalog TO PUBLIC" % SCHEMA)
    words, exc = await _step(conn, "grant", role)
    assert str(exc) == "PRE_B readable_before_grant"
    words, exc = await _step(conn, "revoke", role)
    assert str(exc) == "after the REVOKE: readable"
    assert await conn.fetchval("SHOW search_path") == "%s, pg_catalog" % SCHEMA  # its own comes back

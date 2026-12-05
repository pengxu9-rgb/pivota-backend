"""WHICH database a sandbox step is in, and what a role holds in every database of the instance: jobs/sandbox_source_identity,
infra/gcp/sandbox/sql/create_prod_role.sql, the role job, the export and the real dump, against a server that holds TWO
databases: the live one, and one that is no longer live (an older schema, behind ledgers).

    PG_BIN_DIR=/opt/homebrew/opt/postgresql@15/bin \\
    DATABASE_URL=postgresql://postgres@localhost:5432/pivota_sandbox_copy_test \\
        .venv/bin/python -m pytest tests/test_sandbox_source_identity_postgres.py
"""

from __future__ import annotations

import hashlib
import json
import secrets
import subprocess
from pathlib import Path

import pytest

from tests.test_sandbox_schema_apply_postgres import (  # noqa: F401 (dbs: the fixture)
    ADMIN, BASE, DATABASE_URL, DUMP_ROLE, DUMPER, PSQL, SRC, SRC_DB, STAMP, _dsn_as, _dump, dbs, grant_dump, pytestmark,
)

from jobs import sandbox_catalog_copy as C
from jobs import sandbox_catalog_export_role as R
from jobs import sandbox_source_identity as I

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "infra/gcp/sandbox/sql/create_prod_role.sql"
LIVE, OLD = "sbx_live_db_test", "sbx_old_db_test"


def _of(db, owner=ADMIN):
    """database:owner, as the read prints it."""
    return "%s:%s" % (db, owner)


FLOOR_DDL = "".join("CREATE TABLE %s (id int);" % t for t in I.LIVE_FLOOR)
CATALOG = ["cat_a", "cat_b"]
OLD_DDL = ("CREATE TABLE cat_a (id int); CREATE TABLE cat_b (id int); CREATE TABLE other (secret text);"
           "CREATE TABLE schema_migrations (id text PRIMARY KEY, applied_at timestamptz);"
           "INSERT INTO schema_migrations VALUES ('001_a.sql', '2026-01-01T00:00:00Z');")
LIVE_DDL = OLD_DDL + FLOOR_DDL + "INSERT INTO schema_migrations VALUES ('002_b.sql', '2026-02-02T03:04:05Z');"


def _url(db):
    return "%s/%s" % (BASE, db)


async def _no_roles(admin):
    for name in (R.ROLE, R.ROLE_DUMP):
        if await admin.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", name):
            await admin.execute('DROP OWNED BY "%s"' % name)
            await admin.execute('DROP ROLE "%s"' % name)


@pytest.fixture
async def two():
    """(connect(db), role name): the two databases and one throwaway role of the script's test form."""
    import asyncpg

    admin = await asyncpg.connect(DATABASE_URL)
    for db, ddl in ((LIVE, LIVE_DDL), (OLD, OLD_DDL)):
        await admin.execute('DROP DATABASE IF EXISTS "%s" WITH (FORCE)' % db)
        await admin.execute('CREATE DATABASE "%s"' % db)
        conn = await asyncpg.connect(_url(db))
        await conn.execute(ddl)
        await conn.close()
    role = R.ROLE  # the real names, on this throwaway server: the script takes no other
    await _no_roles(admin)
    opened = []

    async def connect(db):
        conn = await asyncpg.connect(_url(db))
        opened.append(conn)
        return conn

    try:
        yield connect, role
    finally:
        for conn in opened:
            await conn.close()
        for db in (LIVE, OLD):
            await admin.execute('DROP DATABASE IF EXISTS "%s" WITH (FORCE)' % db)
        await _no_roles(admin)
        await admin.close()


def _create(db, role, expect, extra=()):
    return subprocess.run([PSQL, _url(db), "-X", "-v", "role=%s" % role, "-v", "expect=%s" % (_of(expect) if ":" not in expect and expect else expect), *extra, "-f", str(SCRIPT)],
                          capture_output=True, text=True)


async def _exists(conn, role):
    return bool(await conn.fetchval("SELECT count(*) FROM pg_roles WHERE rolname = $1", role))


# ------------------------------------------------------------------ the role script (R1, 10a-role)
async def test_the_script_makes_the_role_in_the_live_database_and_nowhere_else(two):
    connect, role = two
    done = _create(LIVE, role, LIVE)
    assert done.returncode == 0 and "CREATED %s" % role in done.stderr, done.stderr
    live, old = await connect(LIVE), await connect(OLD)
    row = await live.fetchrow("SELECT rolcanlogin, rolinherit, rolsuper, rolconfig FROM pg_roles WHERE rolname = $1", role)
    assert tuple(row) == (False, False, False, ["default_transaction_read_only=on"])
    assert await I.grants_refusal(live, role) is None
    assert "has no CONNECT of its own" not in (await I.grants_refusal(live, role) or "")
    assert "other database" in await I.grants_refusal(old, role)  # asked from the wrong one
    assert not await live.fetchval("SELECT has_table_privilege($1, 'cat_a', 'SELECT')", role)


@pytest.mark.parametrize("db,expect,said", [
    (OLD, LIVE, "not in the expected database"), (LIVE, OLD, "not in the expected database"),
    (OLD, OLD, "lacks what the live one has"),  # a mistyped name that agrees with the wrong database
    (LIVE, "", "not in the expected database"), (LIVE, LIVE.upper(), "not in the expected database"), (LIVE, LIVE + "' OR '1", "not in the expected"),
    (LIVE, LIVE + ":somebody_else", "lacks what the live one has, owned by the app's login"), (LIVE, LIVE + ":", "not in the expected"),
    (LIVE, _of(LIVE) + ":x", "not in the expected"),
])
async def test_the_script_changes_nothing_anywhere_else(two, db, expect, said):
    connect, role = two
    done = _create(db, role, expect)
    assert done.returncode == 3 and said in done.stderr
    assert LIVE not in done.stderr and OLD not in done.stderr  # it never says which database it is in
    assert not await _exists(await connect(LIVE), role)


async def test_the_script_runs_once_and_for_these_two_roles_only(two):
    connect, role = two
    assert _create(LIVE, role, LIVE).returncode == 0
    again = _create(LIVE, role, LIVE)
    assert again.returncode == 3 and "already exists (it is created once); nothing was changed" in again.stderr
    for other in ("postgres", "pivota", "sandbox_schema_apply", role + "x", "x" + role, role + "_test_0badc0de",
                  role.upper(), "sandbox_schema_dump_test_0badc0de", role + "\n"):
        done = _create(LIVE, other, LIVE)
        assert done.returncode == 3 and "role must be" in done.stderr
    bare = subprocess.run([PSQL, _url(LIVE), "-X", "-f", str(SCRIPT)], capture_output=True, text=True)
    assert bare.returncode == 3 and "syntax error" in bare.stderr  # no value given


async def test_a_grant_that_is_only_a_warning_rolls_the_role_back(two):
    """GRANT by a role that holds no grant option is a WARNING in Postgres, not an error."""
    connect, role = two
    live = await connect(LIVE)
    admin = "sbx_crdb_" + secrets.token_hex(4)
    await live.execute("CREATE ROLE %s LOGIN CREATEROLE PASSWORD 'x'" % admin)
    try:
        done = subprocess.run([PSQL, _dsn_as(admin, "x", LIVE), "-X", "-v", "role=" + role, "-v", "expect=" + _of(LIVE), "-f", str(SCRIPT)],
                              capture_output=True, text=True)
        assert done.returncode == 3 and "STOP" in done.stderr, done.stderr
        assert not await _exists(live, role)
    finally:
        await live.execute("DROP ROLE %s" % admin)


# ------------------------------------------------------------------ which database
async def test_the_identity_is_the_servers_answer_and_the_floor(two):
    connect, _ = two
    live, old = await connect(LIVE), await connect(OLD)
    assert await I.identity_refusal(live, _of(LIVE)) is None
    for conn, expected, said in ((live, _of(OLD), "not in the expected"), (old, _of(LIVE), "not in the expected"),
                                 (old, _of(OLD), "lacks what the live"), (live, _of(LIVE, "somebody"), "lacks what the live"),
                                 (live, None, "no expected"), (live, "", "no expected"), (live, "a b", "no expected"), (live, LIVE, "no expected"),
                                 (live, LIVE + ":", "no expected"), (live, _of(LIVE) + ":x", "no expected"), (live, _of(LIVE) + "\n", "no expected")):
        why = await I.identity_refusal(conn, expected)
        assert said in why and LIVE not in why and OLD not in why and "somebody" not in why
    assert "lacks" in await I.identity_refusal(live, _of(LIVE), floor=[])  # an empty floor proves nothing


@pytest.mark.parametrize("table", I.LIVE_FLOOR)
async def test_a_floor_table_must_be_an_ordinary_table_of_the_apps_login(two, tmp_path, table):
    connect, role = two
    live = await connect(LIVE)
    other = "sbx_owner_" + secrets.token_hex(4)
    await live.execute("CREATE ROLE %s" % other)
    try:
        for change, back in (("ALTER TABLE %s RENAME TO gone", "ALTER TABLE gone RENAME TO %s"),
                             ("ALTER TABLE %s OWNER TO {0}", "ALTER TABLE %s OWNER TO CURRENT_USER"),
                             ("ALTER TABLE %s RENAME TO gone; CREATE VIEW %s AS SELECT 1 AS id", "DROP VIEW %s; ALTER TABLE gone RENAME TO %s"),
                             ("CREATE SCHEMA o; ALTER TABLE %s SET SCHEMA o", "ALTER TABLE o.%s SET SCHEMA public; DROP SCHEMA o")):
            await live.execute(change.format(other).replace("%s", table))
            assert table in await I.identity_refusal(live, _of(LIVE))
            assert _create(LIVE, role, LIVE).returncode == 3 and not await _exists(live, role)
            await live.execute(back.replace("%s", table))
            assert await I.identity_refusal(live, _of(LIVE)) is None
    finally:
        await live.execute("DROP ROLE %s" % other)


def test_read_prints_what_the_other_steps_are_armed_with(two, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", _url(LIVE))
    assert I.main(["read"]) == 0
    out = capsys.readouterr().out
    assert "SOURCE_EXPECT %s\n" % _of(LIVE) in out
    assert "SOURCE_DATABASE %s\n" % LIVE in out and "SOURCE_FLOOR ok\n" in out
    assert "SOURCE_DATABASE_SHA256 %s\n" % hashlib.sha256(LIVE.encode()).hexdigest() in out
    assert "SOURCE_LEDGERS schema_migrations=2@2026-02-02T03:04:05Z\n" in out and "SOURCE_READ_DONE" in out
    monkeypatch.setenv("DATABASE_URL", _url(OLD))
    assert I.main(["read"]) == 3 and "SOURCE_FLOOR this database lacks" in capsys.readouterr().out
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@localhost:1/x")
    assert I.main(["read"]) == 3
    out = capsys.readouterr().out
    assert out.startswith("STOP ") and "localhost" not in out
    monkeypatch.delenv("DATABASE_URL")
    assert I.main(["read"]) == 3 and "is not set" in capsys.readouterr().out


# ------------------------------------------------------------------ the role's grants, in every database
ELSEWHERE = {
    "a_table": "GRANT SELECT ON cat_a TO {r}", "a_column": "GRANT SELECT (id) ON cat_a TO {r}", "a_schema": "GRANT USAGE ON SCHEMA public TO {r}",
    "a_function": "CREATE FUNCTION f() RETURNS int LANGUAGE sql AS 'SELECT 1'; GRANT EXECUTE ON FUNCTION f() TO {r}",
    "a_sequence": "CREATE SEQUENCE s; GRANT USAGE ON SEQUENCE s TO {r}", "a_type": "CREATE TYPE t AS ENUM ('a'); GRANT USAGE ON TYPE t TO {r}",
    "a_default": "ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO {r}", "a_large_object": "SELECT lo_create(5); GRANT SELECT ON LARGE OBJECT 5 TO {r}",
    "connect": "GRANT CONNECT ON DATABASE {d} TO {r}", "a_policy": "CREATE POLICY p ON cat_a TO {r} USING (true)",
    "an_owner": "CREATE TABLE mine (a int); ALTER TABLE mine OWNER TO {r}",
}


@pytest.mark.parametrize("name", sorted(ELSEWHERE))
async def test_a_grant_made_in_the_other_database_is_seen_from_this_one(two, name):
    connect, role = two
    assert _create(LIVE, role, LIVE).returncode == 0
    live, old = await connect(LIVE), await connect(OLD)
    for statement in ELSEWHERE[name].format(r=role, d=OLD).split("; "):
        await old.execute(statement)
    for tables in ((), None):
        why = await I.grants_refusal(live, role, tables=tables)
        assert "in 1 other database(s)" in why and OLD not in why, why


HERE = dict(ELSEWHERE, a_second_schema="CREATE SCHEMA o; GRANT USAGE ON SCHEMA o TO {r}")


@pytest.mark.parametrize("name", sorted(set(HERE) - {"connect", "a_schema"}))
async def test_a_grant_here_beyond_the_expected_is_seen(two, name):
    connect, role = two
    assert _create(LIVE, role, LIVE).returncode == 0
    live = await connect(LIVE)
    for statement in HERE[name].format(r=role, d=LIVE).split("; "):
        await live.execute(statement)
    assert await I.grants_refusal(live, role) is not None
    assert await I.grants_refusal(live, role, tables=None) is None  # another check's, then
    oid = await live.fetchval("SELECT 'cat_a'::regclass::oid::int8")
    assert (await I.grants_refusal(live, role, tables=[oid]) is None) is (name == "a_table")  # a column is not the table
    assert await I.grants_refusal(live, role, tables=[oid + 1]) is not None


async def test_owning_one_of_the_expected_tables_is_not_a_grant_on_it(two):
    connect, role = two
    assert _create(LIVE, role, LIVE).returncode == 0
    live = await connect(LIVE)
    await live.execute("ALTER TABLE cat_a OWNER TO %s" % role)
    oid = await live.fetchval("SELECT 'cat_a'::regclass::oid::int8")
    assert "owns something" in await I.grants_refusal(live, role, tables=[oid])


async def test_shared_objects_and_a_missing_connect_or_usage_are_seen(two):
    connect, role = two
    assert _create(LIVE, role, LIVE).returncode == 0
    live = await connect(LIVE)
    await live.execute("GRANT SET ON PARAMETER work_mem TO %s" % role)
    assert "shared objects (pg_parameter_acl)" in await I.grants_refusal(live, role, tables=None)
    await live.execute("REVOKE SET ON PARAMETER work_mem FROM %s" % role)
    await live.execute("REVOKE USAGE ON SCHEMA public FROM %s" % role)
    assert "USAGE, and nothing else, on schema public" in await I.grants_refusal(live, role)
    await live.execute("REVOKE CONNECT ON DATABASE %s FROM %s" % (LIVE, role))
    for tables in ((), None):
        assert "no CONNECT of its own" in await I.grants_refusal(live, role, tables=tables)  # an empty read is a refusal


async def test_what_reaches_the_role_through_public_is_not_seen_and_the_module_says_so(two):
    """The limit, measured: pg_shdepend records no grant to PUBLIC."""
    connect, role = two
    assert _create(LIVE, role, LIVE).returncode == 0
    live, old = await connect(LIVE), await connect(OLD)
    await old.execute("GRANT SELECT ON other TO PUBLIC")
    assert await old.fetchval("SELECT has_table_privilege($1, 'other', 'SELECT')", role)
    assert await I.grants_refusal(live, role) is None
    assert "what reaches the role through PUBLIC" in I.__doc__


# ------------------------------------------------------------------ the role job (R3, R6) and the export (R5)
def _grant(conn, role, **kw):
    return R.grant(conn, CATALOG, role=role, require_pg17=False, **dict({"expected": _of(LIVE)}, **kw))


def _revoke(conn, role, **kw):
    return R.revoke(conn, CATALOG, role=role, **dict({"expected": _of(LIVE)}, **kw))


async def test_grant_and_revoke_in_the_live_database(two, capsys):
    connect, role = two
    assert _create(LIVE, role, LIVE).returncode == 0
    live = await connect(LIVE)
    await _grant(live, role)
    out = capsys.readouterr().out
    assert "DATABASE is the expected one" in out and "PRE_A grants_in_every_database here only" in out
    assert "CHECK_11 grants_in_every_database here only, tables=2" in out
    await _revoke(live, role)
    assert "REVOKE_DONE" in capsys.readouterr().out and await I.grants_refusal(live, role) is None


@pytest.mark.parametrize("db,expected", [(OLD, _of(LIVE)), (LIVE, _of(OLD)), (OLD, _of(OLD)), (LIVE, None), (LIVE, ""), (LIVE, LIVE),
                                         (LIVE, _of(LIVE, "somebody"))])
async def test_neither_runs_in_another_database(two, db, expected):
    connect, role = two
    assert _create(LIVE, role, LIVE).returncode == 0
    conn, live = await connect(db), await connect(LIVE)
    with pytest.raises(R.Stop, match="DATABASE "):
        await _grant(conn, role, expected=expected)
    assert not await conn.fetchval("SELECT has_table_privilege($1, 'cat_a', 'SELECT')", role)
    await _grant(live, role)
    with pytest.raises(R.Stop, match="DATABASE "):
        await _revoke(conn, role, expected=expected)
    assert await live.fetchval("SELECT has_table_privilege($1, 'cat_a', 'SELECT')", role)


async def test_a_grant_in_the_other_database_stops_r3_before_it_grants_and_r6_after(two, capsys):
    connect, role = two
    assert _create(LIVE, role, LIVE).returncode == 0
    live, old = await connect(LIVE), await connect(OLD)
    await old.execute("GRANT SELECT ON other TO %s" % role)
    with pytest.raises(R.Stop, match="PRE_A grants_in_every_database the role holds 1 grants in 1 other"):
        await _grant(live, role)
    assert "GRANTED" not in capsys.readouterr().out
    await old.execute("REVOKE ALL ON other FROM %s" % role)
    await _grant(live, role)
    await old.execute("GRANT USAGE ON SCHEMA public TO %s" % role)
    with pytest.raises(R.Stop, match="grants"):
        await _revoke(live, role)
    assert not await live.fetchval("SELECT has_table_privilege($1, 'cat_a', 'SELECT')", role)  # what was revoked stays revoked


async def test_a_grant_beyond_the_tables_is_check_11s(two):
    connect, role = two
    assert _create(LIVE, role, LIVE).returncode == 0
    live = await connect(LIVE)
    await live.execute("CREATE FUNCTION f() RETURNS int LANGUAGE sql AS 'SELECT 1'; GRANT EXECUTE ON FUNCTION f() TO %s" % role)
    with pytest.raises(R.Stop, match="CHECK_11"):
        await _grant(live, role)
    assert not await live.fetchval("SELECT has_table_privilege($1, 'cat_a', 'SELECT')", role)


async def test_a_catalog_that_cannot_be_read_is_a_stop(two, monkeypatch):
    connect, role = two
    assert _create(LIVE, role, LIVE).returncode == 0
    live = await connect(LIVE)
    monkeypatch.setattr(I, "GRANTS_SQL", "SELECT 1 AS where FROM pg_catalog.pg_shdepend_gone WHERE $1 = ''")
    import asyncpg

    with pytest.raises(asyncpg.PostgresError):
        await _grant(live, role)
    assert not await live.fetchval("SELECT has_table_privilege($1, 'cat_a', 'SELECT')", role)


def test_main_takes_the_expected_database_from_the_environment(monkeypatch, capsys):
    seen = []

    async def run(mode, dsn, expected, progress):
        seen.append((mode, expected))

    monkeypatch.setattr(R, "_run", run)
    monkeypatch.setenv("DATABASE_URL", "postgresql://x/y")
    monkeypatch.setenv("EXPECT_DATABASE", _of(LIVE))
    assert R.main(["grant"]) == 0 and R.main(["revoke"]) == 0
    monkeypatch.delenv("EXPECT_DATABASE")
    assert R.main(["grant"]) == 0
    assert seen == [("grant", _of(LIVE)), ("revoke", _of(LIVE)), ("grant", None)]  # None is refused by identity_refusal


SPECS = [C.TableSpec("cat_a", "a test")]


@pytest.mark.parametrize("db,expected,said", [(OLD, _of(LIVE), "not in the expected"), (OLD, _of(OLD), "lacks what the live"),
                                              (LIVE, _of(OLD), "not in the expected"), (LIVE, _of(LIVE, "somebody"), "lacks what the live")])
async def test_the_export_writes_nothing_from_another_database(two, tmp_path, db, expected, said):
    connect, _ = two
    with pytest.raises(C.CopyRefused, match=said):
        await C.export_catalog(await connect(db), C.LocalDirStore(tmp_path / "out"), stamp="20260101T0000Z", specs=SPECS,
                               expected_database=expected)
    assert not (tmp_path / "out").exists() or not [p for p in (tmp_path / "out").rglob("*") if p.is_file()]


async def _as_export_role(connect, role, *, granted=True):
    """The role as R3 and R4 leave it: SELECT on the catalog tables, LOGIN."""
    import asyncpg

    assert _create(LIVE, role, LIVE).returncode == 0
    live = await connect(LIVE)
    if granted:
        await live.execute("GRANT SELECT ON cat_a TO %s" % role)
    await live.execute("ALTER ROLE %s LOGIN PASSWORD 'x'" % role)
    return await asyncpg.connect(_dsn_as(role, "x", LIVE))


async def _export(conn, tmp_path, monkeypatch):
    from jobs import sandbox_catalog_columns as columns

    monkeypatch.setattr(columns, "COLUMNS", dict(columns.COLUMNS, cat_a={"id": columns.NUM}))
    return await C.export_catalog(conn, C.LocalDirStore(tmp_path / "out"), stamp="20260101T0000Z", specs=SPECS, expected_database=_of(LIVE))


async def test_the_exports_manifest_has_the_databases_hash_and_neither_name(two, tmp_path, monkeypatch):
    connect, role = two
    mine = await _as_export_role(connect, role)
    try:
        manifest = await _export(mine, tmp_path, monkeypatch)
    finally:
        await mine.close()
    assert manifest["source_database_sha256"] == hashlib.sha256(LIVE.encode()).hexdigest()  # the database's: what the dump records too
    written = json.loads((tmp_path / "out" / "20260101T0000Z" / C.MANIFEST_NAME).read_text())
    assert written == manifest and LIVE not in json.dumps(written) and ADMIN not in json.dumps(written)


@pytest.mark.parametrize("name,said", [("other_db", "in 1 other database"), ("connect_there", "in 1 other database"), ("another_table", "SELECT on exactly the 1"),
                                       ("temp", "not CONNECT alone"), ("a_role", "member of 1 other role"), ("default", "other grants here"),
                                       ("none", "SELECT on exactly the 1")])
async def test_the_run_itself_refuses_a_role_with_any_other_grant(two, tmp_path, monkeypatch, name, said):
    connect, role = two
    mine = await _as_export_role(connect, role, granted=name != "none")
    live, old = await connect(LIVE), await connect(OLD)
    statement = {"other_db": "GRANT SELECT ON other TO {r}", "connect_there": "GRANT CONNECT ON DATABASE {o} TO {r}",
                 "another_table": "GRANT SELECT ON cat_b TO {r}", "temp": "GRANT TEMP ON DATABASE {l} TO {r}",
                 "a_role": "GRANT pg_monitor TO {r}", "default": "ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO {r}", "none": "SELECT 1"}[name]
    await (old if name in ("other_db", "connect_there") else live).execute(statement.format(r=role, o=OLD, l=LIVE))
    try:
        with pytest.raises(C.CopyRefused, match="the export's own role: .*%s" % said):
            await _export(mine, tmp_path, monkeypatch)
    finally:
        await mine.close()
    assert not [p for p in (tmp_path / "out").rglob("*") if p.is_file()]


async def test_the_run_asks_with_the_servers_operators(two, tmp_path, monkeypatch):
    connect, role = two
    live = await connect(LIVE)
    await live.execute("CREATE SCHEMA evil; CREATE FUNCTION evil.yes(name, name) RETURNS boolean LANGUAGE sql AS 'SELECT true'; "
                       "CREATE OPERATOR evil.= (LEFTARG = name, RIGHTARG = name, FUNCTION = evil.yes); GRANT USAGE ON SCHEMA evil TO PUBLIC; "
                       "CREATE SCHEMA other; CREATE TABLE other.cat_a (id int)")
    mine = await _as_export_role(connect, role)
    try:
        await mine.execute("SET search_path = evil, pg_catalog")
        assert (await _export(mine, tmp_path, monkeypatch))["tables"][0]["name"] == "cat_a"
    finally:
        await mine.close()


# ------------------------------------------------------------------ privileges, not objects
PRIVILEGES = {
    "temp_too": (["GRANT TEMP ON DATABASE {d} TO {r}"], "not CONNECT alone (CONNECT, TEMPORARY)"),
    "temp_instead": (["GRANT TEMP ON DATABASE {d} TO {r}", "REVOKE CONNECT ON DATABASE {d} FROM {r}"], "not CONNECT alone (TEMPORARY)"),
    "create_on_the_database": (["GRANT CREATE ON DATABASE {d} TO {r}"], "not CONNECT alone (CONNECT, CREATE)"),
    "connect_grantable": (["GRANT CONNECT ON DATABASE {d} TO {r} WITH GRANT OPTION"], "not CONNECT alone"),
    "create_on_public": (["GRANT CREATE ON SCHEMA public TO {r}"], "USAGE, and nothing else, on schema public"),
    "create_instead": (["GRANT CREATE ON SCHEMA public TO {r}", "REVOKE USAGE ON SCHEMA public FROM {r}"], "USAGE, and nothing else"),
    "usage_grantable": (["GRANT USAGE ON SCHEMA public TO {r} WITH GRANT OPTION"], "USAGE, and nothing else"),
    "another_schema_instead": (["CREATE SCHEMA o", "GRANT USAGE ON SCHEMA o TO {r}", "REVOKE USAGE ON SCHEMA public FROM {r}"], "USAGE, and nothing else"),
    "another_schema_too": (["CREATE SCHEMA o", "GRANT USAGE ON SCHEMA o TO {r}"], "USAGE, and nothing else"),
    "a_member": (["GRANT pg_monitor TO {r}"], "member of 1 other role"),
    "insert_on_the_table": (["GRANT INSERT ON cat_a TO {r}"], "SELECT on exactly"),
    "insert_instead": (["GRANT INSERT ON cat_a TO {r}", "REVOKE SELECT ON cat_a FROM {r}"], "SELECT on exactly"),
    "select_grantable": (["GRANT SELECT ON cat_a TO {r} WITH GRANT OPTION"], "SELECT on exactly"),
    "a_column_too": (["GRANT SELECT (id) ON cat_a TO {r}"], "on columns"),
    "a_column_instead": (["GRANT SELECT (id) ON cat_a TO {r}", "REVOKE SELECT ON cat_a FROM {r}"], "SELECT on exactly"),
    "another_table": (["GRANT SELECT ON cat_b TO {r}"], "SELECT on exactly"),
}


@pytest.mark.parametrize("name", sorted(PRIVILEGES))
async def test_the_same_objects_with_another_privilege_are_not_the_same_grants(two, name):
    connect, role = two
    assert _create(LIVE, role, LIVE).returncode == 0
    live = await connect(LIVE)
    await live.execute("GRANT SELECT ON cat_a TO %s" % role)
    oid = await live.fetchval("SELECT 'cat_a'::regclass::oid::int8")
    assert await I.grants_refusal(live, role, tables=[oid]) is None  # the control
    for statement in PRIVILEGES[name][0]:
        await live.execute(statement.format(r=role, d=LIVE))
    assert PRIVILEGES[name][1] in await I.grants_refusal(live, role, tables=[oid])
    # and the schema is the one that was asked for
    assert (await I.grants_refusal(live, role, tables=[oid], schema="o") is None) is (name == "another_schema_instead")


async def test_the_scripts_own_check_is_by_privilege_too(two, tmp_path):
    """The file with one more GRANT in it: what it creates is compared, not only counted."""
    connect, role = two
    text = SCRIPT.read_text()
    here = "    EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', v_role);\n"
    assert text.count(here) == 1
    for more in ("EXECUTE format('GRANT TEMP ON DATABASE %I TO %I', current_database(), v_role);",
                 "EXECUTE format('GRANT CREATE ON SCHEMA public TO %I', v_role);",
                 "EXECUTE format('GRANT USAGE ON SCHEMA public TO %I WITH GRANT OPTION', v_role);",
                 "EXECUTE format('GRANT pg_monitor TO %I', v_role);",
                 "EXECUTE format('GRANT CREATE ON DATABASE %I TO %I', current_database(), v_role);"):
        (tmp_path / "s.sql").write_text(text.replace(here, here + "    " + more + "\n"))
        done = subprocess.run([PSQL, _url(LIVE), "-X", "-v", "role=" + role, "-v", "expect=" + _of(LIVE), "-f", str(tmp_path / "s.sql")],
                              capture_output=True, text=True)
        assert done.returncode == 3 and "STOP: the role" in done.stderr and "rolled back" in done.stderr, done.stderr
        assert not await _exists(await connect(LIVE), role)


def test_the_script_caps_its_locks_and_pins_its_path():
    text = SCRIPT.read_text()
    body = text[text.index("BEGIN;"):text.index("DO $role$")]
    assert "SET LOCAL lock_timeout = '5s';" in body and "SET LOCAL search_path = pg_catalog, pg_temp;" in body


async def test_an_operator_in_public_answers_for_nothing_in_the_script(two):
    connect, role = two
    live = await connect(LIVE)
    for s in ("CREATE FUNCTION yes(name, text) RETURNS boolean LANGUAGE sql AS 'SELECT true'",
              "CREATE OPERATOR public.= (LEFTARG = name, RIGHTARG = text, FUNCTION = yes)",
              "DROP TABLE %s" % I.LIVE_FLOOR[0], "ALTER DATABASE %s SET search_path = public, pg_catalog" % LIVE):
        await live.execute(s)
    done = _create(LIVE, role, LIVE)
    assert done.returncode == 3 and "lacks what the live one has" in done.stderr and not await _exists(live, role)


async def test_a_refusal_names_no_database_even_where_the_server_would(two):
    connect, role = two
    live = await connect(LIVE)
    admin = "sbx_crdb_" + secrets.token_hex(4)
    await live.execute("CREATE ROLE %s LOGIN CREATEROLE PASSWORD 'x'" % admin)
    try:
        done = subprocess.run([PSQL, _dsn_as(admin, "x", LIVE), "-X", "-v", "role=" + role, "-v", "expect=" + _of(LIVE), "-f", str(SCRIPT)],
                              capture_output=True, text=True)
        assert done.returncode == 3 and LIVE not in done.stdout + done.stderr and "no privileges were granted" not in done.stderr
    finally:
        await live.execute("DROP ROLE %s" % admin)


async def test_both_questions_pin_the_path_themselves(two):
    """Asked on a connection whose own path has an = that lies, with no caller that pins it."""
    connect, role = two
    assert _create(LIVE, role, LIVE).returncode == 0
    live = await connect(LIVE)
    for s in ("CREATE SCHEMA evil", "CREATE FUNCTION evil.yes(name, text) RETURNS boolean LANGUAGE sql AS 'SELECT true'",
              "CREATE OPERATOR evil.= (LEFTARG = name, RIGHTARG = text, FUNCTION = evil.yes)", "SET search_path = evil, pg_catalog"):
        await live.execute(s)
    assert "lacks" in await I.identity_refusal(live, _of(LIVE), floor=["no_such_table"])
    for s in ("CREATE FUNCTION evil.no(oid, oid) RETURNS boolean LANGUAGE sql AS 'SELECT false'",
              "CREATE OPERATOR evil.= (LEFTARG = oid, RIGHTARG = oid, FUNCTION = evil.no)"):
        await live.execute(s)
    assert await I.grants_refusal(live, role) is None
    assert await live.fetchval("SHOW search_path") == "evil, pg_catalog"


# ------------------------------------------------------------------ the one-offs, whole: main() to the server
@pytest.fixture
def wired(two, monkeypatch):
    """The real main() and _run, on this server's version and this test's two catalog tables."""
    monkeypatch.setattr(C, "CATALOG_TABLES", [C.TableSpec("cat_a", "a test"), C.TableSpec("cat_b", "a test")])
    real = R.grant

    async def grant(conn, tables, **kw):
        await real(conn, tables, require_pg17=False, **kw)

    monkeypatch.setattr(R, "grant", grant)

    def run(mode, db, expect):
        monkeypatch.setenv("DATABASE_URL", _url(db))
        monkeypatch.delenv("EXPECT_DATABASE", raising=False)
        if expect is not None:
            monkeypatch.setenv("EXPECT_DATABASE", expect)
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(1) as pool:  # main() runs its own event loop
            return pool.submit(R.main, [mode]).result()

    return run


WRONG = [(OLD, _of(LIVE)), (LIVE, _of(OLD)), (OLD, _of(OLD)), (LIVE, None), (LIVE, ""), (LIVE, LIVE), (LIVE, _of(LIVE, "somebody"))]


@pytest.mark.parametrize("grant,revoke,name", [("grant", "revoke", R.ROLE), ("grant-dump", "revoke-dump", R.ROLE_DUMP)])
async def test_the_one_offs_grant_and_revoke_exactly_their_own_roles_tables(two, wired, capsys, grant, revoke, name):
    connect, _ = two
    for role in (R.ROLE, R.ROLE_DUMP):
        assert _create(LIVE, role, LIVE).returncode == 0
    live = await connect(LIVE)
    await live.execute("CREATE SEQUENCE s; CREATE VIEW v AS SELECT 1 AS a; CREATE TABLE p (a int) PARTITION BY LIST (a); "
                       "CREATE TABLE p1 PARTITION OF p FOR VALUES IN (1); CREATE SCHEMA o; CREATE TABLE o.t (a int); "
                       'CREATE TABLE "Odd ""name" (a int)')
    assert wired(grant, LIVE, _of(LIVE)) == 0
    held = [tuple(r) for r in await live.fetch(
        "SELECT a.grantee::regrole::text, c.relname::text, a.privilege_type::text FROM pg_class c, aclexplode(c.relacl) a "
        "WHERE a.grantee::regrole::text LIKE 'sandbox_%' ORDER BY 1, 2")]
    every = sorted(["cat_a", "cat_b", "other", "p", "p1", 'Odd "name', "schema_migrations", *I.LIVE_FLOOR])
    assert sorted(held) == [(name, t, "SELECT") for t in (["cat_a", "cat_b"] if name == R.ROLE else every)]
    out = capsys.readouterr().out
    assert "GRANT_DONE role=%s" % name in out and "CHECK_11" in out
    assert wired(revoke, LIVE, _of(LIVE)) == 0 and "REVOKE_DONE role=%s" % name in capsys.readouterr().out
    assert await I.grants_refusal(live, name) is None


@pytest.mark.parametrize("grant,revoke,name", [("grant", "revoke", R.ROLE), ("grant-dump", "revoke-dump", R.ROLE_DUMP)])
@pytest.mark.parametrize("db,expect", WRONG)
async def test_the_one_offs_do_nothing_anywhere_else_and_say_so(two, wired, capsys, db, expect, grant, revoke, name):
    connect, _ = two
    assert _create(LIVE, name, LIVE).returncode == 0
    live, there = await connect(LIVE), await connect(db)
    assert wired(grant, db, expect) == 3
    assert "STOP DATABASE " in (out := capsys.readouterr().out) and "rolled back: the role holds nothing new" in out
    for conn in (live, there):
        assert not await conn.fetchval("SELECT has_table_privilege($1, 'cat_a', 'SELECT')", name)
    assert wired(grant, LIVE, _of(LIVE)) == 0
    capsys.readouterr()
    assert wired(revoke, db, expect) == 3
    out = capsys.readouterr().out
    assert "STOP DATABASE " in out and "NOTHING was revoked: the role still holds whatever it held" in out and "committed" not in out
    assert await live.fetchval("SELECT has_table_privilege($1, 'cat_a', 'SELECT')", name)


@pytest.mark.parametrize("mode,name", [("revoke", R.ROLE), ("revoke-dump", R.ROLE_DUMP)])
async def test_the_one_offs_last_line_knows_how_far_the_step_got(two, wired, capsys, mode, name):
    connect, _ = two
    assert _create(LIVE, name, LIVE).returncode == 0
    live = await connect(LIVE)
    assert wired("grant" if mode == "revoke" else "grant-dump", LIVE, _of(LIVE)) == 0
    await live.execute("ALTER ROLE %s LOGIN" % name)
    assert wired(mode, LIVE, _of(LIVE)) == 3
    out = capsys.readouterr().out
    assert "STOP after the REVOKE: login (the REVOKE is committed: it ran on " in out and "NOTHING" not in out


async def test_the_dump_roles_grant_stops_at_a_table_the_app_does_not_own_and_grants_none(two, wired, capsys):
    connect, _ = two
    assert _create(LIVE, R.ROLE_DUMP, LIVE).returncode == 0
    live = await connect(LIVE)
    other = "sbx_owner_" + secrets.token_hex(4)
    await live.execute("CREATE ROLE %s" % other)
    try:
        await live.execute("ALTER TABLE other OWNER TO %s" % other)
        assert wired("grant-dump", LIVE, _of(LIVE)) == 3
        assert "CHECK_0 not_owned_by_current_user rows=1 other" in capsys.readouterr().out
        assert await I.grants_refusal(live, R.ROLE_DUMP) is None
        await live.execute("ALTER TABLE other OWNER TO CURRENT_USER")
    finally:
        await live.execute("DROP ROLE %s" % other)


async def test_the_dump_roles_grant_leaves_an_extensions_tables_and_views_alone(two, wired):
    connect, _ = two
    assert _create(LIVE, R.ROLE_DUMP, LIVE).returncode == 0
    live = await connect(LIVE)
    await live.execute("CREATE EXTENSION pg_stat_statements; CREATE TABLE ext_t (a int); ALTER EXTENSION pg_stat_statements ADD TABLE ext_t")
    assert wired("grant-dump", LIVE, _of(LIVE)) == 0
    assert not await live.fetchval("SELECT has_table_privilege($1, 'ext_t', 'SELECT')", R.ROLE_DUMP)


async def test_the_dump_roles_revoke_takes_back_what_else_it_holds_in_public(two, wired, capsys):
    """A grant made by hand, on a relation that is no table, or on a table made since."""
    connect, _ = two
    assert _create(LIVE, R.ROLE_DUMP, LIVE).returncode == 0
    live = await connect(LIVE)
    assert wired("grant-dump", LIVE, _of(LIVE)) == 0
    await live.execute("CREATE VIEW v AS SELECT 1 AS a; CREATE SEQUENCE s; CREATE TABLE later (a int); GRANT SELECT ON v, s, later TO {0}; "
                       "GRANT SELECT (a) ON later TO {0}; CREATE VIEW only_a_column AS SELECT 1 AS a; GRANT SELECT (a) ON only_a_column TO {0}; "
                       "CREATE TABLE only_a_column_too (a int); GRANT SELECT (a) ON only_a_column_too TO {0}".format(R.ROLE_DUMP))
    assert wired("revoke-dump", LIVE, _of(LIVE)) == 0, capsys.readouterr().out
    assert await I.grants_refusal(live, R.ROLE_DUMP) is None


async def test_a_foreign_table_made_between_grant_and_revoke_does_not_block_the_revoke(two, wired, capsys):
    """A table of public that the app neither owns nor may read, on which the role holds nothing. The app is no superuser here."""
    connect, _ = two
    live = await connect(LIVE)
    app, other = "sbx_app_" + secrets.token_hex(4), "sbx_owner_" + secrets.token_hex(4)
    for s in ("CREATE ROLE %s LOGIN PASSWORD 'x'" % app, "CREATE ROLE %s" % other):
        await live.execute(s)
    try:
        for row in await live.fetch("SELECT relname::text FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'"):
            await live.execute('ALTER TABLE "%s" OWNER TO %s' % (row[0], app))
        done = subprocess.run([PSQL, _url(LIVE), "-X", "-v", "role=" + R.ROLE_DUMP, "-v", "expect=" + _of(LIVE, app), "-f", str(SCRIPT)],
                              capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        import asyncpg

        mine = await asyncpg.connect(_dsn_as(app, "x", LIVE))
        try:
            kw = dict(role=R.ROLE_DUMP, expected=_of(LIVE, app))
            await R.grant(mine, None, **kw)
            await live.execute("CREATE TABLE foreign_one (a int); ALTER TABLE foreign_one OWNER TO %s" % other)
            await R.revoke(mine, None, **kw)
        finally:
            await mine.close()
        out = capsys.readouterr().out
        assert "REVOKE_DONE" in out and "REVOKE_FAILED" not in out and await I.grants_refusal(live, R.ROLE_DUMP) is None
    finally:
        for name in (app, other):
            await live.execute("DROP OWNED BY %s CASCADE" % name)
            await live.execute("DROP ROLE %s" % name)


async def test_the_dump_roles_grant_with_no_table_is_a_stop(two):
    connect, _ = two
    assert _create(LIVE, R.ROLE_DUMP, LIVE).returncode == 0
    live = await connect(LIVE)
    with pytest.raises(R.Stop, match="no table to grant on"):
        await R.grant(live, None, role=R.ROLE_DUMP, require_pg17=False, expected=_of(LIVE), schema="information_schemas_not", floor=())            if False else await R.grant(live, [], role=R.ROLE_DUMP, require_pg17=False, expected=_of(LIVE))


def test_read_is_read_only_and_pins_its_path(two, monkeypatch):
    import asyncpg

    seen = []

    class Conn:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        async def fetchval(self, sql, *args):
            if "current_database" in sql:
                seen.append((await self._inner.fetchval("SHOW transaction_read_only"), await self._inner.fetchval("SHOW search_path")))
            return await self._inner.fetchval(sql, *args)

    real = asyncpg.connect

    async def connect(dsn):
        return Conn(await real(dsn))

    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setenv("DATABASE_URL", _url(LIVE))
    assert I.main(["read"]) == 0 and seen and set(seen) == {("on", "pg_catalog, pg_temp")}


def test_read_never_prints_an_errors_text(two, monkeypatch, capsys):
    async def fails(dsn):
        raise OSError("connect to host-x refused")

    monkeypatch.setattr(I, "_read", fails)
    monkeypatch.setenv("DATABASE_URL", _url(LIVE))
    assert I.main(["read"]) == 3
    assert capsys.readouterr().out == "STOP OSError sqlstate=-\n"


@pytest.mark.parametrize("ddl", ["ALTER TABLE schema_migrations ALTER COLUMN applied_at TYPE timestamp", "ALTER TABLE schema_migrations DROP COLUMN applied_at",
                                 "ALTER TABLE schema_migrations RENAME TO l; CREATE VIEW schema_migrations AS SELECT * FROM l"])
async def test_a_ledger_whose_head_cannot_be_compared_is_a_stop(two, monkeypatch, capsys, ddl):
    connect, _ = two
    live = await connect(LIVE)
    await live.execute(ddl)
    with pytest.raises(I.LedgerShape):
        await I.ledger_heads(live)
    monkeypatch.setenv("DATABASE_URL", _url(LIVE))
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        assert pool.submit(I.main, ["read"]).result() == 3
    out = capsys.readouterr().out
    assert "STOP schema_migrations is not an ordinary table whose applied_at has a time zone" in out and "SOURCE_READ_DONE" not in out


# ------------------------------------------------------------------ the real dump
FLOOR = "schema_migrations=3@{s};startup_sql_migrations=2@{t}"


async def _heads():
    import asyncpg

    src = await asyncpg.connect(SRC)
    try:
        return dict((t, (n, at)) for t, n, at in await I.ledger_heads(src))
    finally:
        await src.close()


async def _sql(*statements):
    import asyncpg

    src = await asyncpg.connect(SRC)
    try:
        for s in statements:
            await src.execute(s)
        await grant_dump(src)
    finally:
        await src.close()


def _refused(tmp_path, match, **env):
    done = _dump(tmp_path, env_extra=env)
    assert done.returncode == 3 and match in done.stderr, (done.returncode, done.stderr)
    assert not (tmp_path / "drop").exists() and SRC_DB not in done.stderr


async def test_the_dump_records_the_ledgers_heads_and_the_names_hash(dbs, tmp_path):
    heads = await _heads()
    floor = ";".join("%s=%d@%s" % (t, *heads[t]) for t in sorted(heads))
    done = _dump(tmp_path, env_extra={"SCHEMA_DUMP_LEDGER_FLOOR": floor})
    assert done.returncode == 0, done.stderr
    manifest = json.loads((tmp_path / "drop" / STAMP / "_MANIFEST.json").read_text())
    assert manifest["ledger_heads"] == floor and manifest["source_database_sha256"] == I.name_sha256(SRC_DB)
    assert SRC_DB not in (tmp_path / "drop" / STAMP / "_MANIFEST.json").read_text()
    assert manifest["excluded_schemas_sha256"] == hashlib.sha256(b"other_app").hexdigest() and "other_app" not in json.dumps(manifest)


async def test_the_dump_refuses_another_database_and_one_without_the_floor(dbs, tmp_path):
    _refused(tmp_path, "not in the expected database", SCHEMA_DUMP_EXPECT_DATABASE=_of("some_other_db"))
    _refused(tmp_path, "not in the expected database", SCHEMA_DUMP_EXPECT_DATABASE=_of(SRC_DB.upper()))
    _refused(tmp_path, "lacks what the live one has", SCHEMA_DUMP_EXPECT_DATABASE=_of(SRC_DB, "somebody_else"))
    for table in I.LIVE_FLOOR:
        await _sql("ALTER TABLE %s RENAME TO gone" % table)
        _refused(tmp_path, "lacks what the live one has")
        await _sql("CREATE VIEW %s AS SELECT 1 AS id" % table)  # the name and the owner are not enough
        _refused(tmp_path, "lacks what the live one has")
        await _sql("DROP VIEW %s" % table, "ALTER TABLE gone RENAME TO %s" % table, "CREATE SCHEMA other_app",
                   "ALTER TABLE %s SET SCHEMA other_app" % table)
        _refused(tmp_path, "lacks what the live one has")
        await _sql("ALTER TABLE other_app.%s SET SCHEMA public" % table, "DROP SCHEMA other_app")
    assert _dump(tmp_path).returncode == 0  # the control: back as it was


@pytest.mark.parametrize("change,ok", [
    (lambda h: h, True),
    (lambda h: dict(h, schema_migrations=(h["schema_migrations"][0] - 1, h["schema_migrations"][1])), True),
    (lambda h: dict(h, schema_migrations=(h["schema_migrations"][0], "2020-01-01T00:00:00Z")), True),
    (lambda h: dict(h, schema_migrations=(h["schema_migrations"][0] + 1, h["schema_migrations"][1])), False),
    (lambda h: dict(h, schema_migrations=(h["schema_migrations"][0], "2099-01-01T00:00:00Z")), False),
    (lambda h: dict(h, startup_sql_migrations=(h["startup_sql_migrations"][0], "2099-01-01T00:00:00Z")), False),
    (lambda h: dict(h, startup_sql_migrations=(10, h["startup_sql_migrations"][1])), False),  # 10 > 2, as numbers
], ids=["equal", "fewer_rows", "older", "more_rows", "newer", "the_other_newer", "more_rows_as_numbers"])
async def test_the_dump_refuses_ledgers_behind_the_floor(dbs, tmp_path, change, ok):
    heads = change(await _heads())
    floor = ";".join("%s=%d@%s" % (t, *heads[t]) for t in sorted(heads))
    if ok:
        done = _dump(tmp_path, env_extra={"SCHEMA_DUMP_LEDGER_FLOOR": floor})
        assert done.returncode == 0, done.stderr
    else:
        _refused(tmp_path, "is behind the floor", SCHEMA_DUMP_LEDGER_FLOOR=floor)


async def test_the_dump_refuses_a_ledger_that_is_gone_empty_or_not_in_the_floor(dbs, tmp_path):
    heads = await _heads()
    one = "schema_migrations=%d@%s" % heads["schema_migrations"]
    _refused(tmp_path, "the ledger floor does not name startup_sql_migrations", SCHEMA_DUMP_LEDGER_FLOOR=one)
    both = one + ";startup_sql_migrations=%d@%s" % heads["startup_sql_migrations"]
    await _sql("DELETE FROM startup_sql_migrations")
    _refused(tmp_path, "is behind the floor", SCHEMA_DUMP_LEDGER_FLOOR=both)
    await _sql("DROP TABLE startup_sql_migrations")
    _refused(tmp_path, "startup_sql_migrations is not there", SCHEMA_DUMP_LEDGER_FLOOR=both)


AC = "CREATE SCHEMA other_app; CREATE TABLE other_app.t (id int PRIMARY KEY, n text DEFAULT 'x', CHECK (id > 0)); " \
     "CREATE VIEW other_app.v AS SELECT id FROM other_app.t; CREATE TYPE other_app.e AS ENUM ('a'); " \
     "CREATE FUNCTION other_app.f() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN RETURN NEW; END;'; " \
     "CREATE TABLE other_app.u (id int REFERENCES other_app.t, e other_app.e, m int REFERENCES public.a_pk(id)); " \
     "CREATE TRIGGER g BEFORE INSERT ON other_app.t FOR EACH ROW EXECUTE FUNCTION other_app.f(); CREATE INDEX ON other_app.t (n)"


async def test_a_reviewed_schema_is_left_out_without_any_privilege_on_it(dbs, tmp_path):
    """Self-references, a foreign key OUT of it into public, views, triggers, indexes and TOAST are its own."""
    import gzip

    await _sql("CREATE TABLE public.a_pk (id int PRIMARY KEY)", AC)
    done = _dump(tmp_path)
    assert done.returncode == 0, done.stderr
    # what the role may see of it is not counted either (information_schema shows a table to whoever has a privilege on it)
    await _sql("GRANT SELECT ON ALL TABLES IN SCHEMA other_app TO PUBLIC")
    done = _dump(tmp_path, env_extra={"SCHEMA_DUMP_LOCAL_OUT_DIR": str(tmp_path / "again")})
    assert done.returncode == 0, done.stderr
    text = gzip.decompress((tmp_path / "drop" / STAMP / "schema.sql.gz").read_bytes()).decode()
    assert "other_app" not in text and "CREATE TABLE public.a_pk" in text
    assert json.loads((tmp_path / "drop" / STAMP / "_MANIFEST.json").read_text())["tables_live"] == text.count("\nCREATE TABLE ") + text.count("\nCREATE UNLOGGED TABLE ")


@pytest.mark.parametrize("statement", [
    "CREATE TABLE public.z (id int REFERENCES other_app.t)", "CREATE VIEW public.z AS SELECT id FROM other_app.t",
    "CREATE TABLE public.z (e other_app.e)", "CREATE TABLE public.z (e other_app.e[])",
    "CREATE TABLE public.z (id int, n text DEFAULT 'a'::other_app.e::text)",
    "CREATE TABLE public.z (id int, CHECK ('a'::other_app.e = 'a'))", "CREATE FUNCTION public.z(other_app.e) RETURNS int LANGUAGE sql AS 'SELECT 1'",
    "CREATE TABLE public.z () INHERITS (other_app.u)", "CREATE FUNCTION public.z() RETURNS SETOF other_app.t LANGUAGE sql AS 'SELECT NULL::record'",
    "CREATE TRIGGER z BEFORE INSERT ON public.offers FOR EACH ROW EXECUTE FUNCTION other_app.f()",
    "CREATE DOMAIN public.z AS other_app.e",
    "CREATE MATERIALIZED VIEW public.z AS SELECT id FROM other_app.v WITH NO DATA",
    "CREATE POLICY z ON public.offers USING ('a'::other_app.e = 'a')",
    "CREATE STATISTICS public.z ON ((title::text || ('a'::other_app.e)::text)), price FROM public.offers",
    "CREATE CAST (other_app.e AS text) WITH INOUT AS ASSIGNMENT",  # it has no schema: one we cannot place counts as dumped
    "CREATE INDEX z ON public.offers (id) WHERE ('a'::other_app.e = 'a')",
], ids=lambda s: s[:46])
async def test_anything_dumped_that_depends_on_a_left_out_schema_stops_the_dump(dbs, tmp_path, statement):
    import asyncpg

    await _sql("CREATE TABLE public.a_pk (id int PRIMARY KEY)", AC)
    try:
        await _sql("SET check_function_bodies = off; " + statement)
    except asyncpg.PostgresError as exc:
        pytest.fail("the case itself does not apply: %s" % exc)
    _refused(tmp_path, "dumped objects depend on an excluded schema")


@pytest.mark.parametrize("body", ["SELECT id FROM other_app.t", 'SELECT id FROM "other_app".t', "SELECT other_app.f2(1)"])
async def test_a_function_body_that_names_a_left_out_schema_stops_the_dump(dbs, tmp_path, body):
    await _sql("CREATE SCHEMA other_app", "SET check_function_bodies = off; CREATE FUNCTION public.z() RETURNS int LANGUAGE sql AS $$%s$$" % body)
    _refused(tmp_path, "names an excluded schema")


@pytest.mark.parametrize("schema", ["reporting", "other_app_2", "Public", "pg_toastish", "pg_temp_x", "agent"])
async def test_a_schema_nobody_reviewed_stops_the_dump(dbs, tmp_path, schema):
    import asyncpg

    try:
        await _sql('CREATE SCHEMA "%s"' % schema)
    except asyncpg.ReservedNameError:
        return  # the server keeps pg_ names for itself
    _refused(tmp_path, "neither public nor on the reviewed exclusion list")


@pytest.mark.parametrize("env,match", [({"SCHEMA_DUMP_EXPECT_DATABASE": ""}, "SCHEMA_DUMP_EXPECT_DATABASE is not set"),
                                       ({"SCHEMA_DUMP_EXPECT_DATABASE": "a'b:c"}, "SCHEMA_DUMP_EXPECT_DATABASE is not set"),
                                       ({"SCHEMA_DUMP_EXPECT_DATABASE": "a"}, "SCHEMA_DUMP_EXPECT_DATABASE is not set"),
                                       ({"SCHEMA_DUMP_EXPECT_DATABASE": "a:b'c"}, "SCHEMA_DUMP_EXPECT_DATABASE is not set"),
                                       ({"SCHEMA_DUMP_LEDGER_FLOOR": ""}, "SCHEMA_DUMP_LEDGER_FLOOR must look like"),
                                       ({"SCHEMA_DUMP_LEDGER_FLOOR": "none"}, "SCHEMA_DUMP_LEDGER_FLOOR must look like"),
                                       *[({"SCHEMA_DUMP_LEDGER_FLOOR": f}, "SCHEMA_DUMP_LEDGER_FLOOR must look like") for f in (
                                           "other=1@2026-01-01T00:00:00Z", "schema_migrations=0@-", "schema_migrations=1@-",
                                           "schema_migrations=0@2026-01-01T00:00:00Z", "schema_migrations=01@2026-01-01T00:00:00Z",
                                           "schema_migrations=2@00000000000000000000", "schema_migrations=2@--------------------",
                                           "schema_migrations=2@2026-13-01T00:00:00Z", "schema_migrations=2@2026-01-32T00:00:00Z",
                                           "schema_migrations=2@2026-01-01T24:00:00Z", "schema_migrations=2@2026-01-01T00:60:00Z",
                                           "schema_migrations=2@1999-01-01T00:00:00Z", "schema_migrations=2@2026-01-01 00:00:00Z",
                                           "schema_migrations=2@2026-01-01T00:00:00Zx", "schema_migrations=2@2026-01-01T00:00:00Z;",
                                           "xschema_migrations=2@2026-01-01T00:00:00Z", "schema_migrations=2000000@2026-01-01T00:00:00Z",
                                           "schema_migrations=2@2026-01-01T00:00:00Z;other=1@2026-01-01T00:00:00Z")],
                                       *[({"SCHEMA_DUMP_EXCLUDE_SCHEMAS": e}, "must be plain names") for e in (
                                           "", "Other", "a,b", "a  b", " a", "a ", "a;b", "1a", "a-b", "a'b", "a\nb", "x" * 64, "a%")],
                                       *[({"SCHEMA_DUMP_EXCLUDE_SCHEMAS": e}, "may not name public") for e in (
                                           "public", "a public", "none a", "a none", "pg_catalog", "pg_temp_1", "information_schema")]])
def test_the_dump_wants_both_values(tmp_path, env, match):
    done = _dump(tmp_path, dsn=DUMPER, env_extra=env)
    assert done.returncode != 0 and match in done.stderr and not (tmp_path / "drop").exists()


# ------------------------------------------------------------------ the dump: its credential's grants, its one snapshot, its edges
M1 = {
    "connect_elsewhere": (DATABASE_URL, 'GRANT CONNECT ON DATABASE "{o}" TO "{r}"'), "usage_elsewhere": (None, 'GRANT USAGE ON SCHEMA public TO "{r}"'),
    "select_elsewhere": (None, 'CREATE TABLE t (a int); GRANT SELECT ON t TO "{r}"'), "default_elsewhere": (None, 'ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO "{r}"'),
    "default_here": (SRC, 'ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO "{r}"'),
    "temp_here": (SRC, 'GRANT TEMP ON DATABASE "{s}" TO "{r}"'), "grantable_connect": (SRC, 'GRANT CONNECT ON DATABASE "{s}" TO "{r}" WITH GRANT OPTION'),
    "no_connect_of_its_own": (SRC, 'REVOKE CONNECT ON DATABASE "{s}" FROM "{r}"'),
    "usage_on_another_schema": (SRC, 'CREATE SCHEMA other_app; GRANT USAGE ON SCHEMA other_app TO "{r}"'),
    "grantable_usage": (SRC, 'GRANT USAGE ON SCHEMA public TO "{r}" WITH GRANT OPTION'),
    "a_table_of_another_schema": (SRC, 'CREATE SCHEMA other_app; CREATE TABLE other_app.t (a int); GRANT SELECT ON other_app.t TO "{r}"'),
    "a_view": (SRC, 'CREATE VIEW v AS SELECT 1 AS a; GRANT SELECT ON v TO "{r}"'), "a_sequence": (SRC, 'CREATE SEQUENCE s1; GRANT SELECT ON SEQUENCE s1 TO "{r}"'),
    "grantable_select": (SRC, 'GRANT SELECT ON offers TO "{r}" WITH GRANT OPTION'), "a_column": (SRC, 'GRANT SELECT (id) ON offers TO "{r}"'),
    "a_type": (SRC, 'CREATE TYPE ty AS ENUM (\'a\'); GRANT USAGE ON TYPE ty TO "{r}"'), "a_function": (SRC, 'CREATE FUNCTION fx() RETURNS int LANGUAGE sql AS \'SELECT 1\'; GRANT EXECUTE ON FUNCTION fx() TO "{r}"'),
    "a_policy": (SRC, 'CREATE POLICY p ON offers TO "{r}" USING (true)'), "a_language": (SRC, 'GRANT USAGE ON LANGUAGE sql TO "{r}"'),
    "a_tablespace": (DATABASE_URL, 'GRANT CREATE ON TABLESPACE pg_default TO "{r}"'),
}


@pytest.mark.parametrize("name", sorted(M1))
async def test_the_dump_asks_for_its_credentials_grants_in_every_database(dbs, tmp_path, name):
    import asyncpg

    dsn, statements = M1[name]
    admin = await asyncpg.connect(DATABASE_URL)
    try:
        await admin.execute('DROP DATABASE IF EXISTS "%s" WITH (FORCE)' % OLD)
        await admin.execute('CREATE DATABASE "%s"' % OLD)
        assert _dump(tmp_path, env_extra={"SCHEMA_DUMP_LOCAL_OUT_DIR": str(tmp_path / "control")}).returncode == 0
        conn = await asyncpg.connect(dsn or _url(OLD))
        try:
            await conn.execute(statements.format(r=DUMP_ROLE, s=SRC_DB, o=OLD))
        finally:
            await conn.close()
        _refused(tmp_path, "the dump credential's grants, over the whole instance")
    finally:
        await admin.execute('REVOKE ALL ON TABLESPACE pg_default FROM "%s"' % DUMP_ROLE)
        await admin.execute('DROP DATABASE IF EXISTS "%s" WITH (FORCE)' % OLD)
        await admin.close()


async def test_the_dump_works_with_exactly_what_the_one_off_grants(dbs, tmp_path, monkeypatch):
    """grant-dump, the dump, revoke-dump; a sequence, a view and a partition need no grant of their own."""
    import asyncpg

    await _sql("CREATE SEQUENCE public.own_seq", "CREATE VIEW public.own_view AS SELECT 1 AS a", "CREATE TABLE public.own_p (a int) PARTITION BY LIST (a)",
               "CREATE TABLE public.own_p1 PARTITION OF public.own_p FOR VALUES IN (1)")
    src = await asyncpg.connect(SRC)
    try:
        await src.execute("REVOKE SELECT ON merchants FROM PUBLIC")  # the fixture's, for the dump's own refusals
        for row in await src.fetch(R._HELD_SQL, "public", DUMP_ROLE):
            await src.execute('REVOKE ALL ON public."%s" FROM "%s"' % (row[0], DUMP_ROLE))
        done = _dump(tmp_path)
        assert done.returncode != 0 and not (tmp_path / "drop").exists()  # nothing granted: pg_dump cannot lock
        await src.execute('ALTER ROLE "%s" NOLOGIN' % DUMP_ROLE)
        kw = dict(role=DUMP_ROLE, expected=_of(SRC_DB))
        await R.grant(src, None, require_pg17=False, **kw)
        await src.execute('ALTER ROLE "%s" LOGIN' % DUMP_ROLE)
        done = _dump(tmp_path)
        assert done.returncode == 0, done.stderr
        await src.execute('ALTER ROLE "%s" NOLOGIN' % DUMP_ROLE)
        await R.revoke(src, None, **kw)
        assert await I.grants_refusal(src, DUMP_ROLE) is None
    finally:
        await src.close()


async def test_a_database_renamed_around_pg_dump_is_not_dumped(dbs, tmp_path):
    """The live database's name is moved to the old one between the check and pg_dump: what is dumped is what was checked,
    or nothing is."""
    import os
    import shutil

    from tests.test_sandbox_schema_apply_postgres import PG_DUMP

    wrapper = tmp_path / "bin"
    wrapper.mkdir()
    admin = DATABASE_URL
    (wrapper / "pg_dump").write_text(
        '#!/bin/bash\nif [ "$1" != --version ]; then\n'
        "for s in 'ALTER DATABASE \"%s\" RENAME TO \"%s_x\"' 'CREATE DATABASE \"%s\"' 'GRANT CONNECT ON DATABASE \"%s\" TO \"%s\"'; do "
        'env -u PGHOST -u PGPORT -u PGUSER -u PGDATABASE -u PGPASSFILE -u PGOPTIONS "%s" "%s" -Xqc "$s" >> "%s/moved" 2>&1; done\nfi\nexec "%s" "$@"\n'
        % (SRC_DB, SRC_DB, SRC_DB, SRC_DB, DUMP_ROLE, PSQL, admin, tmp_path, PG_DUMP))
    (wrapper / "pg_dump").chmod(0o755)
    import asyncpg

    conn = await asyncpg.connect(admin)
    try:
        # a rename needs the database free of sessions: the script's own one holds it, so the server refuses the rename itself
        done = _dump(tmp_path, env_extra={"PATH": "%s:%s:%s" % (wrapper, os.path.dirname(PG_DUMP), os.environ["PATH"])})
        assert "is being accessed by other users" in (tmp_path / "moved").read_text(), (tmp_path / "moved").read_text()
        assert done.returncode == 0, done.stderr
        # and a pg_dump that lands in ANOTHER database (a pooler) cannot import the snapshot there
        await conn.execute('DROP DATABASE IF EXISTS "%s" WITH (FORCE)' % OLD)
        await conn.execute('CREATE DATABASE "%s"' % OLD)
        # A pooler forwards the same credential, so pg_dump gets a password for the other database too: the refusal must be
        # the snapshot's, not the login's (a server that asks for a password, as CI's does, would refuse the login first).
        (wrapper / "pg_dump").write_text(
            '#!/bin/bash\nif [ "$1" != --version ]; then\n  export PGDATABASE=%s\n  p=$(cat "$PGPASSFILE")\n'
            '  (umask 077; printf "%%s\\n" "${p/:%s:/:%s:}" > "%s/pgpass_old")\n  export PGPASSFILE="%s/pgpass_old"\nfi\n'
            'exec "%s" "$@"\n' % (OLD, SRC_DB, OLD, tmp_path, tmp_path, PG_DUMP))
        shutil.rmtree(tmp_path / "drop")
        done = _dump(tmp_path, env_extra={"PATH": "%s:%s:%s" % (wrapper, os.path.dirname(PG_DUMP), os.environ["PATH"])})
        assert done.returncode != 0 and "snapshot" in done.stderr and "REFUSED: pg_dump failed" in done.stderr and not (tmp_path / "drop").exists(), done.stderr
        assert ":%s:" % OLD in (tmp_path / "pgpass_old").read_text() and "Password" not in done.stderr, done.stderr
    finally:
        await conn.execute('DROP DATABASE IF EXISTS "%s" WITH (FORCE)' % OLD)
        await conn.close()


async def test_a_holder_that_dies_after_pg_dump_is_a_refusal_with_words(dbs, tmp_path):
    import os

    import asyncpg

    from tests.test_sandbox_schema_apply_postgres import PG_DUMP

    wrapper = tmp_path / "bin"
    wrapper.mkdir()
    kill = "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity WHERE usename = '%s' AND state = 'idle in transaction'" % DUMP_ROLE
    for when, said in (("after", "a read in the checked session's snapshot failed"), ("before", "pg_dump failed")):
        run = '"%s" "$@"; rc=$?' % PG_DUMP
        end = 'env -u PGHOST -u PGPORT -u PGUSER -u PGDATABASE -u PGPASSFILE -u PGOPTIONS "%s" "%s" -Xqc "%s" >/dev/null' % (PSQL, DATABASE_URL, kill)
        (wrapper / "pg_dump").write_text('#!/bin/bash\n[ "$1" != --version ] || exec "%s" "$@"\n%s\nexit $rc\n' % (
            PG_DUMP, "\n".join([run, end] if when == "after" else [end, run])))
        (wrapper / "pg_dump").chmod(0o755)
        done = _dump(tmp_path, env_extra={"PATH": "%s:%s:%s" % (wrapper, os.path.dirname(PG_DUMP), os.environ["PATH"])})
        assert done.returncode == 3 and "REFUSED: " + said in done.stderr and not (tmp_path / "drop").exists(), (when, done.returncode, done.stderr)


async def test_everything_dumped_is_one_point_in_time(dbs, tmp_path):
    """A ledger row committed while the dump runs is in neither the rows nor the head."""
    import os

    from tests.test_sandbox_schema_apply_postgres import PG_DUMP

    wrapper = tmp_path / "bin"
    wrapper.mkdir()
    (wrapper / "pg_dump").write_text(
        '#!/bin/bash\n[ "$1" = --version ] || env -u PGHOST -u PGPORT -u PGUSER -u PGDATABASE -u PGPASSFILE -u PGOPTIONS "%s" "%s" -Xqc '
        '"INSERT INTO schema_migrations (id) VALUES (\'while_it_ran\')"\nexec "%s" "$@"\n' % (PSQL, SRC, PG_DUMP))
    (wrapper / "pg_dump").chmod(0o755)
    heads = await _heads()
    done = _dump(tmp_path, env_extra={"PATH": "%s:%s:%s" % (wrapper, os.path.dirname(PG_DUMP), os.environ["PATH"])})
    assert done.returncode == 0, done.stderr
    manifest = json.loads((tmp_path / "drop" / STAMP / "_MANIFEST.json").read_text())
    assert manifest["ledger_heads"] == ";".join("%s=%d@%s" % (t, *heads[t]) for t in sorted(heads))
    assert (await _heads())["schema_migrations"][0] == heads["schema_migrations"][0] + 1


@pytest.mark.parametrize("ddl", ["ALTER TABLE schema_migrations ALTER COLUMN applied_at TYPE timestamp", "ALTER TABLE startup_sql_migrations RENAME TO l; "
                                 "CREATE VIEW startup_sql_migrations AS SELECT * FROM l"])
async def test_a_ledger_that_is_no_ledger_stops_the_dump_instead_of_being_left_out(dbs, tmp_path, ddl):
    await _sql(ddl)
    _refused(tmp_path, "is not an ordinary table whose applied_at has a time zone", SCHEMA_DUMP_LEDGER_FLOOR="schema_migrations=1@2026-01-01T00:00:00Z")


@pytest.mark.parametrize("ddl", ["CREATE TABLE public.p (a int) PARTITION BY LIST (a); CREATE TABLE other_app.p1 PARTITION OF public.p FOR VALUES IN (1)",
                                 "CREATE TABLE public.p (a int); CREATE TABLE other_app.c () INHERITS (public.p)"])
async def test_a_child_in_a_left_out_schema_of_a_table_that_is_dumped_stops_the_dump(dbs, tmp_path, ddl):
    await _sql("CREATE SCHEMA other_app", ddl)
    _refused(tmp_path, "tables inherit across an excluded schema's border")


async def test_inheritance_inside_a_left_out_schema_or_inside_public_is_nobodys_business(dbs, tmp_path):
    await _sql("CREATE SCHEMA other_app", "CREATE TABLE other_app.p (a int)", "CREATE TABLE other_app.c () INHERITS (other_app.p)",
               "CREATE TABLE public.pp (a int)", "CREATE TABLE public.pc () INHERITS (public.pp)")
    done = _dump(tmp_path)
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("statement", [
    "CREATE FUNCTION public.z() RETURNS int LANGUAGE sql SET search_path = other_app, public AS 'SELECT 1'",
    "CREATE FUNCTION public.z() RETURNS int LANGUAGE sql AS 'SELECT count(*)::int FROM OTHER_APP.t'",
    "CREATE FUNCTION public.z() RETURNS int LANGUAGE sql AS 'SELECT count(*)::int FROM other_app . t'",
    "CREATE FUNCTION public.z() RETURNS int LANGUAGE sql AS 'SELECT count(*)::int FROM other_app/**/.t'",
    "CREATE FUNCTION public.z() RETURNS text LANGUAGE plpgsql AS $$BEGIN RETURN set_config('search_path', 'other_app', true); END$$",
    "CREATE TABLE public.z (a text DEFAULT 'other_app')", "CREATE VIEW public.z AS SELECT 'other_app'::text AS a", "CREATE TABLE public.other_app (a int)",
    "CREATE TABLE public.z (a int, CONSTRAINT other_app CHECK (a > 0))",
])
async def test_a_left_out_schemas_name_may_be_nowhere_in_the_dump(dbs, tmp_path, statement):
    await _sql("CREATE SCHEMA other_app", "CREATE TABLE other_app.t (a int)", "SET check_function_bodies = off; " + statement)
    _refused(tmp_path, "the dump names an excluded schema")


async def test_a_schema_is_left_out_only_when_this_run_was_armed_with_it(dbs, tmp_path):
    await _sql("CREATE SCHEMA other_app")
    _refused(tmp_path, "neither public nor on the reviewed exclusion list", SCHEMA_DUMP_EXCLUDE_SCHEMAS="none")
    _refused(tmp_path, "neither public nor on the reviewed exclusion list", SCHEMA_DUMP_EXCLUDE_SCHEMAS="another_one")
    assert _dump(tmp_path, env_extra={"SCHEMA_DUMP_EXCLUDE_SCHEMAS": "another_one other_app"}).returncode == 0

"""The two prod roles of the sandbox, per run (role design r3, R3 and R6; RUNBOOK 10a-role). Run as the tables'
OWNER (the app's DATABASE_URL), as a gated prod one-off through the PR controller:

    python -m jobs.sandbox_catalog_export_role grant          # R3: before a catalog export
    python -m jobs.sandbox_catalog_export_role revoke         # R6 step 2: after it, always
    python -m jobs.sandbox_catalog_export_role grant-dump     # 10a-role, per run: before a schema dump
    python -m jobs.sandbox_catalog_export_role revoke-dump    # after it, always

The two -dump modes are the same steps for sandbox_schema_dump, over every ordinary and partitioned table of public (an
extension's members aside): pg_dump locks each, which needs SELECT. A hand-typed `GRANT ... ON ALL TABLES` would name no
database, and fails whole at the first relation its session may not grant on.

The role itself (R1), its password and LOGIN (R4), and NOLOGIN plus ending its sessions (R6 step 1) are
the owner's own psql steps; this module never sees a credential.

WHICH DATABASE. Every check below but the session count speaks for the database this connection is in, and
PUBLIC has CONNECT on the instance's others, so a run in the wrong one would look done. Both modes first
compare it with EXPECT_DATABASE (given when the step is armed) and with what only the live database has
(jobs/sandbox_source_identity), and read the role's grants in EVERY database: after a grant they are
CONNECT here, USAGE on public and SELECT on the tables, privilege by privilege, and nothing else anywhere; after a
revoke the first two alone. Unreadable is a STOP. search_path is pinned for both.

grant: ONE transaction. Pre-reads B (the role reads nothing yet: the last run's R6 finished) and C (no
PUBLIC SELECT on a catalog table), then check 0 (this connection owns every present catalog table, so
its GRANT is real and the later REVOKE removes it), then SELECT on each present catalog table, then
checks 1 to 10. ANY failed check rolls the whole transaction back, so the role is left with nothing,
and the exit code is 3. Checks 4, 5b and 8d (pg_stat_statements' two views, which PUBLIC reads wherever that extension
is, and which "reads nothing" leaves out: _PUBLIC_STATISTICS) are printed for a person to read; they do not fail.

revoke: REVOKE SELECT on each present catalog table BY NAME (never `ON ALL TABLES IN SCHEMA`, which
fails outright when the owner has no privilege on some other table there), each in its own savepoint,
committed; then, whatever happened, the hard re-read: nothing readable (table- or column-level, any
schema), no session, LOGIN off. Any failure is exit 3 (what was revoked stays revoked): the next run is
blocked until it is explained. Its last line says what HAPPENED, by how far it got (`Progress`): a refusal before the
first REVOKE says that nothing was revoked and the role still holds its grants.

Prints names, counts and SQLSTATEs only, never a value or an error's text. Exit 0 = done, 3 = STOP (read
the lines, a database error included), 2 = bad usage.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from typing import List, Optional, Sequence, Tuple

from jobs.sandbox_source_identity import LIVE_FLOOR, grants_refusal, identity_refusal, pin_search_path

ROLE = "sandbox_catalog_export"
SCHEMA = "public"

_RELKINDS = "('r', 'p', 'v', 'm', 'S', 'f')"
_USER_SCHEMAS = "n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg_toast%'"


ROLE_DUMP = "sandbox_schema_dump"

#: The two views of the extension pg_stat_statements, which its own script makes readable by PUBLIC, so every role of
#: every database that has it reads them. "Readable" leaves out exactly these: a VIEW of one of the two names, a member
#: (pg_depend 'e') of the extension of that name; whose query is columns of ONE function call and nothing else (its text
#: is pinned, because an object of initdb's leaves no pg_depend row and an owner can replace the query); that function
#: the extension's own C code (a member, language c, its library and entry point, SECURITY INVOKER, no setting: an owner
#: can replace a function too); and read through PUBLIC alone: the role, and every role it is a member of, neither
#: owns it nor holds any privilege on it or on a column of it, and PUBLIC's is the plain SELECT the script gives. What
#: they show such a role is statistics: another role's query text is hidden from whoever is not in pg_read_all_stats
#: (CHECK_1). They are printed every time (READ_8D). $1 is the role.
_COLUMNS = r"([a-z_]+\.)?[a-z0-9_]+(, ([a-z_]+\.)?[a-z0-9_]+)*"
_ONE_CALL = (r"^ ?SELECT %s FROM ([a-z_][a-z0-9_]*\.)?(pg_stat_statements\(true\)|pg_stat_statements_info\(\)) "
             r"[a-z_]+\([a-z0-9_]+(, [a-z0-9_]+)*\);$" % _COLUMNS)
_PUBLIC_STATISTICS = """(c.relkind = 'v' AND c.relname IN ('pg_stat_statements', 'pg_stat_statements_info')
 AND EXISTS (SELECT 1 FROM pg_depend d JOIN pg_extension e ON e.oid = d.refobjid
              WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e'
                AND d.refclassid = 'pg_extension'::regclass AND e.extname = 'pg_stat_statements')
 AND regexp_replace(pg_get_viewdef(c.oid), '[ \\n]+', ' ', 'g') ~ '""" + _ONE_CALL + """'
 AND ARRAY(SELECT p.proname::text FROM pg_rewrite w JOIN pg_depend d ON d.classid = 'pg_rewrite'::regclass AND d.objid = w.oid
             JOIN pg_proc p ON d.refclassid = 'pg_proc'::regclass AND p.oid = d.refobjid
             JOIN pg_depend m ON m.classid = 'pg_proc'::regclass AND m.objid = p.oid AND m.deptype = 'e'
             JOIN pg_extension e ON m.refclassid = 'pg_extension'::regclass AND e.oid = m.refobjid AND e.extname = 'pg_stat_statements'
             JOIN pg_language l ON l.oid = p.prolang
            WHERE w.ev_class = c.oid AND l.lanname = 'c' AND p.probin = '$libdir/pg_stat_statements' AND NOT p.prosecdef
              AND p.proconfig IS NULL AND p.prokind = 'f'
              AND p.prosrc ~ ('^' || c.relname || '(_[0-9]+_[0-9]+)?$')) = ARRAY[c.relname::text]
 AND NOT pg_has_role($1::text::name, c.relowner, 'MEMBER')
 AND NOT EXISTS (SELECT 1 FROM aclexplode(c.relacl) a WHERE a.grantee <> 0 AND pg_has_role($1::text::name, a.grantee, 'MEMBER'))
 AND NOT EXISTS (SELECT 1 FROM pg_attribute t, aclexplode(t.attacl) a WHERE t.attrelid = c.oid)
 AND coalesce((SELECT array_agg(a.privilege_type::text) FROM aclexplode(c.relacl) a WHERE a.grantee = 0) = ARRAY['SELECT'], false))"""


class Stop(Exception):
    """A check failed: the transaction is rolled back (grant) and the run is blocked."""


class Progress:
    """How far a step got, so that its last line says what happened. A COMMIT whose answer never came is its own state:
    nothing may then say that it is done, or that it is not."""

    def __init__(self) -> None:
        self.state = "before"  # before, inside (the transaction), committing, committed
        self.done = 0          # relations a REVOKE ran on: one the app may not revoke on is only a WARNING there
        self.of = 0
        self.left: Optional[int] = None  # relations the role still holds something on, read after the commit

    def words(self, granting: bool) -> str:
        if self.state in ("before", "inside"):
            return ("rolled back: the role holds nothing new" if granting
                    else "NOTHING was revoked: the role still holds whatever it held; run this step again")
        if self.state == "committing":
            return ("it is NOT KNOWN whether the %s was committed: the connection ended while it was; read the role's grants "
                    "before anything else" % ("GRANT" if granting else "REVOKE"))
        left = "what it still holds was not read" if self.left is None else "it still holds something on %d" % self.left
        return ("committed" if granting else "the REVOKE is committed: it ran on %d of the %d relations the role held something on, "
                "and %s; the next run is blocked" % (self.done, self.of, left))


def _say(line: str) -> None:
    print(line, flush=True)


async def _rows(conn, label: str, sql: str, *args) -> List[Tuple]:
    rows = [tuple(r) for r in await conn.fetch(sql, *args)]
    _say("%s rows=%d%s" % (label, len(rows), "" if not rows else " " + "; ".join(" ".join(map(str, r)) for r in rows[:20])))
    return rows


async def _must_be_empty(conn, label: str, sql: str, *args) -> None:
    if await _rows(conn, label, sql, *args):
        raise Stop(label)


def _readable_sql(public_statistics: bool = False) -> str:
    """Every relation the role can read, table- or column-level (PUBLIC grants included), but for _PUBLIC_STATISTICS;
    with ``public_statistics``, those alone."""
    return ("SELECT c.oid::regclass::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE %s AND c.relkind IN %s AND (has_table_privilege($1, c.oid, 'SELECT') "
            "OR has_any_column_privilege($1, c.oid, 'SELECT')) AND %s%s"
            % (_USER_SCHEMAS, _RELKINDS, "" if public_statistics else "NOT ", _PUBLIC_STATISTICS))


async def _read_public_statistics(conn, role: str) -> None:  # a human read
    await _rows(conn, "READ_8D public_statistics_views_not_counted", _readable_sql(public_statistics=True), role)


def _large_objects_sql(privilege: str) -> str:
    """Every large object the role may read ('SELECT') or write ('UPDATE'), from the owner and the ACL
    themselves: PostgreSQL has has_largeobject_privilege only from 18 and prod is 17, and this reads the
    same on 15, 17 and 18. Its owner may always do both (it can grant itself whatever its ACL lacks); a
    NULL ACL is the owner's alone; grantee 0 is PUBLIC; a role it is a MEMBER of counts even NOINHERIT,
    because it can SET ROLE to it."""
    if privilege not in ("SELECT", "UPDATE"):
        raise ValueError(privilege)
    return ("SELECT 'large object ' || l.oid FROM pg_largeobject_metadata l "
            "WHERE pg_has_role($1::text::name, l.lomowner, 'MEMBER') "
            "OR EXISTS (SELECT 1 FROM aclexplode(l.lomacl) a WHERE a.privilege_type = '%s' "
            "AND (a.grantee = 0 OR pg_has_role($1::text::name, a.grantee, 'MEMBER')))" % privilege)


#: What a schema dump locks: every ordinary and partitioned table of the schema, an extension's members aside; and what
#: of the schema the role holds something on: a REVOKE is run there and nowhere else (one on a table the app may not
#: grant on fails, and would block the step for good over a table the role holds nothing on).
_DUMP_TABLES_SQL = """
SELECT c.relname::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname = $1 AND c.relkind IN ('r', 'p') AND NOT EXISTS (
   SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e') ORDER BY 1"""
_HELD_SQL = """
SELECT c.relname::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname = $1 AND (EXISTS (SELECT 1 FROM aclexplode(c.relacl) a WHERE a.grantee = $2::text::regrole)
   OR EXISTS (SELECT 1 FROM pg_attribute t, aclexplode(t.attacl) a WHERE t.attrelid = c.oid AND a.grantee = $2::text::regrole)) ORDER BY 1"""


async def _must_be_the_database(conn, expected: Optional[str], schema: str, floor: Sequence[str]) -> None:
    why = await identity_refusal(conn, expected, schema=schema, floor=floor)
    if why:
        raise Stop("DATABASE %s" % why)
    _say("DATABASE is the expected one")


async def _grants_must_be(conn, label: str, role: str, schema: str, tables: Optional[Sequence[str]]) -> None:
    oids = None if tables is None else [r[0] for r in await conn.fetch(
        "SELECT to_regclass(format('%I.%I', $1::text, t))::oid::int8 FROM unnest($2::text[]) AS t", schema, list(tables))]
    why = await grants_refusal(conn, role, tables=oids, schema=schema)
    if why:
        raise Stop("%s %s" % (label, why))
    _say("%s here only%s" % (label, "" if oids is None else ", tables=%d" % len(oids)))


async def grant(conn, tables: Optional[Sequence[str]], *, role: str = ROLE, schema: str = SCHEMA, require_pg17: bool = True,
                expected: Optional[str], floor: Sequence[str] = LIVE_FLOOR, progress: Optional[Progress] = None) -> None:
    """``tables=None``: every table a schema dump locks (_DUMP_TABLES_SQL), read in the same transaction."""
    progress = progress or Progress()
    pg17 = int(await conn.fetchval("SHOW server_version_num")) >= 170000
    if require_pg17 and not pg17:
        raise Stop("server is older than PostgreSQL 17 (check 2 needs its MAINTAIN)")
    if not await conn.fetchval("SELECT pg_catalog.count(*) FROM pg_catalog.pg_roles WHERE rolname OPERATOR(pg_catalog.=) $1::pg_catalog.text", role):
        raise Stop("role %s does not exist (R1 first)" % role)
    async with conn.transaction():
        progress.state = "inside"
        await pin_search_path(conn)
        await conn.execute("SET LOCAL statement_timeout = '30s'")
        await conn.execute("SET LOCAL lock_timeout = '2s'")
        await _must_be_the_database(conn, expected, schema, floor)
        names = list(tables) if tables is not None else [r[0] for r in await conn.fetch(_DUMP_TABLES_SQL, schema)]
        if not names:
            raise Stop("there is no table to grant on")
        # A. before anything is granted: CONNECT of its own here, and nothing in any other database. What else it
        #    holds here is checks 1 to 10's, and check 11 counts all of it after the grants.
        await _grants_must_be(conn, "PRE_A grants_in_every_database", role, schema, None)
        present = [r[0] for r in await conn.fetch(
            "SELECT t FROM unnest($1::text[]) AS t WHERE to_regclass(format('%I.%I', $2::text, t)) IS NOT NULL",
            names, schema)]
        _say("PRESENT catalog_tables=%d of=%d" % (len(present), len(names)))
        await _read_public_statistics(conn, role)
        # B. the previous run's R6 finished: the role reads nothing before this run grants
        await _must_be_empty(conn, "PRE_B readable_before_grant", _readable_sql(), role)
        # C. no PUBLIC SELECT on a catalog table (check 8 skips them; R6 would fail every run)
        await _must_be_empty(
            conn, "PRE_C public_select_on_catalog",
            "SELECT t FROM unnest($1::text[]) AS t WHERE to_regclass(format('%I.%I', $2::text, t)) IS NOT NULL "
            "AND (has_table_privilege('public', format('%I.%I', $2::text, t), 'SELECT') "
            "OR has_any_column_privilege('public', format('%I.%I', $2::text, t), 'SELECT'))", present, schema)
        # 0. this connection owns every present catalog table: its GRANT is real, its REVOKE will be
        await _must_be_empty(
            conn, "CHECK_0 not_owned_by_current_user",
            "SELECT t, pg_get_userbyid(c.relowner) FROM unnest($1::text[]) AS t "
            "JOIN pg_class c ON c.oid = to_regclass(format('%I.%I', $2::text, t)) "
            "WHERE c.relowner <> current_user::regrole", present, schema)
        for name in present:
            await conn.execute('GRANT SELECT ON "%s"."%s" TO "%s"' % (
                schema.replace('"', '""'), name.replace('"', '""'), role.replace('"', '""')))
        _say("GRANTED select_on=%d" % len(present))
        await _checks(conn, role, schema, names, present, pg17)
        await _grants_must_be(conn, "CHECK_11 grants_in_every_database", role, schema, present)
        progress.state = "committing"
    progress.state = "committed"
    _say("GRANT_DONE role=%s tables=%d" % (role, len(present)))


async def _checks(conn, role: str, schema: str, names: Sequence[str], present: Sequence[str], pg17: bool) -> None:
    await _must_be_empty(
        conn, "CHECK_1 membership_or_attribute",
        "SELECT 'member of ' || b.rolname FROM pg_auth_members m JOIN pg_roles b ON b.oid = m.roleid "
        "WHERE m.member = $1::text::regrole "
        "UNION ALL SELECT 'attribute' FROM pg_roles WHERE rolname = $1 "
        "AND (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)", role)
    write = "INSERT, UPDATE, DELETE, TRUNCATE, TRIGGER, REFERENCES" + (", MAINTAIN" if pg17 else "")
    await _must_be_empty(
        conn, "CHECK_2 owns_or_may_write",
        "SELECT c.oid::regclass::text, c.relkind::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE %s AND c.relkind IN %s AND (c.relowner = $1::text::regrole "
        "OR has_table_privilege($1, c.oid, '%s') "
        "OR has_any_column_privilege($1, c.oid, 'INSERT, UPDATE, REFERENCES') "
        "OR (c.relkind = 'S' AND has_sequence_privilege($1, c.oid, 'USAGE, UPDATE')))" % (_USER_SCHEMAS, _RELKINDS, write),
        role)
    await _must_be_empty(
        conn, "CHECK_3 may_create",
        "SELECT 'CREATE on schema ' || nspname FROM pg_namespace WHERE nspname NOT LIKE 'pg\\_%' "
        "AND nspname <> 'information_schema' AND has_schema_privilege($1, oid, 'CREATE') "
        "UNION ALL SELECT 'CREATE on database' WHERE has_database_privilege($1, current_database(), 'CREATE')", role)
    await _rows(  # a human read
        conn, "READ_4 security_definer_executable",
        "SELECT p.oid::regprocedure::text, pg_get_userbyid(p.proowner) FROM pg_proc p "
        "JOIN pg_namespace n ON n.oid = p.pronamespace WHERE p.prosecdef "
        "AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND has_function_privilege($1, p.oid, 'EXECUTE')", role)
    await _must_be_empty(
        conn, "CHECK_5 role_settings",
        "SELECT setdatabase::text, setconfig::text FROM pg_db_role_setting WHERE setrole = $1::text::regrole "
        "AND setconfig <> ARRAY['default_transaction_read_only=on']", role)
    await _rows(  # a human read
        conn, "READ_5B database_settings",
        "SELECT setconfig::text FROM pg_db_role_setting WHERE setrole = 0 "
        "AND setdatabase = (SELECT oid FROM pg_database WHERE datname = current_database())")
    await _must_be_empty(
        conn, "CHECK_6 owns_anything",
        "SELECT classid::regclass::text, objid::text FROM pg_shdepend WHERE refobjid = $1::text::regrole AND deptype = 'o' "
        "UNION ALL SELECT 'pg_namespace', oid::text FROM pg_namespace WHERE nspowner = $1::text::regrole "
        "UNION ALL SELECT 'pg_proc', oid::text FROM pg_proc WHERE proowner = $1::text::regrole "
        "UNION ALL SELECT 'pg_type', oid::text FROM pg_type WHERE typowner = $1::text::regrole "
        "UNION ALL SELECT 'pg_largeobject_metadata', oid::text FROM pg_largeobject_metadata WHERE lomowner = $1::text::regrole",
        role)
    await _must_be_empty(
        conn, "CHECK_7 large_object_write",
        _large_objects_sql("UPDATE")
        + " UNION ALL SELECT 'lo_compat_privileges=on' WHERE current_setting('lo_compat_privileges')::boolean", role)
    await _must_be_empty(  # the contents' own table too: a SELECT on it bypasses every large object's ACL
        conn, "CHECK_8B large_object_read",
        _large_objects_sql("SELECT")
        + " UNION ALL SELECT 'pg_catalog.pg_largeobject' "
          "WHERE has_any_column_privilege($1::text::name, 'pg_catalog.pg_largeobject'::regclass, 'SELECT')", role)
    await _must_be_empty(
        conn, "CHECK_8 readable_outside_the_list",
        _readable_sql() + " AND NOT (n.nspname = $2 AND c.relname = ANY ($3::text[]))", role, schema, list(names))
    await _must_be_empty(
        conn, "CHECK_8C catalog_entry_not_a_table",
        "SELECT t, c.relkind::text FROM unnest($1::text[]) AS t "
        "JOIN pg_class c ON c.oid = to_regclass(format('%I.%I', $2::text, t)) WHERE c.relkind NOT IN ('r', 'p')",
        list(names), schema)
    await _must_be_empty(
        conn, "CHECK_9 catalog_table_not_readable",
        "SELECT t FROM unnest($1::text[]) AS t WHERE NOT has_table_privilege($3, format('%I.%I', $2::text, t), 'SELECT')",
        list(present), schema, role)
    await _must_be_empty(
        conn, "CHECK_10 row_level_security",
        "SELECT t FROM unnest($1::text[]) AS t JOIN pg_class c ON c.oid = to_regclass(format('%I.%I', $2::text, t)) "
        "WHERE c.relrowsecurity OR c.relforcerowsecurity", list(present), schema)


async def revoke(conn, tables: Optional[Sequence[str]], *, role: str = ROLE, schema: str = SCHEMA,
                 expected: Optional[str], floor: Sequence[str] = LIVE_FLOOR, progress: Optional[Progress] = None) -> None:
    """REVOKE by NAME, one catalog table at a time (the list the grant used): `REVOKE ... ON ALL TABLES
    IN SCHEMA` fails outright, rolling back every revoke, when the owner has no privilege at all on
    any one other table in the schema. A table that cannot be revoked is recorded and the rest still
    go; the hard re-read below runs whatever happened."""
    import asyncpg

    progress = progress or Progress()
    if not await conn.fetchval("SELECT pg_catalog.count(*) FROM pg_catalog.pg_roles WHERE rolname OPERATOR(pg_catalog.=) $1::pg_catalog.text", role):
        raise Stop("role %s does not exist" % role)
    failed: List[str] = []
    async with conn.transaction():
        progress.state = "inside"
        await pin_search_path(conn)
        await conn.execute("SET LOCAL statement_timeout = '30s'")
        await conn.execute("SET LOCAL lock_timeout = '2s'")
        # a REVOKE in another database takes nothing back here, and its re-read would find nothing there
        await _must_be_the_database(conn, expected, schema, floor)
        held = [r[0] for r in await conn.fetch(_HELD_SQL, schema, role)]
        present = held if tables is None else [t for t in tables if t in held]
        revoked, progress.of = 0, len(present)
        for name in present:
            try:
                async with conn.transaction():  # a savepoint: one failure does not undo the others
                    await conn.execute('REVOKE SELECT ON "%s"."%s" FROM "%s"' % (
                        schema.replace('"', '""'), name.replace('"', '""'), role.replace('"', '""')))
                revoked += 1
                progress.done = revoked
            except asyncpg.PostgresError as exc:
                _say("REVOKE_FAILED %s %s" % (name, type(exc).__name__))
                failed.append("revoke %s" % name)
        progress.state = "committing"
    progress.state = "committed"
    _say("REVOKED ran_on=%d of=%d" % (revoked, len(present)))
    async with conn.transaction():
        await pin_search_path(conn)
        progress.left = len(await _rows(conn, "REREAD held", _HELD_SQL, schema, role))
        await _read_public_statistics(conn, role)
        if await _rows(conn, "REREAD readable", _readable_sql(), role):
            failed.append("readable")  # a grant from another grantor survives this REVOKE
        if await _rows(conn, "REREAD sessions", "SELECT pid::text FROM pg_stat_activity WHERE usename = $1", role):
            failed.append("sessions")
        if await conn.fetchval("SELECT rolcanlogin FROM pg_roles WHERE rolname = $1", role):
            _say("REREAD rolcanlogin=true")
            failed.append("login")
        else:
            _say("REREAD rolcanlogin=false")
        # everything above but the sessions speaks for this database: what the role holds in ANY of them
        why = await grants_refusal(conn, role, schema=schema)
    if why:
        _say("REREAD grants_in_every_database %s" % why)
        failed.append("grants")
    if failed:
        raise Stop("after the REVOKE: " + ", ".join(failed))
    _say("REVOKE_DONE role=%s" % role)


MODES = ("grant", "revoke", "grant-dump", "revoke-dump")


async def _run(mode: str, dsn: str, expected: Optional[str], progress: Progress) -> None:
    import asyncpg

    from jobs.sandbox_catalog_copy import CATALOG_TABLES

    conn = await asyncpg.connect(dsn.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        tables, role = (None, ROLE_DUMP) if mode.endswith("-dump") else ([s.name for s in CATALOG_TABLES], ROLE)
        await (grant if mode.startswith("grant") else revoke)(conn, tables, role=role, expected=expected, progress=progress)
    finally:
        await conn.close()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m jobs.sandbox_catalog_export_role")
    parser.add_argument("mode", choices=MODES)
    args = parser.parse_args(argv)
    dsn = (os.environ.get("DATABASE_URL") or "").strip()
    progress = Progress()
    if not dsn:
        _say("STOP DATABASE_URL is not set (%s)" % progress.words(args.mode.startswith("grant")))
        return 3
    try:
        asyncio.run(_run(args.mode, dsn, os.environ.get("EXPECT_DATABASE"), progress))
    except Stop as exc:
        _say("STOP %s (%s)" % (exc, progress.words(args.mode.startswith("grant"))))
        return 3
    except Exception as exc:  # noqa: BLE001 - a database or connection error is a STOP too, never a traceback
        # the type and SQLSTATE only: a connection error's text can name the host
        _say("STOP %s sqlstate=%s (%s)" % (type(exc).__name__, getattr(exc, "sqlstate", None) or "-",
                                           progress.words(args.mode.startswith("grant"))))
        return 3
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

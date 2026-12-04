"""WHICH prod database a sandbox step is in, and what a sandbox role holds in EVERY database of the instance.

The instance can hold more than one database that looks like prod's (one that is no longer live, say), and PUBLIC has
CONNECT on all of them, so a grant or a dump in the wrong one does not fail: it looks done. Every privilege check is
per database, and only a session count is cluster-wide. So:

* ``identity_refusal``: the database is the one whose NAME was given when the step was armed (as the SERVER answers
  current_database(), never the DSN's path), AND it has the tables of LIVE_FLOOR, each an ordinary table owned by the
  app's login, which is given with the name (``database:owner``, as ``read`` prints it on the app's connection). The
  floor is not typed by anyone. It is read from pg_class, which every role reads, so it needs no privilege. Two facts,
  and neither is to stand alone: that another database lacks the floor is likely (it was made on the live connection
  after that one stopped being live), not proven.
* ``grants_refusal``: what pg_shdepend (shared: one for the instance) records for a role, in every database. A sandbox
  role may hold grants in exactly one, this one, and here they are compared PRIVILEGE by privilege, from the ACLs:
  CONNECT (not TEMP, not CREATE) on this database, USAGE on public, SELECT on each expected table, none grantable; and
  it is a member of no role. Its own CONNECT must be among them, so a read that came back empty is a refusal.

Both pin search_path for their own statements (pg_catalog, pg_temp): a role's own setting and an operator in public
must not answer for pg_catalog's.

It is the SECOND fact that is weak: a clone of the live database has the floor and the owner too. A clone armed with its
own name passes both; what stops it there is that the role holds its grants in the live one.

WHAT THIS DOES NOT SHOW: what reaches the role through PUBLIC. pg_shdepend records no grant to PUBLIC, so a table
PUBLIC can read in another database is readable by the role there while this says "one database". It catches a grant
made by name in the wrong place, and nothing more. "Reads nothing elsewhere" may be claimed only once PUBLIC has no
CONNECT on the other databases, or after PUBLIC's grants are read IN each of them; until then every such sentence is
about THIS database.

    python -m jobs.sandbox_source_identity read     # the app's own connection, read-only: prints the name, the floor and the ledgers' heads

Names of databases are printed by ``read`` only (Cloud Logging, not public); everything else says "this" or "another".
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import re
import sys
from typing import List, Mapping, Optional, Sequence, Tuple

#: Tables of recent migrations (296, 294, 295), applied on the app's own connection: a database that stopped being the
#: live one before them has none. Add, never remove; only what is applied.
#: scripts/sandbox/dump_prod_schema.sh and infra/gcp/sandbox/sql/create_prod_role.sql carry the same list (tested).
LIVE_FLOOR = ("a2a_rail_manual_resolution_audit", "merchant_agent_checkout_facts", "partner_agent_merchant_blocks")
SCHEMA = "public"
LEDGERS = (("schema_migrations", "id"), ("startup_sql_migrations", "filename"))
#: ``database:owner``, one value.
EXPECT_RE = re.compile(r"^([A-Za-z0-9_-]{1,63}):([A-Za-z0-9_.@-]{1,63})$")
SEARCH_PATH = "pg_catalog, pg_temp"


async def pin_search_path(conn) -> None:
    """For the transaction the connection is in (what was set comes back when it ends)."""
    await conn.execute("SELECT pg_catalog.set_config('search_path', $1, true)", SEARCH_PATH)


def name_sha256(name: str) -> str:
    """What a manifest records instead of the name."""
    return hashlib.sha256(name.encode("utf-8")).hexdigest()


async def identity_refusal(conn, expected: Optional[str], *, schema: str = SCHEMA, floor: Sequence[str] = LIVE_FLOOR) -> Optional[str]:
    """Why this connection is not in the expected (``database:owner``) live database, or None. Never says which
    database it is in."""
    given = EXPECT_RE.match(expected or "")
    if not given or given.group(0) != expected:
        return "no expected database:owner was given (the controller gives it when the step is armed)"
    async with conn.transaction():
        await pin_search_path(conn)
        if await conn.fetchval("SELECT pg_catalog.current_database()::pg_catalog.text") != given.group(1):
            return "this connection is not in the expected database"
        missing = [r[0] for r in await conn.fetch(
            "SELECT t FROM pg_catalog.unnest($1::pg_catalog.text[]) AS t WHERE NOT EXISTS (SELECT 1 FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace JOIN pg_catalog.pg_roles r ON r.oid = c.relowner "
            "WHERE n.nspname = $2::pg_catalog.text AND c.relname = t AND c.relkind = 'r' AND r.rolname = $3::pg_catalog.text) "
            "ORDER BY 1", list(floor), schema, given.group(2))]
    if missing or not floor:
        return "this database lacks what the live one has, owned by the app's login (%s)" % ", ".join(missing)
    return None


# ---------------------------------------------------------------------------------------------
# A role's grants, in every database
# ---------------------------------------------------------------------------------------------
#: One row per object the role owns, is granted something on, or is named by a policy of, wherever it is. where:
#: 'here', 'elsewhere' or 'shared' (a database's own ACL is 'here' or 'elsewhere' by which database it is).
GRANTS_SQL = """
SELECT CASE WHEN s.dbid = me.oid OR (s.dbid = 0 AND s.classid = 'pg_catalog.pg_database'::pg_catalog.regclass AND s.objid = me.oid)
            THEN 'here'
            WHEN s.dbid <> 0 OR s.classid = 'pg_catalog.pg_database'::pg_catalog.regclass THEN 'elsewhere'
            ELSE 'shared' END AS where,
       s.classid::pg_catalog.regclass::pg_catalog.text AS class, s.deptype::pg_catalog.text AS deptype,
       s.objid::pg_catalog.int8 AS objid, s.dbid::pg_catalog.int8 AS dbid
  FROM pg_catalog.pg_shdepend s,
       (SELECT d.oid FROM pg_catalog.pg_database d WHERE d.datname = pg_catalog.current_database()) me
 WHERE s.refclassid = 'pg_catalog.pg_authid'::pg_catalog.regclass AND s.refobjid = $1::pg_catalog.text::pg_catalog.regrole
"""
#: The privileges the role holds BY NAME here, from the ACLs: what each grant is, which pg_shdepend does not say.
PRIVILEGES_SQL = """
SELECT 'pg_database' AS class, d.datname::pg_catalog.text AS name, d.oid::pg_catalog.int8 AS oid, a.privilege_type::pg_catalog.text AS privilege, a.is_grantable
  FROM pg_catalog.pg_database d, pg_catalog.aclexplode(d.datacl) a
 WHERE d.datname = pg_catalog.current_database() AND a.grantee = $1::pg_catalog.text::pg_catalog.regrole
UNION ALL
SELECT 'pg_namespace', n.nspname::pg_catalog.text, n.oid::pg_catalog.int8, a.privilege_type, a.is_grantable
  FROM pg_catalog.pg_namespace n, pg_catalog.aclexplode(n.nspacl) a WHERE a.grantee = $1::pg_catalog.text::pg_catalog.regrole
UNION ALL
SELECT 'pg_class', c.relname::pg_catalog.text, c.oid::pg_catalog.int8, a.privilege_type, a.is_grantable
  FROM pg_catalog.pg_class c, pg_catalog.aclexplode(c.relacl) a WHERE a.grantee = $1::pg_catalog.text::pg_catalog.regrole
UNION ALL
SELECT 'a column', t.attname::pg_catalog.text, t.attrelid::pg_catalog.int8, a.privilege_type, a.is_grantable
  FROM pg_catalog.pg_attribute t, pg_catalog.aclexplode(t.attacl) a WHERE a.grantee = $1::pg_catalog.text::pg_catalog.regrole
"""
MEMBER_SQL = "SELECT pg_catalog.count(*) FROM pg_catalog.pg_auth_members m WHERE m.member = $1::pg_catalog.text::pg_catalog.regrole"
_CLASS = re.compile(r"^(pg_catalog\.)?(\w+)$")


def _class(name: str) -> str:
    m = _CLASS.match(name)
    return m.group(2) if m else name


async def grants_refusal(conn, role: str, *, tables: Optional[Sequence[int]] = (), schema: str = SCHEMA) -> Optional[str]:
    """Why the role's grants are not exactly: CONNECT on this database, USAGE on ``schema`` and SELECT on each of
    ``tables`` (oids), and membership of no role; or None. With ``tables=None``, what it holds HERE beyond CONNECT is
    another check's. Raises what the server raises when the catalogs cannot be read: a caller must treat that as a
    refusal."""
    async with conn.transaction():
        await pin_search_path(conn)
        rows = await conn.fetch(GRANTS_SQL, role)
        held = [tuple(r) for r in await conn.fetch(PRIVILEGES_SQL, role)]
        memberships = await conn.fetchval(MEMBER_SQL, role)
    elsewhere = [r for r in rows if r["where"] == "elsewhere"]
    if elsewhere:
        databases = {r["dbid"] or r["objid"] for r in elsewhere}
        return "the role holds %d grants in %d other database(s) of this instance (oid %s)" % (
            len(elsewhere), len(databases), ", ".join(str(d) for d in sorted(databases)))
    shared = sorted({_class(r["class"]) for r in rows if r["where"] == "shared"})
    if shared:
        return "the role holds grants on shared objects (%s)" % ", ".join(shared)
    here: Mapping[str, set] = {}
    for r in rows:
        here.setdefault(_class(r["class"]), set()).add(r["objid"])
    if len(here.pop("pg_database", set())) != 1:
        return "the role has no CONNECT of its own on this database (R1 ran in another one, or not at all)"
    on_database = [(privilege, grantable) for class_, _, _, privilege, grantable in held if class_ == "pg_database"]
    if on_database != [("CONNECT", False)]:
        return "the role's grant on this database is not CONNECT alone (%s)" % ", ".join(sorted(p for p, _ in on_database))
    if tables is None:
        return None
    if memberships:
        return "the role is a member of %d other role(s)" % memberships
    odd = sorted({"%s %s" % (_class(r["class"]), r["deptype"]) for r in rows if r["deptype"] != "a"})
    if odd:
        return "the role owns something or a policy names it (%s)" % ", ".join(odd)
    on_schemas = [(name, privilege, grantable) for class_, name, _, privilege, grantable in held if class_ == "pg_namespace"]
    if here.pop("pg_namespace", set()) == set() or on_schemas != [(schema, "USAGE", False)]:
        return "the role does not have USAGE, and nothing else, on schema %s and no other" % schema
    on_tables = sorted((oid, privilege, grantable) for class_, _, oid, privilege, grantable in held if class_ == "pg_class")
    if here.pop("pg_class", set()) != set(tables) or on_tables != sorted((oid, "SELECT", False) for oid in set(tables)):
        return "the role's grants on relations here are not SELECT on exactly the %d expected" % len(tables)
    if here or any(class_ == "a column" for class_, *_ in held):
        return "the role holds other grants here (%s)" % (", ".join(sorted(here)) or "on columns")
    return None


# ---------------------------------------------------------------------------------------------
# read: what the controller arms the other steps with
# ---------------------------------------------------------------------------------------------
class LedgerShape(Exception):
    """A ledger whose head cannot be compared."""


async def ledger_heads(conn, *, schema: str = SCHEMA) -> List[Tuple[str, int, str]]:
    """(ledger, rows, newest applied_at in UTC to the second) of each ledger that is there."""
    out = []
    for table, _ in LEDGERS:
        if await conn.fetchval("SELECT pg_catalog.to_regclass($1)", "%s.%s" % (schema, table)) is None:
            continue
        shape = await conn.fetchrow(
            "SELECT c.relkind = 'r' AS plain, a.atttypid = 'pg_catalog.timestamptz'::pg_catalog.regtype AS zoned FROM pg_catalog.pg_class c "
            "LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attname = 'applied_at' AND NOT a.attisdropped "
            "WHERE c.oid = pg_catalog.to_regclass($1)", "%s.%s" % (schema, table))
        if not shape["plain"] or not shape["zoned"]:
            raise LedgerShape("%s is not an ordinary table whose applied_at has a time zone" % table)
        row = await conn.fetchrow(
            "SELECT pg_catalog.count(*) AS n, pg_catalog.to_char(pg_catalog.max(applied_at) AT TIME ZONE 'UTC', "
            "'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') AS newest FROM \"%s\".\"%s\"" % (schema, table))
        out.append((table, int(row["n"]), row["newest"] or "-"))
    return out


def format_heads(heads: Sequence[Tuple[str, int, str]]) -> str:
    """The value the dump's floor takes: schema_migrations=71@2026-11-01T00:00:00Z;startup_sql_migrations=... An empty
    ledger prints 0@-, which the dump does not take as a floor: it would prove nothing."""
    return ";".join("%s=%d@%s" % h for h in heads)


async def _read(dsn: str) -> int:
    import asyncpg

    conn = await asyncpg.connect(dsn.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        async with conn.transaction(readonly=True):
            await conn.execute("SET LOCAL statement_timeout = '30s'")
            await pin_search_path(conn)
            name = await conn.fetchval("SELECT pg_catalog.current_database()::pg_catalog.text")
            expect = "%s:%s" % (name, await conn.fetchval("SELECT current_user::pg_catalog.text"))
            why = await identity_refusal(conn, expect)
            print("SOURCE_DATABASE %s" % name)
            print("SOURCE_EXPECT %s" % expect)
            print("SOURCE_DATABASE_SHA256 %s" % name_sha256(name))
            print("SOURCE_FLOOR %s" % ("ok" if why is None else why))
            print("SOURCE_LEDGERS %s" % format_heads(await ledger_heads(conn)))
            print("SOURCE_READ_DONE", flush=True)
            return 0 if why is None else 3
    finally:
        await conn.close()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m jobs.sandbox_source_identity")
    parser.add_argument("mode", choices=("read",))
    parser.parse_args(argv)
    dsn = (os.environ.get("DATABASE_URL") or "").strip()
    if not dsn:
        print("STOP DATABASE_URL is not set")
        return 3
    try:
        return asyncio.run(_read(dsn))
    except LedgerShape as exc:
        print("STOP %s" % exc)
        return 3
    except Exception as exc:  # noqa: BLE001 - never the text: a connection error names the host
        print("STOP %s sqlstate=%s" % (type(exc).__name__, getattr(exc, "sqlstate", None) or "-"))
        return 3


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

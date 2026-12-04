"""Point a Postgres DSN at another database, or refuse. Used only by restore_to_cloudsql.sh.

Two commands run on the operator's machine and read the DSN on STDIN (never argv, never env):
  check NAME [--allow-same]   exit 0 if the DSN can be pointed at NAME; prints nothing
  rewrite NAME                print the DSN pointed at NAME; refuses if it already is
Two run inside a Cloud Run job, with SOURCE_DSN mounted from Secret Manager and TARGET_DB in env:
  terminate                   from the postgres database, end every session on TARGET_DB
  verify                      count the tables of TARGET_DB and print which database was counted

This file is also the job's program text (python -c), passed through gcloud's ^ delimiter syntax, so
it must not contain the delimiter (the vertical bar) or a dollar sign followed by a parenthesis
(Cloud Run would expand it). No message here may contain the DSN or the name of its database.
"""
import asyncio
import os
import re
import sys
from urllib.parse import parse_qsl, unquote

NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,62}")
# The database is matched strictly (no @ / : in it), so a password holding an unescaped / or ? is
# refused instead of being cut in the wrong place.
DSN = re.compile(
    r"(?P<scheme>postgres(?:ql)?)(?P<driver>\+[a-z0-9_]+)?://(?P<authority>[^/?#\s]+)"
    r"/(?P<database>[A-Za-z0-9_.~%-]+)(?P<query>\?[^#@\s]*)?", re.ASCII)
HOST = re.compile(r"[A-Za-z0-9._-]+(?::[0-9]+)?")
HOST6 = re.compile(r"\[[0-9A-Fa-f:.]+\](?::[0-9]+)?")
# Query parameters that can override the part of the DSN before the question mark.
OVERRIDES = {"database", "dbname", "host", "hostaddr", "password", "port", "service", "user"}
COUNT = ("select count(*) from information_schema.tables"
         " where table_schema not in ('pg_catalog','information_schema')"
         " and table_schema not like 'pg_toast%' and table_type='BASE TABLE'")


class Refused(Exception):
    pass


def parse(dsn):
    match = DSN.fullmatch(dsn)
    if match is None:
        raise Refused("DATABASE_URL is not a DSN this script can read"
                      " (want postgresql://user:password@host:port/database?options)")
    host = match["authority"].rpartition("@")[2]
    if HOST.fullmatch(host) is None and HOST6.fullmatch(host) is None:
        raise Refused("DATABASE_URL has a host part this script cannot read")
    for key, _ in parse_qsl((match["query"] or "")[1:], keep_blank_values=True):
        if key.lower() in OVERRIDES:
            raise Refused("DATABASE_URL has a query option that overrides its host, user or database")
    return match


def retarget(dsn, name, allow_same=False):
    """The DSN with ONLY its database component replaced by `name`."""
    if NAME.fullmatch(name) is None:
        raise Refused("not a usable database name (letters, digits, _ and -, at most 63)")
    old = parse(dsn)
    if unquote(old["database"]) == name and not allow_same:
        raise Refused("DATABASE_URL already names the target database, so nothing would change")
    out = dsn[:old.start("database")] + name + dsn[old.end("database"):]
    new = parse(out)
    same = ("scheme", "driver", "authority", "query")
    if new["database"] != name or any(new[k] != old[k] for k in same):
        raise Refused("the database in DATABASE_URL was not replaced")
    return out


def for_asyncpg(dsn):
    """asyncpg takes no +driver suffix; TLS is asked for explicitly, so the options are dropped."""
    part = parse(dsn)
    return "postgresql://" + part["authority"] + "/" + part["database"]


async def connect(dsn, name):
    """A connection that is PROVEN to be to `name`."""
    import asyncpg
    try:
        conn = await asyncpg.connect(for_asyncpg(retarget(dsn, name, allow_same=True)), ssl="require")
    except Refused:
        raise
    except Exception as exc:  # its text can carry the DSN
        raise Refused("could not connect to the database (" + type(exc).__name__ + ")") from None
    if await conn.fetchval("select current_database()") != name:
        await conn.close()
        raise Refused("the session is connected to a different database than the one asked for")
    return conn


async def verify(dsn, target):
    conn = await connect(dsn, target)
    try:
        count = await conn.fetchval(COUNT)
    except Exception as exc:
        raise Refused("could not count the tables (" + type(exc).__name__ + ")") from None
    print("VERIFIED database=%s tables=%d" % (target, count), flush=True)
    await conn.close()


async def terminate(dsn, target):
    import asyncpg
    conn = await connect(dsn, "postgres")
    try:
        rows = await conn.fetch("select pg_terminate_backend(pid) from pg_stat_activity"
                                " where datname=$1 and pid<>pg_backend_pid()", target)
        print("TERMINATED=%d" % len(rows), flush=True)
    except asyncpg.PostgresError as exc:
        # Not fatal: a session this role may not end (autovacuum) must not block the wipe. The DROP
        # itself fails if a session really is in the way.
        print("TERMINATE_FAILED=" + type(exc).__name__, flush=True)
    await conn.close()


def main(argv):
    if argv in (["verify"], ["terminate"]):
        job = verify if argv == ["verify"] else terminate
        asyncio.run(job(os.environ["SOURCE_DSN"].strip(), os.environ["TARGET_DB"]))
    elif argv[:1] == ["check"] and (len(argv) == 2 or argv[2:] == ["--allow-same"]):
        retarget(sys.stdin.read().strip(), argv[1], allow_same=len(argv) == 3)
    elif argv[:1] == ["rewrite"] and len(argv) == 2:
        sys.stdout.write(retarget(sys.stdin.read().strip(), argv[1]))
    else:
        raise Refused("unknown command")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Refused as refused:
        print("REFUSED: " + str(refused), file=sys.stderr, flush=True)
        sys.exit(3)
    except Exception as exc:  # never a traceback: its text can carry the DSN
        print("REFUSED: failed (" + type(exc).__name__ + ")", file=sys.stderr, flush=True)
        sys.exit(3)

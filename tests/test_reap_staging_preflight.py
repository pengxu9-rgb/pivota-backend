"""scripts/ops/reap_staging_preflight.py: the staging census and scrub must never touch production.

run_oneoff_job.sh defaults to PRODUCTION (project, DATABASE_URL, PIVOTA_ENV). An operator who
drops the staging overrides reaches this program with prod's URL and env; the target check must
abort before any statement that reads or writes a Reap row. These tests drive `main` with a fake
connection that records every statement. The registry and a SQLite run are in
test_reap_staging_preflight_registry.py; the whole schema on a real Postgres is in
test_reap_staging_preflight_postgres.py.
"""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

import pytest

from tests.sandbox_test_addresses import STAGING_DB_IP

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ops" / "reap_staging_preflight.py"
_spec = importlib.util.spec_from_file_location("reap_staging_preflight_under_test", SCRIPT)
P = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(P)

#: The repo is public: staging's private IP is not written here. A documentation address stands in for it, and the
#: job env names it, as the one-off job's secrets do.
HOST = STAGING_DB_IP
TARGET = {"EXPECTED_DB_PRIVATE_HOST": HOST, "EXPECTED_DB_NAME": "pivota"}
STAGING_URL = "postgresql://u:pw" + chr(64) + HOST + ":5432/pivota?sslmode=require"
PROD_URL = "postgresql://u:pw" + chr(64) + "192.0.2.7:5432/pivota?sslmode=require"
STAGING_ENV = {**TARGET, "PIVOTA_ENV": "staging", "DATABASE_URL": STAGING_URL}


#: What the fake's catalog answers: the tables a census needs to be there, each whole, nothing else.
_CATALOG = [
    {"schema_name": "public", "table_name": table, "column_name": column, "not_null": False,
     "type_category": "S", "type_name": "text", "in_key": column == "id", "in_unique": False,
     "nulls_collide": False, "max_length": 0}
    for table in P.REQUIRED_TABLES for column in P.REGISTRY[table]
]


_SCHEMA = {}
for _row in _CATALOG:
    _SCHEMA.setdefault(_row["table_name"], {})[_row["column_name"]] = P.Column(
        False, "S", "text", _row["in_key"])


class FakeConn:
    def __init__(self, *, database="pivota", replica=False, live=True, fail_on=None,
                 marker=1, project="pivota-staging"):
        self.connected_with = None
        self.args = []
        self.database = database
        self.replica = replica
        self.marker, self.project = marker, project
        self.live = live
        self.fail_on = fail_on
        self.statements = []
        self.in_tx = False
        self.tx_statements = []
        self.committed = False
        self.closed = False

    async def fetchval(self, sql, *args):
        self.statements.append(sql)
        if "current_database" in sql:
            if isinstance(self.database, Exception):
                raise self.database
            return self.database
        if "pg_roles" in sql:
            assert args == ("pivota_env_staging",) and "NOT rolcanlogin" in sql
            if isinstance(self.marker, Exception):
                raise self.marker
            return self.marker
        if "pg_is_in_recovery" in sql:
            return self.replica
        raise AssertionError(sql)

    async def fetch(self, sql, *args):
        self.statements.append(sql)
        if sql == P._LIVE_SCHEMA:
            return _CATALOG
        if sql == P._LIVE_DATABASES:
            return [{"name": "pivota", "bytes": 10}, {"name": "postgres", "bytes": 5}]
        if sql == P._LIVE_LARGE_OBJECTS:
            return [{"n": 0}]
        if sql.startswith("SELECT count(CASE"):
            return [{"n" + i: 0 for i in _re.findall(r" AS n(\d+)", sql)}]
        if sql == P._STATISTICS or not self.live or " AS state, count(*) AS n FROM " not in sql:
            return []
        for work in P.WORK[:2]:
            if sql == P.work_census(work, _SCHEMA):
                return [{"state": {"reap_agentic_purchases": "quoting"}.get(work.table, "active"), "n": 2}]
        return []

    async def execute(self, sql, *args):
        self.statements.append(sql)
        self.args.append((sql, args))
        if self.in_tx:
            self.tx_statements.append(sql)
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("boom")
        if sql.startswith("UPDATE public.reap_agentic_purchases"):
            self.live = False
            return "UPDATE 2"
        if sql.startswith("UPDATE public.reap_agentic_enrollments"):
            return "UPDATE 1"
        return "SET"

    def transaction(self, **kw):
        conn = self

        class Tx:
            async def start(self):
                conn.in_tx = not kw.get("readonly")

            async def commit(self):
                conn.in_tx, conn.committed = False, True

            async def rollback(self):
                conn.in_tx, conn.rolled_back = False, True

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        return Tx()

    async def close(self, timeout=None):
        self.closed = True


def _project(conn):
    async def answer():
        conn.asked_project = True
        if isinstance(conn.project, Exception):
            raise conn.project
        return conn.project

    return answer


async def _main(argv, env, conn, **kw):
    lines = []

    async def connect(**connect_kw):
        conn.connected_with = connect_kw
        return conn

    code = await P.main(argv, env, connect=connect, project_id=_project(conn), out=lines.append, **kw)
    return code, lines


def _touched_reap_rows(conn):
    return [s for s in conn.statements if "reap_agentic" in s]


# --- the target check aborts before any Reap statement --------------------------------------


@pytest.mark.parametrize("argv", [["census"], ["scrub"], ["scrub", "--apply"]])
@pytest.mark.parametrize("env,conn_kw,reason", [
    ({**TARGET, "PIVOTA_ENV": "production", "DATABASE_URL": PROD_URL}, {}, "PIVOTA_ENV"),   # runner defaults
    ({**TARGET, "PIVOTA_ENV": "staging", "DATABASE_URL": PROD_URL}, {}, "DATABASE_URL host"),
    ({**TARGET, "PIVOTA_ENV": "production", "DATABASE_URL": STAGING_URL}, {}, "PIVOTA_ENV"),
    ({**TARGET, "DATABASE_URL": STAGING_URL}, {}, "PIVOTA_ENV"),
    (STAGING_ENV, {"database": "pivota_prod_copy"}, "current_database()"),
    (STAGING_ENV, {"database": RuntimeError("x")}, "could not read what this server is"),
    (STAGING_ENV, {"database": "pivota_01020304_abcdef"}, "form of production's live database"),
    (STAGING_ENV, {"database": "pivota_09011200_abcdef"}, "form of production's live database"),
    (STAGING_ENV, {"project": "pivota-prod"}, "does not run in the staging project"),
    (STAGING_ENV, {"project": ""}, "does not run in the staging project"),
    (STAGING_ENV, {"project": "pivota-staging2"}, "does not run in the staging project"),
    (STAGING_ENV, {"project": "pivota-staging\n"}, "does not run in the staging project"),
    (STAGING_ENV, {"project": " pivota-staging"}, "does not run in the staging project"),
    (STAGING_ENV, {"project": None}, "does not run in the staging project"),
    (STAGING_ENV, {"project": OSError("x")}, "asking the metadata server which project this is failed (OSError)"),
    (STAGING_ENV, {"project": TimeoutError("x")}, "which project this is failed (TimeoutError)"),
    (STAGING_ENV, {"marker": 0}, "staging's marker role"),
    (STAGING_ENV, {"marker": None}, "staging's marker role"),
    (STAGING_ENV, {"marker": RuntimeError("x")}, "could not read"),
    (STAGING_ENV, {"replica": True}, "replica"),
    (STAGING_ENV, {"replica": None}, "replica"),
    ({**TARGET, "PIVOTA_ENV": "staging",
      "DATABASE_URL": "postgresql://u:pw" + chr(64) + HOST + "0:5432/pivota"}, {}, "host"),
])
async def test_anything_but_staging_aborts_before_touching_a_reap_row(argv, env, conn_kw, reason):
    conn = FakeConn(**conn_kw)
    code, lines = await _main(argv, env, conn)
    assert code == P.EXIT_ABORT
    assert any(reason in ln for ln in lines), lines
    assert _touched_reap_rows(conn) == []
    # URL/env problems abort before connecting; server problems abort and close.
    assert conn.connected_with is None or conn.closed


async def test_no_database_url_aborts():
    code, lines = await _main(["census"], {**TARGET, "PIVOTA_ENV": "staging"}, FakeConn())
    assert code == P.EXIT_ABORT


@pytest.mark.parametrize("argv", [[], ["scrub", "--force"], ["census", "--apply"], ["apply"]])
async def test_unknown_arguments_abort(argv):
    conn = FakeConn()
    code, _ = await _main(argv, STAGING_ENV, conn)
    assert code == P.EXIT_ABORT and conn.statements == []


def test_the_target_comes_from_the_job_env_and_its_database_name_is_a_constant():
    """The repo is public: the host is the job env's EXPECTED_DB_PRIVATE_HOST (mounted by secret name), and the
    database name it must give is the constant. Nothing on the command line reaches either."""
    src = SCRIPT.read_text()
    assert 'EXPECTED_HOST_ENV = "EXPECTED_DB_PRIVATE_HOST"' in src and 'EXPECTED_DB_ENV = "EXPECTED_DB_NAME"' in src
    assert 'EXPECTED_DB = "pivota"' in src
    assert "getenv(" not in src and "environ[" not in src


@pytest.mark.parametrize("change,reason", [
    ({"EXPECTED_DB_PRIVATE_HOST": None}, "EXPECTED_DB_PRIVATE_HOST is not set"),
    ({"EXPECTED_DB_PRIVATE_HOST": ""}, "EXPECTED_DB_PRIVATE_HOST is not set"),
    ({"EXPECTED_DB_PRIVATE_HOST": "192.000.2.3"}, "normalized text"),
    ({"EXPECTED_DB_PRIVATE_HOST": "0xc0.0.2.3"}, "normalized text"),
    ({"EXPECTED_DB_PRIVATE_HOST": " 192.0.2.3"}, "normalized text"),
    ({"EXPECTED_DB_PRIVATE_HOST": "staging-db"}, "normalized text"),
    ({"EXPECTED_DB_PRIVATE_HOST": "192.0.2.4"}, "DATABASE_URL host is not EXPECTED_DB_PRIVATE_HOST"),
    ({"EXPECTED_DB_NAME": None}, "EXPECTED_DB_NAME is not staging's database name"),
    ({"EXPECTED_DB_NAME": "pivota_prod_db"}, "EXPECTED_DB_NAME is not staging's database name"),
    ({"EXPECTED_DB_NAME": "pivota "}, "EXPECTED_DB_NAME is not staging's database name"),
])
async def test_a_target_the_job_env_does_not_name_exactly_aborts_before_connecting(change, reason):
    env = {k: v for k, v in {**STAGING_ENV, **change}.items() if v is not None}
    conn = FakeConn()
    code, lines = await _main(["census"], env, conn)
    assert code == P.EXIT_ABORT and conn.connected_with is None and conn.statements == [], lines
    assert any(reason in ln for ln in lines), lines
    # What the env holds is never printed back.
    assert not any(str(v) in ln for v in change.values() if v for ln in lines if len(str(v)) > 4), lines


async def test_the_host_it_checked_is_named_by_its_setting_not_printed():
    conn = FakeConn(live=False)
    code, lines = await _main(["census"], STAGING_ENV, conn)
    assert code == P.EXIT_OK and conn.connected_with["host"] == HOST
    assert not any(HOST in ln for ln in lines), lines
    assert any("db host = EXPECTED_DB_PRIVATE_HOST db name pivota" in ln for ln in lines), lines


# --- on staging -----------------------------------------------------------------------------


async def test_census_is_read_only_and_reports_stop():
    conn = FakeConn()
    code, lines = await _main(["census"], STAGING_ENV, conn)
    assert code == P.EXIT_STOP and "non-terminal purchase quoting 2" in lines, lines
    assert "SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY" in conn.statements
    assert not [s for s in conn.statements if s.startswith("UPDATE")]
    assert "STOP: live rows present" in lines


async def test_scrub_without_apply_is_a_dry_run():
    conn = FakeConn()
    code, lines = await _main(["scrub"], STAGING_ENV, conn)
    assert code == P.EXIT_STOP
    assert not [s for s in conn.statements if s.startswith("UPDATE")]


async def test_scrub_apply_runs_both_updates_in_one_transaction_and_prints_counts_only():
    conn = FakeConn()
    code, lines = await _main(["scrub", "--apply"], STAGING_ENV, conn)
    assert code == P.EXIT_OK
    locks = [s for s in conn.tx_statements if s.startswith("LOCK TABLE")]
    assert conn.tx_statements[:len(locks)] == locks, "the locks come first"
    updates = conn.tx_statements[len(locks):]
    # The endings, the tables, and LAST the contact of held rail rows: an UPDATE moves a row, and a held row is
    # found by its place.
    assert [s.split()[1] for s in updates] == [
        "public.reap_agentic_purchases", "public.reap_agentic_enrollments", "public.a2a_rail_purchases",
        'public."a2a_rail_purchases"', 'public."reap_agentic_enrollments"', 'public."reap_agentic_purchases"',
        "public.a2a_rail_purchases", "public.reap_agentic_purchases"]
    assert all(s.startswith("UPDATE ") for s in updates)
    analyzed = [s for s in conn.statements if s.startswith("ANALYZE ")]
    assert analyzed and conn.statements.index(analyzed[0]) > conn.statements.index(updates[-1])
    # Every rail table this database has is analyzed and locked against writers, whatever the plans write. (A rail
    # table it does not have yet, the Shop Pay rail's before its first boot, is not there to touch.)
    present = [t for t in P.RAIL_TABLES if t in _SCHEMA]
    assert {"reap_agentic_purchases", "reap_agentic_enrollments", "a2a_rail_purchases"} <= set(present)
    assert {f'ANALYZE public."{t}"' for t in present} <= set(analyzed), analyzed
    exclusive = next(s for s in locks if s.endswith("SHARE ROW EXCLUSIVE MODE"))
    assert all(f'ONLY public."{t}"' in exclusive for t in present), exclusive
    assert conn.committed
    assert "scrubbed purchases 2 enrollments 1" in lines
    assert "READ ONLY" not in " ".join(conn.statements)
    joined = "\n".join(lines)
    assert "u:pw" not in joined and "sslmode" not in joined


async def test_a_failing_second_update_rolls_back_the_first():
    conn = FakeConn(fail_on="UPDATE public.reap_agentic_enrollments")
    code, lines = await _main(["scrub", "--apply"], STAGING_ENV, conn)
    assert code == P.EXIT_ABORT
    # Named by table and error TYPE only: a Postgres error's text can quote the failing row.
    assert "ABORT: table reap_agentic_enrollments failed (RuntimeError); nothing was written" in lines
    assert not any("boom" in ln for ln in lines)
    assert not conn.committed
    assert conn.closed


async def test_nothing_live_scrubs_nothing():
    conn = FakeConn(live=False)
    code, lines = await _main(["scrub", "--apply"], STAGING_ENV, conn)
    assert code == P.EXIT_OK
    assert not [s for s in conn.statements if s.startswith("UPDATE")]


def test_the_scrub_nulls_pii_claims_and_the_live_approval_link():
    sql = P._SCRUB_PURCHASES
    for column in ("shipping_address = NULL", "buyer_email = NULL", "offer_code = NULL",
                   "hosted_url = NULL", "hosted_url_expires_at = NULL", "claimed_by = NULL",
                   "claimed_at = NULL", "next_poll_at = NULL"):
        assert column in sql
    assert "hosted_url = NULL" in P._SCRUB_ENROLLMENTS
    assert "hosted_url_expires_at = NULL" in P._SCRUB_ENROLLMENTS


def test_the_program_is_self_contained_and_has_no_at_sign():
    """It runs inline through run_oneoff_job.sh (pack_inline_program.py) before it is in any image:
    stdlib + asyncpg only, and no at-sign so the runner's --args delimiter choice is stable."""
    src = SCRIPT.read_text()
    assert chr(64) not in src
    allowed = {"__future__", "asyncio", "ipaddress", "os", "signal", "sys", "typing", "urllib.parse", "asyncpg"}
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            assert {a.name for a in node.names} <= allowed
        elif isinstance(node, ast.ImportFrom):
            assert node.module in allowed


# --- round 4: the URL cannot redirect the connection; the env check is exact -----------------

_AT = chr(64)


@pytest.mark.parametrize("url,reason", [
    # multi-host: the specific reason is asserted, because the host and port checks would also
    # abort some of these and would otherwise hide a missing multi-host check.
    ("postgresql://u:pw" + _AT + HOST + ":5432,192.0.2.7:5432/pivota", "more than one host"),
    ("postgresql://u:pw" + _AT + HOST + ",192.0.2.7/pivota", "more than one host"),
    ("postgresql://u:pw" + _AT + HOST + ":5432/pivota?host=192.0.2.7", "query has something"),
    ("postgresql://u:pw" + _AT + HOST + ":5432/pivota?hostaddr=192.0.2.7", "query has something"),
    ("postgresql://u:pw" + _AT + HOST + ":5432/pivota?service=prod", "query has something"),
    ("postgresql://u:pw" + _AT + HOST + ":5432/pivota?sslmode=require&HOST=192.0.2.7", "query has something"),
    ("postgresql://u:pw" + _AT + HOST + ":5432/pivota?host=", "query has something"),  # blank counts
])
async def test_a_url_that_could_redirect_the_connection_aborts_before_connecting(url, reason):
    conn = FakeConn()
    code, lines = await _main(["scrub", "--apply"], {**TARGET, "PIVOTA_ENV": "staging", "DATABASE_URL": url}, conn)
    assert code == P.EXIT_ABORT, lines
    assert any(reason in ln for ln in lines), lines
    assert conn.connected_with is None
    assert conn.statements == []


async def test_a_comma_in_the_password_is_not_read_as_multi_host():
    url = "postgresql://u:p,w" + _AT + HOST + ":5432/pivota?sslmode=require"
    conn = FakeConn(live=False)
    code, _ = await _main(["census"], {**TARGET, "PIVOTA_ENV": "staging", "DATABASE_URL": url}, conn)
    assert code == P.EXIT_OK


async def test_the_connection_is_pinned_to_the_expected_host():
    conn = FakeConn(live=False)
    await _main(["census"], STAGING_ENV, conn)
    # By name, never the URL: what the driver would read out of a URL cannot matter.
    assert conn.connected_with == {
        "host": HOST, "port": 5432, "user": "u", "password": "pw", "database": "pivota", "ssl": "require",
        "timeout": P.CONNECT_TIMEOUT_SECONDS, "command_timeout": P.COMMAND_TIMEOUT_SECONDS,
        "server_settings": P.SESSION}
    assert P.SESSION["search_path"] == "pg_catalog, public, pg_temp"
    for key in ("statement_timeout", "lock_timeout", "idle_in_transaction_session_timeout"):
        assert 0 < int(P.SESSION[key]) <= 300000, key


@pytest.mark.parametrize("port,ok", [(":5432", True), ("", True), (":6432", False), (":0", False), (":65535", False),
                                     (":543", False), (":05432", True)])
async def test_only_the_servers_own_port_is_accepted(port, ok):
    """A pooler on another port would not keep this session's settings."""
    url = "postgresql://u:pw" + _AT + HOST + port + "/pivota"
    conn = FakeConn(live=False)
    code, lines = await _main(["census"], {**TARGET, "PIVOTA_ENV": "staging", "DATABASE_URL": url}, conn)
    assert (code == P.EXIT_OK) == ok, lines
    if ok:
        assert conn.connected_with["port"] == 5432
    else:
        assert conn.connected_with is None and "ABORT: DATABASE_URL port is not the server's own" in lines


async def test_a_garbage_port_aborts_before_connecting():
    url = "postgresql://u:pw" + _AT + HOST + ":54x2/pivota"
    conn = FakeConn()
    code, _ = await _main(["census"], {**TARGET, "PIVOTA_ENV": "staging", "DATABASE_URL": url}, conn)
    assert code == P.EXIT_ABORT and conn.connected_with is None


@pytest.mark.parametrize("value", [
    " staging-old", "STAGING", "Staging", "staging2", "staging ", " staging", "stag", "prestaging",
    "production", "",
])
async def test_the_env_check_is_exact_and_refuses_whitespace(value):
    """Whitespace is REFUSED, not stripped: run_oneoff_job.sh passes ENV_VARS verbatim, so a
    near-miss only comes from someone typing one."""
    conn = FakeConn()
    code, lines = await _main(["scrub", "--apply"], {**TARGET, "PIVOTA_ENV": value, "DATABASE_URL": STAGING_URL}, conn)
    assert code == P.EXIT_ABORT
    assert any("PIVOTA_ENV" in ln for ln in lines)
    assert conn.connected_with is None


# --- every non-terminal Reap state is ended or held, by the rail's own proof -----------------------

import re as _re  # noqa: E402

_MIGRATION = Path(__file__).resolve().parents[1] / "db" / "migrations" / "224_reap_agentic_ledger.sql"


def _schema_states():
    sql = _MIGRATION.read_text()
    m = _re.search(r"state VARCHAR\(\d+\) NOT NULL CHECK \(state IN \((.*?)\)\)", sql, _re.S)
    assert m, "migration 224's state CHECK was not found"
    return set(_re.findall(r"'([a-z_]+)'", m.group(1)))


def _words(sql, pattern):
    return set(_re.findall(r"'([a-z_]+)'", _re.search(pattern, sql).group(1)))


def test_the_reap_scrub_ends_only_what_the_rail_says_has_not_been_dispatched():
    from db.reap_agentic_ledger import TERMINAL_STATES

    states = _schema_states()
    assert len(states) >= 9 and set(TERMINAL_STATES) <= states, states
    ended = _words(P._SCRUB_PURCHASES, r"state IN \(([^)]*)\)")
    assert states - set(TERMINAL_STATES) - ended == {"processing"}, "money may be moving: never ended"
    assert _words(P._REAP_HELD, r"state NOT IN \(([^)]*)\)") == set(TERMINAL_STATES)
    assert _words(P._REAP_HELD, r"NOT \(state IN \(([^)]*)\)") == ended
    work = next(w for w in P.WORK if w.table == "reap_agentic_purchases")
    assert _words(work.predicate, r"state NOT IN \(([^)]*)\)") == set(TERMINAL_STATES)


def test_the_words_that_may_be_printed_are_plain_and_cover_the_rails():
    from db.a2a_rail_ledger import PURCHASE_STATES

    assert all(_re.fullmatch(r"[a-z_]{2,40}", w) for w in P.KNOWN_WORDS)
    assert set(PURCHASE_STATES) | _schema_states() <= P.KNOWN_WORDS


# --- nothing from the URL, the environment or the server is ever printed ------------------------

SECRET = "S3CRETPW"


@pytest.mark.parametrize("url", [
    "'postgresql://u:" + SECRET + _AT + "192.0.2.7:5432/pivota'",
    "postgresql://u:SEC/" + SECRET + _AT + "192.0.2.7:5432/pivota",
    "host=192.0.2.7 user=u password=" + SECRET + " dbname=pivota",
    "postgresql://u:" + SECRET + "\u2100PW" + _AT + HOST + ":5432/pivota",
    "postgresql://u:[" + SECRET + _AT + HOST + ":5432/pivota",
    "postgresql://u:p]" + SECRET + _AT + HOST + ":5432/pivota",
    "postgresql://u:p" + _AT + SECRET + _AT + HOST + ":5432/pivota",
    "postgresql://u:pw#" + SECRET + _AT + HOST + ":5432/pivota",
    "postgresql://u:pw?" + SECRET + "=1" + _AT + HOST + ":5432/pivota",
    "postgresql://u:pw" + _AT + HOST + ":5432/pivota?" + SECRET + "=1",
    "postgresql://u:pw" + _AT + HOST + ":5432/pivota?sslmode=" + SECRET,
    "postgresql://u:pw" + _AT + HOST + ":5432/" + SECRET,
    "postgresql://u:pw" + _AT + SECRET + ":5432/pivota",
    "postgresql://u:pw" + _AT + HOST + ":" + SECRET + "/pivota",
    SECRET + "://u:pw" + _AT + HOST + ":5432/pivota",
    "postgresql://u:pw" + _AT + HOST + ":5432/pivota ;" + SECRET,
    "postgresql://u:pw" + _AT + HOST + ":5432/pivota?sslmode",
    "postgresql://" + HOST + ":5432/pivota",
    "postgresql://u:pw" + _AT + HOST + ":5432/pivota?search_path=evil,public",
    "postgresql://u:pw" + _AT + HOST + ":5432/pivota?options=-csearch_path%3Devil",
    "postgresql://u:pw" + _AT + HOST + ":5432/pivota?sslmode=disable",
    "postgresql://u:pw" + _AT + HOST + ":5432/pivota;x=1",
    "postgresql://u:pw" + _AT + HOST + ":5432/pivota#" + SECRET,
    "postgresql://u:pw" + _AT + HOST + ":5432/pivota\n",
    " postgresql://u:pw" + _AT + HOST + ":5432/pivota",
    "postgresql://u:pw" + _AT + HOST + ":5432/pivota\t",
    "postgresql://" + _AT + HOST + ":5432/pivota",
    "postgresql://u:pw" + _AT + HOST + ":5432/pivota_01020304_abcdef",
])
async def test_a_bad_url_aborts_before_connecting_and_quotes_nothing(url):
    conn = FakeConn()
    code, lines = await _main(["scrub", "--apply"], {**TARGET, "PIVOTA_ENV": "staging", "DATABASE_URL": url}, conn)
    assert code == P.EXIT_ABORT and conn.connected_with is None, lines
    said = "\n".join(lines).lower()
    assert SECRET.lower() not in said and "192.0.2" not in said and "evil" not in said, lines


@pytest.mark.parametrize("url", ["postgresql://u:[" + SECRET + _AT + HOST + ":5432/pivota",
                                 "postgresql://u:pw" + _AT + HOST + ":x/pivota"])
async def test_a_url_that_cannot_be_read_is_said_to_be_that(url):
    code, lines = await _main(["census"], {**TARGET, "PIVOTA_ENV": "staging", "DATABASE_URL": url}, FakeConn())
    assert code == P.EXIT_ABORT and any("cannot be read as a URL" in ln for ln in lines), lines


async def test_what_is_printed_about_the_target_is_the_constants():
    conn = FakeConn(live=False)
    url = "postgresql://" + SECRET + ":" + SECRET + _AT + HOST + ":5432/pivota?sslmode=require"
    code, lines = await _main(["census"], {**TARGET, "PIVOTA_ENV": "staging", "DATABASE_URL": url}, conn)
    assert code == P.EXIT_OK and lines[0] == "project pivota-staging db host = EXPECTED_DB_PRIVATE_HOST db name pivota"
    assert SECRET not in "\n".join(lines)


async def test_every_server_check_is_made_before_anything_else_is_read():
    conn = FakeConn(live=False)
    await _main(["census"], STAGING_ENV, conn)
    first = [s for s in conn.statements[:3]]
    for part, sql in zip(("current_database()", "pg_roles", "pg_is_in_recovery"), first):
        assert part in sql, first


@pytest.mark.parametrize("name,yes", [("pivota_01020304_abcdef", True), ("pivota_1", True), ("pivota", False),
                                      ("pivota_", False), ("pivota_test", False), ("xpivota_1", False), (None, False)])
def test_the_form_of_a_production_name(name, yes):
    assert P.prod_form(name) is yes


def test_the_proofs_are_constants():
    assert (P.STAGING_MARKER_ROLE, P.STAGING_PROJECT) == ("pivota_env_staging", "pivota-staging")
    assert not P.prod_form(P.EXPECTED_DB)
    src = SCRIPT.read_text()
    assert src.count("project_id: Callable[[], Awaitable[str]] = read_project_id") == 1
    assert "sha256(" not in src


@pytest.mark.parametrize("project", ["pivota-prod", "", None, OSError("x"), __import__("asyncio").CancelledError()])
async def test_no_connection_is_made_before_the_project_is_known(project):
    conn = FakeConn(project=project)
    if not isinstance(project, (str, type(None), Exception)):
        conn.project = project

        async def answer():
            raise project

        lines = []

        async def connect(**_kw):
            conn.connected_with = _kw
            return conn

        code = await P.main(["scrub", "--apply"], STAGING_ENV, connect=connect, project_id=answer, out=lines.append)
    else:
        code, lines = await _main(["scrub", "--apply"], STAGING_ENV, conn)
    assert code == P.EXIT_ABORT and conn.connected_with is None and conn.statements == []
    assert any("nothing was" in ln for ln in lines) and "pivota-prod" not in "\n".join(lines), lines


async def test_the_project_is_not_asked_when_the_target_is_already_wrong():
    conn = FakeConn()
    await _main(["census"], {**TARGET, "PIVOTA_ENV": "staging", "DATABASE_URL": PROD_URL}, conn)
    assert not hasattr(conn, "asked_project")


# --- the metadata server's answer, over a real socket --------------------------------------------

_OK = b"HTTP/1.0 200 OK\r\nMetadata-Flavor: Google\r\nContent-Length: 14\r\n\r\npivota-staging"


@pytest.fixture
async def metadata_server(monkeypatch):
    """A local server in the metadata server's place. `raw` is the bytes it answers; `seen` is what it was asked."""
    import asyncio

    state = {"raw": _OK, "seen": [], "drip": 0.0, "silent": False, "asked": [], "open": False}

    async def answer(reader, writer):
        try:
            state["seen"].append(await reader.readuntil(b"\r\n\r\n"))
            if state["silent"]:
                await asyncio.sleep(60)
            if state["drip"]:
                for i in range(len(state["raw"])):
                    writer.write(state["raw"][i:i + 1])
                    await writer.drain()
                    await asyncio.sleep(state["drip"])
            else:
                writer.write(state["raw"])
                await writer.drain()
            if state["open"]:
                await asyncio.sleep(60)
        except (OSError, asyncio.IncompleteReadError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    real = asyncio.open_connection

    async def local(host, asked_port, **kw):
        state["asked"].append((host, asked_port))
        return await real("127.0.0.1", port, **kw)

    monkeypatch.setattr(P.asyncio, "open_connection", local)
    yield state
    server.close()


async def _with_metadata(conn, argv=("census",)):
    lines = []

    async def connect(**kw):
        conn.connected_with = kw
        return conn

    code = await P.main(list(argv), STAGING_ENV, connect=connect, out=lines.append)
    return code, lines


async def test_the_metadata_servers_answer_is_what_decides(metadata_server):
    conn = FakeConn(live=False)
    code, lines = await _with_metadata(conn)
    assert code == P.EXIT_OK and conn.connected_with, lines
    (asked,) = metadata_server["seen"]
    assert asked.startswith(b"GET /computeMetadata/v1/project/project-id HTTP/1.0\r\n")
    assert b"\r\nMetadata-Flavor: Google\r\n" in asked
    # The link-local address itself: there is no name to resolve.
    assert metadata_server["asked"] == [("169.254.169.254", 80)]


def _answer(status=b"HTTP/1.0 200 OK", flavor=b"Metadata-Flavor: Google", body=b"pivota-staging", length=None, more=b""):
    head = [status] + ([flavor] if flavor else [])
    head.append(b"Content-Length: " + str(len(body) if length is None else length).encode())
    return b"\r\n".join(head + ([more] if more else [])) + b"\r\n\r\n" + body


@pytest.mark.parametrize("raw", [
    _answer(body=b"pivota-prod"), _answer(body=b""), _answer(body=b"pivota-staging\n"), _answer(body=b" pivota-staging"),
    _answer(body=b"\xff\xfe"), _answer(body=b"pivota-staging\xff"), _answer(body=b"pivota-staging" + b"x" * 400),
    _answer(body=b"PIVOTA-STAGING"), _answer(body=b"pivota-staging2"), _answer(body=b"pivota-staging", length=200),
    _answer(body=b"pivota-staging2", length=13), _answer(body=b"pivota-staging", length=0),
    # A length shorter than the body: the rest could be the real answer.
    _answer(body=b"pivota-staging-prod", length=14), _answer(body=b"pivota-staging\r\n", length=14),
    _answer(body=b"pivota-staging", length=201), _answer(length=b"x".decode()), _answer(length="-14"), _answer(length="+14"),
    _answer(more=b"Content-Length: 14"), _answer(more=b"Transfer-Encoding: chunked"),
    b"HTTP/1.0 200 OK\r\nMetadata-Flavor: Google\r\n\r\npivota-staging",
    _answer(status=b"HTTP/1.0 404 Not Found"), _answer(status=b"HTTP/1.0 500 x"), _answer(status=b"HTTP/1.0 201 x"),
    _answer(status=b"HTTP/1.0 2000 x"), _answer(status=b"HTTP/2 200 x"), _answer(status=b"200 OK"), _answer(status=b""),
    _answer(status=b"HTTP/1.0 302 Found", more=b"Location: http://127.0.0.1/x"),
    _answer(flavor=b""), _answer(flavor=b"Metadata-Flavor: Other"), _answer(flavor=b"Metadata-Flavor: google"),
    _answer(flavor=b"Metadata-Flavor: Google\r\nMetadata-Flavor: Google"),
    _answer(flavor=b"Metadata-Flavor: Other\r\nMetadata-Flavor: Google"), _answer(flavor=b"X-Metadata-Flavor: Google"),
    _answer(more=b"X: " + b"y" * 9000), b"", b"garbage", b"\r\n\r\n", b"HTTP/1.0 200 OK\r\n",
])
async def test_any_other_answer_is_an_abort_before_connecting(metadata_server, raw):
    metadata_server["raw"] = raw
    conn = FakeConn()
    code, lines = await _with_metadata(conn)
    assert code == P.EXIT_ABORT and conn.connected_with is None and conn.statements == [], lines
    assert "pivota-prod" not in "\n".join(lines) and any("nothing was" in ln for ln in lines)


@pytest.mark.parametrize("change", [{"drip": 0.05}, {"silent": True}])
async def test_the_whole_question_has_one_time_limit(metadata_server, monkeypatch, change):
    """A server that sends a byte now and then never times out on any single read."""
    import time

    assert 0 < P.METADATA_TIMEOUT_SECONDS <= 10
    monkeypatch.setattr(P, "METADATA_TIMEOUT_SECONDS", 0.4)
    metadata_server.update(change)
    conn, started = FakeConn(), time.monotonic()
    code, lines = await _with_metadata(conn)
    assert code == P.EXIT_ABORT and conn.connected_with is None and time.monotonic() - started < 3
    assert lines[-1] == ("ABORT: asking the metadata server which project this is failed (TimeoutError); "
                         "nothing was written"), lines


async def test_a_length_over_the_limit_is_refused_before_any_of_the_body_is_waited_for(metadata_server):
    """A server that announces more than 200 bytes and then holds the connection open: refused at once, not at the
    time limit."""
    import time

    metadata_server.update(raw=_answer(body=b"pivota-staging", length=201), open=True)
    conn, started = FakeConn(), time.monotonic()
    code, lines = await _with_metadata(conn)
    assert code == P.EXIT_ABORT and conn.connected_with is None and time.monotonic() - started < 2, lines


async def test_a_right_answer_on_a_connection_left_open_ends_at_the_time_limit(metadata_server, monkeypatch):
    """Nothing says the answer is over until the server closes: an answer it does not close is no answer."""
    monkeypatch.setattr(P, "METADATA_TIMEOUT_SECONDS", 0.4)
    metadata_server["open"] = True
    conn = FakeConn()
    code, lines = await _with_metadata(conn)
    assert code == P.EXIT_ABORT and conn.connected_with is None, lines


async def test_being_told_to_stop_ends_the_question_at_once(metadata_server):
    import asyncio
    import time

    metadata_server["silent"] = True
    lines = []
    task = asyncio.ensure_future(P.main(["census"], STAGING_ENV, out=lines.append))
    while not metadata_server["seen"]:
        await asyncio.sleep(0.01)
    started = time.monotonic()
    task.cancel()
    assert await task == P.EXIT_ABORT and time.monotonic() - started < 1
    assert "(CancelledError); nothing was written" in lines[-1]


@pytest.mark.parametrize("name", ["GCE_METADATA_HOST", "GCE_METADATA_IP", "GCE_METADATA_ROOT", "METADATA_HOST",
                                  "METADATA_ADDRESS", "METADATA_SERVER", "HTTP_PROXY", "http_proxy", "ALL_PROXY",
                                  "LOCALDOMAIN", "RES_OPTIONS", "HOSTALIASES", "PROJECT", "GOOGLE_CLOUD_PROJECT",
                                  "GCLOUD_PROJECT"])
async def test_no_variable_says_who_is_asked_or_what_the_answer_is(metadata_server, monkeypatch, name):
    monkeypatch.setenv(name, "pivota-staging" if "PROJECT" in name else "127.0.0.1:9")
    env = {**STAGING_ENV, name: "pivota-staging" if "PROJECT" in name else "127.0.0.1:9"}
    metadata_server["raw"] = _answer(body=b"pivota-prod")
    conn, lines = FakeConn(), []

    async def connect(**kw):
        conn.connected_with = kw
        return conn

    assert await P.main(["census"], env, connect=connect, out=lines.append) == P.EXIT_ABORT
    assert metadata_server["asked"] == [("169.254.169.254", 80)] and conn.connected_with is None


def test_the_program_reads_four_variables_and_no_other():
    """Where it goes and what it is asked are constants: an `os.environ` here is a way to change one."""
    tree = ast.parse(SCRIPT.read_text())
    reads = [ast.unparse(n) for n in ast.walk(tree) if isinstance(n, ast.Attribute)
             and isinstance(n.value, ast.Name) and n.value.id == "os"]
    assert reads == ["os.environ"], reads
    names = sorted({getattr(P, n.args[0].id) if isinstance(n.args[0], ast.Name) else ast.literal_eval(n.args[0])
                    for n in ast.walk(tree) if isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Attribute) and n.func.attr == "get" and isinstance(n.func.value, ast.Name)
                    and n.func.value.id == "env"})
    assert names == ["DATABASE_URL", "EXPECTED_DB_NAME", "EXPECTED_DB_PRIVATE_HOST", "PIVOTA_ENV"]
    assert not [n for n in ast.walk(tree) if isinstance(n, ast.Subscript) and isinstance(n.value, ast.Name)
                and n.value.id in ("env", "os")]


async def test_no_metadata_server_is_an_abort(monkeypatch):
    async def refused(*_args, **_kw):
        raise ConnectionRefusedError(SECRET)

    monkeypatch.setattr(P.asyncio, "open_connection", refused)
    conn = FakeConn()
    code, lines = await _with_metadata(conn)
    assert code == P.EXIT_ABORT and conn.connected_with is None
    assert lines[-1] == ("ABORT: asking the metadata server which project this is failed (ConnectionRefusedError); "
                         "nothing was written")


# --- the guards a second reviewer took out without a test noticing ----------------------------------


@pytest.mark.parametrize("part", ["current_database", "pg_roles", "pg_is_in_recovery"])
async def test_what_the_server_says_in_its_own_check_is_not_printed(part):
    conn = FakeConn()
    fetchval = conn.fetchval

    async def failing(sql, *args):
        if part in sql:
            raise Boom(SECRET)
        return await fetchval(sql, *args)

    conn.fetchval = failing
    code, lines = await _main(["scrub", "--apply"], STAGING_ENV, conn)
    assert code == P.EXIT_ABORT and SECRET not in "\n".join(lines), lines
    assert "ABORT: could not read what this server is (Boom)" in lines


@pytest.mark.parametrize("answer", [SECRET, SECRET + "\npivota", 7, b"pivota"])
async def test_a_wrong_database_name_is_not_printed(answer):
    code, lines = await _main(["census"], STAGING_ENV, FakeConn(database=answer))
    assert code == P.EXIT_ABORT and SECRET not in "\n".join(lines)


@pytest.mark.parametrize("query,ssl", [("", "require"), ("?sslmode=require", "require"),
                                       ("?sslmode=verify-ca", "verify-ca"), ("?sslmode=verify-full", "verify-full")])
async def test_the_connection_is_always_encrypted(query, ssl):
    conn = FakeConn(live=False)
    url = "postgresql://u:pw" + _AT + HOST + ":5432/pivota" + query
    await _main(["census"], {**TARGET, "PIVOTA_ENV": "staging", "DATABASE_URL": url}, conn)
    assert conn.connected_with["ssl"] == ssl
    assert P._SSL_MODES == ("require", "verify-ca", "verify-full")


async def test_the_marker_is_asked_for_by_its_exact_name():
    conn = FakeConn(live=False)
    await _main(["census"], STAGING_ENV, conn)
    (sql,) = [s for s in conn.statements if "pg_roles" in s]
    assert "WHERE rolname = $1 AND NOT rolcanlogin" in sql and "lower" not in sql.lower().replace("rolname", "")


@pytest.mark.parametrize("body,quiet", [
    # asyncio reports an exception nobody collected through the loop's handler, text and all
    ("async def lost():\n        raise ValueError('S3CRETPW')\n    asyncio.ensure_future(lost())\n"
     "    await asyncio.sleep(0)\n    await asyncio.sleep(0)\n    import gc\n    gc.collect()\n    return 0", "loop"),
    ("asyncio.get_running_loop().call_soon(lambda: 1 / len(''))\n    await asyncio.sleep(0)\n"
     "    await asyncio.sleep(0)\n    return 0", "loop"),
    # Python reports an exception in a finalizer through the unraisable hook
    ("class X:\n        def __del__(self):\n            raise ValueError('S3CRETPW')\n    x = X()\n    del x\n    return 0",
     "unraisable"),
])
def test_an_exception_nobody_catches_prints_nothing(body, quiet):
    import subprocess
    import sys

    code = (f"import asyncio, runpy, sys\nm = runpy.run_path({str(SCRIPT)!r})\n"
            f"async def odd(argv):\n    {body}\nm['_stoppable'].__globals__['main'] = odd\nsys.exit(m['run'](['census']))\n")
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0 and run.stderr == "" and run.stdout == "", (quiet, run)


@pytest.mark.parametrize("argv", [["scrub", "--app"], ["scrub", "--a"], ["scrub", "--apply "], ["scrub", "--APPLY"],
                                  ["scrub", "--apply=1"], ["scrub", "apply"], ["Scrub"], ["scrub", ""],
                                  ["scrub", "--apply", "--apply"], ["--apply", "scrub"], ["censu"]])
async def test_an_argument_is_exact_or_refused(argv):
    conn = FakeConn()
    code, lines = await _main(argv, STAGING_ENV, conn)
    assert code == P.EXIT_ABORT and lines == ["usage: census | scrub [--apply]"] and conn.statements == []


def test_no_file_of_this_tool_names_a_production_database_or_adds_a_private_address():
    """This repo is public. No private address is written here (the target comes from the job env), and a name of
    the production form is not written down. tests/test_public_repo_has_no_private_ips.py checks the whole repo."""
    repo = SCRIPT.parents[2]
    tests = ["tests/test_reap_staging_preflight.py", "tests/test_reap_staging_preflight_registry.py",
             "tests/test_reap_staging_preflight_postgres.py"]
    for name in ["scripts/ops/reap_staging_preflight.py", "scripts/ops/pack_inline_program.py", *tests]:
        text = (repo / name).read_text(encoding="utf-8")
        found = set(_re.findall(r"pivota_[0-9]{8}_[A-Za-z0-9]+", text))
        assert found <= {"pivota_01020304_abcdef", "pivota_09011200_abcdef"}, name
        assert _re.findall(r"\b10\.\d+\.\d+\.\d+\b", text) == [], name


async def test_every_other_database_is_listed_by_name_and_size():
    conn = FakeConn(live=False)
    fetch = conn.fetch

    async def databases(sql, *args):
        if sql == P._LIVE_DATABASES:
            return [{"name": "pivota", "bytes": 1}, {"name": "pivota_09011200_abcdef", "bytes": 2048},
                    {"name": "no_connect", "bytes": None}, {"name": "postgres", "bytes": 7}]
        return await fetch(sql, *args)

    conn.fetch = databases
    code, lines = await _main(["census"], STAGING_ENV, conn)
    assert code == P.EXIT_STOP
    assert "NOT COVERED database pivota_09011200_abcdef 2048 bytes: this program cannot read it" in lines
    assert "NOT COVERED database no_connect size unknown: this program cannot read it" in lines
    assert "other database postgres 7 bytes: known by name, not read" in lines
    assert "databases left over on this server: 2" in lines


async def test_the_environment_value_is_not_quoted():
    code, lines = await _main(["census"], {**TARGET, "PIVOTA_ENV": SECRET, "DATABASE_URL": STAGING_URL}, FakeConn())
    assert code == P.EXIT_ABORT and SECRET not in "\n".join(lines)


async def test_an_encoded_password_reaches_the_driver_decoded():
    conn = FakeConn(live=False)
    url = "postgresql+asyncpg://us%40er:p%2Fw%3F%23" + _AT + HOST + "/pivota?sslmode=verify-full"
    code, _ = await _main(["census"], {**TARGET, "PIVOTA_ENV": "staging", "DATABASE_URL": url}, conn)
    assert code == P.EXIT_OK
    assert (conn.connected_with["user"], conn.connected_with["password"], conn.connected_with["ssl"]) == (
        "us" + _AT + "er", "p/w?#", "verify-full")


class Boom(Exception):
    pass


@pytest.mark.parametrize("error", [Boom(SECRET), __import__("asyncio").CancelledError(SECRET), KeyboardInterrupt(SECRET),
                                   TimeoutError(SECRET)])
@pytest.mark.parametrize("where,said", [
    ("connect", "nothing was written"), ("SET SESSION", "nothing was written"),
    ("SET row_security", "nothing was written"), ("pg_class", "nothing was written"),
    ("LOCK TABLE", "nothing was written"), ("UPDATE public.reap_agentic_purchases", "nothing was written"),
    ("commit", "UNKNOWN whether it committed"), ("ANALYZE", "the scrub COMMITTED"),
    ("final", "the scrub COMMITTED"), ("start", "nothing was written"),
])
async def test_every_error_ends_in_one_fixed_line(where, said, error):
    conn = FakeConn()
    lines = []
    argv = ["census"] if where == "SET SESSION" else ["scrub", "--apply"]

    async def connect(**_kw):
        if where == "connect":
            raise error
        return conn

    real = conn.transaction

    def transaction(**kw):
        tx = real(**kw)
        if where == "commit":
            async def commit():
                raise error
            tx.commit = commit
        if where == "start" and not kw:
            async def start():
                raise error
            tx.start = start
        return tx

    conn.transaction = transaction
    for name in ("fetch", "execute"):
        call = getattr(conn, name)

        async def wrapped(sql, *args, _call=call):
            if where in sql or (where == "final" and sql == P._LIVE_SCHEMA and conn.committed):
                raise error
            return await _call(sql, *args)

        setattr(conn, name, wrapped)
    code = await P.main(argv, STAGING_ENV, connect=connect, project_id=_project(conn), out=lines.append)
    assert code == P.EXIT_ABORT, lines
    assert lines[-1].startswith("ABORT: ") and said in lines[-1], lines[-1]
    assert f"({type(error).__name__})" in lines[-1]
    assert SECRET not in "\n".join(lines)


@pytest.mark.parametrize("sqlstate,said", [
    ("23505", "nothing was written"), ("P0001", "nothing was written"), ("40001", "nothing was written"),
    ("40003", "UNKNOWN"), ("57P01", "UNKNOWN"), ("08006", "UNKNOWN"), ("", "UNKNOWN"),
])
async def test_what_a_failed_commit_says_depends_on_what_the_server_answered(sqlstate, said):
    conn = FakeConn()
    error = Boom(SECRET)
    error.sqlstate = sqlstate
    real = conn.transaction

    def transaction(**kw):
        tx = real(**kw)

        async def commit():
            raise error
        tx.commit = commit
        return tx

    conn.transaction = transaction
    code, lines = await _main(["scrub", "--apply"], STAGING_ENV, conn)
    assert code == P.EXIT_ABORT and said in lines[-1] and SECRET not in "\n".join(lines), lines


async def test_a_census_error_prints_its_type_only():
    conn = FakeConn()
    fetch = conn.fetch

    async def failing(sql, *args):
        if sql.startswith("SELECT count(CASE"):
            raise Boom(SECRET)
        return await fetch(sql, *args)

    conn.fetch = failing
    code, lines = await _main(["census"], STAGING_ENV, conn)
    assert code == P.EXIT_STOP
    assert "UNREADABLE a2a_rail_purchases (Boom)" in lines and SECRET not in "\n".join(lines)


@pytest.mark.parametrize("state", [SECRET + " Jane Doe", "4111111111111111", "jane", "QUOTING", "quoting ", "", None, 7])
async def test_a_state_that_is_not_a_known_word_is_not_printed(state):
    conn = FakeConn()
    fetch = conn.fetch
    census = P.work_census(P.WORK[0], _SCHEMA)

    async def odd(sql, *args):
        if sql == census:
            return [{"state": state, "n": 1}]
        if sql == P._LIVE_DATABASES:
            return [{"name": "x\nCLEAR", "bytes": None}]
        return await fetch(sql, *args)

    conn.fetch = odd
    code, lines = await _main(["census"], STAGING_ENV, conn)
    assert code == P.EXIT_STOP
    assert "non-terminal purchase (other) 1" in lines
    assert SECRET not in "\n".join(lines) and "4111" not in "\n".join(lines)
    assert not any("\n" in ln for ln in lines)


@pytest.mark.parametrize("body", ["raise ValueError('S3CRETPW')", "raise KeyboardInterrupt('S3CRETPW')",
                                  "raise SystemExit('S3CRETPW')"])
def test_the_program_itself_never_ends_in_a_traceback(body):
    import subprocess
    import sys

    code = (f"import runpy, sys\nsys.argv = ['x', 'census']\nm = runpy.run_path({str(SCRIPT)!r})\n"
            f"async def boom(argv):\n    {body}\nm['_stoppable'].__globals__['main'] = boom\n"
            "sys.exit(m['run'](['census']))\n")
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert run.returncode == P.EXIT_ABORT and "S3CRETPW" not in run.stdout + run.stderr, run
    assert "UNKNOWN whether anything was written" in run.stdout and "Traceback" not in run.stderr


def test_a_stopped_job_says_what_it_knows():
    import subprocess
    import sys

    code = (f"import os, runpy, signal, sys, asyncio\nm = runpy.run_path({str(SCRIPT)!r})\n"
            "async def slow(*a):\n    os.kill(os.getpid(), signal.SIGTERM)\n    await asyncio.sleep(30)\n"
            "m['main'].__globals__['_main'] = slow\nsys.exit(m['run'](['census']))\n")
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20)
    assert run.returncode == P.EXIT_ABORT and "ABORT: start failed (CancelledError); nothing was written" in run.stdout


def test_the_known_databases_are_exactly_these():
    assert P.KNOWN_DATABASES == {"pivota", "postgres", "template0", "template1", "cloudsqladmin", "pci_kb"}


def test_what_blocks_a_scrub_is_exactly_this():
    assert P._BLOCKERS == ("unknown", "missing", "unreadable")


async def test_a_table_that_becomes_unreadable_under_the_locks_writes_nothing():
    """The first census was fine; the one inside the write transaction is the one that counts."""
    conn = FakeConn()
    fetch = conn.fetch

    async def failing(sql, *args):
        if sql.startswith("SELECT count(CASE") and any(s.startswith("LOCK TABLE") for s in conn.statements):
            raise Boom(SECRET)
        return await fetch(sql, *args)

    conn.fetch = failing
    code, lines = await _main(["scrub", "--apply"], STAGING_ENV, conn)
    assert code == P.EXIT_STOP and lines[-1].endswith("; nothing was written"), lines
    assert not [s for s in conn.statements if s.startswith("UPDATE")] and not conn.committed


@pytest.mark.parametrize("live,verdict", [(False, "EXIT_OK"), (True, "EXIT_STOP")])
async def test_a_connection_that_will_not_close_does_not_change_the_verdict(live, verdict):
    conn = FakeConn(live=live)

    async def close(timeout=None):
        raise Boom(SECRET)

    conn.close = close
    code, lines = await _main(["census"], STAGING_ENV, conn)
    assert code == getattr(P, verdict) and SECRET not in "\n".join(lines) and not lines[-1].startswith("ABORT")


@pytest.mark.parametrize("argv", [["census"], ["scrub"], ["scrub", "--apply"]])
async def test_every_census_outside_the_scrub_is_a_read_only_snapshot(argv):
    """In the `--apply` session too, where the session itself may write."""
    conn = FakeConn()
    real, asked = conn.transaction, []

    def transaction(**kw):
        asked.append(kw)
        return real(**kw)

    conn.transaction = transaction
    await _main(argv, STAGING_ENV, conn)
    snapshots = [kw for kw in asked if kw]
    assert snapshots and all(kw == {"isolation": "repeatable_read", "readonly": True} for kw in snapshots), asked
    assert len(snapshots) == (2 if argv == ["scrub", "--apply"] else 1)


async def test_the_answer_of_the_metadata_server_is_not_printed():
    conn = FakeConn(project=SECRET)
    code, lines = await _main(["census"], STAGING_ENV, conn)
    assert code == P.EXIT_ABORT and SECRET not in "\n".join(lines)

"""What the export role sees of pg_stat_statements (jobs/sandbox_catalog_export_role._PUBLIC_STATISTICS): statistics, and
no other role's query text. Needs a server with the library preloaded, so this starts one of its own:

    PG_BIN_DIR=/opt/homebrew/opt/postgresql@15/bin pytest tests/test_sandbox_public_statistics_text.py
"""

import os
import shutil
import socket
import subprocess
from pathlib import Path

import pytest

BIN = Path(os.environ.get("PG_BIN_DIR") or os.path.dirname(shutil.which("initdb") or "/nowhere/initdb"))
pytestmark = pytest.mark.skipif(not (BIN / "initdb").exists() or os.geteuid() == 0,
                                reason="needs initdb (PG_BIN_DIR) and a user that may run a server")
HIDDEN = "<insufficient privilege>"


@pytest.fixture
def dsn(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = dict(os.environ, LC_ALL="en_US.UTF-8" if os.uname().sysname == "Darwin" else "C.UTF-8")
    subprocess.run([BIN / "initdb", "-D", tmp_path / "d", "-U", "postgres", "-A", "trust", "-E", "UTF8"], check=True, capture_output=True, env=env)
    done = subprocess.run([BIN / "pg_ctl", "-D", tmp_path / "d", "-l", tmp_path / "log", "-w", "-o",
                           "-p %d -c listen_addresses=127.0.0.1 -c unix_socket_directories='' -c fsync=off "
                           "-c shared_preload_libraries=pg_stat_statements" % port, "start"], env=env, stdout=subprocess.DEVNULL)
    if done.returncode:
        log = (tmp_path / "log").read_text()
        if 'could not access file "pg_stat_statements"' in log:
            pytest.skip("the server's contrib module pg_stat_statements is not installed")
        pytest.fail(log)
    try:
        yield "postgresql://postgres@127.0.0.1:%d/postgres" % port
    finally:
        subprocess.run([BIN / "pg_ctl", "-D", tmp_path / "d", "-m", "immediate", "stop"], env=env, stdout=subprocess.DEVNULL)


async def test_a_role_like_the_exports_sees_no_other_roles_query_text(dsn):
    import asyncpg

    from jobs import sandbox_catalog_export_role as R

    owner = await asyncpg.connect(dsn)
    role = "sandbox_catalog_export_test"
    for statement in ("CREATE EXTENSION pg_stat_statements", "CREATE ROLE %s LOGIN NOINHERIT" % role,
                      "ALTER ROLE %s SET default_transaction_read_only = on" % role, "GRANT CONNECT ON DATABASE postgres TO %s" % role,
                      "GRANT USAGE ON SCHEMA public TO %s" % role, "CREATE TABLE people (secret_column text)",
                      "SELECT count(*) FROM people WHERE secret_column = 'never-seen-value'", "SELECT count(secret_column) FROM people"):
        await owner.execute(statement)
    mine = await asyncpg.connect(dsn.replace("postgres@", role + "@"))
    try:
        assert await mine.fetchval("SELECT 42 AS my_own_query") == 42
        rows = await mine.fetch("SELECT userid = current_user::regrole AS own, query FROM pg_stat_statements")
        others = [r["query"] for r in rows if not r["own"]]
        assert others and set(others) == {HIDDEN}
        assert any("my_own_query" in r["query"] for r in rows if r["own"])
        assert not any("secret_column" in r["query"] or "people" in r["query"] for r in rows)
        assert await mine.fetchval("SELECT count(*) FROM pg_stat_statements(true) s WHERE s.query LIKE '%secret_column%'") == 0
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await mine.execute("SELECT pg_stat_statements_reset()")
        shown = sorted(r[0] for r in await owner.fetch(R._readable_sql(public_statistics=True), role))
        assert shown == ["pg_stat_statements", "pg_stat_statements_info"] and await owner.fetch(R._readable_sql(), role) == []
        # the control: the membership CHECK_1 refuses is what would show the text
        await owner.execute("GRANT pg_read_all_stats TO %s" % role)
        await mine.execute("SET ROLE pg_read_all_stats")
        assert any("secret_column" in r[0] for r in await mine.fetch("SELECT query FROM pg_stat_statements"))
        assert await owner.fetchval("SELECT count(*) FROM pg_auth_members WHERE member = $1::text::regrole", role) == 1
    finally:
        await mine.close()
        await owner.close()

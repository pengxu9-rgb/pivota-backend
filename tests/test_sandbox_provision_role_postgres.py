"""infra/gcp/sandbox/sql/provision_role.sql run by psql against a real PostgreSQL.

    DATABASE_URL=postgresql://postgres@localhost:5432/pivota_dialect_check PSQL=psql \\
      pytest tests/test_sandbox_provision_role_postgres.py

The file is run AS WRITTEN, with two names swapped for throwaway ones (roles are cluster-wide, and the file insists
on the sandbox's database name): the database `pivota` and the role `sandbox_provision`. It runs as a NON-superuser
admin with CREATEROLE and CREATEDB that owns the database and its tables, as the sandbox's Cloud SQL admin does.
The connecting user of DATABASE_URL must be a superuser (it makes the admin, the database, and reads pg_authid).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
ROLE_SQL = ROOT / "infra" / "gcp" / "sandbox" / "sql" / "provision_role.sql"
MIGRATION_312 = ROOT / "db" / "migrations" / "312_sandbox_provision_tables.sql"
DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
PSQL = os.getenv("PSQL") or shutil.which("psql") or ""
_IS_PG = DATABASE_URL.startswith(("postgresql://", "postgres://"))
pytestmark = pytest.mark.skipif(not (_IS_PG and PSQL), reason="needs a Postgres DATABASE_URL and psql (see docstring)")
if _IS_PG:
    _db = urlsplit(DATABASE_URL).path.lstrip("/")
    if not any(m in _db for m in ("dialect_check", "_test", "test_")):
        pytest.skip("throwaway database only", allow_module_level=True)


def _dsn(db: str, user: str | None = None, password: str | None = None) -> str:
    parts = urlsplit(DATABASE_URL)
    netloc = parts.netloc
    if user is not None:
        host = netloc.rsplit("@", 1)[-1]
        netloc = f"{user}:{password}@{host}" if password else f"{user}@{host}"
    return urlunsplit(parts._replace(netloc=netloc, path="/" + db))


def _psql(dsn: str, sql: str | None = None, *, file: Path | None = None, env: dict | None = None,
          variables: dict | None = None) -> subprocess.CompletedProcess:
    argv = [PSQL, dsn, "-X", "-q", "-At"]
    for k, v in (variables or {}).items():
        argv += ["-v", f"{k}={v}"]
    argv += ["-f", str(file)] if file else ["-v", "ON_ERROR_STOP=1", "-c", sql]
    run_env = {k: v for k, v in os.environ.items() if k != "SBX_PROVISION_ROLE_VERIFIER"}
    run_env.update(env or {})
    return subprocess.run(argv, capture_output=True, text=True, timeout=60, env=run_env)


def _verifier(password: str) -> str:
    salt, it = os.urandom(16), 4096
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, it)
    ck = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    sk = hmac.new(salted, b"Server Key", hashlib.sha256).digest()
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    return f"SCRAM-SHA-256${it}:{b64(salt)}${b64(hashlib.sha256(ck).digest())}:{b64(sk)}"


class Env:
    def __init__(self, db, role, admin, admin_pw, tmp):
        self.db, self.role, self.admin, self.admin_pw, self.tmp = db, role, admin, admin_pw, tmp
        text = ROLE_SQL.read_text()
        text = re.sub(r"\bpivota\b(?!-)", db, text)
        text = re.sub(r"\bsandbox_provision\b", role, text)
        self.file = tmp / "provision_role.sql"
        self.file.write_text(text)

    def run(self, part: str | None = "all", verifier: str | None = None):
        variables = {"part": part} if part is not None else {}
        env = {"SBX_PROVISION_ROLE_VERIFIER": verifier} if verifier is not None else {}
        return _psql(_dsn(self.db, self.admin, self.admin_pw), file=self.file, env=env, variables=variables)

    def admin_sql(self, sql: str) -> str:
        r = _psql(_dsn(self.db, self.admin, self.admin_pw), sql)
        assert r.returncode == 0, r.stderr
        return r.stdout.strip()

    def su(self, sql: str) -> str:
        r = _psql(_dsn(self.db), sql)
        assert r.returncode == 0, r.stderr
        return r.stdout.strip()

    def privileges(self) -> set:
        rows = self.su(f"""
            SELECT c.relname || ':' || p FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace,
                   unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER']) p
             WHERE n.nspname = 'public' AND c.relkind = 'r' AND has_table_privilege('{self.role}', c.oid, p)
            UNION ALL
            SELECT c.relname || ':' || p FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace,
                   unnest(ARRAY['USAGE','SELECT','UPDATE']) p
             WHERE n.nspname = 'public' AND c.relkind = 'S' AND has_sequence_privilege('{self.role}', c.oid, p)""")
        return set(rows.split()) if rows else set()

    def role_exists(self) -> bool:
        return self.su(f"SELECT count(*) FROM pg_roles WHERE rolname = '{self.role}'") == "1"


WANT = {"agents:SELECT", "agents:INSERT", "agents:UPDATE", "api_keys:SELECT", "api_keys:INSERT", "api_keys:UPDATE",
        "agent_identity_issuers:SELECT", "agent_identity_issuers:INSERT", "agent_identity_issuers:UPDATE",
        "agents_id_seq:USAGE", "api_keys_id_seq:USAGE", "agent_identity_issuers_id_seq:USAGE",
        "sandbox_agent_owners:SELECT", "sandbox_agent_owners:INSERT",
        "provision_requests:SELECT", "provision_requests:INSERT", "provision_requests:DELETE",
        "provision_idempotency:SELECT", "provision_idempotency:INSERT", "provision_idempotency:DELETE",
        "reap_agentic_purchases:SELECT"}


@pytest.fixture()
def e(tmp_path):
    tag = secrets.token_hex(4)
    db, role, admin, admin_pw = f"sbprole_test_{tag}", f"sbprov_role_{tag}", f"sbprov_admin_{tag}", secrets.token_hex(16)
    su = _dsn(urlsplit(DATABASE_URL).path.lstrip("/"))
    r = _psql(su, f"CREATE ROLE {admin} LOGIN CREATEROLE CREATEDB PASSWORD '{admin_pw}'")
    assert r.returncode == 0, r.stderr
    _psql(su, f"CREATE DATABASE {db} OWNER {admin}")
    env = Env(db, role, admin, admin_pw, tmp_path)
    try:
        env.admin_sql("""
            CREATE TABLE public.agents (id SERIAL PRIMARY KEY, agent_id VARCHAR(50) UNIQUE NOT NULL);
            CREATE TABLE public.api_keys (id SERIAL PRIMARY KEY, agent_id VARCHAR(255) NOT NULL);
            CREATE TABLE public.agent_identity_issuers (id BIGSERIAL PRIMARY KEY, agent_id TEXT NOT NULL);
            CREATE TABLE public.reap_agentic_purchases (id BIGSERIAL PRIMARY KEY, agent_id TEXT, state TEXT);
            CREATE TABLE public.orders (id SERIAL PRIMARY KEY);
            REVOKE TEMPORARY ON DATABASE """ + db + """ FROM PUBLIC;""")
        r = _psql(_dsn(db, admin, admin_pw), None, file=MIGRATION_312)
        assert r.returncode == 0 and "ERROR" not in r.stderr, r.stderr
        yield env
    finally:
        _psql(su, f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
        _psql(su, f"DROP ROLE IF EXISTS {role}")
        _psql(su, f"DROP ROLE IF EXISTS {admin}")


def test_part_all_creates_the_role_with_exactly_the_designed_privileges(e):
    v = _verifier(secrets.token_urlsafe(32))
    r = e.run("all", v)
    assert r.returncode == 0, r.stderr
    assert "DONE" in r.stdout
    assert e.privileges() == WANT
    attrs = e.su(f"SELECT rolcanlogin, rolinherit, rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls, "
                 f"rolconnlimit, rolpassword FROM pg_authid WHERE rolname = '{e.role}'").split("|")
    assert attrs[:8] == ["t", "f", "f", "f", "f", "f", "f", "4"]
    assert attrs[8] == v                                      # stored as sent: the verifier, never a plaintext
    assert e.su(f"SELECT has_database_privilege('{e.role}', '{e.db}', 'CONNECT'), "
                f"has_database_privilege('{e.role}', '{e.db}', 'TEMP'), "
                f"has_database_privilege('{e.role}', '{e.db}', 'CREATE'), "
                f"has_schema_privilege('{e.role}', 'public', 'CREATE')") == "t|f|f|f"
    assert e.su(f"SELECT count(*) FROM pg_auth_members WHERE member = '{e.role}'::regrole") == "0"


def test_a_rerun_and_a_grants_only_run_converge_and_keep_the_password(e):
    v = _verifier(secrets.token_urlsafe(32))
    assert e.run("all", v).returncode == 0
    e.admin_sql(f"GRANT DELETE, TRUNCATE ON public.agents TO {e.role}; GRANT SELECT (id) ON public.orders TO {e.role}; "
                f"REVOKE INSERT ON public.api_keys FROM {e.role}")
    # an extra grant on an object the file does not name is refused, and nothing changes...
    r = e.run("grants")
    assert r.returncode == 3 and "orders:SELECT" in r.stderr, r.stderr
    e.admin_sql(f"REVOKE ALL ON public.orders FROM {e.role}")
    # ...while drift on the objects it names converges
    r = e.run("grants")
    assert r.returncode == 0, r.stderr
    assert e.privileges() == WANT
    assert e.su(f"SELECT rolpassword FROM pg_authid WHERE rolname = '{e.role}'") == v
    v2 = _verifier(secrets.token_urlsafe(32))
    assert e.run("all", v2).returncode == 0 and e.privileges() == WANT
    assert e.su(f"SELECT rolpassword FROM pg_authid WHERE rolname = '{e.role}'") == v2


@pytest.mark.parametrize("verifier", [None, "", "plain-password-123", "SCRAM-SHA-256$4096:AAAA$AAAA:AAAA"])
def test_anything_but_a_verifier_is_refused_and_nothing_is_made(e, verifier):
    r = e.run("all", verifier)
    assert r.returncode == 3 and "not a SCRAM-SHA-256 verifier" in r.stderr, r.stderr
    assert not e.role_exists()


@pytest.mark.parametrize("part", [None, "", "everything"])
def test_a_run_without_a_known_part_changes_nothing(e, part):
    r = e.run(part, _verifier("x" * 32))
    assert r.returncode == 3 and "run with -v part=all or -v part=grants" in r.stderr, r.stderr
    assert not e.role_exists()


def test_grants_only_wants_the_role_to_exist(e):
    r = e.run("grants")
    assert r.returncode == 3 and "does not exist" in r.stderr, r.stderr


def test_a_public_grant_fails_the_closing_check_and_rolls_back(e):
    e.admin_sql("GRANT SELECT ON public.orders TO PUBLIC")
    r = e.run("all", _verifier("y" * 32))
    assert r.returncode == 3 and "+public.orders:SELECT" in r.stderr, r.stderr
    assert not e.role_exists()


def test_public_temp_fails_the_closing_check(e):
    e.admin_sql(f"GRANT TEMPORARY ON DATABASE {e.db} TO PUBLIC")
    r = e.run("all", _verifier("z" * 32))
    assert r.returncode == 3 and "TEMP" in r.stderr, r.stderr
    assert not e.role_exists()


def test_another_database_is_refused(e, tmp_path):
    text = e.file.read_text().replace(f"'{e.db}'", "'pivota'")
    e.file.write_text(text)
    r = e.run("all", _verifier("w" * 32))
    assert r.returncode == 3 and "not the sandbox database" in r.stderr, r.stderr
    assert not e.role_exists()


def test_a_missing_table_is_refused(e):
    e.admin_sql("DROP TABLE public.provision_idempotency")
    r = e.run("all", _verifier("v" * 32))
    assert r.returncode == 3 and "public.provision_idempotency" in r.stderr, r.stderr
    assert not e.role_exists()

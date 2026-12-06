"""scripts/sandbox/dump_prod_schema.sh: its prod-side refusals (controller D-2), driven through FAKE
pg_dump / psql binaries on PATH, so no database is needed and every refusal path is reached.

The fakes print what the test configures and log their argv and the libpq environment, which is how
the tests see that the password never reaches argv and that --lock-wait-timeout is passed.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/sandbox/dump_prod_schema.sh"
STAMP = "20261125T2300Z"
PASSWORD = "pw-NEVER-on-argv"
DSN = "postgresql://dumper:%s@192.0.2.25:5432/pivota?sslmode=require" % PASSWORD
TRAILER = "\n--\n-- PostgreSQL database dump complete\n--\n"
GOOD_SCHEMA = (
    "--\n-- PostgreSQL database dump\n--\n\\restrict k1\nSET statement_timeout = 0;\n"
    "CREATE TABLE public.a (id integer);\nCREATE TABLE public.b (id integer);\n\\unrestrict k1" + TRAILER
)


def _with(statement):
    return GOOD_SCHEMA.replace("\\unrestrict k1", statement + "\n\\unrestrict k1")


LEDGER_ROWS = ("INSERT INTO public.schema_migrations (id, applied_at) VALUES ('001_taxonomy.sql', "
               "'2026-01-01 00:00:00+00');")

FAKE_PG_DUMP = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_LOG/pg_dump.argv"
env | grep -E '^PG' | sort >> "$FAKE_LOG/pg_dump.env"
[ -n "${PGPASSFILE:-}" ] && cat "$PGPASSFILE" >> "$FAKE_LOG/pgpass"
if [ "$1" = "--version" ]; then echo "$FAKE_PG_DUMP_VERSION"; exit 0; fi
cat "$FAKE_SCHEMA"
"""
FAKE_PSQL = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_LOG/psql.argv"
env | grep -E '^PG' | sort >> "$FAKE_LOG/psql.env"
case "$*" in *" -c "*|*SHOW*) ;; *)  # the session that stays open: one answer for each question on stdin
  sql=""
  while IFS= read -r line; do
    printf '%s\\n' "$line" >> "$FAKE_LOG/psql.argv"
    sql="$sql $line"
    case "$sql" in
      *"pg_export_snapshot();"*) sql=""; echo "$FAKE_SNAPSHOT" ;;
      *"is distinct from"*"end;"*) sql=""
        if [ -e "$FAKE_LOG/asked" ]; then echo "${FAKE_SOURCE_LATER-$FAKE_SOURCE}"; else echo "$FAKE_SOURCE"; fi; : > "$FAKE_LOG/asked"
        [ -z "${FAKE_HOLDER_DIES:-}" ] || exit 1 ;;
    esac
  done
  exit 0 ;;
esac
case "$*" in *SHOW*) ;; *"set transaction snapshot '$FAKE_SNAPSHOT'"*) ;; *) echo "NOT IN THE SNAPSHOT: $*" >> "$FAKE_LOG/outside"; exit 1 ;; esac
case "$*" in
  *"pg_inherits"*) echo "$FAKE_CHILDREN" ;;
  *"with excluded as"*) echo "$FAKE_DEPENDENTS" ;;
  *"count(*) || '@'"*) echo "$FAKE_HEAD" ;;
  *has_table_privilege*) echo "$FAKE_WRITABLE" ;;
  *server_version_num*) echo "$FAKE_SERVER_NUM" ;;
  *string_agg*) echo "$FAKE_LEDGERS" ;;
  *"from public.schema_migrations"*) cat "$FAKE_LEDGER_ROWS" ;;
  *"from public.startup_sql_migrations"*) : ;;
  *information_schema.tables*) echo "$FAKE_LIVE" ;;
esac
"""


@pytest.fixture
def harness(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("pg_dump", FAKE_PG_DUMP), ("psql", FAKE_PSQL)):
        path = bin_dir / name
        path.write_text(body)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "log"
    log.mkdir()

    def run(schema=GOOD_SCHEMA, ledger_rows=LEDGER_ROWS, live="2 0 2", ledgers="schema_migrations", **env_extra):
        (tmp_path / "schema.sql").write_text(schema)
        (tmp_path / "rows.sql").write_text(ledger_rows + ("\n" if ledger_rows else ""))
        env = {"PATH": "%s:/usr/bin:/bin" % bin_dir, "HOME": str(tmp_path), "PIVOTA_ENV": "production",
               "DATABASE_URL": DSN, "STAMP": STAMP, "SCHEMA_DUMP_LOCAL_OUT_DIR": str(tmp_path / "drop"),
               "FAKE_LOG": str(log), "FAKE_SCHEMA": str(tmp_path / "schema.sql"),
               "FAKE_LEDGER_ROWS": str(tmp_path / "rows.sql"), "FAKE_LIVE": live, "FAKE_LEDGERS": ledgers,
               "FAKE_PG_DUMP_VERSION": "pg_dump (PostgreSQL) 17.6 (Debian 17.6-1.pgdg120+1)",
               "FAKE_SERVER_NUM": "170006", "FAKE_WRITABLE": "none", "FAKE_SOURCE": "ok", "FAKE_DEPENDENTS": "0", "FAKE_CHILDREN": "0", "FAKE_SNAPSHOT": "00000004-0000001A-1",
               "SCHEMA_DUMP_EXCLUDE_SCHEMAS": "other_app",
               "FAKE_HEAD": "1@2026-01-01T00:00:00Z", "SCHEMA_DUMP_EXPECT_DATABASE": "live_db-1:app.login@x",
               "SCHEMA_DUMP_LEDGER_FLOOR": "schema_migrations=1@2026-01-01T00:00:00Z"}
        env.update(env_extra)
        return subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)

    run.log = log
    run.drop = tmp_path / "drop"
    return run


def _dsn(user="dumper", password=PASSWORD):
    return "postgresql://%s:%s@192.0.2.25:5432/pivota?sslmode=require" % (user, password)


def _pgpass_field(value: bytes) -> bytes:  # the passfile's own escaping of one field
    return value.replace(b"\\", b"\\\\").replace(b":", b"\\:")


#: userinfo is RFC 3986: only %XX decodes; '+' and '\' are themselves (controller, after the 4th prod attempt).
@pytest.mark.parametrize("raw,decoded", [
    ("pw+plus", b"pw+plus"),          # '+' is itself, never a space
    ("pw\\back", b"pw\\back"),        # a backslash is itself
    ("pw\\x41", b"pw\\x41"),          # ... and never read as an escape
    ("pw%2Bplus", b"pw+plus"),        # %2B is '+'
    ("pw%5Cback", b"pw\\back"),       # %5C is '\'
    ("pw%3Acolon", b"pw:colon"),      # %3A is ':'
    ("pw%2541", b"pw%41"),            # %25 is '%', decoded once
    ("pw%c3%A9", "pwé".encode()),     # either case of hex, a byte at a time
])
def test_the_passfile_holds_the_passwords_exact_bytes(harness, raw, decoded):
    done = harness(DATABASE_URL=_dsn(password=raw))
    assert done.returncode == 0, done.stderr
    line = (harness.log / "pgpass").read_bytes().rstrip(b"\n").split(b"\n")[-1]
    assert line.endswith(b":" + _pgpass_field(decoded)), line
    assert line.split(b":")[0] == b"192.0.2.25"


@pytest.mark.parametrize("raw,decoded", [("dump+er", "dump+er"), ("dump%2Ber", "dump+er"), ("dump\\er", "dump\\er"),
                                         ("dump%5Cer", "dump\\er")])
def test_the_user_is_its_exact_bytes(harness, raw, decoded):
    done = harness(DATABASE_URL=_dsn(user=raw))
    assert done.returncode == 0, done.stderr
    assert "PGUSER=%s\n" % decoded in (harness.log / "pg_dump.env").read_text()
    line = (harness.log / "pgpass").read_bytes().rstrip(b"\n").split(b"\n")[-1]
    assert line.endswith(b":" + _pgpass_field(decoded.encode()) + b":" + PASSWORD.encode()), line


@pytest.mark.parametrize("field,raw", [
    ("password", "pw%zz"), ("password", "pw%4"), ("password", "pw%"), ("password", "pw%0A"), ("password", "pw%00"),
    ("password", "pw%7f"), ("password", "pw%1F"), ("password", "pw\tx"), ("user", "du%G1"), ("user", "du%0d"),
    ("user", "du\x7fx"),
])
def test_a_bad_escape_or_a_control_byte_is_refused_before_any_call(harness, field, raw):
    done = harness(DATABASE_URL=_dsn(**{field: raw}))
    assert done.returncode == 2 and "DATABASE_URL's %s has a control byte" % field in done.stderr, done.stderr
    assert raw not in done.stdout + done.stderr
    assert not (harness.log / "pg_dump.argv").exists() and not (harness.log / "psql.argv").exists()
    assert not harness.drop.exists()


def test_a_good_dump_is_written_with_the_dsn_never_on_argv(harness):
    done = harness()
    assert done.returncode == 0, done.stderr
    assert sorted(p.name for p in (harness.drop / STAMP).iterdir()) == ["_MANIFEST.json", "ledgers.sql.gz", "schema.sql.gz"]
    argv = (harness.log / "pg_dump.argv").read_text() + (harness.log / "psql.argv").read_text()
    assert PASSWORD not in argv and "postgresql://" not in argv and "dumper" not in argv
    assert PASSWORD not in done.stdout + done.stderr
    assert "--lock-wait-timeout=10s" in (harness.log / "pg_dump.argv").read_text()
    env = (harness.log / "pg_dump.env").read_text()
    assert "PGHOST=192.0.2.25" in env and "PGUSER=dumper" in env and "PGSSLMODE=require" in env
    assert "PGAPPNAME=sandbox-schema-dump" in env and "statement_timeout=120s" in env
    assert PASSWORD not in env  # only in the passfile
    assert (harness.log / "pgpass").read_text().strip().endswith(":" + PASSWORD)


@pytest.mark.parametrize("answer,match", [("database", "not in the expected database"), ("floor", "lacks what the live one has"),
                                          ("schema", "reviewed exclusion list"), ("", "could not check which database")])
def test_which_database_is_asked_before_anything_is_read_and_again_after_the_dump(harness, answer, match):
    done = harness(FAKE_SOURCE=answer)
    assert done.returncode == 3 and match in done.stderr and not harness.drop.exists()
    asked = (harness.log / "psql.argv").read_text()
    assert "with excluded as" not in asked and "has_table_privilege" not in asked and "schema_migrations" not in asked
    assert "--schema-only" not in (harness.log / "pg_dump.argv").read_text()
    (harness.log / "asked").unlink()
    done = harness(FAKE_SOURCE_LATER=answer)
    assert done.returncode == 3 and match in done.stderr and not harness.drop.exists()
    assert "--schema-only" in (harness.log / "pg_dump.argv").read_text()


def test_everything_is_read_in_the_checked_sessions_snapshot(harness):
    assert harness().returncode == 0 and not (harness.log / "outside").exists()
    assert "--snapshot=00000004-0000001A-1 " in (harness.log / "pg_dump.argv").read_text()
    asked = (harness.log / "psql.argv").read_text()
    assert asked.index("begin isolation level repeatable read read only; set local idle_in_transaction_session_timeout = 0;") \
        < asked.index("pg_export_snapshot") < asked.index("is distinct from") < asked.index("with excluded as")


@pytest.mark.parametrize("env,match", [({"FAKE_SNAPSHOT": ""}, "could not open the session"), ({"FAKE_SNAPSHOT": "x'; drop"}, "could not open the session"),
                                       ({"FAKE_HOLDER_DIES": "1"}, "could not check which database"),  # the second time it is asked
                                       ({"FAKE_DEPENDENTS": ""}, "could not check what depends"), ({"FAKE_DEPENDENTS": "x"}, "could not check what depends"),
                                       ({"FAKE_CHILDREN": ""}, "could not check what an excluded schema inherits"),
                                       ({"FAKE_CHILDREN": "2"}, "2 tables inherit across"), ({"FAKE_DEPENDENTS": "3"}, "3 dumped objects depend"),
                                       ({"FAKE_HEAD": "x"}, "could not read the head"), ({"FAKE_HEAD": "1@"}, "could not read the head"),
                                       ({"FAKE_HEAD": "1@-"}, "is behind the floor"), ({"FAKE_LEDGERS": "odd"}, "is not an ordinary table"),
                                       ({"FAKE_LEDGERS": "odd schema_migrations"}, "is not an ordinary table"),
                                       ({"FAKE_WRITABLE": "grants"}, "grants, over the whole instance")])
def test_what_could_not_be_checked_never_leaves_prod(harness, env, match):
    done = harness(**env)
    assert done.returncode == 3 and match in done.stderr, done.stderr
    assert not harness.drop.exists()


def test_no_call_can_wait_on_a_password_prompt(harness):
    """Every psql and pg_dump that connects is -w: one the passfile does not answer fails at once instead of prompting."""
    done = harness()
    assert done.returncode == 0, done.stderr
    dumps = [line for line in (harness.log / "pg_dump.argv").read_text().splitlines() if line != "--version"]
    assert dumps and all(line.startswith("--no-password ") for line in dumps), dumps
    calls = [line for line in (harness.log / "psql.argv").read_text().splitlines() if line.startswith("-")]
    assert len(calls) >= 3 and all(line.startswith("-wXAt") for line in calls), calls


def test_libpqs_own_variables_redirect_nothing(harness):
    done = harness(PGHOSTADDR="192.0.2.66", PGSERVICE="other", PGSERVICEFILE="/tmp/x", PGDATABASE="other", PGOPTIONS="-c x=y", PGPASSWORD="x", PGTZ="x")
    assert done.returncode == 0, done.stderr
    for name in ("psql.env", "pg_dump.env"):
        seen = {line.split("=")[0] for line in (harness.log / name).read_text().splitlines()}
        assert seen <= {"PGUSER", "PGHOST", "PGPORT", "PGDATABASE", "PGPASSFILE", "PGSSLMODE", "PGAPPNAME", "PGOPTIONS"}
        assert "PGDATABASE=pivota" in (harness.log / name).read_text() and "x=y" not in (harness.log / name).read_text()


@pytest.mark.parametrize("line,refused", [
    ("-- nothing of it", False), ("SELECT 'another_app', other_apps, myother_app, otherapp", False), ("SELECT other_app.t", True), ("OTHER_APP.t", True),
    ("Other_App.t", True), ("other_app . t", True), ("other_app/**/.t", True), ("other_app\n.t", True), ("format('%I.t', 'other_app')", True),
    ('"other_app".t', True), ("SET search_path TO 'other_app', 'public'", True), ("DEFAULT 'other_app'", True), ("other_app", True),
    ('U&"other\\005fapp".t', True), ("u&'x'", True),
    ("E'select 1 from \\x6fther_app.t'", True), ("e'\\u006fther'", True), ("E'\\U0000006f'", True), ("E'other\\137app'", True),
    ("E'a\\\\\\x6f'", True), ("E'it''s \\x6f'", True), ("E'two\nlines \\x6f'", True), ("E'\\n\\t\\\\ \\' \\x6f'", True),
    ("E'a\\\\d+\\\\x\\\\1'", False), ("E'line\\n'", False), ("'a\\x6f'", False), ("E'plain' || 'a\\x6f'", False), ("E'' || '\\1'", False),
    ("somethingE'\\x6f'", False), ("decode('6f', 'hex')", False), ("menu&'x'", False), ("'other_' || 'app.t'", False),  # the limit, said in the script
])
def test_an_excluded_schemas_name_is_looked_for_as_a_word_anywhere(harness, line, refused):
    body = "CREATE FUNCTION public.f() RETURNS void LANGUAGE sql AS $$ %s $$;" % line
    done = harness(schema=GOOD_SCHEMA.replace("\\unrestrict k1", body + "\n\\unrestrict k1"))
    assert (done.returncode == 3 and any(w in done.stderr for w in ("names an excluded schema", "U& name", "E'' string"))) is refused, done.stderr
    assert harness.drop.exists() is not refused and "other_app" not in done.stderr
    if not refused:
        assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("which,match", [("other_app", "could not look for an excluded schema's name"), ("U&", "U& name or string on "), ("xuU0-7", "E'' string")])
def test_a_search_that_failed_is_a_refusal(harness, tmp_path, which, match):
    """grep that cannot read (exit 2, no count) is not a count of 0."""
    import shutil

    fake = tmp_path / "bin" / "grep"
    fake.write_text('#!/bin/bash\ncase "$*" in *-c*"%s"*) exit 2 ;; esac\nexec "%s" "$@"\n' % (which, shutil.which("grep")))
    fake.chmod(0o755)
    done = harness()
    assert done.returncode == 3 and match in done.stderr and not harness.drop.exists(), done.stderr


def test_with_nothing_excluded_the_word_is_nothing_special(harness):
    import json

    body = "CREATE FUNCTION public.f() RETURNS void LANGUAGE sql AS $$ SELECT none, other_app.t, U&'x', E'\\x6f' $$;"
    done = harness(schema=GOOD_SCHEMA.replace("\\unrestrict k1", body + "\n\\unrestrict k1"), SCHEMA_DUMP_EXCLUDE_SCHEMAS="none")
    assert done.returncode == 0, done.stderr
    assert "--exclude-schema" not in (harness.log / "pg_dump.argv").read_text() and "array[]::pg_catalog.text[]" in (harness.log / "psql.argv").read_text()
    import hashlib

    manifest = json.loads((harness.drop / STAMP / "_MANIFEST.json").read_text())
    assert manifest["excluded_schemas_sha256"] == hashlib.sha256(b"none").hexdigest()


def test_the_armed_list_is_what_is_left_out(harness):
    import hashlib
    import json

    assert harness(SCHEMA_DUMP_EXCLUDE_SCHEMAS="app_a app_b2").returncode == 0
    assert "--exclude-schema=app_a --exclude-schema=app_b2 " in (harness.log / "pg_dump.argv").read_text()
    assert "array['app_a','app_b2']" in (harness.log / "psql.argv").read_text()
    manifest = json.loads((harness.drop / STAMP / "_MANIFEST.json").read_text())
    assert manifest["excluded_schemas_sha256"] == hashlib.sha256(b"app_a app_b2").hexdigest() and "app_" not in json.dumps(manifest)


@pytest.mark.parametrize("statement", [
    "CREATE USER MAPPING FOR dumper SERVER other OPTIONS (user 'u', password 'p');",
    "CREATE SERVER other FOREIGN DATA WRAPPER postgres_fdw OPTIONS (host 'x');",
    "GRANT SELECT ON public.a TO reader;",
    "REVOKE ALL ON public.a FROM PUBLIC;",
    "CREATE SUBSCRIPTION s CONNECTION 'host=x password=p' PUBLICATION p;",
    "create user mapping for u server s options (password 'p');",
    "ALTER DEFAULT PRIVILEGES GRANT ALL ON TABLES TO r;",
    "SET ROLE postgres;",
    "DO $$ BEGIN NULL; END $$;",
    "CREATE FOREIGN TABLE ft (a int) SERVER s;",
    "COPY public.a (id) FROM stdin;",
])
def test_a_forbidden_statement_never_leaves_prod(harness, statement):
    done = harness(schema=GOOD_SCHEMA.replace("\\unrestrict k1", statement + "\n\\unrestrict k1"))
    assert done.returncode == 3, done.stdout + done.stderr
    assert "forbidden statement" in done.stderr and "'p'" not in done.stderr
    assert not harness.drop.exists()


@pytest.mark.parametrize("literal", ["'owner@person.example'", "'sk_live_abc'", "'shpat_x'", "'" + "ab" * 16 + "'"])
def test_a_literal_secret_never_leaves_prod(harness, literal):
    done = harness(schema=GOOD_SCHEMA.replace("\\unrestrict k1", "CREATE TABLE public.c (a text DEFAULT %s);\n\\unrestrict k1" % literal))
    assert done.returncode == 3 and "looks like a secret or a person" in done.stderr
    assert literal.strip("'") not in done.stdout + done.stderr
    assert not harness.drop.exists()


def test_a_truncated_schema_never_leaves_prod(harness):
    done = harness(schema=GOOD_SCHEMA.replace(TRAILER, "\n"))
    assert done.returncode == 3 and "completion trailer" in done.stderr
    assert not harness.drop.exists()


def test_a_table_shortfall_never_leaves_prod(harness):
    done = harness(live="3 0 3")  # the dump has 2 CREATE TABLEs, the "source" 3
    assert done.returncode == 3 and "fewer tables" in done.stderr
    assert not harness.drop.exists()


def test_an_unreadable_live_count_is_a_refusal(harness):
    for live in ("", "0", "2", "00", "x", "-1", "0 0 0", "2 0", "2 x 2", "2 0 x", "2 0 2 1", " 2 0 2", "2  0 2",
                 "2 0 3"):  # the last: a base table that is neither permanent nor unlogged
        done = harness(live=live)
        assert done.returncode == 3 and "count the source" in done.stderr and not harness.drop.exists(), live


#: pg_dump's own shape for an UNLOGGED table (with its primary key, as pg_dump writes it after the tables).
UNLOGGED = ("CREATE UNLOGGED TABLE public.u (k text NOT NULL, n integer DEFAULT 0 NOT NULL);\n"
            "ALTER TABLE ONLY public.u\n    ADD CONSTRAINT u_pkey PRIMARY KEY (k);")


def test_an_unlogged_table_is_counted_as_dumped(harness):
    done = harness(schema=_with(UNLOGGED), live="2 1 3")
    assert done.returncode == 0, done.stderr
    manifest = json.loads((harness.drop / STAMP / "_MANIFEST.json").read_text())
    assert manifest["tables_in_dump"] == 3 and manifest["tables_live"] == 3


@pytest.mark.parametrize("schema,live", [
    (GOOD_SCHEMA, "2 1 3"),                                                       # the unlogged one is missing
    (_with("CREATE TABLE public.c (id integer);"), "2 1 3"),                      # ... and a permanent extra does not cover it
    (_with(UNLOGGED).replace("CREATE TABLE public.b (id integer);\n", ""), "2 1 3"),  # a permanent one is missing
    (_with(UNLOGGED + "\nCREATE UNLOGGED TABLE public.v (k text);"), "3 0 3"),     # unlogged extras do not cover it
])
def test_a_missing_table_of_either_kind_is_still_refused(harness, schema, live):
    done = harness(schema=schema, live=live)
    assert done.returncode == 3 and "fewer tables" in done.stderr and not harness.drop.exists(), done.stderr


def test_an_unlogged_table_passes_the_apply_and_stays_unlogged():
    """The sandbox keeps it UNLOGGED, as pg_dump wrote it: the sandbox's schema is the source's, and an unlogged
    table there behaves as it does in the source (a crash empties it)."""
    from jobs import sandbox_schema_apply as A

    plan = A.validate_schema_sql(_with(UNLOGGED))
    assert any(sql.lstrip().startswith("CREATE UNLOGGED TABLE public.u") for sql in plan.statements)


@pytest.mark.parametrize("row", [
    "INSERT INTO public.schema_migrations (id, applied_at, extra) VALUES ('a', 'b', 'c');",
    "INSERT INTO public.orders (id) VALUES ('1');",
    "INSERT INTO public.schema_migrations (id, applied_at) VALUES ('a', 'b'); DROP TABLE x;",
    "INSERT INTO public.schema_migrations (id, applied_at) VALUES (E'a', 'b');",
])
def test_a_ledger_line_that_is_not_an_explicit_column_insert_never_leaves_prod(harness, row):
    done = harness(ledger_rows=row)
    assert done.returncode == 3 and "ledger dump" in done.stderr
    assert not harness.drop.exists()


@pytest.mark.parametrize("meta", ["\\connect other", "\\! id"])
def test_a_foreign_meta_command_never_leaves_prod(harness, meta):
    done = harness(schema=GOOD_SCHEMA.replace("\\unrestrict k1", meta + "\n\\unrestrict k1"))
    assert done.returncode == 3 and "meta-command" in done.stderr


@pytest.mark.parametrize("env,match", [
    ({"PIVOTA_ENV": "sandbox"}, "PIVOTA_ENV=production"),
    ({"PIVOTA_ENV": ""}, "PIVOTA_ENV=production"),
    ({"STAMP": "now"}, "STAMP"),
    ({"SCHEMA_DUMP_LOCK_WAIT": "forever"}, "SCHEMA_DUMP_LOCK_WAIT"),
    ({"SCHEMA_DUMP_DEADLINE_SECONDS": "10m"}, "SCHEMA_DUMP_DEADLINE_SECONDS"),
    ({"DATABASE_URL": "postgresql://u:p@/db?host=/cloudsql/x"}, "not of the form"),
    ({"DATABASE_URL": "postgresql://u:p@h/db?sslmode=require&host=/tmp"}, "not of the form"),
    ({"SCHEMA_DUMP_LOCAL_OUT_DIR": "", "SANDBOX_SCHEMA_GCS_URI": "gs://other-bucket/schema"}, "sandbox drop bucket"),
    ({"SCHEMA_DUMP_LOCAL_OUT_DIR": "", "SANDBOX_SCHEMA_GCS_URI": "gs://pivota-sandbox-catalog-drop/../x"}, "'..'"),
])
def test_bad_settings_are_refused_before_any_database_call(harness, env, match):
    done = harness(**env)
    assert done.returncode == 2 and match in done.stderr, done.stderr
    assert not (harness.log / "pg_dump.argv").exists() or "--schema-only" not in (harness.log / "pg_dump.argv").read_text()
    assert PASSWORD not in done.stderr


def test_a_dump_never_overwrites_a_stamp(harness):
    assert harness().returncode == 0
    again = harness()
    assert again.returncode != 0 and "never overwrites" in again.stderr


def test_the_check_subcommand_runs_only_the_refusals(tmp_path):
    schema, ledgers = tmp_path / "s.sql", tmp_path / "l.sql"
    schema.write_text(GOOD_SCHEMA)
    ledgers.write_text(LEDGER_ROWS + "\n-- sandbox ledger dump complete\n")
    ok = subprocess.run(["bash", str(SCRIPT), "check", str(schema), str(ledgers)], capture_output=True, text=True,
                        env={"PATH": "/usr/bin:/bin"})
    assert ok.returncode == 0 and "CHECK OK" in ok.stdout
    schema.write_text(GOOD_SCHEMA.replace("\\unrestrict k1", "GRANT ALL ON a TO b;\n\\unrestrict k1"))
    bad = subprocess.run(["bash", str(SCRIPT), "check", str(schema), str(ledgers)], capture_output=True, text=True,
                         env={"PATH": "/usr/bin:/bin"})
    assert bad.returncode == 3


def test_the_bucket_is_the_same_one_the_python_jobs_pin():
    from config.sandbox_identity import SANDBOX_DROP_BUCKET

    assert 'SANDBOX_DROP_BUCKET="%s"' % SANDBOX_DROP_BUCKET in SCRIPT.read_text()


def test_no_timeout_binary_means_no_prod_run(harness, tmp_path):
    """Outside local test mode, a missing coreutils `timeout` is a refusal (every prod call has a deadline)."""
    if os.path.exists("/usr/bin/timeout") or os.path.exists("/bin/timeout"):
        pytest.skip("this host has coreutils timeout on /usr/bin or /bin")
    done = harness(SCHEMA_DUMP_LOCAL_OUT_DIR="", SANDBOX_SCHEMA_GCS_URI="gs://pivota-sandbox-catalog-drop/schema")
    assert done.returncode == 2 and "timeout is required" in done.stderr


def test_pg_dumps_own_restrict_key_is_not_a_secret(harness):
    key = "F3TsolvOl5pCPhpgaXeCjBbfIaJ7fz6kwAb6nHRoD5BbjffG0OGvUuCamceG4Nh"
    done = harness(schema=GOOD_SCHEMA.replace("k1", key))
    assert done.returncode == 0, done.stderr


def test_the_manifest_records_pg_dump_s_version_and_the_server_s(harness):
    import gzip  # noqa: F401
    import json

    done = harness()
    assert done.returncode == 0, done.stderr
    manifest = json.loads((harness.drop / STAMP / "_MANIFEST.json").read_text())
    assert manifest["pg_dump_version"] == "17.6" and manifest["server_version_num"] == 170006


@pytest.mark.parametrize("version,server", [
    ("pg_dump (PostgreSQL) 18.1", "170006"),   # newer pg_dump than the server: its SETs would not apply
    ("pg_dump (PostgreSQL) 16.9", "170006"),
    ("pg_dump (PostgreSQL) 17.6", "160004"),
])
def test_a_pg_dump_of_another_major_version_never_dumps(harness, version, server):
    done = harness(FAKE_PG_DUMP_VERSION=version, FAKE_SERVER_NUM=server)
    assert done.returncode == 3 and "is not the server's major version" in done.stderr, done.stderr
    assert not (harness.log / "pg_dump.argv").read_text().replace("--version\n", "").strip()  # never dumped
    assert not harness.drop.exists()


def test_an_unreadable_server_version_never_dumps(harness):
    done = harness(FAKE_SERVER_NUM="")
    assert done.returncode == 3 and "server's version" in done.stderr
    assert not harness.drop.exists()


def test_a_bare_carriage_return_never_leaves_prod(harness):
    done = harness(schema=GOOD_SCHEMA.replace("\\unrestrict k1", "-- note\rCREATE ROLE x;\n\\unrestrict k1"))
    assert done.returncode == 3 and "carriage return" in done.stderr
    assert not harness.drop.exists()


def test_a_refusal_message_does_not_carry_the_exit_code(harness):
    done = harness(schema=GOOD_SCHEMA.replace("\\unrestrict k1", "GRANT SELECT ON public.a TO r;\n\\unrestrict k1"))
    assert done.returncode == 3
    assert done.stderr.strip().endswith("GRANT ,") and ", 3" not in done.stderr


#: One sample per secret kind; the dump (bash) and the apply (Python) must each refuse every one.
SECRET_SAMPLES = (
    "owner@person.example", "sk_live_abc", "sk-ant-api03-abcdefghijklmnopqrstu", "sk-proj-abcdefghijklmnopqr",
    "shpat_x", "ghp_abc", "github_pat_11ABCDEFG", "xoxb-123", "whsec_abc",
    "AKIA" + "ABCDEFGHIJKLMNOP", "AIza" + "B" * 35, "eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.sig",
    "postgresql://u:hunter2@db/x", "host=db password=hunter2", "+14155550123", "415-555-0123",
    "ab" * 16, "QUJD" * 11,
)


@pytest.mark.parametrize("sample", SECRET_SAMPLES)
def test_every_secret_kind_is_refused_by_the_dump_and_by_the_apply(harness, sample):
    from jobs import sandbox_schema_apply as A

    statement = "CREATE TABLE public.c (a text DEFAULT '%s');" % sample
    done = harness(schema=GOOD_SCHEMA.replace("\\unrestrict k1", statement + "\n\\unrestrict k1"))
    assert done.returncode == 3 and "looks like a secret or a person" in done.stderr, (sample, done.stderr)
    assert sample not in done.stdout + done.stderr
    with pytest.raises(A.SchemaRefused, match="secret or a person"):
        A.validate_schema_sql(GOOD_SCHEMA.replace("\\unrestrict k1", statement + "\n\\unrestrict k1"))


#: The identity fold's translate() target: a public code constant whose 49 letters match the long-base64 kind.
FOLD = "AAAAAAEEEEIIIIOOOOOUUUUYaaaaaaeeeeiiiiooooouuuuyy"
ACCENTED = "ÀÁÂÃÄÅÈÉÊËÌÍÎÏÒÓÔÕÖÙÚÛÜÝàáâãäåèéêëìíîïòóôõöùúûüýÿ"
#: The shapes a dump carries it in: a function body as written (migration 260), an expression index as
#: pg_get_indexdef prints one, a plain DEFAULT.
FOLD_STATEMENTS = (
    "CREATE FUNCTION public.catalog_products_identity_fold(expression text) RETURNS text\n"
    "    LANGUAGE sql IMMUTABLE PARALLEL SAFE\n    AS $$\n  SELECT trim(regexp_replace(lower(translate("
    "regexp_replace(coalesce(expression, ''), '[·•]', '', 'g'), '%s', '%s')), '[^[:alnum:]]+', ' ', 'g'))\n$$;"
    % (ACCENTED, FOLD),
    "CREATE INDEX i ON public.a USING btree (TRIM(BOTH FROM regexp_replace(lower(translate((id)::text, "
    "'%s'::text, '%s'::text)), '[^[:alnum:]]+'::text, ' '::text, 'g'::text)));" % (ACCENTED, FOLD),
    "CREATE TABLE public.c (a text DEFAULT '%s');" % FOLD,
)



def test_the_identity_fold_constant_is_the_same_in_both_scanners_and_in_the_code_that_writes_it():
    from jobs import sandbox_schema_apply as A

    assert A._IDENTITY_FOLD_LITERAL == "'%s'" % FOLD
    assert SCRIPT.read_text().count('\nIDENTITY_FOLD_LITERAL="\'%s\'"\n' % FOLD) == 1
    assert "'%s', '%s'" % (ACCENTED, FOLD) in (
        ROOT / "db/migrations/260_catalog_products_own_name_norm.sql.disabled").read_text()


@pytest.mark.parametrize("statement", FOLD_STATEMENTS)
def test_the_identity_fold_passes_the_dump_and_the_apply(harness, tmp_path, statement):
    from jobs import sandbox_schema_apply as A

    done = harness(schema=_with(statement))
    assert done.returncode == 0, done.stderr
    A.validate_schema_sql(_with(statement))
    (tmp_path / "s.sql").write_text(_with(statement))  # the `check` that the human read and promote run
    (tmp_path / "l.sql").write_text(LEDGER_ROWS + "\n-- sandbox ledger dump complete\n")
    checked = subprocess.run(["bash", str(SCRIPT), "check", str(tmp_path / "s.sql"), str(tmp_path / "l.sql")],
                             capture_output=True, text=True)
    assert checked.returncode == 0 and "CHECK OK" in checked.stdout, checked.stderr


#: Near the fold but not it, each still refused by both: one letter changed, all lower case, one letter more
#: or less, the fold run on into another base64 run (either side), the fold beside a real one, a doubled
#: fold, and a translate() over another long run of plain letters (two shapes).
FOLD_NEAR_MISSES = (
    "CREATE TABLE public.c (a text DEFAULT '%s');" % FOLD.replace("UUUUY", "UUUUZ"),
    "CREATE TABLE public.c (a text DEFAULT '%s');" % FOLD.lower(),
    "CREATE TABLE public.c (a text DEFAULT '%sy');" % FOLD,
    "CREATE TABLE public.c (a text DEFAULT '%s');" % FOLD[1:],
    "CREATE TABLE public.c (a text DEFAULT '%s');" % (FOLD + "QUJD" * 11),
    "CREATE TABLE public.c (a text DEFAULT '%s');" % ("QUJD" * 11 + FOLD),
    "CREATE TABLE public.c (a text DEFAULT ('%s' || '%s'));" % (FOLD, "QUJD" * 11),
    "CREATE TABLE public.c (a text DEFAULT '%s');" % (FOLD * 2),
    "CREATE TABLE public.c (a text DEFAULT translate('x', '%s', '%s'));" % (ACCENTED, "B" * 49),
    "CREATE TABLE public.c (a text DEFAULT translate('x', 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOP', 'x'));",
)


@pytest.mark.parametrize("statement", FOLD_NEAR_MISSES)
def test_anything_but_the_exact_fold_is_still_refused_by_the_dump_and_by_the_apply(harness, statement):
    from jobs import sandbox_schema_apply as A

    done = harness(schema=_with(statement))
    assert done.returncode == 3 and "looks like a secret or a person" in done.stderr, (statement, done.stderr)
    with pytest.raises(A.SchemaRefused, match="secret or a person"):
        A.validate_schema_sql(_with(statement))

@pytest.mark.parametrize("shell", ["bash", "/bin/bash"])
def test_a_dump_full_of_hits_is_refused_with_its_reason_every_time(tmp_path, shell):
    """Enough hits that the scan's output overflows a pipe buffer: a reader that stopped early would SIGPIPE
    the fold's sed, and pipefail + set -e would exit 141 with no reason instead of the refusal (controller,
    23e2b8dce review)."""
    body = "".join("CREATE INDEX i%d ON public.a USING btree (id) WHERE (id = '%s');\n" % (n, "QUJD" * 11)
                   for n in range(50000))
    (tmp_path / "s.sql").write_text(GOOD_SCHEMA.replace("\\unrestrict k1", body + "\\unrestrict k1"))
    (tmp_path / "l.sql").write_text(LEDGER_ROWS + "\n-- sandbox ledger dump complete\n")
    for _ in range(5):
        done = subprocess.run([shell, str(SCRIPT), "check", str(tmp_path / "s.sql"), str(tmp_path / "l.sql")],
                              capture_output=True, text=True)
        assert done.returncode == 3 and "looks like a secret or a person" in done.stderr, (done.returncode, done.stderr)
        assert "QUJD" not in done.stdout + done.stderr

#: The three text tools in the script that read a tool's own output, not the dump; every other grep, sed, tr,
#: sort and awk reads the dump and must run under `env LC_ALL=C`.
NOT_OVER_THE_DUMP = (
    "PG_DUMP_VERSION=$(pg_dump --version | sed -nE ",
    "sha256() { if command -v sha256sum >/dev/null; then sha256sum \"$1\"; else shasum -a 256 \"$1\"; fi | awk ",
    "| sed -E 's/.*\"access_token\" *: *\"([^\"]+)\".*/\\1/')\" > \"$WORK/auth.h\" )",
)


def test_every_text_tool_over_the_dump_runs_in_the_c_locale():
    """A UTF-8 locale widens grep's [A-Za-z] to accented letters (the dump image's LANG did), so every scan of
    the dump runs as bytes, the way the apply's ASCII ranges read it (controller, 6941f4ad3's image)."""
    import re

    outside, allowed = [], set()
    for line in SCRIPT.read_text().splitlines():
        if line.lstrip().startswith("#"):
            continue
        for m in re.finditer(r"(?<![\w./-])(grep|sed|tr|sort|awk)(?![\w-])", line):
            if line[:m.start()].endswith("env LC_ALL=C "):
                continue
            hit = [a for a in NOT_OVER_THE_DUMP if a in line]
            if hit:
                allowed.update(hit)
            else:
                outside.append(line.strip())
    assert outside == []
    assert allowed == set(NOT_OVER_THE_DUMP)
    body = SCRIPT.read_text().split("check_files() {", 1)[1].split("\n}\n", 1)[0]
    assert body.count("env LC_ALL=C grep -Eo \"$SECRETS\"") == 1 and body.count("env LC_ALL=C sed \"s/$IDENTITY_FOLD_LITERAL") == 1
    assert "export LC_ALL" not in SCRIPT.read_text()  # pg_dump's and psql's encoding handling is left alone


#: A grep that widens ranges outside the C locale, the way GNU grep does in a UTF-8 locale: each Latin-1
#: letter (two UTF-8 bytes, C3 80..BF) reads as an ASCII letter unless LC_ALL=C. It lets every machine run
#: what a widening locale does, whatever its own grep and locales.
WIDENING_GREP = r'''#!/usr/bin/env python3
import os, re, subprocess, sys, tempfile
real, args = os.environ["REAL_GREP"], sys.argv[1:]
if os.environ.get("LC_ALL") == "C":
    os.execv(real, [real] + args)
widen = lambda b: re.sub(rb"\xc3[\x80-\xbf]", b"A", b)
i = 0
while i < len(args) and args[i].startswith("-") and args[i] != "--":
    i += 1
i += 1 + (i < len(args) and args[i] == "--")
opts, files = args[:i], args[i:]
with tempfile.TemporaryDirectory() as d:
    if files:
        copies = []
        for n, f in enumerate(files):
            copies.append(os.path.join(d, str(n)))
            with open(f, "rb") as src, open(copies[-1], "wb") as dst:
                dst.write(widen(src.read()))
        sys.exit(subprocess.run([real] + opts + copies).returncode)
    sys.exit(subprocess.run([real] + opts, input=widen(sys.stdin.buffer.read())).returncode)
'''
ACCENTED_RUN = "CREATE TABLE public.c (a text DEFAULT '%s');" % ACCENTED


@pytest.fixture
def widening(tmp_path):
    import shutil

    real = shutil.which("grep")
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "grep").write_text(WIDENING_GREP)
    (shim / "grep").chmod(0o755)
    env = dict(os.environ, PATH="%s:%s" % (shim, os.environ["PATH"]), REAL_GREP=real,
               LANG="en_US.UTF-8", LC_ALL="en_US.UTF-8")
    # the shim does widen: without LC_ALL=C the accented letters are a long base64 run
    probe = subprocess.run(["grep", "-Eo", "[A-Za-z0-9+/]{40,}"], input=ACCENTED + "\n", env=env,
                           capture_output=True, text=True)
    assert probe.returncode == 0 and probe.stdout.strip(), probe
    return env


def _check(tmp_path, statement, env):
    (tmp_path / "s.sql").write_text(_with(statement))
    (tmp_path / "l.sql").write_text(LEDGER_ROWS + "\n-- sandbox ledger dump complete\n")
    return subprocess.run(["bash", str(SCRIPT), "check", str(tmp_path / "s.sql"), str(tmp_path / "l.sql")],
                          capture_output=True, text=True, env=env)


@pytest.mark.parametrize("statement", FOLD_STATEMENTS + (ACCENTED_RUN,))
def test_the_fold_and_accented_letters_pass_where_grep_widens_ranges(tmp_path, widening, statement):
    """Accented letters are no secret kind on either side: the apply's ranges are ASCII code points."""
    from jobs import sandbox_schema_apply as A

    done = _check(tmp_path, statement, widening)
    assert done.returncode == 0 and "CHECK OK" in done.stdout, done.stderr
    A.validate_schema_sql(_with(statement))


@pytest.mark.parametrize("statement", FOLD_NEAR_MISSES[:3] + (
    "CREATE TABLE public.c (a text DEFAULT '%s');" % ("QUJD" * 11),))
def test_a_real_hit_is_still_refused_where_grep_widens_ranges(tmp_path, widening, statement):
    done = _check(tmp_path, statement, widening)
    assert done.returncode == 3 and "looks like a secret or a person" in done.stderr, done.stderr


def _widening_locale():
    for loc in ("en_US.UTF-8", "en_US.utf8", "C.UTF-8", "C.utf8"):
        probe = subprocess.run(["grep", "-Eo", "[A-Za-z0-9+/]{40,}"], input=ACCENTED + "\n", capture_output=True,
                               text=True, env=dict(os.environ, LANG=loc, LC_ALL=loc))
        if probe.returncode == 0 and probe.stdout.strip():
            return loc
    return None


@pytest.mark.parametrize("statement", FOLD_STATEMENTS[:2] + (ACCENTED_RUN,))
def test_the_fold_passes_in_a_real_locale_whose_grep_widens_ranges(tmp_path, statement):
    loc = _widening_locale()
    if loc is None:
        pytest.skip("no installed locale makes this machine's grep widen [A-Za-z] to accented letters "
                    "(BSD grep or ugrep; GNU grep needs a UTF-8 locale such as en_US.UTF-8)")
    done = _check(tmp_path, statement, dict(os.environ, LANG=loc, LC_ALL=loc))
    assert done.returncode == 0 and "CHECK OK" in done.stdout, (loc, done.stderr)

@pytest.mark.parametrize("answer,match", [
    ("role", "superuser or can create roles"),
    ("table", "owns or may write a table"),
    ("member", "member of another role"),
    ("create", "may CREATE in the database or a schema"),
    ("definer", "SECURITY DEFINER function"),
    # the 8155964d4 review, (f)
    ("rw", "session is not read-only"),
    ("settings", "per-role settings"),
    ("owns", "owns a function, type, schema, large object"),
    ("lo", "may write a large object"),
    ("priv", "may create a trigger or a foreign key"),  # the d66c349c9 review, finding 1
    ("", "could not check the credential"),
    ("something else", "could not check the credential"),
])
def test_a_credential_that_could_write_never_dumps(harness, answer, match):
    """infra T6: prod's full DATABASE_URL supplied by mistake must fail closed, before any pg_dump."""
    done = harness(FAKE_WRITABLE=answer)
    assert done.returncode == 3 and match in done.stderr, done.stderr
    assert not (harness.log / "pg_dump.argv").read_text().replace("--version\n", "").strip()  # never dumped
    assert not harness.drop.exists()


def test_the_privilege_check_runs_before_the_dump_and_is_read_only(harness):
    done = harness()
    assert done.returncode == 0, done.stderr
    calls = (harness.log / "psql.argv").read_text()
    check = next(line for line in calls.splitlines() if "has_table_privilege" in line)
    assert all(word not in check.lower() for word in ("insert into", "update ", "delete from", "truncate ", "grant", "create "))
    for kind in ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "USAGE", "CREATE", "EXECUTE"):
        assert "'%s'" % kind in calls
    for needle in ("relowner", "rolsuper", "pg_auth_members", "has_any_column_privilege", "has_sequence_privilege",
                   "has_schema_privilege", "has_database_privilege", "prosecdef", "'S', 'v', 'f', 'm'",
                   "transaction_read_only", "pg_db_role_setting", "pg_shdepend", "proowner", "typowner",
                   "nspowner", "lomowner", "lomacl", "lo_compat_privileges",
                   # unreachable while PGOPTIONS forces read-only; pinned so it is not lost
                   "or pg_catalog.current_setting('default_transaction_read_only') <> 'on' then 'rw'",
                   # the d66c349c9 review: TRIGGER/REFERENCES/MAINTAIN, foreign servers, parameters; catalogs qualified
                   "'TRIGGER', 'REFERENCES', 'MAINTAIN'", "pg_catalog.aclexplode(t.attacl)", "pg_catalog.pg_foreign_server",
                   "pg_catalog.pg_foreign_data_wrapper", "pg_catalog.pg_parameter_acl", "from pg_catalog.pg_db_role_setting s",
                   "from pg_catalog.pg_auth_members m"):
        assert needle in calls, needle


def test_every_session_the_dump_opens_is_read_only(harness):
    """A client option outranks the role's own default, so even a credential whose role is not read-only
    can neither write nor lo_create nor ALTER anything in these sessions (8155964d4 review, (f))."""
    done = harness()
    assert done.returncode == 0, done.stderr
    env = (harness.log / "pg_dump.env").read_text()
    options = next(line for line in env.splitlines() if line.startswith("PGOPTIONS="))
    assert "default_transaction_read_only=on" in options
    assert "search_path=pg_catalog,pg_temp" in options  # the d66c349c9 review, finding 2

"""infra/gcp/restore_to_cloudsql.sh: no database name is assumed, driven through a FAKE gcloud.

The fake keeps a secret, its versions and a set of databases with table counts, and it RUNS the
program of every Cloud Run job the script creates (against a fake asyncpg), so what is under test is
the program text as it survived the shell and gcloud's --args syntax. Every name here is invented.
"""

from __future__ import annotations

import importlib.util
import json
import os
import pty
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "infra/gcp/restore_to_cloudsql.sh"
TOOL = ROOT / "infra/gcp/_dsn_database.py"
URI = "gs://pivota-staging-example/dump-exampleQ.sql.gz"
PASSWORD = "pw-NEVER-shown"
LIVE = "Garden_Live_7Qx"
LIVE_TABLES, DUMP_TABLES = 99, 50
OTHER = "Other_Db9"
GO = "I_HAVE_THE_OWNERS_GO_TO_PUT_PRODUCTION_DATA_IN_STAGING"


def dsn(database=LIVE, query="?sslmode=require", scheme="postgresql"):
    return "%s://keeper:%s@192.0.2.25:5432/%s%s" % (scheme, PASSWORD, database, query)


FAKE_GCLOUD = r'''#!@PYTHON@ -IS
import json, os, subprocess, sys
root = os.environ["FAKE_ROOT"]
a = sys.argv[1:]
path = os.path.join(root, "state.json")
state = json.load(open(path))
def save():
    json.dump(state, open(path, "w"))
def opt(name):
    for i, v in enumerate(a):
        if v == name:
            return a[i + 1]
        if v.startswith(name + "="):
            return v[len(name) + 1:]
with open(os.path.join(root, "calls.jsonl"), "a") as f:
    f.write(json.dumps(a) + "\n")
with open(os.path.join(root, "env.log"), "a") as f:
    f.write("\n".join(os.environ.values()) + "\n")
head = " ".join(a[:3])
if any(head == h for h in state["fail"]):
    sys.exit(1)
if head == "secrets versions access":
    if a[3] != "latest" and not a[3].isdigit():
        sys.exit(1)
    index = len(state["versions"]) if a[3] == "latest" else int(a[3])
    sys.stdout.write(state["versions"][index - 1])
elif head == "secrets versions describe":
    print(len(state["versions"]))
elif head == "secrets versions add":
    state["versions"].append(sys.stdin.read()); save()
elif head == "sql instances describe":
    print("sa@example.iam.gserviceaccount.com")
elif head == "sql databases list":
    print("\n".join(state["databases"]))
elif head == "sql databases create":
    state["databases"][a[3]] = 0; save()
elif head == "sql databases delete":
    del state["databases"][a[3]]; save()
elif head == "sql import sql":
    state["databases"][opt("--database")] += state["imported"]; save()
elif head == "run jobs create":
    args = opt("--args")
    assert args.startswith("^|^")
    state["jobs"][a[3]] = {"args": args[3:].split("|"), "env": opt("--set-env-vars"), "secrets": opt("--set-secrets")}
    save()
elif head == "run jobs execute":
    job = state["jobs"][a[3]]
    env = dict(os.environ, PYTHONPATH=os.path.join(root, "fakelib"))
    env.update(kv.split("=", 1) for kv in job["env"].split(","))
    for kv in job["secrets"].split(","):
        name, ref = kv.split("=", 1)
        assert ref == "DATABASE_URL:latest"
        env[name] = state["versions"][-1]
    done = subprocess.run([sys.executable] + job["args"], env=env, capture_output=True, text=True)
    with open(os.path.join(root, a[3] + ".log"), "w") as f:
        f.write(done.stdout + done.stderr)
    sys.exit(1 if done.returncode else 0)
elif head == "run services list":
    print("svc-a")
elif head == "run services describe":
    print("2")
elif a[:2] == ["logging", "read"]:
    if state["log_delay"] > 0:
        state["log_delay"] -= 1; save()
    elif state["log_line"]:
        print(state["log_line"])
    else:
        name = a[2].split('"')[1]
        log = os.path.join(root, name + ".log")
        sys.stdout.write(open(log).read() if os.path.exists(log) else "")
elif a[:2] == ["storage", "cat"]:
    print(state["expected"])
'''

FAKE_ASYNCPG = r'''
import json, os, re
from urllib.parse import unquote
root = os.environ["FAKE_ROOT"]
class PostgresError(Exception): pass
class InvalidCatalogNameError(PostgresError): pass
class Conn:
    def __init__(self, db, count): self.db, self.count = db, count
    async def fetchval(self, sql):
        if os.environ.get("FAKE_QUERY_FAILS", "-") in sql: raise RuntimeError("near postgresql://keeper:@PW@ in " + sql)
        if sql == "select current_database()": return self.db
        assert "information_schema.tables" in sql
        return self.count
    async def fetch(self, sql, target):
        with open(os.path.join(root, "terminated"), "a") as f: f.write("%s from %s\n" % (target, self.db))
        if os.environ.get("FAKE_TERMINATE_FAILS"): raise PostgresError("must be a superuser")
        return [1]
    async def close(self): pass
async def connect(dsn, ssl):
    assert ssl == "require"
    m = re.fullmatch(r"postgresql://keeper:[^/@]+@192\.0\.2\.25:5432/([^/?]+)", dsn)
    assert m, "asyncpg got a DSN it cannot read"
    db = os.environ.get("FAKE_CONNECTED_DB") or unquote(m[1])
    with open(os.path.join(root, "connected"), "a") as f: f.write(db + "\n")
    dbs = dict(json.load(open(os.path.join(root, "state.json")))["databases"], postgres=0)
    if db not in dbs: raise InvalidCatalogNameError("cannot open " + dsn)
    return Conn(db, dbs[db])
'''


def _executable(path, text):
    path.write_text(text)
    path.chmod(0o755)


class Harness:
    def __init__(self, tmp_path):
        self.root = tmp_path
        (tmp_path / "fakelib").mkdir()
        (tmp_path / "fakelib" / "asyncpg.py").write_text(FAKE_ASYNCPG.replace("@PW@", PASSWORD))
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        _executable(self.bin / "gcloud", FAKE_GCLOUD.replace("@PYTHON@", sys.executable))
        _executable(self.bin / "sleep", "#!/bin/sh\n")
        (self.bin / "python3").symlink_to(sys.executable)
        self.state = {"versions": [dsn()], "databases": {LIVE: LIVE_TABLES}, "imported": DUMP_TABLES,
                      "expected": DUMP_TABLES, "jobs": {}, "fail": [], "log_delay": 0, "log_line": ""}

    def env(self, **extra):
        (self.root / "state.json").write_text(json.dumps(self.state))
        env = {"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.root), "FAKE_ROOT": str(self.root),
               "TMPDIR": str(self.root)}
        env.update(extra)
        return env

    def run(self, *argv, bash="/bin/bash", env_name="staging", script=SCRIPT, uri=URI, **extra):
        done = subprocess.run([bash, str(script), env_name, uri, *argv], env=self.env(**extra),
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        self.reload()
        return done

    def shell(self, command, shell="/bin/bash"):
        done = subprocess.run([shell, "-c", command], env=self.env(), capture_output=True, text=True, timeout=60)
        self.reload()
        return done

    def reload(self):
        self.state = json.loads((self.root / "state.json").read_text())

    def calls(self):
        log = self.root / "calls.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def mutations(self):
        verbs = {"create", "delete", "add-iam-policy-binding", "update", "execute", "import", "add"}
        return [c for c in self.calls() if verbs & set(c)]

    def fresh(self):
        names = [d for d in self.state["databases"] if d.startswith("pivota_")]
        assert len(names) == 1, names
        return names[0]

    def read(self, name):
        path = self.root / name
        return path.read_text() if path.exists() else ""


@pytest.fixture
def h(tmp_path):
    return Harness(tmp_path)


def printed(done, marker):
    """The command line the script printed under the step that starts with `marker`."""
    lines = done.stdout.splitlines()
    return lines[next(i for i, l in enumerate(lines) if l.strip().startswith(marker)) + 1].strip()


DSNS = {
    "another database name, mixed case": dsn(),
    "no query string": dsn(query=""),
    "asyncpg scheme and ssl suffix": dsn(scheme="postgresql+asyncpg", query="?ssl=require"),
    "short scheme, two options": dsn(scheme="postgres", query="?sslmode=require&application_name=x"),
    "the bootstrap name": dsn("pivota"),
    "the bootstrap name is only a prefix": dsn("pivota_Old_1"),
    "percent-encoded name": dsn("Garden%5FLive"),
    "secret value with a trailing newline": dsn() + "\n",
}


@pytest.mark.parametrize("value", DSNS.values(), ids=DSNS.keys())
def test_new_db_counts_and_names_the_fresh_database(h, value):
    h.state["versions"] = [value]
    done = h.run("--new-db")
    assert done.returncode == 0, done.stderr
    fresh = h.fresh()
    assert h.read("connected").split() == [fresh]
    assert "tables in %s: expected=50 imported=50" % fresh in done.stdout
    assert "import verified" in done.stdout
    assert h.state["databases"][LIVE] == LIVE_TABLES


def test_a_fresh_name_with_capital_letters_is_kept_as_is(h):
    assert h.run("--new-db").returncode == 0
    # The name ends with the last alphanumerics of the dump's URI, whose case is kept.
    assert h.fresh().endswith("_Qsqlgz") and h.read("connected").split() == [h.fresh()]


def test_a_truncated_import_is_not_hidden_by_the_live_databases_count(h):
    """The defect: the live database has MORE tables than the dump, so counting it always passed."""
    h.state["imported"] = 3
    done = h.run("--new-db")
    assert done.returncode == 1
    assert "imported FEWER tables" in done.stderr and "expected=50 imported=3" in done.stdout
    assert "import verified" not in done.stdout and "Switch" not in done.stdout


REFUSED_DSNS = {
    "empty secret": "",
    "no database": "postgresql://keeper:%s@192.0.2.25:5432" % PASSWORD,
    "empty database": dsn(""),
    "another engine": dsn(scheme="mysql"),
    "unescaped slash in the password": "postgresql://keeper:%s/x@192.0.2.25:5432/%s" % (PASSWORD, LIVE),
    "a slash in the password, no database": "postgresql://keeper:%s/x@192.0.2.25" % PASSWORD,
    "a slash and a question mark in the password": "postgresql://keeper:1/%s?@192.0.2.25/%s" % (PASSWORD, LIVE),
    "digits, slash, question mark": "postgresql://keeper:12/%s?@192.0.2.25/%s" % (PASSWORD, LIVE),
    "fragment": dsn() + "#x",
    "two lines": dsn() + "\n" + dsn("Other_Db"),
    "space in the name": dsn("Garden Live"),
    "nested path": dsn(LIVE + "/x"),
    "the query names another database": dsn(query="?sslmode=require&dbname=" + LIVE),
    "the query names another database, encoded": dsn(query="?db%6Eame=" + LIVE),
    "the query names another host": dsn(query="?host=/cloudsql/x"),
    "key-value form": "host=192.0.2.25 dbname=%s password=%s" % (LIVE, PASSWORD),
    "host that is not one": "postgresql://keeper:%s/%s" % (PASSWORD, LIVE),
    "user without host": "postgresql://keeper:%s@/%s" % (PASSWORD, LIVE),
}


@pytest.mark.parametrize("value", REFUSED_DSNS.values(), ids=REFUSED_DSNS.keys())
@pytest.mark.parametrize("flag", ["--new-db", "--wipe", ""])
def test_a_dsn_that_cannot_be_retargeted_is_refused_before_any_change(h, flag, value):
    h.state["versions"] = [value]
    done = h.run(*([flag] if flag else []), **({} if flag == "--new-db" else {"DB": LIVE}))
    assert done.returncode == 1, done.stdout + done.stderr
    assert "REFUSED: " in done.stderr and "nothing was changed" in done.stderr
    assert h.mutations() == []
    out = done.stdout + done.stderr
    assert PASSWORD not in out and "Traceback" not in out


def test_an_unreadable_secret_is_refused_before_any_change(h):
    h.state["fail"] = ["secrets versions access"]
    done = h.run("--new-db")
    assert done.returncode == 1 and "nothing was changed" in done.stderr
    assert h.mutations() == []


@pytest.mark.parametrize("kind, line", [
    ("the job refuses", ""),
    ("a log line naming another database", "VERIFIED database=%s tables=99" % LIVE),
])
def test_a_verify_job_connected_to_the_wrong_database_is_refused(h, kind, line):
    if line:
        h.state["log_line"] = line
        done = h.run("--new-db")
        assert "counted were in %s, not in " % LIVE in done.stderr
    else:
        done = h.run("--new-db", FAKE_CONNECTED_DB=LIVE)
        assert h.read("connected").split() == [LIVE]
        assert "NOT verified. REFUSED: the session is connected to a different database" in done.stderr
        assert LIVE not in done.stdout + done.stderr
    assert done.returncode == 1
    assert "import verified" not in done.stdout and "Switch" not in done.stdout


def test_a_failed_verify_job_never_passes_on_a_line_in_its_log(h):
    h.state["log_line"] = "VERIFIED database=anything tables=99"
    done = h.run("--new-db", FAKE_CONNECTED_DB=LIVE)
    assert done.returncode == 1 and "job FAILED" in done.stderr
    assert "import verified" not in done.stdout


def test_a_connection_error_is_reported_without_its_text(h):
    done = h.run("--new-db", FAKE_CONNECTED_DB="No_Such_Db")
    assert done.returncode == 1
    assert "REFUSED: could not connect to the database (InvalidCatalogNameError)" in done.stderr
    assert PASSWORD not in "".join(p.read_text() for p in h.root.glob("verify-import-*.log"))


@pytest.mark.parametrize("head, why", [("run jobs create", "could not create the job"), ("run jobs execute", "job FAILED")])
def test_a_verify_job_that_cannot_run_is_a_failure_with_a_message(h, head, why):
    h.state["fail"] = [head]
    done = h.run("--new-db")
    assert done.returncode == 1 and why in done.stderr and "VERIFY BY HAND" in done.stderr


def test_logs_that_arrive_late_are_waited_for(h):
    h.state["log_delay"] = 2  # an empty poll must not end the script
    done = h.run("--new-db")
    assert done.returncode == 0, done.stderr
    assert "import verified" in done.stdout


def test_logs_that_never_arrive_fail_closed_and_the_job_is_deleted(h):
    h.state["log_delay"] = 100
    done = h.run("--new-db", RESULT="VERIFIED database=x tables=99", ACTUAL="99")
    assert done.returncode == 1 and "could not read the imported table count" in done.stderr
    assert "VERIFY BY HAND" in done.stderr
    assert any(c[:3] == ["run", "jobs", "delete"] for c in h.calls())


@pytest.mark.parametrize("flag", ["--wipe", ""])
@pytest.mark.parametrize("env_name", ["staging", "prod"])
def test_wipe_and_plain_import_need_an_explicit_database(h, flag, env_name):
    done = h.run(*([flag] if flag else []), env_name=env_name)
    assert done.returncode == 2 and "name the database to import into" in done.stderr
    assert h.calls() == []


@pytest.mark.parametrize("name", ["a,b=c", "a b", "1abc", "a/b", "a?b", "a|b", "a'b", "a\nb", "postgres", "template1", "cloudsqladmin"])
def test_an_unusable_or_system_database_name_is_refused(h, name):
    done = h.run("--wipe", DB=name)
    assert done.returncode == 2 and "REFUSED" in done.stderr
    assert h.calls() == []


@pytest.mark.parametrize("argv", [["--wpie"], ["--newdb"], ["--wipe", LIVE], ["--new-db", "x"]])
def test_an_unknown_option_never_becomes_a_plain_import(h, argv):
    done = h.run(*argv, DB=LIVE)
    assert done.returncode == 2 and "usage" in done.stderr
    assert h.calls() == []


@pytest.mark.parametrize("value", [dsn(), dsn(query=""), dsn(scheme="postgresql+asyncpg", query="?ssl=require")])
@pytest.mark.parametrize("target", [LIVE, "Other_Db9"])
def test_wipe_ends_sessions_from_the_postgres_database_only(h, value, target):
    h.state["versions"] = [value]
    h.state["databases"]["Other_Db9"] = 5
    done = h.run("--wipe", DB=target)
    assert done.returncode == 0, done.stderr
    assert h.read("terminated").split("\n")[:-1] == ["%s from postgres" % target]
    assert h.read("connected").split() == ["postgres", target]
    assert [c[3] for c in h.calls() if c[:3] == ["sql", "databases", "delete"]] == [target]
    assert h.state["databases"] == {LIVE: LIVE_TABLES, "Other_Db9": 5, target: DUMP_TABLES}
    assert "tables in %s: expected=50 imported=50" % target in done.stdout


def test_wipe_does_not_drop_when_the_admin_session_is_on_another_database(h):
    done = h.run("--wipe", DB=LIVE, FAKE_CONNECTED_DB=LIVE)
    assert done.returncode == 1 and "was NOT dropped" in done.stderr
    assert h.read("terminated") == ""
    assert not any(c[:2] == ["sql", "databases"] for c in h.calls())
    # and the drained services were put back
    assert [c[-2] for c in h.calls() if c[:3] == ["run", "services", "update"]] == ["0", "2"]


@pytest.mark.parametrize("head", ["run jobs create", "run jobs execute"])
def test_wipe_does_not_drop_when_the_admin_job_cannot_run(h, head):
    h.state["fail"] = [head]
    done = h.run("--wipe", DB=LIVE)
    assert done.returncode == 1 and "was NOT dropped" in done.stderr
    assert not any(c[:2] == ["sql", "databases"] for c in h.calls())


def test_a_session_this_role_may_not_end_does_not_block_the_wipe(h):
    done = h.run("--wipe", DB=LIVE, FAKE_TERMINATE_FAILS="1")
    assert done.returncode == 0, done.stderr
    assert h.read("terminated")


def test_wipe_on_prod_still_needs_a_terminal(h):
    done = h.run("--wipe", DB=OTHER, env_name="prod")
    assert done.returncode == 1 and "requires an interactive terminal" in done.stderr
    assert not any(c[:2] == ["sql", "databases"] for c in h.calls())


def wipe_on_prod_at_a_terminal(h, answer, db=OTHER):
    master, slave = pty.openpty()
    try:
        os.write(master, (answer + "\n").encode())
        return subprocess.run(["/bin/bash", str(SCRIPT), "prod", URI, "--wipe"], env=h.env(DB=db), stdin=slave,
                              capture_output=True, text=True, timeout=120)
    finally:
        os.close(slave)
        os.close(master)
        h.reload()


@pytest.mark.parametrize("answer, code", [(OTHER, 0), ("pivota-prod", 1), (OTHER.lower(), 1), (LIVE, 1), ("", 1), ("yes", 1)])
def test_wipe_on_prod_asks_for_the_database_name(h, answer, code):
    h.state["databases"][OTHER] = 5
    done = wipe_on_prod_at_a_terminal(h, answer)
    assert done.returncode == code, done.stderr
    assert "Type the database name" in done.stderr
    if code:
        assert "did not match" in done.stderr
        assert h.state["databases"] == {LIVE: LIVE_TABLES, OTHER: 5}
        assert not any(c[:2] == ["run", "services"] for c in h.calls())
    else:
        assert h.state["databases"] == {LIVE: LIVE_TABLES, OTHER: DUMP_TABLES}


@pytest.mark.parametrize("value", [dsn(), dsn(query=""), dsn("Garden%5FLive%5F7Qx"),
                                   dsn(scheme="postgresql+asyncpg", query="?ssl=require")])
def test_wipe_on_prod_refuses_the_database_the_dsn_names_whatever_is_typed(h, value):
    h.state["versions"] = [value]
    done = wipe_on_prod_at_a_terminal(h, LIVE, db=LIVE)
    assert done.returncode == 1
    assert "already names the target database" in done.stderr and "nothing was changed" in done.stderr
    assert "Type the database name" not in done.stderr
    assert h.mutations() == [] and h.state["databases"] == {LIVE: LIVE_TABLES}


@pytest.mark.parametrize("mode", ["", "--wipe", "--new-db"])
@pytest.mark.parametrize("encoded", [False, True])
def test_on_prod_no_mode_touches_the_database_the_dsn_names(h, mode, encoded):
    live = LIVE
    if mode == "--new-db":  # its name is made from the clock and the address
        _executable(h.bin / "date", "#!/bin/sh\necho 01010000\n")
        live = "pivota_01010000_Qsqlgz"
    h.state["versions"] = [dsn(live.replace("_", "%5F") if encoded else live)]
    h.state["databases"] = {live: 0}  # empty: a first seed is no exception
    done = h.run(*([mode] if mode else []), env_name="prod", DB=live)
    assert done.returncode == 1, done.stdout
    assert "already names the target database" in done.stderr and "nothing was changed" in done.stderr
    assert h.mutations() == [] and h.state["databases"] == {live: 0}


def test_a_plain_import_on_prod_into_another_database_runs(h):
    h.state["databases"][OTHER] = 0
    done = h.run(env_name="prod", DB=OTHER)
    assert done.returncode == 0, done.stderr
    assert h.state["databases"] == {LIVE: LIVE_TABLES, OTHER: DUMP_TABLES}


def test_a_first_seed_of_an_empty_prod_instance_goes_through_new_db(h):
    h.state["databases"] = {LIVE: 0}
    done = h.run("--new-db", env_name="prod")
    assert done.returncode == 0, done.stderr
    assert h.state["databases"] == {LIVE: 0, h.fresh(): DUMP_TABLES}


def test_a_plain_import_on_staging_into_the_dsns_database_is_unchanged(h):
    h.state["databases"][LIVE] = 0
    done = h.run(DB=LIVE)
    assert done.returncode == 0, done.stderr


PROD_DATA = [
    "gs://pivota-prod-migration/prod-x.sql.gz", "gs://pivota-prod-migration/other-x.sql.gz",
    "gs://pivota-prod-archives/a/b.sql.gz", "gs://some-bucket/dump.sql.gz",
    "gs://pivota-staging-example/prod-x.sql.gz", "gs://pivota-staging-example/a/PROD-x.sql.gz",
    "gs://pivota-staging/x.sql.gz", "gs://xpivota-staging-example/x.sql.gz",
]


@pytest.mark.parametrize("flag", ["--new-db", "--wipe", ""])
@pytest.mark.parametrize("uri", PROD_DATA)
def test_production_data_into_staging_is_refused_without_the_owners_go(h, uri, flag):
    done = h.run(*([flag] if flag else []), uri=uri, DB=LIVE)
    assert done.returncode == 2 and "counts as PRODUCTION data" in done.stderr
    assert "owner's go first" in done.stderr and GO + "=yes" in done.stderr
    assert h.calls() == []


@pytest.mark.parametrize("value", ["", "1", "true", "YES", "no", "yes "])
def test_only_the_exact_flag_counts_as_the_owners_go(h, value):
    done = h.run("--new-db", uri=PROD_DATA[0], **{GO: value})
    assert done.returncode == 2 and h.calls() == []


@pytest.mark.parametrize("uri", PROD_DATA)
def test_with_the_owners_go_the_staging_import_runs(h, uri):
    done = h.run("--new-db", uri=uri, **{GO: "yes"})
    assert done.returncode == 0, done.stderr
    assert [c[4] for c in h.calls() if c[:3] == ["sql", "import", "sql"]] == [uri]


def test_the_staging_flag_is_not_asked_for_on_prod(h):
    done = h.run("--new-db", env_name="prod", uri=PROD_DATA[0])
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("uri", ["pivota-staging-x/a.sql.gz", "gs://pivota-staging-x", "gs:///a", "gs://pivota-staging-x/", "GS://pivota-staging-x/a"])
@pytest.mark.parametrize("env_name", ["staging", "prod"])
def test_an_address_that_is_not_a_bucket_object_is_refused(h, uri, env_name):
    done = h.run("--new-db", uri=uri, env_name=env_name, **{GO: "yes"})
    assert done.returncode == 2 and "not a gs://bucket/object address" in done.stderr
    assert h.calls() == []


@pytest.mark.parametrize("query, reason", [
    ("information_schema", "could not count the tables (RuntimeError)"),
    ("current_database", "failed (RuntimeError)"),
])
def test_a_query_that_fails_is_a_reason_without_its_text(h, query, reason):
    done = h.run("--new-db", FAKE_QUERY_FAILS=query)
    assert done.returncode == 1 and "REFUSED: " + reason in done.stderr
    log = "".join(p.read_text() for p in h.root.glob("verify-import-*.log"))
    assert reason in log and "Traceback" not in log and PASSWORD not in log


def test_an_admin_session_that_fails_to_start_leaves_no_traceback(h):
    done = h.run("--wipe", DB=LIVE, FAKE_QUERY_FAILS="current_database")
    assert done.returncode == 1 and "was NOT dropped" in done.stderr
    log = "".join(p.read_text() for p in h.root.glob("killconns-*.log"))
    assert "REFUSED: failed (RuntimeError)" in log and "Traceback" not in log and PASSWORD not in log


SHELLS = [s for s in ("/bin/bash", "/opt/homebrew/bin/bash", "/bin/zsh") if os.path.exists(s)]


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("value", [
    dsn(), dsn(query=""), dsn("pivota"), dsn("pivota_Old_1"),
    dsn(scheme="postgresql+asyncpg", query="?ssl=require&x=%2Fa"),
    dsn().replace(PASSWORD, PASSWORD + "%%s%2F$HOME`id`\\n!*"),
])
def test_the_printed_commands_switch_and_roll_back(h, value, shell):
    h.state["versions"] = [value]
    done = h.run("--new-db")
    assert done.returncode == 0, done.stderr
    record, switch, rollback = (printed(done, m) for m in ("Record", "Switch", "Rollback"))
    old_db = re.search(r":5432/([^?]+)", value)[1]
    result = h.shell(record + "\n" + switch, shell)
    assert result.returncode == 0, result.stderr
    assert "previous version: 1" in result.stdout
    assert h.state["versions"] == [value, value.replace("/" + old_db, "/" + h.fresh())]
    result = h.shell("PREV=1\n" + rollback, shell)
    assert result.returncode == 0, result.stderr
    assert h.state["versions"][2:] == [value]
    assert PASSWORD not in json.dumps(h.calls()) + h.read("env.log")


@pytest.mark.parametrize("shell", SHELLS)
def test_the_printed_switch_stores_nothing_when_it_cannot_change_the_database(h, shell):
    done = h.run("--new-db")
    switch = printed(done, "Switch")
    for value in ("", "postgresql://keeper:%s@192.0.2.25:5432" % PASSWORD, dsn(h.fresh()), dsn(h.fresh(), query="")):
        h.state["versions"] = [value]
        h.shell(switch, shell)
        assert h.state["versions"] == [value]
    h.state.update(versions=[dsn()], fail=["secrets versions access"])
    h.shell(switch, shell)
    assert h.state["versions"] == [dsn()]


@pytest.mark.parametrize("shell", SHELLS)
def test_the_printed_rollback_without_a_recorded_version_stores_nothing(h, shell):
    done = h.run("--new-db")
    h.shell(printed(done, "Rollback"), shell)
    assert h.state["versions"] == [dsn()]


@pytest.mark.parametrize("shell", SHELLS)
def test_the_printed_switch_survives_a_checkout_path_with_spaces(h, shell):
    gcp = h.root / "a dir" / "gcp"
    gcp.mkdir(parents=True)
    for source in (SCRIPT, TOOL):
        shutil.copy(source, gcp)
    done = h.run("--new-db", script=gcp / SCRIPT.name)
    assert done.returncode == 0, done.stderr
    h.shell(printed(done, "Switch"), shell)
    assert len(h.state["versions"]) == 2 and h.fresh() in h.state["versions"][1]


@pytest.mark.parametrize("current", ["pivota_01010000_Qsqlgz", "pivota%5F01010000%5FQsqlgz"])
def test_a_new_db_that_is_already_the_dsns_database_is_refused(h, current):
    _executable(h.bin / "date", "#!/bin/sh\necho 01010000\n")
    h.state["versions"] = [dsn(current)]
    done = h.run("--new-db")
    assert done.returncode == 1 and "already names the target database" in done.stderr
    assert h.mutations() == []


def test_the_gateways_separate_secret_is_named_at_the_switch_and_the_rollback(h):
    switch, rollback = h.run("--new-db").stdout.split("  Rollback:")
    assert "NOTE" in switch and "DATABASE_URL_NOVERIFY" in switch
    assert "NOTE" in rollback and "DATABASE_URL_NOVERIFY" in rollback


@pytest.mark.parametrize("argv, extra", [(["--new-db"], {}), (["--wipe"], {"DB": LIVE}), ([], {"DB": LIVE})])
def test_the_dsn_is_on_no_argv_no_env_and_in_no_output(h, argv, extra):
    if not argv:
        h.state["databases"][LIVE] = 0
    done = h.run(*argv, **extra)
    assert done.returncode == 0, done.stderr
    seen = {"argv": json.dumps(h.calls()), "env": h.read("env.log"), "jobs": json.dumps(h.state["jobs"]),
            "out": done.stdout + done.stderr, "job logs": "".join(p.read_text() for p in h.root.glob("*-*.log"))}
    for where, text in seen.items():
        assert PASSWORD not in text and "keeper" not in text and "192.0.2.25" not in text, where
    assert h.state["jobs"] and all(j["secrets"] == "SOURCE_DSN=DATABASE_URL:latest" for j in h.state["jobs"].values())


@pytest.mark.parametrize("bash", [s for s in SHELLS if s.endswith("bash")])
@pytest.mark.parametrize("argv, extra", [(["--new-db"], {}), (["--wipe"], {"DB": LIVE})])
def test_it_runs_under_bash_3_2_and_5(h, bash, argv, extra):
    done = h.run(*argv, bash=bash, **extra)
    assert done.returncode == 0, done.stderr


def test_the_program_survives_gclouds_args_syntax(h):
    text = TOOL.read_text()
    assert "|" not in text and "$(" not in text
    assert h.run("--new-db").returncode == 0
    (job,) = h.state["jobs"].values()
    assert job["args"] == ["-c", text.rstrip("\n"), "verify"]


@pytest.mark.parametrize("bad", ["# a | b\n", "# $(X)\n"])
def test_a_program_gcloud_would_shred_is_refused_before_any_call(h, bad):
    gcp = h.root / "gcp"
    gcp.mkdir()
    shutil.copy(SCRIPT, gcp)
    (gcp / TOOL.name).write_text(TOOL.read_text() + bad)
    done = h.run("--new-db", script=gcp / SCRIPT.name)
    assert done.returncode == 1 and "cannot be passed to a job" in done.stderr
    assert h.calls() == []


@pytest.mark.parametrize("argv", [[], ["check"], ["rewrite"], ["rewrite", "A", "--allow-same"], ["check", "A", "x"], ["drop"]])
def test_the_tool_refuses_an_unknown_command(argv):
    done = subprocess.run([sys.executable, str(TOOL), *argv], input=dsn(), capture_output=True, text=True, timeout=30)
    assert done.returncode == 3 and "unknown command" in done.stderr and done.stdout == ""


@pytest.mark.parametrize("name", ["", "a b", "a/b", "a?b", "é", "a" * 64, "a%20b"])
def test_the_tool_refuses_an_unusable_target_name(name):
    done = subprocess.run([sys.executable, str(TOOL), "rewrite", name], input=dsn(), capture_output=True, text=True, timeout=30)
    assert done.returncode == 3 and "not a usable database name" in done.stderr and done.stdout == ""


@pytest.mark.parametrize("group", ["database", "query"])
def test_a_replacement_that_did_not_happen_is_refused(monkeypatch, group):
    """The result is parsed again: a wrong cut point is refused, whatever put it there."""
    spec = importlib.util.spec_from_file_location("dsn_database", TOOL)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    real = tool.parse

    class WrongCut:
        def __init__(self, match):
            self.match = match

        def __getitem__(self, key):
            return self.match[key]

        def start(self, _):  # "database": the old name is kept in front of the new one
            return self.match.end("database") if group == "database" else self.match.start("database")

        def end(self, _):  # "query": the options are cut off
            return self.match.end(group)

    seen = []

    def parse(value):
        seen.append(value)
        return WrongCut(real(value)) if len(seen) == 1 else real(value)

    monkeypatch.setattr(tool, "parse", parse)
    with pytest.raises(tool.Refused, match="was not replaced"):
        tool.retarget(dsn(), "New_Db")
    assert len(seen) == 2

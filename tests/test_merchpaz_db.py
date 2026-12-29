"""Exercise the job with a scripted transaction. Never resolve a real connection string."""

import json
from unittest.mock import MagicMock, Mock

import pytest

from scripts.ops import merchpaz_db as job

SHA = "8" * 40
ABSENT = [(True, True, "absent", True, 12, 0)]
PRESENT = [(True, True, "expected", True, 12, 0)]
LOCKED = [(True,)]


def _marker(action="migrate-345", base="b" * 40, trial="original-20261226"):
    return json.dumps(dict(action=action, base=base, trial=trial), sort_keys=True, separators=(",", ":")).encode() + b"\n"


@pytest.fixture
def marker(tmp_path):
    path = tmp_path / "scripts/ops/merchpaz-request.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(_marker())
    return path


@pytest.fixture
def db(monkeypatch, tmp_path, marker):
    connect = Mock()
    monkeypatch.setattr(job.psycopg2, "connect", connect)
    monkeypatch.setattr(job, "ROOT", tmp_path)
    (tmp_path / ".image_commit_sha").write_text(SHA)
    for key, value in {
        "PIVOTA_ENV": "production",
        "CLOUD_RUN_JOB": "merchpaz-345-123-789",
        "CLOUD_RUN_EXECUTION": "merchpaz-345-123-789-test1",
        "CLOUD_RUN_TASK_INDEX": "0",
        "CLOUD_RUN_TASK_COUNT": "1",
        "CLOUD_RUN_TASK_ATTEMPT": "0",
        "DATABASE_URL": "postgresql://test.invalid/synthetic",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("K_SERVICE", raising=False)
    conn = connect.return_value = MagicMock(autocommit=False)
    cur = conn.cursor.return_value.__enter__.return_value
    return conn, cur


def commands(cur):
    return [call.args[0] for call in cur.execute.call_args_list]


def test_migration_executes_only_after_validation_and_locks(db, capsys):
    conn, cur = db
    cur.fetchall.side_effect = [LOCKED, ABSENT, ABSENT, PRESENT]
    assert job.main(["migrate", SHA]) == 0
    conn.set_session.assert_called_once_with(readonly=False, isolation_level="READ COMMITTED")
    conn.__exit__.assert_called_once_with(None, None, None)
    conn.close.assert_called_once()
    statements = commands(cur)
    checks = job.INSPECTION.read_text()
    assert statements[-6:] == [
        checks,
        "LOCK TABLE public.a2a_rail_purchases, public.reap_agentic_purchases IN SHARE MODE NOWAIT",
        "LOCK TABLE public.a2a_shopify_link_evidence IN ACCESS EXCLUSIVE MODE NOWAIT",
        checks, job.MIGRATION.read_text(), checks,
    ]
    assert "SET LOCAL statement_timeout = '5s'" in statements
    assert "SET LOCAL lock_timeout = '3s'" in statements
    assert capsys.readouterr().out == "MERCHPAZ_345_MIGRATE_DONE\n"


@pytest.mark.parametrize("action", ["verify-345", "preview"])
def test_verify_only_does_one_read(db, capsys, marker, action):
    marker.write_bytes(_marker(action))
    conn, cur = db
    cur.fetchall.side_effect = [PRESENT]
    assert job.main(["verify", SHA]) == 0
    conn.set_session.assert_called_once_with(readonly=True, isolation_level="READ COMMITTED")
    assert [s for s in commands(cur) if not s.startswith("SET LOCAL ")] == [job.INSPECTION.read_text()]
    assert capsys.readouterr().out == "MERCHPAZ_345_VERIFY_DONE\n"


@pytest.mark.parametrize("raw", [
    _marker("preview"), _marker("verify-345"), _marker("migrate"), _marker(base="C" * 40), _marker(base=SHA),
    _marker(base="0" * 40), _marker(base="b" * 39), _marker(trial="other"), _marker()[:-1], _marker() + b"\n",
    _marker().replace(b'{"action"', b'{"action":"preview","action"'), _marker().replace(b':', b': '),
    _marker().replace(b'}', b',"extra":true}'), b"", b"{" * 512,
])
def test_only_canonical_migration_marker_allows_a_write(db, marker, raw):
    marker.write_bytes(raw)
    assert job.main(["migrate", SHA]) == 1
    job.psycopg2.connect.assert_not_called()


def test_missing_or_symlinked_request_cannot_run_either_job(db, marker, tmp_path):
    marker.unlink()
    assert job.main(["migrate", SHA]) == 1
    assert job.main(["verify", SHA]) == 1
    other = tmp_path / "other"
    other.write_bytes(_marker())
    marker.symlink_to(other)
    assert job.main(["migrate", SHA]) == 1
    job.psycopg2.connect.assert_not_called()


@pytest.mark.parametrize("bad", [
    [], ["apply", SHA], ["verify", SHA], ["verify"], ["migrate", SHA, "extra"], ["migrate", "8" * 39],
    ["verify", "7" * 40], ["verify", "A" * 40], ["verify", SHA + "\n"],
])
def test_arguments_and_stamp_rejected_before_connection(db, bad):
    assert job.main(bad) == 1
    job.psycopg2.connect.assert_not_called()


@pytest.mark.parametrize(("key", "value"), [
    ("PIVOTA_ENV", "staging"), ("K_SERVICE", "web"), ("CLOUD_RUN_JOB", "other-123-789"),
    ("CLOUD_RUN_EXECUTION", "merchpaz-345-123-456-test1"), ("CLOUD_RUN_TASK_INDEX", "1"),
    ("CLOUD_RUN_TASK_COUNT", "2"), ("CLOUD_RUN_TASK_ATTEMPT", "1"), ("DATABASE_URL", "sqlite://"),
])
def test_wrong_execution_context_never_connects(db, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    assert job.main(["migrate", SHA]) == 1
    job.psycopg2.connect.assert_not_called()


@pytest.mark.parametrize("field", ["MIGRATION", "INSPECTION"])
def test_changed_sql_never_executes(db, tmp_path, monkeypatch, field):
    _, cur = db
    other = tmp_path / "different.sql"
    other.write_bytes(getattr(job, field).read_bytes() + b"\n")
    monkeypatch.setattr(job, field, other)
    assert job.main(["migrate", SHA]) == 1
    cur.execute.assert_not_called()


@pytest.mark.parametrize("rows", [
    [[(False,)]], [LOCKED, []], [LOCKED, PRESENT], [LOCKED, ABSENT * 2],
    [LOCKED, ABSENT, PRESENT], [LOCKED, ABSENT, [(True, True, "absent", True, 11, 0)]],
    [LOCKED, [(False, True, "absent", True, 12, 0)]],
    [LOCKED, [(True, False, "absent", True, 12, 0)]],
    [LOCKED, [(True, True, "unexpected", True, 12, 0)]],
    [LOCKED, [(True, True, "absent", False, 12, 0)]],
    [LOCKED, [(True, True, "absent", None, 12, 0)]],
    [LOCKED, [(True, True, "absent", True, 12, 1)]],
])
def test_unrecognized_or_unsafe_preconditions_never_execute_ddl(db, rows):
    conn, cur = db
    cur.fetchall.side_effect = rows
    assert job.main(["migrate", SHA]) == 1
    assert job.MIGRATION.read_text() not in commands(cur)
    assert conn.__exit__.call_args.args[0] is ValueError


@pytest.mark.parametrize("post", [
    ABSENT, [(True, True, "expected", True, 11, 0)], [(True, True, "expected", True, 12, 1)],
    [(True, True, "expected", False, 12, 0)], RuntimeError("test diagnostic includes buyer data"),
])
def test_refuse_and_rollback_failed_postcheck_without_leaking_diagnostics(db, post, capsys):
    conn, cur = db
    cur.fetchall.side_effect = [LOCKED, ABSENT, ABSENT, post]
    assert job.main(["migrate", SHA]) == 1
    assert job.MIGRATION.read_text() in commands(cur)
    assert conn.__exit__.call_args.args[0] is not None
    conn.close.assert_called_once()
    assert capsys.readouterr() == ("MERCHPAZ_345_HOLD\n", "")


def test_no_success_marker_when_commit_fails(db, capsys):
    conn, cur = db
    cur.fetchall.side_effect = [LOCKED, ABSENT, ABSENT, PRESENT]
    conn.__exit__.side_effect = RuntimeError("lost commit acknowledgement")
    assert job.main(["migrate", SHA]) == 1
    assert capsys.readouterr() == ("MERCHPAZ_345_HOLD\n", "")

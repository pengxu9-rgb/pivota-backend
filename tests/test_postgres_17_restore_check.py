"""The Postgres 17 Restore Check runs on production's major, cannot pass on a skip, and is not required.

Runs in the Backend Test Sweep (no database): the name does not match `test_*_postgres.py`, deliberately.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
WORKFLOW = WORKFLOWS / "postgres-17-restore-check.yml"

_spec = importlib.util.spec_from_file_location(
    "_postgres_17_restore_check_under_test", ROOT / "scripts" / "postgres_17_restore_check.py")
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)


def _doc(path=WORKFLOW) -> dict:
    return yaml.safe_load(path.read_text())


def _on(doc) -> dict:
    trigger = doc.get(True) if True in doc else doc.get("on")  # PyYAML reads `on:` as True
    return trigger if isinstance(trigger, dict) else {t: {} for t in trigger or []}


def _job() -> dict:
    (job,) = _doc()["jobs"].values()
    return job


def _step(name_part: str) -> dict:
    (step,) = [s for s in _job()["steps"] if name_part in (s.get("name") or "")]
    return step


# ── the major ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("source", ["infra/gcp/bootstrap_env.sh", "infra/gcp/sandbox/bootstrap_sandbox.sh"])
def test_the_service_and_the_client_are_the_major_cloud_sql_is_created_with(source):
    (major,) = set(re.findall(r"--database-version=POSTGRES_([0-9]+)", (ROOT / source).read_text()))
    assert _job()["services"]["postgres"]["image"] == f"postgres:{major}"
    assert _job()["env"]["PG_CLIENT_MAJOR"] == major


def test_the_versions_are_proven_before_the_modules_run_and_the_verdict_comes_after():
    names = [s.get("name") for s in _job()["steps"]]
    order = [names.index(_step(p)["name"]) for p in
             ("Install pg_dump", "Prove the server", "Run the modules", "Assert every module")]
    assert order == sorted(order)
    assert 'versions --major "${PG_CLIENT_MAJOR}"' in _step("Prove the server")["run"]


def test_nothing_in_the_job_tolerates_a_failure():
    assert "continue-on-error" not in WORKFLOW.read_text()
    assert "if" not in _job()
    assert [s["name"] for s in _job()["steps"] if "if" in s] == [
        "Assert every module ran and nothing was skipped", "Upload the results"]
    assert _step("Assert every module")["if"] == (
        "${{ !cancelled() && steps.run_modules.conclusion != 'skipped' }}")
    for step in ("Run the modules", "Assert every module", "Prove the server"):
        assert _step(step)["run"].startswith("set -euo pipefail")


GOOD = {"pg_dump": "pg_dump (PostgreSQL) 17.11 (Ubuntu 17.11-1.pgdg)",
        "pg_restore": "pg_restore (PostgreSQL) 17.11", "psql": "psql (PostgreSQL) 17.11"}


def test_matching_versions_pass():
    assert check.version_problems(17, "170011", GOOD) == []


@pytest.mark.parametrize("server, tools, needle", [
    ("150020", GOOD, "server"), ("180001", GOOD, "server"), ("", GOOD, "server"),
    ("170011", {**GOOD, "pg_dump": "pg_dump (PostgreSQL) 15.20"}, "pg_dump"),
    ("170011", {**GOOD, "pg_restore": "pg_restore (PostgreSQL) 18.0"}, "pg_restore"),
    ("170011", {**GOOD, "psql": "[Errno 2] No such file"}, "psql"),
    ("170011", {k: v for k, v in GOOD.items() if k != "psql"}, "psql"),
])
def test_one_wrong_version_is_the_one_problem(server, tools, needle):
    problems = check.version_problems(17, server, tools)
    assert len(problems) == 1 and needle in problems[0]


# ── not required ─────────────────────────────────────────────────────────────


def test_ci_entrypoint_does_not_expect_it_and_it_runs_on_every_branch():
    """CI Entrypoint expects the jobs of every workflow with a pull_request trigger, and it is the
    required check. Adding one here makes this job required: do it on purpose, and change this test."""
    on = _on(_doc())
    assert set(on) == {"push", "workflow_dispatch"}
    assert on["push"] == {"branches": ["**"]}


def test_deploy_prod_does_not_wait_for_it():
    deploy = (WORKFLOWS / "deploy-prod.yml").read_text()
    (required,) = re.findall(r"^\s*REQUIRED = \(([^)]*)\)", deploy, re.M)
    names = re.findall(r'"([^"]+)"', required)
    assert "Postgres Dialect Gate" in names  # the list was really read
    assert _doc()["name"] not in names


def test_no_other_workflow_or_job_has_its_names():
    """CI Entrypoint keys check runs by name alone, so a shared name would answer for the other job."""
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        if path != WORKFLOW:
            doc = _doc(path)
            assert doc["name"] != _doc()["name"], path.name
            for key, job in doc["jobs"].items():
                assert (job.get("name") or key) != _job()["name"], path.name


# ── the plan ─────────────────────────────────────────────────────────────────


def _repo(tmp_path, extra=()):
    for f in [f for f, _ in check.LISTED] + list(extra):
        (tmp_path / f).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / f).write_text("")
    return tmp_path


def test_every_listed_module_is_a_gate_file_of_this_checkout_listed_once_with_a_reason():
    files = [f for f, _ in check.LISTED]
    assert len(set(files)) == len(files)
    gate = {p.relative_to(ROOT).as_posix() for p in ROOT.glob(check.GATE_GLOB)}
    assert set(files) <= gate
    assert all(why for _, why in check.LISTED)
    assert set(files) <= set(check.plan(ROOT))


def test_the_list_reads_every_line_and_skips_only_comments_and_blanks():
    text = "# a | b\n\n  # c | d\ntests/test_a_postgres.py | why | more\n tests/test_b_postgres.py  |  x \n"
    assert check.read_list(text) == (("tests/test_a_postgres.py", "why | more"), ("tests/test_b_postgres.py", "x"))


@pytest.mark.parametrize("bad", ["tests/test_a_postgres.py", "tests/test_a_postgres.py |", "| why", "a | b\na | c", "", "# a | b",
                                 "a | b\ntests/test_c_postgres.py\nd | e", "a | b\nc |", "a | b\n| why"])
def test_a_list_that_could_drop_a_module_is_an_error(bad):
    with pytest.raises(ValueError):
        check.read_list(bad)


def test_a_listed_module_that_is_gone_is_an_error_by_name(tmp_path, capsys):
    repo = _repo(tmp_path)
    gone = check.LISTED[3][0]
    (repo / gone).unlink()
    assert check.main(["plan", "--root", str(repo)]) == 1
    assert gone in capsys.readouterr().err


@pytest.mark.parametrize("name", ["tests/test_seller_admission_m1_postgres.py",
                                  "tests/test_seller_live_admission_postgres.py"])
def test_an_admission_module_joins_by_its_name(tmp_path, name):
    assert name in check.plan(_repo(tmp_path, [name]))


@pytest.mark.parametrize("text, joins", [
    ('subprocess.run([tools + "/pg_dump"])', True), ("# a real pg_restore", True), ("pg_dumpall", False), ("", False)])
def test_a_gate_file_that_names_the_dump_tools_joins_by_its_text(tmp_path, text, joins):
    new = "tests/test_new_thing_postgres.py"
    repo = _repo(tmp_path, [new])
    (repo / new).write_text(text)
    assert (new in check.plan(repo)) is joins


def test_a_file_outside_the_gate_glob_never_joins(tmp_path):
    other = "tests/test_new_thing_postgres_integration.py"
    repo = _repo(tmp_path, [other])
    (repo / other).write_text("pg_dump")
    assert other not in check.plan(repo)


# ── the verdict ──────────────────────────────────────────────────────────────

FILES = ["tests/test_a_postgres.py", "tests/test_aa_postgres.py"]


def _junit(tmp_path, *cases):
    rows = "".join(f'<testcase classname="{c}" name="t">{body}</testcase>' for c, body in cases)
    path = tmp_path / "j.xml"
    path.write_text(f'<testsuites><testsuite name="pytest">{rows}</testsuite></testsuites>')
    return path


A, AA = ("tests.test_a_postgres", ""), ("tests.test_aa_postgres.TestX", "")


def test_a_whole_run_passes_and_counts_each_module(tmp_path):
    problems, ran = check.junit_problems(_junit(tmp_path, A, A, AA), FILES)
    assert problems == [] and ran == {"test_a_postgres": 2, "test_aa_postgres": 1}


@pytest.mark.parametrize("kind", ["skipped", "failure", "error"])
def test_one_case_that_did_not_pass_fails(tmp_path, kind):
    problems, _ = check.junit_problems(
        _junit(tmp_path, A, AA, ("tests.test_a_postgres", f"<{kind}/>")), FILES)
    assert len(problems) == 1 and problems[0].startswith(kind)


def test_a_module_whose_every_test_skipped_executed_nothing(tmp_path):
    problems, ran = check.junit_problems(
        _junit(tmp_path, A, ("tests.test_aa_postgres", "<skipped/>")), FILES)
    assert ran["test_aa_postgres"] == 0 and "executed no test: test_aa_postgres" in problems


@pytest.mark.parametrize("present, absent", [(A, "test_aa_postgres"), (AA, "test_a_postgres")])
def test_a_module_that_ran_nothing_fails_even_when_a_longer_name_ran(tmp_path, present, absent):
    problems, _ = check.junit_problems(_junit(tmp_path, present), FILES)
    assert problems == [f"executed no test: {absent}"]


@pytest.mark.parametrize("content", [None, "", "<testsuites>"])
def test_an_unreadable_result_fails(tmp_path, content):
    path = tmp_path / "j.xml"
    if content is not None:
        path.write_text(content)
    problems, _ = check.junit_problems(path, FILES)
    assert len(problems) == 1 and "could not read" in problems[0]


def test_an_empty_plan_fails(tmp_path):
    assert check.junit_problems(_junit(tmp_path, A), [])[0]


def test_verify_exits_nonzero_on_a_skip_and_zero_on_a_whole_run(tmp_path):
    repo = _repo(tmp_path)
    cases = [(f"tests.{Path(f).stem}", "") for f in check.plan(repo)]
    ok = _junit(tmp_path, *cases)
    assert check.main(["verify", "--root", str(repo), "--junit", str(ok)]) == 0
    bad = _junit(tmp_path, *cases, (cases[0][0], "<skipped/>"))
    assert check.main(["verify", "--root", str(repo), "--junit", str(bad)]) == 1

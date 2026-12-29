"""Run the push detector against disposable Git objects, without any cloud credentials."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/deploy-prod.yml"
JOBS = yaml.safe_load(WORKFLOW.read_text())["jobs"]
WEB = JOBS["deploy"]
DETECT = next(step for step in WEB["steps"] if step.get("id") == "merchpaz")
REQUEST = JOBS["merchpaz"]


def test_a_request_alone_triggers_the_premerge_sweep_and_dialect_gate():
    assert "marker=scripts/ops/merchpaz-request.json" in DETECT["run"].splitlines()
    for name in ("backend-test-sweep", "postgres-dialect-gate"):
        workflow = yaml.safe_load(WORKFLOW.with_name(name + ".yml").read_text())
        triggers = workflow.get("on", workflow.get(True))
        assert "scripts/**" in triggers["pull_request"]["paths"]


def test_only_a_promoted_main_push_after_success_on_every_role_can_process_a_request():
    assert DETECT["if"] == "${{ github.event_name == 'push' && github.ref == 'refs/heads/main' }}"
    assert DETECT["env"] == {"SOURCE_BEFORE": "${{ github.event.before }}"}
    assert WEB["outputs"]["merchpaz-request"] == "${{ steps.merchpaz.outputs.requested }}"
    assert set(REQUEST["needs"]) == {"test-gate", "deploy", "deploy-worker", "deploy-proof-issuer"}
    assert " ".join(REQUEST["if"].split()) == (
        "${{ success() && github.event_name == 'push' && github.ref == 'refs/heads/main' && "
        "github.repository == 'pengxu9-rgb/pivota-backend' && github.ref_protected && "
        "github.run_attempt == 1 && needs.test-gate.outputs.promote == '1' && "
        "needs.deploy.outputs.merchpaz-request == '1' }}"
    )


def test_existing_deploy_identity_and_only_the_pushed_source():
    assert REQUEST["environment"] == WEB["environment"] == "gcp-prod"
    assert REQUEST["timeout-minutes"] == 90
    assert REQUEST["permissions"] == {"contents": "read", "pull-requests": "read", "id-token": "write"}
    clock, checkout, auth, setup, process = REQUEST["steps"]
    assert clock["id"] == "trial_clock" and "time.monotonic()" in clock["run"]
    assert checkout["uses"] == "actions/checkout@v4"
    assert checkout["with"]["ref"] == "${{ github.sha }}"
    assert checkout["with"]["fetch-depth"] == 0
    assert checkout["with"]["persist-credentials"] is False
    assert auth["uses"] == "google-github-actions/auth@v2"
    assert WEB["steps"].index(DETECT) < WEB["steps"].index(auth)
    assert setup == {"uses": "google-github-actions/setup-gcloud@v2"}
    assert process["run"] == "python3 -I scripts/merchpaz_release.py"
    assert process["env"] == {
        "DEPLOY_SHA": "${{ github.sha }}",
        "SOURCE_SHA": "${{ github.sha }}",
        "SOURCE_BEFORE": "${{ github.event.before }}",
        "SOURCE_REPO": "${{ github.repository }}",
        "MERCHPAZ_STARTED": "${{ steps.trial_clock.outputs.started }}",
        "SOURCE_EVENT": "${{ github.event_name }}",
        "SOURCE_BRANCH": "${{ github.ref_name }}",
        "SOURCE_ATTEMPT": "${{ github.run_attempt }}",
        "GH_TOKEN": "${{ github.token }}",
    }


@pytest.fixture
def changes(tmp_path):
    env = {"HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1", "PATH": os.environ["PATH"]}
    marker = tmp_path / "scripts/ops/merchpaz-request.json"
    marker.parent.mkdir(parents=True)

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", *args],
            cwd=tmp_path, env=env, text=True, timeout=10,
        ).strip()

    git("init", "-q")

    def revision(*parents, request=None, mode=0o644, other="base"):
        (tmp_path / "README.md").write_text(other)
        marker.unlink(missing_ok=True)
        if mode == "symlink":
            marker.symlink_to("../README.md")
        elif request is not None:
            marker.write_text(request)
            marker.chmod(mode)
        git("add", "-A")
        links = [arg for p in parents for arg in ("-p", p)]
        return git("commit-tree", git("write-tree"), *links, "-m", "fixture")

    def detect(before, sha, result, **overrides):
        out = tmp_path / ".git/step.output"
        out.write_text("")
        values = dict(
            env, SHA=sha, GITHUB_SHA=sha, GITHUB_REPOSITORY="pengxu9-rgb/pivota-backend",
            SOURCE_BEFORE=before, GITHUB_REF_PROTECTED="true", GITHUB_RUN_ATTEMPT="1",
            GITHUB_OUTPUT=str(out), PROMOTE_FLAG="1",
        )
        proc = subprocess.run(
            ["bash", "-c", DETECT["run"]], cwd=tmp_path, env=values | overrides,
            capture_output=True, text=True, timeout=10,
        )
        assert (proc.returncode == 0) == (result != "refuse"), proc.stderr
        assert out.read_text() == ("requested=1\n" if result == "request" else "")

    return revision, detect


def test_added_or_updated_request_only_never_replay_when_unchanged(changes):
    revision, detect = changes
    base = revision()
    detect(base, revision(base, other="ordinary push"), "skip")
    first = revision(base, request="A")
    detect(base, first, "request")
    detect(first, revision(first, request="A", other="another push"), "skip")
    detect(first, revision(first, request="B"), "request")
    detect(first, revision(first), "refuse")


def test_fail_closed_on_mixed_changes_nonregular_marker_and_multiple_commits(changes):
    revision, detect = changes
    base = revision()
    other = revision(base, other="another change")
    detect(base, revision(base, request="A", other="mixed"), "refuse")
    detect(base, revision(other, request="A"), "refuse")
    detect(base, revision(base, other, request="A"), "refuse")
    detect(base, revision(base, request="A", mode=0o755), "refuse")
    detect(base, revision(base, mode="symlink"), "refuse")


@pytest.mark.parametrize("override", [
    {"GITHUB_REPOSITORY": "other/repo"}, {"GITHUB_REF_PROTECTED": "false"},
    {"GITHUB_RUN_ATTEMPT": "2"}, {"PROMOTE_FLAG": "0"}, {"GITHUB_SHA": "b" * 40},
    {"SOURCE_BEFORE": "unknown"}, {"SOURCE_BEFORE": "0" * 40},
])
def test_invalid_or_missing_push_evidence_refuses_before_auth(changes, override):
    revision, detect = changes
    base = revision()
    detect(base, revision(base, request="A"), "refuse", **override)

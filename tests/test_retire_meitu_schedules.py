"""No network. Every subprocess must match a known read or one of two fixed pauses."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from scripts import retire_meitu_schedules as cut


@pytest.fixture
def state(monkeypatch):
    sha, before = "a" * 40, "b" * 40
    env = dict(GITHUB_ACTIONS="true", GITHUB_REPOSITORY=cut.REPO, GITHUB_EVENT_NAME="push",
               GITHUB_REF="refs/heads/main", GITHUB_REF_PROTECTED="true", GITHUB_RUN_ATTEMPT="1",
               GITHUB_JOB="retire-meitu-schedules", SOURCE_BEFORE=before, GITHUB_SHA=sha)
    monkeypatch.setattr(cut, "os", Mock(environ=env))
    targets = {}
    for name, cron in cut.SCHEDULES.items():
        targets[name + "-hourly"] = dict(name=cut.ROOT + name + "-hourly", schedule=cron,
            state="ENABLED", timeZone="Asia/Shanghai", httpTarget=dict(httpMethod="POST", uri=cut.URI + name + ":run"),
            scheduleTime=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat())
    targets[cut.SURRATT + "-hourly"]["httpTarget"]["body"] = "e30="
    flags = dict(PIVOTA_COMMIT_SHA=sha, PIVOTA_SERVICE_NAME="web", PIVOTA_ENV="production",
                 SURRATT_EXACT_RETAILER_SHADES_ENABLED="0", MEITU_US_KIOKII_EXACT_ENABLED="0",
                 KIOKII_US_RETAILER_EXPANSION_ENABLED="0")
    before_pr = dict(ref="main", repo=dict(full_name=cut.REPO))
    pr = dict(base=before_pr, head=dict(ref=cut.BRANCH, repo=dict(full_name=cut.REPO)),
              merged_at="now", merge_commit_sha=sha)
    commit = dict(sha=sha, parents=[dict(sha=before)],
                  files=[dict(filename="scripts/retire_meitu_schedules.py", status="added")])
    head = dict(sha=sha)
    opts = dict(drift=False, stuck=None, readback=True, move=False)
    writes = []

    def read(*args):
        if args[0] == "gh":
            return head if args[2].endswith("/main") else [pr] if args[2].endswith("/pulls") else commit
        assert args[0] == "gcloud" and args[-3:-1] == ("--project", "pivota-prod")
        if args[1:4] == ("scheduler", "jobs", "describe"):
            return targets[args[4]]
        if args[1:4] == ("run", "services", "describe"):
            return dict(status=dict(latestReadyRevisionName="w", latestCreatedRevisionName="w",
                                    traffic=[dict(revisionName="w", percent=100)]))
        if args[1:4] == ("run", "revisions", "describe"):
            return dict(spec=dict(containers=[dict(env=[dict(name=k, value=v) for k, v in flags.items()])]))
        if args[1:4] == ("run", "jobs", "describe"):
            name = args[4]
            container = {"args": ["-m", "other" if opts["drift"] else cut.MODULES[name], "refresh"]}
            spec = dict(template=dict(spec=dict(template=dict(spec=dict(containers=[container])))))
            return dict(metadata=dict(name=name), spec=spec, status=dict(latestCreatedExecution=dict(
                        name=name + "-run", completionStatus="EXECUTION_SUCCEEDED")))
        if args[1:5] == ("run", "jobs", "executions", "list"):
            name = args[6]
            rows = [dict(metadata=dict(name=name + "-run"), status=dict(completionTime="now"))]
            if opts["stuck"] == name:
                rows.append(dict(metadata=dict(name="earlier"), status=dict(runningCount=1)))
            return rows
        raise AssertionError(args)

    def pause(args, **kwargs):
        assert args == ["gcloud", "scheduler", "jobs", "pause", args[4],
                        "--location", "us-west1", "--project", "pivota-prod", "--quiet"]
        assert kwargs["check"]
        writes.append(args[4])
        if opts["readback"]:
            targets[args[4]]["state"] = "PAUSED"
        if opts["move"]:
            head["sha"] = "c" * 40

    monkeypatch.setattr(cut, "read", read)
    monkeypatch.setattr(cut.subprocess, "run", pause)
    return locals()


def test_exact_set(state):
    cut.main()
    assert state["writes"] == [cut.SURRATT + "-hourly", cut.KIOKII + "-hourly"]


@pytest.mark.parametrize("key,value", [
    ("GITHUB_REF", "refs/heads/branch"), ("GITHUB_EVENT_NAME", "workflow_dispatch"),
    ("GITHUB_REPOSITORY", "fork/repo"), ("GITHUB_REF_PROTECTED", "false"),
    ("GITHUB_JOB", "other"), ("GITHUB_RUN_ATTEMPT", "2"), ("SOURCE_BEFORE", "f" * 40),
])
def test_release_guards(state, key, value):
    state["env"][key] = value
    with pytest.raises(RuntimeError):
        cut.main()
    assert not state["writes"]


@pytest.mark.parametrize("drift", [
    "target", "cron", "state", "near", "body", "branch", "not_added", "web", "missing",
    "command", "older_running", "unmerged",
])
def test_refuse_before_first_pause(state, drift):
    last = state["targets"][cut.KIOKII + "-hourly"]
    if drift == "target":
        last["httpTarget"]["uri"] = cut.URI + "relgraph-sync:run"
    elif drift == "cron":
        last["schedule"] = "* * * * *"
    elif drift == "state":
        last["state"] = "PAUSED"
    elif drift == "near":
        last["scheduleTime"] = datetime.now(timezone.utc).isoformat()
    elif drift == "body":
        last["httpTarget"]["body"] = "override"
    elif drift == "branch":
        state["pr"]["head"]["ref"] = "different"
    elif drift == "not_added":
        state["commit"]["files"][0]["status"] = "modified"
    elif drift == "web":
        state["flags"]["MEITU_US_KIOKII_EXACT_ENABLED"] = "true"
    elif drift == "missing":
        state["flags"].pop("SURRATT_EXACT_RETAILER_SHADES_ENABLED")
    elif drift == "command":
        state["opts"]["drift"] = True
    elif drift == "older_running":
        state["opts"]["stuck"] = cut.SURRATT
    elif drift == "unmerged":
        state["pr"]["merged_at"] = None
    else:
        raise AssertionError(drift)
    with pytest.raises(RuntimeError):
        cut.main()
    assert not state["writes"]


@pytest.mark.parametrize("field,value", [("readback", False), ("move", True)])
def test_stop_after_ambiguous_write_or_moved_head(state, field, value):
    state["opts"][field] = value
    with pytest.raises(RuntimeError):
        cut.main()
    assert state["writes"] == [cut.SURRATT + "-hourly"]


def test_workflow_bound_to_merge():
    job = yaml.safe_load((Path(__file__).resolve().parents[1] / ".github/workflows/deploy-prod.yml").read_text())[
        "jobs"]["retire-meitu-schedules"]
    assert set(job["needs"]) == {"test-gate", "deploy", "deploy-worker", "deploy-proof-issuer"}
    assert all(t in job["if"] for t in ("success()", "github.ref_protected", "github.run_attempt == 1",
                                        "github.event_name == 'push'", "needs.test-gate.outputs.promote == '1'"))
    assert job["steps"][0]["with"]["ref"] == "${{ github.sha }}"
    assert "--diff-filter=A" in job["steps"][1]["run"]
    assert all(s["if"] == "steps.transition.outputs.requested == 'true'" for s in job["steps"][2:])
    assert job["steps"][-1]["run"] == "python3 -I scripts/retire_meitu_schedules.py"


@pytest.mark.parametrize("service,project,promote,event,ref,retire", [
    ("web", "pivota-prod", "1", "push", "main", True),
    ("web", "pivota-prod", "0", "push", "main", False),
    ("web", "pivota-prod", "1", "workflow_dispatch", "main", False),
    ("web", "pivota-prod", "1", "push", "branch", False),
    ("proof", "pivota-prod", "1", "push", "main", False),
    ("web", "pivota-staging", "1", "push", "main", False),
])
def test_web_preserve_updates(service, project, promote, event, ref, retire):
    import subprocess

    script = (Path(__file__).resolve().parents[1] / "infra/gcp/deploy_backend.sh").read_text()
    block = script[script.index('  PRESERVE_ENV_UPDATES="'):script.index('  # DRIFT GUARD.')]
    result = subprocess.check_output(
        ["bash", "-eu", "-c", block + 'echo "$PRESERVE_ENV_UPDATES"'], text=True,
        env=dict(TAG="abc", SERVICE=service, PROJECT=project, PROMOTE=promote,
                 GITHUB_EVENT_NAME=event, GITHUB_REF="refs/heads/" + ref))
    expected = ["PIVOTA_COMMIT_SHA=abc"]
    if retire:
        expected.extend(["SURRATT_EXACT_RETAILER_SHADES_ENABLED=0", "MEITU_US_KIOKII_EXACT_ENABLED=0",
                         "KIOKII_US_RETAILER_EXPANSION_ENABLED=0"])
    assert result.strip().split(",") == expected

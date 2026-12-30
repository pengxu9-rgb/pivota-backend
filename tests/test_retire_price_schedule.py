"""Offline transition checks. All subprocesses are forbidden except the recorded stubs."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from scripts import retire_price_schedule as cut


@pytest.fixture
def fixture(monkeypatch):
    sha = "1" * 40
    before = "2" * 40
    old = "worker-01234-abc"
    active = "worker-01235-xyz"
    monkeypatch.setattr(cut, "BASE", before)
    monkeypatch.setattr(cut, "REVISION", old)
    env = dict(GITHUB_ACTIONS="true", GITHUB_REPOSITORY=cut.REPO, GITHUB_EVENT_NAME="push",
               GITHUB_REF="refs/heads/main", GITHUB_REF_PROTECTED="true", GITHUB_RUN_ATTEMPT="1",
               GITHUB_JOB="retire-price-schedule", SOURCE_BEFORE=before, GITHUB_SHA=sha)
    monkeypatch.setattr(cut, "os", Mock(environ=env))
    writes = []
    switch = {"readback": True}
    target = dict(name=cut.JOB_PATH, schedule=cut.SCHEDULE, timeZone="Etc/UTC", state="ENABLED",
                  httpTarget=dict(httpMethod="POST", uri=cut.URI),
                  scheduleTime=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
    evidence = [dict(timestamp=datetime.now(timezone.utc).isoformat(), resource=dict(labels=dict(revision_name=old)), textPayload="worker_deal_retention complete")]
    status = dict(latestReadyRevisionName=active, latestCreatedRevisionName=active,
                  conditions=[dict(type="Ready", status="True")], traffic=[dict(revisionName=active, percent=100)])
    job = dict(metadata=dict(name=cut.CRAWLER),
               status=dict(latestCreatedExecution=dict(name="run1", completionStatus="EXECUTION_SUCCEEDED")),
               spec=dict(template=dict(spec=dict(template=dict(spec=dict(containers=[dict(image=cut.IMAGE)]))))))
    executions = [dict(metadata=dict(name="run1"), status=dict(completionTime="time"))]
    main = dict(sha=sha)
    commit = dict(sha=sha, parents=[dict(sha=before)])
    prs = [dict(merged_at="time", merge_commit_sha=sha, base=dict(ref="main", repo=dict(full_name=cut.REPO)))]
    flags = dict(PIVOTA_ENV="production", PIVOTA_SERVICE_NAME="worker", AUDIT_WORKER_ENABLED="true",
                 WORKER_DEAL_RETENTION_ENABLED="true")

    def read(*args):
        if args[:2] == ("gh", "api"):
            return main if args[2].endswith("/main") else prs if args[2].endswith("/pulls") else commit
        assert args[0] == "gcloud" and args[-3:-1] == ("--project", "pivota-prod")
        assert args[-1].startswith("--format=json")
        if args[1:4] == ("run", "revisions", "describe"):
            name = args[4]
            assert name in (old, active)
            labels = {"serving.knative.dev/service": "worker"}
            config = dict(flags, PIVOTA_COMMIT_SHA=sha if name == active else before)
            values = [dict(name=k, value=v) for k, v in config.items()]
            return dict(metadata=dict(name=name, labels=labels), spec=dict(containers=[dict(env=values)]))
        if args[1:4] == ("run", "services", "describe"):
            return dict(status=status)
        if args[1:3] == ("logging", "read"):
            assert old in args[3] and "worker_deal_retention complete" in args[3]
            return evidence
        if args[1:4] == ("run", "jobs", "describe"):
            return job
        if args[1:5] == ("run", "jobs", "executions", "list"):
            return executions
        assert args[1:5] == ("scheduler", "jobs", "describe", cut.TRIGGER)
        return target

    def run(argv, **kwargs):
        assert argv == ["gcloud", "scheduler", "jobs", "pause", "external-referral-refresh-cron",
                        "--project", "pivota-prod", "--location", "us-west1", "--quiet"]
        assert kwargs["check"] and len(writes) == 0
        writes.append(argv)
        if switch["readback"]:
            target["state"] = "PAUSED"

    monkeypatch.setattr(cut, "read", read)
    monkeypatch.setattr(cut, "subprocess", Mock(run=run, check_output=Mock(side_effect=AssertionError)))
    return locals()


def test_only_reviewed_trigger(fixture):
    cut.main()
    assert len(fixture["writes"]) == 1


@pytest.mark.parametrize("change", [
    "env.GITHUB_EVENT_NAME=workflow_dispatch", "env.GITHUB_REF=refs/heads/branch",
    "env.GITHUB_RUN_ATTEMPT=2", "env.SOURCE_BEFORE=other", "env.GITHUB_REF_PROTECTED=false",
    "env.GITHUB_REPOSITORY=fork", "env.GITHUB_JOB=other", "main.sha=moved", "commit.sha=moved",
    "target.name=other", "target.state=DISABLED", "target.schedule=changed",
    "target.timeZone=UTC", "target.httpTarget.uri=wrong", "target.httpTarget.httpMethod=GET",
    "target.scheduleTime=2020-01-01T00:00:00Z", "status.latestReadyRevisionName=old",
    "job.status.latestCreatedExecution.completionStatus=EXECUTION_RUNNING",
    "job.metadata.name=other", "flags.DEAL_CODE_RETENTION_PAUSED=true",
    "flags.WORKER_DEAL_RETENTION_ENABLED=false", "flags.SCHEDULER_JOB_ALLOWLIST=other",
    "flags.AUDIT_WORKER_ENABLED=false",
])
def test_refuse_drift(fixture, change):
    path, value = change.split("=")
    *parents, key = path.split(".")
    obj = fixture
    for part in parents:
        obj = obj[part]
    obj[key] = value
    with pytest.raises(RuntimeError):
        cut.main()
    assert not fixture["writes"]


@pytest.mark.parametrize("key", ["evidence", "executions", "prs"])
def test_missing_evidence(fixture, key):
    fixture[key].clear()
    with pytest.raises(RuntimeError):
        cut.main()
    assert not fixture["writes"]


def test_missing_readback_never_retries(fixture):
    fixture["switch"]["readback"] = False
    with pytest.raises(RuntimeError):
        cut.main()
    assert len(fixture["writes"]) == 1


def test_running_execution_held(fixture):
    fixture["executions"].append(dict(metadata=dict(name="new"), status=dict(runningCount=1)))
    with pytest.raises(RuntimeError):
        cut.main()
    assert not fixture["writes"]


def test_order_and_pinning():
    path = Path(__file__).resolve().parents[1] / ".github/workflows/deploy-prod.yml"
    job = yaml.safe_load(path.read_text())["jobs"]["retire-price-schedule"]
    assert job["needs"] == ["test-gate", "deploy", "deploy-worker", "deploy-proof-issuer"]
    assert job["environment"] == "gcp-prod"
    assert "||" not in job["if"]
    for fragment in ["success()", "github.event_name == 'push'", "github.run_attempt == 1",
                     "github.ref == 'refs/heads/main'", "github.ref_protected",
                     "needs.test-gate.outputs.promote == '1'", f"github.event.before == '{cut.BASE}'"]:
        assert fragment in job["if"]
    assert job["steps"][0]["with"]["ref"] == "${{ github.sha }}"
    assert job["steps"][-1]["run"] == "python3 -I scripts/retire_price_schedule.py"


@pytest.mark.parametrize("msg", ["worker_deal_retention paused", "worker_deal_retention incomplete",
                                 "worker_deal_retention complete but errored"])
def test_no_cleanup_no_pause(fixture, msg):
    fixture["evidence"][0]["textPayload"] = msg
    with pytest.raises(RuntimeError):
        cut.main()
    assert not fixture["writes"]


def test_stale_log_rejected(fixture):
    fixture["evidence"][0]["timestamp"] = (datetime.now(timezone.utc) - timedelta(hours=13)).isoformat()
    with pytest.raises(RuntimeError):
        cut.main()
    assert not fixture["writes"]


def test_image_drift(fixture):
    fixture["job"]["spec"]["template"]["spec"]["template"]["spec"]["containers"][0]["image"] = "other"
    with pytest.raises(RuntimeError):
        cut.main()
    assert not fixture["writes"]


def test_live_main_changes_just_before_pause(fixture, monkeypatch):
    check = Mock(side_effect=[None, RuntimeError("main moved")])
    monkeypatch.setattr(cut, "main_head", check)
    with pytest.raises(RuntimeError):
        cut.main()
    assert check.call_count == 2
    assert not fixture["writes"]


def test_paused_response_skips_second_write(fixture, monkeypatch):
    call = Mock(side_effect=TimeoutError)
    monkeypatch.setattr(cut.subprocess, "run", call)
    with pytest.raises(TimeoutError):
        cut.main()
    assert call.call_count == 1

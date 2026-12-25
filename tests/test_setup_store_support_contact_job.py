"""`infra/gcp/setup_store_support_contact_job.sh`: the run that reads a store's contact after somebody bought there.

It must leave from the crawl subnet, run one pinned commit, read only the stores with a recent order, never overlap itself,
and never run unless `--enable` was typed on THIS run. The real script runs against the census's stateful fake `gcloud`
(tests/test_setup_merchant_protocol_profile_census_job.py): nothing here reaches Google Cloud.
"""
from __future__ import annotations

import os
import re
import sys

import pytest

from jobs import store_support_contact_check as check
from jobs import store_support_contact_refresh as job
from tests import test_setup_merchant_protocol_profile_census_job as census

SCRIPT = census.GCP / "setup_store_support_contact_job.sh"
JOB, TRIGGER, TAG = "store-support-contact-after-orders", "store-support-contact-after-orders-cron", census.TAG
STATES = {"absent": {"job": None, "trigger": None}, "stopped": {"job": {"gate": "false"}, "trigger": "PAUSED"},
          "running": {"job": {"gate": "false"}, "trigger": "ENABLED"}}


def _run(tmp_path, *args, state="absent", **env):
    return census._run(tmp_path, *args, state=dict(STATES[state]), env=env, script=SCRIPT)


def _changes(calls):
    return [c[2] for c in calls if c[:2] in (["run", "jobs"], ["scheduler", "jobs"]) and c[2] != "describe"]


def test_it_parses_under_both_bashes_and_can_be_run():
    census.subprocess.run(["/bin/bash", "-n", str(SCRIPT)], check=True)
    census.subprocess.run(["bash", "-n", str(SCRIPT)], check=True)
    assert os.access(SCRIPT, os.X_OK)


def test_the_job_it_makes(tmp_path):
    proc, calls, state = _run(tmp_path, "prod", TAG)
    assert proc.returncode == 0, proc.stderr
    made = census._one(calls, "run", "jobs", "create", JOB)
    given = {name: census._flag(made, name) for name in (
        "--subnet", "--vpc-egress", "--max-retries", "--image", "--service-account", "--command", "--set-secrets")}
    assert given == {
        "--subnet": "pivota-crawl", "--vpc-egress": "all-traffic", "--max-retries": "0", "--command": "python",
        "--image": f"us-west1-docker.pkg.dev/pivota-shared/pivota/backend:{TAG}",
        "--service-account": "sa-worker@pivota-prod.iam.gserviceaccount.com",
        "--set-secrets": "DATABASE_URL=DATABASE_URL:latest,WEB_BOT_AUTH_PRIVATE_KEY=WEB_BOT_AUTH_PRIVATE_KEY:latest"}
    env = census._env_vars(made)
    assert env[job.FLAG] == "on" and env["PIVOTA_COMMIT_SHA"] == TAG and env["PIVOTA_ENV"] == "production"
    assert (env["CRAWL_SHOPIFY_EDGE_PACER_ENABLED"], env["CRAWL_WEB_BOT_AUTH_ENABLED"]) == ("true", "true")
    assert "CRAWL_SHOPIFY_EDGE_RPS" not in env, "every job on the address uses the same rate"
    assert "CRAWL_ROBOTS_ENABLED" not in env
    assert state["trigger"] == "PAUSED"


def test_the_job_takes_these_arguments_and_reads_only_stores_with_an_order(tmp_path, monkeypatch):
    _proc, calls, _state = _run(tmp_path, "prod", TAG)
    module, *argv = census._flag(census._one(calls, "run", "jobs", "create", JOB), "--args").removeprefix("-m,").split(",")
    assert module == job.__name__
    monkeypatch.setenv(job.FLAG, "on")
    given = {}

    async def amain(args, **_seams):
        given.update(vars(args))
        return 0

    monkeypatch.setattr(job, "amain", amain)
    assert job.main(argv) == 0
    assert given["after_orders"] is True and given["domains"] == "" and 0 < given["limit"] <= check.MAX_DOMAINS


def test_two_runs_never_overlap(tmp_path):
    _proc, calls, _state = _run(tmp_path, "prod", TAG)
    made = census._one(calls, "run", "jobs", "create", JOB)
    trigger = census._one(calls, "scheduler", "jobs", "create", "http", TRIGGER)
    minutes, *rest = census._flag(trigger, "--schedule").split()
    first, step = map(int, re.fullmatch(r"(\d)-59/(\d+)", minutes).groups())
    timeout = int(census._flag(made, "--task-timeout").rstrip("s"))
    budget = int(census._flag(made, "--args").rsplit(",", 1)[1])
    assert rest == ["*"] * 4 and first % 5 and budget + 60 <= timeout < step * 60
    assert census._flag(trigger, "--uri").endswith(f"/namespaces/pivota-prod/jobs/{JOB}:run")


@pytest.mark.parametrize("state", sorted(STATES))
def test_it_runs_only_when_asked_on_this_run(tmp_path, state):
    proc, calls, after = _run(tmp_path, "prod", TAG, state=state)
    assert proc.returncode == 0 and after["trigger"] == "PAUSED" and proc.stdout.splitlines()[-1].startswith("PAUSED: ")
    assert "resume" not in _changes(calls)
    if state != "absent":
        assert _changes(calls)[0] == "pause", "the firing stops before the job changes"
    proc, calls, after = _run(tmp_path, "prod", TAG, "--enable", state=state)
    assert proc.returncode == 0 and after["trigger"] == "ENABLED" and _changes(calls)[-1] == "resume"
    if state == "absent":
        assert _changes(calls) == ["create", "create", "pause", "resume"], "a new trigger starts enabled"


@pytest.mark.parametrize("fault", [
    {"FAIL_KEYS": "scheduler jobs pause"}, {"NOOP_KEYS": "scheduler jobs pause"}, {"FAIL_KEYS": "run jobs update"},
    {"FAIL_KEYS": "scheduler jobs update"}, {"READ_FAIL": "1"}])
def test_a_trigger_that_did_not_stop_is_never_reported_as_stopped(tmp_path, fault):
    proc, _calls, _after = _run(tmp_path, "prod", TAG, state="running", **fault)
    assert proc.returncode != 0 and "PAUSED: " not in proc.stdout


@pytest.mark.parametrize("fault", [{"FAIL_KEYS": "scheduler jobs resume"}, {"NOOP_KEYS": "scheduler jobs resume"}])
def test_a_trigger_that_did_not_start_is_never_reported_as_running(tmp_path, fault):
    proc, _calls, after = _run(tmp_path, "prod", TAG, "--enable", **fault)
    assert proc.returncode != 0 and after["trigger"] == "PAUSED" and "ENABLED: " not in proc.stdout


@pytest.mark.parametrize("args", [(), ("prod",), ("prod", "latest"), ("prod", TAG[:12]), ("dev", TAG), ("prod", TAG, "--arm"),
                                  ("prod", TAG, "--enable", "more")])
def test_a_call_it_does_not_know_changes_nothing(tmp_path, args):
    proc, calls, _after = _run(tmp_path, *args)
    assert proc.returncode == 2 and _changes(calls) == []


@pytest.mark.parametrize("missing", ["SA_EXISTS", "IMAGE_EXISTS", "SUBNET_EXISTS"])
def test_something_missing_changes_nothing(tmp_path, missing):
    proc, calls, _after = _run(tmp_path, "prod", TAG, state="running", **{missing: "0"})
    assert proc.returncode == 1 and _changes(calls) == []


def test_its_image_can_be_rolled_and_a_failed_run_raises_the_alert():
    text = (census.GCP / "reimage_jobs.sh").read_text()
    assert JOB in re.search(r'^BACKEND_JOBS="([^"]+)"', text, re.M | re.S).group(1).split()
    sys.path.insert(0, str(census.REPO / "tests"))
    try:
        import test_monitoring_policy_snapshot as snapshot
    finally:
        sys.path.pop(0)
    assert JOB in snapshot._provisioned_job_names() and not snapshot._excluded(JOB)

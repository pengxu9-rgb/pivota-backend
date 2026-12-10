"""Exercise the provisioning script with executable fakes: no cloud calls or email."""
import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "infra/gcp/setup_monitoring.sh"
STUB = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
p = Path(os.environ["MONITORING_TEST_STATE"])
s = json.loads(p.read_text())
args = sys.argv[1:]
if Path(sys.argv[0]).name == "gcloud":
    s["gcloud"].append(args)
    out = "fake-token" if args[:2] == ["auth", "print-access-token"] else ""
else:
    method = args[args.index("-X") + 1]
    url = args[-1]
    project = url.split("/projects/")[1].split("/")[0]
    path = url.split("/projects/" + project + "/")[1]
    body = json.loads(args[args.index("-d") + 1]) if "-d" in args else None
    s["calls"].append({"method": method, "project": project, "path": path, "body": body})
    if method == "GET":
        if path.startswith("notificationChannels/"):
            out = dict(next(c for c in s["notificationChannels"]
                            if c["name"] == "projects/" + project + "/" + path))
            mode = os.environ.get("MONITORING_CHANNEL_MODE", "verified")
            out["verificationStatus"] = "VERIFIED"
            if mode == "omitted": out.pop("verificationStatus")
            elif mode == "unspecified": out["verificationStatus"] = "VERIFICATION_STATUS_UNSPECIFIED"
            elif mode == "unverified": out["verificationStatus"] = "UNVERIFIED"
            elif mode == "null_status": out["verificationStatus"] = None
            elif mode == "unknown_status": out["verificationStatus"] = "NOT_A_STATUS"
            elif mode == "wrong_name": out["name"] = "projects/other/notificationChannels/wrong"
            elif mode == "wrong_type": out["type"] = "sms"
            elif mode == "disabled": out["enabled"] = False
            elif mode == "missing_enabled": out.pop("enabled")
            elif mode == "recipient_mismatch": out["labels"] = {"email_address": "other@example.com"}
            elif mode == "malformed_labels": out["labels"] = []
            elif mode == "empty_object": out = {}
            elif mode == "nonobject": out = []
            elif mode == "api_error": out = {"error": {"code": 404, "message": "not found"}}
            elif mode == "empty": out = ""
            elif mode == "malformed": out = "not JSON"
            elif mode == "transport_error":
                p.write_text(json.dumps(s))
                print("fake transport failure", file=sys.stderr)
                sys.exit(7)
        else:
            out = {path: s.get(path, [])}
            # The policy listing fails right after this displayName is written: the last policy POST is
            # that policy's, so it is the listing that follows its upsert (the retirement's), not its own.
            fail_after = os.environ.get("MONITORING_POLICY_LIST_FAIL_AFTER", "")
            posts = [c for c in s["calls"] if c["method"] == "POST" and c["path"] == "alertPolicies"]
            if path == "alertPolicies" and fail_after and posts and (posts[-1]["body"] or {}).get("displayName") == fail_after:
                out = {"error": {"code": 503, "message": "The service is currently unavailable."}}
    elif method == "DELETE":
        kind = path.split("/")[0]
        if not (kind == "alertPolicies" and os.environ.get("MONITORING_POLICY_DELETE_NOOP")):
            s[kind] = [x for x in s.get(kind, []) if x["name"] != "projects/" + project + "/" + path]
        out = {}
    else:
        # A log metric Monitoring cannot see yet (MONITORING_UNSEEN_METRICS, comma-separated): a policy
        # POST that reads one is answered with Monitoring's own error, as on 2026-10-08, for the first
        # MONITORING_UNSEEN_REJECTS posts of that metric (-1 = always).
        unseen = [m for m in os.environ.get("MONITORING_UNSEEN_METRICS", "").split(",") if m]
        text = json.dumps(body) if path == "alertPolicies" else ""
        hit = next((m for m in unseen if "logging.googleapis.com/user/" + m + chr(92) in text
                    or "logging_googleapis_com:user_" + m + "{" in text), None)
        limit = int(os.environ.get("MONITORING_UNSEEN_REJECTS", "-1"))
        seen = s.setdefault("rejected", {})
        if hit and (limit < 0 or seen.get(hit, 0) < limit):
            seen[hit] = seen.get(hit, 0) + 1
            out = {"error": {"code": 404, "message": "Cannot find metric(s) that match type = "
                             + chr(34) + "logging.googleapis.com/user/" + hit + chr(34)
                             + ". If a metric was created recently, it could take up to 10 minutes "
                             "to become available. Please try again soon."}}
        else:
            out = {**body, "name": "projects/" + project + "/" + path + "/" + str(len(s["calls"]))}
            s.setdefault(path, []).append(out)
p.write_text(json.dumps(s))
print(out if isinstance(out, str) else json.dumps(out))
'''


def run_script(tmp_path, env, *, repeat=False, channel_mode="verified",
               channel_existing=False, return_process=False, worker_service="worker", extra_env=None):
    state = tmp_path / "state.json"
    if not repeat:
        initial = {"calls": [], "gcloud": []}
        if channel_existing:
            project = "pivota-staging" if env == "staging" else "pivota-prod"
            initial["notificationChannels"] = [{
                "name": "projects/" + project + "/notificationChannels/existing",
                "type": "email", "displayName": "existing alerts", "enabled": True,
                "labels": {"email_address": "monitored@example.com"},
            }]
        state.write_text(json.dumps(initial))
    for name in ["gcloud", "curl"]:
        stub = tmp_path / name
        stub.write_text(STUB)
        stub.chmod(0o755)
    proc = subprocess.run(
        ["bash", str(SCRIPT), env], capture_output=True, text=True, timeout=60,
        env={**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
             "GCLOUD": str(tmp_path / "gcloud"), "ALERT_EMAIL": "monitored@example.com",
             "MONITORING_TEST_STATE": str(state), "NEW_METRIC_TRIES": "0",
             "MONITORING_CHANNEL_MODE": channel_mode,
             "REAP_WORKER_SERVICE_NAME": worker_service, **(extra_env or {})},
    )
    if return_process:
        return json.loads(state.read_text()), proc
    assert proc.returncode == 0, proc.stderr
    return json.loads(state.read_text())


@pytest.mark.parametrize("channel_existing", [False, True], ids=["create", "reuse"])
@pytest.mark.parametrize("mode", ["verified", "omitted", "unspecified"])
def test_usable_email_api_state_does_not_claim_actual_delivery(tmp_path, channel_existing, mode):
    state, proc = run_script(tmp_path, "staging", channel_mode=mode,
                             channel_existing=channel_existing, return_process=True)
    assert proc.returncode == 0, proc.stderr
    assert len(state["alertPolicies"]) == 19
    assert "Channel API state does not prove alert delivery" in proc.stdout
    assert "Confirm a controlled notification" in proc.stdout
    assert "cannot receive" not in proc.stderr
    assert "complete" not in proc.stderr.lower()
    if mode != "verified":
        assert "verification may not be required" in proc.stdout
    creates = [c for c in state["calls"] if c["method"] == "POST"
               and c["path"] == "notificationChannels"]
    assert len(creates) == (0 if channel_existing else 1)
    assert not any("VerificationCode" in c["path"] for c in state["calls"])


@pytest.mark.parametrize("channel_existing", [False, True], ids=["create", "reuse"])
def test_explicit_unverified_email_channel_fails_and_requires_receipt(tmp_path, channel_existing):
    state, proc = run_script(tmp_path, "staging", channel_mode="unverified",
                             channel_existing=channel_existing, return_process=True)
    assert proc.returncode != 0
    assert "UNVERIFIED and requires verification" in proc.stderr
    assert "confirm actual alert receipt" in proc.stderr
    assert "no policy reconciliation was performed" in proc.stderr
    assert len(state["notificationChannels"]) == 1
    assert not any("VerificationCode" in c["path"] for c in state["calls"])
    read_index = next(i for i, c in enumerate(state["calls"])
                      if c["method"] == "GET" and c["path"].startswith("notificationChannels/"))
    assert not any(c["method"] in {"POST", "PATCH", "DELETE"}
                   for c in state["calls"][read_index + 1:])
    assert not state.get("alertPolicies")
    assert not state.get("uptimeCheckConfigs")
    assert not any(args[:2] == ["logging", "metrics"] for args in state["gcloud"])


@pytest.mark.parametrize("channel_existing", [False, True], ids=["create", "reuse"])
@pytest.mark.parametrize("mode", [
    "empty", "malformed", "api_error", "transport_error", "empty_object", "nonobject",
    "wrong_name", "wrong_type", "disabled", "missing_enabled", "recipient_mismatch",
    "malformed_labels", "null_status", "unknown_status",
])
def test_failed_channel_reads_never_become_exempt_or_reconcile_policies(tmp_path, channel_existing, mode):
    state, proc = run_script(tmp_path, "staging", channel_mode=mode,
                             channel_existing=channel_existing, return_process=True)
    assert proc.returncode != 0
    assert "FAILED: notification channel" in proc.stderr
    assert "verification may not be required" not in proc.stdout
    assert not state.get("alertPolicies")
    assert not any(args[:2] == ["logging", "metrics"] for args in state["gcloud"])


def test_staging_never_probes_prod_and_scopes_regular_and_reap_policies(tmp_path):
    state = run_script(tmp_path, "staging")
    assert all(c["project"] == "pivota-staging" for c in state["calls"])
    assert not state.get("uptimeCheckConfigs")
    assert state["notificationChannels"][0]["displayName"] == "pivota staging alerts"
    policies = state["alertPolicies"]
    assert len(policies) == 19  # 8 project, 5 Reap, 3 A2A, 3 purchase events; no host/TLS, no relgraph success check
    assert not any("has not succeeded" in p["displayName"] for p in policies)
    assert all(p["displayName"].startswith("staging:") for p in policies)
    assert not any("prod:" in json.dumps(p) for p in policies)
    assert sum("Reap" in p["displayName"] for p in policies) == 5
    # Staging gets the A2A held-checkout policy too: the same filter on staging's own worker, paging staging's channel.
    assert [p["displayName"] for p in policies if "A2A" in p["displayName"]] == [
        "staging: A2A checkout held for a human", "staging: A2A purchase poller failing",
        "staging: A2A money-result answer"]
    assert [p["displayName"] for p in policies if "purchase event" in p["displayName"]] == [
        "staging: purchase events job failing", "staging: purchase event given up",
        "staging: purchase events job past its deadline"]
    assert all("--project" not in args or args[args.index("--project") + 1] == "pivota-staging"
               for args in state["gcloud"])


def test_production_names_hosts_and_policy_shapes_are_preserved(tmp_path):
    state = run_script(tmp_path, "prod")
    assert state["notificationChannels"][0]["displayName"] == "pivota prod alerts"
    assert {c["monitoredResource"]["labels"]["host"] for c in state["uptimeCheckConfigs"]} == {
        "api.pivota.cc", "gateway.pivota.cc", "mcp.pivota.cc", "commerce.mcp.pivota.cc",
        "ucp.pivota.cc", "acp.pivota.cc",
    }
    assert len(state["alertPolicies"]) == 22
    assert all(p["displayName"].startswith("prod:") for p in state["alertPolicies"])
    # Prod only: staging's triggers are created paused, and there it would page every morning.
    (success,) = [p for p in state["alertPolicies"]
                  if p["displayName"] == "prod: relgraph-sync has not succeeded in a day"]
    assert success["notificationChannels"] == [state["notificationChannels"][0]["name"]]
    query = success["conditions"][0]["conditionPrometheusQueryLanguage"]["query"]
    assert 'job_name="relgraph-sync"' in query and 'result="succeeded"' in query
    (failing,) = [p for p in state["alertPolicies"] if p["displayName"] == "prod: Cloud Run job failing"]
    assert failing["conditions"][0]["conditionThreshold"]["duration"] == "0s"
    assert failing["notificationChannels"] == [state["notificationChannels"][0]["name"]]


@pytest.mark.parametrize("env", ["staging", "prod"])
def test_rerun_reuses_channel_and_checks_and_replaces_policies_by_environment_name(tmp_path, env):
    initial = run_script(tmp_path, env)
    state = run_script(tmp_path, env, repeat=True)
    assert len(state["notificationChannels"]) == 1
    assert len(state.get("uptimeCheckConfigs", [])) == len(initial.get("uptimeCheckConfigs", []))
    assert len(state["alertPolicies"]) == len(initial["alertPolicies"])
    assert len({p["displayName"] for p in state["alertPolicies"]}) == len(state["alertPolicies"])


def test_dedicated_worker_filters_do_not_watch_shared_worker(tmp_path):
    state=run_script(tmp_path,"staging",worker_service="reap-isolated-worker")
    calls=[args for args in state["gcloud"] if args[:2]==["logging","metrics"] and len(args)>3 and args[2] in {"create","update"} and args[3].startswith("reap_agentic_poll_")]
    assert len(calls)==5
    for args in calls:
        log_filter=next(x for x in args if x.startswith("--log-filter="))
        assert 'resource.labels.service_name="reap-isolated-worker"' in log_filter
        assert 'resource.labels.service_name="worker"' not in log_filter

@pytest.mark.parametrize("worker",["*",'worker" OR true',"Bad","-worker","worker-","w"*64])
def test_invalid_worker_target_fails_before_cloud_reads(tmp_path,worker):
    state,proc=run_script(tmp_path,"staging",worker_service=worker,return_process=True)
    assert proc.returncode==2 and "one exact Cloud Run service name" in proc.stderr
    assert state["calls"]==[] and state["gcloud"]==[]


# Every log metric this script creates, i.e. what a brand-new project has never seen.
SCRIPT_METRICS = ",".join([
    "pool_checkout_timeout", "retailer_ingest_drain_held", "retailer_ingest_drain_failed",
    "merchant_purchasability_sweep_ip_throttled", "reap_agentic_poll_report", "reap_agentic_poll_stuck",
    "reap_agentic_poll_failing", "reap_agentic_poll_human", "reap_agentic_poll_contact", "a2a_rail_checkout_held",
    "agent_purchase_events_failing", "agent_purchase_events_abandoned", "agent_purchase_events_runner",
    "a2a_rail_poll_failing", "a2a_rail_money_result",
])
WAITING_POLICIES = [
    "database pool exhausted", "retailer ingest held for review", "retailer ingest job failed",
    "purchasability sweep IP-throttled", "Reap purchase stuck over 30 minutes",
    "Reap purchase poller failing", "Reap purchase poller went silent",
    "Reap checkout needs human reconciliation", "Reap buyer contact retention blocked",
    "A2A checkout held for a human", "purchase events job failing", "purchase event given up",
    "purchase events job past its deadline", "A2A purchase poller failing", "A2A money-result answer",
]


@pytest.mark.parametrize("env, plain", [("prod", 7), ("staging", 4)])
def test_a_brand_new_project_writes_every_other_policy_and_defers_the_rest(tmp_path, env, plain):
    """THE 2026-10-08 FAILURE, END TO END. Monitoring cannot see ANY metric this script creates (a
    brand-new project's first run). Every policy that does not read one is still written, every one
    that does is named in NOT CREATED, and the run exits 1 so nobody mistakes it for done. Before,
    plain `upsert` aborted at the first such policy and wrote nothing after it."""
    state, proc = run_script(tmp_path, env, return_process=True,
                             extra_env={"MONITORING_UNSEEN_METRICS": SCRIPT_METRICS})
    assert proc.returncode == 1, proc.stderr[-2000:]
    names = {p["displayName"] for p in state.get("alertPolicies", [])}
    assert len(names) == plain and not any(n.endswith(tuple(WAITING_POLICIES)) for n in names), names
    deferred = proc.stderr.split("NOT CREATED: ", 1)[1].splitlines()[0].split(", ")
    assert deferred == [f"{env}: {name}" for name in WAITING_POLICIES], deferred
    assert "FAILED" not in proc.stderr


def test_a_metric_that_becomes_visible_within_the_budget_is_waited_for(tmp_path):
    """Rejected once per metric, then accepted: the run waits (the retry budget is shared), writes all
    twenty-two and exits 0."""
    state, proc = run_script(tmp_path, "prod", return_process=True, extra_env={
        "MONITORING_UNSEEN_METRICS": SCRIPT_METRICS, "MONITORING_UNSEEN_REJECTS": "1",
        "NEW_METRIC_TRIES": "20", "NEW_METRIC_RETRY_SECONDS": "0"})
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert len(state["alertPolicies"]) == 22 and "NOT CREATED" not in proc.stderr
    # Every metric this script creates is read by some policy ("went silent" reads the report metric through
    # PromQL), so each was really rejected once and really waited for.
    assert state["rejected"] == {m: 1 for m in SCRIPT_METRICS.split(",")}


@pytest.mark.parametrize("env", ["staging", "prod"])
def test_the_renamed_relgraph_occupancy_alert_retires_its_two_hour_predecessor(tmp_path, env):
    # upsert() replaces by displayName: without the retirement the old two-hour policy would stay live
    # and page on every 10,000-review night (2026-10-20).
    run_script(tmp_path, env)
    state_path = tmp_path / "state.json"
    state = json.loads(state_path.read_text())
    project = "pivota-staging" if env == "staging" else "pivota-prod"
    old_name = env + ": relgraph-sync running over two hours"
    state["alertPolicies"].append({"name": "projects/" + project + "/alertPolicies/legacy-two-hours", "displayName": old_name})
    state_path.write_text(json.dumps(state))
    count_before = len(state["alertPolicies"])
    after = run_script(tmp_path, env, repeat=True)
    names = [p["displayName"] for p in after["alertPolicies"]]
    assert old_name not in names
    assert names.count(env + ": relgraph-sync running over five hours") == 1
    assert len(after["alertPolicies"]) == count_before - 1
    deletes = [c for c in after["calls"] if c["method"] == "DELETE" and c["path"] == "alertPolicies/legacy-two-hours"]
    assert len(deletes) == 1
    creates = [i for i, c in enumerate(after["calls"]) if c["method"] == "POST"
               and (c["body"] or {}).get("displayName") == env + ": relgraph-sync running over five hours"]
    retire = next(i for i, c in enumerate(after["calls"]) if c["method"] == "DELETE" and c["path"] == "alertPolicies/legacy-two-hours")
    assert creates and creates[-1] < retire  # the successor exists before the old policy goes


def _seed_two_hour_policy(tmp_path, env):
    run_script(tmp_path, env)
    state_path = tmp_path / "state.json"
    state = json.loads(state_path.read_text())
    project = "pivota-staging" if env == "staging" else "pivota-prod"
    state["alertPolicies"].append({"name": "projects/" + project + "/alertPolicies/legacy-two-hours",
                                   "displayName": env + ": relgraph-sync running over two hours"})
    state_path.write_text(json.dumps(state))


@pytest.mark.parametrize("env", ["staging", "prod"])
def test_a_failed_policy_listing_aborts_the_retirement_instead_of_reporting_success(tmp_path, env):
    # A listing error inside the for-list was an empty loop: nothing retired, exit 0 (2026-10-20 review).
    _seed_two_hour_policy(tmp_path, env)
    after, proc = run_script(tmp_path, env, repeat=True, return_process=True,
                             extra_env={"MONITORING_POLICY_LIST_FAIL_AFTER": env + ": relgraph-sync running over five hours"})
    assert proc.returncode != 0
    assert "listing alert policies FAILED" in proc.stderr
    assert env + ": relgraph-sync running over two hours" in [p["displayName"] for p in after["alertPolicies"]]
    assert not any(c["method"] == "DELETE" and c["path"] == "alertPolicies/legacy-two-hours" for c in after["calls"])


@pytest.mark.parametrize("env", ["staging", "prod"])
def test_the_retirement_post_check_fails_when_the_old_policy_survives_its_delete(tmp_path, env):
    _seed_two_hour_policy(tmp_path, env)
    after, proc = run_script(tmp_path, env, repeat=True, return_process=True,
                             extra_env={"MONITORING_POLICY_DELETE_NOOP": "1"})
    assert proc.returncode != 0
    assert "retire check FAILED: " + env + ": relgraph-sync running over two hours is still live" in proc.stderr

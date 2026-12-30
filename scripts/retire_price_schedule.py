"""Single reviewed production transition. No command-line targets or manual mode."""
import json
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone

REPO = "pengxu9-rgb/pivota-backend"
PROJ = "pivota-prod"
REGION = "us-west1"
CRAWLER = "external-referral-refresh"
TRIGGER = CRAWLER + "-cron"
JOB_PATH = f"projects/{PROJ}/locations/{REGION}/jobs/{TRIGGER}"
URI = f"https://{REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/{PROJ}/jobs/{CRAWLER}:run"
IMAGE = "us-west1-docker.pkg.dev/pivota-shared/pivota/backend:3143268f458886dc6ec58fa8c598f6fd8b54900f"
# Only the reviewed, immutable worker transition may supply cleanup evidence.
BASE = "d59c5a53f6e8ba381601c1b2532f2cd4183b13aa"
REVISION = "worker-01084-29c"
PROBE = "verify-worker-retention-1230-29c-24485"
MARKER = f"worker_deal_retention verified {REVISION} {BASE} slot=20261230T1112Z"
SCHEDULE = "15 1,5,7,9,12,14,16,18,20,22 * * *"


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def read(*args):
    return json.loads(subprocess.check_output(args, timeout=60))


def cloud(*args):
    # Read only the execution metadata. Returning the entire history can include
    # hundreds of container specs with unrelated environment and secret references.
    fields = "json"
    if args[:4] == ("run", "jobs", "executions", "list"):
        fields += "(metadata.name,status.completionTime,status.runningCount)"
    return read("gcloud", *args, "--project", PROJ, "--format=" + fields)


def main_head(sha):
    require(read("gh", "api", f"repos/{REPO}/commits/main")["sha"] == sha, "main moved")


def release(env):
    sha = env["GITHUB_SHA"]
    require(re.fullmatch("[0-9a-f]{40}", BASE) and re.fullmatch("worker-[0-9]{5}-[a-z0-9]{3}", REVISION),
            "Unbound transition")
    require(env.get("GITHUB_ACTIONS") == "true" and env.get("GITHUB_REPOSITORY") == REPO
            and env.get("GITHUB_EVENT_NAME") == "push" and env.get("GITHUB_REF") == "refs/heads/main"
            and env.get("GITHUB_REF_PROTECTED") == "true" and env.get("GITHUB_RUN_ATTEMPT") == "1"
            and env.get("GITHUB_JOB") == "retire-price-schedule" and env.get("SOURCE_BEFORE") == BASE
            and re.fullmatch("[0-9a-f]{40}", sha) and sha != BASE, "Unexpected release")
    main_head(sha)
    commit = read("gh", "api", f"repos/{REPO}/commits/{sha}")
    require(commit["sha"] == sha and [p["sha"] for p in commit["parents"]] == [BASE], "Wrong parent")
    prs = read("gh", "api", f"repos/{REPO}/commits/{sha}/pulls")
    require(len(prs) == 1 and prs[0]["merged_at"] and prs[0]["base"]["ref"] == "main"
            and prs[0]["merge_commit_sha"] == sha and prs[0]["base"]["repo"]["full_name"] == REPO,
            "Missing merged PR")
    return sha


def worker(revision, sha):
    rev = cloud("run", "revisions", "describe", revision, "--region", REGION)
    require(rev["metadata"]["name"] == revision and rev["metadata"]["labels"]["serving.knative.dev/service"] == "worker",
            "Unexpected worker revision")
    env = rev["spec"]["containers"][0]["env"]
    for key, allowed in {"PIVOTA_COMMIT_SHA": [sha], "PIVOTA_ENV": ["production"],
                         "PIVOTA_SERVICE_NAME": ["worker"], "AUDIT_WORKER_ENABLED": ["true"],
                         "WORKER_DEAL_RETENTION_ENABLED": ["true"], "DEAL_CODE_RETENTION_PAUSED": [],
                         "SCHEDULER_JOB_ALLOWLIST": []}.items():
        require([e.get("value") for e in env if e["name"] == key] == allowed, "Worker configuration drift")


def verify_cleanup(sha):
    worker(REVISION, BASE)
    status = cloud("run", "services", "describe", "worker", "--region", REGION)["status"]
    active = status["latestCreatedRevisionName"]
    require(active != REVISION and status["latestReadyRevisionName"] == active
            and [(t["revisionName"], t["percent"]) for t in status["traffic"] if t.get("percent")] == [(active, 100)]
            and any(c["type"] == "Ready" and c["status"] == "True" for c in status["conditions"]), "Worker not ready")
    worker(active, sha)
    # The previous revision has rolled off by now. Its read-only scheduler
    # registry was checked by the controller before merge. Ordinary application
    # INFO messages can be filtered, so require the exact probe stdout record.
    query = (f'resource.type="cloud_run_job" AND resource.labels.job_name="{PROBE}" '
             f'AND resource.labels.location="{REGION}" AND textPayload:"{MARKER}" '
             f'AND logName="projects/{PROJ}/logs/run.googleapis.com%2Fstdout"')
    logs = cloud("logging", "read", query, "--freshness=2h", "--limit=2")
    require(len(logs) == 1 and logs[0]["resource"]["labels"]["job_name"] == PROBE, "No unique cleanup proof")
    event = logs[0]
    stamp = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))
    age = datetime.now(timezone.utc) - stamp
    require(timedelta(0) <= age <= timedelta(hours=2) and event.get("textPayload", "").strip() == MARKER,
            "Stale or incomplete cleanup")


def target(state):
    job = cloud("scheduler", "jobs", "describe", TRIGGER, "--location", REGION)
    http = job["httpTarget"]
    require(job["name"] == JOB_PATH and job["schedule"] == SCHEDULE and job["timeZone"] == "Etc/UTC"
            and http["httpMethod"] == "POST" and http["uri"] == URI and job["state"] == state,
            "Unexpected schedule, target or state")
    if state == "ENABLED":
        due = datetime.fromisoformat(job["scheduleTime"].replace("Z", "+00:00"))
        require(due > datetime.now(timezone.utc) + timedelta(minutes=15), "Too close to dispatch")


def drained():
    job = cloud("run", "jobs", "describe", CRAWLER, "--region", REGION)
    require(job["metadata"]["name"] == CRAWLER and
            job["spec"]["template"]["spec"]["template"]["spec"]["containers"][0]["image"] == IMAGE,
            "Unexpected crawler image")
    last = job["status"]["latestCreatedExecution"]
    require(last["completionStatus"] == "EXECUTION_SUCCEEDED", "Last execution incomplete")
    executions = cloud("run", "jobs", "executions", "list", "--job", CRAWLER, "--region", REGION)
    require(executions and any(e["metadata"]["name"] == last["name"] for e in executions)
            and all(e["status"].get("completionTime") and not e["status"].get("runningCount") for e in executions),
            "Execution running or unconfirmed")


def main():
    sha = release(os.environ)
    verify_cleanup(sha)
    drained()
    main_head(sha)
    target("ENABLED")
    # No retry after an ambiguous write. Consult the controller for independent readback.
    subprocess.run(["gcloud", "scheduler", "jobs", "pause", TRIGGER, "--project", PROJ,
                    "--location", REGION, "--quiet"], check=True, stdout=subprocess.DEVNULL, timeout=60)
    target("PAUSED")
    drained()
    print("Price schedule paused and crawler drained")


if __name__ == "__main__":
    main()

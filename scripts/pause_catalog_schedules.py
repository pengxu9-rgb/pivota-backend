"""Single use on the protected main merge. No operator arguments or resume path."""
import json
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone

PROJECT = "pivota-prod"
REGION = "us-west1"
REPO = "pengxu9-rgb/pivota-backend"
BRANCH = "codex/refresh-schedules-1231"
RETAIL = "retailer-ingest-drain"
BACKFILL = "pdp-identity-graph-backfill"
AUDIT = "audit-domainless-offer-currency"
SCHEDULES = {RETAIL: "*/10 * * * *", BACKFILL: "40 3 * * 1", AUDIT: "41 9 * * 1"}
ROOT = f"projects/{PROJECT}/locations/{REGION}/jobs/"
URI = f"https://{REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/{PROJECT}/jobs/"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def read(*args):
    return json.loads(subprocess.check_output(args, timeout=45))


def cloud(*args):
    return read("gcloud", *args, "--project", PROJECT, "--format=json")


def github(path):
    return read("gh", "api", f"repos/{REPO}/{path}")


def main_head(sha):
    require(github("commits/main")["sha"] == sha, "main moved")


def release(env):
    sha, base = env["GITHUB_SHA"], env["SOURCE_BEFORE"]
    expected = dict(GITHUB_EVENT_NAME="push", GITHUB_REF="refs/heads/main",
                    GITHUB_REPOSITORY=REPO, GITHUB_REF_PROTECTED="true",
                    GITHUB_RUN_ATTEMPT="1", GITHUB_JOB="pause-catalog-schedules",
                    GITHUB_ACTIONS="true")
    require(all(env.get(k) == v for k, v in expected.items())
            and sha != base and all(re.fullmatch("[0-9a-f]{40}", v) for v in (sha, base)), "wrong workflow")
    main_head(sha)
    commit = github(f"commits/{sha}")
    prs = github(f"commits/{sha}/pulls")
    require(commit["sha"] == sha and [p["sha"] for p in commit["parents"]] == [base]
            and any(f["filename"] == "scripts/pause_catalog_schedules.py" and f["status"] == "added"
                    for f in commit["files"]), "wrong transition")
    require(len(prs) == 1 and prs[0]["merged_at"] and prs[0]["merge_commit_sha"] == sha
            and prs[0]["head"]["ref"] == BRANCH and prs[0]["base"]["ref"] == "main"
            and all(prs[0][side]["repo"]["full_name"] == REPO for side in ("base", "head")),
            "missing reviewed merge")
    return sha


def check_worker(sha):
    status = cloud("run", "services", "describe", "worker", "--region", REGION)["status"]
    name = status["latestReadyRevisionName"]
    require(name == status["latestCreatedRevisionName"] and
            [(t["revisionName"], t["percent"]) for t in status["traffic"] if t.get("percent")] == [(name, 100)],
            "worker drift")
    env = cloud("run", "revisions", "describe", name, "--region", REGION)["spec"]["containers"][0]["env"]
    for key, value in {"PIVOTA_COMMIT_SHA": sha, "PIVOTA_SERVICE_NAME": "worker",
                       "PIVOTA_ENV": "production", "AUDIT_WORKER_ENABLED": "true",
                       "CATALOG_ONBOARD_ENABLED": "false",
                       "RETAILER_INGEST_WEEKLY_REENQUEUE_ENABLED": "false",
                       "WORKER_DEAL_RETENTION_ENABLED": "true"}.items():
        require([x.get("value") for x in env if x.get("name") == key] == [value], "worker mismatch " + key)


def target(name, state):
    trigger = name + "-cron"
    item = cloud("scheduler", "jobs", "describe", trigger, "--location", REGION)
    http = item["httpTarget"]
    require(item["name"] == ROOT + trigger and item["state"] == state
            and item["schedule"] == SCHEDULES[name] and item["timeZone"] == "Etc/UTC"
            and http["httpMethod"] == "POST" and http["uri"] == URI + name + ":run"
            and not http.get("body"), "trigger drift " + trigger)
    if state == "ENABLED":
        due = datetime.fromisoformat(item["scheduleTime"].replace("Z", "+00:00"))
        require(due > datetime.now(timezone.utc) + timedelta(seconds=75), "near dispatch " + trigger)


def drained(name):
    job = cloud("run", "jobs", "describe", name, "--region", REGION)
    last = job["status"]["latestCreatedExecution"]
    wanted = "EXECUTION_FAILED" if name == BACKFILL else "EXECUTION_SUCCEEDED"
    require(job["metadata"]["name"] == name and last["completionStatus"] == wanted,
            "unexpected last execution " + name)
    # No execution limit. An earlier execution can still be active.
    records = read("gcloud", "run", "jobs", "executions", "list", "--job", name,
                   "--region", REGION, "--project", PROJECT,
                   "--format=json(metadata.name,status.completionTime,status.runningCount)")
    require(any(x["metadata"]["name"] == last["name"] for x in records)
            and all(x["status"].get("completionTime") and not x["status"].get("runningCount")
                    for x in records), "unconfirmed drain " + name)
    return last["name"]


def idle(execution):
    query = (f'resource.type="cloud_run_job" AND resource.labels.job_name="{RETAIL}" '
             f'AND resource.labels.location="{REGION}" AND labels."run.googleapis.com/execution_name"="{execution}" '
             'AND textPayload:"retailer_ingest_drain: "')
    rows = cloud("logging", "read", query, "--freshness=15m", "--limit=2")
    require(len(rows) == 1, "missing or ambiguous drain summary")
    summary = json.loads(rows[0]["textPayload"].removeprefix("retailer_ingest_drain: "))
    counts = summary["jobs"]
    require(summary["outcome"] == "idle" and set(counts) <= {"cancelled", "done", "nothing", "held", "failed"}
            and counts["held"] == 43 and counts["failed"] == 34, "queue changed or work pending")
    print("Idle queue confirmed. Preserve 43 held and 34 failed records.")


def main():
    sha = release(os.environ)
    check_worker(sha)
    for name in SCHEDULES:
        target(name, "ENABLED")
    latest = {name: drained(name) for name in SCHEDULES}
    idle(latest[RETAIL])
    for name in SCHEDULES:
        main_head(sha)
        require(drained(name) == latest[name], "execution changed")
        target(name, "ENABLED")
        subprocess.run(["gcloud", "scheduler", "jobs", "pause", name + "-cron",
                        "--location", REGION, "--project", PROJECT, "--quiet"],
                       check=True, timeout=45, stdout=subprocess.DEVNULL)
        target(name, "PAUSED")
        require(drained(name) == latest[name], "concurrent execution")
        print("Verified paused", name)


if __name__ == "__main__":
    main()

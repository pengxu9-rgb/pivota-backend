"""Controller gate for production one-off jobs. ONE source for the laptop and the Cloud Build launcher.

Prints a summary line and then the literal line `GATE_OPEN` (exit 0) only when ALL hold; otherwise prints
`GATE_CLOSED: <reason>` and exits 3. Any API error, timeout, empty or unreadable answer closes the gate.

  - pivota-pg CPU utilization is below 0.20 at every point of the last 5 minutes (Cloud Monitoring), with at
    least 3 finite points spanning at least 2 minutes, no executionErrors, and every page read;
  - no Cloud Run job execution is running, except jobs on the reviewed NON_DB_JOBS list, and only while the jobs
    list shows such a job with its reviewed service account and no route to pivota-pg (non_db_job). Read three
    ways: every job's latest execution, ALL executions (no --limit), and per job for relgraph-sync and
    retailer-ingest-drain. The jobs list must contain those two, and the execution list must not be empty;
  - a running execution older than 60 s (or with no readable start) closes at once; a shorter one (a minute
    cron) is re-read up to 3 times, 25 s apart; the whole gate gives up (CLOSED) after 5 minutes. An
    execution's age is taken at the START of the read that saw it running, not after all reads: the
    ALL-executions read alone takes over a minute in prod, so judging a minute cron seen by the jobs list
    against the time after that read made every short run look long (closed at once, never re-read). A job's
    latest execution that the jobs list shows unfinished, but that a LATER read shows completed (same job,
    same execution name, a completionTime), has ended. Taking the read's START understates an age by up to
    that read's length (the permissive direction), but only for choosing re-read or close: anything running
    in any read still keeps the gate closed.

THERE IS NO CLOCK WINDOW AND NO LOOK-AHEAD. The fixed 05:15-06:15Z and 10:30-11:20Z windows (dropped 2026-12-05,
owner's decision) stood for two daily database jobs; the running-execution reads and the CPU check close on them
while they run. The gate judges only the moment it reads: it promises nothing about a job that starts after it
opens (beyond those two windows it never did).

THE GATE IS NOT A LOCK: two callers can both read OPEN. A launcher that must not overlap another takes its own
lock (the seed batch launcher creates a GCS object with ifGenerationMatch=0).

    python3 scripts/ops/oneoff_gate.py            # gcloud credentials of the caller (laptop or build SA)
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request

PROJECT = "pivota-prod"
REGION = "us-west1"
DATABASE_ID = "pivota-prod:pivota-pg"
CPU_LIMIT = 0.20
LOOKBACK = timedelta(minutes=5)
MIN_CPU_POINTS = 3
MIN_CPU_SPAN = timedelta(minutes=2)  # Cloud SQL samples every 60 s: 3 points span 120 s
MAX_CPU_PAGES = 5
TIMEOUT_SECONDS = 30
DEADLINE_SECONDS = 300
# Jobs that always exist in pivota-prod and are checked execution by execution, as the original gate did.
REQUIRED_JOBS = ("relgraph-sync", "retailer-ingest-drain")
# EVERY Cloud Run job counts as a database job unless it is listed here, by exact name, with a reviewed reason and
# the service account it was reviewed with. A new or unknown job therefore closes the gate. Entries need evidence
# that the job cannot reach pivota-pg. pivota-pg has no public IP, so a job reaches it only through a Cloud SQL
# instance or a VPC route. An entry holds only while the jobs list shows that job with the reviewed service account
# and none of DB_ROUTE_ANNOTATIONS on its template (non_db_job); otherwise its running executions close the gate.
NON_DB_JOBS: dict[str, dict[str, str]] = {
    "pot-ebay-deletion-worker": {
        "service_account": "sa-pot-ebay-worker@pivota-prod.iam.gserviceaccount.com",
        "reason": ("reviewed 2026-12-08: a 3-minute cron that reads and writes Firestore and Cloud Storage only; no "
                   "Cloud SQL instance and no VPC route on the job; its account holds one Firestore role and no "
                   "access to the database URL secret"),
    },
}
DB_ROUTE_ANNOTATIONS = ("run.googleapis.com/cloudsql-instances", "run.googleapis.com/vpc-access-connector",
                        "run.googleapis.com/vpc-access-egress", "run.googleapis.com/network-interfaces")
SHORT_RUN = timedelta(seconds=60)
RUNNING_RETRIES = 3
RUNNING_RETRY_SECONDS = 25


class GateClosed(Exception):
    pass


class ShortRunClosed(GateClosed):
    """Only short database runs are running: the one reason that is re-read instead of closing."""


_TIME = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})\Z")


def parse_time(value) -> datetime | None:
    """RFC 3339 from gcloud / Monitoring, any fraction length, on Python 3.9+. None when unreadable."""
    match = _TIME.fullmatch(str(value or ""))
    if not match:
        return None
    whole, fraction, zone = match.groups()
    text = whole + (("." + (fraction + "000000")[:6]) if fraction else "") + ("+00:00" if zone == "Z" else zone)
    try:
        return datetime.fromisoformat(text).astimezone(timezone.utc)
    except ValueError:
        return None


def gcloud_json(args: list[str], timeout: int = 180):
    try:
        done = subprocess.run(["gcloud", *args, "--project", PROJECT, "--format=json"], capture_output=True, text=True,
                              timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise GateClosed(f"gcloud {' '.join(args[0:3])} failed: {type(error).__name__}") from None
    if done.returncode != 0:
        raise GateClosed(f"gcloud {' '.join(args[0:3])} exited {done.returncode}")
    try:
        return json.loads(done.stdout)
    except ValueError:
        raise GateClosed(f"gcloud {' '.join(args[0:3])} returned unreadable JSON") from None


def access_token() -> str:
    try:
        done = subprocess.run(["gcloud", "auth", "print-access-token"], capture_output=True, text=True,
                              timeout=TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise GateClosed("no access token") from None
    token = done.stdout.strip()
    if done.returncode != 0 or not token:
        raise GateClosed("no access token")
    return token


def cpu_query(now: datetime, page_token: str | None = None) -> str:
    params = {
        "filter": ('metric.type="cloudsql.googleapis.com/database/cpu/utilization" AND '
                   f'resource.labels.database_id="{DATABASE_ID}"'),
        "interval.startTime": (now - LOOKBACK).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "interval.endTime": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if page_token:
        params["pageToken"] = page_token
    return f"https://monitoring.googleapis.com/v3/projects/{PROJECT}/timeSeries?{urllib.parse.urlencode(params)}"


def fetch_cpu_series(now: datetime, token: str) -> list[dict]:
    """Every page of the CPU series; executionErrors or more than MAX_CPU_PAGES pages close the gate."""
    pages, page_token = [], None
    for _ in range(MAX_CPU_PAGES):
        request = urllib.request.Request(cpu_query(now, page_token), headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as reply:
                page = json.loads(reply.read(2_000_000))
        except Exception as error:  # noqa: BLE001 - any failure closes the gate
            raise GateClosed(f"monitoring read failed: {type(error).__name__}") from None
        if not isinstance(page, dict):
            raise GateClosed("monitoring returned an unreadable page")
        if page.get("executionErrors"):
            raise GateClosed("monitoring reported executionErrors")
        pages.append(page)
        page_token = page.get("nextPageToken")
        if not page_token:
            return pages
    raise GateClosed("monitoring answer has too many pages")


def cpu_peak(pages: list[dict]) -> float:
    values, times = [], []
    for page in pages:
        for series in page.get("timeSeries", []):
            for point in series.get("points", []):
                try:
                    value = float(point["value"]["doubleValue"])
                except (KeyError, TypeError, ValueError):
                    raise GateClosed("unreadable CPU point") from None
                if not math.isfinite(value):
                    raise GateClosed("non-finite CPU point")
                values.append(value)
                times.append(parse_time(point.get("interval", {}).get("endTime")))
    # Three rules, each named when it fails. (One message, "too few CPU points (N)", used to stand for all three, so
    # 3 points spanning 2 minutes printed "too few CPU points (3)" with MIN_CPU_POINTS = 3, under the old 3-minute
    # MIN_CPU_SPAN that 3 one-minute samples can never meet.)
    if len(values) < MIN_CPU_POINTS:
        raise GateClosed(f"too few CPU points in the last 5 min ({len(values)}, need {MIN_CPU_POINTS})")
    if None in times:
        raise GateClosed("a CPU point has no readable endTime")
    span = max(times) - min(times)
    if span < MIN_CPU_SPAN:
        raise GateClosed(f"CPU points span {int(span.total_seconds())} s of the last 5 min ({len(values)} points), "
                         f"need {int(MIN_CPU_SPAN.total_seconds())} s")
    return max(values)


# An ExecutionReference (a job's latestCreatedExecution) in one of these states has ended.
ENDED_REFERENCE_STATUSES = frozenset({"EXECUTION_SUCCEEDED", "EXECUTION_FAILED", "EXECUTION_CANCELLED"})


def execution_finished(execution: dict) -> bool:
    """Has this execution ended? A completionTime says so; so does a Completed condition of "False" (failed or
    cancelled, e.g. an image that never imported, which never gets a completionTime), or every task failed or
    cancelled with none running. "Unknown" (in progress) and anything unreadable are NOT finished."""
    status = execution.get("status") or {}
    if status.get("completionTime"):
        return True
    if any(isinstance(c, dict) and c.get("type") == "Completed" and c.get("status") == "False"
           for c in status.get("conditions") or []):
        return True
    tasks = (execution.get("spec") or {}).get("taskCount")
    ended = [status.get("failedCount") or 0, status.get("cancelledCount") or 0]
    return (type(tasks) is int and tasks > 0 and not status.get("runningCount")
            and all(type(n) is int for n in ended) and sum(ended) >= tasks)


def non_db_job(name: str, jobs: dict) -> bool:
    """True only for a NON_DB_JOBS entry whose job the jobs list shows with the reviewed service account and no
    Cloud SQL instance or VPC route on its template. Missing, unreadable or changed: False (a database job)."""
    entry = NON_DB_JOBS.get(name)
    job = jobs.get(name)
    if not isinstance(entry, dict) or not isinstance(job, dict):
        return False
    template = (job.get("spec") or {}).get("template") or {}
    annotations = (template.get("metadata") or {}).get("annotations", {})
    if not isinstance(annotations, dict) or any(key in annotations for key in DB_ROUTE_ANNOTATIONS):
        return False
    task = ((template.get("spec") or {}).get("template") or {}).get("spec") or {}
    return bool(entry.get("service_account")) and task.get("serviceAccountName") == entry["service_account"]


def running_executions(executions: list, jobs: dict, per_job: dict,
                       seen: dict | None = None) -> list[tuple[str, datetime | None, datetime | None]]:
    """(job name, start time, start of the read that saw it running) of every running execution, from the three
    reads. `seen` holds when each read STARTED: "jobs", "executions", and "per_job:<job>"; a missing entry is None,
    which evaluate() replaces with its own `now` (the old behaviour)."""
    seen = seen or {}
    # (job, execution name) of executions that a read AFTER the jobs list shows COMPLETED (a completionTime, the
    # strongest sign; the failed/cancelled rules alone do not clear a reference): that job's latest-execution
    # reference is stale. A per-job row counts only if its job label is that job.
    later = [*executions, *(e for job_name, rows in per_job.items() for e in rows
                            if (e.get("metadata") or {}).get("labels", {}).get("run.googleapis.com/job") == job_name)]
    ended_later = set()
    for e in later:
        metadata = e.get("metadata") or {}
        job_label, exec_name = metadata.get("labels", {}).get("run.googleapis.com/job"), metadata.get("name")
        if job_label and exec_name and parse_time((e.get("status") or {}).get("completionTime")) is not None:
            ended_later.add((job_label, exec_name))
    running = []
    for name, job in jobs.items():
        latest = job.get("status", {}).get("latestCreatedExecution")
        if latest and not latest.get("completionTimestamp") and latest.get("completionStatus") not in ENDED_REFERENCE_STATUSES:
            if latest.get("name") and (name, latest.get("name")) in ended_later:
                continue
            running.append((name, parse_time(latest.get("creationTimestamp")), seen.get("jobs")))
    reads = [(e, seen.get("executions")) for e in executions]
    reads += [(e, seen.get(f"per_job:{job_name}")) for job_name, rows in per_job.items() for e in rows]
    for execution, seen_at in reads:
        status = execution.get("status", {})
        if execution_finished(execution):
            continue
        metadata = execution.get("metadata", {})
        name = metadata.get("labels", {}).get("run.googleapis.com/job", "")
        if not name:
            raise GateClosed("running execution without a job label")
        running.append((name, parse_time(status.get("startTime") or metadata.get("creationTimestamp")), seen_at))
    return [(name, started, seen_at) for name, started, seen_at in running if not non_db_job(name, jobs)]


def evaluate(now: datetime, *, pages: list[dict], executions: list, jobs: dict, per_job: dict,
             seen: dict | None = None) -> str:
    missing = [name for name in REQUIRED_JOBS if name not in jobs]
    if missing:
        raise GateClosed(f"jobs list lacks always-present job(s): {', '.join(missing)}")
    if not executions:
        raise GateClosed("execution list is empty")
    peak = cpu_peak(pages)
    if not peak < CPU_LIMIT:
        raise GateClosed(f"pivota-pg CPU peak {peak} >= {CPU_LIMIT}")
    running = running_executions(executions, jobs, per_job, seen)
    # Age at the start of the read that saw the run (or `now` when that is not known). No start time counts as
    # long-running: fail closed.
    long = sorted({name for name, started, seen_at in running
                   if started is None or (seen_at or now) - started > SHORT_RUN})
    if long:
        raise GateClosed(f"long-running database job execution(s): {', '.join(long)}")
    names = sorted({name for name, _, _ in running})
    if names:
        raise ShortRunClosed(f"{len(names)} database job execution(s) running: {', '.join(names)}")
    return f"cpu_peak_5m={peak} db_job_executions_running=0 utc={now.strftime('%H:%MZ')}"


def check_once(clock=None) -> str:
    clock = clock or (lambda: datetime.now(timezone.utc))
    seen = {"jobs": clock()}
    jobs = {job["metadata"]["name"]: job for job in gcloud_json(["run", "jobs", "list", "--region", REGION])}
    seen["executions"] = clock()
    executions = gcloud_json(["run", "jobs", "executions", "list", "--region", REGION])
    per_job = {}
    for name in REQUIRED_JOBS:
        seen[f"per_job:{name}"] = clock()
        per_job[name] = gcloud_json(["run", "jobs", "executions", "list", "--job", name, "--region", REGION, "--limit", "20"])
    # CPU is read last so its 5-minute window ends as close to the verdict as possible.
    later = clock()
    return evaluate(later, pages=fetch_cpu_series(later, access_token()), executions=executions, jobs=jobs,
                    per_job=per_job, seen=seen)


def main(sleep=None, clock=None, monotonic=None) -> int:
    sleep = sleep or time.sleep
    clock = clock or (lambda: datetime.now(timezone.utc))
    monotonic = monotonic or time.monotonic
    started = monotonic()
    try:
        for attempt in range(RUNNING_RETRIES):
            if monotonic() - started > DEADLINE_SECONDS:
                raise GateClosed("gate deadline passed")
            try:
                summary = check_once(clock)
                break
            except ShortRunClosed:
                if attempt == RUNNING_RETRIES - 1:
                    raise
                sleep(RUNNING_RETRY_SECONDS)
        if monotonic() - started > DEADLINE_SECONDS:
            raise GateClosed("gate deadline passed")
    except GateClosed as closed:
        print(f"GATE_CLOSED: {closed}", flush=True)
        return 3
    except Exception as error:  # noqa: BLE001 - fail closed on anything unexpected
        print(f"GATE_CLOSED: unexpected {type(error).__name__}", flush=True)
        return 3
    print(summary, flush=True)
    print("GATE_OPEN", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

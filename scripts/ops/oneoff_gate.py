"""Controller gate for production one-off jobs. ONE source for the laptop and the Cloud Build launcher.

Prints a summary line and then the literal line `GATE_OPEN` (exit 0) only when ALL hold; otherwise prints
`GATE_CLOSED: <reason>` and exits 3. Any API error, timeout, empty or unreadable answer closes the gate.

  - pivota-pg CPU utilization is below 0.20 at every point of the last 5 minutes (Cloud Monitoring), with at
    least 3 finite points spanning at least 3 minutes, no executionErrors, and every page read;
  - no Cloud Run job execution is running, except jobs on the reviewed NON_DB_JOBS list (empty). Read three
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
    in any read still keeps the gate closed;
  - no database job is about to start: no Cloud Scheduler job in the region that is not PAUSED or DISABLED, and
    whose target is a Cloud Run job not on NON_DB_JOBS, has its next run (scheduleTime) less than 15 minutes
    away. Judged after the reads AND again against the clock after the last read. A trigger that fires at least
    every 15 minutes (a minute cron, a */5 or */10 lane) is left to the running-execution reads above, as its
    short runs are: its next run is always that close, so judging it here would close every read. A trigger that
    can fire with an unreadable scheduleTime closes; so does one that is due soon and whose target is not a
    readable Cloud Run job URL, and so do a failed or empty scheduler list.

There is no clock window. The fixed 05:15-06:15Z and 10:30-11:20Z windows stood for two daily database jobs: the
running-execution reads see them while they run, and the scheduler read sees them before they start.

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
MIN_CPU_SPAN = timedelta(minutes=3)
MAX_CPU_PAGES = 5
TIMEOUT_SECONDS = 30
DEADLINE_SECONDS = 300
# Jobs that always exist in pivota-prod and are checked execution by execution, as the original gate did.
REQUIRED_JOBS = ("relgraph-sync", "retailer-ingest-drain")
# EVERY Cloud Run job counts as a database job unless it is listed here, by exact name, with a reviewed reason.
# A new or unknown job therefore closes the gate. Entries need evidence that the job cannot reach pivota-pg.
NON_DB_JOBS: dict[str, str] = {}
SHORT_RUN = timedelta(seconds=60)
RUNNING_RETRIES = 3
RUNNING_RETRY_SECONDS = 25
# A database job due to start within this much of the verdict closes the gate. 15 minutes = the launchers' longest
# accepted gate age (300 s: arm-deploy + execute + cold start before the one-off's first statement) plus ten
# minutes of the one-off's own first, usually heaviest, minutes. A one-off that runs longer can still overlap a
# later start: the gate promises a clean start, not a clean run (it is not a lock either).
SCHEDULED_LOOKAHEAD = timedelta(minutes=15)
# Scheduler states that never fire. Every other state (ENABLED, UPDATE_FAILED, unspecified, missing) is judged.
IDLE_SCHEDULER_STATES = frozenset({"PAUSED", "DISABLED"})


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
    # 3 points spanning 2 minutes printed "too few CPU points (3)" with MIN_CPU_POINTS = 3.)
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
    return [(name, started, seen_at) for name, started, seen_at in running if name not in NON_DB_JOBS]


# The Cloud Run job a scheduler job's http target runs: the v1 (namespaces) and v2 (projects/locations) run URLs.
_JOB_NAME = r"([a-z](?:[a-z0-9-]{0,61}[a-z0-9])?)"
_RUN_JOB_PATHS = (re.compile(r"/apis/run\.googleapis\.com/v1/namespaces/[^/]+/jobs/" + _JOB_NAME + r":run"),
                  re.compile(r"/v2/projects/[^/]+/locations/[^/]+/jobs/" + _JOB_NAME + r":run"))
_RUN_HOST = re.compile(r"(?:[a-z0-9-]+-)?run\.googleapis\.com")


def scheduled_run_job(trigger: dict) -> str | None:
    """The Cloud Run job a scheduler job runs, read from httpTarget.uri
    (https://<region>-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/<project>/jobs/<name>:run, or the v2
    form). None for anything else: no httpTarget (Pub/Sub, App Engine), a service URL, a query, an odd host."""
    target = trigger.get("httpTarget")
    uri = target.get("uri") if isinstance(target, dict) else None
    if not isinstance(uri, str):
        return None
    try:
        parts = urllib.parse.urlsplit(uri)
        host = parts.hostname or ""
    except ValueError:
        return None
    if parts.scheme != "https" or not _RUN_HOST.fullmatch(host) or parts.query or parts.fragment:
        return None
    for path in _RUN_JOB_PATHS:
        match = path.fullmatch(parts.path)
        if match:
            return match.group(1)
    return None


_CRON_MINUTE_PART = re.compile(r"(\*|\d{1,2}|\d{1,2}-\d{1,2})(?:/(\d{1,2}))?")


def cron_minutes(field: str) -> set[int] | None:
    """The minutes a unix-cron minute field fires at: comma-joined `*`, `a`, `a-b`, `*/n`, `a-b/n`. None for
    anything else (including `a/n`, which cron dialects read differently)."""
    minutes: set[int] = set()
    for part in field.split(","):
        match = _CRON_MINUTE_PART.fullmatch(part)
        if not match:
            return None
        span, step = match.group(1), match.group(2)
        if step is not None and span != "*" and "-" not in span:
            return None
        low, high = (0, 59) if span == "*" else (int(span.split("-")[0]), int(span.split("-")[-1]))
        stride = int(step) if step is not None else 1
        if stride < 1 or not 0 <= low <= high <= 59:
            return None
        minutes.update(range(low, high + 1, stride))
    return minutes


def fires_within_lookahead(trigger: dict) -> bool:
    """Does this trigger, in every hour it is active, fire at least every SCHEDULED_LOOKAHEAD (the widest gap between
    its minutes, around the hour)? Read from the minute field of its 5-field `schedule` only: hours, days and time
    zone say WHEN it is active, not how often. Anything unreadable is False, i.e. judged like a daily job."""
    schedule = trigger.get("schedule")
    fields = schedule.split() if isinstance(schedule, str) else []
    minutes = cron_minutes(fields[0]) if len(fields) == 5 else None
    if not minutes:
        return False
    ordered = sorted(minutes)
    widest = max(b - a for a, b in zip(ordered, ordered[1:] + [ordered[0] + 60]))
    return timedelta(minutes=widest) <= SCHEDULED_LOOKAHEAD


def require_no_database_job_due(triggers: list, now: datetime) -> None:
    """Close when a scheduler job that can fire will start a database job before now + SCHEDULED_LOOKAHEAD. A next
    run already in the past (firing now, or overdue) counts as due."""
    if not isinstance(triggers, list) or not triggers:
        raise GateClosed("scheduler job list is empty")
    due = set()
    for trigger in triggers:
        if not isinstance(trigger, dict):
            raise GateClosed("unreadable scheduler job")
        label = str(trigger.get("name") or "?").rsplit("/", 1)[-1]
        if trigger.get("state") in IDLE_SCHEDULER_STATES:
            continue
        next_run = parse_time(trigger.get("scheduleTime"))
        if next_run is None:
            raise GateClosed(f"scheduler job {label} has no readable scheduleTime")
        if next_run - now >= SCHEDULED_LOOKAHEAD:
            continue
        job_name = scheduled_run_job(trigger)
        if job_name is None:
            raise GateClosed(f"scheduler job {label} is due and its target is not a readable Cloud Run job")
        if job_name in NON_DB_JOBS or fires_within_lookahead(trigger):
            continue
        due.add(f"{job_name} at {next_run.strftime('%H:%MZ')}")
    if due:
        minutes = int(SCHEDULED_LOOKAHEAD.total_seconds() // 60)
        raise GateClosed(f"database job(s) scheduled within {minutes} min: {', '.join(sorted(due))}")


def evaluate(now: datetime, *, pages: list[dict], executions: list, jobs: dict, per_job: dict, triggers: list,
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
    # Before the short-run retry: a job about to start is not something a re-read 25 s later clears.
    require_no_database_job_due(triggers, now)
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
    triggers = gcloud_json(["scheduler", "jobs", "list", "--location", REGION])
    # CPU is read last so its 5-minute window ends as close to the verdict as possible.
    later = clock()
    summary = evaluate(later, pages=fetch_cpu_series(later, access_token()), executions=executions, jobs=jobs,
                       per_job=per_job, triggers=triggers, seen=seen)
    # The very last step: the CPU read can take minutes, so the next runs are judged again on the clock after it.
    require_no_database_job_due(triggers, clock())
    return summary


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

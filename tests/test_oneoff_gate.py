"""The shared production one-off gate opens only on a clean read, and closes on anything else."""

from datetime import datetime, timedelta, timezone
import json
import subprocess
import urllib.parse

import pytest

from scripts.ops import oneoff_gate as gate

QUIET = datetime(2026, 1, 2, 7, 0, tzinfo=timezone.utc)
CRON = "example-db-cron"


def stamp(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def pages(*values, span_minutes=4):
    count = len(values)
    points = [{"value": {"doubleValue": v},
               "interval": {"endTime": stamp(QUIET - timedelta(minutes=span_minutes * i / max(count - 1, 1)))}}
              for i, v in enumerate(values)]
    return [{"timeSeries": [{"points": points}]}]


def job(name, *, latest=None):
    return {"metadata": {"name": name}, "status": {"latestCreatedExecution": latest} if latest else {}}


def execution(job_name, *, done=True, started=None):
    started = started if started is not None else stamp(QUIET - timedelta(seconds=30))
    return {"metadata": {"labels": {"run.googleapis.com/job": job_name}},
            "status": {"completionTime": stamp(QUIET)} if done else {"startTime": started}}


def required_jobs():
    return {name: job(name) for name in gate.REQUIRED_JOBS}


DAILY_DB_JOB = "example-daily-db-job"


def trigger(job_name, *, due_in=timedelta(hours=3), schedule="37 10 * * *", state="ENABLED", uri=None,
            schedule_time=None, now=QUIET):
    """One row of `gcloud scheduler jobs list --location <region> --format=json`, in the shape gcloud prints it."""
    return {
        "attemptDeadline": "1800s",
        "httpTarget": {
            "headers": {"User-Agent": "Google-Cloud-Scheduler"},
            "httpMethod": "POST",
            "oauthToken": {"scope": "https://www.googleapis.com/auth/cloud-platform",
                           "serviceAccountEmail": "invoker@example.iam.gserviceaccount.com"},
            "uri": uri if uri is not None else ("https://us-west1-run.googleapis.com/apis/run.googleapis.com/v1/"
                                                f"namespaces/pivota-prod/jobs/{job_name}:run"),
        },
        "lastAttemptTime": stamp(now - timedelta(hours=20)),
        "name": f"projects/pivota-prod/locations/us-west1/jobs/{job_name}-cron",
        "retryConfig": {"maxBackoffDuration": "3600s", "maxDoublings": 5, "maxRetryDuration": "0s",
                        "minBackoffDuration": "5s"},
        "schedule": schedule,
        "scheduleTime": schedule_time if schedule_time is not None else stamp(now + due_in),
        "state": state,
        "status": {},
        "timeZone": "Etc/UTC",
        "userUpdateTime": "2026-01-01T00:00:00Z",
    }


def quiet_triggers():
    """A daily database job hours away and a minute cron firing in 30 s: nothing due."""
    return [trigger(DAILY_DB_JOB), trigger(CRON, due_in=timedelta(seconds=30), schedule="* * * * *")]


def evaluate(now=QUIET, *, cpu=None, executions=None, jobs=None, per_job=None, triggers=None):
    return gate.evaluate(now, pages=cpu if cpu is not None else pages(0.05, 0.06, 0.07),
                         executions=executions if executions is not None else [execution("example-done")],
                         jobs=jobs if jobs is not None else required_jobs(), per_job=per_job or {},
                         triggers=triggers if triggers is not None else quiet_triggers())


# ------------------------------------------------------------------ no clock window; database jobs about to start

@pytest.mark.parametrize(("hour", "minute"), [(5, 15), (5, 45), (10, 30), (11, 0)])
def test_the_old_clock_windows_no_longer_close(hour, minute):
    now = datetime(2026, 1, 2, hour, minute, tzinfo=timezone.utc)
    assert not hasattr(gate, "CLOSED_WINDOWS_UTC") and not hasattr(gate, "require_outside_window")
    assert evaluate(now, triggers=[trigger(DAILY_DB_JOB, now=now)]).startswith("cpu_peak_5m=")


def test_the_lookahead_is_15_minutes():
    assert gate.SCHEDULED_LOOKAHEAD == timedelta(minutes=15)


@pytest.mark.parametrize("due_in", [timedelta(minutes=14, seconds=59), timedelta(minutes=1), timedelta(0),
                                    -timedelta(seconds=20)])  # in the past: firing now, or overdue
def test_a_database_job_scheduled_within_the_lookahead_closes(due_in):
    with pytest.raises(gate.GateClosed) as caught:
        evaluate(triggers=[*quiet_triggers(), trigger(DAILY_DB_JOB, due_in=due_in)])
    assert not isinstance(caught.value, gate.ShortRunClosed)
    expected = f"database job(s) scheduled within 15 min: {DAILY_DB_JOB} at {(QUIET + due_in).strftime('%H:%MZ')}"
    assert str(caught.value) == expected


@pytest.mark.parametrize("due_in", [timedelta(minutes=15), timedelta(minutes=16), timedelta(hours=23)])
def test_a_database_job_scheduled_beyond_the_lookahead_opens(due_in):
    assert evaluate(triggers=[*quiet_triggers(), trigger(DAILY_DB_JOB, due_in=due_in)]).startswith("cpu_peak_5m=")


@pytest.mark.parametrize("value", [
    "2026-01-02T07:05:00Z",                 # no fraction
    "2026-01-02T07:05:00.123456Z",          # microseconds
    "2026-01-02T07:05:00.123456789Z",       # nanoseconds
    "2026-01-02T08:05:00+01:00",            # an offset
])
def test_every_rfc3339_spelling_of_the_next_run_is_read(value):
    with pytest.raises(gate.GateClosed, match=f"{DAILY_DB_JOB} at 07:05Z"):
        evaluate(triggers=[trigger(DAILY_DB_JOB, schedule_time=value)])


@pytest.mark.parametrize("state", ["PAUSED", "DISABLED"])
def test_a_paused_or_disabled_scheduler_job_is_ignored(state):
    # Even one whose (stale) scheduleTime is due, and one whose target or time is unreadable.
    rows = [trigger(DAILY_DB_JOB, due_in=timedelta(minutes=2), state=state),
            trigger("example-odd", due_in=timedelta(minutes=2), state=state, uri="https://example.com/x"),
            trigger("example-undated", state=state, schedule_time="")]
    assert evaluate(triggers=[*quiet_triggers(), *rows]).startswith("cpu_peak_5m=")


@pytest.mark.parametrize("state", ["UPDATE_FAILED", "STATE_UNSPECIFIED", None, "enabled"])
def test_any_other_state_is_judged_as_able_to_fire(state):
    row = trigger(DAILY_DB_JOB, due_in=timedelta(minutes=2), state=state)
    if state is None:
        row.pop("state")
    with pytest.raises(gate.GateClosed, match=f"scheduled within 15 min: {DAILY_DB_JOB}"):
        evaluate(triggers=[row])


def test_an_allowlisted_no_database_job_scheduled_soon_does_not_close(monkeypatch):
    monkeypatch.setattr(gate, "NON_DB_JOBS", {"example-probe": "reviewed: no database access"})
    assert evaluate(triggers=[*quiet_triggers(), trigger("example-probe", due_in=timedelta(minutes=1))]
                    ).startswith("cpu_peak_5m=")
    # The allowlist is the gate's one list, by exact job name: another job due as soon still closes.
    with pytest.raises(gate.GateClosed, match="example-probe2"):
        evaluate(triggers=[trigger("example-probe2", due_in=timedelta(minutes=1))])


@pytest.mark.parametrize("schedule", ["* * * * *", "*/5 * * * *", "*/10 * * * *", "*/15 * * * *",
                                      "0,10,20,30,40,50 * * * *", "0-59/10 * * * *", "*/5 9-17 * * 1-5"])
def test_crons_firing_at_least_every_15_minutes_are_left_to_the_running_reads(schedule):
    # Their next run is ALWAYS within the lookahead: judging them here would close every read. Their runs are seen
    # by the running-execution reads, as a minute cron's are (short: re-read; long: closed).
    row = trigger(CRON, due_in=timedelta(seconds=40), schedule=schedule)
    assert evaluate(triggers=[trigger(DAILY_DB_JOB), row]).startswith("cpu_peak_5m=")
    with pytest.raises(gate.ShortRunClosed, match=CRON):
        evaluate(triggers=[trigger(DAILY_DB_JOB), row], executions=[execution(CRON, done=False)])


@pytest.mark.parametrize("schedule", ["*/20 * * * *", "0,30 * * * *", "10-20 * * * *", "52 */6 * * *",
                                      "7 0-1,5-23 * * *", "5/15 * * * *", "@hourly", "every 5 minutes", "", None])
def test_slower_or_unreadable_schedules_are_judged_like_a_daily_job(schedule):
    row = trigger(CRON, due_in=timedelta(minutes=3), schedule=schedule)
    if schedule is None:
        row.pop("schedule")
    with pytest.raises(gate.GateClosed, match=f"scheduled within 15 min: {CRON} at "):
        evaluate(triggers=[row])


@pytest.mark.parametrize("uri", [
    "https://us-west1-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/pivota-prod/jobs/x:run",
    "https://run.googleapis.com/v2/projects/pivota-prod/locations/us-west1/jobs/example-v2-job:run",
])
def test_both_run_job_url_forms_name_their_job(uri):
    name = uri.rsplit("/", 1)[-1][:-len(":run")]
    with pytest.raises(gate.GateClosed, match=f"scheduled within 15 min: {name} at "):
        evaluate(triggers=[trigger(DAILY_DB_JOB, due_in=timedelta(minutes=5), uri=uri)])


@pytest.mark.parametrize("target", [
    {"uri": "https://example-service-abc-uw.a.run.app/internal/cron/tick"},      # a service, not a job
    {"uri": "https://us-west1-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/p/jobs/x:run?y=1"},
    {"uri": "http://us-west1-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/p/jobs/x:run"},
    {"uri": "https://run.googleapis.com.example.com/v2/projects/p/locations/r/jobs/x:run"},
    {"uri": "https://us-west1-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/p/jobs/x"},
    {"uri": "https://us-west1-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/p/jobs/Bad_Name:run"},
    {"uri": "https://[bad"},
    {"uri": None}, {}, None,
])
def test_a_due_trigger_whose_target_is_not_a_readable_run_job_closes(target):
    row = trigger(DAILY_DB_JOB, due_in=timedelta(minutes=5))
    if target is None:
        row.pop("httpTarget")                                   # a Pub/Sub or App Engine trigger
        row["pubsubTarget"] = {"topicName": "projects/pivota-prod/topics/example"}
    else:
        row["httpTarget"] = target
    with pytest.raises(gate.GateClosed, match=f"scheduler job {DAILY_DB_JOB}-cron is due and its target is not"):
        evaluate(triggers=[*quiet_triggers(), row])
    # A frequent schedule does not excuse it either: the running reads cannot see what is not a Cloud Run job.
    row["schedule"] = "* * * * *"
    with pytest.raises(gate.GateClosed, match="its target is not a readable Cloud Run job"):
        evaluate(triggers=[row])


@pytest.mark.parametrize("value", ["", "2026-01-02 07:05:00", "soon", 1767337500])
def test_an_unreadable_next_run_closes_even_far_from_due(value):
    row = trigger(DAILY_DB_JOB, schedule_time=value)
    with pytest.raises(gate.GateClosed, match=f"scheduler job {DAILY_DB_JOB}-cron has no readable scheduleTime"):
        evaluate(triggers=[*quiet_triggers(), row])
    row.pop("scheduleTime")
    with pytest.raises(gate.GateClosed, match="has no readable scheduleTime"):
        evaluate(triggers=[row])


@pytest.mark.parametrize(("triggers", "message"), [
    ([], "scheduler job list is empty"), ({}, "scheduler job list is empty"),
    ({"jobs": []}, "scheduler job list is empty"), ([None], "unreadable scheduler job"),
    (["text"], "unreadable scheduler job"),
])
def test_an_empty_or_unreadable_scheduler_list_closes(triggers, message):
    with pytest.raises(gate.GateClosed, match=message):
        evaluate(triggers=triggers)


@pytest.mark.parametrize(("returncode", "stdout", "error"), [
    (1, "[]", None), (0, "not json", None), (0, "", subprocess.TimeoutExpired("gcloud", 1)), (0, "[]", None),
])
def test_a_failed_scheduler_read_closes_through_check_once(monkeypatch, returncode, stdout, error):
    scheduler_reads = []

    def run(argv, **kwargs):
        """The real gcloud_json over a fake gcloud: the run reads answer, the scheduler read fails."""
        if argv[1:4] == ["scheduler", "jobs", "list"]:
            scheduler_reads.append(argv)
            if error:
                raise error
            return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr="")
        rows = list(required_jobs().values()) if argv[1:4] == ["run", "jobs", "list"] else [execution("example-done")]
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(rows), stderr="")

    monkeypatch.setattr(gate.subprocess, "run", run)
    monkeypatch.setattr(gate, "access_token", lambda: "t")
    monkeypatch.setattr(gate, "fetch_cpu_series", lambda now, token: pages(0.01, 0.01, 0.01))
    with pytest.raises(gate.GateClosed, match="gcloud scheduler jobs list|scheduler job list is empty"):
        gate.check_once(lambda: QUIET)
    assert scheduler_reads == [["gcloud", "scheduler", "jobs", "list", "--location", gate.REGION,
                                "--project", gate.PROJECT, "--format=json"]]


def test_a_due_job_closes_before_a_short_run_is_retried():
    """A job about to start is a plain closure: no 25 s re-read."""
    with pytest.raises(gate.GateClosed) as caught:
        evaluate(executions=[execution(CRON, done=False)],
                 triggers=[*quiet_triggers(), trigger(DAILY_DB_JOB, due_in=timedelta(minutes=2))])
    assert not isinstance(caught.value, gate.ShortRunClosed) and "scheduled within" in str(caught.value)


def test_check_once_judges_the_next_runs_again_after_the_slow_cpu_read(monkeypatch):
    """The very last step: a job 15 min 30 s away when the reads end is due once a 60 s CPU read is over."""
    now = {"t": QUIET}
    rows = [trigger(DAILY_DB_JOB, due_in=timedelta(minutes=15, seconds=30))]

    def gcloud(args, timeout=180):
        if args[:3] == ["scheduler", "jobs", "list"]:
            return rows
        return list(required_jobs().values()) if args[:3] == ["run", "jobs", "list"] else [execution("example-done")]

    def slow_cpu(when, token):
        now["t"] += timedelta(seconds=60)
        return pages(0.01, 0.01, 0.01)

    monkeypatch.setattr(gate, "gcloud_json", gcloud)
    monkeypatch.setattr(gate, "access_token", lambda: "t")
    monkeypatch.setattr(gate, "fetch_cpu_series", slow_cpu)
    with pytest.raises(gate.GateClosed, match=f"scheduled within 15 min: {DAILY_DB_JOB}"):
        gate.check_once(lambda: now["t"])
    now["t"] = QUIET
    rows[:] = [trigger(DAILY_DB_JOB, due_in=timedelta(minutes=16, seconds=30))]
    assert gate.check_once(lambda: now["t"]).startswith("cpu_peak_5m=0.01")


def test_main_prints_a_due_job_as_gate_closed(monkeypatch, capsys):
    def once(clock):
        raise gate.GateClosed(f"database job(s) scheduled within 15 min: {DAILY_DB_JOB} at 07:05Z")

    monkeypatch.setattr(gate, "check_once", once)
    assert gate.main(sleep=lambda _: pytest.fail("retried"), clock=lambda: QUIET) == 3
    out = capsys.readouterr().out
    assert out == f"GATE_CLOSED: database job(s) scheduled within 15 min: {DAILY_DB_JOB} at 07:05Z\n"


# ------------------------------------------------------------------ CPU

def test_open_on_quiet_database():
    assert evaluate(cpu=pages(0.05, 0.19, 0.1)).startswith("cpu_peak_5m=0.19 ")


@pytest.mark.parametrize("values", [(0.05, 0.20, 0.1), (0.9, 0.1, 0.1)])
def test_closed_at_or_above_cpu_limit(values):
    with pytest.raises(gate.GateClosed, match="CPU peak"):
        evaluate(cpu=pages(*values))


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), "NaN"])
def test_a_non_finite_point_after_a_valid_one_closes(bad):
    with pytest.raises(gate.GateClosed, match="non-finite"):
        evaluate(cpu=pages(0.05, bad, 0.05))


@pytest.mark.parametrize(("cpu", "message"), [
    ([], "too few CPU points"), (pages(0.05), "too few CPU points"), (pages(0.05, 0.05), "too few CPU points"),
    (pages(0.05, 0.05, 0.05, span_minutes=2), "CPU points span 120 s"),
    ([{"timeSeries": [{"points": [{"value": {}}]}]}], "unreadable CPU point"),
])
def test_too_few_or_unreadable_points_close(cpu, message):
    with pytest.raises(gate.GateClosed, match=message):
        evaluate(cpu=cpu)


def every_minute(count, *, newest_lag=timedelta(minutes=1)):
    """`count` points one minute apart, as Cloud SQL samples cpu/utilization (every 60 s), the newest `newest_lag`
    old."""
    points = [{"value": {"doubleValue": 0.05},
               "interval": {"endTime": stamp(QUIET - newest_lag - timedelta(minutes=i))}} for i in range(count)]
    return [{"timeSeries": [{"points": points}]}]


def test_each_cpu_rule_names_itself_when_it_fails():
    """12-05: "too few CPU points in the last 5 min (3)" was printed with MIN_CPU_POINTS = 3. It was the span rule:
    three one-minute samples span 2 minutes, under MIN_CPU_SPAN (3 min). Not an off-by-one in the count."""
    assert gate.MIN_CPU_POINTS == 3 and gate.MIN_CPU_SPAN == timedelta(minutes=3)
    with pytest.raises(gate.GateClosed) as caught:
        evaluate(cpu=every_minute(3))
    assert str(caught.value) == "CPU points span 120 s of the last 5 min (3 points), need 180 s"
    with pytest.raises(gate.GateClosed) as caught:
        evaluate(cpu=every_minute(2))
    assert str(caught.value) == "too few CPU points in the last 5 min (2, need 3)"
    undated = every_minute(4)
    undated[0]["timeSeries"][0]["points"][1]["interval"] = {}
    with pytest.raises(gate.GateClosed) as caught:
        evaluate(cpu=undated)
    assert str(caught.value) == "a CPU point has no readable endTime"
    # Four one-minute samples span 3 minutes: the least that opens.
    assert evaluate(cpu=every_minute(4)).startswith("cpu_peak_5m=0.05 ")


def test_cpu_points_on_two_pages_are_all_read():
    first, second = pages(0.05, 0.05, 0.05)[0], {"timeSeries": [{"points": [
        {"value": {"doubleValue": 0.5}, "interval": {"endTime": stamp(QUIET)}}]}]}
    with pytest.raises(gate.GateClosed, match="CPU peak 0.5"):
        evaluate(cpu=[first, second])


class Reply:
    def __init__(self, body):
        self.body = json.dumps(body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, limit):
        return self.body


def test_cpu_query_names_the_database_metric_and_5_minute_window(monkeypatch):
    seen = []
    monkeypatch.setattr(gate.urllib.request, "urlopen", lambda request, timeout: seen.append(request) or Reply({}))
    gate.fetch_cpu_series(QUIET, "token")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(seen[0].full_url).query)
    assert seen[0].full_url.startswith("https://monitoring.googleapis.com/v3/projects/pivota-prod/timeSeries?")
    assert query["filter"] == ['metric.type="cloudsql.googleapis.com/database/cpu/utilization" AND '
                               'resource.labels.database_id="pivota-prod:pivota-pg"']
    assert query["interval.startTime"] == ["2026-01-02T06:55:00Z"] and query["interval.endTime"] == ["2026-01-02T07:00:00Z"]
    assert seen[0].headers["Authorization"] == "Bearer token"


def test_cpu_pages_are_followed_and_errors_close(monkeypatch):
    replies = iter([Reply({"timeSeries": [], "nextPageToken": "next"}), Reply({"timeSeries": []})])
    seen = []
    monkeypatch.setattr(gate.urllib.request, "urlopen", lambda request, timeout: seen.append(request) or next(replies))
    assert len(gate.fetch_cpu_series(QUIET, "t")) == 2
    assert urllib.parse.parse_qs(urllib.parse.urlsplit(seen[1].full_url).query)["pageToken"] == ["next"]
    monkeypatch.setattr(gate.urllib.request, "urlopen", lambda request, timeout: Reply({"executionErrors": [{"code": 3}]}))
    with pytest.raises(gate.GateClosed, match="executionErrors"):
        gate.fetch_cpu_series(QUIET, "t")
    monkeypatch.setattr(gate.urllib.request, "urlopen", lambda request, timeout: Reply({"nextPageToken": "again"}))
    with pytest.raises(gate.GateClosed, match="too many pages"):
        gate.fetch_cpu_series(QUIET, "t")


def test_monitoring_failure_closes(monkeypatch):
    def urlopen(*_args, **_kwargs):
        raise OSError("network")

    monkeypatch.setattr(gate.urllib.request, "urlopen", urlopen)
    with pytest.raises(gate.GateClosed, match="monitoring read failed"):
        gate.fetch_cpu_series(QUIET, "token")


# ------------------------------------------------------------------ jobs and executions

@pytest.mark.parametrize("name", [CRON, "example-oneoff-1", gate.REQUIRED_JOBS[0]])
def test_any_running_job_closes_by_default(name):
    with pytest.raises(gate.ShortRunClosed, match=f"running: {name}"):
        evaluate(executions=[execution(name, done=False)])
    jobs = {**required_jobs(), name: job(name, latest={"name": name + "-x",
                                                       "creationTimestamp": stamp(QUIET - timedelta(seconds=10))})}
    with pytest.raises(gate.ShortRunClosed, match=name):
        evaluate(jobs=jobs)


@pytest.mark.parametrize("required", gate.REQUIRED_JOBS)
def test_a_running_required_job_seen_only_by_its_own_listing_closes(required):
    # An old long run that is neither its job's latest execution nor in the global list.
    old = execution(required, done=False, started=stamp(QUIET - timedelta(hours=3)))
    with pytest.raises(gate.GateClosed, match=f"long-running database job execution\\(s\\): {required}"):
        evaluate(per_job={required: [old]})


@pytest.mark.parametrize("started", [stamp(QUIET - timedelta(seconds=61)), "", "not a time"])
def test_long_or_undated_run_is_long_running_and_not_retryable(started):
    row = execution(CRON, done=False)
    row["status"]["startTime"] = started
    with pytest.raises(gate.GateClosed, match="long-running") as caught:
        evaluate(executions=[row])
    assert not isinstance(caught.value, gate.ShortRunClosed)


def failed_import(job_name, **status):
    """An execution whose image never imported: Completed=False, no completionTime (seen in prod since August)."""
    row = execution(job_name, done=False, started=stamp(QUIET - timedelta(days=80)))
    row["status"].update(conditions=[{"type": "Completed", "status": "False", "reason": "ContainerImageImportFailed"}],
                         **status)
    return row


@pytest.mark.parametrize("where", ["global", "per_job"])
def test_a_failed_or_cancelled_execution_without_a_completion_time_is_finished(where):
    row = failed_import(CRON)
    if where == "global":
        assert evaluate(executions=[execution("example-done"), row]).startswith("cpu_peak_5m=")
    else:
        assert evaluate(per_job={gate.REQUIRED_JOBS[0]: [row]}).startswith("cpu_peak_5m=")


def test_every_task_failed_or_cancelled_and_none_running_is_finished():
    row = execution(CRON, done=False, started=stamp(QUIET - timedelta(days=3)))
    row["spec"] = {"taskCount": 2}
    row["status"].update(failedCount=1, cancelledCount=1)
    assert evaluate(executions=[execution("example-done"), row]).startswith("cpu_peak_5m=")
    row["status"]["runningCount"] = 1                       # one task still running: not finished
    with pytest.raises(gate.GateClosed, match="long-running"):
        evaluate(executions=[row])
    row["status"].update(runningCount=0, cancelledCount=0)  # one of two tasks ended: not finished
    with pytest.raises(gate.GateClosed, match="long-running"):
        evaluate(executions=[row])


@pytest.mark.parametrize("conditions", [
    [{"type": "Completed", "status": "Unknown"}],
    [{"type": "Ready", "status": "False"}],                 # not the Completed condition
    [{"type": "Completed", "status": "false"}],             # not the exact API value
    "unreadable",
])
def test_an_in_progress_or_unreadable_execution_older_than_60_s_still_closes(conditions):
    row = execution(CRON, done=False, started=stamp(QUIET - timedelta(seconds=61)))
    row["status"]["conditions"] = conditions
    with pytest.raises(gate.GateClosed, match="long-running"):
        evaluate(executions=[row])


@pytest.mark.parametrize(("completion_status", "closes"), [
    ("EXECUTION_FAILED", False), ("EXECUTION_CANCELLED", False), ("EXECUTION_SUCCEEDED", False),
    ("EXECUTION_RUNNING", True), ("EXECUTION_PENDING", True), (None, True)])
def test_a_jobs_latest_execution_that_ended_without_a_timestamp_is_finished(completion_status, closes):
    latest = {"name": CRON + "-x", "creationTimestamp": stamp(QUIET - timedelta(days=80))}
    if completion_status:
        latest["completionStatus"] = completion_status
    jobs = {**required_jobs(), CRON: job(CRON, latest=latest)}
    if closes:
        with pytest.raises(gate.GateClosed, match=f"long-running database job execution\\(s\\): {CRON}"):
            evaluate(jobs=jobs)
    else:
        assert evaluate(jobs=jobs).startswith("cpu_peak_5m=")


def test_listed_non_db_job_does_not_close(monkeypatch):
    monkeypatch.setattr(gate, "NON_DB_JOBS", {"example-probe": "reviewed: no database access"})
    evaluate(executions=[execution("example-done"), execution("example-probe", done=False, started="")])


def test_reviewed_non_db_list_is_empty():
    assert gate.NON_DB_JOBS == {}


@pytest.mark.parametrize(("jobs", "executions", "message"), [
    ({}, [execution("example-done")], "lacks always-present"),
    ({gate.REQUIRED_JOBS[0]: job(gate.REQUIRED_JOBS[0])}, [execution("example-done")], "lacks always-present"),
    (None, [], "execution list is empty"),
])
def test_empty_answers_close(jobs, executions, message):
    with pytest.raises(gate.GateClosed, match=message):
        evaluate(jobs=jobs, executions=executions)


def test_unlabelled_running_execution_closes():
    with pytest.raises(gate.GateClosed, match="without a job label"):
        evaluate(executions=[{"metadata": {}, "status": {}}])


def test_check_once_reads_all_executions_and_each_required_job(monkeypatch):
    calls = []

    def gcloud(args, timeout=180):
        calls.append(args)
        if args[:3] == ["run", "jobs", "list"]:
            return list(required_jobs().values())
        if args[:3] == ["scheduler", "jobs", "list"]:
            return quiet_triggers()
        return [execution("example-done")]

    monkeypatch.setattr(gate, "gcloud_json", gcloud)
    monkeypatch.setattr(gate, "access_token", lambda: "t")
    monkeypatch.setattr(gate, "fetch_cpu_series", lambda now, token: pages(0.01, 0.01, 0.01))
    assert gate.check_once(lambda: QUIET).startswith("cpu_peak_5m=0.01")
    every = [a for a in calls if a[:4] == ["run", "jobs", "executions", "list"] and "--job" not in a]
    assert every == [["run", "jobs", "executions", "list", "--region", gate.REGION]]
    per_job = sorted(a[a.index("--job") + 1] for a in calls if "--job" in a)
    assert per_job == sorted(gate.REQUIRED_JOBS)
    assert [a for a in calls if a[0] == "scheduler"] == [["scheduler", "jobs", "list", "--location", gate.REGION]]


@pytest.mark.parametrize(("value", "expected"), [
    ("2026-01-02T07:00:00Z", datetime(2026, 1, 2, 7, 0, tzinfo=timezone.utc)),
    ("2026-01-02T07:00:00.123456789Z", datetime(2026, 1, 2, 7, 0, 0, 123456, tzinfo=timezone.utc)),
    ("2026-01-02T07:00:00.5+01:00", datetime(2026, 1, 2, 6, 0, 0, 500000, tzinfo=timezone.utc)),
    ("2026-01-02 07:00:00", None), ("", None), (None, None), ("2026-13-02T07:00:00Z", None),
])
def test_timestamps_parse_any_fraction_or_fail_closed(value, expected):
    assert gate.parse_time(value) == expected


# ------------------------------------------------------------------ main: retries, deadline, output

def test_main_prints_gate_open_last_and_exits_zero(monkeypatch, capsys):
    monkeypatch.setattr(gate, "check_once", lambda clock: "summary line")
    assert gate.main(clock=lambda: QUIET) == 0
    assert capsys.readouterr().out.splitlines() == ["summary line", "GATE_OPEN"]


def test_main_retries_only_a_short_run_then_opens(monkeypatch, capsys):
    answers = iter([gate.ShortRunClosed("1 database job execution(s) running: cron"), "summary"])

    def once(clock):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(gate, "check_once", once)
    sleeps = []
    assert gate.main(sleep=sleeps.append, clock=lambda: QUIET) == 0
    assert sleeps == [gate.RUNNING_RETRY_SECONDS]
    assert capsys.readouterr().out.splitlines() == ["summary", "GATE_OPEN"]


def test_main_closes_after_the_last_short_run_retry(monkeypatch, capsys):
    calls, sleeps = [], []

    def once(clock):
        calls.append(1)
        raise gate.ShortRunClosed("1 database job execution(s) running: cron")

    monkeypatch.setattr(gate, "check_once", once)
    assert gate.main(sleep=sleeps.append, clock=lambda: QUIET) == 3
    assert len(calls) == gate.RUNNING_RETRIES and len(sleeps) == gate.RUNNING_RETRIES - 1
    assert capsys.readouterr().out.startswith("GATE_CLOSED: 1 database job")


@pytest.mark.parametrize("reason", [
    "pivota-pg CPU peak 0.5 >= 0.2",
    # The old message text, raised as a plain GateClosed: retry is chosen by type, never by text.
    "1 database job execution(s) running: cron",
])
def test_main_does_not_retry_other_closures(monkeypatch, capsys, reason):
    calls = []

    def once(clock):
        calls.append(1)
        raise gate.GateClosed(reason)

    monkeypatch.setattr(gate, "check_once", once)
    assert gate.main(sleep=lambda _: None, clock=lambda: QUIET) == 3
    out = capsys.readouterr().out
    assert calls == [1] and "GATE_OPEN" not in out.splitlines() and out.startswith("GATE_CLOSED: ")


def test_main_closes_after_its_deadline(monkeypatch, capsys):
    assert gate.DEADLINE_SECONDS == 300
    ticks = iter([0, 0, 301])
    monkeypatch.setattr(gate, "check_once", lambda clock: "summary")
    assert gate.main(clock=lambda: QUIET, monotonic=lambda: next(ticks)) == 3
    assert capsys.readouterr().out == "GATE_CLOSED: gate deadline passed\n"


def test_main_closes_on_unexpected_error(monkeypatch, capsys):
    monkeypatch.setattr(gate, "check_once", lambda clock: {}["boom"])
    assert gate.main(clock=lambda: QUIET) == 3
    assert capsys.readouterr().out == "GATE_CLOSED: unexpected KeyError\n"


@pytest.mark.parametrize(("returncode", "stdout", "error"), [
    (1, "[]", None), (0, "not json", None), (0, "", subprocess.TimeoutExpired("gcloud", 1)),
])
def test_gcloud_failures_close(monkeypatch, returncode, stdout, error):
    def run(*_args, **_kwargs):
        if error:
            raise error
        return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr="")

    monkeypatch.setattr(gate.subprocess, "run", run)
    with pytest.raises(gate.GateClosed):
        gate.gcloud_json(["run", "jobs", "list"])


@pytest.mark.parametrize(("returncode", "stdout"), [(1, "ya29.token\n"), (0, "  \n")])
def test_token_failures_close_even_with_output(monkeypatch, returncode, stdout):
    monkeypatch.setattr(gate.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=""))
    with pytest.raises(gate.GateClosed, match="no access token"):
        gate.access_token()


# ------------------------------------------------------------------ age at the read that saw the run (12-04)
# Prod's ALL-executions read takes ~77 s. Judged against the time AFTER every read, a minute cron that the jobs
# list (read first) saw running looked older than 60 s, so the gate closed at once as "long-running" instead of
# re-reading. The age is now taken at the START of the read that saw the run.

SLOW_READ = timedelta(seconds=80)


def named(row, name):
    row.setdefault("metadata", {})["name"] = name
    return row


def test_a_short_run_seen_by_the_jobs_list_is_short_even_after_a_slow_read():
    jobs_read = QUIET - SLOW_READ
    latest = {"name": CRON + "-x", "creationTimestamp": stamp(jobs_read - timedelta(seconds=10))}
    jobs = {**required_jobs(), CRON: job(CRON, latest=latest)}
    # Without the read times (the old behaviour) the same run is 90 s old at `now`: long-running.
    with pytest.raises(gate.GateClosed, match="long-running") as caught:
        evaluate(jobs=jobs)
    assert not isinstance(caught.value, gate.ShortRunClosed)
    # With them it is 10 s old at the read that saw it: a short run, re-read (and still CLOSED).
    with pytest.raises(gate.ShortRunClosed, match=CRON):
        gate.evaluate(QUIET, pages=pages(0.05, 0.06, 0.07), executions=[execution("example-done")], jobs=jobs,
                      per_job={}, seen={"jobs": jobs_read, "executions": QUIET}, triggers=quiet_triggers())


def test_a_run_long_at_the_read_that_saw_it_still_closes_at_once():
    jobs_read = QUIET - SLOW_READ
    latest = {"name": CRON + "-x", "creationTimestamp": stamp(jobs_read - timedelta(seconds=61))}
    jobs = {**required_jobs(), CRON: job(CRON, latest=latest)}
    with pytest.raises(gate.GateClosed, match="long-running") as caught:
        gate.evaluate(QUIET, pages=pages(0.05, 0.06, 0.07), executions=[execution("example-done")], jobs=jobs,
                      per_job={}, seen={"jobs": jobs_read, "executions": QUIET}, triggers=quiet_triggers())
    assert not isinstance(caught.value, gate.ShortRunClosed)


@pytest.mark.parametrize("where", ["executions", "per_job"])
def test_each_read_ages_its_own_rows(where):
    read = QUIET - SLOW_READ
    row = execution(CRON, done=False, started=stamp(read - timedelta(seconds=20)))
    kwargs = {"executions": [execution("example-done")], "per_job": {}}
    if where == "executions":
        kwargs["executions"] = [execution("example-done"), row]
        seen = {"jobs": read, "executions": read}
    else:
        kwargs["per_job"] = {gate.REQUIRED_JOBS[0]: [row]}
        seen = {"jobs": read, "executions": QUIET, f"per_job:{gate.REQUIRED_JOBS[0]}": read}
    with pytest.raises(gate.ShortRunClosed):
        gate.evaluate(QUIET, pages=pages(0.05, 0.06, 0.07), jobs=required_jobs(), seen=seen,
                      triggers=quiet_triggers(), **kwargs)
    # The same row aged at another read's time (here `now`) is long: each read's own time is what counts.
    with pytest.raises(gate.GateClosed, match="long-running"):
        gate.evaluate(QUIET, pages=pages(0.05, 0.06, 0.07), jobs=required_jobs(), seen={},
                      triggers=quiet_triggers(), **kwargs)


@pytest.mark.parametrize("later_read", ["executions", "per_job"])
def test_a_latest_execution_a_later_read_shows_finished_has_ended(later_read):
    owner = CRON if later_read == "executions" else gate.REQUIRED_JOBS[0]
    latest = {"name": owner + "-x", "creationTimestamp": stamp(QUIET - timedelta(seconds=90))}
    jobs = {**required_jobs(), owner: job(owner, latest=latest)}
    done = named(execution(owner), owner + "-x")
    if later_read == "executions":
        assert evaluate(jobs=jobs, executions=[execution("example-done"), done]).startswith("cpu_peak_5m=")
    else:  # the job's OWN per-job list
        assert evaluate(jobs=jobs, per_job={owner: [done]}).startswith("cpu_peak_5m=")


@pytest.mark.parametrize("other", ["still running", "another name", "no name"])
def test_a_latest_execution_not_shown_finished_by_name_still_counts(other):
    latest = {"name": CRON + "-x", "creationTimestamp": stamp(QUIET - timedelta(seconds=90))}
    if other == "no name":
        latest.pop("name")
        row = named(execution(CRON), "")
    elif other == "another name":
        row = named(execution(CRON), CRON + "-y")
    else:
        row = named(execution(CRON, done=False, started=stamp(QUIET - timedelta(seconds=90))), CRON + "-x")
    jobs = {**required_jobs(), CRON: job(CRON, latest=latest)}
    with pytest.raises(gate.GateClosed, match=f"long-running database job execution\\(s\\): {CRON}"):
        evaluate(jobs=jobs, executions=[execution("example-done"), row])


def test_check_once_records_when_each_read_started(monkeypatch):
    """Each read's time is taken BEFORE it runs: the fake reads move the clock on, as prod's slow reads do."""
    now = {"t": QUIET - timedelta(seconds=300)}
    took = {"jobs": 3, "executions": 77, "per_job": 2, "scheduler": 4}
    seen_by_evaluate = {}

    def fake_evaluate(when, *, pages, executions, jobs, per_job, triggers, seen=None):
        seen_by_evaluate.update(now=when, seen=dict(seen))
        return "summary"

    def gcloud(args, timeout=180):
        kind = ("jobs" if args[:3] == ["run", "jobs", "list"] else "scheduler" if args[0] == "scheduler"
                else "per_job" if "--job" in args else "executions")
        now["t"] += timedelta(seconds=took[kind])
        if kind == "scheduler":
            return [trigger(DAILY_DB_JOB, now=now["t"])]
        return list(required_jobs().values()) if kind == "jobs" else [execution("example-done")]

    monkeypatch.setattr(gate, "gcloud_json", gcloud)
    monkeypatch.setattr(gate, "access_token", lambda: "t")
    monkeypatch.setattr(gate, "fetch_cpu_series", lambda when, token: pages(0.01, 0.01, 0.01))
    monkeypatch.setattr(gate, "evaluate", fake_evaluate)
    start = now["t"]
    assert gate.check_once(lambda: now["t"]) == "summary"
    s = lambda seconds: start + timedelta(seconds=seconds)
    assert seen_by_evaluate == {"now": s(3 + 77 + 2 + 2 + 4), "seen": {
        "jobs": s(0), "executions": s(3),
        f"per_job:{gate.REQUIRED_JOBS[0]}": s(3 + 77), f"per_job:{gate.REQUIRED_JOBS[1]}": s(3 + 77 + 2)}}


def stale_reference_jobs():
    latest = {"name": CRON + "-x", "creationTimestamp": stamp(QUIET - timedelta(seconds=90))}
    return {**required_jobs(), CRON: job(CRON, latest=latest)}


@pytest.mark.parametrize("where", ["executions", "per_job of another job", "per_job, foreign label"])
def test_a_finished_row_of_another_job_does_not_clear_a_reference(where):
    other = named(execution("other-job"), CRON + "-x")  # same execution name, another job's label
    if where == "executions":
        kwargs = {"executions": [execution("example-done"), other]}
    elif where == "per_job of another job":
        kwargs = {"per_job": {gate.REQUIRED_JOBS[0]: [named(execution(gate.REQUIRED_JOBS[0]), CRON + "-x")]}}
    else:  # a row with CRON's label inside another job's per-job list does not count either
        kwargs = {"per_job": {gate.REQUIRED_JOBS[0]: [named(execution(CRON), CRON + "-x")]}}
    with pytest.raises(gate.GateClosed, match=f"long-running database job execution\\(s\\): {CRON}"):
        evaluate(jobs=stale_reference_jobs(), **kwargs)


@pytest.mark.parametrize("rule", ["all tasks failed", "Completed=False"])
def test_a_row_finished_only_by_the_failed_rules_does_not_clear_a_reference(rule):
    row = named(execution(CRON, done=False, started=stamp(QUIET - timedelta(seconds=90))), CRON + "-x")
    if rule == "all tasks failed":
        row["spec"] = {"taskCount": 1}
        row["status"]["failedCount"] = 1
    else:
        row["status"]["conditions"] = [{"type": "Completed", "status": "False"}]
    assert gate.execution_finished(row)  # the row itself counts as ended...
    with pytest.raises(gate.GateClosed, match=f"long-running database job execution\\(s\\): {CRON}"):
        evaluate(jobs=stale_reference_jobs(), executions=[execution("example-done"), row])  # ...the reference stays


@pytest.mark.parametrize("value", ["garbage", True, {"a": 1}, "2026-01-02 07:00:00"])
def test_an_unreadable_completion_time_does_not_clear_a_reference(value):
    row = named(execution(CRON), CRON + "-x")
    row["status"]["completionTime"] = value
    with pytest.raises(gate.GateClosed, match=f"long-running database job execution\\(s\\): {CRON}"):
        evaluate(jobs=stale_reference_jobs(), executions=[execution("example-done"), row])

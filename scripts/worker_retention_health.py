"""Validate the controller's read-only worker responses without any network access.

The private probe gets its endpoint from the live worker service. Keep all
transport and authentication outside the repository. Only a successful
validation can produce the marker consumed by the pause workflow.
"""
from datetime import datetime, timezone


BASE = "d59c5a53f6e8ba381601c1b2532f2cd4183b13aa"
REVISION = "worker-01084-29c"
SLOT = datetime(2026, 12, 30, 11, 12, tzinfo=timezone.utc)
MARKER = f"worker_deal_retention verified {REVISION} {BASE} slot=20261230T1112Z"


def validate(build, health):
    run = health["runs"]["worker_deal_retention"]
    start = datetime.fromisoformat(run["last_started_at"])
    end = datetime.fromisoformat(run["last_finished_at"])
    if not (
        (build.get("full_sha") or build.get("commit_sha")) == BASE
        and health["state_name"] == "RUNNING" and health["worker_enabled"] is True
        and not health["boot_error"] and "worker_deal_retention" not in health["stalled"]
        and run["last_outcome"] == "ok" and run["last_error_type"] is None
        and run["runs_ok"] == run["runs_started"] == 1 and run["running"] == 0
        and run["runs_failed"] == run["runs_deadline_exceeded"] == run["runs_cancelled"] == 0
        and run["zombies_alive"] == 0 and SLOT <= start <= end < SLOT.replace(hour=12)
        and (end - start).total_seconds() < 600
    ):
        raise ValueError("Missing successful cleanup in reviewed window")
    return MARKER

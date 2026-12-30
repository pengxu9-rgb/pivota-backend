"""Read-only body for the controller's temporary, credential-free VPC health probe."""
import json
import sys
import urllib.request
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


def inspect(url):
    if url != "https://worker-gpx4jyrubq-uw.a.run.app":
        raise ValueError("Unexpected worker URL")
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    opener = urllib.request.build_opener(NoRedirect)
    identity = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity"
    req = urllib.request.Request(identity + "?audience=" + url, headers={"Metadata-Flavor": "Google"})
    token = opener.open(req, timeout=20).read().decode()

    def get(path):
        request = urllib.request.Request(url + path, headers={"Authorization": "Bearer " + token})
        return json.load(opener.open(request, timeout=20))

    return validate(get("/__build"), get("/__scheduler_health"))


if __name__ == "__main__":
    print(inspect(sys.argv[1]), flush=True)

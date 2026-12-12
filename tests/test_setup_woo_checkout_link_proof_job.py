"""`infra/gcp/setup_woo_checkout_link_proof_job.sh`: one job on the crawl subnet, dark unless `--enable` is typed
on THIS run, the store list passed whole, the job's own module and budget. The REAL script is driven through its
`GCLOUD` injection point against a fake that logs one argument per field. Nothing here reaches Google Cloud.
"""

from __future__ import annotations

import os
import subprocess
import textwrap
from pathlib import Path
from typing import Dict, List

import pytest

import jobs.woo_checkout_link_proof as job

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "infra" / "gcp" / "setup_woo_checkout_link_proof_job.sh"
TAG = "c" * 40
STORES = "shop-a.example,www.shop-b.example"

FAKE = textwrap.dedent("""\
    #!/usr/bin/env bash
    printf '%s\\x1f' "$@" >> "$GCLOUD_LOG"; printf '\\n' >> "$GCLOUD_LOG"
    case "$1 $2 $3" in
      "run jobs describe") if [ "${DESCRIBE_FLAKY:-0}" = 1 ]; then
                             echo "ERROR: (gcloud.run.jobs.describe) There was a problem refreshing your current auth tokens" >&2
                             exit 1
                           fi
                           # gcloud's own wording for a missing job (lib/surface/run/jobs/describe.py)
                           [ "${JOB_EXISTS:-0}" = 1 ] || { echo "ERROR: (gcloud.run.jobs.describe) Cannot find job [${NOT_FOUND_NAME:-$4}]." >&2; exit 1; }
                           printf '%s' "$JOB_JSON"
                           exit 0 ;;
      "secrets describe WEB_BOT_AUTH_PRIVATE_KEY") [ "${SECRET_EXISTS:-1}" = 1 ] && exit 0 || exit 1 ;;
      "secrets get-iam-policy WEB_BOT_AUTH_PRIVATE_KEY") printf '%s' "$IAM_JSON"; exit 0 ;;
      "scheduler jobs describe") [ "${TRIGGER_EXISTS:-0}" = 1 ] && exit 0 || exit 1 ;;
      "compute networks subnets") [ "${SUBNET_EXISTS:-1}" = 1 ] && exit 0 || exit 1 ;;
      "scheduler jobs resume") [ "${RESUME_FAILS:-0}" = 1 ] && exit 1 || exit 0 ;;
    esac
    exit 0
    """)


def drive(tmp_path: Path, *args: str, **env: str):
    fake = tmp_path / "gcloud"
    fake.write_text(FAKE)
    fake.chmod(0o755)
    log = tmp_path / "log"
    log.write_text("")
    full = {"PATH": os.environ["PATH"], "GCLOUD": str(fake), "GCLOUD_LOG": str(log),
            "JOB_JSON": '{"spec":{"template":{"spec":{"template":{"spec":{"containers":[{"env":[]}]}}}}}}',
            "IAM_JSON": "{}", **env}
    proc = subprocess.run(["bash", str(SCRIPT), *args], env=full, capture_output=True, text=True, timeout=60)
    calls = [line.split("\x1f")[:-1] for line in log.read_text().splitlines() if line]
    return proc, calls


def flags(call: List[str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for i, part in enumerate(call):
        if part.startswith("--"):
            if "=" in part:
                k, v = part.split("=", 1)
                out[k] = v
            elif i + 1 < len(call) and not call[i + 1].startswith("--"):
                out[part] = call[i + 1]
            else:
                out[part] = ""
    return out


def job_call(calls):
    [call] = [c for c in calls if c[:2] == ["run", "jobs"] and c[2] in ("create", "update")]
    return call


def env_of(call) -> Dict[str, str]:
    raw = flags(call)["--set-env-vars"]
    assert raw.startswith("^;^")
    return dict(item.split("=", 1) for item in raw[3:].split(";"))


def test_dark_by_default_on_the_crawl_subnet_with_no_retry(tmp_path):
    proc, calls = drive(tmp_path, "prod", TAG, STORES)
    assert proc.returncode == 0, proc.stderr
    call = job_call(calls)
    f = flags(call)
    assert call[2] == "create" and call[3] == "woo-checkout-link-proof"
    assert (f["--subnet"], f["--vpc-egress"], f["--max-retries"], f["--task-timeout"]) == (
        "pivota-crawl", "all-traffic", "0", "1800s")
    assert f["--image"].endswith(f"/pivota/backend:{TAG}")
    assert f["--args"] == "-m,jobs.woo_checkout_link_proof,--budget-seconds,1200"
    env = env_of(call)
    assert env[job.GATE_ENV] == "false" and env[job.MERCHANTS_ENV] == STORES
    assert env["PIVOTA_ENV"] == "production"
    assert ["scheduler", "jobs", "pause", "woo-checkout-link-proof-cron"] == [
        c for c in calls if c[:3] == ["scheduler", "jobs", "pause"]][0][:4]
    assert not [c for c in calls if c[:3] == ["scheduler", "jobs", "resume"]]
    assert "DARK" in proc.stdout


def test_armed_only_by_the_flag(tmp_path):
    proc, calls = drive(tmp_path, "staging", TAG, STORES, "--enable", JOB_EXISTS="1", TRIGGER_EXISTS="1")
    assert proc.returncode == 0, proc.stderr
    assert job_call(calls)[2] == "update" and env_of(job_call(calls))[job.GATE_ENV] == "true"
    assert [c for c in calls if c[:3] == ["scheduler", "jobs", "resume"]]
    assert not [c for c in calls if c[:3] == ["scheduler", "jobs", "pause"]]


def test_the_store_list_the_script_passes_is_the_one_the_job_reads(tmp_path):
    _, calls = drive(tmp_path, "prod", TAG, STORES)
    assert job.store_hosts(env_of(job_call(calls))) == ["shop-a.example", "shop-b.example"]


def test_the_schedule_and_budget_fit_the_proof_window_and_the_job():
    text = SCRIPT.read_text()
    assert 'SCHEDULE="23 4 * * *"' in text and job.DEFAULT_BUDGET_S == 1200
    from routes.agent_commerce_woo_cart import PROOF_MAX_AGE

    assert PROOF_MAX_AGE.total_seconds() >= 2 * 24 * 3600  # daily runs: one missed day of margin


@pytest.mark.parametrize("args", [
    ("dev", TAG, STORES), ("prod", "", STORES), ("prod", TAG, ""), ("prod", TAG, "Shop.example"),
    ("prod", TAG, "shop.example;x=1"), ("prod", TAG, "shop.example, other.example"), ("prod", TAG, STORES, "--arm"),
    ("prod", TAG, STORES, "--enable", "x"),
])
def test_bad_arguments_change_nothing(tmp_path, args):
    proc, calls = drive(tmp_path, *args)
    assert proc.returncode == 2 and calls == []


def test_a_missing_subnet_changes_nothing(tmp_path):
    proc, calls = drive(tmp_path, "prod", TAG, STORES, SUBNET_EXISTS="0")
    assert proc.returncode == 1 and not [c for c in calls if c[:3] in (["run", "jobs", "create"], ["run", "jobs", "update"])]


def test_a_failed_resume_is_loud(tmp_path):
    proc, _ = drive(tmp_path, "prod", TAG, STORES, "--enable", RESUME_FAILS="1")
    assert proc.returncode == 1 and "FAILED to resume" in proc.stderr


# ── Web Bot Auth (review of 36b56525f, item 7): on / off / unset keeps what the job has ───────────────────────

SA_PROD = "serviceAccount:sa-worker@pivota-prod.iam.gserviceaccount.com"
IAM_OK = '{"bindings":[{"role":"roles/secretmanager.secretAccessor","members":["%s"]}]}' % SA_PROD


def job_json(signed: bool) -> str:
    env = '[{"name":"CRAWL_WEB_BOT_AUTH_ENABLED","value":"true"}]' if signed else "[]"
    return '{"spec":{"template":{"spec":{"template":{"spec":{"containers":[{"env":%s}]}}}}}}' % env


def signing_of(calls) -> tuple:
    call = job_call(calls)
    return (env_of(call).get("CRAWL_WEB_BOT_AUTH_ENABLED"),
            "WEB_BOT_AUTH_PRIVATE_KEY=WEB_BOT_AUTH_PRIVATE_KEY:latest" in flags(call)["--set-secrets"].split(","),
            "DATABASE_URL=DATABASE_URL:latest" in flags(call)["--set-secrets"].split(","))


def test_web_bot_auth_on_signs_the_job_with_the_key_mounted(tmp_path):
    proc, calls = drive(tmp_path, "prod", TAG, STORES, WEB_BOT_AUTH="on", IAM_JSON=IAM_OK)
    assert proc.returncode == 0, proc.stderr
    assert signing_of(calls) == ("true", True, True)


@pytest.mark.parametrize("env,why", [
    ({"SECRET_EXISTS": "0", "IAM_JSON": IAM_OK}, "does not exist"),
    ({"IAM_JSON": '{"bindings":[]}'}, "secretAccessor"),
    ({"IAM_JSON": "not json"}, "secretAccessor"),
], ids=["no-secret", "no-binding", "unreadable-policy"])
def test_web_bot_auth_on_refuses_without_a_readable_key_and_changes_nothing(tmp_path, env, why):
    proc, calls = drive(tmp_path, "prod", TAG, STORES, "--enable", WEB_BOT_AUTH="on", **env)
    assert proc.returncode == 1 and why in proc.stderr
    assert not [c for c in calls if c[:2] in (["run", "jobs"], ["scheduler", "jobs"]) and c[2] not in ("describe",)]


@pytest.mark.parametrize("signed", [True, False])
def test_a_plain_re_run_keeps_the_jobs_signing(tmp_path, signed):
    """--set-env-vars and --set-secrets replace everything: unset must keep what the job carries."""
    proc, calls = drive(tmp_path, "prod", TAG, STORES, JOB_EXISTS="1", JOB_JSON=job_json(signed), IAM_JSON=IAM_OK)
    assert proc.returncode == 0, proc.stderr
    assert signing_of(calls) == (("true", True, True) if signed else (None, False, True))


def test_web_bot_auth_off_removes_signing_from_a_signed_job(tmp_path):
    proc, calls = drive(tmp_path, "prod", TAG, STORES, JOB_EXISTS="1", JOB_JSON=job_json(True), WEB_BOT_AUTH="off")
    assert proc.returncode == 0, proc.stderr
    assert signing_of(calls) == (None, False, True)


def test_a_job_whose_signing_cannot_be_read_refuses_and_changes_nothing(tmp_path):
    proc, calls = drive(tmp_path, "prod", TAG, STORES, JOB_EXISTS="1", JOB_JSON="garbage")
    assert proc.returncode == 1 and "WEB_BOT_AUTH=on or off" in proc.stderr
    assert not [c for c in calls if c[:2] in (["run", "jobs"], ["scheduler", "jobs"]) and c[2] != "describe"]


def test_a_new_job_starts_unsigned_unless_asked(tmp_path):
    proc, calls = drive(tmp_path, "prod", TAG, STORES)
    assert proc.returncode == 0 and signing_of(calls) == (None, False, True)


def test_web_bot_auth_takes_only_on_off_or_unset(tmp_path):
    proc, calls = drive(tmp_path, "prod", TAG, STORES, WEB_BOT_AUTH="yes")
    assert proc.returncode == 2 and calls == []


def test_a_describe_that_fails_for_any_other_reason_than_not_found_refuses(tmp_path):
    """Review of 2b28f440e, L4: only gcloud's own "Cannot find job" is absent. An auth or network failure read as
    absent would let the update that follows wipe a signed job's signing."""
    proc, calls = drive(tmp_path, "prod", TAG, STORES, JOB_EXISTS="1", JOB_JSON=job_json(True), DESCRIBE_FLAKY="1")
    assert proc.returncode == 1 and "WEB_BOT_AUTH=on or off" in proc.stderr
    assert not [c for c in calls if c[:2] in (["run", "jobs"], ["scheduler", "jobs"]) and c[2] != "describe"]


def test_not_found_for_another_job_whose_name_starts_the_same_is_not_absent(tmp_path):
    """Review of 93630669e: the not-found match is on the whole bracketed name: "Cannot find job
    [woo-checkout-link-proof-old]." says nothing about this job, so the script refuses and changes nothing."""
    proc, calls = drive(tmp_path, "prod", TAG, STORES, NOT_FOUND_NAME="woo-checkout-link-proof-old")
    assert proc.returncode == 1 and "WEB_BOT_AUTH=on or off" in proc.stderr
    assert not [c for c in calls if c[:2] in (["run", "jobs"], ["scheduler", "jobs"]) and c[2] != "describe"]

"""The backend's `deploy prod` workflow ships backend services only. It never reconfigures the gateway.

Why this file exists: be#3174 added a step that ran a rollout script from the backend
deploy job on the merge that touched it. The script rewrote the gateway's UCP env and
secret mounts and armed signing keys for web through `$GITHUB_ENV`. That one change
already reached production. The step stayed in the workflow afterwards as a trap: any
later commit touching the script re-ran it, and the script refused (and failed the
backend deploy) unless the gateway was on one exact image.

Gateway config changes and signing-key rotations are deliberate operator actions. They
are made on the running service, one at a time, and are never a side effect of a backend
merge. `CONFIG=preserve` deploys keep whatever the service runs, so removing the step
changes nothing that is live.

The tests below read the parsed workflow and the deploy tooling, not a paraphrase of them.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "deploy-prod.yml"
DEPLOY_BACKEND = ROOT / "infra" / "gcp" / "deploy_backend.sh"

# The only repo scripts the production deploy may run. Adding one is a reviewed change to this list.
# roll_web_platform_links.sh touches `web` only, and only on a merge that changes the script itself
# (tests/test_web_platform_links_rollout.py).
ALLOWED_SCRIPTS = {
    "infra/gcp/deploy_backend.sh",
    "infra/gcp/deploy_worker.sh",
    "infra/gcp/roll_web_platform_links.sh",
}


def _run_blocks():
    doc = yaml.safe_load(WORKFLOW.read_text())
    for job_name, job in doc["jobs"].items():
        for step in job.get("steps", []) or []:
            yield job_name, step.get("name") or "", step.get("run") or ""


def _commands(run: str):
    """The run block's lines with shell comments dropped, so prose about the gateway is not a command."""
    for line in run.splitlines():
        code = line.split("#", 1)[0].strip()
        if code:
            yield code


def test_the_deploy_runs_only_the_backend_deploy_scripts():
    seen = set()
    for _, _, run in _run_blocks():
        seen |= set(re.findall(r"infra/gcp/[A-Za-z0-9_./-]+\.sh", run))
    assert seen, "the workflow must still run the backend deploy scripts"
    assert seen <= ALLOWED_SCRIPTS, f"deploy-prod runs a script outside the allow-list: {sorted(seen - ALLOWED_SCRIPTS)}"


def test_no_step_runs_a_command_against_the_gateway_service():
    offending = [
        (job, name, code)
        for job, name, run in _run_blocks()
        for code in _commands(run)
        if re.search(r"\bgateway\b", code, re.IGNORECASE)
    ]
    assert offending == [], f"deploy-prod must not touch the gateway: {offending}"


def test_no_step_hands_signing_material_to_later_steps():
    for job, name, run in _run_blocks():
        for code in _commands(run):
            if "GITHUB_ENV" in code:
                assert not re.search(r"UCP|SIGN|SECRET|KEY", code), (job, name, code)


def test_the_one_time_rollout_script_is_gone():
    assert not (ROOT / "infra" / "gcp" / "roll_ucp_signing.sh").exists()


def test_backend_deploy_tooling_sets_no_ucp_signing_config():
    text = DEPLOY_BACKEND.read_text()
    for name in ("UCP_CHECKOUT_SIGN", "UCP_AGENT_SIGNING", "UCP_AGENT_PROFILE_URL", "WEB_UCP_MOUNTS"):
        assert name not in text, f"deploy_backend.sh must not set {name}; signing config lives on the service"

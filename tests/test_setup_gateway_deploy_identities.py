"""`infra/gcp/setup_gateway_deploy_identities.sh`: the keyless identities and gate jobs behind PIVOTA-Agent's
merge-triggered gateway / guest-browser deploy workflows.

The script is operator-run against GCP, so these tests drive the REAL script through its `GCLOUD` injection
point against a fake that answers from a rules table and records every call ONE ARGV LIST PER LINE. An
assertion about a binding is about the argv gcloud would receive. Nothing here reaches Google Cloud.

They also EXECUTE the two programs the script installs in the gate jobs (the open-order pregate and the
candidate probe), with a fake `asyncpg`, so the pregate's clear/hold verdict is tested against the exact rows
the reviewed SQL emits - not against a re-statement of them.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "infra" / "gcp" / "setup_gateway_deploy_identities.sh"
SQL = REPO / "infra" / "gcp" / "deploy_open_order_pregate.sql"
DIGEST_IMAGE = "us-west1-docker.pkg.dev/pivota-shared/pivota/backend@sha256:" + "e" * 64
PIN = "70399fd1c90fe95a801972676efc000bf5fb36f2f3b568b40b9137c237eac1c0"

FAKE_GCLOUD = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["CALLS"], "a") as f:
    f.write(json.dumps(args) + "\n")
joined = " ".join(args)
for pattern, out, rc in json.load(open(os.environ["RULES"])):
    if pattern in joined:
        sys.stdout.write(out)
        sys.exit(rc)
sys.exit(0)
'''

# Prerequisites exist; nothing this script creates exists yet (a first run).
FIRST_RUN = [
    ["projects describe pivota-shared", "371394967380\n", 0],
    ["workload-identity-pools describe github-actions", "", 0],
    ["providers describe", "", 1],
    ["service-accounts describe sa-gateway@", "", 0],
    ["service-accounts describe sa-guest-browser@", "", 0],
    ["service-accounts describe", "", 1],
    ["run services describe", "", 0],
    ["logging views describe", "", 1],
]


def _run(tmp_path: Path, *, apply, rules=None, env_extra=None, script: Path = SCRIPT):
    fake = tmp_path / "gcloud"
    fake.write_text(FAKE_GCLOUD)
    fake.chmod(0o755)
    calls = tmp_path / "calls.jsonl"
    calls.write_text("")
    rules_file = tmp_path / "rules.json"
    rules_file.write_text(json.dumps(rules if rules is not None else FIRST_RUN))
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GCLOUD": str(fake), "CALLS": str(calls),
           "RULES": str(rules_file), "GATE_IMAGE": DIGEST_IMAGE}
    if apply is not None:
        env["APPLY"] = "1" if apply else "0"
    env.update(env_extra or {})
    r = subprocess.run(["bash", str(script)], capture_output=True, text=True, env=env, timeout=120)
    return r, [json.loads(line) for line in calls.read_text().splitlines() if line]


def _calls_with(calls, *words):
    return [c for c in calls if all(w in c for w in words)]


def _flag(call, name):
    for a in call:
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    i = call.index(name)
    return call[i + 1]


# ── dry run is the default, and calls nothing ────────────────────────────────────────────────────────────

def test_dry_run_is_the_default_and_calls_nothing(tmp_path):
    r, calls = _run(tmp_path, apply=None)  # APPLY unset
    assert r.returncode == 0, r.stderr
    assert calls == [], "a dry run must not call gcloud at all, reads included"
    assert "DRY RUN" in r.stdout and "dry run: nothing changed" in r.stdout
    assert r.stdout.count("DRY-RUN: ") > 20


def test_apply_must_be_0_or_1(tmp_path):
    r, calls = _run(tmp_path, apply=False, env_extra={"APPLY": "yes"})
    assert r.returncode == 2 and calls == []


# ── the pregate SQL is the reviewed one ──────────────────────────────────────────────────────────────────

def test_the_pregate_sql_is_pinned_and_read_only():
    assert hashlib.sha256(SQL.read_bytes()).hexdigest() == PIN
    assert f"PREGATE_SQL_SHA256={PIN}" in SCRIPT.read_text()
    body = SQL.read_text()
    assert re.match(r"\s*SELECT\b", body)
    assert not re.search(r"^\s*(insert|update|delete|alter|create|drop|truncate|grant|copy|call)\b", body, re.I | re.M)
    for key in ("PG_A2A_NONTERMINAL_TOTAL", "PG_A2A_ORPHAN_TOKENS", "PG_REAP_NONTERMINAL_TOTAL"):
        assert key in body


def test_a_changed_sql_is_refused_before_any_gcloud_call(tmp_path):
    gcp = tmp_path / "infra" / "gcp"
    gcp.mkdir(parents=True)
    (gcp / SCRIPT.name).write_text(SCRIPT.read_text())
    (gcp / SQL.name).write_text(SQL.read_text() + "\n-- edited\n")
    r, calls = _run(tmp_path, apply=True, script=gcp / SCRIPT.name)
    assert r.returncode == 1 and "not the reviewed pregate" in r.stderr
    assert calls == []


# ── WIF: pinned to each workflow file on main; lanes, not repository_id ──────────────────────────────────

def test_each_provider_is_pinned_to_its_own_workflow_on_main(tmp_path):
    r, calls = _run(tmp_path, apply=True)
    assert r.returncode == 0, r.stderr
    created = {c[4]: c for c in _calls_with(calls, "providers", "create-oidc")}
    assert set(created) == {"github-gw-deploy", "github-gb-deploy"}
    for provider, workflow, events, lane in [
        ("github-gw-deploy", "deploy-gateway-prod.yml", "['workflow_run', 'workflow_dispatch']", "gateway-prod"),
        ("github-gb-deploy", "deploy-guest-browser.yml", "['workflow_dispatch']", "guest-browser-prod"),
    ]:
        cond = _flag(created[provider], "--attribute-condition")
        ref = f"pengxu9-rgb/PIVOTA-Agent/.github/workflows/{workflow}@refs/heads/main"
        assert "assertion.repository_id == '1100586824'" in cond
        assert "assertion.ref == 'refs/heads/main'" in cond
        assert f"assertion.workflow_ref == '{ref}'" in cond
        assert f"assertion.event_name in {events}" in cond
        mapping = _flag(created[provider], "--attribute-mapping")
        assert "repository_id" not in mapping, "mapping repository_id would let the image-build provider's tokens in"
        assert "attribute.repository" not in mapping, "no pool-wide repository principalSet may hold a deploy token"
        assert mapping.split(",", 1)[0] == "google.subject=assertion.sub"
        assert f"attribute.deploy_lane=(assertion.workflow_ref == '{ref}' ? '{lane}' : 'none')" in mapping


def test_each_deploy_account_is_impersonable_by_its_lane_only(tmp_path):
    _, calls = _run(tmp_path, apply=True)
    wif = _calls_with(calls, "--role=roles/iam.workloadIdentityUser")
    members = {c[3]: _flag(c, "--member") for c in wif}
    pool = "principalSet://iam.googleapis.com/projects/371394967380/locations/global/workloadIdentityPools/github-actions"
    assert members == {
        "sa-gateway-deploy@pivota-shared.iam.gserviceaccount.com": f"{pool}/attribute.deploy_lane/gateway-prod",
        "sa-guest-browser-deploy@pivota-shared.iam.gserviceaccount.com": f"{pool}/attribute.deploy_lane/guest-browser-prod",
    }


# ── least privilege ──────────────────────────────────────────────────────────────────────────────────────

def test_deploy_accounts_get_resource_level_roles_and_nothing_broad(tmp_path):
    _, calls = _run(tmp_path, apply=True)
    for sa, service, runtime in [("sa-gateway-deploy", "gateway", "sa-gateway@"),
                                 ("sa-guest-browser-deploy", "agenpaz-guest-browser", "sa-guest-browser@")]:
        member = f"--member=serviceAccount:{sa}@pivota-shared.iam.gserviceaccount.com"
        mine = [c for c in calls if member in c]
        roles = sorted(_flag(c, "--role") for c in mine)
        assert roles == sorted([
            "roles/run.developer", "roles/iam.serviceAccountUser", "roles/run.jobsExecutor",
            "roles/run.jobsExecutorWithOverrides", "roles/logging.viewAccessor", "roles/monitoring.viewer",
            *(["roles/artifactregistry.reader"] * (2 if service == "gateway" else 1)),
        ]), (sa, roles)
        dev = _calls_with(mine, "--role=roles/run.developer")[0]
        assert dev[:4] == ["run", "services", "add-iam-policy-binding", service], "run.developer on the SERVICE only"
        actas = _calls_with(mine, "--role=roles/iam.serviceAccountUser")[0]
        assert actas[:3] == ["iam", "service-accounts", "add-iam-policy-binding"] and actas[3].startswith(runtime)
        assert _calls_with(mine, "--role=roles/run.jobsExecutor")[0][3] == "deploy-open-order-pregate"
        assert _calls_with(mine, "--role=roles/run.jobsExecutorWithOverrides")[0][3] == "deploy-candidate-probe"
        view = _calls_with(mine, "--role=roles/logging.viewAccessor")[0]
        assert 'views/deploy-gate-jobs"' in _flag(view, "--condition")
    text = SCRIPT.read_text()
    for broad in ("roles/run.admin", "roles/editor", "roles/owner", "roles/logging.viewer",
                  "roles/secretmanager.admin", "versions access"):
        assert broad not in text.split("set -euo pipefail", 1)[1], broad


def test_the_pregate_job_is_read_only_and_holds_one_secret(tmp_path):
    _, calls = _run(tmp_path, apply=True)
    job = _calls_with(calls, "jobs", "deploy", "deploy-open-order-pregate")[0]
    assert _flag(job, "--service-account") == "sa-deploy-pregate@pivota-prod.iam.gserviceaccount.com"
    assert _flag(job, "--set-secrets") == "DATABASE_URL=DATABASE_URL:latest"
    assert _flag(job, "--image") == DIGEST_IMAGE
    assert f"PREGATE_SQL_SHA256={PIN}" in _flag(job, "--set-env-vars")
    accessor = _calls_with(calls, "--role=roles/secretmanager.secretAccessor")
    assert [(c[2], _flag(c, "--member")) for c in accessor] == [
        ("DATABASE_URL", "serviceAccount:sa-deploy-pregate@pivota-prod.iam.gserviceaccount.com")]
    probe = _calls_with(calls, "jobs", "deploy", "deploy-candidate-probe")[0]
    assert "--clear-secrets" in probe
    view = _calls_with(calls, "logging", "views", "create")[0]
    assert _flag(view, "--log-filter") == 'resource.type="cloud_run_job" AND resource.labels.job_name="deploy-open-order-pregate"'


def test_gate_image_must_be_a_digest(tmp_path):
    r, calls = _run(tmp_path, apply=True, env_extra={"GATE_IMAGE": "us-west1-docker.pkg.dev/p/p/backend:latest"})
    assert r.returncode == 1 and "digest reference" in r.stderr
    assert not _calls_with(calls, "add-iam-policy-binding")


def test_missing_browser_service_refuses_unless_skipped(tmp_path):
    rules = [["run services describe agenpaz-guest-browser", "", 1]] + FIRST_RUN
    r, calls = _run(tmp_path, apply=True, rules=rules)
    assert r.returncode == 1 and "setup_agenpaz_guest_browser.sh" in r.stderr
    assert not _calls_with(calls, "add-iam-policy-binding")
    r2, calls2 = _run(tmp_path, apply=True, rules=rules, env_extra={"SKIP_GUEST_BROWSER": "1"})
    assert r2.returncode == 0, r2.stderr
    assert not [c for c in calls2 if any("guest-browser" in a for a in c)]


# ── the installed programs, executed ─────────────────────────────────────────────────────────────────────

def _program(name: str) -> str:
    text = SCRIPT.read_text()
    m = re.search(rf"^{name}='(.*?)'$", text, re.S | re.M)
    assert m, name
    assert "|" not in m.group(1), "the --args delimiter"
    return m.group(1)


FAKE_ASYNCPG = '''
import json, os
class _Tr:
    async def start(self): pass
    async def rollback(self): pass
class _Conn:
    def transaction(self, readonly=False):
        assert readonly is True
        return _Tr()
    async def execute(self, sql): pass
    async def fetchval(self, sql):
        assert sql == "SHOW transaction_read_only"
        return os.environ.get("FAKE_RO", "on")
    async def fetch(self, sql):
        return [(line,) for line in json.loads(os.environ["FAKE_ROWS"])]
    async def close(self): pass
async def connect(dsn, command_timeout=None):
    return _Conn()
'''


def _pregate(tmp_path, rows, ro="on", sql_sha=PIN):
    (tmp_path / "asyncpg.py").write_text(FAKE_ASYNCPG)
    import base64
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": str(tmp_path), "FAKE_ROWS": json.dumps(rows), "FAKE_RO": ro,
           "DATABASE_URL": "postgresql+asyncpg://fake", "PREGATE_SQL_SHA256": sql_sha,
           "PREGATE_SQL_B64": base64.b64encode(SQL.read_bytes()).decode()}
    return subprocess.run([sys.executable, "-c", _program("PREGATE_PY")], capture_output=True, text=True, env=env, timeout=60)


CLEAR = ["PG_A2A_NONTERMINAL_TOTAL n=0", "PG_A2A_ORPHAN_TOKENS n=0", "PG_REAP_NONTERMINAL_TOTAL n=0"]


@pytest.mark.parametrize("rows,ro,verdict", [
    (CLEAR, "on", "clear"),
    (["PG_A2A_NONTERMINAL_TOTAL n=1", "PG_A2A_NONTERMINAL state=x n=1", *CLEAR[1:]], "on", "hold"),
    ([CLEAR[0], "PG_A2A_ORPHAN_TOKENS n=2", CLEAR[2]], "on", "hold"),
    ([*CLEAR[:2], "PG_REAP_NONTERMINAL_TOTAL n=3"], "on", "hold"),
    ([*CLEAR, "PG_REAP_NONTERMINAL state=y n=0"], "on", "hold"),   # a state line alone keeps the hold
    (CLEAR[:2], "on", "hold"),                                     # a key missing from the readback
    (CLEAR, "off", "hold"),                                        # not a read-only transaction
])
def test_pregate_verdict(tmp_path, rows, ro, verdict):
    r = _pregate(tmp_path, rows, ro)
    assert r.returncode == 0, r.stderr   # a completed read exits 0 (no page); the verdict is the line
    assert r.stdout.strip().splitlines()[-1] == f"DEPLOY_PREGATE_VERDICT {verdict}"


def test_pregate_refuses_an_unpinned_sql(tmp_path):
    r = _pregate(tmp_path, CLEAR, sql_sha="0" * 64)
    assert r.returncode == 2 and "DEPLOY_PREGATE_REFUSED" in r.stdout and "VERDICT" not in r.stdout


def test_probe_refuses_anything_but_a_cloud_run_url(tmp_path):
    env = {"PATH": os.environ["PATH"], "PROBE_URL": "http://metadata.google.internal/computeMetadata/v1/"}
    r = subprocess.run([sys.executable, "-c", _program("PROBE_PY")], capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode == 2 and "PROBE_REFUSED" in r.stdout

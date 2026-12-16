"""`infra/gcp/setup_agenpaz_guest_browser.sh`: the isolated AgenPaz guest browser's lane, identity, secrets
(names only) and private Cloud Run service, in the shape the PIVOTA-Agent#2740 review asked for.

Driven through the script's `GCLOUD` injection point against a fake that answers from a rules table and
records every call as one argv list per line. Nothing here reaches Google Cloud. The CIDRs are arbitrary
private test values, not any environment's range.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "infra" / "gcp" / "setup_agenpaz_guest_browser.sh"
SHA = "c" * 40
CIDR = "10.0.0.0/26"
DIGEST = "sha256:" + "f" * 64
STANDARD_DENY_RANGES = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16"]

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
sys.exit(1 if "describe" in args else 0)   # an unlisted read: absent; an unlisted write: succeeds
'''


def _base_rules(*extra):
    return [*extra,
            ["artifacts docker images describe", DIGEST + "\n", 0],
            ["compute firewall-rules list", "[]", 0],
            ["compute routers describe pivota-router", "LIST_OF_SUBNETWORKS\n", 0],
            ["projects get-iam-policy", json.dumps({"bindings": []}), 0],
            ["secrets versions list", "projects/p/secrets/s/versions/1\n", 0]]


def _run(tmp_path: Path, args=("prod", SHA), *, apply=None, rules=None, cidr=CIDR):
    fake = tmp_path / "gcloud"
    fake.write_text(FAKE_GCLOUD)
    fake.chmod(0o755)
    calls = tmp_path / "calls.jsonl"
    calls.write_text("")
    (tmp_path / "rules.json").write_text(json.dumps(rules if rules is not None else _base_rules()))
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GCLOUD": str(fake), "CALLS": str(calls),
           "RULES": str(tmp_path / "rules.json")}
    if cidr is not None:
        env["GB_SUBNET_CIDR"] = cidr
    if apply is not None:
        env["APPLY"] = apply
    r = subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=120)
    return r, [json.loads(line) for line in calls.read_text().splitlines() if line]


def _flag(call, name):
    for a in call:
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return call[call.index(name) + 1]


def _deploy(calls):
    return [c for c in calls if c[:2] == ["run", "deploy"]]


def test_dry_run_is_the_default_and_calls_nothing(tmp_path):
    r, calls = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    assert calls == []
    assert "DRY-RUN: " in r.stdout and "dry run: nothing changed" in r.stdout


def test_inputs_are_validated_before_any_call(tmp_path):
    for args, cidr in [(("prod", "abc"), CIDR), (("prod", SHA), None), (("prod", SHA), "8.8.8.0/26"),
                       (("prod", SHA), "10.0.0.1/26"), (("qa", SHA), CIDR)]:
        r, calls = _run(tmp_path, args, apply="1", cidr=cidr)
        assert r.returncode == 2, (args, cidr, r.stderr)
        assert calls == []


def test_first_run_creates_the_reviewed_shape_by_digest(tmp_path):
    r, calls = _run(tmp_path, apply="1")
    assert r.returncode == 0, r.stderr
    [deploy] = _deploy(calls)
    assert deploy[2] == "agenpaz-guest-browser"
    assert _flag(deploy, "--image") == f"us-west1-docker.pkg.dev/pivota-shared/pivota-gateway/guest-browser@{DIGEST}"
    for flag, value in [("--ingress", "internal"), ("--max-instances", "1"), ("--concurrency", "4"), ("--cpu", "2"),
                        ("--memory", "4Gi"), ("--execution-environment", "gen2"), ("--vpc-egress", "all-traffic"),
                        ("--subnet", "pivota-guest-browser"), ("--network-tags", "agenpaz-guest-browser"),
                        ("--service-account", "sa-guest-browser@pivota-prod.iam.gserviceaccount.com")]:
        assert _flag(deploy, flag) == value, flag
    for switch in ("--no-cpu-throttling", "--no-allow-unauthenticated", "--invoker-iam-check"):
        assert switch in deploy, switch
    assert _flag(deploy, "--set-secrets") == (
        "AGENPAZ_BROWSER_INSPECT_KEY=AGENPAZ_BROWSER_INSPECT_KEY:latest,AGENPAZ_BROWSER_OPEN_KEY=AGENPAZ_BROWSER_OPEN_KEY:latest")
    assert _flag(deploy, "--set-env-vars") == (
        f"PIVOTA_ENV=production,PIVOTA_SERVICE_NAME=agenpaz-guest-browser,PIVOTA_COMMIT_SHA={SHA}")
    # The fence exists before the service, and denies exactly the standard private ranges.
    order = [i for i, c in enumerate(calls) if c[:3] == ["compute", "firewall-rules", "create"]]
    assert order and order[0] < calls.index(deploy)
    fw = calls[order[0]]
    assert sorted(_flag(fw, "--destination-ranges").split(",")) == sorted(STANDARD_DENY_RANGES)
    assert _flag(fw, "--action") == "DENY" and _flag(fw, "--direction") == "EGRESS"
    assert _flag(fw, "--target-tags") == "agenpaz-guest-browser"
    nat = [c for c in calls if c[:4] == ["compute", "routers", "nats", "create"]][0]
    assert _flag(nat, "--nat-custom-subnet-ip-ranges") == "pivota-guest-browser"
    assert _flag(nat, "--nat-external-ip-pool") == "pivota-guest-browser-egress-ip"
    # The runtime identity gets its two secrets and nothing at project level.
    grants = [c for c in calls if "add-iam-policy-binding" in c]
    assert not [c for c in grants if c[0] == "projects"]
    accessor = sorted(c[2] for c in grants if "--role=roles/secretmanager.secretAccessor" in c)
    assert accessor == ["AGENPAZ_BROWSER_INSPECT_KEY", "AGENPAZ_BROWSER_OPEN_KEY"]
    invokers = sorted(_flag(c, "--member") for c in grants if "--role=roles/run.invoker" in c)
    assert invokers == ["serviceAccount:sa-backend@pivota-prod.iam.gserviceaccount.com",
                        "serviceAccount:sa-worker@pivota-prod.iam.gserviceaccount.com"]


def test_the_browser_sandbox_is_never_disabled_and_no_secret_value_is_handled():
    code = SCRIPT.read_text().split("set -euo pipefail", 1)[1]
    assert "--no-sandbox" not in code
    assert "versions access" not in code
    # `versions add` appears only inside an echoed instruction to the operator, never as a call.
    assert not re.search(r'^\s*(run|"\$GCLOUD")\s+secrets versions add', code, re.M)


def test_no_service_until_both_secrets_hold_a_version(tmp_path):
    rules = _base_rules(["secrets versions list", "", 0])
    r, calls = _run(tmp_path, apply="1", rules=rules)
    assert r.returncode == 4
    assert "AGENPAZ_BROWSER_INSPECT_KEY" in r.stderr and "AGENPAZ_BROWSER_OPEN_KEY" in r.stderr
    assert _deploy(calls) == []


def _live_service(max_scale="1", args=(), ingress="internal"):
    return {"metadata": {"annotations": {"run.googleapis.com/ingress": ingress}},
            "spec": {"template": {
                "metadata": {"annotations": {
                    "autoscaling.knative.dev/maxScale": max_scale, "run.googleapis.com/cpu-throttling": "false",
                    "run.googleapis.com/execution-environment": "gen2", "run.googleapis.com/vpc-access-egress": "all-traffic",
                    "run.googleapis.com/network-interfaces": json.dumps(
                        [{"network": "default", "subnetwork": "pivota-guest-browser", "tags": ["agenpaz-guest-browser"]}])}},
                "spec": {"containerConcurrency": 4, "serviceAccountName": "sa-guest-browser@pivota-prod.iam.gserviceaccount.com",
                         "containers": [{"args": list(args), "env": [
                             {"name": "AGENPAZ_BROWSER_INSPECT_KEY", "valueFrom": {"secretKeyRef": {"name": "a", "key": "latest"}}},
                             {"name": "AGENPAZ_BROWSER_OPEN_KEY", "valueFrom": {"secretKeyRef": {"name": "b", "key": "latest"}}}]}]}}}}


def test_an_existing_service_is_checked_never_redeployed(tmp_path):
    ok = _base_rules(["run services describe agenpaz-guest-browser", json.dumps(_live_service()), 0])
    r, calls = _run(tmp_path, apply="1", rules=ok)
    assert r.returncode == 0, r.stderr
    assert "shape ok" in r.stdout
    assert _deploy(calls) == []
    for broken, why in [(_live_service(max_scale="3"), "max-instances"), (_live_service(args=["--no-sandbox"]), "browser-sandbox"),
                        (_live_service(args=["--disable-setuid-sandbox"]), "browser-sandbox"),
                        (_live_service(ingress="all"), "ingress")]:
        rules = _base_rules(["run services describe agenpaz-guest-browser", json.dumps(broken), 0])
        r, calls = _run(tmp_path, apply="1", rules=rules)
        assert r.returncode == 1 and why in r.stderr, (why, r.stderr)
        assert _deploy(calls) == []


def test_an_outranking_allow_rule_or_a_project_role_refuses_before_anything_is_created(tmp_path):
    allow = {"name": "too-open", "network": "x/default", "direction": "EGRESS", "priority": 50,
             "allowed": [{"IPProtocol": "tcp"}]}
    for extra in (["compute firewall-rules list", json.dumps([allow]), 0],
                  ["projects get-iam-policy", json.dumps({"bindings": [{"role": "roles/viewer", "members": [
                      "serviceAccount:sa-guest-browser@pivota-prod.iam.gserviceaccount.com"]}]}), 0]):
        r, calls = _run(tmp_path, apply="1", rules=_base_rules(extra))
        assert r.returncode == 1, r.stderr
        assert not [c for c in calls if "create" in c or c[:2] == ["run", "deploy"] or "add-iam-policy-binding" in c]


def test_the_only_address_literals_are_the_standard_deny_ranges():
    literals = set(re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}(?:/\d{1,2})?\b", SCRIPT.read_text()))
    assert literals <= set(STANDARD_DENY_RANGES) | {"0.0.0.0/0"}, literals

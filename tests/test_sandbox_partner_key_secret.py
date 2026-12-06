"""verify_sandbox.sh / verify_checks.py on the partner key secrets of RUNBOOK 14b: allowed by name
(SANDBOX_PARTNER_KEY_agent_<16 hex>), labels kept, at most one enabled version, and exactly
secretVersionAdder + viewer for the minting job's account, nobody holding secretAccessor."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

import pytest

from tests.test_sandbox_infra import N, P, SA, SANDBOX, _pol, _sandbox_local_config, vc  # noqa: F401 (autouse fixture)

OPS = SA("sa-sandbox-ops")
PARTNER = "SANDBOX_PARTNER_KEY_agent_0123456789abcdef"
ADDER, VIEWER = "roles/secretmanager.secretVersionAdder", "roles/secretmanager.viewer"


def test_the_partner_policy_is_exactly_adder_and_viewer_for_the_job():
    ok = _pol((ADDER, OPS), (VIEWER, OPS))
    assert vc.partner_secret_policy(ok, expect=[OPS]) == []
    assert vc.partner_secret_policy(_pol((ADDER, OPS)), expect=[OPS])                      # viewer missing
    assert vc.partner_secret_policy(_pol((VIEWER, OPS)), expect=[OPS])                     # adder missing
    for extra in [("roles/secretmanager.secretAccessor", OPS), ("roles/secretmanager.secretAccessor", SA("sa-backend")),
                  (ADDER, SA("sa-backend")), (VIEWER, "user:someone@example.com"), ("roles/secretmanager.admin", OPS)]:
        assert vc.partner_secret_policy({"bindings": ok["bindings"] + _pol(extra)["bindings"]}, expect=[OPS]), extra


def test_the_check_is_wired_into_the_cli():
    assert vc.CHECKS["partner-secret-policy"] is vc.partner_secret_policy
    assert "partner-secret-policy" in vc.CLAIMS


def _fake(tmp_path, *, extra, enabled, policies):
    names = sorted({l.split("=", 1)[1].strip() for p in (SANDBOX / "secrets").glob("*.list") for l in p.read_text().splitlines()
                    if "=" in l} | {"pivota-db-password"} | set(extra))
    fake = tmp_path / "gcloud"
    fake.write_text(f"""#!{sys.executable}
import json, sys
a = sys.argv[1:]; enabled = {enabled!r}; policies = {json.dumps(policies)!r}
def has(*w): return all(x in a for x in w)
if has("projects", "describe"): print({N!r}); sys.exit(0)
if has("secrets", "versions", "list"):
    print("\\n".join("projects/x/secrets/s/versions/%d" % (i + 1) for i in range(enabled.get(a[a.index("list") + 1], 1))))
    sys.exit(0)
if has("secrets", "list"): print("\\n".join({names!r})); sys.exit(0)
if has("secrets", "describe"): print("sandbox\\tminted-in-sandbox"); sys.exit(0)
if has("secrets", "get-iam-policy"):
    print(json.loads(policies).get(a[a.index("get-iam-policy") + 1], "{{}}")); sys.exit(0)
sys.exit(1)
""")
    fake.chmod(0o755)
    res = subprocess.run(["bash", str(SANDBOX / "verify_sandbox.sh"), "secrets"], env={**os.environ, "GCLOUD": str(fake)},
                         capture_output=True, text=True, timeout=120)
    return re.sub(r"\x1b\[[0-9;]*m", "", res.stdout + res.stderr)


def _lines(out, needle):
    return [l for l in out.splitlines() if needle in l]


GOOD_POLICY = json.dumps(_pol((ADDER, OPS), (VIEWER, OPS)))


@pytest.mark.parametrize("versions", [0, 1])
def test_a_partner_secret_is_expected_and_judged_by_its_own_policy(tmp_path, versions):
    out = _fake(tmp_path, extra=[PARTNER], enabled={PARTNER: versions}, policies={PARTNER: GOOD_POLICY})
    assert not [l for l in _lines(out, "unexpected secret") if PARTNER in l], out
    assert not [l for l in _lines(out, PARTNER) if "FAIL" in l], out
    assert [l for l in _lines(out, PARTNER) if " ok " in l and "secretVersionAdder and viewer" in l], out


def test_a_partner_secret_with_two_versions_or_an_accessor_fails(tmp_path):
    bad = json.dumps(_pol((ADDER, OPS), (VIEWER, OPS), ("roles/secretmanager.secretAccessor", SA("sa-gateway"))))
    out = _fake(tmp_path, extra=[PARTNER], enabled={PARTNER: 2}, policies={PARTNER: bad})
    fails = [l for l in _lines(out, PARTNER) if "FAIL" in l]
    assert any("2 enabled versions" in l for l in fails) and any("secretAccessor" in l for l in fails), out


@pytest.mark.parametrize("name", ["SANDBOX_PARTNER_KEY_agent_0123", "SANDBOX_PARTNER_KEY_agent_0123456789ABCDEF",
                                  "SANDBOX_PARTNER_KEY_robot", "SANDBOX_PARTNER_KEY_agent_0123456789abcdef_old"])
def test_a_secret_that_only_looks_like_a_partner_key_is_unexpected(tmp_path, name):
    out = _fake(tmp_path, extra=[name], enabled={}, policies={})
    assert [l for l in _lines(out, "unexpected secret") if name in l and "FAIL" in l], out

"""Exercise the merge-only UCP rollout with stubbed Cloud Run and agent profile."""

import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "infra/gcp/roll_ucp_signing.sh"


def run_rollout(tmp_path, *, event="push", promote="1", traffic=100, mismatch=False):
    image = "us-west1-docker.pkg.dev/pivota-shared/pivota/gateway:0d1bb3c8cb132c5beb60d823ca7aa0390dd6714f"
    service = {
        "spec": {"template": {"spec": {"containers": [{"image": image}]}}},
        "status": {
            "latestCreatedRevisionName": "serving",
            "latestReadyRevisionName": "serving",
            "traffic": [{"latestRevision": True, "percent": traffic}],
        },
    }
    keys = [
        {"kid": "pivota-ucp-2026-07"},
        {
            "kid": "pivota-ucp-2026-12-17",
            "kty": "EC",
            "crv": "P-256",
            "x": "wrong" if mismatch else "NvcVM9YkjR4AK1VlCDyvHVtAtzz1IYwFAthojlhkO64",
            "y": "7nY4VrGeJQ42dPty0aH5jK5F-KIXHxR2-JiEBZVsUIU",
        },
    ]
    profile = {
        "ucp": {"profile_url": "https://ucp.pivota.cc/.well-known/ucp-agent"},
        "keys": keys,
        "signing_keys": keys,
    }
    (tmp_path / "service").write_text(json.dumps(service))
    (tmp_path / "profile").write_text(json.dumps(profile))
    for name, body in {
        "gcloud": 'echo "$*" >> calls; if [ "$3" = describe ]; then cat service; fi',
        "curl": "cat profile",
        "sleep": "exit 0",
    }.items():
        binary = tmp_path / name
        binary.write_text("#!/bin/sh\n" + body + "\n")
        binary.chmod(0o755)
    return subprocess.run(
        ["bash", str(SCRIPT)],
        cwd=tmp_path,
        env=dict(
            os.environ,
            PATH=f"{tmp_path}:{os.environ['PATH']}",
            SHA="abc",
            GITHUB_SHA="abc",
            GITHUB_REF="refs/heads/main",
            GITHUB_EVENT_NAME=event,
            PROMOTE_FLAG=promote,
            GITHUB_ENV="exports",
        ),
        check=False,
    ).returncode


@pytest.mark.parametrize(
    "params", [{"event": "workflow_dispatch"}, {"promote": "0"}, {"traffic": 90}]
)
def test_refuses_dispatch_candidate_or_split(tmp_path, params):
    assert run_rollout(tmp_path, **params) != 0
    assert not (tmp_path / "exports").exists()
    calls = tmp_path / "calls"
    assert not calls.exists() or "services update" not in calls.read_text()


def test_wrong_key_never_arms_web(tmp_path):
    assert run_rollout(tmp_path, mismatch=True) != 0
    assert not (tmp_path / "exports").exists()


def test_publishes_before_web_and_preserves_image(tmp_path):
    assert run_rollout(tmp_path) == 0
    calls = (tmp_path / "calls").read_text()
    assert "services update gateway" in calls and "--image" not in calls
    assert "UCP_AGENT_SIGN_ALWAYS=1,UCP_AGENT_PUBLISH_JWKS=1" in calls
    mounts = (tmp_path / "exports").read_text().strip().removeprefix("WEB_UCP_MOUNTS=")
    assert "--update-secrets=" + mounts in calls and mounts.count(":1") == 3

"""Exercise the merge-only web product-link rollout with a stubbed Cloud Run and Cloud Logging."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "infra/gcp/roll_web_platform_links.sh"
DEPLOY = ROOT / ".github/workflows/deploy-prod.yml"

SHA = "a" * 40
IMAGE = f"us-west1-docker.pkg.dev/pivota-shared/pivota/backend:{SHA}"
DIGEST = "us-west1-docker.pkg.dev/pivota-shared/pivota/backend@sha256:" + "b" * 64
TARGETS = ("AGENPAZ_STRUCTURED_LINK_ENABLED", "A2A_WOO_CHECKOUT_LINK_ENABLED", "AGENPAZ_BIGCOMMERCE_LINK_ENABLED")
UPDATE = "--update-env-vars=" + ",".join(f"{name}=1" for name in TARGETS)
BASE_ENV = {"PIVOTA_COMMIT_SHA": SHA, "A2A_WOO_MERCHANTS": "shop-one.example,shop-two.example"}


def env_list(values):
    out = [{"name": k, "value": v} for k, v in values.items()]
    return out + [{"name": "DATABASE_URL", "valueFrom": {"secretKeyRef": {"name": "DATABASE_URL", "key": "latest"}}}]


PINNED = DIGEST  # how a real revision records its image: backend@<digest>, never the tag


def revision(values, *, image=PINNED, digest=DIGEST):
    return {"spec": {"containerConcurrency": 20, "containers": [{"image": image, "env": env_list(values)}]},
            "status": {"imageDigest": digest}}


def service(rev, values, *, image=IMAGE, created=None, traffic=None):
    return {
        "spec": {"template": {"spec": {"containers": [{"image": image, "env": env_list(values)}]}}},
        "status": {
            "latestCreatedRevisionName": created or rev,
            "latestReadyRevisionName": rev,
            "traffic": traffic or [{"latestRevision": True, "percent": 100, "revisionName": rev},
                                   {"revisionName": rev, "tag": "c-aaaaaaaaaaaa"}],
        },
    }


def run_rollout(tmp_path, *, before=None, after=None, after_rev=None, before_service=None, errors=0, before_rev=None,
                failure=None,
                event="push", promote="1", github_sha=SHA, update_rc=0, registry="sha256:" + "b" * 64):
    before = dict(BASE_ENV) if before is None else before
    on = {**before, **{name: "1" for name in TARGETS}}
    after = on if after is None else after
    restored = service("web-3", before, traffic=[{"revisionName": "web-1", "percent": 100}])
    if failure == "stale_template":
        restored = service("web-3", on, traffic=[{"revisionName": "web-1", "percent": 100}])
    if failure == "wrong_traffic":
        restored = service("web-3", before)
    docs = {
        "service_restored": restored,
        "service_before": before_service or service("web-1", before),
        "service_after": service("web-2", after),
        "rev_web-1": before_rev or revision(before),
        "rev_web-2": after_rev or revision(after),
    }
    for name, doc in docs.items():
        (tmp_path / name).write_text(json.dumps(doc))
    (tmp_path / "errors").write_text("".join(f"id-{i}\n" for i in range(errors)))
    if failure == "invalid_json":
        (tmp_path / "service_after").write_text("{")
    if failure == "audit_write":
        (tmp_path / "roll_web_platform_links_env_after.json").mkdir()
    gcloud = f"""
echo "$*" >> calls
case "$1 $2 $3" in
  "run services describe")
    if [ -e restored ]; then cat service_restored
    elif [ -e updated ]; then cat service_after
    else cat service_before; fi ;;
  "run revisions describe") cat "rev_$4" ;;
  "artifacts docker images") [ "$5" = "{IMAGE}" ] && echo "{registry}" ;;
  "run services update-traffic") [ "{failure}" != "pin" ] || exit 1; touch pinned ;;
  "run services update")
    case "$*" in
      *--update-env-vars=*) touch updated; exit {update_rc} ;;
      *--remove-env-vars=*) [ -e pinned ] && [ "{failure}" != "remove" ] || exit 1; touch restored ;;
    esac ;;
  "logging read "*) cat errors ;;
esac
"""
    for name, body in {"gcloud": gcloud, "sleep": "exit 0"}.items():
        binary = tmp_path / name
        binary.write_text("#!/bin/sh\n" + body + "\n")
        binary.chmod(0o755)
    proc = subprocess.run(
        ["bash", str(SCRIPT)], cwd=tmp_path, capture_output=True, text=True, check=False,
        env=dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}", SHA=SHA, GITHUB_SHA=github_sha,
                 GITHUB_REF="refs/heads/main", GITHUB_EVENT_NAME=event, PROMOTE_FLAG=promote,
                 RUNNER_TEMP=str(tmp_path)),
    )
    calls = (tmp_path / "calls").read_text() if (tmp_path / "calls").exists() else ""
    return proc, calls


def updates(calls):
    return [line for line in calls.splitlines() if line.startswith("run services update ")]


@pytest.mark.parametrize("params", [{"event": "workflow_dispatch"}, {"promote": "0"}, {"github_sha": "c" * 40}])
def test_runs_only_on_the_promoted_push_of_this_sha(tmp_path, params):
    proc, calls = run_rollout(tmp_path, **params)
    assert proc.returncode == 2 and calls == ""


def test_turns_on_the_three_switches_and_nothing_else(tmp_path):
    proc, calls = run_rollout(tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert updates(calls) == [f"run services update web --project=pivota-prod --region=us-west1 --quiet {UPDATE}"]
    assert "update-traffic" not in calls and "--image" not in calls
    out = proc.stdout
    assert "ROLL_WEB_PLATFORM_LINKS_BEFORE web-1" in out
    assert ("ROLL_WEB_PLATFORM_LINKS_ROLLBACK_COMMAND gcloud run services update-traffic web --project=pivota-prod"
            " --region=us-west1 --to-revisions=web-1=100") in out
    for name in TARGETS:
        assert f"ROLL_WEB_PLATFORM_LINKS_SERVING web-2 {name}=1" in out
    assert "ROLL_WEB_PLATFORM_LINKS_5XX 0" in out and out.rstrip().endswith("ROLL_WEB_PLATFORM_LINKS_DONE web-2")
    # Values are recorded on the runner, never in the public log.
    assert "shop-one.example" not in out + proc.stderr
    assert json.loads((tmp_path / "roll_web_platform_links_env_before.json").read_text())["A2A_WOO_MERCHANTS"]


def test_a_switch_already_on_is_kept_and_only_the_others_change(tmp_path):
    proc, calls = run_rollout(tmp_path, before={**BASE_ENV, "A2A_WOO_CHECKOUT_LINK_ENABLED": "1"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert len(updates(calls)) == 1 and "ROLL_WEB_PLATFORM_LINKS_DONE web-2" in proc.stdout


def test_all_three_already_on_is_a_no_op(tmp_path):
    proc, calls = run_rollout(tmp_path, before={**BASE_ENV, **{name: "1" for name in TARGETS}})
    assert proc.returncode == 0 and updates(calls) == []
    assert "ROLL_WEB_PLATFORM_LINKS_ALREADY_ON web-1" in proc.stdout


@pytest.mark.parametrize("before_env, before_service", [
    ({**BASE_ENV, "AGENPAZ_GUEST_CART_ENABLED": "0"}, None),
    ({**BASE_ENV, "AGENPAZ_BROWSER_CART_MODE": "portable"}, None),
    ({**BASE_ENV, "AGENPAZ_PARTNER_SESSION_VERIFIED": "1"}, None),
    ({**BASE_ENV, "AGENPAZ_BIGCOMMERCE_LINK_ENABLED": "0"}, None),
    ({**BASE_ENV, "PIVOTA_COMMIT_SHA": "c" * 40}, None),
    (None, service("web-1", BASE_ENV, image=IMAGE.replace(SHA, "c" * 40))),
    (None, service("web-1", BASE_ENV, created="web-3")),
    (None, service("web-1", BASE_ENV, traffic=[{"latestRevision": True, "percent": 90, "revisionName": "web-1"},
                                                {"revisionName": "web-0", "percent": 10}])),
    (None, service("web-1", {**BASE_ENV, "AGENPAZ_GUEST_CART_ENABLED": "1"})),
])
def test_refuses_without_changing_anything(tmp_path, before_env, before_service):
    proc, calls = run_rollout(tmp_path, before=before_env, before_service=before_service)
    assert proc.returncode == 1 and updates(calls) == [] and "update-traffic" not in calls
    assert "::error::" in proc.stdout


@pytest.mark.parametrize("case", ["merchants", "digest", "template_only", "extra_env", "browser", "errors", "update_fails"])
def test_rolls_back_to_the_previous_revision(tmp_path, case):
    on = {**BASE_ENV, **{name: "1" for name in TARGETS}}
    kwargs = {
        "merchants": {"after": {**on, "A2A_WOO_MERCHANTS": "other.example"}},
        "digest": {"after_rev": revision(on, digest=DIGEST.replace("b" * 64, "d" * 64))},
        "template_only": {"after_rev": revision(BASE_ENV)},
        "extra_env": {"after": {**on, "SOMETHING_ELSE": "x"}},
        "browser": {"after": {**on, "AGENPAZ_BROWSER_CART_MODE": "portable"}},
        "errors": {"errors": 4},
        "update_fails": {"update_rc": 1},
    }[case]
    proc, calls = run_rollout(tmp_path, **kwargs)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "run services update-traffic web --project=pivota-prod --region=us-west1 --quiet --to-revisions=web-1=100" in calls
    # The template loses the switches too, so the next CONFIG=preserve deploy cannot bring them back.
    restore = [line for line in updates(calls) if "--remove-env-vars=" in line]
    assert restore == ["run services update web --project=pivota-prod --region=us-west1 --quiet --no-traffic "
                       "--remove-env-vars=A2A_WOO_CHECKOUT_LINK_ENABLED,AGENPAZ_BIGCOMMERCE_LINK_ENABLED,"
                       "AGENPAZ_STRUCTURED_LINK_ENABLED"]
    assert "ROLL_WEB_PLATFORM_LINKS_ROLLED_BACK web-1" in proc.stdout
    assert "ROLL_WEB_PLATFORM_LINKS_DONE" not in proc.stdout


def test_three_errors_are_tolerated(tmp_path):
    proc, calls = run_rollout(tmp_path, errors=3)
    assert proc.returncode == 0 and "update-traffic" not in calls
    assert "ROLL_WEB_PLATFORM_LINKS_5XX 3" in proc.stdout


def test_deploy_runs_it_only_on_its_rollout_merge_after_web_serves_the_commit():
    steps = yaml.safe_load(DEPLOY.read_text())["jobs"]["deploy"]["steps"]
    names = [step.get("name") for step in steps]
    at = names.index("Turn on web's product-link switches on their rollout merge")
    assert names[at - 1] == "Confirm production is serving the new commit"
    assert names.index("Deploy web") < at
    step = steps[at]
    assert step["if"] == "${{ github.event_name == 'push' && needs.test-gate.outputs.promote == '1' }}"
    assert "rollout=infra/gcp/roll_web_platform_links.sh" in step["run"]
    assert 'git diff --name-only --diff-filter=AM "$SHA^" "$SHA" -- "$rollout"' in step["run"]
    assert 'bash "src/$rollout"' in step["run"]


@pytest.mark.parametrize("registry", ["sha256:" + "d" * 64, "", "not-a-digest"])
def test_refuses_when_the_serving_image_is_not_the_one_pushed_for_this_commit(tmp_path, registry):
    proc, calls = run_rollout(tmp_path, registry=registry)
    assert proc.returncode == 1 and updates(calls) == [] and "update-traffic" not in calls
    assert "::error::" in proc.stdout


@pytest.mark.parametrize("image, ok", [
    (IMAGE, True),  # recorded by its tag
    (DIGEST, True),  # recorded by digest, as prod does
    ("us-west1-docker.pkg.dev/pivota-shared/pivota/backend@sha256:" + "d" * 64, False),  # another image
    (IMAGE.replace(SHA, "c" * 40), False),  # another commit's tag
])
def test_the_serving_revision_must_run_this_commits_image(tmp_path, image, ok):
    on = {**BASE_ENV, **{name: "1" for name in TARGETS}}
    proc, calls = run_rollout(tmp_path, before_rev=revision(BASE_ENV, image=image), after_rev=revision(on, image=image))
    assert (proc.returncode == 0) is ok, proc.stdout + proc.stderr
    assert (len(updates(calls)) == 1) is ok


def test_a_tag_whose_digest_moved_is_refused(tmp_path):
    # The revision names the tag, but runs other bytes than the registry now holds for it.
    moved = "us-west1-docker.pkg.dev/pivota-shared/pivota/backend@sha256:" + "d" * 64
    proc, calls = run_rollout(tmp_path, before_rev=revision(BASE_ENV, image=IMAGE, digest=moved))
    assert proc.returncode == 1 and updates(calls) == [] and "update-traffic" not in calls


@pytest.mark.parametrize("failure", ["pin", "remove", "stale_template", "wrong_traffic"])
def test_incomplete_rollback_never_reports_restoration(tmp_path, failure):
    proc, calls = run_rollout(tmp_path, errors=4, failure=failure)
    assert proc.returncode != 0 and "update-traffic" in calls
    assert "ROLL_WEB_PLATFORM_LINKS_ROLLBACK_INCOMPLETE web-1" in proc.stdout
    assert "ROLL_WEB_PLATFORM_LINKS_ROLLED_BACK" not in proc.stdout
    assert "ROLL_WEB_PLATFORM_LINKS_DONE" not in proc.stdout


@pytest.mark.parametrize("failure", ["duplicate_env", "invalid_json", "audit_write"])
def test_unexpected_verification_failure_rolls_back_once(tmp_path, failure):
    after = revision({**BASE_ENV, **{name: "1" for name in TARGETS}})
    if failure == "duplicate_env":
        after["spec"]["containers"][0]["env"].append({"name": TARGETS[0], "value": "1"})
    proc, calls = run_rollout(tmp_path, after_rev=after, failure=failure)
    assert proc.returncode != 0 and calls.count("update-traffic") == 1
    assert calls.count("--remove-env-vars=") == 1
    assert "ROLL_WEB_PLATFORM_LINKS_ROLLED_BACK web-1" in proc.stdout
    assert "ROLL_WEB_PLATFORM_LINKS_DONE" not in proc.stdout


def test_rollback_preserves_a_preexisting_switch(tmp_path):
    before = {**BASE_ENV, TARGETS[0]: "1"}
    proc, calls = run_rollout(tmp_path, before=before, errors=4)
    assert proc.returncode == 1
    assert "ROLL_WEB_PLATFORM_LINKS_ROLLED_BACK web-1" in proc.stdout
    [remove] = [line for line in updates(calls) if "--remove-env-vars=" in line]
    assert remove.endswith("--remove-env-vars=" + ",".join(sorted(TARGETS[1:])))

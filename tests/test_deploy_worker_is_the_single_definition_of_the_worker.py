"""The worker has ONE deploy path, and it verifies the worker before claiming success.

WHY THIS FILE EXISTS. `worker` sat 94 commits behind `web` for a month (measured
2026-09-05) because rolling it meant running setup_scheduler.sh — which also reconciles
~20 Cloud Run Jobs and every Cloud Scheduler trigger and demands a <gateway-tag>. So
nobody ran it to ship an image; they hand-copied its eight-line worker block instead, on
2026-09-02 (worker-00016-rmv) and again on 2026-09-05 (worker-00018-rm6). A critical
section that is copied by hand at the moment of use is not a definition — the copy and
the original drift, and nobody finds out until the shapes disagree in production.

So the shape now lives in infra/gcp/deploy_worker.sh, and both setup_scheduler.sh and
deploy-prod.yml call it. These tests hold that property down, and they hold down the two
invariants that make the worker the worker (exactly one instance, no traffic) plus the
one that makes its deploy honest (it asks the running process whether the scheduler
actually came up).

The behavioural cases EXECUTE the script against a stubbed `gcloud` — the script already
takes GCLOUD from the environment — because a ratchet that greps for `--max-instances 1`
passes for a file that also, later, sets it to something else.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
WORKER = REPO / "infra" / "gcp" / "deploy_worker.sh"
SCHEDULER = REPO / "infra" / "gcp" / "setup_scheduler.sh"

SHA = "a" * 40
PREV = "b" * 40
IMG = "us-west1-docker.pkg.dev/pivota-shared/pivota/backend"
# What a REVISION's image reference looks like: Cloud Run resolves the tag at revision creation,
# so `revisions describe` answers a digest, never the sha-shaped tag the deploy asked for
# (measured on prod 2026-09-06). A stub echoing a tag here let a rollback that stamped the
# digest as PIVOTA_COMMIT_SHA pass for a day.
DIGEST = "sha256:" + "d" * 64
NOT_FOUND = "ERROR: (gcloud.run.services.describe) Cannot find service [worker]"


def _gcloud_stub(tmp_path: Path, *, probe_fails: bool = False, image_missing: bool = False,
                 prev_image: str = PREV, describe_error: str = "", probe_log: str = "",
                 prev_sha_declared: bool = True, revision_image_empty: bool = False,
                 prev_sha_value: str | None = None, revision_describe_error: str = "",
                 revision_json_override: str | None = None,
                 revision_describe_fails_silently: bool = False,
                 traffic_json: str = '{"status":{"traffic":[{"revisionName":"worker-live","percent":100}]}}') -> Path:
    """A `gcloud` that records every invocation and can fail on demand.

    Recording matters more than answering: the assertions below read the RECORDED argv of
    the `run deploy` call, so they measure the flags the script actually sent rather than
    the flags its source appears to contain.
    """
    binn = tmp_path / "bin"
    binn.mkdir(exist_ok=True)
    log = tmp_path / "calls.log"
    argvlog = tmp_path / "argv.log"
    prev = f"{IMG}:{prev_image}" if prev_image else ""
    # A service that does not exist FAILS `services describe` with the not-found message; that
    # is the only thing that may send the script down the create path. An empty answer with
    # rc 0 is a different, fail-open state and is modelled separately (revision_image_empty).
    if not prev_image and not describe_error:
        describe_error = NOT_FOUND
    rev_image = "" if revision_image_empty else (f"{IMG}@{DIGEST}" if prev_image else "")
    declared = prev_image if prev_sha_value is None else prev_sha_value
    rev_env = (f'{{"name":"PIVOTA_COMMIT_SHA","value":"{declared}"}},' if prev_sha_declared else "")
    rev_error_block = (f'echo "{revision_describe_error}" >&2; exit 1; ' if revision_describe_error
                       else ('exit 1; ' if revision_describe_fails_silently else ''))
    rev_json = (f'{{"spec":{{"containers":[{{"image":"{rev_image}","env":[{rev_env}'
                f'{{"name":"PIVOTA_ENV","value":"production"}}]}}]}}}}')
    if revision_json_override is not None:
        rev_json = revision_json_override
    stub = binn / "gcloud"
    # An empty `prev` models a service that does not exist. `describe_error` models the
    # DIFFERENT thing the old code could not distinguish: the API failing for any other reason.
    describe_error_block = (
        f'echo "{describe_error}" >&2; exit 1;; *) ' if describe_error else ""
    )
    # One 100%-traffic revision, named so `run revisions describe` can answer for it. An empty
    # `prev` (service absent) still produces valid JSON; the script's not-found handling is
    # driven by `describe_error`, which is what real gcloud actually emits.
    stub.write_text(f"""#!/usr/bin/env bash
# Flatten newlines: the probe program is a multi-line `python -c` argument, and a
# line-based log would record only its first line — so an assertion about the probe's
# CONTENT would silently be reading an empty string. Measured: that is exactly what
# happened on the first run of this module.
printf '%s\\n' "${{*//$'\\n'/ }}" >> {log}
# ...and again, losslessly: args separated by \\037, calls by \\036, so a multi-line argument
# (the probe's `python -c` program) survives intact for tests that EXECUTE it.
printf '%s\\037' "$@" >> {argvlog}; printf '\\036' >> {argvlog}
case "$1 $2" in
  "artifacts docker")
      {"exit 1" if image_missing else "exit 0"} ;;
esac
if [ "$1" = run ] && [ "$2" = services ] && [ "$3" = describe ]; then
  case "$*" in
    *status.url*) echo "https://worker-xyz.a.run.app" ;;
    # The service describe now answers the TRAFFIC question, because the script resolves the
    # 100%-traffic revision rather than reading spec.template: the rollback target has to be a
    # known-good image, and the template can name a revision that never became Ready.
    *--format=json*) {describe_error_block}printf '%s\\n' '{traffic_json}' ;;
    *) {describe_error_block}printf '%s\\n' "{prev}" ;;
  esac
  exit 0
fi
if [ "$1" = run ] && [ "$2" = revisions ] && [ "$3" = describe ]; then
  {rev_error_block}case "$*" in
    *--format=json*) printf '%s\\n' '{rev_json}' ;;
    *) printf '%s\\n' "{rev_image}" ;;
  esac
  exit 0
fi
if [ "$1" = run ] && [ "$2" = jobs ] && [ "$3" = execute ]; then
  {"exit 1" if probe_fails else "exit 0"}
fi
if [ "$1" = logging ]; then
  printf '%s\\n' "{probe_log}"
  exit 0
fi
exit 0
""")
    stub.chmod(0o755)
    return binn


def _run(tmp_path: Path, *args: str, env_extra: dict | None = None, **stub_kw):
    binn = _gcloud_stub(tmp_path, **stub_kw)
    env = dict(os.environ)
    env["GCLOUD"] = str(binn / "gcloud")
    env.update(env_extra or {})
    done = subprocess.run(["bash", str(WORKER), *args], capture_output=True, text=True,
                          env=env, timeout=120)
    calls = (tmp_path / "calls.log").read_text().splitlines() if (tmp_path / "calls.log").exists() else []
    return done.returncode, done.stdout + done.stderr, calls


def _deploys(calls: list[str]) -> list[str]:
    return [c for c in calls if c.startswith("run deploy worker")]


def _argv_calls(tmp_path: Path) -> list[list[str]]:
    raw = tmp_path / "argv.log"
    if not raw.exists():
        return []
    return [[a for a in call.split("\x1f") if a]
            for call in raw.read_bytes().decode().split("\x1e")]


def _deploy_argvs(tmp_path: Path) -> list[list[str]]:
    return [a for a in _argv_calls(tmp_path) if a[:3] == ["run", "deploy", "worker"]]


def _flag(argv: list[str], name: str) -> str:
    """The VALUE of a flag, by position.

    Not a substring search, and that distinction is why this helper exists: `assert
    "--max-instances 1" in sent` is satisfied by `--max-instances 10`, so the single-instance
    invariant — the one thing that makes this the single-instance drainer — passed for a
    ten-instance deploy. Found by a mutation audit, 2026-09-05.
    """
    assert name in argv, f"{name} was not passed to gcloud run deploy: {argv}"
    return argv[argv.index(name) + 1]


# ── the shape, measured off what the script actually sends ─────────────────────────────


def test_the_worker_is_deployed_as_exactly_one_instance(tmp_path):
    """min=max=1 with concurrency 1 is not tuning, it is the definition of "the
    single-instance drainer". Two instances means two APScheduler processes, and
    APScheduler's max_instances=1 is enforced PER PROCESS — so every tick double-fires,
    including the settlement and refund lanes. The queue itself survives that (every claim
    is `FOR UPDATE SKIP LOCKED`); the third-party side effects do not."""
    code, out, calls = _run(tmp_path, "prod", SHA)
    assert code == 0, f"the happy path must succeed:\n{out}"
    argvs = _deploy_argvs(tmp_path)
    assert len(argvs) == 1, f"expected exactly one deploy, got {len(argvs)}"
    argv = argvs[0]
    # EXACT equality: `"--max-instances 1" in sent` is also true of `--max-instances 10`.
    assert _flag(argv, "--min-instances") == "1", f"min-instances: {argv}"
    assert _flag(argv, "--max-instances") == "1", f"max-instances: {argv}"
    assert _flag(argv, "--concurrency") == "1", f"concurrency: {argv}"
    assert _flag(argv, "--cpu") == "1" and _flag(argv, "--memory") == "2Gi", (
        f"the worker's cpu/memory must not drift to web's: {argv}"
    )


def test_the_worker_never_takes_public_traffic(tmp_path):
    """`--ingress internal` and no --allow-unauthenticated. The worker has no callers; an
    exposed drainer is an unauthenticated surface with a database pool behind it."""
    _, _, calls = _run(tmp_path, "prod", SHA)
    sent = _deploys(calls)[0]
    assert "--ingress internal" in sent, f"expected --ingress internal, got: {sent}"
    assert "--allow-unauthenticated" not in sent, (
        f"the worker must not be publicly invokable: {sent}"
    )
    assert "sa-worker@pivota-prod" in sent, (
        f"the worker must run as sa-worker, not the backend account: {sent}"
    )


def test_no_candidate_revision_is_created(tmp_path):
    """deploy_backend.sh ships every revision `--tag c-<sha> --no-traffic`, probes it, then
    promotes. That is right for `web` and wrong here: a 0%-traffic revision with minScale 1
    KEEPS AN INSTANCE ALIVE (deploy_backend.sh's own sweep_stale_tags comment documents
    these immortal instances), and a worker instance does work from its app lifespan rather
    than from requests. The candidate window would therefore run a second drainer."""
    _, _, calls = _run(tmp_path, "prod", SHA)
    sent = _deploys(calls)[0]
    assert "--no-traffic" not in sent and "--tag" not in sent, (
        f"a tagged 0%-traffic worker revision is a second live drainer: {sent}"
    )


def test_the_commit_is_restamped_on_every_roll(tmp_path):
    """PIVOTA_COMMIT_SHA is the ONLY source of the sha this service reports about itself —
    Cloud Run injects nothing. A roll that changed the image and left it stale would ship
    new code under the old commit, and the drift alarm would go green over that lie. A
    silent alarm is worse than a missing one, because it invites trust."""
    _, _, calls = _run(tmp_path, "prod", SHA)
    sent = _deploys(calls)[0]
    assert f"PIVOTA_COMMIT_SHA={SHA}" in sent, (
        f"the deploy did not restamp PIVOTA_COMMIT_SHA to {SHA}: {sent}"
    )


def test_preserve_mode_does_not_rewrite_the_services_configuration(tmp_path):
    """The worker carries ~242 env vars and its secret mounts. `--update-env-vars` merges
    the handful this script owns; `--set-env-vars` / `--env-vars-file` REPLACE the set and
    would drop the rest — which is how five flags were lost on the gateway on 2026-08-30."""
    _, _, calls = _run(tmp_path, "prod", SHA)
    sent = _deploys(calls)[0]
    assert "--update-env-vars" in sent, f"preserve mode must merge, not replace: {sent}"
    assert "--set-env-vars" not in sent and "--env-vars-file" not in sent, (
        f"preserve mode must not rewrite the whole environment: {sent}"
    )
    assert "--set-secrets" not in sent, (
        f"preserve mode must leave secret mounts alone: {sent}"
    )


def test_arming_the_drainers_is_refused_rather_than_ignored(tmp_path):
    """AUDIT_WORKER_ENABLED only reaches the service through the env FILE, so WORKERS is
    inert under preserve. Accepting and ignoring it would report a clean, successful deploy
    that did not do the one thing it was run for — the same trap deploy_backend.sh already
    had to add this guard for, after the cutover runbook's headline command was exactly
    `WORKERS=true ... prod <tag>`."""
    code, out, calls = _run(tmp_path, "prod", SHA, env_extra={"WORKERS": "true"})
    assert code != 0, f"WORKERS under preserve must be refused, not ignored:\n{out}"
    assert not _deploys(calls), "it must refuse BEFORE deploying anything"
    assert "AUDIT_WORKER_ENABLED" in out, (
        "the refusal must say how to actually arm the drainers, or it is just a wall"
    )


def test_an_absent_image_is_refused_before_anything_is_touched(tmp_path):
    """Cloud Run accepts a deploy naming an image that does not exist and fails minutes
    later with a generic Ready=False. Answer it here, where the error can be specific."""
    code, out, calls = _run(tmp_path, "prod", SHA, image_missing=True)
    assert code != 0, f"an absent image must be refused:\n{out}"
    assert not _deploys(calls), "nothing may be deployed once the image is known absent"


# ── the verification, which is the part that was never there ───────────────────────────


def test_the_deploy_is_verified_against_the_running_scheduler(tmp_path):
    """`gcloud run deploy` returns success as soon as the container passes its startup
    probe, and this container passes that probe whether or not the scheduler booted: the
    drainers start from the app lifespan, so a scheduler that raised on boot leaves a
    perfectly healthy HTTP server answering /health with 200. The worker emits no logs
    either (no logging config, so Python's WARNING default drops every logger.info), which
    is why "it deployed" has never been evidence that it works."""
    _, out, calls = _run(tmp_path, "prod", SHA)
    probes = [c for c in calls if c.startswith("run jobs create")]
    assert probes, "no in-VPC probe job was created — the deploy is unverified"
    assert "__scheduler_health" in probes[0], (
        f"the probe does not ask /__scheduler_health: {probes[0]}"
    )
    assert "fireable_job_count" in probes[0], (
        "the probe does not check fireable_job_count. A worker whose scheduler is RUNNING "
        "with zero fireable jobs is up and will do nothing — the exact silent failure."
    )
    assert [c for c in calls if c.startswith("run jobs execute")], (
        "the probe job was created but never executed"
    )


def test_an_unhealthy_worker_fails_the_deploy_and_is_rolled_back(tmp_path):
    """There is no candidate to hold back here, so the bad revision is already live when
    the probe answers. Reporting success would be a lie; leaving it running would be worse.
    Roll the IMAGE back rather than shifting traffic: traffic is not the control for a
    service that works from its lifespan, so update-traffic would leave the unhealthy
    instance alive and draining alongside the old one."""
    code, out, calls = _run(tmp_path, "prod", SHA, probe_fails=True)
    assert code != 0, f"a worker whose scheduler did not come up must fail the deploy:\n{out}"
    argvs = _deploy_argvs(tmp_path)
    assert len(argvs) == 2, f"expected a deploy then a rollback deploy, got {len(argvs)}"
    # THE IMAGE IS THE ROLLBACK. Asserting `PREV in <the whole line>` was satisfied by the
    # PIVOTA_COMMIT_SHA restamp alone, so a rollback that redeployed the BROKEN image while
    # stamping the old sha passed — producing exactly the "reports the sha it failed to run"
    # state this test names. Found by a mutation audit, 2026-09-05.
    assert _flag(argvs[0], "--image").endswith(f":{SHA}"), "the forward deploy shipped the wrong image"
    # BY DIGEST. The serving revision's image is `backend@sha256:...`, and that is exactly the
    # bytes that were serving, so it is the right thing to deploy on a rollback.
    assert _flag(argvs[1], "--image") == f"{IMG}@{DIGEST}", (
        f"the rollback did not redeploy the previous IMAGE: {_flag(argvs[1], '--image')}"
    )
    restamp = _flag(argvs[1], "--update-env-vars")
    assert f"PIVOTA_COMMIT_SHA={PREV}," in restamp, (
        "the rollback restamped the wrong commit — the service would report the sha it "
        f"failed to run: {restamp}"
    )
    assert "sha256" not in restamp and "d" * 64 not in restamp, (
        "the rollback derived the commit from the image reference, which is a DIGEST — the "
        f"worker would declare a 64-hex digest as its commit and the drift alarm would refuse "
        f"it forever: {restamp}"
    )


def test_a_failed_probe_with_no_previous_image_still_fails(tmp_path):
    """First deploy of the service: there is nothing to roll back to. That must not turn
    into a pass — an unverifiable deploy is not a verified one."""
    code, out, calls = _run(tmp_path, "prod", SHA, probe_fails=True, prev_image="")
    assert code != 0, f"an unhealthy first deploy must still fail:\n{out}"
    assert len(_deploys(calls)) == 1, "nothing to roll back to, so exactly one deploy"


def test_the_declared_commit_is_what_the_operator_and_the_restamp_see(tmp_path):
    """`${PREV_IMAGE##*:}` is the digest, not the commit. The line an operator reads during
    an incident, and the value a rollback stamps, must both come from the revision's DECLARED
    PIVOTA_COMMIT_SHA (`serving_env`), never from the image reference."""
    code, out, _ = _run(tmp_path, "prod", SHA)
    assert code == 0, out
    line = next(l for l in out.splitlines() if l.startswith("worker is on"))
    assert line.startswith(f"worker is on {PREV} "), (
        f"the operator-facing line did not lead with the DECLARED commit: {line!r}"
    )


def test_redeploying_the_serving_commit_does_not_roll_back_onto_itself(tmp_path):
    """Compared on the declared commit, not the image reference: PREV_IMAGE is a digest and
    IMAGE is a tag, so a string comparison is ALWAYS "different". A redeploy of the commit
    already serving, whose probe then fails, must not perform a second production deploy of
    the same bytes — the image flap this script argues against in its own comments."""
    code, out, _ = _run(tmp_path, "prod", PREV, probe_fails=True)
    assert code != 0, out
    assert "already on" in out, f"the same-commit redeploy was not recognised:\n{out}"
    argvs = _deploy_argvs(tmp_path)
    assert len(argvs) == 1, (
        f"a failed redeploy of the SAME commit rolled back onto itself: {len(argvs)} deploys"
    )


def test_a_serving_revision_with_no_declared_commit_is_refused_before_deploying(tmp_path):
    """If the revision declares no PIVOTA_COMMIT_SHA, a rollback could not restamp it
    truthfully — and prod-deploy-drift.yml already refuses this state. Refuse here too,
    before anything is touched, and say how to fix it."""
    code, out, calls = _run(tmp_path, "prod", SHA, prev_sha_declared=False)
    assert code != 0, out
    assert not _deploys(calls), "nothing may be deployed over a revision of unknown commit"
    assert "PIVOTA_COMMIT_SHA" in out and "gcloud run services update worker" in out, out


def test_an_empty_image_answer_is_not_an_absent_service(tmp_path):
    """gcloud's value() projection prints EMPTY with rc 0 when a field path does not
    resolve. The old read turned that into "the service does not exist" and deployed over a
    live worker with no rollback anchor. Both the helper and the script now refuse it."""
    code, out, calls = _run(tmp_path, "prod", SHA, revision_image_empty=True)
    assert code != 0, out
    assert not _deploys(calls), "an unreadable image is not a licence to create the service"
    assert "does not exist yet" not in out, out


@pytest.mark.parametrize(
    "kw, expect, why",
    [
        ({"describe_error": "ERROR: (gcloud.run.services.describe) PERMISSION_DENIED: nope"},
         "gcloud said:", "an API failure must be reported as gcloud's own words"),
        ({"traffic_json": '{"status":{"traffic":[{"revisionName":"a","percent":100},'
                          '{"revisionName":"b","percent":100}]}}'},
         "gcloud reported no error", "a split is the helper refusing, not gcloud failing"),
    ],
)
def test_the_refusal_names_which_failure_it_is(tmp_path, kw, expect, why):
    """Three different things land in the refusal and they used to print one message
    asserting "gcloud exited 1", false for two of them. An operator on a blocked production
    deploy needs the cause. The two branches are pinned separately so swapping them fails."""
    code, out, calls = _run(tmp_path, "prod", SHA, **kw)
    assert code != 0, out
    assert not _deploys(calls)
    assert expect in out, f"{why}:\n{out}"


# ── the probe program, EXECUTED ────────────────────────────────────────────────────────
# Everything above asserts the probe's TEXT — that the call contains "__scheduler_health",
# "fireable_job_count". That is a paraphrase, and a mutation audit proved it: replacing the
# whole verdict with `ok = True` left this module green, because those strings still appear
# in the diagnostic print(). So the program is lifted out of the recorded argv and RUN
# against a local HTTP server, once per payload the real worker can produce.


def _probe_program(tmp_path: Path) -> str:
    """The exact `python -c` program the script ships, byte for byte.

    From the LOSSLESS argv log, not the flattened line log: the latter joins the program's
    lines into one and glues the following `--quiet` onto the end, so the recovered text is a
    SyntaxError rather than the shipped program — a harness artifact that would be reported
    as a defect in the script.
    """
    _run(tmp_path, "prod", SHA)
    for args in _argv_calls(tmp_path):
        if args[:3] == ["run", "jobs", "create"]:
            for a in args:
                if a.startswith("--args=") and "^|^-c|" in a:
                    return a.split("^|^-c|", 1)[1]
    raise AssertionError("no `run jobs create` carrying a probe program was recorded")


@pytest.mark.parametrize(
    "health, build, expect_ok, why",
    [
        ({"state_name": "RUNNING", "boot_error": None, "fireable_job_count": 7,
          "worker_enabled": True}, {"full_sha": SHA}, True,
         "a healthy armed worker on the right commit is the only thing that may pass"),
        ({"state_name": "RUNNING", "boot_error": None, "fireable_job_count": 0,
          "worker_enabled": False}, {"full_sha": SHA}, False,
         "fireable_job_count 0 means _add_job registered nothing - the drainers are disarmed"),
        ({"state_name": "RUNNING", "boot_error": "boom", "fireable_job_count": 7,
          "worker_enabled": True}, {"full_sha": SHA}, False,
         "a scheduler that raised on boot still answers 200; boot_error is the only tell"),
        ({"state_name": "PAUSED", "boot_error": None, "fireable_job_count": 7,
          "worker_enabled": True}, {"full_sha": SHA}, False,
         "PAUSED fires nothing, and `running` cannot distinguish it from RUNNING"),
        ({"state_name": "RUNNING", "boot_error": None, "fireable_job_count": 7,
          "worker_enabled": True}, {"full_sha": "0" * 40}, False,
         "a stale commit means the restamp did not take"),
        ({"state_name": "RUNNING", "boot_error": None, "fireable_job_count": 7,
          "worker_enabled": True}, {}, False,
         "NO sha must fail: full_sha is None exactly when PIVOTA_COMMIT_SHA is missing, which "
         "is the 'new code under the old commit' state the restamp exists to prevent"),
        ({"state_name": "RUNNING", "boot_error": None, "fireable_job_count": 7,
          "worker_enabled": True}, {"full_sha": ""}, False,
         "an empty sha is the same absence, spelled differently"),
    ],
)
def test_the_probe_program_verdict(tmp_path, health, build, expect_ok, why):
    import http.server, json as _json, threading

    seen = {"auth": []}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            # The metadata server, which the probe must call BEFORE either endpoint — the worker
            # is not publicly invokable, so an unauthenticated request never reaches the app.
            if "computeMetadata" in self.path:
                body = b"a-fake-identity-token"
                ctype = "text/plain"
            else:
                seen["auth"].append(self.headers.get("Authorization"))
                body = _json.dumps(health if "scheduler" in self.path else build).encode()
                ctype = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        raw = _probe_program(tmp_path)
        local = f"http://127.0.0.1:{srv.server_address[1]}"
        prog = raw.replace("https://worker-xyz.a.run.app", local).replace(
            "http://metadata.google.internal", local)
        # If the stub's URL ever changes, this replace silently no-ops and the probe makes a
        # REAL outbound request to that hostname — a test that quietly stops testing, and
        # starts reaching the network from CI. Fail here instead.
        assert prog != raw, (
            "the probe's URL was not substituted; the stub's status.url no longer matches what "
            "this test replaces, and the program would have called the real hostname"
        )
        done = subprocess.run(["python3", "-c", prog], capture_output=True, text=True, timeout=60)
    finally:
        srv.shutdown()
    # The endpoints must have been called WITH the token, or the probe would 403 against the
    # real worker exactly as it did in production on 2026-09-06.
    if done.returncode == 0 or health.get("state_name"):
        assert seen["auth"] and all(a and a.startswith("Bearer ") for a in seen["auth"]), (
            f"the probe reached the endpoints without an Authorization header: {seen['auth']}"
        )
    ok = done.returncode == 0
    assert ok == expect_ok, (
        f"probe returned rc={done.returncode} (ok={ok}), expected ok={expect_ok}.\n"
        f"WHY THIS CASE EXISTS: {why}\nhealth={health}\nbuild={build}\n"
        f"output={done.stdout}{done.stderr}"
    )


def test_an_unreadable_current_image_refuses_before_deploying(tmp_path):
    """`|| true` on the describe could not tell "no such service" from "the API failed", and
    both produced an empty PREV_IMAGE. That reads as a first deploy, silently disabling the
    rollback — and a probe failure then strands production on the broken image with nothing to
    go back to. An unknown current state must refuse while refusing is still free."""
    code, out, calls = _run(tmp_path, "prod", SHA,
                            describe_error="ERROR: (gcloud.run.services.describe) INTERNAL: 500")
    assert code != 0, f"an unreadable current image must refuse:\n{out}"
    assert not _deploys(calls), (
        "it deployed anyway. The point is to refuse BEFORE the service is changed, while "
        "there is still something to roll back to."
    )


def test_a_genuinely_absent_service_is_still_created(tmp_path):
    """The counterpart, and why the test above is not merely 'refuse on any error': a real
    first deploy must still work, or the refusal has broken bootstrapping."""
    # GCLOUD'S REAL MESSAGE, measured against gcloud 581.0.0:
    #     ERROR: (gcloud.run.services.describe) Cannot find service [worker]
    # An earlier version of this test invented `... (NOT_FOUND)`, which the script's pattern
    # happened to match — so the test certified a branch that was DEAD against real gcloud.
    # An assertion about another program's output is worth exactly what it was measured against.
    code, out, calls = _run(
        tmp_path, "prod", SHA, prev_image="",
        describe_error="ERROR: (gcloud.run.services.describe) Cannot find service [worker]")
    assert code == 0, f"a genuinely absent service must still be created:\n{out}"
    assert len(_deploys(calls)) == 1


def test_a_project_level_not_found_does_not_read_as_an_absent_service(tmp_path):
    """`NOT_FOUND` also appears in `NOT_FOUND: Project ... not found`. Treating that as "the
    service does not exist" would deploy over a live worker with no rollback anchor — fail-open
    in the precise direction this guard exists to close. The pattern is scoped to a message
    naming THIS service for that reason."""
    code, out, calls = _run(
        tmp_path, "prod", SHA,
        describe_error="ERROR: (gcloud.run.services.describe) NOT_FOUND: Project pivota-typo not found")
    assert code != 0, f"a project-level not-found must refuse, not proceed:\n{out}"
    assert not _deploys(calls), "it deployed with no idea what was running"


def test_the_documented_arming_command_still_reconciles(tmp_path):
    """`WORKERS=true PAUSED=0 infra/gcp/setup_scheduler.sh prod <a> <b>` is the arming command in
    infra/gcp/README.md, and delegating the worker deploy broke it: WORKERS reaches the child
    through the ENVIRONMENT, so simply not naming it on the preserve branch changed nothing, the
    child's guard exited 2, and `set -e` killed the script before ONE Cloud Run Job or Scheduler
    trigger was reconciled.

    EXECUTED, not grepped. `assert "env -u WORKERS" in code_only` passes with that string sitting
    on the WRONG branch — verified: moving it to the apply branch restores the regression in full
    and leaves the whole module green."""
    binn = _gcloud_stub(tmp_path)
    env = dict(os.environ)
    env.update(GCLOUD=str(binn / "gcloud"), WORKERS="true", PAUSED="0",
               CLOUDSDK_CORE_PROJECT="pivota-prod")
    done = subprocess.run(
        ["bash", str(REPO / "infra" / "gcp" / "setup_scheduler.sh"), "prod", SHA, "gw" + "0" * 38],
        capture_output=True, text=True, env=env, timeout=180)
    out = done.stdout + done.stderr
    assert "has no effect under CONFIG=preserve" not in out, (
        "the documented arming command died at deploy_worker.sh's WORKERS guard — the child "
        f"inherited WORKERS from this script's environment:\n{out[-2500:]}"
    )
    calls = (tmp_path / "calls.log").read_text() if (tmp_path / "calls.log").exists() else ""
    assert "run deploy worker" in calls, (
        f"the worker was never deployed by the arming command:\n{out[-2500:]}"
    )


def test_a_probe_that_never_reached_the_app_does_not_roll_production_back(tmp_path):
    """MEASURED IN PRODUCTION, run 34012321564. The worker is --ingress internal AND not
    publicly invokable, so the in-VPC probe got `HTTP Error 403: Forbidden` from Google's front
    end — an answer about IAM, not about the scheduler — and this script rolled production back
    on it. Because PREV_IMAGE is re-read every run, repeating that on each push to main is an
    image FLAP: deploy, fail to ask, roll back, deploy again next merge.

    A rollback is a production change and must rest on evidence about production. A question we
    failed to ask is not evidence, so the new image stays and the job fails loudly instead."""
    code, out, calls = _run(tmp_path, "prod", SHA, probe_fails=True,
                            probe_log="urllib.error.HTTPError: HTTP Error 403: Forbidden")
    assert code != 0, f"an unverified deploy is not a pass:\n{out}"
    assert len(_deploys(calls)) == 1, (
        "it rolled production back on a probe that never reached the application — that is the "
        "flap this case exists to prevent"
    )
    assert "UNVERIFIED" in out and "run.invoker" in out, (
        f"the operator must be told the deploy is unverified and pointed at the IAM cause:\n{out}"
    )


def test_a_probe_that_ran_and_said_unhealthy_still_rolls_back(tmp_path):
    """The counterpart, and the reason the case above is not "never roll back". When the
    application answers and the answer is bad, that IS evidence about production, and the
    previous image goes back."""
    code, out, calls = _run(tmp_path, "prod", SHA, probe_fails=True,
                            probe_log="PROBE state=RUNNING fireable=0 worker_enabled=False boot_error=None")
    assert code != 0
    argvs = _deploy_argvs(tmp_path)
    assert len(argvs) == 2, f"a real unhealthy verdict must roll back, got {len(argvs)} deploys"
    assert _flag(argvs[1], "--image") == f"{IMG}@{DIGEST}", _flag(argvs[1], "--image")


def test_the_probe_authenticates(tmp_path):
    """Being inside the VPC satisfies INGRESS; it does not satisfy IAM. Without a token every
    request is rejected before the app sees it, which is exactly what happened on the first real
    run. deploy_backend.sh gets away with no token only because `web` is
    --allow-unauthenticated; the worker is not."""
    prog = _probe_program(tmp_path)
    assert "metadata.google.internal" in prog and "Metadata-Flavor" in prog, (
        f"the probe fetches no identity token, so it will 403 against the worker:\n{prog}"
    )
    assert "Authorization" in prog and "Bearer" in prog, (
        f"the probe fetches a token but never sends it:\n{prog}"
    )


# ── one definition ─────────────────────────────────────────────────────────────────────


def test_setup_scheduler_does_not_carry_its_own_copy_of_the_worker_deploy():
    """The whole point. Two definitions of the worker's shape drift, and the drift is
    invisible until production disagrees with the file someone was reading."""
    text = SCHEDULER.read_text()
    # STRIP COMMENTS FIRST. `"deploy_worker.sh" in text` was satisfied by the prose block
    # explaining the delegation, so a script that had stopped deploying the worker entirely
    # still passed — the "mentions it in a comment" hole this module's own docstring warns
    # about, in this module. Found by a mutation audit, 2026-09-05.
    code_only = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    assert re.search(r'deploy_worker\.sh"?\s', code_only), (
        "setup_scheduler.sh no longer CALLS deploy_worker.sh (a comment naming it does not "
        "count) — if it grew its own copy back, the shape has two definitions again."
    )
    assert '"$ENV" "$BACKEND_TAG"' in code_only, (
        "the delegation no longer passes (env, tag) in that order — deploy_worker.sh takes "
        "`staging|prod <tag>`, so swapping them deploys a tag named 'prod'."
    )
    assert "env -u WORKERS" in code_only, (
        "the preserve branch no longer unsets WORKERS for the child. WORKERS arrives through "
        "the ENVIRONMENT, so not naming it does nothing: deploy_worker.sh's guard then kills "
        "`WORKERS=true ... setup_scheduler.sh` — the documented arming command — before a "
        "single Cloud Run Job or Scheduler trigger is reconciled."
    )
    body = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    assert not re.search(r"run deploy worker\b", body), (
        "setup_scheduler.sh deploys the worker itself again, alongside deploy_worker.sh. "
        "That is the hand-copied critical section this file exists to prevent."
    )


def test_the_workflow_and_the_scheduler_script_call_the_same_file():
    """If CI rolled the worker one way and the reconcile script another, the two would
    produce different services and only one of them would be reviewed."""
    workflow = "\n".join(
        l for l in (REPO / ".github" / "workflows" / "deploy-prod.yml").read_text().splitlines()
        if not l.lstrip().startswith("#")
    )
    assert "deploy_worker.sh" in workflow, (
        "deploy-prod.yml does not call deploy_worker.sh, so CI is not using the single "
        "definition this module is holding down."
    )


@pytest.mark.parametrize("bad", [[], ["prod"], ["staging"], ["nonsense", SHA]])
def test_it_refuses_an_incomplete_or_unknown_invocation(tmp_path, bad):
    code, out, _ = _run(tmp_path, *bad)
    assert code != 0, f"`deploy_worker.sh {' '.join(bad)}` must be refused:\n{out}"


# ── one resolution, both facts; a read failure is a read failure ────────────────────────


def test_the_rollback_anchor_is_read_from_exactly_one_revision_describe(tmp_path):
    """The image and the declared commit used to come from two independent resolutions of
    the 100%-traffic revision. Two pipeline runs racing on rapid merges move traffic between
    them, so the rollback could deploy revision A's bytes stamped with revision B's commit —
    the "reports the sha it failed to run" lie, with the drift alarm green over it. One
    describe, both facts off the same JSON."""
    code, out, _ = _run(tmp_path, "prod", SHA)
    assert code == 0, out
    describes = [a for a in _argv_calls(tmp_path) if a[:3] == ["run", "revisions", "describe"]]
    assert len(describes) == 1, (
        f"expected exactly one `run revisions describe`, got {len(describes)}: {describes}"
    )
    assert "--format=json" in describes[0], describes[0]


def test_a_failed_revision_describe_is_reported_as_a_read_failure_not_a_missing_stamp(tmp_path):
    """When the second gcloud call failed, the script used to say "declares no
    PIVOTA_COMMIT_SHA" and print a `gcloud run services update` remedy — which creates a
    revision from the TEMPLATE, and in the half-finished-rollout state this file exists for
    that promotes the candidate that never became Ready. A read failure must be named as one
    and must not print that remedy."""
    code, out, calls = _run(
        tmp_path, "prod", SHA,
        revision_describe_error="ERROR: (gcloud.run.revisions.describe) 503 backend unavailable",
    )
    assert code != 0, out
    assert not _deploys(calls), "nothing may be deployed when the anchor could not be read"
    assert "503 backend unavailable" in out, f"gcloud's own words must be shown:\n{out}"
    assert "declares no PIVOTA_COMMIT_SHA" not in out, f"a read failure was misdiagnosed:\n{out}"
    assert "services update" not in out.replace("Do NOT run\n'gcloud run services update'", ""), (
        f"the roll-forward remedy was printed for a read failure:\n{out}"
    )


def test_an_empty_image_answer_says_so_rather_than_claiming_a_split(tmp_path):
    """The accurate message for an empty image reference used to be dead code, and the one
    that fired asserted a traffic split that did not exist and pointed the operator at a
    describe that would look perfectly healthy."""
    code, out, calls = _run(tmp_path, "prod", SHA, revision_image_empty=True)
    assert code != 0 and not _deploys(calls), out
    assert "empty image reference" in out, out
    assert "no single NAMED revision" not in out, f"the refusal misdescribed the state:\n{out}"


@pytest.mark.parametrize("bad", ["abc,FOO=bar", "a" * 39, "sha256:" + "d" * 64, "A" * 40 + "z", "g" * 40, "B" * 40,
                                 "b" * 40 + "\\n,FOO=bar", "\\n" + "b" * 40])
def test_a_declared_commit_that_is_not_a_sha_is_refused(tmp_path, bad):
    """PREV_SHA is interpolated into a comma-separated --update-env-vars list on rollback, so a
    stored `abc,FOO=bar` would inject FOO. And a digest-shaped value is exactly the thing this
    block exists never to stamp; refusing it here gives "not a digest" a POSITIVE check."""
    code, out, calls = _run(tmp_path, "prod", SHA, prev_sha_value=bad)
    assert code != 0, out
    assert not _deploys(calls), f"deployed over a revision whose declared commit is {bad!r}"
    assert "PIVOTA_COMMIT_SHA" in out


@pytest.mark.parametrize(
    "body",
    ["<html>502 Bad Gateway</html>", "", '{"status":{}}', '{"spec":{"containers":[]}}', "[]"],
)
def test_an_unparseable_revision_answer_is_a_read_failure_not_a_missing_stamp(tmp_path, body):
    """`revisions describe` exiting 0 with a body that is not the revision (an HTML 502, an
    empty body, a list, a JSON without containers) used to be read as "empty image", and — had
    two blocks ever been reordered — as "declares no PIVOTA_COMMIT_SHA" with the roll-forward
    remedy. A parse failure is a READ failure: named as one, no remedy printed."""
    code, out, calls = _run(tmp_path, "prod", SHA, revision_json_override=body)
    assert code != 0, out
    assert not _deploys(calls), "nothing may be deployed when the anchor could not be parsed"
    assert "could not parse" in out, out
    assert "declares no PIVOTA_COMMIT_SHA" not in out and "empty image reference" not in out, out
    assert "PIVOTA_COMMIT_SHA=<" not in out, f"the roll-forward remedy was printed for a parse failure:\n{out}"


def test_a_failed_revision_describe_with_no_stderr_still_names_itself(tmp_path):
    """The sibling branch forty lines up learned this the hard way: a non-zero exit with an
    empty stderr must not print an empty-bodied "gcloud said:". Still a read failure, still no
    roll-forward remedy."""
    code, out, calls = _run(tmp_path, "prod", SHA, revision_describe_fails_silently=True)
    assert code != 0 and not _deploys(calls), out
    assert "reported no error" in out, out
    assert "gcloud said:" not in out, out
    assert "PIVOTA_COMMIT_SHA=<" not in out, out


# ── the tag is an INPUT this script writes, so it is validated like the stamp it reads ──────


@pytest.mark.parametrize(
    "tag, why",
    [
        ("abc,FOO=bar,AUDIT_WORKER_ENABLED=true", "a comma in the tag injects env vars through the restamp"),
        ("a b", "whitespace is not an image tag"),
        ("latest", "the floating tag stamps no real commit"),
        ("a" * 39, "prod needs the full 40-hex commit the drift alarm compares against main"),
        ("A" * 40, "uppercase is refused by the alarm; refuse it here too"),
        ("sha256:" + "d" * 64, "a digest is not a commit"),
    ],
)
def test_a_tag_that_is_not_a_full_commit_sha_is_refused_on_prod(tmp_path, tag, why):
    code, out, calls = _run(tmp_path, "prod", tag)
    assert code != 0, f"{why}:\n{out}"
    assert not _deploys(calls), f"nothing may be deployed with tag {tag!r}"
    assert not [c for c in calls if c.startswith("run services describe")] or "refusing" in out or "needs a full" in out, out


def test_staging_accepts_a_locally_built_tag_with_a_note(tmp_path):
    """Staging is routinely fed local build tags, so a non-sha is a NOTE there, not a refusal."""
    code, out, calls = _run(tmp_path, "staging", "local-build.7")
    assert code == 0, out
    assert "not a 40-character sha" in out, out
    assert len(_deploys(calls)) == 1


def test_staging_refuses_the_floating_tag_on_its_own(tmp_path):
    """On prod `latest` is also refused by the 40-hex rule — two guards, one door — so the
    floating-tag arm is pinned where it is the ONLY guard: staging."""
    code, out, calls = _run(tmp_path, "staging", "latest")
    assert code != 0 and not _deploys(calls), out
    assert "floating tag" in out, out


def test_staging_still_refuses_an_injection_shaped_tag(tmp_path):
    """The comma refusal is environment-independent because the interpolation is: the tag is
    written into a comma-separated --update-env-vars list in staging exactly as in prod.
    (One `_run` per test: the stub's call log is per tmp_path and accumulates.)"""
    code, out, calls = _run(tmp_path, "staging", "abc,FOO=bar")
    assert code != 0 and not _deploys(calls), out
    assert "refusing image tag" in out, out


_RETENTION_BASE = "93a22d77238c8e1493044c2e1ea8b85bf85c7e26"
_RETENTION_ENV = {"CUTOVER_WORKER_RETENTION": "true", "GITHUB_SHA": SHA}


def _retention_revision(**changes):
    import json
    env = dict(PIVOTA_COMMIT_SHA=_RETENTION_BASE, PIVOTA_ENV="production",
               PIVOTA_SERVICE_NAME="worker", AUDIT_WORKER_ENABLED="true")
    env.update(changes)
    return json.dumps({"spec": {"containers": [{"image": f"{IMG}@{DIGEST}", "env": [
        {"name": k, "value": v} for k, v in env.items()
    ]}]}})


@pytest.mark.parametrize("failure", [False, True])
def test_worker_retention_transition_and_rollback(tmp_path, failure):
    rc, out, _ = _run(tmp_path, "prod", SHA, env_extra=_RETENTION_ENV,
                      revision_json_override=_retention_revision(), probe_fails=failure)
    assert (rc != 0) == failure, out
    args = _deploy_argvs(tmp_path)
    assert len(args) == 1 + failure
    update = _flag(args[0], "--update-env-vars").split(",")
    assert update.count("WORKER_DEAL_RETENTION_ENABLED=true") == 1
    assert not any("PAUSED" in item or "VERIFIER" in item for item in update)
    if failure:
        assert _flag(args[1], "--remove-env-vars") == "WORKER_DEAL_RETENTION_ENABLED"
        assert _RETENTION_BASE in _flag(args[1], "--update-env-vars")


@pytest.mark.parametrize("env", [{}, {"CUTOVER_WORKER_RETENTION": "false"}])
def test_normal_roll_never_arms_cleanup(tmp_path, env):
    rc, out, _ = _run(tmp_path, "prod", SHA, env_extra=env,
                      revision_json_override=_retention_revision())
    assert rc == 0, out
    assert "WORKER_DEAL_RETENTION_ENABLED" not in _flag(_deploy_argvs(tmp_path)[0], "--update-env-vars")


@pytest.mark.parametrize("changes", [
    {"PIVOTA_COMMIT_SHA": PREV}, {"AUDIT_WORKER_ENABLED": "false"},
    {"PIVOTA_SERVICE_NAME": "web"}, {"PIVOTA_ENV": "staging"},
    {"WORKER_DEAL_RETENTION_ENABLED": "false"}, {"SCHEDULER_JOB_ALLOWLIST": "other"},
    {"DEAL_CODE_RETENTION_PAUSED": "true"},
])
def test_worker_retention_refuses_drift(tmp_path, changes):
    rc, _, _ = _run(tmp_path, "prod", SHA, env_extra=_RETENTION_ENV,
                    revision_json_override=_retention_revision(**changes))
    assert rc != 0 and not _deploy_argvs(tmp_path)


@pytest.mark.parametrize("environment, tag", [("staging", SHA), ("prod", PREV)])
def test_worker_retention_requires_prod_and_matching_commit(tmp_path, environment, tag):
    rc, _, _ = _run(tmp_path, environment, tag, env_extra=_RETENTION_ENV,
                    revision_json_override=_retention_revision())
    assert rc != 0 and not _deploy_argvs(tmp_path)


def test_only_original_main_push_can_request_worker_retention():
    import yaml
    jobs = yaml.safe_load((REPO / ".github/workflows/deploy-prod.yml").read_text())["jobs"]
    steps = [step for job in jobs.values() for step in job.get("steps", [])
             if "CUTOVER_WORKER_RETENTION" in step.get("env", {})]
    assert len(steps) == 1 and steps[0] in jobs["deploy-worker"]["steps"]
    expr = steps[0]["env"]["CUTOVER_WORKER_RETENTION"]
    assert "||" not in expr
    for term in ["github.event_name == 'push'", "github.ref == 'refs/heads/main'",
                 "github.repository == 'pengxu9-rgb/pivota-backend'", "github.ref_protected",
                 "github.run_attempt == 1", f"github.event.before == '{_RETENTION_BASE}'"]:
        assert term in expr


_GROWTH_BASE = "aedb99cd5d2b6a0d130911762d38ce20f213bcbc"
_GROWTH_ENV = {"PAUSE_CATALOG_GROWTH": "true", "GITHUB_SHA": SHA}


def _growth_revision(**changes):
    env = dict(PIVOTA_COMMIT_SHA=_GROWTH_BASE, CATALOG_ONBOARD_ENABLED="true",
               WORKER_DEAL_RETENTION_ENABLED="true")
    return _retention_revision(**{**env, **changes})


@pytest.mark.parametrize("failure", [False, True])
def test_pause_growth_and_restore_prior_presence_on_rollback(tmp_path, failure):
    rc, out, _ = _run(tmp_path, "prod", SHA, env_extra=_GROWTH_ENV,
                      revision_json_override=_growth_revision(), probe_fails=failure)
    assert (rc != 0) == failure, out
    args = _deploy_argvs(tmp_path)
    assert len(args) == 1 + failure
    updated = _flag(args[0], "--update-env-vars").split(",")
    assert [v for v in updated if v.startswith(("CATALOG_", "RETAILER_", "WORKER_", "RELGRAPH_"))] == [
        "CATALOG_ONBOARD_ENABLED=false", "RETAILER_INGEST_WEEKLY_REENQUEUE_ENABLED=false"]
    if failure:
        assert "CATALOG_ONBOARD_ENABLED=true" in _flag(args[1], "--update-env-vars").split(",")
        assert _flag(args[1], "--remove-env-vars") == "RETAILER_INGEST_WEEKLY_REENQUEUE_ENABLED"


@pytest.mark.parametrize("changes", [
    {"PIVOTA_COMMIT_SHA": PREV}, {"AUDIT_WORKER_ENABLED": "false"}, {"PIVOTA_SERVICE_NAME": "web"},
    {"CATALOG_ONBOARD_ENABLED": "false"}, {"RETAILER_INGEST_WEEKLY_REENQUEUE_ENABLED": "true"},
    {"WORKER_DEAL_RETENTION_ENABLED": "false"}, {"DEAL_CODE_RETENTION_PAUSED": "true"},
    {"SCHEDULER_JOB_ALLOWLIST": "other"},
])
def test_catalog_pause_refuses_drift(tmp_path, changes):
    rc, _, _ = _run(tmp_path, "prod", SHA, env_extra=_GROWTH_ENV,
                    revision_json_override=_growth_revision(**changes))
    assert rc != 0 and not _deploy_argvs(tmp_path)


def test_pause_only_on_first_protected_main_transition(tmp_path):
    import yaml
    jobs = yaml.safe_load((REPO / ".github/workflows/deploy-prod.yml").read_text())["jobs"]
    steps = [step for job in jobs.values() for step in job.get("steps", [])
             if "PAUSE_CATALOG_GROWTH" in step.get("env", {})]
    assert len(steps) == 1 and steps[0] in jobs["deploy-worker"]["steps"]
    expression = steps[0]["env"]["PAUSE_CATALOG_GROWTH"]
    assert "||" not in expression
    for guard in ["github.event_name == 'push'", "github.ref == 'refs/heads/main'",
                  "github.repository == 'pengxu9-rgb/pivota-backend'", "github.ref_protected",
                  "github.run_attempt == 1", f"github.event.before == '{_GROWTH_BASE}'"]:
        assert guard in expression
    rc, out, _ = _run(tmp_path, "prod", SHA, revision_json_override=_growth_revision())
    assert rc == 0, out
    assert "CATALOG_ONBOARD" not in _flag(_deploy_argvs(tmp_path)[0], "--update-env-vars")

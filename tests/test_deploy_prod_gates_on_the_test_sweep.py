"""`deploy prod` must not ship a commit whose test sweep is red, or absent.

MEASURED 2026-09-03, which is why this file exists. `Backend Test Sweep` concluded
FAILURE on main for six consecutive commits — d2cbc8ae5, f624e3b0e, a11521e99,
eb4a298d3, 4a45c5d55, 61b97f8bd — and `deploy prod` ran on the same commits and
concluded SUCCESS on every one it was not concurrency-cancelled out of. Production
took three deploys in thirty-three minutes off a red suite, and no workflow, alarm
or check anywhere in the repo said so, because the deploy had no `needs:` at all.

WHY THE TESTS BELOW MOSTLY EXECUTE THE GATE RATHER THAN DESCRIBE IT. A workflow
ratchet that only greps for strings is a paraphrase of the file, and it passes for
any rewrite that keeps the vocabulary while inverting the logic — a deny-list of
"bad" conclusions reads identically to an allow-list of `success` and ships on the
one conclusion nobody enumerated. So this module lifts the gate's script OUT of
`deploy-prod.yml` and RUNS it, against a stubbed `gh`, once per conclusion GitHub
can produce. What is asserted is the exit code, which is the thing `needs:` reads.

The three structural facts a running script cannot show — that the deploy job
`needs:` the gate, that the gate resolves the same SHA the deploy ships, and that
the poll deadline sits above the timeouts of the workflows it waits for — are
asserted off the parsed YAML.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO / ".github" / "workflows"
DEPLOY = WORKFLOWS / "deploy-prod.yml"

GATE_JOB = "test-gate"
DEPLOY_JOB = "deploy"

# EVERY job that puts code into production, not just `web`'s. Added 2026-09-05 with the
# worker and proof-issuer jobs: a second deploying job that does not `needs:` the gate
# reopens the 2026-09-03 finding one service over, and a ratchet written around the single
# name `deploy` would not have noticed. Discovered rather than listed — see
# test_every_deploying_job_is_covered_by_this_module, which fails if a job deploys
# something and is not in here.
DEPLOY_JOBS = ("deploy", "deploy-worker", "deploy-proof-issuer")

# The workflow FILES whose `name:` the gate must require. The names themselves are
# never written here — they are read out of those files, so renaming a workflow
# without updating the gate's list fails this module instead of quietly turning the
# gate into a wait for a workflow that no longer publishes under that name.
REQUIRED_WORKFLOW_FILES = (
    WORKFLOWS / "backend-test-sweep.yml",
    WORKFLOWS / "postgres-dialect-gate.yml",
)

# Everything GitHub can conclude a run with. Only `success` may release the deploy;
# the rest are here so a regression that special-cases one of them is caught by name
# rather than by hoping the parametrisation happened to cover it.
BLOCKING_CONCLUSIONS = (
    "failure",
    "cancelled",
    "timed_out",
    "skipped",
    "action_required",
    "stale",
    "startup_failure",
    "neutral",
    # NOT a real conclusion. It is the whole point: a gate written as an allow-list
    # blocks on a string it has never seen, and a gate written as a deny-list ships.
    "a_conclusion_github_has_not_invented_yet",
)

# A run that exists but has not finished, and a run that does not exist at all.
# Both are SILENCE, and silence must block.
NON_REPORTING_STATES = ("queued", "in_progress", "absent")


def _doc() -> dict:
    return yaml.safe_load(DEPLOY.read_text())


def _jobs() -> dict:
    jobs = _doc().get("jobs") or {}
    assert isinstance(jobs, dict) and jobs, f"{DEPLOY.name} declares no jobs"
    return jobs


def _triggers() -> dict:
    doc = _doc()
    # PyYAML reads the bare key `on:` as the boolean True (YAML 1.1).
    trigger = doc.get(True) if True in doc else doc.get("on")
    if isinstance(trigger, list):
        return {t: {} for t in trigger}
    return trigger if isinstance(trigger, dict) else {}


def _gate_script() -> str:
    """The gate's Python, lifted out of the workflow so the tests can run it.

    Fails loudly when it cannot find it. An empty extraction would run nothing, exit
    0, and turn every "must block" case red for the wrong reason while the "releases
    on success" case stayed green — the vacuous-harness shape.
    """
    jobs = _jobs()
    assert GATE_JOB in jobs, (
        f"{DEPLOY.name} has no `{GATE_JOB}` job. The production deploy is not "
        "waiting for any test workflow — this is the 2026-09-03 finding."
    )
    bodies = [
        step["run"]
        for step in (jobs[GATE_JOB].get("steps") or [])
        if isinstance(step, dict) and isinstance(step.get("run"), str)
        and "<<'PY'" in step["run"]
    ]
    assert len(bodies) == 1, (
        f"expected exactly one heredoc step in `{GATE_JOB}`, found {len(bodies)}"
    )
    body = bodies[0]
    start = body.index("<<'PY'") + len("<<'PY'\n")
    end = body.rindex("\nPY")
    script = body[start:end]
    assert len(script.splitlines()) > 50, (
        "the extracted gate script is implausibly short — extraction broke, and "
        "every case below would be measuring an empty file"
    )
    return script


def _required_names() -> list[str]:
    """The workflow names the gate's own script says it requires."""
    match = re.search(r"^REQUIRED = \(([^)]*)\)", _gate_script(), re.M)
    assert match, "the gate script declares no REQUIRED tuple of workflow names"
    return re.findall(r'"([^"]+)"', match.group(1))


# ── structure ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("job", DEPLOY_JOBS)
def test_the_deploy_job_waits_for_the_gate(job):
    jobs = _jobs()
    assert job in jobs, f"{DEPLOY.name} no longer has a `{job}` job"
    needs = jobs[job].get("needs")
    needs = [needs] if isinstance(needs, str) else (needs or [])
    assert GATE_JOB in needs, (
        f"the `{job}` job does not `needs: [{GATE_JOB}]`, so it runs "
        "regardless of whether the tests passed. Measured 2026-09-03: three "
        "production deploys off a red Backend Test Sweep."
    )


@pytest.mark.parametrize("job", DEPLOY_JOBS)
def test_nothing_lets_the_deploy_outvote_the_gate(job):
    """A `needs:` plus `if: always()` is a gate with the wires cut."""
    condition = str(_jobs()[job].get("if") or "")
    assert "always(" not in condition.replace(" ", ""), (
        f"the `{job}` job carries `{condition}` — `always()` makes it run "
        "even when the gate it needs failed, which is not a gate."
    )


def test_every_deploying_job_is_covered_by_this_module():
    """DEPLOY_JOBS must not fall behind the workflow.

    A new job that ships a service and is not in that tuple is untested by every case
    above — and it would look fine, because the parametrisation would simply not mention
    it. Detect deploying jobs by what they RUN rather than by name: the gap this closes
    was created by adding services, and the next one will be too."""
    marks = ("deploy_backend.sh", "deploy_worker.sh", "run deploy", "builds submit")
    for name, job in _jobs().items():
        body = yaml.dump(job)
        if any(m in body for m in marks):
            assert name in DEPLOY_JOBS, (
                f"job `{name}` deploys something but is not in DEPLOY_JOBS, so nothing "
                "here checks that it waits for the test gate."
            )


@pytest.mark.parametrize("job", [j for j in DEPLOY_JOBS if j != "deploy"])
def test_the_other_services_wait_for_web(job):
    """web first, deliberately. All three run the same image against the same database, so
    a commit is half-shipped between them either way; ordering them behind `web` means the
    lag always points the same direction — the direction the drift alarm names and a human
    reads first. The reverse (a worker running a commit `web` failed to take) is the same
    drift with nothing accustomed to reading it."""
    needs = _jobs()[job].get("needs") or []
    needs = [needs] if isinstance(needs, str) else needs
    assert DEPLOY_JOB in needs, (
        f"`{job}` does not `needs: [{DEPLOY_JOB}]`. It would then race web's deploy and "
        "could put a commit on the worker that never reached the public API."
    )


@pytest.mark.parametrize("job", [j for j in DEPLOY_JOBS if j != "deploy"])
def test_a_candidate_does_not_deploy_the_other_services(job):
    assert _jobs()[job]["if"] == "${{ needs.test-gate.outputs.promote == '1' }}"


def test_web_uses_the_same_resolved_mode_to_deploy_and_verify():
    jobs = _jobs()
    assert jobs[GATE_JOB]["outputs"]["promote"] == "${{ steps.release-mode.outputs.promote }}"
    deploy = jobs[DEPLOY_JOB]
    assert deploy["env"]["PROMOTE_FLAG"] == "${{ needs.test-gate.outputs.promote }}"
    steps = {step.get("name"): step for step in deploy["steps"]}
    assert 'PROMOTE="$PROMOTE_FLAG"' in steps["Deploy web"]["run"]
    assert steps["Confirm production is serving the new commit"]["if"] == "${{ needs.test-gate.outputs.promote == '1' }}"
    assert steps["Candidate summary"]["if"] == "${{ needs.test-gate.outputs.promote == '0' }}"
    assert _triggers()["workflow_dispatch"]["inputs"]["promote"]["default"] is False


@pytest.mark.parametrize(
    ("event", "push_mode", "manual", "promote"),
    [
        ("push", "", "false", "1"),
        ("push", "promote", "false", "1"),
        ("push", "candidate", "false", "0"),
        ("push", "candidate", "true", "0"),
        ("push", "CANDIDATE", "false", None),
        ("push", "candidate ", "false", None),
        ("push", "true", "false", None),
        ("workflow_dispatch", "candidate", "true", "1"),
        ("workflow_dispatch", "promote", "false", "0"),
        ("workflow_dispatch", "invalid", "false", "0"),
        ("workflow_dispatch", "candidate", "", None),
        ("pull_request", "candidate", "false", None),
    ],
)
def test_release_mode_executes_the_workflow_resolution(tmp_path, event, push_mode, manual, promote):
    step = next(step for step in _jobs()[GATE_JOB]["steps"] if step.get("id") == "release-mode")
    assert step["env"]["PUSH_MODE"] == "${{ vars.PRODUCTION_PUSH_MODE }}"
    output = tmp_path / "output"
    summary = tmp_path / "summary"
    env = {
        **os.environ,
        "GITHUB_EVENT_NAME": event,
        "PUSH_MODE": push_mode,
        "MANUAL_PROMOTE": manual,
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(summary),
    }
    result = subprocess.run(["bash", "-c", step["run"]], env=env, capture_output=True, text=True, timeout=15)
    if promote is None:
        assert result.returncode != 0
        assert not output.exists()
    else:
        assert result.returncode == 0, result.stderr
        assert output.read_text() == f"promote={promote}\n"
        assert ("candidate" if promote == "0" else "promote") in summary.read_text()


@pytest.mark.parametrize("value", ("", "invalid"))
def test_an_unresolved_mode_blocks_deploy_before_gcloud(value):
    first = _jobs()[DEPLOY_JOB]["steps"][0]
    result = subprocess.run(
        ["bash", "-c", first["run"]],
        env={**os.environ, "PROMOTE_FLAG": value}, capture_output=True, timeout=15,
    )
    assert result.returncode != 0


@pytest.mark.parametrize(("promote", "minimum"), [("0", "0"), ("1", "2")])
def test_only_workflow_candidates_override_the_revision_minimum(tmp_path, promote, minimum):
    step = next(step for step in _jobs()[DEPLOY_JOB]["steps"] if step.get("name") == "Deploy web")
    script = tmp_path / "infra/gcp/deploy_backend.sh"
    script.parent.mkdir(parents=True)
    script.write_text('#!/bin/bash\nprintf "%s %s %s\\n" "$CONFIG" "$PROMOTE" "$MIN_INSTANCES"\n')
    script.chmod(0o755)
    result = subprocess.run(
        ["bash", "-c", step["run"]], cwd=tmp_path,
        env={**os.environ, "PROMOTE_FLAG": promote, "MIN_INSTANCES": "2", "SHA": "fixture-sha"},
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"preserve {promote} {minimum}\n"


@pytest.mark.parametrize("job", DEPLOY_JOBS)
def test_every_deploy_runs_in_the_protected_environment(job):
    """`environment: gcp-prod` is where required reviewers attach without touching this file.
    A job that quietly drops it deploys production outside whatever protection is configured
    there, and looks identical in a diff."""
    assert _jobs()[job].get("environment") == "gcp-prod", (
        f"`{job}` is not in the `gcp-prod` environment, so it deploys production outside it."
    )


def test_the_worker_is_not_deployed_through_deploy_backend_sh():
    """deploy_backend.sh would be wrong here in three independent ways, and two of them
    fail silently — see the header of infra/gcp/deploy_worker.sh. The one that matters
    most: it ships every revision `--tag c-<sha> --no-traffic`, and a 0%-traffic revision
    with minScale 1 keeps an instance ALIVE. A worker instance drains queues from its app
    lifespan, not from requests, so the candidate window would run two drainers and
    double-fire every APScheduler tick, including the settlement lanes."""
    body = yaml.dump(_jobs()["deploy-worker"])
    assert "deploy_worker.sh" in body, "the worker job must use infra/gcp/deploy_worker.sh"
    assert "deploy_backend.sh" not in body, (
        "the worker job invokes deploy_backend.sh, which applies web's shape "
        "(min-instances 2 on a service whose whole design is exactly one process) and "
        "runs a tagged candidate revision alongside the live one."
    )


def test_the_proof_issuer_deploy_pins_the_shape_it_is_not_allowed_to_change():
    """deploy_backend.sh's constants are WEB's connection budget, recomputed 2026-08-29
    (concurrency 80 -> 20, max-instances 20 -> 10) after two pool-exhaustion outages.
    proof-issuer has run concurrency 80 / maxScale 20 since 08-27 because it has not been
    deployed since. An unpinned automatic roll would cut it from 1600 request slots to
    200 as a side effect of shipping a commit — an unreviewed capacity change nobody asked
    this workflow to make."""
    body = yaml.dump(_jobs()["deploy-proof-issuer"])
    # THE VALUES, not merely the presence of the flags. `"CONCURRENCY_LIMIT=" in body` passed
    # for `CONCURRENCY_LIMIT=20 MAX_INSTANCES=10` — which IS the 1600-to-200 request-slot cut
    # this test exists to prevent, applied, with the suite green. Found by a mutation audit,
    # 2026-09-05. These are proof-issuer's live values as measured that day; changing the
    # service's capacity means editing them here, where review can see it.
    for pin, value in (("CPU_LIMIT", "2"), ("MEMORY_LIMIT", "4Gi"), ("CONCURRENCY_LIMIT", "80"),
                       ("MIN_INSTANCES", "2"), ("MAX_INSTANCES", "20")):
        assert f"{pin}={value}" in body, (
            f"the proof-issuer job does not pin {pin}={value}. Without it the service adopts "
            "web's shape constants and is silently reshaped on every push to main."
        )
    # The entrypoint override is load-bearing for a different reason: deploy_backend.sh
    # passes RUN_COMMAND/RUN_ARGS unconditionally once either is set, and proof_issuer_main
    # also serves /health — so omitting them boots the WRONG application behind a health
    # check that answers 200 either way, and the candidate gate promotes it.
    assert "proof_issuer_main:app" in body, (
        "the proof-issuer job does not override the entrypoint, so it would deploy the "
        "main backend app onto this service behind a /health that cannot tell them apart."
    )


def test_the_gate_requires_the_sweep_and_the_dialect_gate_by_their_exact_names():
    declared = _required_names()
    for path in REQUIRED_WORKFLOW_FILES:
        name = yaml.safe_load(path.read_text())["name"]
        assert name in declared, (
            f"the gate does not require {path.name} by its `name:` ({name!r}). "
            f"It requires {declared!r}. The GitHub API keys workflow runs on that "
            "exact string, so a mismatch is a gate that waits forever or, worse, "
            "one whose required set is silently empty."
        )


@pytest.mark.parametrize("job", DEPLOY_JOBS)
def test_the_gate_resolves_the_same_sha_the_deploy_ships(job):
    """A gate that checks one commit while the handler ships another is decoration — and
    with three handlers, one of them resolving a different expression would put a
    DIFFERENT commit on that service than on the other two, which is drift manufactured by
    the pipeline itself."""
    jobs = _jobs()
    gate_sha = (jobs[GATE_JOB].get("env") or {}).get("GATE_SHA")
    deploy_sha = (jobs[job].get("env") or {}).get("SHA")
    assert gate_sha and deploy_sha, "both jobs must resolve a SHA through `env:`"
    assert gate_sha == deploy_sha, (
        "the gate and the deploy resolve DIFFERENT expressions:\n"
        f"  {GATE_JOB}.env.GATE_SHA = {gate_sha}\n"
        f"  {job}.env.SHA    = {deploy_sha}\n"
        "so the commit whose tests were checked is not the commit that ships."
    )


def test_the_deploy_does_not_read_github_sha_under_a_workflow_run_trigger():
    """Under `workflow_run`, `github.sha` is the head of the DEFAULT BRANCH, not the
    commit the triggering run tested. Swapping the trigger in without also swapping
    every `github.sha` for `github.event.workflow_run.head_sha` silently converts
    this file from "deploy what was tested" to "deploy whatever main is now"."""
    if "workflow_run" not in _triggers():
        return
    text = DEPLOY.read_text()
    assert "github.event.workflow_run.head_sha" in text and not re.search(
        r"github\.sha", text
    ), (
        "deploy-prod.yml now has a `workflow_run` trigger but still reads "
        "`github.sha`, which under that event is the default branch's head rather "
        "than the tested commit."
    )


def _critical_path_minutes(workflow: str, jobs: dict, name: str, _seen=()) -> int:
    """The longest a workflow can run up to and including job `name`: its own
    `timeout-minutes` plus the slowest chain of jobs it `needs:`.

    A MAX over single jobs stopped being the workflow's worst case on 2026-09-29, when
    the sweep became a 30-minute shard matrix followed by a 10-minute `sweep` job that
    `needs:` it. Neither job alone is 40; the run is.
    """
    assert name not in _seen, f"{workflow}: `needs:` cycle through {name}"
    job = jobs[name] or {}
    # No `timeout-minutes:` means GitHub's default of 360, which no sane
    # deadline can clear. Say so rather than silently reading it as 0.
    declared = job.get("timeout-minutes")
    assert declared is not None, (
        f"a job in {workflow} declares no `timeout-minutes`, so it may run "
        "for 360 minutes and this gate cannot wait it out. Give it one."
    )
    needs = job.get("needs") or []
    needs = [needs] if isinstance(needs, str) else needs
    upstream = max(
        (_critical_path_minutes(workflow, jobs, n, _seen + (name,)) for n in needs),
        default=0,
    )
    return int(declared) + upstream


def test_the_critical_path_sums_timeouts_along_needs():
    """Pin the helper itself, so the deadline test cannot pass by under-counting."""
    jobs = {
        "shard": {"timeout-minutes": 30},
        "merge": {"timeout-minutes": 10, "needs": "shard"},
        "side": {"timeout-minutes": 5},
    }
    assert _critical_path_minutes("w", jobs, "merge") == 40
    assert _critical_path_minutes("w", jobs, "side") == 5


def test_the_poll_deadline_sits_above_every_required_workflows_own_timeout():
    """Otherwise the gate reports `never reported` on a suite that was merely slow,
    and hard-blocks a deploy whose tests then pass — the ci-entrypoint.yml lesson."""
    match = re.search(r"^DEADLINE_MINUTES = ([0-9.]+)$", _gate_script(), re.M)
    assert match, "the gate script declares no DEADLINE_MINUTES"
    deadline = float(match.group(1))

    slowest = 0
    for path in REQUIRED_WORKFLOW_FILES:
        jobs = yaml.safe_load(path.read_text()).get("jobs") or {}
        for name in jobs:
            slowest = max(slowest, _critical_path_minutes(path.name, jobs, name))
    assert deadline > slowest, (
        f"the gate waits {deadline}m but a required workflow may run {slowest}m"
    )

    job_timeout = _jobs()[GATE_JOB].get("timeout-minutes")
    assert job_timeout is not None and job_timeout > deadline, (
        f"the gate job's timeout-minutes ({job_timeout}) must exceed its own "
        f"deadline ({deadline}), or GitHub kills the job before it can print WHICH "
        "workflow never reported."
    )


# ── the override ───────────────────────────────────────────────────────────────


def test_the_manual_override_demands_a_reason_and_is_not_the_default():
    inputs = (_triggers().get("workflow_dispatch") or {}).get("inputs") or {}
    assert "reason" in inputs, (
        "workflow_dispatch has no `reason` input, so a hand-run production deploy "
        "records nothing about why it happened."
    )
    assert inputs["reason"].get("required") is True, "`reason` must be required"

    assert "bypass_test_gate" in inputs, (
        "there is no explicit switch for skipping the gate, which means either the "
        "gate cannot be bypassed in an emergency or it is bypassed implicitly."
    )
    bypass = inputs["bypass_test_gate"]
    assert bypass.get("type") == "boolean", "the bypass must be a boolean, not free text"
    assert bypass.get("default") is False, (
        "the bypass defaults to ON — the override must never be the default path."
    )


# ── behaviour: the gate is EXECUTED, once per conclusion ────────────────────────


SHA, HEAD, OLD_MAIN = "1" * 40, "2" * 40, "3" * 40
TREE, OTHER_TREE = "a" * 40, "b" * 40


def _ended(hours_ago: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - hours_ago * 3600))


def _pr_run(workflow: str, number: int, **changes) -> dict:
    """The merged branch's own run of a required workflow: green, on SHA's exact tree."""
    return {"id": number, "name": workflow, "event": "pull_request", "head_sha": HEAD, "run_number": number,
            "status": "completed", "conclusion": "success", "head_repository": {"full_name": "owner/repo"},
            "updated_at": _ended(1), "html_url": f"https://example.invalid/pr/{number}", "artifacts": [f"tested-tree-{TREE}"], **changes}


def _both_pr_runs(**sweep_changes) -> list:
    sweep, gate = _required_names()
    return [_pr_run(sweep, 11, **sweep_changes), _pr_run(gate, 12)]


def _stub_gh(tmp_path: Path, sweep_state: str, gate_state: str = "completed:success",
             fail: bool = False, pr_runs=(), parents=(OLD_MAIN, HEAD), broken: str = "",
             push_errors=(), push_output=None, overrides=None) -> Path:
    """A `gh` that answers from states we choose, one page per run, and refuses a path the gate was not known to ask
    for. `broken`: a path holding this fails."""
    binary = tmp_path / "gh"
    if fail:
        binary.write_text('#!/bin/sh\necho "API rate limit exceeded" >&2\nexit 1\n')
        binary.chmod(0o755)
        return binary
    push = []
    for number, (name, spec) in enumerate(zip(_required_names(), (sweep_state, gate_state)), 1):
        if spec != "absent":
            status, _, conclusion = spec.partition(":")
            push.append({"id": 100 + number, "name": name, "event": "push", "status": status,
                         "head_branch": "main", "head_sha": SHA, "repository": {"full_name": "owner/repo"},
                         "conclusion": conclusion or None, "run_number": number,
                         "html_url": f"https://example.invalid/{number}"})
    answers = {
        f"repos/owner/repo/actions/runs?head_sha={SHA}&event=push&per_page=100": [{"workflow_runs": push}],
        f"repos/owner/repo/git/commits/{SHA}": [{"sha": SHA, "tree": {"sha": TREE}, "parents": [{"sha": p} for p in parents]}],
        f"repos/owner/repo/actions/runs?head_sha={OLD_MAIN}&event=pull_request&per_page=100": [{"workflow_runs": []}],
        f"repos/owner/repo/actions/runs?head_sha={HEAD}&event=pull_request&per_page=100":
            [{"workflow_runs": []}, *({"workflow_runs": [run]} for run in pr_runs)],
    }
    for run in pr_runs:
        answers[f"repos/owner/repo/actions/runs/{run['id']}/artifacts?per_page=100"] = [
            {"artifacts": [{"name": "sweep-shard-1"}]}, {"artifacts": [{"name": n} for n in run["artifacts"]]}]
    answers.update(overrides or {})
    (tmp_path / "answers.json").write_text(json.dumps(answers))
    binary.write_text(
        "#!/usr/bin/env python3\n"
        "import json, pathlib, sys\n"
        "answers = json.loads((pathlib.Path(__file__).parent / 'answers.json').read_text())\n"
        "path = sys.argv[2]\n"
        f"if path not in answers or {broken!r} and {broken!r} in path:\n"
        "    sys.exit('cannot answer ' + path)\n"
        "if 'event=push' in path:\n"
        "    assert sys.argv[1:] == ['api', path, '--paginate']\n"
        "    counter = pathlib.Path(__file__).parent / 'push-count'\n"
        "    n = int(counter.read_text()) if counter.exists() else 0\n"
        "    counter.write_text(str(n + 1))\n"
        f"    errors = {push_errors!r}\n"
        "    if n < len(errors):\n"
        # A failed page may have already written partial JSON. It must be discarded.
        "        print('{')\n"
        "        sys.exit(errors[n])\n"
        f"    output = {push_output!r}\n"
        "    if output is not None:\n"
        "        sys.stdout.write(output)\n"
        "        sys.exit(0)\n"
        "sys.stdout.write(''.join(json.dumps(page) for page in answers[path]))\n"
    )
    binary.chmod(0o755)
    return binary


def _run_gate(tmp_path: Path, sweep_state: str, *, gate_state="completed:success",
              bypass="0", reason="", fail_api=False, shorten=False, pr_runs=(), parents=(OLD_MAIN, HEAD),
              broken="", push_errors=(), push_output=None, overrides=None, event="push"):
    """Execute the SHIPPED gate script and return (exit code, output)."""
    script = _gate_script()
    if shorten:
        # Only for the states that make the gate WAIT. The substitution is asserted
        # so that a renamed constant fails here instead of silently running the real
        # thirty-minute deadline inside a unit test.
        script, count = re.subn(
            r"^DEADLINE_MINUTES = [0-9.]+$", "DEADLINE_MINUTES = 0.01", script, flags=re.M
        )
        assert count == 1, "could not shorten the gate's deadline — the constant moved"
        script, count = re.subn(
            r"^POLL_SECONDS = [0-9.]+$", "POLL_SECONDS = 0.01", script, flags=re.M
        )
        assert count == 1, "could not shorten the gate's poll interval — the constant moved"

    path = tmp_path / "gate.py"
    path.write_text(script)
    _stub_gh(tmp_path, sweep_state, gate_state, fail=fail_api, pr_runs=pr_runs, parents=parents,
             broken=broken, push_errors=push_errors, push_output=push_output, overrides=overrides)

    env = dict(os.environ)
    env.update(
        PATH=f"{tmp_path}{os.pathsep}{env['PATH']}",
        REPO="owner/repo",
        GATE_SHA=SHA,
        EVENT=event,
        GITHUB_EVENT_NAME=event,
        GITHUB_REF="refs/heads/main",
        GITHUB_SHA=SHA,
        ACTOR="ratchet",
        REASON=reason,
        BYPASS=bypass,
        GITHUB_STEP_SUMMARY=str(tmp_path / "summary.md"),
    )
    done = subprocess.run(
        [sys.executable, str(path)], capture_output=True, text=True, env=env, timeout=180
    )
    return done.returncode, done.stdout + done.stderr


def test_a_green_sweep_releases_the_deploy(tmp_path):
    code, out = _run_gate(tmp_path, "completed:success")
    assert code == 0, f"a green sweep must release the deploy, got {code}:\n{out}"


_TIMEOUT = 'Get "https://api.github.com/repos/owner/repo/actions/runs": dial tcp 192.0.2.1:443: i/o timeout'


@pytest.mark.parametrize("errors, state, expected_reads, green", [
    ((_TIMEOUT,), "completed:success", 2, True),
    ((_TIMEOUT,), "completed:failure", 2, False),
    ((_TIMEOUT,) * 3, "completed:success", 3, False),
    (("HTTP 403: forbidden",), "completed:success", 1, False),
    (("API rate limit exceeded",), "completed:success", 1, False),
])
def test_only_a_complete_fresh_push_read_can_release(tmp_path, errors, state, expected_reads, green):
    code, out = _run_gate(tmp_path, state, push_errors=errors)
    assert int((tmp_path / "push-count").read_text()) == expected_reads, out
    assert (code == 0) is green, out
    assert (tmp_path / "summary.md").exists() is green


def test_a_push_timeout_does_not_extend_the_poll_deadline(tmp_path):
    code, out = _run_gate(tmp_path, "completed:success", shorten=True, push_errors=(_TIMEOUT,), parents=(HEAD,))
    assert code != 0 and not (tmp_path / "summary.md").exists(), out
    assert int((tmp_path / "push-count").read_text()) == 1


def test_a_later_red_dialect_gate_still_blocks_prior_proof(tmp_path):
    code, out = _run_gate(tmp_path, "completed:success", gate_state="completed:failure",
                          pr_runs=_both_pr_runs(), push_errors=(_TIMEOUT,))
    assert code != 0 and "Postgres Dialect Gate concluded 'failure'" in out, out
    assert int((tmp_path / "push-count").read_text()) == 2


@pytest.mark.parametrize("output", [
    "", "{}", '{"workflow_runs":null}', '{"workflow_runs": [', '{"workflow_runs":[],"total_count":1}',
])
def test_unreadable_push_pages_block_even_with_prior_proof(tmp_path, output):
    code, out = _run_gate(tmp_path, "completed:success", pr_runs=_both_pr_runs(), push_output=output)
    assert code != 0 and not (tmp_path / "summary.md").exists(), out
    assert int((tmp_path / "push-count").read_text()) == 1


@pytest.mark.parametrize("changes", [
    {"head_sha": HEAD}, {"event": "workflow_dispatch"}, {"head_branch": "feature"},
    {"repository": {"full_name": "other/repo"}}, {"run_number": None}, {"id": None},
    {"status": None, "conclusion": "failure"}, {"status": "in_progress", "conclusion": "failure"},
])
def test_mismatched_push_verdict_is_not_pending_or_green(tmp_path, changes):
    run = dict(name=_required_names()[0], id=11, run_number=1, status="completed", conclusion="success",
               head_sha=SHA, head_branch="main", event="push", repository={"full_name": "owner/repo"})
    output = json.dumps({"workflow_runs": [{**run, **changes}]})
    code, out = _run_gate(tmp_path, "absent", pr_runs=_both_pr_runs(), push_output=output)
    assert code != 0 and "::error::" in out and not (tmp_path / "summary.md").exists(), out


@pytest.mark.parametrize("conclusion", BLOCKING_CONCLUSIONS)
def test_a_sweep_that_is_not_success_blocks_the_deploy(tmp_path, conclusion):
    code, out = _run_gate(tmp_path, f"completed:{conclusion}")
    assert code != 0, (
        f"the gate RELEASED the deploy on a sweep that concluded {conclusion!r}.\n"
        "Only `success` may release it — everything else, including a conclusion "
        f"this repo has never seen, must block.\n{out}"
    )
    assert conclusion in out, "the gate must say WHICH conclusion blocked it"


@pytest.mark.parametrize("state", NON_REPORTING_STATES)
def test_a_sweep_that_never_reports_blocks_the_deploy(tmp_path, state):
    """Silence is not success. A run still queued, a run still going, and a run that
    was never triggered at all are all absences of evidence."""
    spec = "absent" if state == "absent" else f"{state}:"
    code, out = _run_gate(tmp_path, spec, shorten=True)
    assert code != 0, (
        f"the gate RELEASED the deploy with the sweep in state {state!r} — it read "
        f"an absent verdict as a pass.\n{out}"
    )


def test_the_dialect_gate_blocks_on_its_own(tmp_path):
    """Both required workflows gate. On 2026-09-03's red commits the dialect gate
    happened to be green, so a test that only ever moves the sweep would pass for a
    gate that had quietly dropped the second workflow."""
    code, out = _run_gate(
        tmp_path, "completed:success", gate_state="completed:failure"
    )
    assert code != 0, f"a red Postgres Dialect Gate must block the deploy:\n{out}"


def test_an_unreadable_api_blocks_rather_than_releases(tmp_path):
    """An unknown test state is not a green one, and a swallowed step failure is the
    documented shape of every deploy-path trap in this repo."""
    code, out = _run_gate(tmp_path, "completed:success", fail_api=True)
    assert code != 0, f"a failing API call must block the deploy:\n{out}"


def test_the_bypass_refuses_a_token_reason(tmp_path):
    code, out = _run_gate(
        tmp_path, "completed:failure", bypass="1", reason="fix"
    )
    assert code != 0, f"the bypass accepted a three-character reason:\n{out}"


def test_the_bypass_ships_but_records_what_it_bypassed(tmp_path):
    reason = "prod is 500ing and the rollback target predates the gate"
    code, out = _run_gate(
        tmp_path, "completed:failure", bypass="1", reason=reason
    )
    assert code == 0, f"a reasoned emergency bypass must be able to ship:\n{out}"
    summary = (tmp_path / "summary.md").read_text()
    assert reason in summary and "ratchet" in summary, (
        "the bypass must record the reason and the actor in the run summary — "
        f"bypassing has to be visible, not merely possible:\n{summary}"
    )
    assert "failure" in summary, (
        "the bypass must record the STATE it overrode, not just that it happened"
    )
    assert "::warning::" in out, "the bypass must annotate the run, not pass quietly"


# ── the merged branch's own run, when it tested exactly this tree ───────────────


@pytest.mark.parametrize("state", NON_REPORTING_STATES)
def test_a_green_run_on_the_exact_tree_before_the_merge_releases_the_deploy(tmp_path, state):
    """The push run repeats every test on the same files. Not waited for; the summary names the run that counted."""
    spec = "absent" if state == "absent" else f"{state}:"
    code, out = _run_gate(tmp_path, spec, gate_state=spec, shorten=True, pr_runs=_both_pr_runs())
    assert code == 0, out
    summary = (tmp_path / "summary.md").read_text()
    assert "https://example.invalid/pr/11" in summary and "https://example.invalid/pr/12" in summary, summary


@pytest.mark.parametrize("changes", [
    {"artifacts": [f"tested-tree-{OTHER_TREE}"]},
    {"artifacts": []},
    {"artifacts": [f"tested-tree-{TREE}-old", f"x-tested-tree-{TREE}"]},
    {"conclusion": "failure"},
    {"conclusion": "cancelled"},
    {"conclusion": None, "status": "in_progress"},
    {"event": "workflow_dispatch"},
    {"head_repository": {"full_name": "someone/fork"}},
    {"head_repository": None},
    {"name": "Some Other Workflow"},
    {"updated_at": _ended(25)},
    {"updated_at": None},
], ids=["another tree", "no record", "a longer name", "red", "cancelled", "unfinished", "started by hand", "a fork",
        "no repository", "another workflow", "a day old", "no end time"])
def test_a_run_before_the_merge_that_proves_less_is_not_taken(tmp_path, changes):
    """Then the gate waits for the push run as it always did, and here that run never comes."""
    code, out = _run_gate(tmp_path, "absent", shorten=True, pr_runs=_both_pr_runs(**changes))
    assert code != 0, f"released on a run that does not prove this tree was tested:\n{out}"
    assert "never reported" in out, out


@pytest.mark.parametrize("newest_first", [True, False])
def test_only_the_newest_run_before_the_merge_counts(tmp_path, newest_first):
    """In whatever order GitHub lists them."""
    runs = _both_pr_runs() + [_pr_run(_required_names()[0], 13, conclusion="failure")]
    code, out = _run_gate(tmp_path, "absent", shorten=True, pr_runs=runs[::-1] if newest_first else runs)
    assert code != 0 and "never reported" in out, f"an older green run outvoted the newest one:\n{out}"


@pytest.mark.parametrize("broken", ["/git/commits/", "event=pull_request", "/artifacts"])
def test_an_unreadable_look_before_the_merge_only_costs_the_shortcut(tmp_path, broken):
    """A commit that is green on main (a rollback, say) does not need it; one that is not still waits."""
    code, out = _run_gate(tmp_path, "completed:success", pr_runs=_both_pr_runs(), broken=broken)
    assert code == 0 and "::warning::" in out, out
    code, out = _run_gate(tmp_path, "absent", shorten=True, pr_runs=_both_pr_runs(), broken=broken)
    assert code != 0 and "never reported" in out, out


@pytest.mark.parametrize("parents", [(HEAD,), (HEAD, OLD_MAIN), (OLD_MAIN, HEAD, "4" * 40)],
                         ids=["no merge", "the branch is not the second parent", "three parents"])
def test_only_the_branch_a_two_parent_merge_brought_in_counts(tmp_path, parents):
    code, out = _run_gate(tmp_path, "absent", shorten=True, pr_runs=_both_pr_runs(), parents=parents)
    assert code != 0 and "never reported" in out, out


@pytest.mark.parametrize("conclusion", BLOCKING_CONCLUSIONS)
def test_a_push_run_that_already_concluded_red_still_blocks(tmp_path, conclusion):
    code, out = _run_gate(tmp_path, f"completed:{conclusion}", pr_runs=_both_pr_runs())
    assert code != 0, f"a run before the merge outvoted a red one on main:\n{out}"


def test_each_required_workflow_needs_its_own_proof(tmp_path):
    """The sweep's run before the merge says nothing about the dialect gate."""
    code, out = _run_gate(tmp_path, "absent", gate_state="absent", shorten=True, pr_runs=_both_pr_runs()[:1])
    assert code != 0, out


def _squash_responses():
    # The two suites recorded their tree on the PR head. The main commit has
    # only its base as a parent, so the association must come from GitHub.
    repo = {"full_name": "owner/repo"}
    pr = {"number": 42, "state": "closed", "merged_at": _ended(0.5), "merge_commit_sha": SHA,
          "base": {"repo": repo, "ref": "main", "sha": OLD_MAIN}, "head": {"repo": repo, "sha": HEAD}}
    runs = _both_pr_runs() + [_pr_run("CI Entrypoint", 13)]
    answers = {
        f"repos/owner/repo/commits/{SHA}/pulls?per_page=100": [[pr]],
        f"repos/owner/repo/git/commits/{HEAD}": [{"sha": HEAD, "tree": {"sha": TREE}}],
        f"repos/owner/repo/actions/runs?head_sha={HEAD}&event=pull_request&per_page=100":
            [{"total_count": 3, "workflow_runs": runs[:1]}, {"total_count": 3, "workflow_runs": runs[1:]}],
    }
    for run, path in zip(runs, (*REQUIRED_WORKFLOW_FILES, WORKFLOWS / "ci-entrypoint.yml")):
        run.update(repository=repo, path=f".github/workflows/{path.name}")
        artifact = {"name": f"tested-tree-{TREE}", "expired": False,
                    "workflow_run": {"id": run["id"], "head_sha": HEAD}}
        answers[f"repos/owner/repo/actions/runs/{run['id']}/artifacts?per_page=100"] = [
            {"total_count": 1, "artifacts": [artifact]}]
    return answers


def _squash_gate(tmp_path, *, answers=None, sweep="in_progress", dialect="queued", **kwargs):
    return _run_gate(tmp_path, sweep, gate_state=dialect, shorten=True, parents=(OLD_MAIN,),
                     overrides=_squash_responses() if answers is None else answers, **kwargs)


def test_verified_squash_uses_the_two_tested_trees_while_push_jobs_run(tmp_path):
    code, out = _squash_gate(tmp_path)
    assert code == 0, out
    summary = (tmp_path / "summary.md").read_text()
    assert all(f"https://example.invalid/pr/{n}" in summary for n in (11, 12))
    assert (tmp_path / "push-count").read_text() == "1"


@pytest.mark.parametrize("change", [
    lambda links: links.clear(),
    lambda links: links.append([{**links[0][0], "number": 43}]),
    lambda links: links.append(None),
    lambda links: links[0][0].update(merged_at=None),
    lambda links: links[0][0].update(merged_at=_ended(2)),
    lambda links: links[0][0].update(merge_commit_sha=OLD_MAIN),
    lambda links: links[0][0]["base"].update(ref="staging"),
    lambda links: links[0][0]["base"].update(sha=HEAD),
    lambda links: links[0][0]["head"].update(repo={"full_name": "other/repo"}),
    lambda links: links[0][0]["base"].update(repo={"full_name": "other/repo"}),
], ids=["unlinked", "ambiguous", "malformed page", "unmerged", "tested after merge", "wrong merge",
        "wrong base", "wrong parent", "fork", "wrong repo"])
def test_squash_needs_a_unique_merged_pr_into_this_main(tmp_path, change):
    answers = _squash_responses()
    change(answers[f"repos/owner/repo/commits/{SHA}/pulls?per_page=100"])
    code, out = _squash_gate(tmp_path, answers=answers)
    assert code != 0 and "never reported" in out, out


@pytest.mark.parametrize("change", [
    {"sha": OLD_MAIN}, {"tree": {"sha": OTHER_TREE}}, {"tree": None},
])
def test_squash_verifies_the_source_commit_and_tree(tmp_path, change):
    answers = _squash_responses()
    answers[f"repos/owner/repo/git/commits/{HEAD}"][0].update(change)
    code, out = _squash_gate(tmp_path, answers=answers)
    assert code != 0 and "never reported" in out, out


@pytest.mark.parametrize("change", [
    {"event": "workflow_dispatch"}, {"path": ".github/workflows/fake.yml"},
    {"repository": {"full_name": "other/repo"}}, {"head_sha": OLD_MAIN}, {"updated_at": _ended(25)},
    {"id": 12}, {"run_number": 0}, {"status": "in_progress"}, {"conclusion": "failure"},
])
def test_squash_needs_the_correct_green_workflow_on_the_merged_head(tmp_path, change):
    answers = _squash_responses()
    pages = answers[f"repos/owner/repo/actions/runs?head_sha={HEAD}&event=pull_request&per_page=100"]
    pages[0]["workflow_runs"][0].update(change)
    code, out = _squash_gate(tmp_path, answers=answers)
    assert code != 0 and "never reported" in out, out


@pytest.mark.parametrize("change", ["missing page", "missing count", "newer failure", "no entrypoint", "entrypoint failed"])
def test_squash_needs_complete_run_history_and_green_entrypoint(tmp_path, change):
    answers = _squash_responses()
    pages = answers[f"repos/owner/repo/actions/runs?head_sha={HEAD}&event=pull_request&per_page=100"]
    if change == "missing page":
        pages.append({"total_count": 4})
    elif change == "missing count":
        del pages[0]["total_count"]
    elif change == "newer failure":
        run = pages[0]["workflow_runs"][0]
        pages[1]["workflow_runs"].append({**run, "id": 14, "run_number": 14, "conclusion": "failure"})
        for page in pages:
            page["total_count"] = 4
    elif change == "no entrypoint":
        pages[1]["workflow_runs"].pop()
        for page in pages:
            page["total_count"] = 2
    else:
        pages[1]["workflow_runs"][-1]["conclusion"] = "failure"
    code, out = _squash_gate(tmp_path, answers=answers)
    assert code != 0 and "never reported" in out, out


@pytest.mark.parametrize("change", [
    lambda page: page.update(total_count=0, artifacts=[]),
    lambda page: page.update(total_count=2),
    lambda page: page["artifacts"][0].update(expired=True),
    lambda page: page["artifacts"][0].update(name=f"tested-tree-{OTHER_TREE}"),
    lambda page: page["artifacts"][0]["workflow_run"].update(id=12),
    lambda page: page["artifacts"][0]["workflow_run"].update(head_sha=OLD_MAIN),
], ids=["missing", "partial", "expired", "other tree", "wrong run", "wrong sha"])
def test_squash_needs_both_unexpired_artifacts_from_the_right_runs(tmp_path, change):
    answers = _squash_responses()
    change(answers["repos/owner/repo/actions/runs/11/artifacts?per_page=100"][0])
    # Even if the sweep passed on main, an incomplete proof set cannot substitute for the dialect run.
    code, out = _squash_gate(tmp_path, answers=answers, sweep="completed:success")
    assert code != 0 and "never reported" in out, out


def test_manual_dispatch_cannot_use_squash_proof(tmp_path):
    code, out = _squash_gate(tmp_path, event="workflow_dispatch")
    assert code != 0 and "never reported" in out, out


def test_only_the_gate_needs_read_access_to_merged_pull_requests():
    assert _jobs()[GATE_JOB]["permissions"] == {"actions": "read", "contents": "read", "pull-requests": "read"}
    assert "pull-requests" not in _doc()["permissions"]


@pytest.mark.parametrize("broken", ["/pulls?", f"/git/commits/{HEAD}", "event=pull_request", "/artifacts"])
def test_unavailable_squash_proof_falls_back_to_green_push(tmp_path, broken):
    code, out = _squash_gate(tmp_path, broken=broken, sweep="completed:success", dialect="completed:success")
    assert code == 0 and "::warning::" in out, out


@pytest.mark.parametrize("suite", ["sweep", "dialect"])
def test_squash_proof_never_overrides_a_failed_push(tmp_path, suite):
    code, out = _squash_gate(tmp_path, **{suite: "completed:failure"})
    assert code != 0 and "concluded 'failure'" in out, out


def _last_job(path: Path) -> dict:
    """The job every other job of the split run feeds: it holds the verdict steps."""
    jobs = yaml.safe_load(path.read_text())["jobs"]
    return next(job for job in jobs.values() if job.get("needs"))


@pytest.mark.parametrize("path", REQUIRED_WORKFLOW_FILES, ids=lambda p: p.stem)
def test_each_required_workflow_records_the_tree_it_tested_after_its_verdicts(path, tmp_path):
    """The producer half: run the recording step in a real repository and compare with what the gate looks for."""
    steps = _last_job(path)["steps"]
    record, upload = steps[-2:]
    assert "if" not in record and "if" not in upload, "a failed verdict above must leave no record"
    assert "continue-on-error" not in record
    checkout = steps[0]
    assert checkout["uses"].startswith("actions/checkout@") and "ref" not in (checkout.get("with") or {})
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    (tmp_path / "a.txt").write_text("one")
    for args in (["init", "-q"], ["add", "a.txt"], ["commit", "-q", "-m", "one"]):
        subprocess.run([*git, *args], cwd=tmp_path, check=True, timeout=30)
    env_file = tmp_path / "github_env"
    subprocess.run(["bash", "-c", record["run"]], cwd=tmp_path, check=True, timeout=30,
                   env={**os.environ, "GITHUB_ENV": str(env_file)})
    tree = subprocess.run([*git, "rev-parse", "HEAD^{tree}"], cwd=tmp_path, check=True, capture_output=True,
                          text=True, timeout=30).stdout.strip()
    assert env_file.read_text() == f"TESTED_TREE={tree}\n"
    assert upload["uses"].startswith("actions/upload-artifact@")
    name = upload["with"]["name"].replace("${{ env.TESTED_TREE }}", tree)
    assert name == f"tested-tree-{tree}"
    assert "proof = f\"tested-tree-{commit['tree']['sha']}\"" in _gate_script()
    assert upload["with"]["if-no-files-found"] == "error" and (tmp_path / upload["with"]["path"]).is_file()


@pytest.mark.parametrize("path", REQUIRED_WORKFLOW_FILES, ids=lambda p: p.stem)
def test_a_pull_request_and_a_push_run_the_same_jobs_on_the_checkout_the_record_names(path):
    """The last job names ITS checkout's tree for the whole run. A job that tests another ref, or that a pull request
    skips, would make that record false, and no push run is waited for any more that would notice."""
    for name, job in yaml.safe_load(path.read_text())["jobs"].items():
        steps = job["steps"]
        checkouts = [s for s in steps if str(s.get("uses") or "").startswith("actions/checkout@")]
        assert checkouts, name
        assert all("ref" not in (s.get("with") or {}) and "repository" not in (s.get("with") or {}) for s in checkouts), name
        for item in (job, *steps):
            condition = str(item.get("if") or "")
            assert "github." not in condition, f"{name}: {item.get('name')} runs only for some events: {condition}"


def test_the_gate_may_read_commits_runs_and_artifacts():
    assert _doc()["permissions"]["actions"] == "read" and _doc()["permissions"]["contents"] == "read"

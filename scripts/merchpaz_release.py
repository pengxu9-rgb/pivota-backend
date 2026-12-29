"""Single-purpose, protected main squash. No CLI parameters or generic configuration writer."""

import base64
import copy
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from contextvars import ContextVar
from pathlib import Path

REPO = "pengxu9-rgb/pivota-backend"
SERVICE = "web"
EVENT = "push"
ACTIONS = ["migrate-345", "verify-345", "preview", "withdraw"]
REVIEWED = {
    "routes/agent_commerce_purchases.py": "d6372cc3da0e916399ef697e2d36a16cd061cb59e414966aa95565abad6194e2",
    "services/payment_orchestration/shopify_link_evidence.py": "49625613d7df37d94b5e1bff08cc240226eae050a37b404577f624e0ed443fba",
    "services/payment_orchestration/shopify_us_preview.py": "993e084faf166c83ea1fec3ad71c17dfa306b4a216f2b6fceba9afbe943822e5",
}
MARKER = "scripts/ops/merchpaz-request.json"
LOCATION = ("--project=pivota-prod", "--region=us-west1")
ORIGINAL = "gateway-00597-r4x"
# The first workflow step records monotonic seconds on this same Linux runner.
# Restore can consume two 120s routes, one 180s update, nine 60s describes
# and one 60s health probe. Leave scheduling and teardown slack as well.
JOB_MINUTES = 90
ROLLBACK_SECONDS = 20 * 60
FINISH_SECONDS = 5 * 60
RESTORING = ContextVar("restoring", default=False)
START = 1798291542
END = START + 604800
SCOPE = "SHOPIFY_HOSTED_TRIAL_SCOPE_JSON"
GRANT = "AGENPAZ_SHOPIFY_SELECTED_US_PREVIEW_GRANT_JSON"
MODE = "AGENPAZ_SHOPIFY_SELECTED_US_URL_ENABLED"
HOST = "SHOPIFY_GLOBAL_CATALOG_HOSTED_"
ACCURACY = HOST + "ACCURACY_AGENT_ID"
RANK = (HOST + "RANK", HOST + "DISCOVERY_RANK", HOST + "PRIMARY_TITLE")
IDENTITY = ("MCP_PURCHASE_AGENT_ID", "MCP_PURCHASE_CLIENT_ID", "MCP_PURCHASE_ISSUER")
REGISTRY = (
    "MCP_CATALOG_OAUTH_TESTERS_ONLY",
    "MCP_CATALOG_TESTERS_JSON",
    "MCP_CATALOG_OAUTH_CLIENT_IDS",
    HOST + "AGENT_IDS",
    *IDENTITY,
)
TRANSIENT = {
    "client.knative.dev/user-image",
    "run.googleapis.com/client-name",
    "run.googleapis.com/client-version",
    "run.googleapis.com/operation-id",
    "serving.knative.dev/creator",
    "serving.knative.dev/lastModifier",
    "run.googleapis.com/creator",
    "run.googleapis.com/lastModifier",
}


class Hold(Exception):
    """Only fixed diagnostics may cross the log boundary."""


def need(condition, message):
    if not condition:
        raise Hold(message)


def budget(seconds=0):
    raw = os.getenv("MERCHPAZ_STARTED", "")
    need(re.fullmatch("[0-9]{1,12}", raw), "missing or invalid runner clock")
    elapsed = time.monotonic() - int(raw)
    reserve = 0 if RESTORING.get() else ROLLBACK_SECONDS
    need(
        0 <= elapsed and elapsed + seconds + reserve + FINISH_SECONDS < JOB_MINUTES * 60,
        "insufficient job budget",
    )


def run(*args, timeout=60, extra=None):
    # Even a slow policy or readiness read must leave time for compensation.
    budget(timeout)
    env = os.environ.copy()
    if args[0] != "gh":
        env.pop("GH_TOKEN", None)
    r = subprocess.run(
        args, capture_output=True, timeout=timeout, env={**env, **(extra or {})}, check=True, text=True
    )
    return r.stdout.strip()


def api(path):
    return json.loads(run("gh", "api", "--hostname", "github.com", "--method", "GET", f"repos/{REPO}/{path}"))


def current(sha):
    ref = api("branches/main")
    need(
        ref["name"] == "main" and ref["protected"] is True and ref["commit"]["sha"] == sha,
        "main moved or unprotected",
    )


def parse(raw, parent):
    need(len(raw) < 512, "oversized request")
    req = json.loads(raw)
    need(
        isinstance(req, dict) and req.get("action") in ACTIONS and req.get("base") == parent,
        "wrong action or base",
    )
    expected = {"action": req["action"], "base": parent, "trial": "original-20261226"}
    need(
        raw == json.dumps(expected, separators=(",", ":"), sort_keys=True).encode() + b"\n",
        "noncanonical request",
    )
    return req["action"]


def previous(parent, action):
    if action == "withdraw":
        return
    prior = None
    if run("git", "ls-tree", parent, "--", MARKER):
        old = api(f"contents/{MARKER}?ref={parent}")
        need(old["type"] == "file" and old["encoding"] == "base64", "unexpected prior marker")
        raw = base64.b64decode(old["content"])
        prior = parse(raw, json.loads(raw)["base"])
    if action == "preview":
        need(prior in ("migrate-345", "verify-345"), "separate schema release required")
    else:
        need(
            prior is None or (action == "verify-345" and prior in ("migrate-345", "verify-345")),
            "replayed or withdrawn trial",
        )


def provenance():
    env = os.environ
    sha = env["DEPLOY_SHA"]
    need(
        re.fullmatch("[a-f0-9]{40}", sha)
        and env["GITHUB_ACTIONS"] == "true"
        and env["GITHUB_EVENT_NAME"] == EVENT
        and env["SOURCE_EVENT"] == "push"
        and env["GITHUB_REPOSITORY"] == env["SOURCE_REPO"] == REPO
        and env["GITHUB_REF"] == "refs/heads/main"
        and env["GITHUB_REF_PROTECTED"] == "true"
        and env["SOURCE_BRANCH"] == "main"
        and env["GITHUB_RUN_ATTEMPT"] == env["SOURCE_ATTEMPT"] == "1"
        and env["GITHUB_SHA"] == env["SOURCE_SHA"] == sha == run("git", "rev-parse", "HEAD"),
        "untrusted event",
    )
    parent = run("git", "show", "-s", "--format=%P", sha)
    need(
        re.fullmatch("[a-f0-9]{40}", parent) and (EVENT != "push" or env["SOURCE_BEFORE"] == parent),
        "not a single main squash",
    )
    need(
        run("git", "diff", "--no-renames", "--name-only", "-z", parent, sha) == MARKER + "\0"
        and run("git", "ls-tree", sha, "--", MARKER).startswith("100644 blob "),
        "request must be the only file",
    )
    need(run("git", "hash-object", MARKER) == run("git", "rev-parse", "HEAD:" + MARKER), "dirty marker")
    action = parse(Path(MARKER).read_bytes(), parent)
    previous(parent, action)
    current(sha)
    (pr,) = api(f"commits/{sha}/pulls")
    head = pr["head"]
    need(
        pr["state"] == "closed"
        and pr["merged_at"]
        and pr["merge_commit_sha"] == sha
        and pr["base"]["ref"] == "main"
        and head["repo"]["full_name"] == pr["base"]["repo"]["full_name"] == REPO
        and re.fullmatch("[a-f0-9]{40}", head["sha"]),
        "missing merged PR",
    )
    commit = api("commits/" + head["sha"])
    need(
        commit["sha"] == head["sha"]
        and [p["sha"] for p in commit["parents"]] == [parent]
        and commit["commit"]["tree"]["sha"] == run("git", "rev-parse", "HEAD^{tree}"),
        "unreviewed tree or base",
    )
    if action != "withdraw":
        for path, fingerprint in REVIEWED.items():
            need(
                hashlib.sha256(Path(path).read_bytes()).hexdigest() == fingerprint,
                "reviewed code missing or changed",
            )
    return sha, action


def describe(kind, name):
    return json.loads(run("gcloud", "run", kind, "describe", name, *LOCATION, "--format=json"))


def ready(obj):
    need([c["status"] for c in obj["status"]["conditions"] if c["type"] == "Ready"] == ["True"], "not ready")


def settings(rev):
    (container,) = rev["spec"]["containers"]
    entries = container["env"]
    result = {e["name"]: e for e in entries}
    need(len(entries) == len(result), "ambiguous settings")
    return result


def value(env, key):
    item = env.get(key, {"value": ""})
    need("valueFrom" not in item and isinstance(item.get("value", ""), str), "cannot verify private policy")
    return item.get("value", "")


def disabled(env, *names):
    return all(value(env, k).strip().lower() in ("", "0", "false", "off", "no") for k in names)


def serving(service, sha=None):
    info = describe("services", service)
    ready(info)
    st = info["status"]
    name = st["latestReadyRevisionName"]
    live = [t for t in st["traffic"] if t.get("percent")]
    need(
        name.startswith(service + "-")
        and name == st["latestCreatedRevisionName"]
        and len(live) == 1
        and live[0]["revisionName"] == name
        and live[0]["percent"] == 100
        and live[0].get("latestRevision") is True
        and not any(t.get("tag") for t in st["traffic"]),
        "unstable traffic",
    )
    rev = describe("revisions", name)
    ready(rev)
    need(
        settings(info["spec"]["template"]) == settings(rev), "service template diverged from serving revision"
    )
    need(
        rev["metadata"]["name"] == name and (sha is None or value(settings(rev), "PIVOTA_COMMIT_SHA") == sha),
        "serving identity mismatch",
    )
    return rev


def identity(web, gateway):
    original = settings(describe("revisions", ORIGINAL))
    need(
        all(value(gateway, k) and value(gateway, k) == value(original, k) for k in REGISTRY),
        "enrollment changed",
    )
    need(
        all(value(web, k) == value(gateway, k) for k in IDENTITY[:2])
        and value(web, "MCP_OAUTH_AS_ENABLED") == "1"
        and value(web, "MCP_OAUTH_AS_ISSUER").strip().rstrip("/") == value(gateway, "MCP_PURCHASE_ISSUER")
        and value(web, "MCP_PURCHASE_OAUTH_ENABLED") == value(gateway, "MCP_PURCHASE_OAUTH_ENABLED") == "1"
        and value(gateway, "MCP_OAUTH_ENABLED") == value(gateway, "MCP_CATALOG_OAUTH_TESTERS_ONLY") == "1"
        and value(gateway, "MCP_PURCHASE_CLIENT_ID") == value(gateway, "MCP_CATALOG_OAUTH_CLIENT_IDS"),
        "not the original OAuth path",
    )
    registry = value(gateway, "MCP_CATALOG_TESTERS_JSON")
    ((digest, start, end, allowed),) = json.loads(registry)
    need(
        re.fullmatch("[0-9a-f]{64}", digest)
        and type(start) is int
        and type(end) is int
        and (start, end) == (START, END)
        and allowed is True
        and START <= time.time() < END,
        "not the original active window",
    )
    agent = value(gateway, "MCP_PURCHASE_AGENT_ID")
    need(
        re.fullmatch("[A-Za-z0-9_-]{1,128}", agent) and agent == value(gateway, HOST + "AGENT_IDS"),
        "ambiguous hosted agent",
    )
    for field in (
        "SHOPIFY_GLOBAL_CATALOG_SERVE_AGENT_IDS",
        "SHOPIFY_GLOBAL_CATALOG_REPLACES_OWN_AGENT_IDS",
        "MCP_FEDERATED_DISCOVERY_AGENT_IDS",
        "RECALL_SERVE_AGENT_IDS",
    ):
        need(
            not {agent, "*", "mcp_oauth"}.intersection(x.strip() for x in value(gateway, field).split(",")),
            "conflicting route",
        )
    need(
        disabled(web, "STOREFRONT_READ_PRICE_WRITEBACK")
        and disabled(
            gateway,
            "SHOPIFY_GLOBAL_CATALOG_SHARED_BUDGET_ENABLED",
            "SHOPIFY_CATALOG_SHARED_BUDGET_ENABLED",
            HOST + "STORE_READ",
            HOST + "TRANSACTION",
            HOST + "MODEL_GUARD",
            "SEARCH_PRIMARY_TITLE_EVIDENCE",
        ),
        "conflicting global settings",
    )
    # Only a fully disabled peer or the same narrowly scoped trial may coexist.
    need(
        off("web", web)
        or (value(web, MODE) == "preview" and web.get(GRANT) == ref(GRANT) and web.get(SCOPE) == ref(SCOPE)),
        "unrecognized preview settings",
    )
    need(
        off("gateway", gateway)
        or (
            gateway.get(SCOPE) == ref(SCOPE)
            and value(gateway, ACCURACY) == agent
            and all(value(gateway, k) == "1" for k in RANK[:2])
            and (disabled(gateway, RANK[2]) or value(gateway, RANK[2]) == "1")
        ),
        "unrecognized ranking settings",
    )
    return agent


def ref(key):
    return {"name": key, "valueFrom": {"secretKeyRef": {"name": key, "key": "1"}}}


def off(service, env):
    if service == "web":
        return disabled(env, MODE) and GRANT not in env and SCOPE not in env
    return SCOPE not in env and disabled(env, *RANK) and not value(env, ACCURACY)


def health(sha, query=""):
    host = "api" if SERVICE == "web" else "gateway"
    h = json.loads(run("curl", "-qfsS", "--max-time", "12", f"https://{host}.pivota.cc/health{query}"))
    if SERVICE == "web":
        ok = (
            h["status"] == "ok"
            and h["db_ok"] is True
            and h["missing_columns_count"] == 0
            and h["version"]["full_sha"] == sha
        )
    else:
        ok = h["ok"] is True and h["required_routes_ok"] is True and h["version"]["commit"] == sha[:12]
    need(ok, "health check failed")


def plan(action, env, agent):
    # Only references to separately verified immutable approvals. Never mount latest.
    if action == "withdraw":
        for key in (SCOPE, GRANT):
            need(key not in env or env[key] == ref(key), "unexpected trial reference")
        need(disabled(env, MODE) or value(env, MODE) == "preview", "not preview mode")
        return {k: None for k in (MODE, SCOPE, GRANT) if k in env and (k != MODE or not disabled(env, k))}
    need(off(SERVICE, env), "withdraw the previous trial first")
    delta = {SCOPE: ref(SCOPE)}
    need(action == "preview", "web may only enable nonbinding preview")
    delta[GRANT] = ref(GRANT)
    delta[MODE] = {"name": MODE, "value": "preview"}
    return delta


def flags(env, delta):
    result = {}
    for name, item in delta.items():
        if item is None:
            flag = "--remove-secrets" if "valueFrom" in env[name] else "--remove-env-vars"
            result.setdefault(flag, []).append(name)
        elif "valueFrom" in item:
            result.setdefault("--update-secrets", {})[name] = name + ":1"
        else:
            result.setdefault("--update-env-vars", {})[name] = item.get("value", "")
    return result


def shape(rev, delta):
    env = settings(rev).copy()
    for key, item in delta.items():
        if item is None:
            env.pop(key)
        else:
            env[key] = item
    spec = copy.deepcopy(rev["spec"])
    spec["containers"][0]["env"] = env
    annotations = {k: v for k, v in rev["metadata"]["annotations"].items() if k not in TRANSIENT}
    return spec, annotations, rev["status"]["imageDigest"]


def split(new, expected):
    info = describe("services", SERVICE)
    ready(info)
    s = info["status"]
    traffic = s["traffic"]
    need(
        s["latestCreatedRevisionName"] == s["latestReadyRevisionName"] == new
        and not any(t.get("tag") for t in traffic)
        and sorted((t["revisionName"], t["percent"]) for t in traffic if t.get("percent"))
        == sorted(expected.items()),
        "unexpected revision or traffic split",
    )
    need(
        settings(info["spec"]["template"]) == settings(describe("revisions", new)), "candidate template drift"
    )


def route(*args):
    run("gcloud", "run", "services", "update-traffic", SERVICE, *LOCATION, "--quiet", *args, timeout=120)


def check_logging(sha, revision):
    # An empty read is not evidence of log visibility. Issue one fresh probe on
    # the serving revision and require its distinct request marker and HTTP 200.
    token = "?trial_preflight=" + secrets.token_hex(16)
    query = (
        f'resource.type="cloud_run_revision" AND resource.labels.revision_name="{revision}" '
        f'AND httpRequest.requestUrl:"/health{token}" AND httpRequest.status=200'
    )
    health(sha, token)
    deadline = time.monotonic() + 60
    for _ in range(10):
        rows = json.loads(
            run(
                "gcloud",
                "logging",
                "read",
                query,
                "--project=pivota-prod",
                "--limit=1",
                "--freshness=5m",
                "--format=json(insertId)",
                timeout=15,
            )
        )
        need(isinstance(rows, list) and len(rows) <= 1, "invalid probe result")
        if rows:
            need(isinstance(rows[0].get("insertId"), str) and rows[0]["insertId"].strip(), "invalid probe ID")
            return
        if time.monotonic() >= deadline:
            break
        time.sleep(5)
    raise Hold("no successful preflight probe in revision logs")


def canary(sha, new):
    # Both revisions have the same commit. Require request logs from the candidate.
    token = "?trial_probe=" + sha[:16]
    query = (
        f'resource.type="cloud_run_revision" AND resource.labels.revision_name="{new}" '
        f'AND httpRequest.requestUrl:"/health{token}" AND httpRequest.status=200'
    )
    deadline = time.monotonic() + 120
    for _ in range(8):
        for _ in range(8):
            need(time.monotonic() < deadline, "canary deadline")
            health(sha, token)
            time.sleep(1)
        hits = json.loads(
            run(
                "gcloud",
                "logging",
                "read",
                query,
                "--project=pivota-prod",
                "--limit=3",
                "--freshness=10m",
                "--format=json(insertId)",
                timeout=15,
            )
        )
        if len({r["insertId"] for r in hits if r.get("insertId")}) == 3:
            return
    raise Hold("no revision-specific canary proof")


def write_revision(suffix, env, delta):
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json") as f:
        json.dump(flags(env, delta), f)
        f.flush()
        run(
            "gcloud",
            "run",
            "services",
            "update",
            SERVICE,
            *LOCATION,
            "--quiet",
            "--no-traffic",
            "--revision-suffix=" + suffix,
            "--flags-file=" + f.name,
            timeout=180,
        )


def checked_revision(name, expected):
    rev = describe("revisions", name)
    ready(rev)
    need(rev["metadata"]["name"] == name and shape(rev, {}) == expected, "candidate drift")
    return rev


def restore(sha, before, new, delta):
    # Pinning traffic alone leaves a trial-enabled service template for the
    # next image rollout to inherit. Restore the template as a fresh revision.
    old = before["metadata"]["name"]
    info = describe("services", SERVICE)
    ready(info)
    st = info["status"]
    if st["latestCreatedRevisionName"] == old:
        # The update may have failed before creating a revision.
        need(serving(SERVICE, sha)["metadata"]["name"] == old, "original revision unconfirmed")
        return
    need(
        st["latestCreatedRevisionName"] == st["latestReadyRevisionName"] == new,
        "unrelated revision, reconciliation required",
    )
    live = [(t["revisionName"], t["percent"]) for t in st["traffic"] if t.get("percent")]
    need(
        not any(t.get("tag") for t in st["traffic"])
        and sorted(live) in ([(old, 100)], [(new, 100)], sorted([(old, 90), (new, 10)])),
        "unrecognized traffic during rollback",
    )
    if live != [(old, 100)]:
        route("--to-revisions", old + "=100")
    split(new, {old: 100})
    # Never overwrite an unrelated settings change. The sole permitted
    # compensation is the inverse of the exact fields this run changed.
    candidate = checked_revision(new, shape(before, delta))
    original = settings(before)
    undo = {key: original.get(key) for key in delta}
    need(shape(candidate, undo) == shape(before, {}), "unexpected rollback delta")
    suffix = "mz-off-" + sha[:16]
    restored = SERVICE + "-" + suffix
    write_revision(suffix, settings(candidate), undo)
    split(restored, {old: 100})
    checked_revision(restored, shape(before, {}))
    route("--to-latest")
    live_rev = serving(SERVICE, sha)
    need(
        live_rev["metadata"]["name"] == restored
        and shape(live_rev, {}) == shape(before, {})
        and off(SERVICE, settings(live_rev)),
        "rollback unverified",
    )
    health(sha)


def update(sha, action, before, delta, recheck):
    old = before["metadata"]["name"]
    suffix = "mz-" + sha[:16]
    new = SERVICE + "-" + suffix
    expected = shape(before, delta)
    check_logging(sha, old)
    recheck()
    need(serving(SERVICE, sha)["metadata"]["name"] == old, "service moved")
    budget(180)
    try:
        write_revision(suffix, settings(before), delta)
        split(new, {old: 100})
        candidate = checked_revision(new, expected)
        recheck()
        if action == "withdraw":
            need(off(SERVICE, settings(candidate)), "withdrawal incomplete")
        else:
            budget(120)
            route("--to-revisions", f"{new}=10,{old}=90")
            budget()
            split(new, {old: 90, new: 10})
            canary(sha, new)
            budget()
            recheck()
            split(new, {old: 90, new: 10})
        budget(120)
        route("--to-latest")
        for _ in range(3):
            live = serving(SERVICE, sha)
            need(live["metadata"]["name"] == new and shape(live, {}) == expected, "promotion drift")
            health(sha)
            time.sleep(2)
        recheck()
    except Exception:  # noqa: BLE001 - cover uncertain command outcomes, report only fixed diagnostics
        if action == "withdraw":
            # Never roll a withdrawal back to the active trial.
            raise Hold("withdrawal unconfirmed, check residual access") from None
        token = RESTORING.set(True)
        try:
            restore(sha, before, new, delta)
        except Exception:  # noqa: BLE001 - unknown drift needs a new reviewed recovery
            raise Hold("candidate drift or rollback unverified, block further releases") from None
        finally:
            RESTORING.reset(token)
        raise Hold("activation failed, original template and traffic restored") from None


def withdraw(sha, before):
    if not off(SERVICE, settings(before)):
        update(sha, "withdraw", before, plan("withdraw", settings(before), None), lambda: current(sha))
    need(off(SERVICE, settings(serving(SERVICE, sha))), "local withdrawal unverified")
    print("TRIAL_LOCAL_OFF")
    peer = "gateway" if SERVICE == "web" else "web"
    if off(peer, settings(serving(peer))):
        print("TRIAL_BOTH_OFF")
    elif SERVICE == "web":
        print("::warning::TRIAL_PEER_STILL_ACTIVE - finish the paired withdrawal")
    else:
        raise Hold("TRIAL_PEER_STILL_ACTIVE - web withdrawal unverified")


def companions(sha, web):
    image = web["status"]["imageDigest"]
    need(
        re.fullmatch(r"us-west1-docker\.pkg\.dev/pivota-shared/pivota/backend@sha256:[a-f0-9]{64}", image),
        "unrecognized image",
    )
    for service in ("worker", "proof-issuer"):
        other = serving(service, sha)
        need(other["status"]["imageDigest"] == image and off("web", settings(other)), "companion role unsafe")
    return image


def database(sha, action, web):
    check_logging(sha, web["metadata"]["name"])
    budget(315 + 300)
    gate = run("python3", "-I", "scripts/ops/oneoff_gate.py", timeout=315).splitlines()
    need(gate and gate[-1] == "GATE_OPEN" and gate.count("GATE_OPEN") == 1, "database gate closed")
    live = serving("web", sha)
    need(live["metadata"]["name"] == web["metadata"]["name"] and off("web", settings(live)), "web changed")
    image = companions(sha, live)
    db = settings(live)["DATABASE_URL"]["valueFrom"]["secretKeyRef"]
    need(
        db["name"] == "DATABASE_URL" and re.fullmatch("latest|[1-9][0-9]*", db["key"]), "unexpected database"
    )
    health(sha)
    current(sha)
    mode = "migrate" if action == "migrate-345" else "verify"
    marker = "MERCHPAZ_345_" + mode.upper() + "_DONE"
    budget(300)
    output = run(
        "bash",
        "scripts/ops/run_oneoff_job.sh",
        "scripts/ops/merchpaz_db.py",
        mode,
        sha,
        timeout=300,
        extra={
            "IMAGE": image,
            "JOB_PREFIX": "merchpaz-345",
            "TASK_TIMEOUT": "90s",
            "DONE_MARKER": "^" + marker + "$",
            "LOG_WAIT_SECONDS": "60",
            "PROJECT": "pivota-prod",
            "REGION": "us-west1",
            "COMMAND": "python",
            "SERVICE_ACCOUNT": "sa-worker@pivota-prod.iam.gserviceaccount.com",
            "SECRETS": "DATABASE_URL=DATABASE_URL:" + db["key"],
            "ENV_VARS": "PIVOTA_ENV=production,DB_STATEMENT_TIMEOUT_SECONDS=30,DB_COMMAND_TIMEOUT_SECONDS=600",
        },
    )
    need(output.splitlines() == [marker], "no unambiguous completion proof, reconcile before proceeding")
    current(sha)
    after = serving("web", sha)
    need(after["metadata"]["name"] == web["metadata"]["name"], "web changed during database check")
    companions(sha, after)
    health(sha)
    print(marker)


def process():
    budget()
    sha, action = provenance()
    before = serving(SERVICE, sha)
    if action == "withdraw":
        withdraw(sha, before)
        return

    local = settings(before)
    need(off(SERVICE, local), "trial already configured")
    health(sha)
    if action != "preview":
        database(sha, action, before)
        return

    def policy():
        current(sha)
        companions(sha, before)
        web = local
        gateway = settings(serving("gateway"))
        need(
            all(
                value(web, key) == "1"
                for key in ("AGENPAZ_LIVE_ANY_ITEM_ANY_MARKET", "AGENT_PURCHASE_LINK_PUBLIC_SHOPIFY_ENABLED")
            ),
            "standard preview path required",
        )
        need(
            value(web, "AGENPAS_INTERNAL_READ_ENABLED").lower() in ("1", "true", "on", "yes"),
            "terms unavailable",
        )
        return identity(web, gateway)

    agent = policy()
    database(sha, action, before)
    delta = plan(action, local, agent)
    update(sha, action, before, delta, policy)
    print("TRIAL_CONFIGURATION_VERIFIED - independent buyer confirmation required")


def main():
    try:
        need(len(sys.argv) == 1, "unexpected arguments")
        process()
    except Hold as error:
        print("::error::MerchPaz hold - " + str(error))
        return 1
    except Exception:  # noqa: BLE001 - restore traffic or sanitize diagnostics on every error
        # Diagnostics can contain credentials, raw request bodies or private identifiers.
        print("::error::MerchPaz state unconfirmed. Reconcile the rollout before any further action.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

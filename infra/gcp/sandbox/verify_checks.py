#!/usr/bin/env python3
"""The analysis half of verify_sandbox.sh: pure functions over the JSON gcloud returns.

verify_sandbox.sh fetches (read-only) and pipes JSON in; this decides. Every function returns a
list of problems (empty = the check holds), and the CLI prints `FAIL <problem>` lines or one
`ok <claim>` line whose claim says exactly what was checked, no more (review S8).

    python3 verify_checks.py <check> --project P --number N [--svc S] [--service-account SA]
        [--expect-member M ...] < policy-or-spec.json

Checks:
  foreign-policy   a policy of ANOTHER project (pivota-prod/-staging/-shared, project level) names
                   no sandbox principal: user SAs @P.iam, service agents service-N@..., the default
                   Compute SA N-compute@..., Cloud Build N@cloudbuild..., workload identity @P.svc.id.goog
  asset-search     the same, over `gcloud asset search-all-iam-policies` results (resource level:
                   buckets, secrets, repos, ... anywhere in that project)
  sandbox-policy   the sandbox's project-level policy: no allUsers/allAuthenticatedUsers, no
                   project-wide secretAccessor, no editor/owner on ANY service account (including the
                   default Compute SA), and every service account / service agent belongs to the
                   sandbox or is a Google-managed agent of the sandbox's own project number
  secret-policy    one secret's policy: only roles/secretmanager.secretAccessor, held exactly by the
                   --expect-member set (derived from secrets/*.list), and roles/secretmanager.secretVersionAdder
                   held exactly by the --expect-adder set (sa-sandbox-ops on the two provision secrets; none
                   elsewhere)
  partner-secret-policy  a SANDBOX_PARTNER_KEY_<agent> secret: only secretVersionAdder and viewer, each
                   held exactly by the --expect-member set (the 14b job's account); no accessor
  registry-policy  a pivota-shared repo policy: sandbox principals hold artifactregistry.reader only
  run-service      a Cloud Run service spec: runs as --service-account, image digest-pinned from
                   pivota-shared, env contract, every secret reference resolves to THIS project
                   (secretKeyRef names AND the run.googleapis.com/secrets alias annotation), and
                   every mounted secret is one secrets/<svc>.list names (--expect-member = names);
                   for `provision` also: ingress internal-and-cloud-load-balancing, min instances >= 1, the
                   uvicorn provision_app command, and EXACTLY its listed secrets mounted
  run-invoker      a Cloud Run service's IAM: roles/run.invoker only; allUsers only on the public
                   services; any other member must be a sandbox principal
  provision-armor  the Cloud Armor policy sandbox-provision-allow: exactly two rules, none in preview:
                   priority 1000 allow with inIpRange(origin.ip, ...) of exactly the --allowed-range set,
                   and the default rule deny(403)
  provision-backend  backend service sandbox-bes-provision: that policy attached, one backend (the
                   serverless NEG sandbox-neg-provision), logging on at sample rate 1.0
  provision-neg    the NEG sandbox-neg-provision: serverless, Cloud Run service `provision`
  url-map          the HTTPS url map: exactly the two hosts; the gateway host's matcher defaults to
                   bes-gateway and routes ONLY /_provision/* to bes-provision (--require-provision), the
                   AgenPaz host's defaults to bes-agenpaz with no other route; nothing else names bes-provision
"""
from __future__ import annotations

import argparse
import json
import re
import sys

GOOGLE_AGENT_DOMAINS = re.compile(
    r"@(gcp-sa-[a-z0-9-]+\.iam\.gserviceaccount\.com|serverless-robot-prod\.iam\.gserviceaccount\.com|"
    r"compute-system\.iam\.gserviceaccount\.com|container-engine-robot\.iam\.gserviceaccount\.com|"
    r"cloudbuild\.gserviceaccount\.com|cloudservices\.gserviceaccount\.com|"
    r"gs-project-accounts\.iam\.gserviceaccount\.com|cloud-sql\.iam\.gserviceaccount\.com)$")
PUBLIC_SERVICES = {"web", "gateway", "agenpaz", "provision"}
PROVISION_INGRESS = "internal-and-cloud-load-balancing"
PROVISION_PATH = "/_provision/*"
PROVISION_ARMOR = "sandbox-provision-allow"
ARMOR_ALLOW_PRIORITY, ARMOR_DEFAULT_PRIORITY = 1000, 2147483647
#: the container's command and args deploy_sandbox.sh gives `provision` (the image's CMD serves main:app)
PROVISION_COMMAND = (["sh"], ["-c", 'exec uvicorn provision_app:app --host 0.0.0.0 --port "${PORT:-8080}"'])


def _members(policy: dict):
    for b in policy.get("bindings", []) or []:
        for m in b.get("members", []) or []:
            yield b.get("role", ""), m


def _address(member: str) -> str:
    """`deleted:serviceAccount:x@y?uid=1` -> `x@y`; `serviceAccount:x@y` -> `x@y`."""
    m = member.lower()
    while ":" in m and m.split(":", 1)[0] in ("deleted", "serviceaccount", "user", "group", "domain", "principal", "principalset"):
        m = m.split(":", 1)[1]
    return m.split("?", 1)[0]


def is_sandbox_principal(member: str, project: str, number: str) -> bool:
    m = _address(member)
    return (m.endswith(f"@{project}.iam.gserviceaccount.com") or m.endswith(f"@{project}.svc.id.goog")
            or m.startswith(f"{project}.svc.id.goog[")                       # GKE workload identity
            or m == f"{project}@appspot.gserviceaccount.com"                  # App Engine default SA
            or (bool(number) and (m.startswith(f"service-{number}@") or m == f"{number}-compute@developer.gserviceaccount.com"
                                  or m == f"{number}@cloudbuild.gserviceaccount.com"
                                  or m.startswith(f"p{number}-")              # per-project agents (gcp-sa-logging)
                                  or m.startswith(f"{number}@") or f"projects/{number}/" in member)))


def foreign_policy(policy: dict, project: str, number: str, **_) -> list[str]:
    return [f"{role} names sandbox principal {m}" for role, m in _members(policy) if is_sandbox_principal(m, project, number)]


# `pivota-gateway` does not exist today; it stays allowed because, if it is ever created,
# setup_gateway_image_build_identity.sh copies `pivota`'s readers (the sandbox's included) onto it.
REGISTRY_READ_OK = re.compile(r"/projects/pivota-shared/locations/us-west1/repositories/(pivota|pivota-gateway)$")


def asset_search(results, project: str, number: str, allow_registry_read: bool = False, **_) -> list[str]:
    """Resource-level grants to sandbox principals. In pivota-shared, the ONE expected kind is
    artifactregistry.reader on the image repo `pivota` (bootstrap phase iam), or on `pivota-gateway` if
    it is ever created with `pivota`'s readers copied; anything else is a finding."""
    out = []
    for r in results or []:
        resource = r.get("resource", "?")
        if number and r.get("project") == f"projects/{number}":
            continue   # the sandbox's own resources: judged by sandbox-resources, not here
        for role, m in _members(r.get("policy", {})):
            if not is_sandbox_principal(m, project, number):
                continue
            if allow_registry_read and role == "roles/artifactregistry.reader" and REGISTRY_READ_OK.search(resource):
                continue
            out.append(f"{resource}: {role} names sandbox principal {m}")
    return out


def _foreign_sa(member: str, project: str, number: str) -> bool:
    """A service account / agent that is neither the sandbox's own nor a Google agent OF the sandbox."""
    if not member.startswith(("serviceAccount:", "deleted:serviceAccount:")):
        return False
    if is_sandbox_principal(member, project, number):
        return False
    addr = _address(member)
    if GOOGLE_AGENT_DOMAINS.search(addr):
        # a Google-managed agent is fine only when it is the sandbox's own (service-<N>@ / <N>@)
        return not (addr.startswith(f"service-{number}@") or addr.startswith(f"{number}@"))
    return True


IMPERSONATION_ROLES = ("roles/iam.serviceAccountTokenCreator", "roles/iam.serviceAccountUser",
                       "roles/iam.workloadIdentityUser", "roles/iam.serviceAccountKeyAdmin", "roles/iam.serviceAccountAdmin")
WIF_POOL_RE = re.compile(r"^principal(?:set)?://iam\.googleapis\.com/projects/([^/]+)/locations/[^/]+/workloadIdentityPools/", re.I)


def sandbox_policy(policy: dict, project: str, number: str, allowed_owner=(), **_) -> list[str]:
    out = []
    allowed = set(allowed_owner)
    if not allowed:
        out.append("owners/editors NOT verified: pass the allowed humans in SANDBOX_ALLOWED_OWNERS (kept out of the repo)")
    for role, m in _members(policy):
        if role in ("roles/owner", "roles/editor") and m.startswith(("user:", "group:", "domain:")) and allowed and m not in allowed:
            out.append(f"{role} held by {m}, who is not in SANDBOX_ALLOWED_OWNERS")
        if role in ("roles/secretmanager.admin", "roles/secretmanager.secretVersionManager") :
            out.append(f"{role} for {m} at project level (secret values are reachable through it)")
        if role in IMPERSONATION_ROLES:
            out.append(f"{role} for {m} at project level (impersonation of every service account)")
        w = WIF_POOL_RE.match(m)
        if w and w.group(1) not in (number, project):
            out.append(f"{role} granted to a workload identity pool of another project: {m}")
        if m in ("allUsers", "allAuthenticatedUsers"):
            out.append(f"{role} granted to {m} at project level")
        if role == "roles/secretmanager.secretAccessor":
            out.append(f"project-level secretAccessor for {m} (secrets are granted one by one)")
        if (role in ("roles/editor", "roles/owner") and m.startswith(("serviceAccount:", "deleted:serviceAccount:"))
                and m != f"serviceAccount:{number}@cloudservices.gserviceaccount.com"):
            # The Google APIs Service Agent (<N>@cloudservices) holds editor by Google's design and
            # must keep it; every other service account, the default Compute SA first, may not.
            out.append(f"{role} on service account {m} (including the default Compute SA, none may hold it)")
        if _foreign_sa(m, project, number):
            out.append(f"{role} held by a service account of another project: {m}")
    return out


def sandbox_resources(results, project: str, number: str, drop_bucket: str = "", export_sa: str = "", **_) -> list[str]:
    """Every RESOURCE-level policy inside the sandbox (Cloud Asset search over the project): no
    impersonation or owner/editor grant anywhere; allUsers only as run.invoker on the public
    services; no principal of another project except the prod export SA creating objects in the
    drop bucket."""
    out = []
    # The project's OWN policy also comes back from the search. It is judged by sandbox_policy (which
    # applies SANDBOX_ALLOWED_OWNERS), so here it would only report the allowed owners as findings.
    own_project = {f"//cloudresourcemanager.googleapis.com/projects/{project}"}
    if number:
        own_project.add(f"//cloudresourcemanager.googleapis.com/projects/{number}")
    for r in results or []:
        resource = r.get("resource", "?")
        if resource in own_project:
            continue
        for role, m in _members(r.get("policy", {})):
            if role in IMPERSONATION_ROLES or role in ("roles/owner", "roles/editor"):
                out.append(f"{resource}: {role} for {m}")
            if m in ("allUsers", "allAuthenticatedUsers"):
                public_run = role == "roles/run.invoker" and re.search(r"/services/(web|gateway|agenpaz|provision)$", resource)
                if m == "allAuthenticatedUsers" or not public_run:
                    out.append(f"{resource}: {role} for {m}")
                continue
            if m.startswith(("serviceAccount:", "deleted:serviceAccount:", "principal")) and not is_sandbox_principal(m, project, number):
                agent = GOOGLE_AGENT_DOMAINS.search(_address(m)) and (_address(m).startswith(f"service-{number}@"))
                export = (export_sa and m == f"serviceAccount:{export_sa}" and role == "roles/storage.objectCreator"
                          and resource.endswith(f"/{drop_bucket}"))
                if not (agent or export):
                    out.append(f"{resource}: {role} for {m}, a principal of another project")
    return out


def secret_policy(policy: dict, expect: list[str], expect_adder=(), **_) -> list[str]:
    out, seen, adders = [], set(), set()
    for role, m in _members(policy):
        if role == "roles/secretmanager.secretAccessor":
            seen.add(m)
        elif role == "roles/secretmanager.secretVersionAdder":
            adders.add(m)
        else:
            out.append(f"unexpected role {role} for {m}")
    want = set(expect)
    for m in sorted(seen - want):
        out.append(f"unexpected accessor {m}")
    for m in sorted(want - seen):
        out.append(f"missing accessor {m}")
    want_adders = set(expect_adder)
    for m in sorted(adders - want_adders):
        out.append(f"unexpected secretVersionAdder {m}")
    for m in sorted(want_adders - adders):
        out.append(f"missing secretVersionAdder {m}")
    return out


PARTNER_SECRET_ROLES = ("roles/secretmanager.secretVersionAdder", "roles/secretmanager.viewer")


def partner_secret_policy(policy: dict, expect: list[str], **_) -> list[str]:
    """A SANDBOX_PARTNER_KEY_<agent> secret (RUNBOOK 14b): the job that mints the key may add a version
    and read metadata, nothing else, and nobody holds secretAccessor (the owner reads it with owner
    rights). Each of the two roles is held by exactly the --expect-member set."""
    out, seen = [], {role: set() for role in PARTNER_SECRET_ROLES}
    for role, m in _members(policy):
        if role in seen:
            seen[role].add(m)
        else:
            out.append(f"unexpected role {role} for {m}")
    want = set(expect)
    for role in PARTNER_SECRET_ROLES:
        for m in sorted(seen[role] - want):
            out.append(f"unexpected {role} holder {m}")
        for m in sorted(want - seen[role]):
            out.append(f"missing {role} for {m}")
    return out


def registry_policy(policy: dict, project: str, number: str, **_) -> list[str]:
    return [f"sandbox principal {m} holds {role} (reader only)" for role, m in _members(policy)
            if is_sandbox_principal(m, project, number) and role != "roles/artifactregistry.reader"]


def run_service(spec: dict, project: str, number: str, svc: str, service_account: str, expect: list[str], **_) -> list[str]:
    out = []
    tmpl = spec.get("spec", {}).get("template", {})
    containers = tmpl.get("spec", {}).get("containers") or [{}]
    if len(containers) != 1:
        out.append(f"{len(containers)} containers: the sandbox runs no sidecar (only one container is checked otherwise)")
    c = containers[0]
    env = {e.get("name"): e for e in c.get("env", []) or []}
    if tmpl.get("spec", {}).get("serviceAccountName") != service_account:
        out.append(f"runs as {tmpl.get('spec', {}).get('serviceAccountName')!r}, not {service_account}")
    image = c.get("image", "")
    if not image.startswith("us-west1-docker.pkg.dev/pivota-shared/") or "@sha256:" not in image:
        out.append("image not pinned by digest from pivota-shared")
    if env.get("PIVOTA_ENV", {}).get("value") != "sandbox":
        out.append("PIVOTA_ENV is not sandbox")
    if env.get("GOOGLE_CLOUD_PROJECT", {}).get("value") != project:
        out.append("GOOGLE_CLOUD_PROJECT is not the sandbox project")
    out += [f"{n} is set" for n in env if (n or "").startswith("A2A_")]
    if svc in ("web", "worker"):
        if env.get("REAP_API_BASE_URL", {}).get("value") != "https://sandbox.api.reap.global":
            out.append("REAP_API_BASE_URL is not the Reap sandbox")
        if env.get("REAP_AGENTIC_SIMULATE_CHECKOUT", {}).get("value") != "COMPLETED":
            out.append("REAP_AGENTIC_SIMULATE_CHECKOUT is not COMPLETED")
    if svc in ("gateway", "agenpaz") and env.get("AGENPAS_RAILS", {}).get("value") != "reap":
        out.append("AGENPAS_RAILS is not reap")
    # Secret references: a cross-project secret is mounted under an ALIAS, with the real
    # projects/<n>/secrets/<name> in the run.googleapis.com/secrets annotation (review S8).
    aliases = {}
    ann = (tmpl.get("metadata", {}).get("annotations") or {}).get("run.googleapis.com/secrets", "")
    for part in filter(None, (p.strip() for p in ann.split(","))):
        alias, _, target = part.partition(":")
        aliases[alias] = target
        m = re.match(r"projects/([^/]+)/secrets/([^/]+)$", target)
        if not m or m.group(1) not in (number, project):
            out.append(f"secret alias {alias} points at {target}, not this project")
    refs = []
    for n, e in env.items():
        ref = (e.get("valueFrom") or {}).get("secretKeyRef")
        if ref:
            refs.append((n, ref.get("name", "")))
    for vol in tmpl.get("spec", {}).get("volumes", []) or []:
        if vol.get("secret"):
            refs.append((f"volume {vol.get('name')}", vol["secret"].get("secretName", "")))
    for n, name in refs:
        target = aliases.get(name, name)
        m = re.match(r"projects/([^/]+)/secrets/([^/]+)$", target)
        real = m.group(2) if m else target
        if m and m.group(1) not in (number, project):
            out.append(f"{n} mounts {target}, a secret of another project")
        elif real not in expect:
            out.append(f"{n} mounts secret {real!r}, which secrets/{svc}.list does not name")
    if svc == "provision":
        out += _provision_service(spec, c, refs, aliases, expect)
    return out


def _provision_service(spec: dict, c: dict, refs, aliases, expect) -> list[str]:
    out = []
    ingress = (spec.get("metadata", {}).get("annotations") or {}).get("run.googleapis.com/ingress")
    if ingress != PROVISION_INGRESS:
        out.append(f"ingress is {ingress!r}, not {PROVISION_INGRESS} (only the LB, behind Cloud Armor, may reach it)")
    tann = spec.get("spec", {}).get("template", {}).get("metadata", {}).get("annotations") or {}
    raw = str(tann.get("autoscaling.knative.dev/minScale", ""))
    if not (raw.isdigit() and int(raw) >= 1):
        out.append(f"min instances is {raw or 'unset'!r}, not at least 1")
    if (c.get("command"), c.get("args")) != PROVISION_COMMAND:
        out.append(f"command {c.get('command')!r} args {c.get('args')!r} are not the provision_app uvicorn command")
    mounted = set()
    for _, name in refs:
        target = aliases.get(name, name)
        m = re.match(r"projects/([^/]+)/secrets/([^/]+)$", target)
        mounted.add(m.group(2) if m else target)
    for name in sorted(set(expect) - mounted):
        out.append(f"secret {name!r} from secrets/provision.list is not mounted")
    return out


def _name(url) -> str:
    return str(url or "").rstrip("/").rsplit("/", 1)[-1]


def armor_expression(ranges) -> str:
    """The exact rule-1000 expression setup_sandbox_lb.sh writes for these ranges."""
    return " || ".join(f"inIpRange(origin.ip, '{r}')" for r in ranges)


def provision_armor(policy, allowed_range=(), **_) -> list[str]:
    out = []
    if not allowed_range:
        return ["no --allowed-range given (PROVISION_ALLOWED_SOURCE_RANGES is empty): the allowlist is NOT verified"]
    # Some gcloud releases print `security-policies describe --format=json` as a ONE-element list.
    if isinstance(policy, list):
        if len(policy) != 1:
            return [f"the policy read back as a list of {len(policy)} items, not one policy (nothing verified)"]
        policy = policy[0]
    if not isinstance(policy, dict):
        return [f"the policy read back as {type(policy).__name__}, not an object (nothing verified)"]
    if policy.get("name") != PROVISION_ARMOR:
        out.append(f"policy is {policy.get('name')!r}, not {PROVISION_ARMOR}")
    if policy.get("type", "CLOUD_ARMOR") != "CLOUD_ARMOR":
        out.append(f"policy type {policy.get('type')!r}")
    rules = {}
    for r in policy.get("rules") or []:
        try:
            pr = int(r.get("priority"))
        except (TypeError, ValueError):
            out.append(f"a rule without a readable priority: {r!r}")
            continue
        rules[pr] = r
        if r.get("preview"):
            out.append(f"rule {pr} is in preview (logged, not enforced)")
    extra = sorted(set(rules) - {ARMOR_ALLOW_PRIORITY, ARMOR_DEFAULT_PRIORITY})
    if extra:
        out.append(f"rules at priorities {extra} (only {ARMOR_ALLOW_PRIORITY} and the default may exist)")
    allow = rules.get(ARMOR_ALLOW_PRIORITY)
    if not allow:
        out.append(f"no rule {ARMOR_ALLOW_PRIORITY} (the allowlist)")
    else:
        if allow.get("action") != "allow":
            out.append(f"rule {ARMOR_ALLOW_PRIORITY} action is {allow.get('action')!r}, not allow")
        expr = ((allow.get("match") or {}).get("expr") or {}).get("expression")
        if expr != armor_expression(allowed_range):
            out.append(f"rule {ARMOR_ALLOW_PRIORITY} expression is {expr!r}, not {armor_expression(allowed_range)!r}")
        if (allow.get("match") or {}).get("config"):
            out.append(f"rule {ARMOR_ALLOW_PRIORITY} also matches by srcIpRanges config")
    default = rules.get(ARMOR_DEFAULT_PRIORITY)
    if not default:
        out.append("no default rule")
    elif default.get("action") != "deny(403)":
        out.append(f"default rule action is {default.get('action')!r}, not deny(403)")
    return out


def provision_backend(bes: dict, prefix: str = "sandbox", **_) -> list[str]:
    out = []
    if _name(bes.get("securityPolicy")) != PROVISION_ARMOR:
        out.append(f"security policy is {_name(bes.get('securityPolicy')) or 'none'!r}, not {PROVISION_ARMOR}")
    groups = [b.get("group", "") for b in bes.get("backends") or []]
    if [_name(g) for g in groups] != [f"{prefix}-neg-provision"] or "/networkEndpointGroups/" not in (groups or [""])[0]:
        out.append(f"backends are {groups!r}, not the one serverless NEG {prefix}-neg-provision")
    log = bes.get("logConfig") or {}
    if not log.get("enable") or float(log.get("sampleRate", 0) or 0) != 1.0:
        out.append(f"logging is {log!r}, not enabled at sample rate 1.0")
    if bes.get("edgeSecurityPolicy"):
        out.append(f"an edge security policy is attached too: {bes.get('edgeSecurityPolicy')}")
    return out


def provision_neg(neg: dict, **_) -> list[str]:
    out = []
    if neg.get("networkEndpointType") != "SERVERLESS":
        out.append(f"endpoint type {neg.get('networkEndpointType')!r}, not SERVERLESS")
    run = neg.get("cloudRun") or {}
    if run.get("service") != "provision" or run.get("tag") or run.get("urlMask"):
        out.append(f"routes to {run!r}, not Cloud Run service provision")
    if neg.get("appEngine") or neg.get("cloudFunction"):
        out.append("routes to App Engine / Cloud Functions too")
    return out


def url_map(m: dict, gateway_host: str = "", agenpaz_host: str = "", prefix: str = "sandbox",
            require_provision: bool = False, **_) -> list[str]:
    out = []
    if not (gateway_host and agenpaz_host):
        return ["no --gateway-host/--agenpaz-host given: the url map is NOT verified"]
    bes = {k: f"{prefix}-bes-{k}" for k in ("gateway", "agenpaz", "provision")}
    if m.get("defaultService") or m.get("defaultRouteAction"):
        out.append("the url map has a default service (unknown hosts must be redirected)")
    hosts = {}
    for hr in m.get("hostRules") or []:
        for h in hr.get("hosts") or []:
            if h in hosts:
                out.append(f"host {h} is in two host rules")
            hosts[h] = hr.get("pathMatcher")
    if set(hosts) != {gateway_host, agenpaz_host}:
        out.append(f"hosts are {sorted(hosts)}, not exactly {gateway_host} and {agenpaz_host}")
    pms = {pm.get("name"): pm for pm in m.get("pathMatchers") or []}
    gw, ap = pms.get(hosts.get(gateway_host)) or {}, pms.get(hosts.get(agenpaz_host)) or {}
    if _name(gw.get("defaultService")) != bes["gateway"]:
        out.append(f"{gateway_host} does not default to {bes['gateway']}")
    if _name(ap.get("defaultService")) != bes["agenpaz"]:
        out.append(f"{agenpaz_host} does not default to {bes['agenpaz']}")
    for pm in (gw, ap):
        if pm.get("routeRules") or pm.get("defaultRouteAction") or pm.get("defaultUrlRedirect"):
            out.append(f"path matcher {pm.get('name')} has route rules / a route action / a redirect")
    if ap.get("pathRules"):
        out.append(f"{agenpaz_host} has path rules {ap.get('pathRules')!r}")
    want = [{"paths": [PROVISION_PATH], "bes": bes["provision"]}] if require_provision else []
    got = [{"paths": list(r.get("paths") or []), "bes": _name(r.get("service"))} for r in gw.get("pathRules") or []]
    if got != want:
        out.append(f"{gateway_host} path rules are {got!r}, not {want!r}")
    for name, pm in pms.items():
        if pm is gw:
            continue
        if bes["provision"] in json.dumps(pm):
            out.append(f"path matcher {name} names {bes['provision']}")
    return out


def run_invoker(policy: dict, project: str, number: str, svc: str, **_) -> list[str]:
    out = []
    for role, m in _members(policy):
        if role != "roles/run.invoker":
            out.append(f"unexpected role {role} for {m}")
        elif m == "allUsers":
            if svc not in PUBLIC_SERVICES:
                out.append(f"{svc} is invokable by allUsers (it must stay private)")
        elif not is_sandbox_principal(m, project, number):
            out.append(f"run.invoker for {m}, not a sandbox principal")
    return out


CHECKS = {"foreign-policy": foreign_policy, "asset-search": asset_search, "sandbox-policy": sandbox_policy,
          "sandbox-resources": sandbox_resources,
          "secret-policy": secret_policy, "partner-secret-policy": partner_secret_policy,
          "registry-policy": registry_policy, "run-service": run_service,
          "run-invoker": run_invoker, "provision-armor": provision_armor, "provision-backend": provision_backend,
          "provision-neg": provision_neg, "url-map": url_map}
CLAIMS = {
    "foreign-policy": "project-level policy names no sandbox principal (SAs, service agents, default Compute SA, Cloud Build)",
    "asset-search": "no resource-level policy in this scope names a sandbox principal, outside the sandbox (Cloud Asset search)",
    "sandbox-resources": "sandbox resource policies: no impersonation/owner grant, allUsers only on public run services, no foreign principal but the export SA",
    "sandbox-policy": "sandbox project policy: no public grant, no project-wide secret access/admin or impersonation, no editor/owner SA, owners allowlisted, no foreign SA or WIF pool",
    "secret-policy": "only secretAccessor (exactly the service accounts its secrets list names) and secretVersionAdder (exactly the expected job accounts)",
    "partner-secret-policy": "a partner key secret: only secretVersionAdder and viewer, each held by exactly the minting job's account",
    "registry-policy": "sandbox principals hold artifactregistry.reader only",
    "run-service": "service account, digest-pinned image, env contract, every secret from this project and named in its list",
    "run-invoker": "only run.invoker; allUsers only on a public service; every other invoker a sandbox principal",
    "provision-armor": "Cloud Armor sandbox-provision-allow: rule 1000 allows exactly PROVISION_ALLOWED_SOURCE_RANGES, the default denies (403), no other rule, none in preview",
    "provision-backend": "sandbox-bes-provision: the allowlist policy attached, one backend (the provision NEG), logging at sample rate 1.0",
    "provision-neg": "the provision NEG is serverless and points at Cloud Run service provision only",
    "url-map": "exactly the two hosts; nothing but the gateway host's /_provision/* reaches bes-provision (when deployed); defaults unchanged",
}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("check", choices=sorted(CHECKS))
    ap.add_argument("--project", required=True)
    ap.add_argument("--number", default="")
    ap.add_argument("--svc", default="")
    ap.add_argument("--service-account", default="")
    ap.add_argument("--expect-member", action="append", default=[])
    ap.add_argument("--label", default="")
    ap.add_argument("--allow-registry-read", action="store_true")
    ap.add_argument("--allowed-owner", action="append", default=[])
    ap.add_argument("--drop-bucket", default="")
    ap.add_argument("--export-sa", default="")
    ap.add_argument("--expect-adder", action="append", default=[])
    ap.add_argument("--allowed-range", action="append", default=[])
    ap.add_argument("--gateway-host", default="")
    ap.add_argument("--agenpaz-host", default="")
    ap.add_argument("--prefix", default="sandbox")
    ap.add_argument("--require-provision", action="store_true")
    a = ap.parse_args(argv)
    raw = sys.stdin.read()
    try:
        data = json.loads(raw) if raw.strip() else None
    except json.JSONDecodeError:
        data = None
    if data is None:
        print(f"FAIL {a.label}: could not read {a.check} input (nothing verified)")
        return 0
    problems = CHECKS[a.check](data, project=a.project, number=a.number, svc=a.svc,
                               service_account=a.service_account, expect=a.expect_member,
                               allow_registry_read=a.allow_registry_read, allowed_owner=a.allowed_owner,
                               drop_bucket=a.drop_bucket, export_sa=a.export_sa, expect_adder=a.expect_adder,
                               allowed_range=a.allowed_range, gateway_host=a.gateway_host,
                               agenpaz_host=a.agenpaz_host, prefix=a.prefix, require_provision=a.require_provision)
    for p in problems:
        print(f"FAIL {a.label}: {p}")
    if not problems:
        print(f"ok {a.label}: {CLAIMS[a.check]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

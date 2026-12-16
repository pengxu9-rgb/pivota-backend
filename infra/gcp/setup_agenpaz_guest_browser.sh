#!/usr/bin/env bash
# Provision the AgenPaz guest browser (PIVOTA-Agent `Dockerfile.guest-browser`, `src/guestBrowser/`): its OWN
# egress lane, its identity, its two HMAC secrets (names only) and the private Cloud Run service. Operator-run;
# not run by CI. Modelled on setup_merchant_door_relay.sh (the egress template).
#
#   GB_SUBNET_CIDR=<an unused RFC1918 range, /16 to /26> \
#     infra/gcp/setup_agenpaz_guest_browser.sh staging|prod <guest-browser-sha>            DRY RUN (default)
#   APPLY=1 GB_SUBNET_CIDR=... infra/gcp/setup_agenpaz_guest_browser.sh staging|prod <sha> makes the changes
#
# A DRY RUN CALLS NOTHING (no gcloud at all, reads included) and prints the full first-run plan. APPLY=1
# reads before it writes, and every existing network resource is CHECKED, never updated: one that does not
# match is refused for a human to look at.
#
# WHAT IT CREATES (describe-then-create; a re-run creates nothing twice):
#   subnet   pivota-guest-browser              network `default`, Private Google Access on, GB_SUBNET_CIDR
#                                              (required; never defaulted, never committed)
#   router   pivota-guest-browser-router
#   address  pivota-guest-browser-egress-ip    reserved; the browser's OWN outbound address (not the payment
#                                              address partners allowlist, not the crawl or door-relay one)
#   NAT      pivota-guest-browser-nat          covers ONLY pivota-guest-browser, with ONLY that address
#   firewall pivota-guest-browser-deny-private-egress
#                                              EGRESS DENY all, priority 100, logging on, target tag
#                                              agenpaz-guest-browser only, to every private, shared-address and
#                                              link-local range: a hostile storefront cannot steer the browser
#                                              into our VPC. The app's own public-only connect proxy is the first
#                                              fence; this is the second. An outranking ALLOW egress rule is
#                                              REFUSED before anything is created.
#   identity sa-guest-browser@<project>        NO project roles (refused if it holds one); secretAccessor on
#                                              its two secrets only
#   secrets  AGENPAZ_BROWSER_INSPECT_KEY, AGENPAZ_BROWSER_OPEN_KEY
#                                              containers only. This script NEVER writes, reads or prints a
#                                              secret value. The operator adds one version to each (command
#                                              printed below); the service is not created until both have one.
#   service  agenpaz-guest-browser             FIRST RUN ONLY (see DEPLOYS). The image by DIGEST, ingress
#                                              internal, invoker IAM check pinned on, no unauthenticated
#                                              access, Direct VPC egress (all-traffic) on the subnet above with
#                                              the fenced network tag, min 0 / MAX 1 instance (one replay domain:
#                                              the nonce cache is in-process), concurrency 4, 2 CPU / 4Gi, CPU
#                                              always allocated (--no-cpu-throttling), gen2 (Chromium's sandbox
#                                              needs user namespaces). The browser sandbox is NEVER disabled:
#                                              a command, arg or env value naming no-sandbox or
#                                              disable-setuid-sandbox is refused.
#   IAM      roles/run.invoker on the service for the backend's web and worker identities (the callers per
#            docs/guest-browser.md). The deploy probe's invoker grant is setup_gateway_deploy_identities.sh's.
#
# DEPLOYS. Once the service exists, this script never deploys it again: a re-run only CHECKS the live shape
# and refuses on drift. New images go out through PIVOTA-Agent's deploy-guest-browser.yml (gates, a 0%
# candidate, /healthz, then promotion) - never from a laptop.
#
# DARK BY DEFAULT. Nothing calls the service until the backend's AGENPAZ_BROWSER_ORIGIN (and its key mounts)
# are set by a SEPARATE, reviewed backend env change. This script prints that step; it does not run it.
#
# ORDER: this script first (it creates the service and sa-guest-browser), then
# setup_gateway_deploy_identities.sh (it binds the deploy identity to the service). Runbook:
# docs/runbooks/gateway_and_guest_browser_deploy_workflows.md.
set -euo pipefail

APPLY="${APPLY:-0}"
case "$APPLY" in 0|1) ;; *) echo "APPLY must be 0 (dry run, the default) or 1 (got '$APPLY')" >&2; exit 2 ;; esac
ENV="${1:-}"; TAG="${2:-}"
case "$ENV" in
  staging) PROJECT=pivota-staging; PIVOTA_ENV=staging ;;
  prod)    PROJECT=pivota-prod;    PIVOTA_ENV=production ;;
  *) echo "usage: GB_SUBNET_CIDR=<unused RFC1918 range> [APPLY=1] $0 staging|prod <guest-browser-sha>" >&2; exit 2 ;;
esac
[ "$#" -le 2 ] || { echo "too many arguments" >&2; exit 2; }
[[ "$TAG" =~ ^[0-9a-f]{40}$ ]] || { echo "need the full 40-character lowercase commit sha the image was built from (got '$TAG')" >&2; exit 2; }

CIDR="${GB_SUBNET_CIDR:-}"
[ -n "$CIDR" ] || { echo "set GB_SUBNET_CIDR to an unused RFC1918 range (/16 to /26); it is never defaulted" >&2; exit 2; }
cidr_ok(){
  local re='^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})/([0-9]{1,2})$'
  [[ "$1" =~ $re ]] || return 1
  local a="${BASH_REMATCH[1]}" b="${BASH_REMATCH[2]}" c="${BASH_REMATCH[3]}" d="${BASH_REMATCH[4]}" p="${BASH_REMATCH[5]}" o
  for o in "$a" "$b" "$c" "$d" "$p"; do
    case "$o" in 0?*) return 1 ;; esac
    [ "$o" -le 255 ] || return 1
  done
  [ "$p" -ge 16 ] && [ "$p" -le 26 ] || return 1
  [ "$a" -eq 10 ] || { [ "$a" -eq 172 ] && [ "$b" -ge 16 ] && [ "$b" -le 31 ]; } \
    || { [ "$a" -eq 192 ] && [ "$b" -eq 168 ]; } || return 1
  local ip=$(( (a << 24) | (b << 16) | (c << 8) | d )) host=$(( (1 << (32 - p)) - 1 ))
  [ $(( ip & host )) -eq 0 ]
}
cidr_ok "$CIDR" || { echo "GB_SUBNET_CIDR='$CIDR' is not an aligned RFC1918 network with a /16 to /26 prefix" >&2; exit 2; }

GCLOUD="${GCLOUD:-gcloud}"
REGION=us-west1
NETWORK=default
SUBNET=pivota-guest-browser
ROUTER=pivota-guest-browser-router
ADDR=pivota-guest-browser-egress-ip
NAT=pivota-guest-browser-nat
NAT_MIN_PORTS=1024
NAT_MAX_PORTS=8192
FIREWALL=pivota-guest-browser-deny-private-egress
FIREWALL_PRIORITY=100
NETWORK_TAG=agenpaz-guest-browser
# The standard private (RFC1918), shared-address (RFC6598) and link-local (RFC3927) blocks: constants of the
# protocol, not anyone's infrastructure. The metadata server is exempt from VPC firewall rules (see RISKS in
# the runbook): the identity it would hand out holds no role.
DENY_RANGES="10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10,169.254.0.0/16"
SERVICE=agenpaz-guest-browser
SA_NAME=sa-guest-browser
SA="$SA_NAME@$PROJECT.iam.gserviceaccount.com"
SECRET_NAMES="AGENPAZ_BROWSER_INSPECT_KEY AGENPAZ_BROWSER_OPEN_KEY"
INVOKERS="sa-backend@$PROJECT.iam.gserviceaccount.com sa-worker@$PROJECT.iam.gserviceaccount.com"
IMAGE_REPO="$REGION-docker.pkg.dev/pivota-shared/pivota-gateway/guest-browser"
PAYMENT_ROUTER=pivota-router
# THE SHAPE (the PR #2740 review). Also what deploy-guest-browser.yml checks before every deploy.
MAX_INSTANCES=1
CONCURRENCY=4
CPU=2
MEMORY=4Gi

run(){
  if [ "$APPLY" = 1 ]; then "$GCLOUD" "$@"; else printf 'DRY-RUN: %s' "$GCLOUD"; printf ' %q' "$@"; printf '\n'; fi
}
exists(){ [ "$APPLY" = 1 ] && "$GCLOUD" "$@" >/dev/null 2>&1; }

CHECK_PY='
import ipaddress, json, sys
kind, args = sys.argv[1], sys.argv[2:]
try:
    d = json.load(sys.stdin)
except Exception:
    print("unreadable"); sys.exit(0)
last = lambda u: str(u or "").rstrip("/").rsplit("/", 1)[-1]
bad = []
def want(name, ok):
    if not ok: bad.append(name)
if kind == "subnet":
    cidr, network = args
    want("range", d.get("ipCidrRange") == cidr)
    want("private-google-access", d.get("privateIpGoogleAccess") is True)
    want("network", last(d.get("network")) == network)
elif kind == "router":
    want("network", last(d.get("network")) == args[0])
elif kind == "nat":
    subnet, addr = args
    want("scope", d.get("sourceSubnetworkIpRangesToNat") == "LIST_OF_SUBNETWORKS")
    want("subnetworks", [last(s.get("name")) for s in (d.get("subnetworks") or [])] == [subnet])
    want("allocation", d.get("natIpAllocateOption") == "MANUAL_ONLY")
    want("addresses", [last(u) for u in (d.get("natIps") or [])] == [addr])
elif kind == "firewall":
    network, ranges, tag, priority = args
    want("network", last(d.get("network")) == network)
    want("direction", d.get("direction") == "EGRESS")
    want("action", [r.get("IPProtocol") for r in (d.get("denied") or [])] == ["all"] and not d.get("allowed"))
    want("destination-ranges", sorted(d.get("destinationRanges") or []) == sorted(ranges.split(",")))
    want("target-tags", (d.get("targetTags") or []) == [tag])
    want("no-other-targets", not d.get("targetServiceAccounts"))
    want("priority", str(d.get("priority")) == priority)
    want("enabled", not d.get("disabled"))
elif kind == "allow_overrides":
    network, ranges, tag, sa, priority = args
    if not isinstance(d, list):
        print("unreadable"); sys.exit(0)
    fenced = [ipaddress.ip_network(r) for r in ranges.split(",")]
    for r in d:
        if r.get("direction") != "EGRESS" or not r.get("allowed") or r.get("disabled"): continue
        if last(r.get("network")) != network or int(r.get("priority", 1000)) >= int(priority): continue
        tags, sas = r.get("targetTags") or [], r.get("targetServiceAccounts") or []
        if (tags or sas) and tag not in tags and sa not in sas: continue
        dests = []
        for v in (r.get("destinationRanges") or ["0.0.0.0/0"]):
            try: dests.append(ipaddress.ip_network(v, strict=False))
            except ValueError: pass
        if any(x.version == 4 and x.overlaps(f) for x in dests for f in fenced):
            print(r.get("name"))
    sys.exit(0)
elif kind == "project_roles":
    member = args[0]
    if not isinstance(d, dict):
        print("unreadable"); sys.exit(0)
    print(" ".join(sorted(b.get("role", "") for b in (d.get("bindings") or []) if member in (b.get("members") or []))))
    sys.exit(0)
elif kind == "service":
    sa, tag, subnet, maxi, conc, secrets = args
    t = (d.get("spec") or {}).get("template") or {}
    ann = (t.get("metadata") or {}).get("annotations") or {}
    svc_ann = (d.get("metadata") or {}).get("annotations") or {}
    spec = t.get("spec") or {}
    c = (spec.get("containers") or [{}])[0]
    want("ingress", svc_ann.get("run.googleapis.com/ingress") == "internal")
    want("max-instances", ann.get("autoscaling.knative.dev/maxScale") == maxi)
    want("concurrency", str(spec.get("containerConcurrency")) == conc)
    want("cpu-always-allocated", ann.get("run.googleapis.com/cpu-throttling") == "false")
    want("gen2", ann.get("run.googleapis.com/execution-environment") == "gen2")
    want("vpc-egress", ann.get("run.googleapis.com/vpc-access-egress") == "all-traffic")
    net = json.loads(ann.get("run.googleapis.com/network-interfaces") or "[]")
    want("subnet+tag", any(n.get("subnetwork") == subnet and tag in (n.get("tags") or []) for n in net))
    want("service-account", spec.get("serviceAccountName") == sa)
    env = c.get("env") or []
    names = sorted(e.get("name") for e in env if (e.get("valueFrom") or {}).get("secretKeyRef"))
    want("secrets", names == sorted(secrets.split(",")))
    blob = " ".join([*(c.get("command") or []), *(c.get("args") or [])] + [str(e.get("value") or "") for e in env])
    want("browser-sandbox", "no-sandbox" not in blob and "disable-setuid-sandbox" not in blob)
print(",".join(bad) or "ok")
'
verdict(){ python3 -c "$CHECK_PY" "$@" 2>/dev/null || echo unreadable; }
existing_ok(){ # <label> <kind> <kind args...> -- <describe argv...>
  local label="$1" kind="$2"; shift 2
  local args=() json v
  while [ "$1" != -- ]; do args+=("$1"); shift; done; shift
  json=$("$GCLOUD" "$@" --format=json 2>/dev/null) || json=""
  v=$(printf '%s' "$json" | verdict "$kind" "${args[@]}")
  [ "$v" = ok ] || { echo "$label exists but does not match (mismatch: $v); refusing (nothing changed)" >&2; exit 1; }
}

if [ "$APPLY" = 1 ]; then echo "== APPLY=1: changing $PROJECT"; else echo "== DRY RUN (nothing is called; APPLY=1 to apply). Every resource is shown as if absent."; fi

# ── PREFLIGHT (APPLY only; reads; a refusal here leaves NOTHING created) ────────────────────────────────
if [ "$APPLY" = 1 ]; then
  DIGEST="$("$GCLOUD" artifacts docker images describe "$IMAGE_REPO:$TAG" --format='value(image_summary.digest)' 2>/dev/null || true)"
  [[ "$DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]] \
    || { echo "no guest-browser image for $TAG in pivota-gateway (build-gateway-image.yml builds it on merge with AGENPAZ_GUEST_BROWSER_BUILD_ENABLED); refusing" >&2; exit 1; }
  IMAGE="$IMAGE_REPO@$DIGEST"
  FIREWALL_LIST=$("$GCLOUD" compute firewall-rules list --project "$PROJECT" --format=json) \
    || { echo "could not list $PROJECT's firewall rules; refusing (nothing changed)" >&2; exit 1; }
  OVERRIDES=$(printf '%s' "$FIREWALL_LIST" | verdict allow_overrides "$NETWORK" "$DENY_RANGES" "$NETWORK_TAG" "$SA" "$FIREWALL_PRIORITY")
  case "$OVERRIDES" in
    "") ;;
    unreadable) echo "could not parse $PROJECT's firewall rules; refusing (nothing changed)" >&2; exit 1 ;;
    *) echo "these EGRESS ALLOW rules outrank $FIREWALL and reach the browser: ${OVERRIDES//$'\n'/ }; refusing (nothing changed)" >&2; exit 1 ;;
  esac
  PAYMENT_SCOPE=$("$GCLOUD" compute routers describe "$PAYMENT_ROUTER" --region "$REGION" --project "$PROJECT" \
    --format="value(nats[0].sourceSubnetworkIpRangesToNat)" 2>/dev/null || true)
  [ "$PAYMENT_SCOPE" != "ALL_SUBNETWORKS_ALL_IP_RANGES" ] \
    || { echo "payment NAT still covers all subnets; run migrate_payment_nat_to_default_subnet.sh first" >&2; exit 3; }
  POLICY_JSON=$("$GCLOUD" projects get-iam-policy "$PROJECT" --format=json) \
    || { echo "could not read $PROJECT's IAM policy; refusing" >&2; exit 1; }
  ROLES=$(printf '%s' "$POLICY_JSON" | verdict project_roles "serviceAccount:$SA")
  case "$ROLES" in
    "") ;;
    unreadable) echo "could not parse $PROJECT's IAM policy; refusing" >&2; exit 1 ;;
    *) echo "$SA holds project roles ($ROLES); it must hold none; refusing" >&2; exit 1 ;;
  esac
else
  IMAGE="$IMAGE_REPO@sha256:<digest of guest-browser:$TAG>"
fi

# ── NETWORK ─────────────────────────────────────────────────────────────────────────────────────────────
echo "== subnet: $SUBNET"
if exists compute networks subnets describe "$SUBNET" --region "$REGION" --project "$PROJECT"; then
  existing_ok "$SUBNET" subnet "$CIDR" "$NETWORK" -- compute networks subnets describe "$SUBNET" --region "$REGION" --project "$PROJECT"
else
  run compute networks subnets create "$SUBNET" --network "$NETWORK" --region "$REGION" --project "$PROJECT" \
    --range "$CIDR" --enable-private-ip-google-access
fi
echo "== address: $ADDR"
exists compute addresses describe "$ADDR" --region "$REGION" --project "$PROJECT" \
  || run compute addresses create "$ADDR" --region "$REGION" --project "$PROJECT" \
       --description="Dedicated outbound address for the AgenPaz guest browser (not for payment partners)"
echo "== router: $ROUTER"
if exists compute routers describe "$ROUTER" --region "$REGION" --project "$PROJECT"; then
  existing_ok "$ROUTER" router "$NETWORK" -- compute routers describe "$ROUTER" --region "$REGION" --project "$PROJECT"
else
  run compute routers create "$ROUTER" --network "$NETWORK" --region "$REGION" --project "$PROJECT"
fi
echo "== nat: $NAT"
if exists compute routers nats describe "$NAT" --router "$ROUTER" --region "$REGION" --project "$PROJECT"; then
  existing_ok "$NAT" nat "$SUBNET" "$ADDR" -- compute routers nats describe "$NAT" --router "$ROUTER" --region "$REGION" --project "$PROJECT"
else
  run compute routers nats create "$NAT" --router "$ROUTER" --region "$REGION" --project "$PROJECT" \
    --nat-custom-subnet-ip-ranges="$SUBNET" --nat-external-ip-pool="$ADDR" \
    --enable-dynamic-port-allocation --min-ports-per-vm="$NAT_MIN_PORTS" --max-ports-per-vm="$NAT_MAX_PORTS" \
    --enable-logging --log-filter=ERRORS_ONLY
fi
echo "== firewall: $FIREWALL (created BEFORE the service, so the browser never runs without it)"
if exists compute firewall-rules describe "$FIREWALL" --project "$PROJECT"; then
  existing_ok "$FIREWALL" firewall "$NETWORK" "$DENY_RANGES" "$NETWORK_TAG" "$FIREWALL_PRIORITY" -- \
    compute firewall-rules describe "$FIREWALL" --project "$PROJECT"
else
  run compute firewall-rules create "$FIREWALL" --project "$PROJECT" --network "$NETWORK" \
    --direction EGRESS --action DENY --rules all --priority "$FIREWALL_PRIORITY" \
    --target-tags="$NETWORK_TAG" --destination-ranges="$DENY_RANGES" --enable-logging \
    --description="The AgenPaz guest browser never reaches private, shared or link-local addresses"
fi

# ── IDENTITY + SECRETS (names only) ─────────────────────────────────────────────────────────────────────
echo "== identity: $SA (no project roles)"
exists iam service-accounts describe "$SA" --project "$PROJECT" \
  || run iam service-accounts create "$SA_NAME" --project "$PROJECT" --display-name="AgenPaz guest browser (no roles)" --quiet
MISSING_VERSIONS=""
for secret in $SECRET_NAMES; do
  echo "== secret $secret (container only; values are never handled here)"
  exists secrets describe "$secret" --project "$PROJECT" \
    || run secrets create "$secret" --project "$PROJECT" --replication-policy=automatic --quiet
  run secrets add-iam-policy-binding "$secret" --project "$PROJECT" \
    --member="serviceAccount:$SA" --role=roles/secretmanager.secretAccessor --quiet
  if [ "$APPLY" = 1 ]; then
    v=$("$GCLOUD" secrets versions list "$secret" --project "$PROJECT" --filter=state=ENABLED --limit=1 --format='value(name)' 2>/dev/null || true)
    [ -n "$v" ] || MISSING_VERSIONS="$MISSING_VERSIONS $secret"
  fi
done

# ── THE SERVICE (first run only) ────────────────────────────────────────────────────────────────────────
SECRET_FLAGS="AGENPAZ_BROWSER_INSPECT_KEY=AGENPAZ_BROWSER_INSPECT_KEY:latest,AGENPAZ_BROWSER_OPEN_KEY=AGENPAZ_BROWSER_OPEN_KEY:latest"
if exists run services describe "$SERVICE" --region "$REGION" --project "$PROJECT"; then
  echo "== service $SERVICE exists: checking its shape (never redeployed here; deploys are deploy-guest-browser.yml's)"
  existing_ok "$SERVICE" service "$SA" "$NETWORK_TAG" "$SUBNET" "$MAX_INSTANCES" "$CONCURRENCY" \
    "AGENPAZ_BROWSER_INSPECT_KEY,AGENPAZ_BROWSER_OPEN_KEY" -- run services describe "$SERVICE" --region "$REGION" --project "$PROJECT"
  echo "   shape ok"
else
  if [ -n "$MISSING_VERSIONS" ]; then
    echo "these secrets have no ENABLED version:$MISSING_VERSIONS. Add one to each (below), then re-run; the service was NOT created." >&2
    for s in $MISSING_VERSIONS; do
      echo "  python3 -c 'import secrets; print(secrets.token_urlsafe(48), end=\"\")' | gcloud secrets versions add $s --project $PROJECT --data-file=-" >&2
    done
    exit 4
  fi
  echo "== service $SERVICE (first deploy: image $IMAGE)"
  run run deploy "$SERVICE" --project "$PROJECT" --region "$REGION" \
    --image "$IMAGE" \
    --service-account "$SA" \
    --network "$NETWORK" --subnet "$SUBNET" --network-tags="$NETWORK_TAG" --vpc-egress all-traffic \
    --ingress internal --no-allow-unauthenticated --invoker-iam-check \
    --min-instances 0 --max-instances "$MAX_INSTANCES" --concurrency "$CONCURRENCY" \
    --cpu "$CPU" --memory "$MEMORY" --no-cpu-throttling --execution-environment gen2 \
    --port 8080 --timeout 30s \
    --set-env-vars "PIVOTA_ENV=$PIVOTA_ENV,PIVOTA_SERVICE_NAME=$SERVICE,PIVOTA_COMMIT_SHA=$TAG" \
    --set-secrets "$SECRET_FLAGS" \
    --labels "env=$ENV,managed-by=infra-gcp,lane=agenpaz-guest-browser" \
    --quiet
fi

for inv in $INVOKERS; do
  echo "== invoker: $inv"
  run run services add-iam-policy-binding "$SERVICE" --region "$REGION" --project "$PROJECT" \
    --member="serviceAccount:$inv" --role=roles/run.invoker --quiet
done

echo
echo "AgenPaz guest browser is provisioned in $PROJECT ($([ "$APPLY" = 1 ] && echo applied || echo 'dry run: nothing changed')). DARK: nothing calls it yet."
echo "  egress: subnet $SUBNET (tag $NETWORK_TAG) -> $NAT -> $ADDR; private ranges denied by $FIREWALL"
echo "NEXT:"
echo "  1. setup_gateway_deploy_identities.sh (APPLY=1): the deploy identity and its gates bind to this service."
echo "  2. Turn on deploy-guest-browser.yml (GUEST_BROWSER_DEPLOY_ENABLED=true); deploy from it, never from here."
echo "  3. SEPARATE reviewed backend env change (not done here): AGENPAZ_BROWSER_ORIGIN=<service URL>; mount the"
echo "     inspect key on web and both keys on the worker; callers send an ID token (audience = service URL)."

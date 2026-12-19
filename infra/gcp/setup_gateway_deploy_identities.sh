#!/usr/bin/env bash
# The keyless identities and the two gate jobs that PIVOTA-Agent's merge-triggered deploy workflows use:
#   .github/workflows/deploy-gateway-prod.yml   (Cloud Run `gateway`)
#   .github/workflows/deploy-guest-browser.yml  (Cloud Run `agenpaz-guest-browser`)
#
#   infra/gcp/setup_gateway_deploy_identities.sh             DRY RUN (the default): prints every command
#   APPLY=1 infra/gcp/setup_gateway_deploy_identities.sh     makes the changes
#   SKIP_GUEST_BROWSER=1 ...                                 the gateway half only (the browser service
#                                                            does not exist yet)
#
# FOR THE OWNER TO RUN. It creates Workload Identity providers, service accounts, two Cloud Run jobs, a log
# view and IAM bindings; agents do not make IAM changes. Idempotent: every create is describe-first and
# every binding is an add, so a re-run reconciles and creates nothing twice. Runbook:
# docs/runbooks/gateway_and_guest_browser_deploy_workflows.md (it says which script runs first).
#
# Both workflows ship DARK. Nothing here turns them on: each does nothing until its repository variable
# (GATEWAY_DEPLOY_ENABLED / GUEST_BROWSER_DEPLOY_ENABLED) is `true`. Run this, then set the variable.
#
# ── WHAT IT CREATES ─────────────────────────────────────────────────────────────────────────────────────
# pivota-shared (in the existing github-actions pool; setup_github_wif.sh creates the pool):
#   provider github-gw-deploy   condition: PIVOTA-Agent's immutable repo id, refs/heads/main, workflow_ref
#                               == deploy-gateway-prod.yml on main, events workflow_run/workflow_dispatch
#   provider github-gb-deploy   the same for deploy-guest-browser.yml, event workflow_dispatch only
#   account  sa-gateway-deploy        impersonable ONLY by the gateway workflow's tokens (see LANES)
#   account  sa-guest-browser-deploy  impersonable ONLY by the browser workflow's tokens
# pivota-prod:
#   account  sa-deploy-pregate   runs the open-order pregate job; secretAccessor on DB_SECRET ONLY
#   account  sa-deploy-probe     runs the candidate probe job; NO roles except run.invoker on the browser
#   job      deploy-open-order-pregate   READ-ONLY: deploy_open_order_pregate.sql (sha256 pinned below) in
#                                        a read-only transaction; prints its rows and ONE verdict line
#   job      deploy-candidate-probe      GETs one Cloud Run URL from inside the VPC; exit code = verdict
#   log view _Default/deploy-gate-jobs   the pregate job's log lines and nothing else
#
# ── WHAT EACH DEPLOY ACCOUNT MAY DO (least privilege; nothing project-wide that reads or writes data) ───
#   roles/run.developer               on ITS service only (resource-level binding): new revisions, traffic
#   roles/iam.serviceAccountUser      on ITS service's runtime account only (a revision runs as it)
#   roles/artifactregistry.reader     on the image repositories it deploys from, only
#   roles/run.jobsExecutor            on deploy-open-order-pregate (run it as written: NO overrides)
#   roles/run.jobsExecutorWithOverrides  on deploy-candidate-probe (the URL to probe is an override)
#   roles/logging.viewAccessor        on the deploy-gate-jobs view only (IAM condition on the view name)
#   roles/monitoring.viewer           on pivota-prod: request-count METRICS for the 5xx window. Metrics,
#                                     not logs: no request content, no headers, no bodies.
# It holds no run.admin, no project-level serviceAccountUser, no secret access and no logging.viewer, and
# it cannot create or change a job: the pregate SQL and the probe program are fixed HERE, by the operator.
#
# ── LANES: WHY THE BINDING IS NOT `attribute.repository_id` ──────────────────────────────────────────────
# Every provider in a pool shares one principal namespace. setup_gateway_image_build_identity.sh binds
# sa-gateway-image-build to principalSet .../attribute.repository_id/<PIVOTA-Agent id>. If these providers
# mapped repository_id too, a token from EITHER deploy workflow could impersonate the image-build account,
# and a token from the build workflow could impersonate a deploy account. So these providers map NO
# repository_id, and no attribute.repository either (the pool's other accounts are bound by
# attribute.repository_id, and were once by attribute.repository; a deploy token must land in neither). Each maps `attribute.deploy_lane`, computed from the token's workflow_ref (and `none` for
# anything else), and each deploy account is bound to its lane alone:
#   principalSet://.../attribute.deploy_lane/gateway-prod        -> sa-gateway-deploy
#   principalSet://.../attribute.deploy_lane/guest-browser-prod  -> sa-guest-browser-deploy
# The provider CONDITION is still the security boundary (repo id + main + this workflow file + event);
# the lane mapping is the second lock, so one workflow's token can never become the other's account.
#
# ── THE PREGATE IS THE HAND GATE'S QUERY ─────────────────────────────────────────────────────────────────
# deploy_open_order_pregate.sql is byte-for-byte the open-order read the controller's hand gate runs before
# a gateway deploy (A2A non-terminal total + per state, A2A orphan payment tokens, Reap non-terminal total +
# per state). The job verdict is `clear` only when all three totals are n=0, no per-state line exists and
# the transaction really was read-only. The rows (counts) go to Cloud Logging only; the public workflow
# log prints the verdict word and nothing else.
#
# WHY THE VERDICT IS A LOG LINE AND NOT THE EXIT CODE. An open order is a normal state, not a failure, and
# the prod job-failing alert policy pages on every failed execution of a standing job (duration 0s). A
# pregate that exited non-zero on "hold" would page someone on every held deploy. So the job exits 0
# whenever the read COMPLETED and says hold/clear in one line; it exits non-zero only when the read itself
# failed (bad SQL pin, no DB) - which is worth a page. The workflow reads the verdict through the log
# view (retrying for ingestion lag) and treats a missing verdict as "not clear".
#
# The probe keeps the exit code as its verdict (as deploy_gateway.sh's in-VPC probe does): a candidate
# that fails its health check in prod is worth the page.
#
# ── RESIDUAL RISKS, stated so they are decisions ─────────────────────────────────────────────────────────
#   * run.developer on a service can rewrite that service's env and secret REFERENCES (not secret values).
#     The workflow only ever sends --image and --update-env-vars PIVOTA_COMMIT_SHA; IAM does not enforce it.
#   * run.jobsExecutorWithOverrides lets a deploy workflow override the probe job's ARGS, i.e. run other
#     Python as sa-deploy-probe inside the VPC. That account holds no project role and no secret; its one
#     grant is run.invoker on the browser service (which also demands the HMAC keys it does not have).
#   * The pregate's read-only property is the transaction mode (asserted by the job) on the app's DSN, not
#     a read-only database role. Point DB_SECRET at a read-only role's DSN when one exists.
set -euo pipefail

APPLY="${APPLY:-0}"
case "$APPLY" in 0|1) ;; *) echo "APPLY must be 0 (dry run, the default) or 1 (got '$APPLY')" >&2; exit 2 ;; esac
SKIP_GUEST_BROWSER="${SKIP_GUEST_BROWSER:-0}"
case "$SKIP_GUEST_BROWSER" in 0|1) ;; *) echo "SKIP_GUEST_BROWSER must be 0 or 1" >&2; exit 2 ;; esac
[ "$#" = 0 ] || { echo "no arguments (APPLY=1 to apply; SKIP_GUEST_BROWSER=1 for the gateway half only)" >&2; exit 2; }

GCLOUD="${GCLOUD:-gcloud}"
HERE="$(cd "$(dirname "$0")" && pwd)"
SHARED=pivota-shared
PROD=pivota-prod
REGION=us-west1
POOL=github-actions
REPO=pengxu9-rgb/PIVOTA-Agent
# PIVOTA-Agent's IMMUTABLE numeric id, the same constant setup_gateway_image_build_identity.sh pins.
REPO_ID=1100586824

GW_WORKFLOW=.github/workflows/deploy-gateway-prod.yml
GW_PROVIDER=github-gw-deploy
GW_LANE=gateway-prod
GW_EVENTS="'workflow_run', 'workflow_dispatch'"
GW_SA_NAME="sa-gateway-deploy"
GW_SERVICE=gateway
GW_RUNTIME_SA="sa-gateway@$PROD.iam.gserviceaccount.com"
GW_IMAGE_REPOS="pivota pivota-gateway"   # _gateway_image.sh's resolution order

GB_WORKFLOW=.github/workflows/deploy-guest-browser.yml
GB_PROVIDER=github-gb-deploy
GB_LANE=guest-browser-prod
GB_EVENTS="'workflow_dispatch'"
GB_SA_NAME="sa-guest-browser-deploy"
GB_SERVICE=agenpaz-guest-browser
GB_RUNTIME_SA="sa-guest-browser@$PROD.iam.gserviceaccount.com"
GB_IMAGE_REPOS="pivota-gateway"

PREGATE_JOB=deploy-open-order-pregate
PREGATE_SA="sa-deploy-pregate@$PROD.iam.gserviceaccount.com"
PROBE_JOB=deploy-candidate-probe
PROBE_SA="sa-deploy-probe@$PROD.iam.gserviceaccount.com"
LOG_VIEW=deploy-gate-jobs
# The secret NAME holding the DSN the pregate reads with (never a value). Override to a read-only role's
# DSN secret when one exists; see RESIDUAL RISKS.
DB_SECRET="${DB_SECRET:-DATABASE_URL}"
[[ "$DB_SECRET" =~ ^[A-Za-z0-9_-]+$ ]] || { echo "DB_SECRET must be a secret name" >&2; exit 2; }

PREGATE_SQL="$HERE/deploy_open_order_pregate.sql"
# The reviewed read. A changed file is refused before any gcloud call: change the SQL and this pin in the
# same reviewed commit.
PREGATE_SQL_SHA256=70399fd1c90fe95a801972676efc000bf5fb36f2f3b568b40b9137c237eac1c0

sha256_of(){ python3 -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$1"; }
[ -f "$PREGATE_SQL" ] || { echo "missing $PREGATE_SQL" >&2; exit 1; }
GOT_SHA="$(sha256_of "$PREGATE_SQL")"
[ "$GOT_SHA" = "$PREGATE_SQL_SHA256" ] \
  || { echo "REFUSING: $PREGATE_SQL is not the reviewed pregate (sha256 $GOT_SHA, pinned $PREGATE_SQL_SHA256)" >&2; exit 1; }
# A read-only query: no write verb may start a line (the job's read-only transaction is the real fence).
if grep -qiE '^[[:space:]]*(insert|update|delete|alter|create|drop|truncate|grant|copy|call|vacuum|refresh)\b' "$PREGATE_SQL"; then
  echo "REFUSING: a write verb in $PREGATE_SQL" >&2; exit 1
fi
PREGATE_SQL_B64="$(python3 -c 'import base64,sys; print(base64.b64encode(open(sys.argv[1],"rb").read()).decode())' "$PREGATE_SQL")"

# ── run / read ──────────────────────────────────────────────────────────────────────────────────────────
# A DRY RUN CALLS NOTHING: no gcloud at all, reads included. Every resource is then assumed absent, so the
# printout is the full plan of a first run. APPLY=1 reads before it writes.
run(){
  if [ "$APPLY" = 1 ]; then "$GCLOUD" "$@"; else printf 'DRY-RUN: %s' "$GCLOUD"; printf ' %q' "$@"; printf '\n'; fi
}
exists(){ [ "$APPLY" = 1 ] && "$GCLOUD" "$@" >/dev/null 2>&1; }

if [ "$APPLY" = 1 ]; then
  echo "== APPLY=1: changing $SHARED and $PROD"
else
  echo "== DRY RUN (nothing is called; APPLY=1 to apply). Every resource is shown as if absent."
fi

# ── preflight (APPLY only) ──────────────────────────────────────────────────────────────────────────────
if [ "$APPLY" = 1 ]; then
  SHARED_NUM="$("$GCLOUD" projects describe "$SHARED" --format='value(projectNumber)')"
  [ -n "$SHARED_NUM" ] || { echo "cannot read $SHARED project number" >&2; exit 1; }
  "$GCLOUD" iam workload-identity-pools describe "$POOL" --location=global --project="$SHARED" >/dev/null \
    || { echo "pool $POOL missing; run setup_github_wif.sh first" >&2; exit 1; }
  "$GCLOUD" iam service-accounts describe "$GW_RUNTIME_SA" --project "$PROD" >/dev/null 2>&1 \
    || { echo "missing runtime account $GW_RUNTIME_SA" >&2; exit 1; }
  "$GCLOUD" run services describe "$GW_SERVICE" --region "$REGION" --project "$PROD" >/dev/null 2>&1 \
    || { echo "missing Cloud Run service $GW_SERVICE in $PROD" >&2; exit 1; }
  if [ "$SKIP_GUEST_BROWSER" = 0 ]; then
    "$GCLOUD" run services describe "$GB_SERVICE" --region "$REGION" --project "$PROD" >/dev/null 2>&1 \
      || { echo "missing $GB_SERVICE in $PROD: run setup_agenpaz_guest_browser.sh (APPLY=1) first, or pass SKIP_GUEST_BROWSER=1" >&2; exit 1; }
    "$GCLOUD" iam service-accounts describe "$GB_RUNTIME_SA" --project "$PROD" >/dev/null 2>&1 \
      || { echo "missing runtime account $GB_RUNTIME_SA (setup_agenpaz_guest_browser.sh creates it)" >&2; exit 1; }
  fi
  # The gate jobs run on the image `web` SERVES (a digest), the image the hand gate's runner uses too.
  # GATE_IMAGE overrides; it must be a digest reference either way, so a moving tag can never change
  # what the gate jobs run.
  if [ -z "${GATE_IMAGE:-}" ]; then
    # shellcheck source=infra/gcp/_serving_revision.sh
    . "$HERE/_serving_revision.sh"
    GATE_IMAGE="$(PROJECT="$PROD" serving_image web)" || { echo "cannot read web's serving image" >&2; exit 1; }
  fi
  [[ "$GATE_IMAGE" =~ @sha256:[0-9a-f]{64}$ ]] \
    || { echo "GATE_IMAGE must be a digest reference (...@sha256:<64 hex>), got '$GATE_IMAGE'" >&2; exit 1; }
else
  SHARED_NUM='<pivota-shared project number>'
  GATE_IMAGE="${GATE_IMAGE:-us-west1-docker.pkg.dev/pivota-shared/pivota/backend@sha256:<web serving digest>}"
fi
POOL_PATH="projects/$SHARED_NUM/locations/global/workloadIdentityPools/$POOL"

# ── providers ───────────────────────────────────────────────────────────────────────────────────────────
ensure_provider(){ # <provider> <workflow> <lane> <events> <display>
  local provider="$1" workflow="$2" lane="$3" events="$4" display="$5" ref condition mapping
  ref="$REPO/$workflow@refs/heads/main"
  condition="assertion.repository_id == '$REPO_ID' && assertion.ref == 'refs/heads/main'"
  condition="$condition && assertion.workflow_ref == '$ref' && assertion.event_name in [$events]"
  # NO attribute.repository_id and NO attribute.repository (see LANES): either would put these tokens in a
  # pool-wide principalSet another provider's account may be bound to. google.subject still names the repo,
  # ref and workflow run in audit logs.
  mapping="google.subject=assertion.sub"
  mapping="$mapping,attribute.deploy_lane=(assertion.workflow_ref == '$ref' ? '$lane' : 'none')"
  if exists iam workload-identity-pools providers describe "$provider" \
       --workload-identity-pool="$POOL" --location=global --project="$SHARED"; then
    echo "== provider $provider exists - reconciling condition and mapping"
    run iam workload-identity-pools providers update-oidc "$provider" \
      --workload-identity-pool="$POOL" --location=global --project="$SHARED" \
      --issuer-uri="https://token.actions.githubusercontent.com" \
      --attribute-mapping="$mapping" --attribute-condition="$condition" --quiet
  else
    echo "== creating provider $provider"
    run iam workload-identity-pools providers create-oidc "$provider" \
      --workload-identity-pool="$POOL" --location=global --project="$SHARED" \
      --display-name="$display" \
      --issuer-uri="https://token.actions.githubusercontent.com" \
      --attribute-mapping="$mapping" --attribute-condition="$condition" --quiet
  fi
}

ensure_sa(){ # <email> <display>
  local email="$1" display="$2" name project
  name="${email%%@*}"; project="${email#*@}"; project="${project%%.iam.gserviceaccount.com}"
  if exists iam service-accounts describe "$email" --project "$project"; then
    echo "== account $email exists"
  else
    echo "== creating account $email"
    run iam service-accounts create "$name" --project "$project" --display-name="$display" --quiet
  fi
}

# ── one deploy lane ─────────────────────────────────────────────────────────────────────────────────────
grant_deploy_lane(){ # <sa email> <lane> <service> <runtime sa> <image repos>
  local sa="$1" lane="$2" service="$3" runtime="$4" repos="$5" repo member
  member="serviceAccount:$sa"
  echo "== $sa: impersonable by lane $lane only"
  run iam service-accounts add-iam-policy-binding "$sa" --project "$SHARED" \
    --role=roles/iam.workloadIdentityUser \
    --member="principalSet://iam.googleapis.com/$POOL_PATH/attribute.deploy_lane/$lane" --quiet
  echo "   roles/run.developer on service $service (resource-level, not the project)"
  run run services add-iam-policy-binding "$service" --region "$REGION" --project "$PROD" \
    --member="$member" --role=roles/run.developer --quiet
  echo "   roles/iam.serviceAccountUser on $runtime only"
  run iam service-accounts add-iam-policy-binding "$runtime" --project "$PROD" \
    --member="$member" --role=roles/iam.serviceAccountUser --quiet
  for repo in $repos; do
    echo "   roles/artifactregistry.reader on repository $repo only"
    run artifacts repositories add-iam-policy-binding "$repo" --location "$REGION" --project "$SHARED" \
      --member="$member" --role=roles/artifactregistry.reader --quiet
  done
  echo "   roles/run.jobsExecutor on $PREGATE_JOB (no overrides)"
  run run jobs add-iam-policy-binding "$PREGATE_JOB" --region "$REGION" --project "$PROD" \
    --member="$member" --role=roles/run.jobsExecutor --quiet
  echo "   roles/run.jobsExecutorWithOverrides on $PROBE_JOB"
  run run jobs add-iam-policy-binding "$PROBE_JOB" --region "$REGION" --project "$PROD" \
    --member="$member" --role=roles/run.jobsExecutorWithOverrides --quiet
  echo "   roles/logging.viewAccessor on view $LOG_VIEW only (IAM condition)"
  run projects add-iam-policy-binding "$PROD" --member="$member" --role=roles/logging.viewAccessor \
    --condition="expression=resource.name == \"projects/$PROD/locations/global/buckets/_Default/views/$LOG_VIEW\",title=$LOG_VIEW-only" \
    --quiet
  echo "   roles/monitoring.viewer on $PROD (request-count metrics for the 5xx window)"
  run projects add-iam-policy-binding "$PROD" --member="$member" --role=roles/monitoring.viewer \
    --condition=None --quiet
}

# ── the gate jobs' programs (fixed here; the deploy accounts can run them, never change them) ───────────
# Neither program may contain `|`: it is the --args delimiter (gcloud splits --args on commas).
PREGATE_PY='import asyncio, base64, hashlib, os, sys
SQL = base64.b64decode(os.environ["PREGATE_SQL_B64"]).decode()
if hashlib.sha256(SQL.encode()).hexdigest() != os.environ["PREGATE_SQL_SHA256"]:
    print("DEPLOY_PREGATE_REFUSED sql_sha256_mismatch", flush=True)
    sys.exit(2)
KEYS = ("PG_A2A_NONTERMINAL_TOTAL", "PG_A2A_ORPHAN_TOKENS", "PG_REAP_NONTERMINAL_TOTAL")
async def read():
    import asyncpg
    conn = await asyncpg.connect(os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://"), command_timeout=60)
    try:
        tr = conn.transaction(readonly=True)
        await tr.start()
        try:
            await conn.execute("SET LOCAL statement_timeout = 20000")
            await conn.execute("SET LOCAL lock_timeout = 2000")
            ro = await conn.fetchval("SHOW transaction_read_only")
            rows = [str(r[0]) for r in await conn.fetch(SQL)]
        finally:
            await tr.rollback()
    finally:
        await conn.close()
    return ro, rows
ro, rows = asyncio.run(read())
for line in rows:
    print(line, flush=True)
totals = {}
for line in rows:
    key, sep, n = line.partition(" n=")
    if sep and key in KEYS:
        totals.setdefault(key, n)
states = [l for l in rows if l.startswith("PG_A2A_NONTERMINAL state=") or l.startswith("PG_REAP_NONTERMINAL state=")]
clear = ro == "on" and all(totals.get(k) == "0" for k in KEYS) and not states
print("DEPLOY_PREGATE_VERDICT " + ("clear" if clear else "hold"), flush=True)'

PROBE_PY='import json, os, sys, urllib.request
from urllib.parse import urlsplit
url = os.environ.get("PROBE_URL", "")
u = urlsplit(url)
if u.scheme != "https" or not (u.hostname or "").endswith(".run.app"):
    print("PROBE_REFUSED not_a_cloud_run_url", flush=True)
    sys.exit(2)
q = urllib.request.Request(url, headers={"Cache-Control": "no-store"})
aud = os.environ.get("PROBE_AUDIENCE", "")
if aud:
    t = urllib.request.Request("http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity?audience=" + aud, headers={"Metadata-Flavor": "Google"})
    q.add_header("Authorization", "Bearer " + urllib.request.urlopen(t, timeout=10).read().decode())
r = urllib.request.urlopen(q, timeout=25)
body = r.read(65536)
print("PROBE_STATUS=" + str(r.status), flush=True)
if r.status != 200 or r.geturl() != url:
    sys.exit(1)
want = os.environ.get("PROBE_EXPECT_SHA", "")
key = os.environ.get("PROBE_REQUIRE_TRUE", "")
if want or key:
    d = json.loads(body)
    d = d if isinstance(d, dict) else {}
    if want:
        v = d.get("version") if isinstance(d.get("version"), dict) else {}
        full = str(v.get("full_sha") or "")
        short = str(v.get("commit") or "")
        ok = (full == want) if full else (len(short) >= 12 and want.startswith(short))
        if not ok:
            print("PROBE_COMMIT_MISMATCH", flush=True)
            sys.exit(1)
    if key and d.get(key) is not True:
        print("PROBE_KEY_NOT_TRUE " + key, flush=True)
        sys.exit(1)
print("PROBE_OK", flush=True)'
for _p in "$PREGATE_PY" "$PROBE_PY"; do
  case "$_p" in *"|"*) echo "a gate program contains '|', the --args delimiter; refusing" >&2; exit 1 ;; esac
done

# ── providers + deploy accounts (pivota-shared) ─────────────────────────────────────────────────────────
ensure_provider "$GW_PROVIDER" "$GW_WORKFLOW" "$GW_LANE" "$GW_EVENTS" "GitHub OIDC (gateway prod deploy)"
ensure_sa "$GW_SA_NAME@$SHARED.iam.gserviceaccount.com" "Gateway prod deploy (GitHub Actions)"
if [ "$SKIP_GUEST_BROWSER" = 0 ]; then
  ensure_provider "$GB_PROVIDER" "$GB_WORKFLOW" "$GB_LANE" "$GB_EVENTS" "GitHub OIDC (guest browser deploy)"
  ensure_sa "$GB_SA_NAME@$SHARED.iam.gserviceaccount.com" "Guest browser prod deploy (GitHub Actions)"
fi

# ── gate accounts + jobs + view (pivota-prod) ───────────────────────────────────────────────────────────
ensure_sa "$PREGATE_SA" "Deploy open-order pregate (read-only; one secret)"
ensure_sa "$PROBE_SA" "Deploy candidate probe (no roles)"
echo "== $PREGATE_SA: secretAccessor on secret $DB_SECRET only"
run secrets add-iam-policy-binding "$DB_SECRET" --project "$PROD" \
  --member="serviceAccount:$PREGATE_SA" --role=roles/secretmanager.secretAccessor --quiet

echo "== job $PREGATE_JOB (create or update; image $GATE_IMAGE)"
# `jobs deploy` is create-or-update; --set-env-vars/--set-secrets REPLACE, so a hand edit cannot survive.
# The env is METADATA and the SQL (base64), never a credential: the DSN comes from the secret mount.
run run jobs deploy "$PREGATE_JOB" --region "$REGION" --project "$PROD" \
  --image "$GATE_IMAGE" \
  --service-account "$PREGATE_SA" \
  --network default --subnet default --vpc-egress all-traffic \
  --set-secrets "DATABASE_URL=$DB_SECRET:latest" \
  --set-env-vars "PIVOTA_ENV=production,PREGATE_SQL_SHA256=$PREGATE_SQL_SHA256,PREGATE_SQL_B64=$PREGATE_SQL_B64" \
  --max-retries 0 --task-timeout 120s \
  --command python --args="^|^-c|$PREGATE_PY" \
  --labels "managed-by=infra-gcp,lane=deploy-gates" --quiet

echo "== job $PROBE_JOB (create or update; no secrets)"
run run jobs deploy "$PROBE_JOB" --region "$REGION" --project "$PROD" \
  --image "$GATE_IMAGE" \
  --service-account "$PROBE_SA" \
  --network default --subnet default --vpc-egress all-traffic \
  --clear-secrets --set-env-vars "PIVOTA_ENV=production" \
  --max-retries 0 --task-timeout 120s \
  --command python --args="^|^-c|$PROBE_PY" \
  --labels "managed-by=infra-gcp,lane=deploy-gates" --quiet

VIEW_FILTER="resource.type=\"cloud_run_job\" AND resource.labels.job_name=\"$PREGATE_JOB\""
if exists logging views describe "$LOG_VIEW" --bucket=_Default --location=global --project "$PROD"; then
  echo "== log view $LOG_VIEW exists - reconciling its filter"
  run logging views update "$LOG_VIEW" --bucket=_Default --location=global --project "$PROD" --log-filter="$VIEW_FILTER"
else
  echo "== creating log view $LOG_VIEW"
  run logging views create "$LOG_VIEW" --bucket=_Default --location=global --project "$PROD" \
    --log-filter="$VIEW_FILTER" --description="Deploy gate job output (the pregate verdict); nothing else"
fi

# ── lanes ───────────────────────────────────────────────────────────────────────────────────────────────
grant_deploy_lane "$GW_SA_NAME@$SHARED.iam.gserviceaccount.com" "$GW_LANE" "$GW_SERVICE" "$GW_RUNTIME_SA" "$GW_IMAGE_REPOS"
if [ "$SKIP_GUEST_BROWSER" = 0 ]; then
  grant_deploy_lane "$GB_SA_NAME@$SHARED.iam.gserviceaccount.com" "$GB_LANE" "$GB_SERVICE" "$GB_RUNTIME_SA" "$GB_IMAGE_REPOS"
  # The browser service is private (IAM-gated); the probe needs an ID token it may present.
  echo "== $PROBE_SA: roles/run.invoker on $GB_SERVICE only"
  run run services add-iam-policy-binding "$GB_SERVICE" --region "$REGION" --project "$PROD" \
    --member="serviceAccount:$PROBE_SA" --role=roles/run.invoker --quiet
fi

cat <<EOF

done ($([ "$APPLY" = 1 ] && echo applied || echo 'dry run: nothing changed')).

PIVOTA-Agent workflow identifiers (not secrets):
  deploy-gateway-prod.yml   workload_identity_provider: $POOL_PATH/providers/$GW_PROVIDER
                            service_account:            $GW_SA_NAME@$SHARED.iam.gserviceaccount.com
  deploy-guest-browser.yml  workload_identity_provider: $POOL_PATH/providers/$GB_PROVIDER
                            service_account:            $GB_SA_NAME@$SHARED.iam.gserviceaccount.com
Gate jobs in $PROD: $PREGATE_JOB (read-only pregate), $PROBE_JOB (candidate probe); log view $LOG_VIEW.

Still dark. Turn a workflow on with its repository variable (runbook):
  GATEWAY_DEPLOY_ENABLED=true / GUEST_BROWSER_DEPLOY_ENABLED=true
EOF

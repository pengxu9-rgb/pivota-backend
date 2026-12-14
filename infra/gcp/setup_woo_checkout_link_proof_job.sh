#!/usr/bin/env bash
# Provision the WooCommerce checkout-link proof lane: ONE Cloud Run Job on the crawl subnet and its daily
# Cloud Scheduler trigger. Nothing else: no worker, no other job, no other trigger, no table.
#
#   infra/gcp/setup_woo_checkout_link_proof_job.sh staging|prod <backend-tag> <store,store,...>            # dark
#   infra/gcp/setup_woo_checkout_link_proof_job.sh staging|prod <backend-tag> <store,store,...> --enable   # armed
#
# FOR THE OPERATOR. Not run by CI, not run by deploy_backend.sh. Runbook: docs/runbooks/woo_checkout_link_proof.md.
#
# THE TABLE FIRST. public.woo_checkout_link_proofs (migration 315) is built by its kit, never by this job: the
# job reads that the table exists and, when it does not, exits 2 having asked no store.
#
# WHY A JOB ON pivota-crawl, NEVER A services/audit_scheduler.py ENTRY: every scheduler job runs on `worker`,
# whose egress is the payment partners' allowlisted NAT (setup_tierb_cart_link_eligibility_job.sh says why).
# The job also paces itself: request starts >= 1.5 s apart across every store, <= 3 stores in flight, <= 20
# products asked per store, a 20-minute budget, and every request through services/crawl_politeness (robots.txt,
# the host's interval and Crawl-delay, its backoff).
#
# THE STORE LIST IS AN ARGUMENT, not a file in this repository (store names stay out of a public repo). It is
# WOO_CHECKOUT_LINK_PROOF_MERCHANTS on the job, and is NOT the purchase flag's list
# (A2A_WOO_CHECKOUT_LINK_MERCHANTS): proving a store and selling on it are separate decisions.
#
# DARK BY DEFAULT, ARMED ONLY BY --enable. One flag moves both switches together:
#   without --enable: WOO_CHECKOUT_LINK_PROOF_ENABLED=false on the job, trigger PAUSED
#   with    --enable: WOO_CHECKOUT_LINK_PROOF_ENABLED=true  on the job, trigger RESUMED
# Re-running WITHOUT --enable disarms an armed lane. The gate is also read INSIDE the job, so an execution
# started by hand against a dark job exits 0 having asked nobody (`--plan`, which asks no store, still runs).
#
# THE SIDE EFFECT OF ARMING. For each product whose store price equals ours and whose store offers a card, the
# store's checkout link is opened once: ONE GUEST CART on the store, carrying our click id and no buyer data.
# Nothing is ordered or paid. A result after that step is never retried; a throttle ends the store for the run.
#
# WEB BOT AUTH (services/crawl_identity.py, docs/runbooks/crawl_identity.md), the same rule as the REAP cart-proof setup:
# `WEB_BOT_AUTH=on` in the caller's environment signs every store request of the job --
# CRAWL_WEB_BOT_AUTH_ENABLED=true plus the WEB_BOT_AUTH_PRIVATE_KEY secret mounted (refused when the secret does
# not exist, or when the job's service account cannot read it: a mounted secret it cannot read stops the job from
# STARTING). `WEB_BOT_AUTH=off` removes both. UNSET KEEPS what the job has now: --set-env-vars and --set-secrets
# replace everything, so signing set by an earlier run would be wiped by the next plain re-run. A job whose
# current setting cannot be read refuses, changing nothing.
#
# --max-retries 0: a failed execution is not re-run automatically (a re-run makes the carts again).
#
# SCHEDULE: 04:23 UTC daily (the loader's proof window is 48 h: one missed day of margin). Budget 1200 s, task
# timeout 1800 s -> 04:23-04:53. The crawl address's daily neighbours: external-seed-destination-sweep (to
# 04:20 at the latest), tierb-cart-link-eligibility (03:30-04:00), external-referral-refresh (05:15-06:15).
# Off the multiples of 5 and off :07 (the every-5-minute probes and the hourly purchasability sweep).
set -euo pipefail

ENV="${1:-}"; BACKEND_TAG="${2:-}"; STORES="${3:-}"; FLAG="${4:-}"
case "$ENV" in
  prod) PROJECT=pivota-prod; PIVOTA_ENV=production ;;
  staging) PROJECT=pivota-staging; PIVOTA_ENV=staging ;;
  *) echo "usage: $0 staging|prod <backend-tag> <store,store,...> [--enable]" >&2; exit 2 ;;
esac
[ -n "$BACKEND_TAG" ] || { echo "backend-tag is required" >&2; exit 2; }
# Hostnames only, comma-separated, lower case; the job re-checks each one and refuses the run on a bad entry.
[[ "$STORES" =~ ^[a-z0-9.-]+(,[a-z0-9.-]+)*$ ]] || { echo "stores: comma-separated lower-case hostnames" >&2; exit 2; }
case "$FLAG" in
  "") ENABLED=false ;;
  --enable) ENABLED=true ;;
  *) echo "unknown argument '$FLAG' (the only option is --enable)" >&2; exit 2 ;;
esac
[ "$#" -le 4 ] || { echo "too many arguments" >&2; exit 2; }
case "${WEB_BOT_AUTH:-}" in
  ""|on|off) ;;
  *) echo "WEB_BOT_AUTH must be on, off or unset (got '$WEB_BOT_AUTH')" >&2; exit 2 ;;
esac

GCLOUD="${GCLOUD:-gcloud}"; REGION=us-west1; SHARED=pivota-shared
JOB=woo-checkout-link-proof
TRIGGER=woo-checkout-link-proof-cron
SCHEDULE="23 4 * * *"
SUBNET=pivota-crawl
SA="sa-worker@$PROJECT.iam.gserviceaccount.com"
BACKEND_IMAGE="$REGION-docker.pkg.dev/$SHARED/pivota/backend:$BACKEND_TAG"
have(){ "$@" >/dev/null 2>&1; }
export CLOUDSDK_CORE_PROJECT="$PROJECT"

have "$GCLOUD" iam service-accounts describe "$SA" || { echo "missing $SA" >&2; exit 1; }
have "$GCLOUD" artifacts docker images describe "$BACKEND_IMAGE" \
  || { echo "missing image $BACKEND_IMAGE; build it first" >&2; exit 1; }
have "$GCLOUD" compute networks subnets describe "$SUBNET" --region "$REGION" \
  || { echo "missing subnet $SUBNET; run setup_crawl_egress.sh first" >&2; exit 1; }

job_signed(){ # job -> true | false | absent | unknown   (CRAWL_WEB_BOT_AUTH_ENABLED as the job carries it)
  # ABSENT ONLY ON gcloud's OWN NOT-FOUND ("Cannot find job [<name>]."): any other failed describe (auth, network,
  # quota) is UNKNOWN and refuses, or a flaky describe followed by an update would wipe the job's signing.
  local json err
  err=$(mktemp)
  if ! json=$("$GCLOUD" run jobs describe "$1" --region "$REGION" --format=json 2>"$err"); then
    if grep -qF "Cannot find job [$1]" "$err"; then echo absent; else echo unknown; fi
    rm -f "$err"; return 0
  fi
  rm -f "$err"
  printf '%s' "$json" | python3 -c '
import json, sys
try:
    env = json.load(sys.stdin)["spec"]["template"]["spec"]["template"]["spec"]["containers"][0].get("env") or []
    values = [e.get("value") for e in env if e.get("name") == "CRAWL_WEB_BOT_AUTH_ENABLED"]
    print("true" if values and str(values[0]).strip().lower() in ("1", "true", "yes", "on") else "false")
except Exception:
    print("unknown")
'
}
case "${WEB_BOT_AUTH:-}" in
  on) SIGNED=true ;;
  off) SIGNED=false ;;
  *) case "$(job_signed "$JOB")" in
       true) SIGNED=true ;;
       false|absent) SIGNED=false ;;
       *) echo "REFUSING: could not read the job's CRAWL_WEB_BOT_AUTH_ENABLED. Nothing was changed. Set WEB_BOT_AUTH=on or off." >&2
          exit 1 ;;
     esac ;;
esac
if [ "$SIGNED" = true ]; then
  have "$GCLOUD" secrets describe WEB_BOT_AUTH_PRIVATE_KEY \
    || { echo "REFUSING: Web Bot Auth requested but secret WEB_BOT_AUTH_PRIVATE_KEY does not exist. Nothing was changed." >&2; exit 1; }
  "$GCLOUD" secrets get-iam-policy WEB_BOT_AUTH_PRIVATE_KEY --format=json 2>/dev/null | SA="$SA" python3 -c '
import json, os, sys
try:
    doc = json.load(sys.stdin)
except Exception:
    sys.exit(1)
member = "serviceAccount:" + os.environ["SA"]
ok = any(b.get("role") == "roles/secretmanager.secretAccessor" and member in (b.get("members") or [])
         for b in doc.get("bindings") or [])
sys.exit(0 if ok else 1)
' || { echo "REFUSING: $SA has no roles/secretmanager.secretAccessor on WEB_BOT_AUTH_PRIVATE_KEY (docs/runbooks/crawl_identity.md step 3). Nothing was changed." >&2; exit 1; }
fi
echo "== web bot auth: signed=$SIGNED (WEB_BOT_AUTH=${WEB_BOT_AUTH:-unset, kept})"

# `;` separates the env vars (gcloud's `^;^` form), because the store list itself is comma-separated.
ENV_VARS="PIVOTA_ENV=$PIVOTA_ENV;PIVOTA_SERVICE_NAME=$JOB;PIVOTA_COMMIT_SHA=$BACKEND_TAG"
ENV_VARS="$ENV_VARS;DB_POOL_MIN_SIZE=1;DB_POOL_MAX_SIZE=2"
ENV_VARS="$ENV_VARS;DB_STATEMENT_TIMEOUT_SECONDS=30;DB_COMMAND_TIMEOUT_SECONDS=600"
ENV_VARS="$ENV_VARS;WOO_CHECKOUT_LINK_PROOF_ENABLED=$ENABLED;WOO_CHECKOUT_LINK_PROOF_MERCHANTS=$STORES"
SECRETS="DATABASE_URL=DATABASE_URL:latest"
if [ "$SIGNED" = true ]; then
  ENV_VARS="$ENV_VARS;CRAWL_WEB_BOT_AUTH_ENABLED=true"
  SECRETS="$SECRETS,WEB_BOT_AUTH_PRIVATE_KEY=WEB_BOT_AUTH_PRIVATE_KEY:latest"
fi

echo "== job: $JOB (subnet $SUBNET, gate $ENABLED)"
verb=create; have "$GCLOUD" run jobs describe "$JOB" --region "$REGION" && verb=update
"$GCLOUD" run jobs "$verb" "$JOB" --region "$REGION" --image "$BACKEND_IMAGE" --service-account "$SA" \
  --network default --subnet "$SUBNET" --vpc-egress all-traffic \
  --max-retries 0 --task-timeout 1800s --cpu 1 --memory 1Gi \
  --labels "env=$ENV,managed-by=infra-gcp,lane=woo-checkout-link-proof" \
  --set-secrets "$SECRETS" \
  --set-env-vars "^;^$ENV_VARS" \
  --command python --args="-m,jobs.woo_checkout_link_proof,--budget-seconds,1200" --quiet

echo "== trigger: $TRIGGER ($SCHEDULE UTC)"
URI="https://$REGION-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/$PROJECT/jobs/$JOB:run"
verb=create; have "$GCLOUD" scheduler jobs describe "$TRIGGER" --location "$REGION" && verb=update
"$GCLOUD" scheduler jobs "$verb" http "$TRIGGER" --location "$REGION" \
  --schedule="$SCHEDULE" --time-zone=Etc/UTC --uri="$URI" --http-method=POST \
  --oauth-service-account-email="$SA" --attempt-deadline=300s --quiet

if [ "$ENABLED" = true ]; then
  "$GCLOUD" scheduler jobs resume "$TRIGGER" --location "$REGION" --quiet \
    || { echo "FAILED to resume $TRIGGER" >&2; exit 1; }
  echo "ARMED: $JOB runs daily at 04:23 UTC with the gate on."
else
  "$GCLOUD" scheduler jobs pause "$TRIGGER" --location "$REGION" --quiet \
    || { echo "FAILED to pause $TRIGGER - it may be LIVE" >&2; exit 1; }
  echo "DARK: $TRIGGER is paused and the job's gate is false. Arm with --enable."
fi

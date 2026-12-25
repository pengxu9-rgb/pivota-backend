#!/usr/bin/env bash
# Provision the run that reads a store's contact after somebody bought there: ONE Cloud Run Job on the crawl subnet and
# its Cloud Scheduler trigger, every ten minutes. Nothing else.
#
#   infra/gcp/setup_store_support_contact_job.sh staging|prod <backend-sha>            # trigger paused
#   infra/gcp/setup_store_support_contact_job.sh staging|prod <backend-sha> --enable   # trigger running
#
# FOR THE OPERATOR. Not run by CI, and a backend deploy never re-images this job: it runs <backend-sha> until this script
# (or reimage_jobs.sh --apply naming it) points it at a newer one. Runbook: docs/runbooks/store_support_contacts.md.
#
# WHY EVERY TEN MINUTES. A purchase ends on the worker, which has no way out to stores: their pages are read from the crawl
# network only. So the job asks the database which stores had an order lately and have no contact yet. With none, it ends
# there and contacts nobody. With some, it reads those stores, a few pages each.
#
# ONE SWITCH, THE TRIGGER. A new trigger starts ENABLED, so it is paused at once, and only --enable resumes it. Re-running
# without --enable stops the runs. The script reads the trigger back, and fails when it is not as asked.
#
# RUNS DO NOT OVERLAP: no request starts after 420 s, the task ends at 540 s, and the next run starts at 600 s. At most 40
# stores a run; the next run takes the rest. A failed run is not repeated (--max-retries 0): the next one is the retry.
#
# Minutes :04, :14, ... keep the starts off retailer-ingest-drain's (:00, :10, ...). Every request takes a slot of the
# crawl address's shared budget (CRAWL_SHOPIFY_EDGE_*), and is signed.
set -euo pipefail

ENV="${1:-}"; BACKEND_TAG="${2:-}"; FLAG_ARG="${3:-}"
case "$ENV" in
  prod) PROJECT=pivota-prod; PIVOTA_ENV=production ;;
  staging) PROJECT=pivota-staging; PIVOTA_ENV=staging ;;
  *) echo "usage: $0 staging|prod <backend-sha> [--enable]" >&2; exit 2 ;;
esac
[[ "$BACKEND_TAG" =~ ^[0-9a-f]{40}$ ]] \
  || { echo "backend-sha must be a full 40-hex commit sha (got '$BACKEND_TAG')" >&2; exit 2; }
case "$FLAG_ARG" in
  "") WANT=PAUSED ;;
  --enable) WANT=ENABLED ;;
  *) echo "unknown argument '$FLAG_ARG' (the only option is --enable)" >&2; exit 2 ;;
esac
[ "$#" -le 3 ] || { echo "too many arguments" >&2; exit 2; }

GCLOUD="${GCLOUD:-gcloud}"; REGION=us-west1
JOB=store-support-contact-after-orders
TRIGGER=$JOB-cron
SCHEDULE="4-59/10 * * * *"
SUBNET=pivota-crawl
SA="sa-worker@$PROJECT.iam.gserviceaccount.com"
IMAGE="$REGION-docker.pkg.dev/pivota-shared/pivota/backend:$BACKEND_TAG"
URI="https://$REGION-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/$PROJECT/jobs/$JOB:run"
have(){ "$@" >/dev/null 2>&1; }
pause(){
  "$GCLOUD" scheduler jobs pause "$TRIGGER" --location "$REGION" --quiet \
    || { echo "FAILED to pause $TRIGGER - it may be LIVE" >&2; exit 1; }
}
export CLOUDSDK_CORE_PROJECT="$PROJECT"

have "$GCLOUD" iam service-accounts describe "$SA" || { echo "missing $SA" >&2; exit 1; }
have "$GCLOUD" artifacts docker images describe "$IMAGE" || { echo "missing image $IMAGE; build it first" >&2; exit 1; }
have "$GCLOUD" compute networks subnets describe "$SUBNET" --region "$REGION" \
  || { echo "missing subnet $SUBNET; run setup_crawl_egress.sh first" >&2; exit 1; }
have "$GCLOUD" secrets describe WEB_BOT_AUTH_PRIVATE_KEY \
  || { echo "missing secret WEB_BOT_AUTH_PRIVATE_KEY; see docs/runbooks/crawl_identity.md" >&2; exit 1; }

# The firing stops before the job changes.
if [ "$WANT" = PAUSED ] && have "$GCLOUD" scheduler jobs describe "$TRIGGER" --location "$REGION"; then pause; fi

ENV_VARS="PIVOTA_ENV=$PIVOTA_ENV|PIVOTA_SERVICE_NAME=$JOB|PIVOTA_COMMIT_SHA=$BACKEND_TAG"
ENV_VARS="$ENV_VARS|DB_AUTO_MIGRATE=false|DB_POOL_MIN_SIZE=1|DB_POOL_MAX_SIZE=2"
ENV_VARS="$ENV_VARS|DB_STATEMENT_TIMEOUT_SECONDS=30|DB_COMMAND_TIMEOUT_SECONDS=600"
ENV_VARS="$ENV_VARS|STORE_SUPPORT_CONTACT_SAVE_ENABLED=on|CRAWL_SHOPIFY_EDGE_PACER_ENABLED=true|CRAWL_SHOPIFY_EDGE_LEASE=2"
ENV_VARS="$ENV_VARS|CRAWL_WEB_BOT_AUTH_ENABLED=true"

echo "== job: $JOB (subnet $SUBNET, image $BACKEND_TAG)"
verb=create; have "$GCLOUD" run jobs describe "$JOB" --region "$REGION" && verb=update
# --args= in the EQUALS form: the value starts with a dash (#2367).
"$GCLOUD" run jobs "$verb" "$JOB" --region "$REGION" --image "$IMAGE" --service-account "$SA" \
  --network default --subnet "$SUBNET" --vpc-egress all-traffic \
  --max-retries 0 --task-timeout 540s --cpu 1 --memory 1Gi \
  --labels "env=$ENV,managed-by=infra-gcp,lane=store-support-contact" \
  --set-secrets "DATABASE_URL=DATABASE_URL:latest,WEB_BOT_AUTH_PRIVATE_KEY=WEB_BOT_AUTH_PRIVATE_KEY:latest" \
  --set-env-vars "^|^$ENV_VARS" \
  --command python \
  --args="-m,jobs.store_support_contact_refresh,--after-orders,--limit,40,--budget-seconds,420" --quiet

echo "== trigger: $TRIGGER ($SCHEDULE UTC)"
verb=create; have "$GCLOUD" scheduler jobs describe "$TRIGGER" --location "$REGION" && verb=update
"$GCLOUD" scheduler jobs "$verb" http "$TRIGGER" --location "$REGION" \
  --schedule="$SCHEDULE" --time-zone=Etc/UTC --uri="$URI" --http-method=POST \
  --oauth-service-account-email="$SA" --attempt-deadline=300s --quiet
if [ "$verb" = create ] || [ "$WANT" = PAUSED ]; then pause; fi
if [ "$WANT" = ENABLED ]; then
  "$GCLOUD" scheduler jobs resume "$TRIGGER" --location "$REGION" --quiet \
    || { echo "FAILED to resume $TRIGGER" >&2; exit 1; }
fi

NOW=$("$GCLOUD" scheduler jobs describe "$TRIGGER" --location "$REGION" --format='value(state)') || NOW=unknown
[ "$NOW" = "$WANT" ] || { echo "FAILED: $TRIGGER is $NOW, not $WANT" >&2; exit 1; }
echo "$NOW: $JOB, image $BACKEND_TAG."

#!/usr/bin/env bash
# Import a plain-SQL gzip dump from GCS into a Cloud SQL database of the env.
#   infra/gcp/restore_to_cloudsql.sh staging gs://pivota-prod-migration/prod-<stamp>.sql.gz --new-db
#   DB=<database> infra/gcp/restore_to_cloudsql.sh staging gs://.../prod-<stamp>.sql.gz [--wipe]
#   (dumps live in the PROD bucket even when restoring INTO staging - the staging Cloud SQL service
#    account is granted objectViewer on it. Prod data must not sit in a staging-project bucket.)
#
# THE OWNER'S GO COMES FIRST. No production data goes into staging, or any other test system, without
# the owner's explicit go for that import. Only then set, for that one command,
#   I_HAVE_THE_OWNERS_GO_TO_PUT_PRODUCTION_DATA_IN_STAGING=yes
# A staging import is refused without it unless the dump is in a pivota-staging-* bucket and nothing
# in its path says prod: a dump is taken to be production data until its place says otherwise.
#
# ON PROD the database DATABASE_URL names is refused in every mode: a plain import would run the dump's
# statements against live data. So a first seed of an empty prod instance goes through --new-db.
# --wipe drops and recreates the database named by DB first; on prod it also asks for that database's
# name at a terminal.
#
# NO DATABASE NAME IS ASSUMED. The live database is whatever DATABASE_URL names, and that is NOT
# always the name bootstrap_env.sh created: --new-db plus a switch changes it, and the old database
# stays on the instance under the old name. This script used to assume one name: the check
# after --new-db then counted the LIVE database, and the printed switch command stored the DSN
# unchanged. Without --new-db, DB=<name> is required. _dsn_database.py replaces the database part of
# the DSN and refuses when it cannot, and both jobs refuse unless current_database() is the one asked for.
#
# THE DSN is never on a command line, in a job's env text, or in this script's output: the jobs mount
# the secret by reference, and the two local reads go through pipes. The one place it is held outside
# a pipe is the operator's shell, in the unexported variables of the printed switch and rollback
# commands, which are unset at the end.
#
# CUTOVER PATH: --new-db, not --wipe.
# The rehearsal on 2026-08-20 showed wipe-in-place is the wrong shape for a cutover. DROP DATABASE
# fails while ANY session holds the database, and scaling Cloud Run to zero does not kill running
# instances promptly - three separate attempts failed with "database is being accessed by other
# users" even after draining and terminating backends. Fighting that at 2am, against a clock, with
# the old data already dropped, is the worst possible position.
#
# --new-db imports into a FRESH database (pivota_<stamp>) while the services keep running on the
# current one. Nothing is dropped, nothing must be drained, and the switch is a DATABASE_URL secret
# update plus a redeploy. The previous database stays intact as an instant rollback: point the
# secret back and redeploy. That is the sequence CUTOVER.md now documents.
set -euo pipefail
ENV="${1:-}"; URI="${2:-}"; WIPE="${3:-}"
# --new-db: import into pivota_<stamp> and leave the live database untouched.
if [ "$WIPE" = "--new-db" ]; then
  # Name from the dump's stamp PLUS the current time: deriving it from the URI alone makes a re-run
  # against the same dump collide with the database the previous run created, and the import then
  # fails on "schema already exists" rather than doing anything useful.
  NEW_DB="pivota_$(date -u +%m%d%H%M)_$(printf '%s' "$URI" | tr -cd '[:alnum:]' | tail -c 6)"
  DB="$NEW_DB"; WIPE=""
  NEW_DB_MODE=1
else
  NEW_DB_MODE=0
fi
usage(){ echo "usage: [DB=database] $0 staging|prod gs://bucket/file.sql.gz [--new-db|--wipe]   (DB is required without --new-db)" >&2; exit 2; }
[ -n "$ENV" ] && [ -n "$URI" ] && [ "$#" -le 3 ] || usage
# A mistyped flag must not fall through to a plain import into an existing database.
case "${3:-}" in ""|--new-db|--wipe) ;; *) echo "unknown option: $3" >&2; usage ;; esac
case "$ENV" in staging) PROJECT=pivota-staging ;; prod) PROJECT=pivota-prod ;; *) exit 2 ;; esac
GCLOUD="${GCLOUD:-gcloud}"; INSTANCE=pivota-pg; USER=pivota
REGION="${REGION:-us-west1}"   # needed by the Cloud Run drain below
# No default: there is no name that is the right database in every project (see the header).
DB="${DB:-}"
[ -n "$DB" ] || { echo "REFUSED: name the database to import into: DB=<database> $0 ... (or use --new-db)" >&2; exit 2; }
# It goes into gcloud's comma-separated KEY=VALUE lists and into a DSN, so only plain characters.
case "$DB" in *[!A-Za-z0-9_-]*|[!A-Za-z_]*) echo "REFUSED: not a usable database name: $DB" >&2; exit 2 ;; esac
case "$DB" in postgres|template0|template1|cloudsqladmin) echo "REFUSED: $DB is a system database" >&2; exit 2 ;; esac
case "$URI" in gs://?*/?*) ;; *) echo "REFUSED: not a gs://bucket/object address: $URI" >&2; exit 2 ;; esac
BUCKET="${URI#gs://}"; BUCKET="${BUCKET%%/*}"
if [ "$ENV" = staging ] && [ "${I_HAVE_THE_OWNERS_GO_TO_PUT_PRODUCTION_DATA_IN_STAGING:-}" != yes ]; then
  case "$URI" in gs://pivota-staging-*) STAGING_DUMP=1 ;; *) STAGING_DUMP=0 ;; esac
  case "$(printf '%s' "$URI" | tr '[:upper:]' '[:lower:]')" in *prod*) STAGING_DUMP=0 ;; esac
  if [ "$STAGING_DUMP" = 0 ]; then
    echo "REFUSED: $URI counts as PRODUCTION data, and this would put it in staging." >&2
    echo "  That needs the owner's go first. With it, set for this one command:" >&2
    echo "  I_HAVE_THE_OWNERS_GO_TO_PUT_PRODUCTION_DATA_IN_STAGING=yes" >&2
    exit 2
  fi
fi

DSN_TOOL="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_dsn_database.py"
DSN_PROGRAM=$(cat "$DSN_TOOL")
# gcloud's --args delimiter below is '|', and Cloud Run expands $(NAME) in arguments. Refuse rather
# than run a shredded program.
case "$DSN_PROGRAM" in *"|"*|*'$('*) echo "FATAL: $DSN_TOOL contains '|' or '\$(' and cannot be passed to a job" >&2; exit 1 ;; esac

# Before anything is created, drained or dropped: can DATABASE_URL be pointed at $DB at all? With
# --new-db it must also CHANGE, or "the fresh database" would be the live one; and on prod in any mode,
# or the dump would be imported into (or the wipe would drop) the live one.
ALLOW_SAME=(--allow-same)
[ "$NEW_DB_MODE" = 0 ] || ALLOW_SAME=()
[ "$ENV" != prod ] || ALLOW_SAME=()
"$GCLOUD" secrets versions access latest --secret=DATABASE_URL --project "$PROJECT" \
  | python3 "$DSN_TOOL" check "$DB" ${ALLOW_SAME[@]+"${ALLOW_SAME[@]}"} \
  || { echo "FATAL: DATABASE_URL in $PROJECT cannot be pointed at $DB - nothing was changed" >&2; exit 1; }

# A Cloud Run job running one command of _dsn_database.py. The DSN is MOUNTED from Secret Manager, so
# it is in neither the job's spec nor any argv. The exit code is the verdict, so a create that failed
# counts as a failure too.
run_dsn_job(){ # job name, command, timeout
  local rc=0
  "$GCLOUD" run jobs create "$1" --region "$REGION" --project "$PROJECT" \
    --image "$REGION-docker.pkg.dev/pivota-shared/pivota/backend:latest" \
    --service-account "sa-worker@$PROJECT.iam.gserviceaccount.com" \
    --network default --subnet default --vpc-egress all-traffic \
    --set-secrets "SOURCE_DSN=DATABASE_URL:latest" --set-env-vars "TARGET_DB=$DB" \
    --max-retries 0 --task-timeout "$3" \
    --command python --args="^|^-c|$DSN_PROGRAM|$2" --quiet >/dev/null 2>&1 \
    || { echo "!! could not create the job $1" >&2; return 1; }
  "$GCLOUD" run jobs execute "$1" --region "$REGION" --project "$PROJECT" --wait --quiet >/dev/null 2>&1 || rc=$?
  return "$rc"
}
# The last log line of a job that matches a pattern, or nothing. `|| true`: under pipefail a grep
# with no match (logs not queryable yet) would otherwise end the script without a message.
job_log_line(){ # job name, pattern
  "$GCLOUD" logging read "resource.labels.job_name=\"$1\"" --project "$PROJECT" --limit 20 \
    --format='value(textPayload)' 2>/dev/null | grep -oE "$2" | head -1 || true
}
delete_job(){ "$GCLOUD" run jobs delete "$1" --region "$REGION" --project "$PROJECT" --quiet >/dev/null 2>&1 || true; }

# the instance's own service account must be able to read the object
SA=$("$GCLOUD" sql instances describe "$INSTANCE" --project "$PROJECT" --format='value(serviceAccountEmailAddress)')
"$GCLOUD" storage buckets add-iam-policy-binding "gs://$BUCKET" --member="serviceAccount:$SA" --role=roles/storage.objectViewer --project "$PROJECT" >/dev/null

# A DROP DATABASE fails while anything holds a connection - "database is being accessed by other
# users". Every Cloud Run service here runs min-instances >= 1 and holds a pool, so the wipe fails
# unless they are drained first. This is not optional at cutover: the final re-sync MUST wipe,
# because importing over a populated database fails on the first CREATE SCHEMA.
# Draining is free during the cutover window - DNS still points at Railway, so nothing is serving.
drain_services(){
  local dir="$1" svc mins
  for svc in $("$GCLOUD" run services list --project "$PROJECT" --region "$REGION" --format='value(metadata.name)'); do
    if [ "$dir" = down ]; then
      # `spec.template` IS THE RIGHT READ HERE. This captures a value to PUT BACK later with
      # `run services update --min-instances`, which sets the template — so the template is
      # what must be recorded. The serving revision's annotation would restore whatever a
      # half-finished deploy happened to leave running. (See infra/gcp/_serving_revision.sh for
      # the opposite question and when to use it.)
      mins=$("$GCLOUD" run services describe "$svc" --project "$PROJECT" --region "$REGION" \
        --format="value(spec.template.metadata.annotations['autoscaling.knative.dev/minScale'])")
      echo "${svc}=${mins:-0}" >> "$SCALE_STATE"
      "$GCLOUD" run services update "$svc" --project "$PROJECT" --region "$REGION" --min-instances 0 --quiet >/dev/null 2>&1 \
        && echo "   drained $svc (was min=${mins:-0})"
    fi
  done
}
restore_scale(){
  [ -f "$SCALE_STATE" ] || return 0
  local line svc mins
  while IFS= read -r line; do
    svc="${line%%=*}"; mins="${line##*=}"
    [ "$mins" = 0 ] && continue
    "$GCLOUD" run services update "$svc" --project "$PROJECT" --region "$REGION" --min-instances "$mins" --quiet >/dev/null 2>&1 \
      && echo "   restored $svc min=$mins"
  done < "$SCALE_STATE"
  rm -f "$SCALE_STATE"
}
SCALE_STATE=$(mktemp)
trap 'restore_scale' EXIT INT TERM

if [ "$WIPE" = "--wipe" ]; then
  if [ "$ENV" != staging ]; then
    # Do not push the operator off-script mid-cutover: a half-failed prod import needs a wipe, and
    # improvising `gcloud sql databases delete` at 2am is worse than a guarded path. The database
    # DATABASE_URL names was already refused above; for any other, require its name typed at a
    # terminal, which no automation will satisfy by accident.
    echo "About to DROP AND RECREATE database '$DB' on $INSTANCE in $PROJECT ($ENV)." >&2
    [ -t 0 ] || { echo "refusing: --wipe on $ENV requires an interactive terminal" >&2; exit 1; }
    printf 'Type the database name to confirm: ' >&2; read -r CONFIRM
    [ "$CONFIRM" = "$DB" ] || { echo "confirmation did not match - aborting" >&2; exit 1; }
  fi
  echo "draining Cloud Run services so the DROP can proceed"
  drain_services down
  echo "waiting 30s for pooled connections to close"; sleep 30
  # Scaling to zero is not enough: Cloud Run does not kill a running instance immediately, and a
  # DROP DATABASE fails while ANY session remains. Terminate them server-side from a session on the
  # `postgres` database (you cannot drop the database you are connected to), then drop.
  echo "terminating any remaining sessions on $DB"
  TJOB="killconns-$$"
  TRC=0
  run_dsn_job "$TJOB" terminate 120s || TRC=$?
  delete_job "$TJOB"
  # Fail closed: nothing has been dropped yet, and this job is what proves the admin session is not
  # on the live database.
  [ "$TRC" = 0 ] || { echo "FATAL: the $TJOB job failed (its log has the reason) - $DB was NOT dropped" >&2; exit 1; }
  echo "wiping database $DB on $INSTANCE ($PROJECT)"
  "$GCLOUD" sql databases delete "$DB" --instance "$INSTANCE" --project "$PROJECT" --quiet
  "$GCLOUD" sql databases create "$DB" --instance "$INSTANCE" --project "$PROJECT"
fi

if [ "$NEW_DB_MODE" = 1 ]; then
  "$GCLOUD" sql databases list --instance="$INSTANCE" --project "$PROJECT" --format='value(name)' | grep -qx "$DB" \
    || "$GCLOUD" sql databases create "$DB" --instance="$INSTANCE" --project "$PROJECT" --quiet
  echo "importing into FRESH database $DB - the live database is untouched"
fi
echo "importing $URI -> $PROJECT/$INSTANCE/$DB as $USER (this can take a while; runs server-side)"
"$GCLOUD" sql import sql "$INSTANCE" "$URI" --database="$DB" --user="$USER" --project "$PROJECT" --quiet
echo "import finished"

# Reconcile against the manifest the dump job wrote. `gcloud sql import` reports success per
# statement batch; a dump that was truncated before upload would still "succeed" here.
# Actually reconcile. Printing a SQL string for a human to run is not verification, and at cutover
# the final import is the one that has no second chance.
MANIFEST="${URI%.sql.gz}.tables"
"$GCLOUD" storage cat "$MANIFEST" >/dev/null 2>&1 \
  || { echo "FATAL: no .tables manifest beside the dump - cannot verify the import" >&2; exit 1; }
EXPECTED=$("$GCLOUD" storage cat "$MANIFEST" | tr -d '[:space:]')
JOB="verify-import-$$"
# python+asyncpg, NOT psql: this image installs libpq5 but no postgresql-client, so a `--command psql`
# job never starts and the count comes back empty (the script then correctly fails closed, but the
# verification never actually runs). The job connects to the database we imported into, which with
# --new-db is not the one DATABASE_URL names, and prints the name of the database it counted.
RESULT=""; VRC=0
run_dsn_job "$JOB" verify 180s || VRC=$?
if [ "$VRC" = 0 ]; then
  for i in 1 2 3 4 5 6; do
    RESULT=$(job_log_line "$JOB" '^VERIFIED database=[A-Za-z0-9_-]+ tables=[0-9]+$')
    [ -n "$RESULT" ] && break
    sleep 5
  done
fi
delete_job "$JOB"
if [ -z "$RESULT" ]; then
  if [ "$VRC" != 0 ]; then
    echo "!! the $JOB job FAILED - the import into $DB is NOT verified. $(job_log_line "$JOB" '^REFUSED: .*')" >&2
  else
    echo "!! could not read the imported table count" >&2
  fi
  echo "   VERIFY BY HAND before cutting over. Connected to $DB (select current_database() must say so)," >&2
  echo "   expect at least $EXPECTED base tables outside pg_catalog, information_schema and pg_toast." >&2
  exit 1
fi
COUNTED_DB="${RESULT#VERIFIED database=}"; COUNTED_DB="${COUNTED_DB%% *}"; ACTUAL="${RESULT##*tables=}"
[ "$COUNTED_DB" = "$DB" ] || { echo "FATAL: the tables counted were in $COUNTED_DB, not in $DB" >&2; exit 1; }
echo "tables in $COUNTED_DB: expected=$EXPECTED imported=$ACTUAL"
[ "$ACTUAL" -ge "$EXPECTED" ] || { echo "FATAL: imported FEWER tables than the dump contained" >&2; exit 1; }
echo "import verified"
if [ "$NEW_DB_MODE" = 1 ]; then
  # Each step runs only if the one before succeeded, so a failed read or a refused rewrite stores
  # nothing. The rollback restores the version recorded first, so it needs no database name.
  SECRET_ARGS="--secret=DATABASE_URL --project $PROJECT"
  ADD="$GCLOUD secrets versions add DATABASE_URL --data-file=- --project $PROJECT"
  TOOL_Q=$(printf '%q' "$DSN_TOOL")
  echo
  echo "  Record the current version first (the rollback needs it):"
  echo "    PREV=\$($GCLOUD secrets versions describe latest $SECRET_ARGS --format='value(name.basename())') && echo \"previous version: \$PREV\""
  echo "  Switch when ready:"
  echo "    OLD_DSN=\$($GCLOUD secrets versions access latest $SECRET_ARGS) && NEW_DSN=\$(printf '%s' \"\$OLD_DSN\" | python3 $TOOL_Q rewrite $DB) && printf '%s' \"\$NEW_DSN\" | $ADD; unset OLD_DSN NEW_DSN"
  echo "    then redeploy the services so they pick up the new secret version"
  echo "    NOTE: this changes DATABASE_URL only. The gateway reads DATABASE_URL_NOVERIFY, a separate secret."
  echo "  Rollback:"
  echo "    OLD_DSN=\$($GCLOUD secrets versions access \"\$PREV\" $SECRET_ARGS) && printf '%s' \"\$OLD_DSN\" | $ADD; unset OLD_DSN"
  echo "    then redeploy the services"
  echo "    NOTE: this restores DATABASE_URL only. If DATABASE_URL_NOVERIFY was switched too, restore it as well."
fi

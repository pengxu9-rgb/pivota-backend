#!/usr/bin/env bash
# RUNBOOK step 10a-prod: run the prod schema dump once, as a PROD one-off (controller + owner go).
#
#   infra/gcp/sandbox/schema_dump_prod.sh <dump image by digest> <database:owner> <ledger floor> <excluded schemas> hold|drop          # dry run
#   APPLY=1 infra/gcp/sandbox/schema_dump_prod.sh <dump image by digest> <database:owner> <ledger floor> <excluded schemas> hold|drop  # the gated run
#
# hold|drop says where the dump goes, and nothing else does. `hold` writes it to prod's hold bucket (RUNBOOK 10a-hold),
# where it waits for its human read and reaches the sandbox only through schema_hold_promote.sh; the FIRST dump is
# always `hold`. `drop` writes it straight to the sandbox's drop, for a run the controller and the owner have said needs
# no read. There is no default: a missing or other word stops the run before any call.
#
# <database:owner> is the live database's name and the app's login, and <ledger floor> its migration ledgers' heads, both as
# `python -m jobs.sandbox_source_identity read` printed them on the APP's own connection in the same slot (or the heads
# in the previous drop's manifest, if those are newer), given by the controller when the run is armed. <excluded schemas>
# is the reviewed list of schemas that are not the sandbox's: names separated by one space in ONE argument, or the word
# none. None of the three is in a file. The dump refuses a server that says it is another database, one that lacks what only the live database has, and
# ledgers behind the floor: a dump of a database that is no longer live is complete, consistent and old.
#
# The export SA may read the dump role's secret ONLY for the duration of this script. The grant is
# added first and removed by an EXIT trap, so it goes on every path: success, a failed deploy, a
# failed execution, set -e, or ^C (review T3: a pasted last line was skipped when a step failed).
# The exit status is the run's, unless the removal fails: then the script ALWAYS exits non-zero
# (3 when the run itself succeeded), with a loud line, because a grant left on a prod secret is a
# failed step however the dump went.
set -euo pipefail
# shellcheck source=infra/gcp/sandbox/config.sh
. "$(cd "$(dirname "$0")" && pwd)/config.sh"
PROD=pivota-prod
SECRET=SANDBOX_SCHEMA_DUMP_DATABASE_URL
DUMP_IMG="${1:-}"
[[ "$DUMP_IMG" =~ ^us-west1-docker\.pkg\.dev/pivota-shared/pivota/sandbox-schema-dump@sha256:[0-9a-f]{64}$ ]] \
  || { echo "usage: $0 us-west1-docker.pkg.dev/pivota-shared/pivota/sandbox-schema-dump@sha256:<digest> <database:owner> <ledger floor> <excluded schemas> hold|drop" >&2; exit 2; }
EXPECT_DB="${2:-}"
LEDGER_FLOOR="${3:-}"
[[ "$EXPECT_DB" =~ ^[A-Za-z0-9_-]{1,63}:[A-Za-z0-9_.@-]{1,63}$ ]] \
  || { echo "the second argument is the live database:owner, as the controller gave it when the run was armed" >&2; exit 2; }
FLOOR_TIME='20[0-9][0-9]-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]Z'
FLOOR_ONE="(schema_migrations|startup_sql_migrations)=[1-9][0-9]{0,5}@$FLOOR_TIME"
[[ "$LEDGER_FLOOR" =~ ^$FLOOR_ONE(\;$FLOOR_ONE)?$ ]] \
  || { echo "the third argument is the ledgers' heads: schema_migrations=<rows>@<newest UTC>;startup_sql_migrations=..." >&2; exit 2; }
EXCLUDE="${4:-}"
[[ "$EXCLUDE" =~ ^[a-z_][a-z0-9_]{0,62}(\ [a-z_][a-z0-9_]{0,62})*$ ]] \
  || { echo "the fourth argument is the reviewed schemas to leave out, separated by one space, or the word none" >&2; exit 2; }
case "${5:-}" in
  hold) DEST="gs://$HOLD_BUCKET/schema" ;;
  drop) DEST="gs://$DROP_BUCKET/schema" ;;
  *) echo "the fifth argument is where the dump goes: hold (prod's hold, read before it reaches the sandbox; always the first run) or drop" >&2; exit 2 ;;
esac
[ "$#" -eq 5 ] || { echo "five arguments, no more: $0 <image> <database:owner> <ledger floor> <excluded schemas> hold|drop" >&2; exit 2; }
say "schema dump in $PROD -> $DEST"
if [ "$APPLY" = 1 ]; then   # every call below goes to pivota-prod, not the sandbox project
  echo "APPLY=1: changes WILL be made in project $PROD"
else
  echo "dry run (APPLY=0): nothing will be changed in $PROD; mutating commands are printed only"
fi

remove_grant(){
  run "$GCLOUD" secrets remove-iam-policy-binding "$SECRET" --project "$PROD" \
    --member="serviceAccount:$PROD_EXPORT_SA" --role=roles/secretmanager.secretAccessor --quiet >/dev/null
}
on_exit(){
  local rc=$?
  # IGNORE further signals while cleaning up (a second ^C or TERM must not skip the removal), and
  # the gcloud children inherit the ignore. `trap -` would restore the default, which kills.
  trap - EXIT
  trap '' INT TERM
  if ! remove_grant; then
    printf '\n!!! FAILED: could not remove %s access to %s in %s. The grant is STILL ON a prod secret.\n' \
      "$PROD_EXPORT_SA" "$SECRET" "$PROD" >&2
    printf '!!! Remove it by hand NOW: gcloud secrets remove-iam-policy-binding %s --project %s --member=serviceAccount:%s --role=roles/secretmanager.secretAccessor\n\n' \
      "$SECRET" "$PROD" "$PROD_EXPORT_SA" >&2
    [ "$rc" = 0 ] && rc=3
  fi
  exit "$rc"
}
trap on_exit EXIT
trap 'exit 130' INT TERM

run "$GCLOUD" secrets add-iam-policy-binding "$SECRET" --project "$PROD" \
  --member="serviceAccount:$PROD_EXPORT_SA" --role=roles/secretmanager.secretAccessor --quiet >/dev/null
run "$GCLOUD" run jobs deploy sandbox-schema-dump --project "$PROD" --region "$REGION" --image "$DUMP_IMG" \
  --service-account "$PROD_EXPORT_SA" \
  --network default --subnet default --vpc-egress all-traffic --max-retries 0 --task-timeout 1800s \
  --set-env-vars "PIVOTA_ENV=production,SANDBOX_SCHEMA_GCS_URI=$DEST,SCHEMA_DUMP_EXPECT_DATABASE=$EXPECT_DB,SCHEMA_DUMP_LEDGER_FLOOR=$LEDGER_FLOOR,SCHEMA_DUMP_EXCLUDE_SCHEMAS=$EXCLUDE" \
  --set-secrets "DATABASE_URL=$SECRET:latest" --quiet
run "$GCLOUD" run jobs execute sandbox-schema-dump --project "$PROD" --region "$REGION" --wait
echo "  dump executed into $DEST; the EXIT trap now removes the grant"
if [ "$5" = hold ]; then
  echo "  HELD: nothing reaches the sandbox until infra/gcp/sandbox/schema_hold_promote.sh fetch, the human read, and promote"
fi

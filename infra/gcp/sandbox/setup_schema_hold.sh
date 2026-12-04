#!/usr/bin/env bash
# RUNBOOK step 10a-hold (PROD, own go): the schema dump's HOLD, where a dump waits for its human read.
#
#   infra/gcp/sandbox/setup_schema_hold.sh            # dry run: prints every command and check, calls nothing
#   APPLY=1 infra/gcp/sandbox/setup_schema_hold.sh    # the gated run
#
# Why a hold, and why in prod: a literal inside DDL (a DEFAULT, a CHECK, a function body) is copied as written, and only
# a reader can tell whether one holds something that must not leave prod. The drop is in the sandbox project, so a dump
# written there has left prod before anyone read it. The hold is in pivota-prod: the first dump (schema_dump_prod.sh
# ... hold) is written here, read, and only then copied into the drop by schema_hold_promote.sh.
#
# What this creates or changes, all in pivota-prod, and nothing else:
#   gs://<HOLD_BUCKET> (config.sh)   location us-west1, uniform bucket-level access, public access prevention enforced,
#                                    soft delete OFF, and every object deleted 7 days after it was written
#   principal                                   on the hold   role
#   serviceAccount:<PROD_EXPORT_SA>             the bucket    roles/storage.objectCreator (create only: no read, list,
#                                                             delete or overwrite)
#   projectOwner:pivota-prod                    the bucket    roles/storage.legacyBucketOwner + legacyObjectOwner (a new
#                                                             bucket's own default, KEPT: prod's Owners do the read)
# and it REMOVES the bucket's default projectEditor:pivota-prod and projectViewer:pivota-prod bindings, so an Editor or
# a Viewer of prod does not read the hold. The read-back allows exactly the bindings above and fails on any other.
#
# The operator must be a project Owner of pivota-prod, granted to its own account without a condition: the read happens
# through the projectOwner binding, and an Editor would lose its access in the middle of the run. The export SA must
# already exist (setup_catalog_drop.sh prod-writer). A dry run reads nothing on prod either: it only prints.
set -euo pipefail
# shellcheck source=infra/gcp/sandbox/config.sh
. "$(cd "$(dirname "$0")" && pwd)/config.sh"
PROD=pivota-prod
HOLD="gs://$HOLD_BUCKET"
[ "$#" -eq 0 ] || { echo "usage: [APPLY=1] $0   (no arguments: the bucket is pinned in config.sh)" >&2; exit 2; }
say "schema hold in $PROD: $HOLD"
if [ "$APPLY" = 1 ]; then
  echo "APPLY=1: changes WILL be made in project $PROD"
else
  echo "dry run (APPLY=0): nothing will be read or changed in $PROD; commands and checks are printed only"
fi
plan(){ echo "  [dry-run] check: $*"; }

# stdin: JSON. The python helpers below read stdin only and print one word; isolated (-I) from this checkout.
py(){ python3 -I -c "$1"; }

assert_operator_is_prod_owner(){
  if [ "$APPLY" != 1 ]; then plan "the operator account holds roles/owner on $PROD (directly, no condition)"; return 0; fi
  local acct pol verdict
  acct=$("$GCLOUD" config get-value account 2>/dev/null | tr 'A-Z' 'a-z' || true)
  pol=$("$GCLOUD" projects get-iam-policy "$PROD" --format=json 2>/dev/null || true)
  [ -n "$acct" ] && [ -n "$pol" ] \
    || { echo "refusing: cannot read the operator account or $PROD's IAM policy, so roles/owner cannot be confirmed" >&2; exit 1; }
  verdict=$(printf '%s' "$pol" | ACCT="$acct" py '
import json, os, sys
acct = os.environ["ACCT"]
want = ("serviceAccount:" if acct.endswith(".gserviceaccount.com") else "user:") + acct
ok = any(b.get("role") == "roles/owner" and not b.get("condition")
         and want in [m.lower() for m in b.get("members", [])]
         for b in json.load(sys.stdin).get("bindings", []))
print("ok" if ok else "missing")' 2>/dev/null || true)
  [ "$verdict" = ok ] || { echo "refusing: $acct is not a project Owner of $PROD (directly, no condition); the hold is read through the projectOwner binding" >&2; exit 1; }
  echo "  operator $acct is a project Owner of $PROD"
}

# The bucket must belong to pivota-prod by project NUMBER before anything here changes it: bucket names are global.
assert_hold_is_prods(){
  if [ "$APPLY" != 1 ]; then plan "before any change, $HOLD belongs to $PROD's project number (read from the raw resource)"; return 0; fi
  local bpn ppn
  bpn=$("$GCLOUD" storage buckets describe "$HOLD" --project "$PROD" --raw --format=json 2>/dev/null \
        | py 'import json,re,sys; v=str(json.load(sys.stdin).get("projectNumber") or ""); print(v if re.fullmatch(r"[0-9]+", v) else "")' 2>/dev/null || true)
  ppn=$("$GCLOUD" projects describe "$PROD" --format='value(projectNumber)' 2>/dev/null || true)
  [ -n "$bpn" ] || { echo "refusing: cannot read the project number of $HOLD" >&2; exit 1; }
  [ -n "$ppn" ] && [ "$bpn" = "$ppn" ] || { echo "refusing: $HOLD belongs to project number $bpn, not $PROD (${ppn:-unknown})" >&2; exit 1; }
  echo "  $HOLD belongs to $PROD ($ppn)"
}

# stdin: the bucket's IAM policy. Prints "<role> <member>" for each binding member, one per line, "condition" for a
# conditional binding.
pairs(){ py '
import json, sys
for b in json.load(sys.stdin).get("bindings", []):
    for m in b.get("members", []):
        print(b.get("role", ""), m, "condition" if b.get("condition") else "")'; }

assert_operator_is_prod_owner
if [ "$APPLY" = 1 ]; then
  have "$GCLOUD" iam service-accounts describe "$PROD_EXPORT_SA" --project "$PROD" \
    || { echo "refusing: $PROD_EXPORT_SA does not exist; it is created by setup_catalog_drop.sh prod-writer (RUNBOOK 9b)" >&2; exit 1; }
else
  plan "$PROD_EXPORT_SA exists (setup_catalog_drop.sh prod-writer created it)"
fi
if [ "$APPLY" != 1 ] || ! have "$GCLOUD" storage buckets describe "$HOLD" --project "$PROD"; then
  [ "$APPLY" = 1 ] || plan "$HOLD does not exist yet (if it does, the create below is skipped)"
  run "$GCLOUD" storage buckets create "$HOLD" --project "$PROD" --location="$REGION" \
    --uniform-bucket-level-access --public-access-prevention --default-storage-class=STANDARD --soft-delete-duration=0
fi
assert_hold_is_prods
lc=$(mktemp); trap 'rm -f "$lc"' EXIT
printf '{"rule":[{"action":{"type":"Delete"},"condition":{"age":7}}]}\n' > "$lc"
# On a re-run too: the lifecycle, and soft delete off (a deleted held dump is gone, not kept 7 more days).
run "$GCLOUD" storage buckets update "$HOLD" --project "$PROD" --lifecycle-file="$lc" --clear-soft-delete
retry "$GCLOUD" storage buckets add-iam-policy-binding "$HOLD" --project "$PROD" \
  --member="serviceAccount:$PROD_EXPORT_SA" --role=roles/storage.objectCreator
echo "  writer: $PROD_EXPORT_SA (objectCreator: create only; no read, list, delete or overwrite)"

if [ "$APPLY" != 1 ]; then
  echo "  [dry-run] remove every binding of projectEditor:$PROD and projectViewer:$PROD on $HOLD, read from its policy then;"
  echo "  [dry-run] on a new bucket's default policy those are:"
  for mr in projectEditor:legacyBucketOwner projectEditor:legacyObjectOwner projectViewer:legacyBucketReader projectViewer:legacyObjectReader; do
    run "$GCLOUD" storage buckets remove-iam-policy-binding "$HOLD" --project "$PROD" --member="${mr%%:*}:$PROD" --role="roles/storage.${mr#*:}"
  done
  plan "read back: the policy is exactly objectCreator for $PROD_EXPORT_SA and legacyBucketOwner + legacyObjectOwner for projectOwner:$PROD, no condition"
  plan "read back: location US-WEST1, uniform bucket-level access, public access prevention enforced, soft delete off, one rule: delete at age 7"
  exit 0
fi

policy=$("$GCLOUD" storage buckets get-iam-policy "$HOLD" --project "$PROD" --format=json 2>/dev/null || true)
[ -n "$policy" ] || { echo "could not read the IAM policy of $HOLD - stopping before the removals" >&2; exit 1; }
while read -r role member _; do
  case "$member" in
    "projectEditor:$PROD"|"projectViewer:$PROD")
      run "$GCLOUD" storage buckets remove-iam-policy-binding "$HOLD" --project "$PROD" --member="$member" --role="$role" ;;
  esac
done < <(printf '%s' "$policy" | pairs)

# Read back, exactly. Anything else (another member, a condition, a missing writer or owner binding) fails the run.
policy=$("$GCLOUD" storage buckets get-iam-policy "$HOLD" --project "$PROD" --format=json 2>/dev/null || true)
[ -n "$policy" ] || { echo "could not read back the IAM policy of $HOLD" >&2; exit 1; }
want=$(printf '%s\n' "roles/storage.legacyBucketOwner projectOwner:$PROD" "roles/storage.legacyObjectOwner projectOwner:$PROD" \
         "roles/storage.objectCreator serviceAccount:$PROD_EXPORT_SA" | sort)
have_now=$(printf '%s' "$policy" | pairs | sed 's/ *$//' | sort -u)
[ "$have_now" = "$want" ] || { printf 'the IAM policy of %s is not exactly the hold'"'"'s:\nwant:\n%s\nhave:\n%s\n' "$HOLD" "$want" "$have_now" >&2; exit 1; }
settings=$("$GCLOUD" storage buckets describe "$HOLD" --project "$PROD" --raw --format=json 2>/dev/null || true)
verdict=$(printf '%s' "$settings" | py '
import json, sys
try:
    b = json.load(sys.stdin)
except ValueError:
    print("unreadable"); sys.exit()
iam = b.get("iamConfiguration") or {}
bad = []
if b.get("location") != "US-WEST1": bad.append("location")
if not (iam.get("uniformBucketLevelAccess") or {}).get("enabled"): bad.append("uniform bucket-level access")
if iam.get("publicAccessPrevention") != "enforced": bad.append("public access prevention")
if str((b.get("softDeletePolicy") or {}).get("retentionDurationSeconds", "0")) != "0": bad.append("soft delete")
if (b.get("lifecycle") or {}).get("rule") != [{"action": {"type": "Delete"}, "condition": {"age": 7}}]: bad.append("lifecycle")
print(",".join(bad) or "ok")' 2>/dev/null || true)
[ "$verdict" = ok ] || { echo "the settings of $HOLD are not the hold's: ${verdict:-unreadable}" >&2; exit 1; }
echo "  read back: the policy is exactly the hold's, and its settings are (us-west1, uniform, public access prevented, no soft delete, 7 days)"

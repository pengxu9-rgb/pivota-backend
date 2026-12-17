#!/usr/bin/env bash
# Run only from the gated production merge job (deploy-prod.yml), on the merge that adds or changes
# this file, after `web` is already serving this commit at 100%. Turns on three product-link
# switches on `web` and nothing else:
#   AGENPAZ_STRUCTURED_LINK_ENABLED=1 A2A_WOO_CHECKOUT_LINK_ENABLED=1 AGENPAZ_BIGCOMMERCE_LINK_ENABLED=1
# Cart forms (AGENPAZ_GUEST_CART_ENABLED), the browser cart (AGENPAZ_BROWSER_CART_MODE) and the
# partner session (AGENPAZ_PARTNER_SESSION_VERIFIED) must be unset before and stay unset after.
#
# Later merges keep the result: deploy_backend.sh runs web with CONFIG=preserve.
#
# Env values are never printed (the run log is public): the full before/after env is written under
# $RUNNER_TEMP, and the log carries names, counts and digests a reviewer can grep:
#   ROLL_WEB_PLATFORM_LINKS_BEFORE <rev>
#   ROLL_WEB_PLATFORM_LINKS_SERVING <rev> <name>=1      (one line per switch)
#   ROLL_WEB_PLATFORM_LINKS_5XX <n>
#   ROLL_WEB_PLATFORM_LINKS_DONE | ROLL_WEB_PLATFORM_LINKS_ROLLED_BACK | ROLL_WEB_PLATFORM_LINKS_ALREADY_ON
set -euo pipefail
[[ "${GITHUB_EVENT_NAME:-}" == push && "${GITHUB_REF:-}" == refs/heads/main &&
   "${PROMOTE_FLAG:-}" == 1 && "${GITHUB_SHA:-}" == "${SHA:-}" ]] || exit 2

P=ROLL_WEB_PLATFORM_LINKS
project=pivota-prod
region=us-west1
web=(web --project="$project" --region="$region")
# The tag deploy_backend.sh deploys under PROMOTE=1: "$REGION-docker.pkg.dev/pivota-shared/pivota/$IMAGE_NAME:$TAG"
# (IMAGE_NAME=backend, TAG=$SHA), the image cloudbuild.backend.yaml pushes as backend:${COMMIT_SHA}.
image="us-west1-docker.pkg.dev/pivota-shared/pivota/backend:$SHA"
targets=(AGENPAZ_STRUCTURED_LINK_ENABLED A2A_WOO_CHECKOUT_LINK_ENABLED AGENPAZ_BIGCOMMERCE_LINK_ENABLED)
kept_off=(AGENPAZ_GUEST_CART_ENABLED AGENPAZ_BROWSER_CART_MODE AGENPAZ_PARTNER_SESSION_VERIFIED)
targets_json=$(printf '%s\n' "${targets[@]}" | jq -R . | jq -sc .)
kept_off_json=$(printf '%s\n' "${kept_off[@]}" | jq -R . | jq -sc .)
record_dir="${RUNNER_TEMP:-$(mktemp -d)}"

# One env entry per name: {"value": ...} or {"secret": <valueFrom>}. Refuses duplicate names.
# shellcheck disable=SC2016  # jq program text, not shell expansion
env_map='def env_map: (.spec.containers[0].env // []) as $e
  | if ($e | map(.name) | length) != ($e | map(.name) | unique | length) then error("duplicate env names") else . end
  | $e | map({key: .name, value: (if has("valueFrom") then {secret: .valueFrom} else {value: (.value // "")} end)})
  | from_entries;'

# Which revision takes 100% of traffic comes from the shared helper (tests/test_ops_scripts_read_the_serving_revision.py).
GCLOUD=gcloud REGION="$region" PROJECT="$project"
# shellcheck source=infra/gcp/_serving_revision.sh
source "$(dirname "${BASH_SOURCE[0]}")/_serving_revision.sh"

describe_service() { gcloud run services describe "${web[@]}" --format=json; }
describe_revision() { gcloud run revisions describe "$1" --project="$project" --region="$region" --format=json; }

# ── a. refuse anything but web serving exactly this commit, whole, with the cart switches unset ──
service=$(describe_service)
before_rev=$(jq -er '.status.latestReadyRevisionName' <<<"$service")
serving_before=$(serving_revision web) || serving_before=""
if [[ -z "$serving_before" || "$serving_before" != "$before_rev" ]]; then
  echo "::error::web is not serving its latest ready revision alone. Nothing changed."
  exit 1
fi
jq -e --arg image "$image" '
  .status.latestCreatedRevisionName == .status.latestReadyRevisionName and
  (.spec.template.spec.containers | length == 1 and .[0].image == $image)
' <<<"$service" >/dev/null \
  || { echo "::error::web is not serving backend:$SHA alone at 100% on its latest ready revision. Nothing changed."; exit 1; }
before=$(describe_revision "$before_rev")
before_digest=$(jq -r '.status.imageDigest // ""' <<<"$before")
[[ "$before_digest" =~ @sha256:[0-9a-f]{64}$ || "$before_digest" =~ ^sha256:[0-9a-f]{64}$ ]] \
  || { echo "::error::could not read the image digest of $before_rev. Nothing changed."; exit 1; }
# A revision records its image as a digest reference (backend@sha256:...), never the tag (measured on prod
# 2026-12-17), so the serving revision is tied to backend:$SHA through the registry's digest for that tag.
registry_digest=$(gcloud artifacts docker images describe "$image" --format='value(image_summary.digest)') \
  || { echo "::error::could not read the registry digest of backend:$SHA. Nothing changed."; exit 1; }
[[ "$registry_digest" =~ ^sha256:[0-9a-f]{64}$ && "${before_digest##*@}" == "$registry_digest" ]] \
  || { echo "::error::$before_rev does not run the image pushed as backend:$SHA. Nothing changed."; exit 1; }
jq -e --arg image "$image" --arg pinned "${image%:*}@$registry_digest" --arg sha "$SHA" "$env_map"'
  (.spec.containers | length == 1 and (.[0].image == $image or .[0].image == $pinned))
  and (env_map.PIVOTA_COMMIT_SHA == {value: $sha})
' <<<"$before" >/dev/null \
  || { echo "::error::$before_rev is not commit $SHA on backend:$SHA. Nothing changed."; exit 1; }
for doc in "$service" "$before"; do
  jq -e --argjson off "$kept_off_json" "$env_map"'
    (if has("spec") and (.spec | has("template")) then .spec.template else . end) | env_map as $m
    | all($off[]; $m[.] == null)
  ' <<<"$doc" >/dev/null \
    || { echo "::error::a cart-form, browser-cart or partner-session switch is set on web. Nothing changed."; exit 1; }
done
# The template and the serving revision must agree on every switch this script reads.
jq -e -n --argjson svc "$service" --argjson rev "$before" --argjson names "$targets_json" "$env_map"'
  ($svc.spec.template | env_map) as $a | ($rev | env_map) as $b | all($names[]; $a[.] == $b[.])
' >/dev/null || { echo "::error::web's template and $before_rev disagree on a product-link switch. Nothing changed."; exit 1; }

# ── b. already on is a no-op; any other value is a human's decision, not this script's ──
state=$(jq -r --argjson names "$targets_json" "$env_map"'
  env_map as $m
  | if all($names[]; $m[.] == {value: "1"}) then "on"
    elif all($names[]; $m[.] == null or $m[.] == {value: "1"}) then "go"
    else "other" end
' <<<"$before")
case "$state" in
  on) echo "note: all three product-link switches already read 1 on $before_rev. Nothing to do."
      echo "${P}_ALREADY_ON $before_rev"; exit 0 ;;
  go) ;;
  *)  echo "::error::a product-link switch on $before_rev holds a value other than unset or 1. Nothing changed."; exit 1 ;;
esac
to_add=$(jq -c --argjson names "$targets_json" "$env_map"'env_map as $m | [$names[] | select($m[.] == null)] | sort' <<<"$before")

# ── c. record ──
jq "$env_map"'env_map' <<<"$before" >"$record_dir/roll_web_platform_links_env_before.json"
env_digest() { jq -S -c "$env_map"'env_map' | sha256sum | cut -c1-16; }
woo_merchants() { jq -c "$env_map"'env_map.A2A_WOO_MERCHANTS // "unset"'; }
before_woo=$(woo_merchants <<<"$before")
echo "${P}_BEFORE $before_rev"
echo "${P}_IMAGE $before_digest"
echo "${P}_ENV_BEFORE $(jq "$env_map"'env_map | length' <<<"$before") names, digest $(env_digest <<<"$before")"
echo "${P}_SECRET_REFS_BEFORE $(jq -c "$env_map"'[env_map | to_entries[] | select(.value.secret) | .key] | sort' <<<"$before")"
echo "${P}_TO_ADD $to_add"
echo "${P}_ROLLBACK_COMMAND gcloud run services update-traffic web --project=$project --region=$region --to-revisions=$before_rev=100"

remove_csv=$(jq -r 'join(",")' <<<"$to_add")
rollback_incomplete() {
  echo "::error::$1. Stop further deployments until the serving revision and template are verified."
  echo "${P}_ROLLBACK_INCOMPLETE $before_rev"
  exit 1
}

rollback() {
  # A failure inside rollback must never start a second rollback.
  trap - EXIT
  local restored serving_restored
  echo "::error::$1"
  gcloud run services update-traffic "${web[@]}" --quiet --to-revisions="$before_rev=100" \
    || rollback_incomplete "could not restore traffic to $before_rev"
  # A preserve deploy copies this template. Remove only the flags added in this run.
  gcloud run services update "${web[@]}" --quiet --no-traffic --remove-env-vars="$remove_csv" \
    || rollback_incomplete "could not remove $remove_csv from the web template"
  restored=$(describe_service) || rollback_incomplete "could not read the restored web template"
  jq -e -n --argjson prior "$service" --argjson restored "$restored" "$env_map"'
    ($prior.spec.template | env_map) == ($restored.spec.template | env_map)
  ' >/dev/null || rollback_incomplete "the web template environment was not restored"
  serving_restored=$(serving_revision web) || rollback_incomplete "could not verify traffic after rollback"
  [ "$serving_restored" = "$before_rev" ] || rollback_incomplete "traffic did not return to $before_rev"
  echo "${P}_ROLLED_BACK $before_rev"
  exit 1
}

# ── d. the one change ──
since=$(date -u +%Y-%m-%dT%H:%M:%SZ)
# Cover unexpected exits from parsing, audit-file writes and monitoring after the update starts.
trap 'rollback "unexpected exit during the rollout (status $?)"' EXIT
gcloud run services update "${web[@]}" --quiet \
  --update-env-vars=AGENPAZ_STRUCTURED_LINK_ENABLED=1,A2A_WOO_CHECKOUT_LINK_ENABLED=1,AGENPAZ_BIGCOMMERCE_LINK_ENABLED=1 \
  || rollback "the update did not complete"

# ── e. verify the serving revision, not only the template ──
after_service=$(describe_service) || rollback "could not re-read web"
new_rev=$(jq -r '.status.latestReadyRevisionName // ""' <<<"$after_service")
[ -n "$new_rev" ] && [ "$new_rev" != "$before_rev" ] || rollback "no new ready revision"
serving_after=$(serving_revision web) || serving_after=""
jq -e --arg rev "$new_rev" '.status.latestCreatedRevisionName == $rev' <<<"$after_service" >/dev/null \
  && [ "$serving_after" = "$new_rev" ] || rollback "$new_rev is not ready and serving 100%"
after=$(describe_revision "$new_rev") || rollback "could not read $new_rev"
after_digest=$(jq -r '.status.imageDigest // ""' <<<"$after")
[ "$after_digest" = "$before_digest" ] || rollback "$new_rev runs a different image digest"
jq -e -n --argjson b "$before" --argjson a "$after" '($b.spec | del(.containers[0].env)) == ($a.spec | del(.containers[0].env))' >/dev/null \
  || rollback "$new_rev changed more than env"
changed=$(jq -c -n --argjson b "$before" --argjson a "$after" "$env_map"'
  ($b | env_map) as $x | ($a | env_map) as $y
  | [(($x | keys) + ($y | keys)) | unique[] | select($x[.] != $y[.])]')
[ "$changed" = "$to_add" ] || rollback "env diff is $changed, expected $to_add"
[ "$(woo_merchants <<<"$after")" = "$before_woo" ] || rollback "A2A_WOO_MERCHANTS changed"
for name in "${targets[@]}"; do
  jq -e --arg n "$name" "$env_map"'env_map[$n] == {value: "1"}' <<<"$after" >/dev/null || rollback "$name does not read 1 on $new_rev"
done
jq -e --argjson off "$kept_off_json" "$env_map"'env_map as $m | all($off[]; $m[.] == null)' <<<"$after" >/dev/null \
  || rollback "a cart-form, browser-cart or partner-session switch appeared on $new_rev"
jq "$env_map"'env_map' <<<"$after" >"$record_dir/roll_web_platform_links_env_after.json"
echo "${P}_ENV_AFTER $(jq "$env_map"'env_map | length' <<<"$after") names, digest $(env_digest <<<"$after"), changed $changed, A2A_WOO_MERCHANTS unchanged"
for name in "${targets[@]}"; do echo "${P}_SERVING $new_rev $name=1"; done

# ── f. watch the new revision's 5xx for three minutes ──
filter="resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"web\" AND resource.labels.revision_name=\"$new_rev\" AND httpRequest.status>=500 AND timestamp>=\"$since\""
count_5xx() { gcloud logging read "$filter" --project="$project" --limit=1000 --format='value(insertId)' | sed '/^$/d' | wc -l | tr -d ' '; }
for i in 1 2 3 4 5 6; do
  sleep 30
  if n=$(count_5xx); then
    echo "${P}_5XX $n"
    [ "$n" -le 3 ] || rollback "$n 5xx responses on $new_rev since $since"
  elif [ "$i" = 6 ]; then
    rollback "could not read $new_rev's 5xx log entries"
  else
    echo "::warning::could not read $new_rev's 5xx log entries; trying again"
  fi
done
trap - EXIT
echo "${P}_DONE $new_rev"

#!/usr/bin/env bash
# Run only from the gated production merge job. The gateway image already
# implements signing. Change only its UCP identity, then let web use the same
# pinned secret versions in its normal candidate/health/promote sequence.
set -euo pipefail
[[ "${GITHUB_EVENT_NAME:-}" == push && "${GITHUB_REF:-}" == refs/heads/main &&
   "${PROMOTE_FLAG:-}" == 1 && "${GITHUB_SHA:-}" == "$SHA" ]] || exit 2

profile=https://ucp.pivota.cc/.well-known/ucp-agent
mounts=UCP_AGENT_SIGNING_PRIVATE_KEY=ucp-agent-20261217-private:1,UCP_AGENT_SIGNING_PUBLIC_JWK=ucp-agent-20261217-public:1,UCP_AGENT_SIGNING_KEY_ID=ucp-agent-20261217-kid:1
gateway=(gateway --project=pivota-prod --region=us-west1)
# Refuse to touch a split, a pinned rollout, or a different gateway build.
gcloud run services describe "${gateway[@]}" --format=json | jq -e '
  .status.latestCreatedRevisionName == .status.latestReadyRevisionName and
  ([.status.traffic[] | select(.percent>0)] | length==1 and .[0].latestRevision and .[0].percent==100) and
  (.spec.template.spec.containers | length==1 and
    .[0].image=="us-west1-docker.pkg.dev/pivota-shared/pivota/gateway:0d1bb3c8cb132c5beb60d823ca7aa0390dd6714f")
' >/dev/null || { echo "::error::Review changed gateway before rolling UCP keys"; exit 1; }

gcloud run services update "${gateway[@]}" --quiet \
  --update-env-vars="UCP_AGENT_PROFILE_URL=$profile,UCP_AGENT_SIGN_ALWAYS=1,UCP_AGENT_PUBLISH_JWKS=1" \
  --update-secrets="$mounts" --format='value(status.latestReadyRevisionName)'

# Check the actual public document, including the coordinates tested before
# provisioning. A cached July-only profile cannot verify December signatures.
for _ in {1..36}; do
  if curl --fail --silent --show-error --max-time 10 "$profile" | jq -e --arg url "$profile" '
    .ucp.profile_url==$url and .signing_keys==.keys and
    all(.keys[]; has("d")|not) and
    any(.keys[]; .kid=="pivota-ucp-2026-07") and
    any(.keys[]; .kid=="pivota-ucp-2026-12-17" and .kty=="EC" and .crv=="P-256" and
      .x=="NvcVM9YkjR4AK1VlCDyvHVtAtzz1IYwFAthojlhkO64" and
      .y=="7nY4VrGeJQ42dPty0aH5jK5F-KIXHxR2-JiEBZVsUIU")
  ' >/dev/null; then
    echo "WEB_UCP_MOUNTS=$mounts" >> "$GITHUB_ENV"
    exit 0
  fi
  sleep 10
done
echo "::error::UCP public key not visible. Web signing has not been activated."
exit 1

# Release the one-buyer card-page pilot

This release adds one dedicated backend service. The Accounts BFF forwards `/api/accounts/buyer/v1/card-enrollment` to its exact route on `api.pivota.cc`. For a private ChatGPT connector returning a fixed public link, the same service can serve `https://pay.agenpaz.com/agenpas/card-setup` through a second exact route. The pay page links to the existing BFF, which handles the buyer session. The shared gateway's authenticated MCP tool has its own release. See [service configuration](../buyer-card-enrollment.md).

## Production prerequisites

Use `pivota-prod`, `us-west1`. The existing API map is `pivota-urlmap`. On 2026-12-02, `api.pivota.cc` alone used `pm-api`, with default `pivota-bes-web`. The optional landing host `pay.agenpaz.com` alone used `pm-pay-agenpaz-com`, with default `pivota-bes-gateway`. Neither matcher had path rules. Web used `EXTERNAL_MANAGED`, `HTTP`, 30 seconds, `pivota-edge-protection`, CDN disabled, and 100% request logging excluding all optional fields. Recheck the live resource before serving. Confirm the BFF accounts upstream is the production API and its `Host` matches this host rule. Direct requests to the candidate or visits to a different backend do not validate the BFF route.

Use source merged into protected backend `main`. Fetch the protected branch and verify `git merge-base --is-ancestor "$SHA" origin/main` for the full 40-character SHA, as required by the production release workflow. Record successful CI on that source, its build record and the resulting Artifact Registry digest. A reviewed but unmerged PR cannot supply this production build. A push to main normally promotes the shared backend; if the pilot is authorized only for an isolated release, coordinate the repository's candidate-only merge window with the release owner before merging. Build the dedicated service without separately promoting shared `web` or `worker`. To build with the existing `infra/gcp/cloudbuild.backend.yaml`, set `_IMAGE=buyer-card-enrollment` so even the recipe's `latest` alias belongs only to the isolated image. Submit a clean `git archive` of that exact SHA through the authorized build identity in `pivota-shared`. Verify the Cloud Build result reports the digest for `us-west1-docker.pkg.dev/pivota-shared/pivota/buyer-card-enrollment:<SHA>` and deploy the `@sha256:` reference. Production branch protection and review still apply.

## Isolated identity and configuration

Use a dedicated runtime account such as `buyer-card-enrollment@pivota-prod.iam.gserviceaccount.com`. Verify it has no inherited broad role or service-account keys. Generate `BUYER_CARD_ENROLLMENT_OFFER_KEY` separately through the normal secure secret-provisioning process. The deployer needs permission to act as this one service account.

Prefer a dedicated Evonet production credential scoped by the provider to card enrollment. If using the worker's existing production secret instead, obtain separate owner authorization. Identify that specific secret and runtime identity and state that the provider-enforced scope of the worker credential is unverified. The pilot code limits its own requests to enrollment. No existing standalone worker enrollment invocation was identified. Set `PROVIDER_SECRET` to the authorized Secret Manager resource name. Pass the credential to the container through the `A2A_RAIL_API_KEY` variable using its numeric secret version.

Grant the dedicated identity `roles/secretmanager.secretAccessor` on the authorized provider secret and the pilot offer key individually, with a `request.time < timestamp(...)` condition ending at the approved pilot deadline. Pin numeric versions in the revision. Record the conditions and remove only these temporary bindings when the pilot ends. Terminate the runtime at cutoff: an already-started process may still hold a previously mounted secret.

Use a private uniform-access bucket with public access prevention and appropriate retention for the one-time reservation. The service account needs a conditional bucket binding only. Set `PILOT_BUCKET` to its verified production bucket name and `PILOT_SA` to the dedicated account email. The condition applies to a single object name, without prefix or wildcard.

```sh
gcloud storage buckets add-iam-policy-binding "gs://${PILOT_BUCKET:?}" \
  --member="serviceAccount:${PILOT_SA:?}" --role=roles/storage.objectCreator \
  --condition="title=buyer-card-single-claim,expression=resource.name == 'projects/_/buckets/${PILOT_BUCKET}/objects/evonet-card-display/v1/claim.json'"
```

Check the deployed runtime principal has no other bucket grants. Confirm with the authorized operator identity that `evonet-card-display/v1/claim.json` is absent before first use. The service must receive a real precondition failure on a repeated insert. Retain the claim through rollback and cleanup.

Deploy a new service named `buyer-card-enrollment` using the standalone ASGI entry point. Supply only the env settings defined in `docs/buyer-card-enrollment.md`, including production legal policy versions, intended subject digest, bucket, exact provider origin and the approved deadline. Start disabled until the candidate and both account checks are ready. Do not copy the environment of `web` or `worker`. Example shape for an operator with the prepared non-secret env file and numeric secret versions:

```sh
gcloud run deploy buyer-card-enrollment --project=pivota-prod --region=us-west1 \
  --image="${PILOT_IMAGE_DIGEST:?}" --service-account="${PILOT_SA:?}" \
  --command=uvicorn --args=buyer_card_enrollment_app:app,--host,0.0.0.0,--port,8080,--no-access-log \
  --port=8080 --min-instances=0 --max-instances=1 --concurrency=4 --timeout=60s \
  --ingress=internal-and-cloud-load-balancing --no-default-url --allow-unauthenticated \
  --env-vars-file="${PILOT_ENV_FILE:?}" \
  --set-secrets="A2A_RAIL_API_KEY=${PROVIDER_SECRET:?}:${API_KEY_VERSION:?},BUYER_CARD_ENROLLMENT_OFFER_KEY=BUYER_CARD_ENROLLMENT_OFFER_KEY:${OFFER_KEY_VERSION:?}"
```

`--allow-unauthenticated` permits the external application load balancer to invoke this **dedicated** service. The service is still protected by the Accounts session check, exact subject allowlist, bounded deadline and consent check. Inspect the ready revision, image digest, ingress, disabled default URL, dedicated account and secret reference names/versions. Typical deployment errors here include a mistaken import of `main:app`, an incorrect BFF upstream, or a `latest` secret reference.

## Attach the reviewed exact paths

Use dedicated names `pivota-neg-buyer-card-enrollment` (regional serverless NEG for `buyer-card-enrollment`), and `pivota-bes-buyer-card-enrollment` (global `EXTERNAL_MANAGED` backend). Fail or inspect ownership if either already exists. Preserve the existing web backend and security policy. Create the new backend with the same observed web policy/log settings, then attach only the new NEG. Service creation and policy attachment must finish before editing the URL map.

```sh
gcloud compute network-endpoint-groups create pivota-neg-buyer-card-enrollment --project=pivota-prod \
  --region=us-west1 --network-endpoint-type=serverless --cloud-run-service=buyer-card-enrollment
gcloud compute backend-services create pivota-bes-buyer-card-enrollment --project=pivota-prod \
  --global --load-balancing-scheme=EXTERNAL_MANAGED --enable-logging --logging-sample-rate=1
gcloud compute backend-services update pivota-bes-buyer-card-enrollment --project=pivota-prod \
  --global --security-policy=pivota-edge-protection
gcloud compute backend-services add-backend pivota-bes-buyer-card-enrollment --project=pivota-prod \
  --global --network-endpoint-group=pivota-neg-buyer-card-enrollment --network-endpoint-group-region=us-west1
```

Immediately before changing traffic, fetch the current map, create the patch and review the semantic diff. The renderer refuses a shared API matcher, conflicting existing ownership and overlapping prefix or advanced routing. Other host matchers and path rules are preserved. Run this Bash example with `ROUTE_ACTION=add` to expose the service, or `ROUTE_ACTION=remove` for rollback. Set `INCLUDE_AGENPAZ=true` for both operations when serving the static pay page from this service. Otherwise the renderer changes only the Accounts route. The optional mode verifies both matchers before returning one patch. Use a fresh export in each case. Renderer exit `3` means the route already has the requested state; skip the PATCH. Keep the temporary directory local to this release.

```sh
set -euo pipefail
umask 077
route_dir=$(mktemp -d)
gcloud compute url-maps describe pivota-urlmap --global --project=pivota-prod --format=json > "$route_dir/current.json"
route_options=()
if [[ ${INCLUDE_AGENPAZ:-false} == true ]]; then route_options+=(--include-agenpaz); fi
python3 infra/gcp/buyer_card_enrollment_urlmap.py "${ROUTE_ACTION:?}" "${route_options[@]}" < "$route_dir/current.json" > "$route_dir/patch.json"
jq -r '.pathMatchers[] | select(.name == "pm-api" or .name == "pm-pay-agenpaz-com")' "$route_dir/current.json" "$route_dir/patch.json"
```

Submit the reviewed JSON through Compute's `urlMaps.patch` REST API using that exact fingerprint. Do not replace the map with a stale import. The following uses the authenticated operator's normal gcloud credential in memory and prints only the operation name. It applies the one reviewed patch. A `412 conditionNotMet` means someone changed the map after retrieval. Regenerate from the current map and review again. For an interrupted request, read back the live route before retrying.

```sh
operation=$(python3 - "$route_dir/patch.json" <<'PY'
import pathlib, subprocess, sys, json, urllib.request
url = 'https://compute.googleapis.com/compute/v1/projects/pivota-prod/global/urlMaps/pivota-urlmap'
token = subprocess.check_output(['gcloud', 'auth', 'print-access-token'], text=True).strip()
request = urllib.request.Request(url, data=pathlib.Path(sys.argv[1]).read_bytes(), method='PATCH',
                                 headers={'Authorization':'Bearer ' + token, 'Content-Type':'application/json'})
with urllib.request.urlopen(request, timeout=30) as response:
    print(json.load(response)['name'])
PY
)
gcloud compute operations wait "$operation" --global --project=pivota-prod
```

Read the map again and confirm exactly the intended host and rule. Inspect an anonymous GET via the real BFF for the pilot service's `404` and `no-store`; the disabled flag also yields `404`. Check the global default and existing API health still match the prechange view. When the optional landing is routed and enabled, check its exact HTTPS URL returns the fixed Accounts review link and no customer information. Refreshing that page must not start an enrollment. After gate activation, make one GET from the designated buyer's authenticated browser to verify the terms and recipient shown. The designated buyer must personally accept the applicable terms and submit the form for the authorized session. A `409` or unknown provider outcome is terminal for that reservation. No test card is needed for visual acceptance.

## Stop and roll back

Close the active window on the isolated service and gateway. Remove the selected exact URL rules using the same renderer and options with `remove`, a fresh fingerprint and a reviewed diff. Wait for the operation and confirm the path no longer routes to the pilot. Remove the pilot backend, regional NEG, Run service, runtime secret grants and the exact conditional reservation-creation grant. Remove only identities/resources demonstrably created for this release; retain the reservation record. Keep production `web`, worker, primary gateway traffic, existing secret versions, certificate/DNS and global defaults unchanged by backend cleanup. Record timestamps, revision/digest, HTTP result and visible field labels; exclude cookies, email, signed provider URL and card data.

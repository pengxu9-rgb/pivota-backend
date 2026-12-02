# Operating on production — the GCP equivalents of every `railway` command

**Production is Cloud Run in `pivota-prod`, region `us-west1`, since the 2026-08-22 cutover.
Railway is the ROLLBACK.** A `railway variables --set` today changes the platform nobody is served
from: the incident continues, the dial you turned reads as turned, and the evidence says you fixed
it.

That is not hypothetical. The rate-limit kill switch, the partner-settlement dry run and the Stripe
webhook-secret check were all still written against Railway after the cutover, and the settlement
runbook's own invariant warns that a missed flag risks **double-paying**.

Constants used throughout: `--project pivota-prod --region us-west1`. The backend service is `web`;
the gateway is `gateway`; the queue worker is `worker`.

---

## Read logs

```bash
gcloud logging read 'resource.type="cloud_run_revision" AND resource.labels.service_name="web"' \
  --project pivota-prod --limit 2000 --format='value(textPayload)' --freshness=1h
```

`--freshness` is required in practice: without it the read starts from the beginning of retention
and the command appears to hang. `--limit` is a hard cap, not a page size.

Request logs are structured rather than text, so `httpRequest` is a separate field:

```bash
gcloud logging read 'resource.type="cloud_run_revision" AND resource.labels.service_name="web" AND httpRequest.requestUrl!=""' \
  --project pivota-prod --limit 500 --format='value(httpRequest.requestUrl)' --freshness=1h \
  | sed -E 's|https?://[^/]+||; s|\?.*||' | sort | uniq -c | sort -rn
```

Scope to one revision when you are comparing before/after a deploy — otherwise a rollout mixes two
builds into one count:

```
AND resource.labels.revision_name="web-00030-m9h"
```

**Cloud Logging ingestion lag is unbounded.** Reading immediately after an event returns nothing,
which looks exactly like "the event never happened" — that stranded a healthy revision at 0% traffic
on 2026-08-25. Any fixed window is a guess and every guess eventually loses, so never take a VERDICT
from a log scrape: use the exit code, and read logs only for detail, behind a retry. `probe_health()`
in `infra/gcp/deploy_backend.sh` is the worked example of both halves.

## Read one env var

```bash
gcloud run services describe web --project pivota-prod --region us-west1 --format=json \
  | python3 -c 'import json,sys; e=json.load(sys.stdin)["spec"]["template"]["spec"]["containers"][0].get("env",[]); print([x for x in e if x["name"]=="PARTNER_REV_SHARE_USE_V2"] or "ABSENT")'
```

A secret-backed variable shows a `valueFrom.secretKeyRef`, not a value — that tells you the name
and version it resolves, which is usually what you actually want to check. **Do not print secret
values into a terminal or a ticket.**

## Set an env var (the kill-switch shape)

```bash
gcloud run services update web --project pivota-prod --region us-west1 \
  --update-env-vars ANON_RATE_LIMIT_ENABLED=false
```

`--update-env-vars` **merges** the named keys. `--set-env-vars` and `--env-vars-file` **remove every
existing plain env var first** — on `web` that is 192 of its 248 entries. Secret-backed variables
live in a separate flag group and survive, which makes the damage worse rather than better: the
service still boots, still reaches its database, and fails only in whatever depended on the 192.
Reach for `--update-env-vars` unless you have specifically decided otherwise.

This creates a new revision and starts new processes, which is what makes a value read at app
construction actually take effect. It also shifts traffic once the revision is healthy, so it is a
deploy: expect the usual cold-start cost on the first requests.

**Verify with the REVISION NAME, never with `/version`.** The image is unchanged by an env-only
update, so the build SHA is identical before and after whether or not the change applied:

```bash
gcloud run services describe web --project pivota-prod --region us-west1 \
  --format='value(status.latestReadyRevisionName)'
```

Traffic follows the new revision only while the service is on `latestRevision: true` — which all
three services are today. A service someone has pinned to a specific revision will accept the
update and keep serving the old one.

To remove one: `--remove-env-vars NAME`.

## Hold backend merges at 0% default traffic

Set the GitHub Actions **repository** variable `PRODUCTION_PUSH_MODE` to `candidate`
before queuing the first merge to hold. Check existing production deploy runs before
the hold begins. A run that already resolved its release mode keeps that decision.
Each push still waits for both test gates on its exact SHA and deploys only a tagged
`web` revision. Candidate builds publish only the commit image tag, preserving the
shared `backend:latest` alias. The deploy pins the image digest, checks the commit
reported by `/health` and verifies that the existing default traffic split is unchanged.
It preserves service ingress, labels and IAM policy. Worker and proof-issuer do
not roll in candidate mode. The candidate revision has a zero instance minimum
so tags from successive pushes do not keep warm instances. The run summary records
the revision, commit and image digest. Candidate mode keeps its per-SHA tag
for inspection. When cleaning them up, remove only your old candidate tags and
confirm their revisions have zero default traffic first. The drift alarm continues
to report the serving commits.

When ready to promote, dispatch `deploy-prod.yml` from `main` with the exact reviewed
full SHA, a reason, and `promote=true`. You can keep the repository variable at
`candidate` during that dispatch so later pushes still hold. Return the variable
to `promote` or remove it when automatic promotion of future main pushes should
resume. An invalid nonempty value blocks push deployments.

## Run a one-off script in the production environment

There is **no** equivalent of `railway run` or `railway ssh`. Cloud Run gives you no way to attach
to a running instance — the image does ship `sh`, and `--command sh` works in a job, but there is no
live process to enter. The pattern is a throwaway Cloud Run **job** on the same image, which
`infra/gcp/deploy_backend.sh` already uses for its in-VPC health probe:

```bash
JOB="oneoff-$$-$RANDOM"
gcloud run jobs create "$JOB" --project pivota-prod --region us-west1 \
  --image us-west1-docker.pkg.dev/pivota-shared/pivota/backend:latest \
  --service-account sa-worker@pivota-prod.iam.gserviceaccount.com \
  --network default --subnet default --vpc-egress all-traffic \
  `# ^ if this job FETCHES FROM A MERCHANT, use --subnet pivota-crawl instead: the default` \
  `# subnet egresses from 8.231.167.230, the payment-allowlisted address, and NAT port` \
  `# exhaustion is per-IP. pivota-crawl egresses from 136.67.250.98 (since 2026-10-16;` \
  `# 34.82.199.35 before, kept reserved for rollback).` \
  --set-secrets DATABASE_URL=DATABASE_URL:latest \
  --set-env-vars PIVOTA_ENV=production \
  --max-retries 0 --task-timeout 600s \
  --command python --args=scripts/partner_settlement_dry_run.py
gcloud run jobs execute "$JOB" --project pivota-prod --region us-west1 --wait || {
  echo "job FAILED - do not read the log for a verdict, the exit code already gave you one" >&2; }
for i in 1 2 3 4 5 6; do
  OUT=$(gcloud logging read "resource.labels.job_name=\"$JOB\"" --project pivota-prod \
    --limit 200 --format='value(textPayload)' --freshness=10m)
  [ -n "$OUT" ] && break
  sleep 5
done
printf '%s\n' "$OUT"
gcloud run jobs delete "$JOB" --project pivota-prod --region us-west1 --quiet
```

`PIVOTA_ENV=production` is not optional. A Cloud Run **Job** injects
`CLOUD_RUN_JOB`/`CLOUD_RUN_EXECUTION` and none of the `K_*` variables a Cloud Run
*service* gets, so `config/platform.py` treats it as a managed host; with no
`PIVOTA_ENV` it fail-closes to production and logs an ERROR on every run. Set it
so the answer is a decision rather than a guess.

`scripts/ops/run_oneoff_job.sh` wraps exactly this, with the three footguns below
already handled, and is what the operator scripts' own `--help` now points at:

```bash
scripts/ops/run_oneoff_job.sh scripts/partner_settlement_dry_run.py --json
```

It exits 0 when the container exited 0 and non-zero when it did not, deletes the
job on every path including Ctrl-C, and picks an `--args` delimiter that does not
occur in the payload. Note that non-zero is not the container's OWN code —
`gcloud run jobs execute` raises an error carrying no exit code, so every job
failure surfaces as 1 alike; that is why the helper prints gcloud's stderr on
failure rather than discarding it.
Reach for the raw form above when you need to change something it does not expose
(`SECRETS`, `IMAGE`, `TASK_TIMEOUT`, `SERVICE_ACCOUNT`, `JOB_PREFIX`, `NETWORK` and `SUBNET` are
environment overrides).

Three things that are easy to get wrong:

- **Secrets are not inherited.** A job mounts only what you pass. A script that reads
  `DATABASE_URL` gets nothing unless you `--set-secrets` it, and will usually fail in a way that
  looks like a database outage rather than a missing mount. Most secret names carry an `env-`
  prefix; the bare env-var secrets in `pivota-prod` are `DATABASE_URL`, `DATABASE_URL_NOVERIFY`, `REDIS_URL`,
  `PCI_KB_DATABASE_URL`, `PCI_KB_DATABASE_URL_NOVERIFY`, `STORE_AUDIT_COMMERCE_PROBE_INTERNAL_KEY`,
  `GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET` — eight, not the three named in #1866,
  and `GOOGLE_OAUTH_CLIENT_SECRET` exists under BOTH spellings while `web` mounts the `env-` one.
  Read the `secretKeyRef` off the running service rather than trusting any list, this one included.
- **`--args` splits on commas.** A Python one-liner containing a comma is shredded into separate
  argv entries. Use the alternate delimiter form: `--args="^|^-c|import x,y"`. The delimiter you
  pick **must not appear anywhere in the values** — `|` is a poor choice for Python that uses dict
  merge, regex alternation or bitwise or, and it fails by silently splitting rather than erroring.
  Pick a character the payload cannot contain.
- **Delete the job when you are done.** A left-behind job is a standing execution surface with a
  service account attached.

## Deploy

Do not deploy by hand. `infra/gcp/deploy_backend.sh` and `deploy_gateway.sh` carry the
candidate/`--no-traffic`/health-gate/promote flow and `sweep_stale_tags()` — a tagged 0%-traffic
revision at `minScale >= 1` stays alive forever on its boot-time secret versions, and hand deploys
are how three of those ended up running old code against live secrets on 2026-08-25.

```bash
CONFIG=preserve infra/gcp/deploy_backend.sh prod <sha>
```

The gateway is a separate service with its own script, and prod requires the **full 40-character**
sha — a short sha matches no image tag in Artifact Registry:

```bash
CONFIG=preserve CONCURRENCY_LIMIT=20 MIN_INSTANCES=4 MAX_INSTANCES=20 bash infra/gcp/deploy_gateway.sh prod <full sha>
```

**Jobs are not deployed by either script.** A Cloud Run Job keeps its image until it is re-imaged:
`infra/gcp/reimage_jobs.sh prod status` shows how far each one is behind, and
`infra/gcp/reimage_jobs.sh prod backend|gateway <sha> --apply [job ...]` rolls them (image +
`PIVOTA_COMMIT_SHA` only). See [catalog_jobs_on_gcp.md](catalog_jobs_on_gcp.md).

### Why the gateway command carries a shape prefix

**`preserve` does not preserve the shape.** It keeps every environment variable and secret mount
exactly as the running service has them — that is the whole reason it is the gateway's default — but
it **REASSERTS** `--cpu`, `--memory`, `--concurrency`, `--min/--max-instances`, `--timeout`,
`--ingress`, `--vpc-egress`, `--labels` and `--service-account` from the script itself on every
run. So a deploy *without* the prefix silently pulls a hand-set shape back to the script's values.
For prod that is **concurrency 80 / min 2 / max 20**: min and max are per-env constants, while 80 is
a single default shared by staging and prod — which is why the `shape:` line tags it `(default)`
rather than `(prod constant)`.

That is not hypothetical. The **2026-09-15 pivota-pg CPU incident** was mitigated by setting the
live gateway to **concurrency 20 / min 4 by hand** — and a bare `CONFIG=preserve
infra/gcp/deploy_gateway.sh prod <sha>` is exactly the command that undoes it, while reporting
success. If a mitigation is live on the gateway, every deploy until it is made permanent has to
restate it.

**Read the `shape:` line before the promote.** The script prints the three values and where each one
came from immediately before it calls `gcloud run deploy`, and before the candidate takes traffic:

```
shape: concurrency=20 (CONCURRENCY_LIMIT) min-instances=4 (MIN_INSTANCES) max-instances=20 (MAX_INSTANCES)
```

**Read the tags in brackets, not the numbers.** A `(default)` or `(prod constant)` where you expected
an override name means that variable was never read — you fat-fingered the prefix. The same command
with `MAX_INSTANCES` misspelt prints:

```
shape: concurrency=20 (CONCURRENCY_LIMIT) min-instances=4 (MIN_INSTANCES) max-instances=20 (prod constant)
```

Every **number** is identical to the block above. One tag changed. That is the whole point: 20 *is*
the prod constant, so `max-instances=20` cannot tell you whether your override landed — only
`(MAX_INSTANCES)` versus `(prod constant)` can. Catch it here; once
`deployed gateway -> ... (100% traffic)` prints, the wrong shape is already serving.

**`CONCURRENCY_LIMIT` is the canonical name; `CONCURRENCY` is accepted as an alias.** Both reach
`--concurrency` on the gateway, and setting them to different values is refused rather than resolved.
Prefer `CONCURRENCY_LIMIT`: it is the spelling `deploy_backend.sh`, the proof-issuer job in
`deploy-prod.yml`, and the runbook footer `prod-deploy-drift.yml` prints all use. Beware that in
`deploy_backend.sh` the bare name `CONCURRENCY` means the **opposite** thing — there it is the
internal per-env constant, not an override, and exporting it changes nothing.

## Add or rotate a shared secret (example: `OFFER_LIVE_VERIFICATION_SECRET`)

Every automated prod deploy runs `CONFIG=preserve`:
- `.github/workflows/deploy-prod.yml` for web and worker;
- `deploy_gateway.sh`, whose default is `preserve`.

`preserve` keeps the service's existing secret mounts. The `CONFIG=apply` inputs (`infra/gcp/secrets.<env>[.gateway].list`) are git-ignored Railway exports that no longer exist. So a secret is added by mounting it on the live service once, and it survives later deploys. There is no config file to edit.

### `OFFER_LIVE_VERIFICATION_SECRET`

What it is: the HMAC key for the live-verified cart (pivota-backend #2632 + PIVOTA-Agent #2451). The gateway signs a 120 s assertion of what its live UCP read just verified. offers.resolve verifies it and may mint that offer's cart. Code: `services/offer_live_verification.py` (backend) and `src/services/offerLiveVerification.js` (gateway).

| Service | Runtime SA | Reads | Role |
|---|---|---|---|
| web | `sa-backend@pivota-prod.iam.gserviceaccount.com` | `OFFER_LIVE_VERIFICATION_SECRET`, `OFFER_LIVE_VERIFICATION_SECRET_PREVIOUS` | verifies (current, then previous) |
| worker | `sa-worker@pivota-prod.iam.gserviceaccount.com` | same | verifies (current, then previous) |
| gateway | `sa-gateway@pivota-prod.iam.gserviceaccount.com` | `OFFER_LIVE_VERIFICATION_SECRET` only | signs with the current value |

- **Length:** at least 32 bytes after trimming whitespace. Both sides trim (Python `.strip()`, JS `.trim()`), so a trailing newline from Secret Manager is harmless. A shorter or unset value is treated as **no secret**.
- **No secret:** the gateway signs nothing and the backend ignores every assertion. The lane is off; offers are answered exactly as without it.
- **The gateway also needs a flag:** it uses the secret only when `GET_OFFERS_LIVE_CART` is `shadow` or `on`.

**First provisioning.** Order matters:
1. Create the secret, then grant `roles/secretmanager.secretAccessor` on it to **all three** SAs, BEFORE mounting. A mount the SA cannot read produces a revision that never boots.
2. Mount it on **web and worker first**:
   ```
   gcloud run services update <svc> --update-secrets OFFER_LIVE_VERIFICATION_SECRET=OFFER_LIVE_VERIFICATION_SECRET:latest
   ```
   Check both boot.
3. Then mount it on the **gateway**.
   - If the gateway gets it first, every assertion it sends is rejected `no_secret`. That is harmless: #2632 records no issued clicks for a request whose assertions were all rejected. But it is wasted second calls.
4. Then `GET_OFFERS_LIVE_CART=shadow`, then `on`.
   - Watch the backend's `live_verification_assertions` log line (received / accepted / rejected by reason) and the gateway's `get_offers_live_cart` line.

**Rotation.** Mounts resolve `:latest` at instance START, so a new version reaches a service only with a new revision. Only the backend reads a previous value.
1. Put the OLD value in a secret named `OFFER_LIVE_VERIFICATION_SECRET_PREVIOUS`. Grant the two backend SAs access, and mount it on web and worker.
2. Add the NEW value as a new version of `OFFER_LIVE_VERIFICATION_SECRET`, then roll web and worker. They now verify new-or-old.
3. Roll the gateway. It now signs with the new value.
4. After at least 5 minutes, unmount `_PREVIOUS` from web and worker. Assertions live 120 s, and the backend refuses any token whose lifetime exceeds 300 s.

## Railway: decommissioned as of 2026-08-25 (#1872)

This section used to say Railway "remains the rollback until it is decommissioned". It has been:
#1872 archived the dumps, repointed the last GCP→Railway dependency, took every service down across
all three projects, and deleted the `railway-*` DSN secrets from `pivota-prod`. **There is no
rollback platform any more, so there is no longer any correct reason to run a `railway` command.**

Teardown is not instantaneous, and half-gone reads as alive, so do not infer state from one probe:

- `pivota-agent-production.up.railway.app` returned **200 with its own build SHA in the morning of
  2026-08-25 and 404 with `x-railway-fallback: true` the same afternoon.** A rollback host's
  liveness is perishable in both directions; re-probe before citing either state.
- `web-staging-staging-5257.up.railway.app` is mid-teardown as this is written: `/` answers 200 but
  reports `db_status: disconnected`, `/health` is 503, and the `/__shakeout/*` routes still answer
  401. Serving a route is not the same as being able to do anything useful with it.
- Probe **the path that actually serves**, not `/`. #1872 records the inverse of the trap above:
  catalog-intelligence 404s on `/` while healthy, and was briefly declared dead on that basis.

`railway-prod-db-url` and `railway-pcikb-db-url` still exist in `pivota-staging`. And per #1872,
service shells keep their auto-deploy triggers until deleted in the dashboard — `pivota-acp`'s was
never disarmed, so a push to that repo could still resurrect a service.

## Served markets (ADR-026)

The markets the catalog serves come from `config/market_registry.json` (`status: served`; US and SG today),
read by `index_pipeline_state_service.serving_pricing_regions()` in every process that recomputes serving.

- **An unset `PIVOTA_SERVING_PRICING_REGIONS` now means the registry's served list,** not US only (#2575).
  The env may only **narrow** that list; naming a market the registry does not serve raises at import.
- **Launching a market** is a registry change plus the ADR-026 launch checklist, never an env edit.
- **Turning SG (or any market) off everywhere** needs EITHER a registry edit (set its status off) deployed
  AND every pinned Cloud Run job that recomputes serving re-imaged onto that build (today:
  `external-referral-refresh`), OR `PIVOTA_SERVING_PRICING_REGIONS=US` set on every writer (web, worker,
  `retailer-ingest-drain`, `catalog-curated-brand-onboard`, `external-referral-refresh`). A job left on an
  older image keeps serving what its image's registry says.

- **`catalog-curated-brand-onboard` is a reused shell job,** made by hand and repointed per use (`jobs update` then
  `execute`; reports/meitu_*_2026_09_0*/ runbooks). It carries no intake identity door flags, so a run of
  `scripts.onboard_curated_brands` on it builds content keys from brand + title + barcode (ADR-032 M11 item 2).
  Add `ENABLE_INTAKE_IDENTITY_SYNC=1,ENABLE_INTAKE_IDENTITY_ENRICHMENT=1` with `--update-env-vars` before its
  next run, as its own go through the PR controller. Do not delete it: those runbooks use it by name.


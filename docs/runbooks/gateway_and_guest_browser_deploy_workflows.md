# Gateway and guest-browser deploy workflows

Two GitHub Actions workflows in PIVOTA-Agent deploy production Cloud Run services without a laptop:

| Workflow (PIVOTA-Agent) | Service | Trigger | Armed by repo variable |
|---|---|---|---|
| `.github/workflows/deploy-gateway-prod.yml` | `gateway` | the "Build gateway image" run for a push to `main`, or dispatch | `GATEWAY_DEPLOY_ENABLED=true` |
| `.github/workflows/deploy-guest-browser.yml` | `agenpaz-guest-browser` | dispatch only | `GUEST_BROWSER_DEPLOY_ENABLED=true` |

Both ship **dark**: until the variable is `true`, every job is skipped (a value like `TRUE` gets past
Actions' case-insensitive condition and then fails at `arm-check`; only lower-case `true` deploys). Both run the same steps from
one script, `scripts/deploy/cloud_run_release.sh`, pinned by `tests/deploy_workflows.node.test.cjs`.

## What a run does

```
test-gate -> image-gate -> deploy (arm-check, backend-idle, pregate, snapshot, check-commit,
                                   candidate, probe, promote) -> verify -> [rollback]
```

1. **test-gate**: `arm-check` (the switch is exactly `true`, case-sensitive; `PROD_DEPLOY_HOLD` is empty;
   a dispatch's reason is printed on one line with workflow commands neutralised), then the merged PR
   that produced the commit has a successful `CI Entrypoint` on its head. A direct push to `main` is not
   deployable. A dispatch may set `emergency` (reason of 10+ characters); the bypass is printed.
2. **image-gate**: the image tagged with exactly that commit exists; its **digest** is what deploys.
   Nothing is ever built here. A merge-triggered run looks only in the immutable-tag repository
   `pivota-gateway`; a dispatch of an old commit may also find a hand build in `pivota`.
3. **deploy** (after the `gateway-prod` / `guest-browser-prod` environment gate). Its first steps run
   fresh, however long the run queued: `arm-check` again; no `pivota-backend` "deploy prod" run in flight
   (waits up to 45 min); the read-only open-order pregate (`infra/gcp/deploy_open_order_pregate.sql`,
   sha256-pinned) as the gate job `deploy-open-order-pregate`. Any non-terminal A2A or Reap order or
   orphan token is a **hold**; it retries for 20 min, then fails. Only the verdict (`clear` / `hold` /
   `unread`) reaches the public log. Then: snapshot what serves (exactly one revision at 100%; template
   equals the serving revision; `EXPECT_ENV_ABSENT`; the reviewed shape - gateway: ingress
   internal-and-cloud-load-balancing, max 20, concurrency 20, its runtime account; browser: internal,
   max 1, concurrency 4, CPU always on, its account, no `no-sandbox` / `disable-setuid-sandbox`).
   **check-commit**: the commit is on `main`; a merge-triggered run refuses anything not a descendant of
   the serving commit; and **every other first-parent commit between the serving commit and this one**
   must have its own merged PR with a green `CI Entrypoint` (no emergency bypass for those; an unknown
   serving commit is refused because what ships cannot be listed). A **0% tagged candidate** gets only the
   image digest and `PIVOTA_COMMIT_SHA`; env count and fingerprint must be unchanged ("ENV PRESERVED").
   The candidate is probed from inside the VPC (gate job `deploy-candidate-probe`; its URL is never
   printed): the gateway's `/health` must report the commit, the browser's health route must answer
   `"sandbox": true`. A failed probe removes the candidate's tag. Then promote.
4. **verify**: watch the window (gateway 10 min, browser 5 min): still 100% on the candidate, env count
   and fingerprint unchanged, `PIVOTA_COMMIT_SHA` equals the commit, image equals the digest, zero 5xx
   (Cloud Monitoring; `GATEWAY_VERIFY_MAX_5XX` to tolerate some). The gateway must have served at least
   one request; the browser is probed again on its service URL.
5. **rollback**: runs when deploy or verify failed after the snapshot. It moves traffic back to the
   revision that served before **only while this run's candidate still holds traffic** (the candidate is
   the run's output, or the revision behind the commit's `c-<sha12>` tag). If any other revision holds
   traffic - a newer deploy, a hand change - it warns and touches nothing.

## Guest browser: what is still missing upstream

- PIVOTA-Agent#2740 (head branch `feat/agenpaz-dynamic-eligibility`, open) adds the image build: a step in
  `build-gateway-image.yml` that pushes `pivota-gateway/guest-browser:<sha>` on pushes to `main` when
  `AGENPAZ_GUEST_BROWSER_BUILD_ENABLED` is `true`. It sits inside the gateway build job, so it also needs
  `GATEWAY_IMAGE_BUILD_ENABLED`, and it is skipped when the gateway build step fails. Until #2740 merges no
  browser image exists and image-gate fails.
- **The browser has no health route.** At #2740's head the server answers only `POST /v1/inspect` and
  `POST /v1/open`. The workflow needs `GET /health` (or the path in `GUEST_BROWSER_HEALTH_PATH`; avoid
  paths ending in `z` on run.app) that launches Chromium with its sandbox and answers `200` with JSON
  `{"sandbox": true, ...}` only then. Until it exists the candidate probe fails and nothing is promoted.
- The build passes no commit to the image; the revision's `PIVOTA_COMMIT_SHA` is set by the deploy.

## One-time setup (operator, in this order)

All scripts default to a **dry run** that calls nothing; `APPLY=1` changes GCP. Run the dry run first.

1. `infra/gcp/setup_github_wif.sh` has run (the `github-actions` pool exists).
2. `infra/gcp/setup_gateway_image_build_identity.sh`, then set `GATEWAY_IMAGE_BUILD_ENABLED=true` (and
   `AGENPAZ_GUEST_BROWSER_BUILD_ENABLED=true` for the browser image) in PIVOTA-Agent.
3. Guest browser only: pick an unused private range for its subnet, add the two secret versions
   (the script prints the command; values never pass through a terminal), then
   `GB_SUBNET_CIDR=<range> infra/gcp/setup_agenpaz_guest_browser.sh prod <commit>` and again with
   `APPLY=1`. A re-run never redeploys an existing service; it only checks its shape.
4. `infra/gcp/setup_gateway_deploy_identities.sh`, then with `APPLY=1`. It creates the two WIF providers
   (each pinned to the repository id, `refs/heads/main` and its own workflow file), the two deploy
   service accounts with service-level roles only, the two gate jobs and the `deploy-gate-jobs` log view.
   `SKIP_GUEST_BROWSER=1` sets up the gateway lane alone (before step 3 has run).
5. In PIVOTA-Agent create the environments `gateway-prod` and `guest-browser-prod` (add reviewers there
   if every deploy should wait for a click).
6. Arm: set `GATEWAY_DEPLOY_ENABLED=true` / `GUEST_BROWSER_DEPLOY_ENABLED=true`.

## Repository variables (PIVOTA-Agent)

| Variable | Effect |
|---|---|
| `GATEWAY_DEPLOY_ENABLED`, `GUEST_BROWSER_DEPLOY_ENABLED` | exactly `true` (lower case) arms the workflow; anything else = off |
| `PROD_DEPLOY_HOLD` | non-empty (even spaces) = a run stops at its next `arm-check`; the text is printed, sanitised |
| `GATEWAY_EXPECT_ENV_ABSENT` | regex of env names that must NOT be on the service |
| `GATEWAY_VERIFY_MAX_5XX` | 5xx count tolerated in the window (default 0) |
| `GUEST_BROWSER_HEALTH_PATH` | browser health path (default `/health`); the `sandbox: true` proof is fixed, not a variable |
| `BACKEND_REPO` | where to look for an in-flight backend deploy |

## Turning it off and rolling back

- **Stop deploys**: set `GATEWAY_DEPLOY_ENABLED` to anything but `true`, or set `PROD_DEPLOY_HOLD` to a
  reason. Variables are read when each JOB starts. A run whose `deploy` job has not started yet skips it
  (job condition) or fails its first step (`arm-check`), including a run waiting at the environment gate.
  A `deploy` job that has already started does NOT see the change: cancel it in the Actions UI, and only
  before its `promote` step (after that, let rollback/verify finish). A run already in `verify` is not
  stopped by either variable.
- **Roll back to an older commit**: dispatch the workflow with that commit, a reason, and accept the
  printed backwards-deploy warning. It goes through every gate again.
- **Fast manual rollback** (no gates):
  `gcloud run services update-traffic gateway --project pivota-prod --region us-west1 --to-revisions <previous-revision>=100`.
  The previous revision name is printed by the run's snapshot step.

## Hand-gate checks and where they went

| Controller hand gate | Workflow |
|---|---|
| commit is on `main` | test-gate finds its merged PR; deploy checks ancestry against `origin/main` |
| merge parent == deployed commit | **changed**: descendant-of-serving check, and every first-parent commit that ships along must have a merged PR with a green CI Entrypoint |
| `EXPECT_ENV_ABSENT` | snapshot, from `GATEWAY_EXPECT_ENV_ABSENT` |
| image exists, else build | image-gate, by digest; **never builds** (a missing image fails); merges use the immutable-tag repository only |
| backend hold / merge lock files | **not reproducible** (laptop files): `PROD_DEPLOY_HOLD` + in-flight backend deploy check |
| read-only open-order pregate | first steps of the deploy job, same SQL (sha256-pinned), same STOP rules |
| `CONFIG=preserve` + env count + env diff | candidate step: count and fingerprint of names, values, secret refs, mounts |
| new revision at 100%, commit stamp | verify |
| 10-min watch, 5xx under 1% | verify; **stricter**: zero 5xx by default |
| sets a hold for the backend while deploying | **not reproduced**; the backend deploy does not wait for this one |

## Known limits

- The pregate's read-only guarantee is the transaction (opened read-only and checked with `SHOW transaction_read_only`), not a
  read-only database role.
- The gate jobs run as dedicated identities with no project roles; a failed probe execution may page
  through the job-failure alert.
- If Cloud Run's front end answers `/healthz` itself on `run.app`, set `GUEST_BROWSER_HEALTH_PATH`.
- The deploy identity holds `run.developer` on its one service. That role includes
  `run.services.delete` and can change the service's config; the env fingerprint catches a change a deploy
  makes, not one made outside it. **Proposed narrower role** (not yet applied; verify each permission
  against `gcloud run services update` / `update-traffic` in staging first): a custom role in pivota-prod,
  bound on the service only, with `run.services.get`, `run.services.update`, `run.revisions.get`,
  `run.revisions.list`, `run.operations.get`, `run.configurations.get`, `run.routes.get` - and no
  `run.services.delete`, `run.services.setIamPolicy` or `run.services.create`. Custom roles can be bound
  on a single Cloud Run service; the setup script would create it with `gcloud iam roles create`.
- **TODO (review finding 5, deferred)**: the deploy identity holds `run.jobsExecutorWithOverrides` on
  `deploy-candidate-probe`, so a token for it can run that no-role job with any env (any URL) and any
  args. The probe program refuses non-`run.app` URLs, but args can replace the program. Options: a probe
  job per target with fixed env (`run.jobsExecutor` only), or a probe that reads its target from the
  service itself.
- If a `deploy` job is cancelled mid-step its outputs may be missing; rollback then finds the candidate
  by its `c-<sha12>` tag, and if that is gone too it warns instead of acting. Check the service by hand.

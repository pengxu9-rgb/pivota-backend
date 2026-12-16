# Gateway and guest-browser deploy workflows

Two GitHub Actions workflows in PIVOTA-Agent deploy production Cloud Run services without a laptop:

| Workflow (PIVOTA-Agent) | Service | Trigger | Armed by repo variable |
|---|---|---|---|
| `.github/workflows/deploy-gateway-prod.yml` | `gateway` | the "Build gateway image" run for a push to `main`, or dispatch | `GATEWAY_DEPLOY_ENABLED=true` |
| `.github/workflows/deploy-guest-browser.yml` | `agenpaz-guest-browser` | dispatch only | `GUEST_BROWSER_DEPLOY_ENABLED=true` |

Both ship **dark**: until the variable is exactly `true`, every job is skipped. Both run the same steps from
one script, `scripts/deploy/cloud_run_release.sh`, pinned by `tests/deploy_workflows.node.test.cjs`.

## What a run does

```
test-gate -> image-gate -> pregate -> deploy (0% candidate, probe, promote) -> verify -> [rollback]
```

1. **test-gate**: the merged PR that produced the commit has a successful `CI Entrypoint` on its head.
   A direct push to `main` is not deployable. A dispatch may set `emergency` (needs a reason of 10+
   characters); the bypass is printed in the log.
2. **image-gate**: the image tagged with exactly that commit exists; its **digest** is what deploys.
   Nothing is ever built here.
3. **pregate**: no `pivota-backend` "deploy prod" run in flight (waits up to 45 min), then the read-only
   open-order check (`infra/gcp/deploy_open_order_pregate.sql`, pinned by sha256) runs as the gate job
   `deploy-open-order-pregate`. Any non-terminal A2A or Reap order or orphan token is a **hold**; the run
   retries for 20 min, then fails. Only the verdict (`clear` / `hold` / `unread`) reaches the public log.
4. **deploy**: snapshot what serves (exactly one revision at 100%; the template must match the serving
   revision; optional `EXPECT_ENV_ABSENT`; for the browser, the reviewed shape). Refuse a commit that is
   not a descendant of the one serving (merge-triggered runs). Create a **0% tagged candidate** with
   only the image digest and `PIVOTA_COMMIT_SHA` changed; prove env count and fingerprint unchanged
   ("ENV PRESERVED"). Probe the candidate from inside the VPC (gate job `deploy-candidate-probe`); the
   gateway's `/health` must report the commit, the browser's `/healthz` must answer 200. Then promote.
5. **verify**: watch the window (gateway 10 min, browser 5 min): still 100% on the candidate, env count
   and fingerprint unchanged, `PIVOTA_COMMIT_SHA` equals the commit, image equals the digest, and zero 5xx
   (Cloud Monitoring request counts; `GATEWAY_VERIFY_MAX_5XX` to tolerate some). The gateway must also
   have served at least one request.
6. **rollback**: if anything after promotion fails, traffic goes back to the revision that served before.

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
| `GATEWAY_DEPLOY_ENABLED`, `GUEST_BROWSER_DEPLOY_ENABLED` | `true` arms the workflow; anything else = off |
| `PROD_DEPLOY_HOLD` | non-empty = every run fails at the first job (the text is printed as the reason) |
| `GATEWAY_EXPECT_ENV_ABSENT` | regex of env names that must NOT be on the service |
| `GATEWAY_VERIFY_MAX_5XX` | 5xx count tolerated in the window (default 0) |
| `GUEST_BROWSER_HEALTH_PATH`, `GUEST_BROWSER_HEALTH_REQUIRE_TRUE` | browser probe path / JSON key that must be `true` |
| `BACKEND_REPO` | where to look for an in-flight backend deploy |

## Turning it off and rolling back

- **Stop deploys**: set `GATEWAY_DEPLOY_ENABLED` to `false` (queued runs then skip), or set
  `PROD_DEPLOY_HOLD` to a reason. A run in progress is never cancelled by the workflow itself; cancel it
  in the Actions UI only before the `promote` step.
- **Roll back to an older commit**: dispatch the workflow with that commit, a reason, and accept the
  printed backwards-deploy warning. It goes through every gate again.
- **Fast manual rollback** (no gates):
  `gcloud run services update-traffic gateway --project pivota-prod --region us-west1 --to-revisions <previous-revision>=100`.
  The previous revision name is printed by the run's snapshot step.

## Hand-gate checks and where they went

| Controller hand gate | Workflow |
|---|---|
| commit is on `main` | test-gate finds its merged PR; deploy checks ancestry against `origin/main` |
| merge parent == deployed commit | **changed**: descendant-of-serving check, plus the commit list printed |
| `EXPECT_ENV_ABSENT` | snapshot, from `GATEWAY_EXPECT_ENV_ABSENT` |
| image exists, else build | image-gate, by digest; **never builds** (a missing image fails) |
| backend hold / merge lock files | **not reproducible** (laptop files): `PROD_DEPLOY_HOLD` + in-flight backend deploy check |
| read-only open-order pregate | pregate job, same SQL (sha256-pinned), same STOP rules |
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
- The deploy identity holds `run.developer` on its one service, which can change that service's config;
  the env fingerprint catches any change a deploy makes, not one made outside it.

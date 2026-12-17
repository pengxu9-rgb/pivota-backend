# Partner agent self-service go-live: design (2026-12-17)

Peng (12-17): partners self-serve from the developer portal. We do not ask them for information that already passes
through our system. A periodic process moves an agent along after it registers and shows where it stands on the
portal. Adding an agent must not need an env change and a new revision.

The owner's rule stays: **production purchase approval is a human gate.** The job never approves a production agent.

## Today (main 76c7b6f75)

| Gate | Where | Read |
|---|---|---|
| A2A rail pilot list | `services/payment_orchestration/router.py` `pilot_agents()` | `A2A_RAIL_PILOT_AGENT_IDS`, sync, per call |
| Dynamic AgenPaz list | `services/payment_orchestration/agenpaz_eligibility.py` `approved()` | `AGENPAZ_DYNAMIC_PURCHASE_AGENT_IDS` AND the pilot list |
| Sandbox URL-purchase list | `routes/agent_commerce_purchases.py` `_sandbox_link_agents()` | `AGENT_PURCHASE_LINK_PILOT_AGENT_IDS` (sandbox only) |

All three are sync and are called several times per request (8 call sites in `agent_commerce_purchases.py`, plus
`router.a2a_unavailable_reason`). Issuers are already self-service (production `PUT /agents/{id}/identity-issuers`;
sandbox `PUT /agents/me/sandbox/{prod_agent_id}/issuers` and `GET .../readiness`).

## 1. Table: migration 333 (hand-applied)

332 is taken by the order write-back branch (f59298a74, unpushed). **333** is free on main and on every local and
remote ref (`git log --all -- 'db/migrations/33[2-9]_*'`, 12-17).

`333_agent_purchase_access.sql.disabled` + `down/333_agent_purchase_access_down.sql`, one part, one transaction, two
new tables (no lock on an existing table), schema-qualified, `search_path = pg_catalog, pg_temp`, a shape check that
raises on any other shape (the 331/332 pattern).

**`public.agent_purchase_access`**: one row per (agent, environment).

| Column | Type | Notes |
|---|---|---|
| `agent_id` | varchar(50) | PK part |
| `environment` | varchar(16) | PK part; CHECK in (`production`, `sandbox`). Each environment's own DB holds only its own rows. |
| `status` | varchar(20) | CHECK in (`not_ready`, `ready_for_review`, `approved`, `suspended`) |
| `checked_at` | timestamptz NULL | the job's last full check |
| `approved_by` / `approved_at` | varchar(254) / timestamptz NULL | CHECK: both set when status = `approved` |
| `suspended_by` / `suspended_at` | varchar(254) / timestamptz NULL | CHECK: both set when status = `suspended` |
| `created_at` / `updated_at` | timestamptz | |

`approved_by` holds the staff login email in production and the literal `auto:sandbox` in the sandbox.

**`public.agent_purchase_access_checks`**: one row per check.

| Column | Type | Notes |
|---|---|---|
| `agent_id`, `environment` | | FK to the parent, ON DELETE CASCADE |
| `check_name` | varchar(40) | CHECK in the four names below; PK (agent_id, environment, check_name) |
| `passed` | boolean | |
| `reason` | varchar(40) | CHECK `^[a-z0-9_]{1,40}$`: a code, never free text or a value |
| `checked_at` | timestamptz | |

No buyer data, no URLs, no key material. Reap staging-preflight registry lines for both tables, a dump/restore check,
`tests/test_repo_sql_prepare_postgres.py` hand-applied count +1 (it is 20 on main; **332 also bumps it**, so whichever
lands second merges main and sets 22).

## 2. Readers: env lists stay as an emergency override

New module `services/payment_orchestration/purchase_access.py`.

- `approved_agents(environment) -> frozenset`, **sync**: the snapshot of `status = 'approved'` rows for the current
  environment. Empty when `AGENT_PURCHASE_ACCESS_READ_ENABLED` is off, when `environment` is not this process's
  environment (`config.platform.is_sandbox()`), or when the snapshot is older than 120 s (fail closed).
- `await ensure_fresh()`: re-reads the table when the snapshot is older than 30 s, under one asyncio lock per process,
  with a 2 s timeout. A failed read keeps the old snapshot until it ages out. No I/O when the switch is off.
- `ensure_fresh()` is awaited at the two shared chokepoints every purchase door goes through:
  `_prepare_link_selection` and `_create_attempt` (selections, baskets, internal doors and the gateway all call
  these). A sync check after that point sees a snapshot at most ~30 s old.

Wiring (each a union with the env list, which stays):

- `router.pilot_agents()` = `A2A_RAIL_PILOT_AGENT_IDS` ∪ `approved_agents("production")`.
- `agenpaz_eligibility.approved(a)` = (`a` in `AGENPAZ_DYNAMIC_PURCHASE_AGENT_IDS` ∪ `approved_agents("production")`)
  AND `a` in `pilot_agents()`. One approval opens both, as the env lists do today when an agent is on both.
- `_sandbox_link_agents()` = `AGENT_PURCHASE_LINK_PILOT_AGENT_IDS` ∪ `approved_agents("sandbox")`.

**Kill switches.** Global: the existing create dials (`A2A_RAIL_CREATE_ENABLED`, `AGENT_PURCHASE_LINK_PREPARE_ENABLED`)
still close everything. Table only: `AGENT_PURCHASE_ACCESS_READ_ENABLED` off drops every table approval at once and
leaves the env lists. Per agent: Suspend (below) takes effect within 30 s on every instance.

**Suspend vs env list.** An agent on an env list is admitted even if suspended in the table: the env list is the
emergency override, as asked. To stop such an agent, remove it from the env list (as today).

## 3. Periodic job: `jobs/agent_purchase_access_check.py`

APScheduler on the worker (`services/audit_scheduler.py`), cron minute `2,17,47`, `misfire_grace_time` 240,
run deadline 240 s: the latest start is :21 and the latest end :25, never inside :26-:44. Added to the admin
run-now list. Switch `AGENT_PURCHASE_ACCESS_JOB_ENABLED`, off by default; while off, no query. Skips with
`no_table` until 333 is applied.

**Production run.** Portal-owned production agents = an active `auth_memberships` row (`membership_type = 'agent'`)
whose identity is active, joined to `agents`. At most 20 per run, least-recently-checked first, so every agent is
rechecked within an hour at today's counts. Per agent, each check is one row:

| Check | Passes when | Reasons | Producer reused |
|---|---|---|---|
| `agent_active_key` | `agents.is_active` and >= 1 active key | `ok`, `agent_inactive`, `no_live_key` | `routes.agent_account.list_agent_keys(active_only=True)` |
| `issuer_registered` | >= 1 active production issuer whose JWKS reads now with a usable key | `ok`, `no_issuer`, `jwks_unreachable` | `db.agent_identity_issuers.list_issuers_for_agent` + `services.pinned_fetch.fetch(refuse_prod_targets=True)` + `jwks_has_usable_key` (the sandbox's registration read) |
| `sandbox_issuer` | the app's active sandbox link and the sandbox says `issuer_registered` | `ok`, `sandbox_not_set_up`, `no_sandbox_issuer`, `sandbox_unavailable` | `db.sandbox_agent_links.active_link_for_app` + `sandbox_provision_client.readiness_get` (signed, as the portal's readiness page) |
| `sandbox_purchase_completed` | the sandbox says `test_purchase_completed` | `ok`, `sandbox_not_set_up`, `no_completed_purchase`, `sandbox_unavailable` | same call |

Status moves the job may make in production: `not_ready` <-> `ready_for_review` only. It **never** writes
`approved`, and never changes an `approved` or `suspended` row's status: it only refreshes that row's checks, so a
JWKS outage cannot take a live agent down (the purchase-time verifier already refuses a token it cannot verify).
A failing check on a live agent shows on the portal and on the employee list.

**Sandbox run** (`is_sandbox()`, the sandbox worker; job id added to `SANDBOX_SCHEDULER_JOBS` and the switch to the
sandbox guard's allowed switches). Agents = provision-made sandbox agents (`sandbox_agent_owners`). Checks:
`agent_active_key` (sandbox `api_keys`) and `issuer_registered` (active sandbox issuer + fresh pinned JWKS read). All
pass: `approved`, `approved_by = 'auto:sandbox'` (nothing is charged there). A failure moves an auto-approved row back
to `not_ready`. A completed test purchase is not required for sandbox access: it needs URL access first.

Errors: logged by type only; one agent's failure never stops the run; the summary line has counts only.

## 4. Human gate: employee Approve / Suspend

Backend (new `routes/agent_go_live.py`; not under `/employee/agents/`, whose `GET /employee/agents/{agent_id}` would
take `go-live` as an id; behind `AGENT_GO_LIVE_ROUTES_ENABLED`, 404 when off):

- `GET /employee/go-live/agents?status=` list rows with checks, owner app name, checked_at.
- `POST /employee/go-live/agents/{agent_id}/approve`: production only, admins (`ADMIN_ROLES`). Refused 409 `not_ready` unless every check
  passed at a run in the last 24 h. Sets `approved`, `approved_by` = the staff login's email, `approved_at = now()`.
  A WARNING audit line (the existing deactivate pattern).
- `POST /employee/go-live/agents/{agent_id}/suspend`: any staff, from any status. Sets `suspended`, `suspended_by`,
  `suspended_at`. Re-approve is the same Approve action (needs passing checks again).

Employee portal (`pivota-employee-portal`): a "Go live" list on the agents page with the four checks and the two
buttons, each behind a confirm dialog.

## 5. Partner: Go live page

Backend `GET /agents/{agent_id}/go-live` (owner-scoped: `assert_agent_scope_or_owner`, the identity-issuers route's
rule; behind `AGENT_GO_LIVE_ROUTES_ENABLED`). Answer: `status` in `not_ready | in_review | live | paused`
(`suspended` shows as paused, "contact us"), `checked_at`, `next_check_within_minutes`, and the four checks
`{name, passed, reason}`. No row yet: `not_ready`, every check `not_checked_yet`. Reads the table only; never runs a
check, so a page load costs no JWKS fetch and no sandbox call.

Portal (`pivota-agents-portal`): Settings -> Go live. Each check is done / not done with its fix link: keys ->
API keys, `issuer_registered` -> Settings -> Buyer identity, the sandbox checks -> Sandbox. The overall badge reads
Not ready, In review or Live. The docs' "by invitation for approved agents" line becomes "register, finish the
checks, we review".

## Never asked of a partner

`consent_version` (sent per `start_purchase` and recorded as sent), store domains, product URL lists, seller lists.
Nothing in the table or the page has a per-agent seller or store list (open sellers).

## Rollout (each step its own go)

1. Merge + deploy (all three switches off: nothing changes).
2. Apply 333 in production (gated one-off) and in the sandbox.
3. `AGENT_PURCHASE_ACCESS_JOB_ENABLED` + `AGENT_GO_LIVE_ROUTES_ENABLED` on: statuses fill in, the portal shows them,
   no purchase decision changes.
4. Sandbox: `AGENT_PURCHASE_ACCESS_READ_ENABLED` on (sandbox URL access from the table).
5. Production: `AGENT_PURCHASE_ACCESS_READ_ENABLED` on. Today's env-listed agents keep working through the env lists.
   Their removal from the env lists is a later, separate go.

## Chance AI

- Prod `agent_e20b4b3d56563d4f`: the job sees it only if it has an active portal membership. That is unchecked; a
  prod read (its own go) answers it. Without one, it is not listed on the portal and gets no row.
- Sandbox `agent_183de83f1760ff93` was made by hand: no `sandbox_agent_owners` row, no link. Recommended: Chance
  presses "Get started" on the portal's Sandbox page, which makes a portal-owned sandbox agent and link, then
  registers its sandbox issuer there. Adopting the hand-made agent instead needs a write to both DBs (its own go).

## Out of scope / follow-ups

- A "Check now" button (an owner-triggered run for one agent, rate-limited).
- Retiring the three env lists once every live agent is approved in the table.

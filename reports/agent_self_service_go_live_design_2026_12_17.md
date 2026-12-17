# Partner agent self-service go-live: design, rev 3 (2026-12-17)

Peng (12-17): partners self-serve from the developer portal. We do not ask them for information that already passes
through our system. A periodic process moves an agent along after it registers and shows where it stands on the
portal. Adding an agent must not need an env change and a new revision.

**Rev 2 (Peng, controller session, 12-17).** These replace rev 1's human gate:
- **No hand approval.** Agents are reviewed and approved automatically; staff keep Suspend only.
- **No catalog limit.** One approval opens both the pilot list and the dynamic any-store-URL grant.
- **Three safeguards.**
  - An accountable owner who has accepted the partner terms.
  - Starter caps enforced at create.
  - Auto-suspend on signals, with a notice to Peng.

Every per-purchase safety rule stays on every purchase:
- seller exclusions;
- rail blocks;
- merchant-disabled;
- host safety;
- run-condition blocks;
- the buyer's own passkey or wallet sign-in.

An approved agent can never spend a buyer's money on its own.

Rev 2 also answers the controller's review conditions: an events table, suspend semantics, a bounded refresh, and the
env-list conflict shown to staff.

**Rev 3 (controller's rev-2 ACK, and Peng's go "yes, build it with a placeholder version", 12-17):**
- Excluded-seller attempts suspend only at >= 10 AND >= 50% of the agent's rows (section 5). Every signal's notice
  names the signal and its counts.
- Caps are per agent across all its buyers; section 4 says how a refusal reaches the agent, and what the gateway
  still lacks.
- **The partner-terms step is built here, in this PR and in migration 333** (section 3a), with a placeholder version
  that never satisfies production.

## Today (main b710716f4)

| Gate | Where | Read |
|---|---|---|
| A2A rail pilot list | `services/payment_orchestration/router.py` `pilot_agents()` | `A2A_RAIL_PILOT_AGENT_IDS`, sync, per call |
| Dynamic AgenPaz list | `services/payment_orchestration/agenpaz_eligibility.py` `approved()` | `AGENPAZ_DYNAMIC_PURCHASE_AGENT_IDS` AND the pilot list |
| Sandbox URL-purchase list | `routes/agent_commerce_purchases.py` `_sandbox_link_agents()` | `AGENT_PURCHASE_LINK_PILOT_AGENT_IDS` (sandbox only) |

Issuers are already self-service: production `PUT /agents/{id}/identity-issuers`; sandbox
`PUT /agents/me/sandbox/{prod_agent_id}/issuers` and `GET .../readiness`.

## 1. Tables: migration 333 (hand-applied, one part, one transaction)

333 is the next free number on main and on every ref. 332 is the order write-back (f59298a74, unpushed). The
hand-applied count is re-bumped at merge (332, be#3141 and VIC PR4 all touch it).

Four new tables, plus one function and two triggers. They take no lock on an existing table. Names are
schema-qualified; `search_path = pg_catalog, pg_temp`. A shape check after each CREATE raises on any other shape.
Rerunning changes nothing; the trigger is created only when missing.

**`public.agent_purchase_access`**: one row per (agent, environment).

| Column | Notes |
|---|---|
| `agent_id` varchar(50), `environment` varchar(16) | PK; environment CHECK in (`production`, `sandbox`) |
| `status` varchar(20) | CHECK in (`not_ready`, `approved`, `suspended`) |
| `checked_at` | the job's last full check |
| `approved_by` / `approved_at` | **CHECK: only `auto:checks` in production and `auto:sandbox` in the sandbox.** No other approver can be written. |
| `suspended_by` / `suspended_at` / `suspend_reason` | by = `auto:signals` or the staff login. Reason CHECK in (`staff`, `refusal_spike`, `outcome_unknown_spike`, `excluded_seller_attempts`, `dispute`). All three are required when suspended. |
| `caps_lifted_at` | NULL while the starter caps apply |
| `notified_event_id` bigint | the last history row whose notice was sent (an outbox cursor) |
| `created_at` / `updated_at` | |

**`public.agent_purchase_access_checks`**: one row per check (FK to the parent, ON DELETE CASCADE).
- `check_name` is one of the five checks in section 3.
- `reason` is a code from a CHECKed list, never free text or a value.
- `passed = (reason = 'ok')`.

**`public.agent_purchase_access_events`**: **append-only history.**

| Column | Notes |
|---|---|
| `event_id` | bigint identity PK |
| `agent_id`, `environment` | |
| `event` | CHECK in (`approved`, `unapproved`, `suspended`, `suspension_lifted`, `caps_lifted`) |
| `actor` | `auto:checks`, `auto:sandbox`, `auto:signals` or the staff login |
| `reason` | a CHECKed code (`terms_changed` added in rev 3) |
| `detail` varchar(120) | a signal's counts as `name=n` pairs (`rows=20 refused=12 unknown=0 excluded=0`); NULL otherwise. Format checked by the writer. |
| `at` | |

- Written in the **same transaction** as the status change, which is a conditional UPDATE ... RETURNING. A change
  that did not happen writes no event.
- A statement trigger refuses UPDATE, DELETE and TRUNCATE (the 296 audit pattern).
- No FK: the history outlives its row.

**`public.agent_terms_acceptances`**: **append-only partner-terms acceptances** (rev 3).

| Column | Notes |
|---|---|
| `acceptance_id` | bigint identity PK |
| `agent_id` | |
| `identity_id` varchar(64) | the accepting portal identity (`auth_identities.identity_id`, the login token's claim), never an email |
| `terms_version` varchar(64) | |
| `text_sha256` varchar(64) | SHA-256 of the exact text the page showed; CHECK length 64 |
| `accepted_at` | |

- The same statement trigger (one shared function, `agent_purchase_access_append_only()`, naming its table) refuses
  UPDATE, DELETE and TRUNCATE.

No buyer data, URLs, key material, or store, seller or product lists.

**Migration checks:**
- Reap staging-preflight registry lines for all four tables.
- A pg_dump/pg_restore check (whole database, so the function comes too): rows, the detail and both triggers
  survive.

**Down file:** one DO statement. It refuses outside READ COMMITTED, locks all four tables, and refuses while the
history or the acceptances hold any row. Statuses and checks are recomputed by the job; the history and who accepted
which terms cannot be read again.

## 2. Readers: env lists stay as an emergency override

`services/payment_orchestration/purchase_access.py` keeps a **per-process snapshot**: agent → "starter caps apply".
- `approved_agents(env)` is sync. It is empty when `AGENT_PURCHASE_ACCESS_READ_ENABLED` is off, when `env` is not
  this process's environment, or when the snapshot is older than **120 s** (fail closed to the env lists).
- `starter(agent_id)` is sync.

**Bounded refresh** (controller condition 5):
- `await ensure_fresh()` starts **one background refresh** per process when the snapshot is older than 30 s.
- The read runs in a transaction with `SET LOCAL statement_timeout = '1500'`, so the server cancels it. It is never
  cancelled from the client side, which would poison a pooled connection (see `db/database.py`).
- A request with a usable snapshot never waits.
- A request with none waits at most 2 s, through `asyncio.shield`, then carries on with the env lists alone.
- A failed refresh keeps the previous snapshot until it is 120 s old.
- `ensure_fresh` is a router dependency of the purchase, selection and basket routers, and is awaited at
  `_prepare_link_selection` and `_create_attempt`.

**Wiring.** Each gate is a union with the env list, which stays:
- `pilot_agents()` = `A2A_RAIL_PILOT_AGENT_IDS` ∪ table.
- `agenpaz.approved(a)` = (`AGENPAZ_DYNAMIC_PURCHASE_AGENT_IDS` ∪ table) ∧ `a ∈ pilot_agents()`.
- `_sandbox_link_agents()` = `AGENT_PURCHASE_LINK_PILOT_AGENT_IDS` ∪ sandbox table.

So **one approval opens both** the pilot list and the dynamic grant (Peng: no catalog limit).

**Kill switches:**
- The existing create dials still close everything.
- `AGENT_PURCHASE_ACCESS_READ_ENABLED` off drops every table approval at once.
- Per agent, Suspend applies within about 30 s.

## 3. Periodic job: `jobs/agent_purchase_access_check.py`

**Schedule.** Worker cron at minute `2,17,47`, with grace 240 s and a deadline of 240 s, so it never runs in the
:26–:44 DDL window. It is on the run-now list and the sandbox allowlist. Switch: `AGENT_PURCHASE_ACCESS_JOB_ENABLED`
(off). It skips with `no_table` until 333 is applied.

**Production checks.** Candidates are portal-owned agents: an active `auth_memberships` row of type `agent` with an
active identity. At most 20 per run, least-recently-checked first. Each run makes these checks:

| Check | Passes when | Reasons |
|---|---|---|
| `agent_active_key` | agent active with a live key | `ok`, `agent_missing`, `agent_inactive`, `no_live_key` |
| `issuer_registered` | active prod issuer whose JWKS the purchase-time fetch reads now, with a usable key | `ok`, `no_issuer`, `jwks_unreachable` |
| `sandbox_issuer` | linked sandbox agent has an issuer (signed `readiness_get`) | `ok`, `sandbox_not_set_up`, `no_sandbox_issuer`, `sandbox_unavailable` |
| `sandbox_purchase_completed` | the sandbox says a test purchase completed | `ok`, `sandbox_not_set_up`, `no_completed_purchase`, `sandbox_unavailable` |
| `owner_terms_accepted` | a current portal owner accepted exactly the terms in force (version AND text hash) | `ok`, `terms_placeholder`, `terms_not_accepted` |

**Status moves:**
- All five checks pass on a `not_ready` row: **approved by `auto:checks`**, with an `approved` event.
- An approved production row whose checks later fail **keeps its status**. A JWKS outage must not take a live agent
  down, and the purchase-time verifier already refuses a token it cannot verify. The failure shows on the portal and
  on the staff list. A suspended row keeps its status; its checks are refreshed.
- **One exception (rev 3):** a failing terms check (`terms_placeholder` or `terms_not_accepted`, e.g. after a version
  bump) takes an approved production agent back to `not_ready`, with an `unapproved` / `terms_changed` event and a
  notice. Its caps lift is kept: its order record has not changed.

**Sandbox.** Candidates are provision-made sandbox agents. Checks are `agent_active_key` and `issuer_registered`. All
passing means approved by `auto:sandbox`; a failure takes it back to `not_ready` (`unapproved` event). Terms are not
required there: nothing is charged.

### 3a. Partner terms (built, rev 3; placeholder until Peng supplies the text)

- **Version and text:** `services/agent_partner_terms.py`. `AGENT_PARTNER_TERMS_VERSION` (default
  `placeholder-2026-12-17`) names a version; its exact text lives in that file's `TEXTS`. A change of text is a new
  version, never an edit in place. A version with no text there is not offered (the routes answer 503
  `terms_unavailable`, the check `terms_placeholder`).
- **A placeholder never satisfies production.** Any version starting `placeholder-` makes the check answer
  `terms_placeholder`, even when accepted. Accepting it is still recorded, so the flow can be tried end to end. The
  sandbox has no terms check (nothing is charged there).
- **What counts:** the newest acceptance of exactly the version AND text hash in force, by an identity that is a
  current owner (active `agent` membership, active identity). A new version, edited text, or an owner who lost the
  agent: `terms_not_accepted`.
- **Routes** (`routes/agent_go_live.py`, behind the same switch):
  - `GET /agents/{id}/go-live/terms`: the version, the full text (shown in-page, no outside link), its SHA-256,
    `placeholder`, `accepted_at` for the version in force, `can_accept`. Owner or staff.
  - `POST /agents/{id}/go-live/terms` `{terms_version, text_sha256}`: the agent's own login only (no staff role
    passes), and its `identity_id` must be a current owner (403 `owner_only`). A version or hash that is not the
    one in force is 409 `terms_changed` (the page reloads). Records the identity, version, hash and time.
- **Real terms:** Peng supplies the text and version; they are added to `TEXTS`, then the env is set. Every approved
  production agent then drops to `not_ready` until its owner accepts them.

### Gap named, not invented

**"Verified owner".** Agent-portal accounts sign up with a password; no email-verification record exists. Today
"accountable" means an active portal identity with an active agent membership. The terms step can carry an emailed
confirm link if Peng wants email proof.

## 4. Starter caps, enforced at create

`services/payment_orchestration/starter_caps.py`. The check runs in `_create_attempt_scoped` at the first point that
sees **new attempts only**: after the replay branches, after `expected_unit_price_minor` is required, and before the
router and any write. So a replay is never capped.

**Who is capped:** an agent approved in the table whose `caps_lifted_at` is NULL. An agent on an env list is
admitted by the override and **is not capped**. **The caps are per agent across all its buyers**, not per buyer:
they bound what one newly approved partner can open in a day.

**What is counted.** The agent's own rows created since 00:00 UTC in `a2a_rail_purchases`, `shop_pay_purchases`
(when present) and `reap_agentic_purchases`, excluding states `failed`, `refused` and `expired`:
- the **order count**;
- **spend**: `our_price_minor * quantity` summed in the attempt's own currency, plus this attempt's
  `expected_unit_price_minor * quantity`.

**Refusal:** `agent_daily_limit_reached` (HTTP 429), with no other detail. Nothing is opened, no buyer is charged,
and a retry of the same key is refused again the same day.

**How it reaches the buyer.** The backend answers `{"detail": {"error": "agent_daily_limit_reached"}}` in the app's
error envelope (`error.code` `RATE_LIMIT_EXCEEDED`). **The gateway does not name it yet:** its create client
(`PIVOTA-Agent` `src/services/agentPurchaseCreateClient.js`, `CREATE_REFUSALS`) lists 400/409 refusals only, so a
429 is classed `unavailable` (code `agent_daily_limit_reached`, http 429): the agent learns the purchase did not
open but not why. A small gateway change is needed **before the prod read switch goes on** (rollout step 5): add
`agent_daily_limit_reached: 429` to `CREATE_REFUSALS`, and have `start_purchase` answer the agent with that code and
this wording to pass to the buyer: "This purchase can't be placed right now: the shopping assistant has reached its
daily purchase limit. Nothing was charged. Try again tomorrow, or buy directly from the store." (Not traced
further: the exact MCP field the gateway puts it in is the gateway PR's to state.)

**Defaults** (Peng can change them):

| Setting | Default |
|---|---|
| `AGENT_STARTER_CAPS_ORDERS_PER_DAY` | 10 |
| `AGENT_STARTER_CAPS_SPEND_PER_DAY` | `USD:50000,CAD:70000,SGD:70000,AUD:75000` (about USD 500 a day, in minor units) |
| `AGENT_STARTER_CAPS_LIFT_AFTER_CLEAN_ORDERS` | 20 |

- The format is the same as `A2A_RAIL_MAX_TOTAL_MINOR`.
- A currency with no entry is refused for a starter agent (fail closed), the same rule as that setting.

**Lift.** The job lifts the caps (`caps_lifted` event, with a notice) once the agent has that many `completed`
purchases since its approval and no open suspension.

**Overshoot.** Two creates racing can both pass the count, because the purchase row is written later in another
transaction. The overshoot is bounded by the agent's concurrent in-flight creates; this is accepted and stated. The
per-purchase `A2A_RAIL_MAX_TOTAL_MINOR` cap still applies to each one.

**Direct Reap.** `POST /agent/v2/commerce/reap/purchases` does not pass through `_create_attempt_scoped`. Table
approval does not open Reap, which keeps its own enrollment, so it is out of scope.

## 5. Auto-suspend on signals (the same job, production)

Each run reads every approved production agent's rows from the last 24 h, and created since its current approval,
across the three rail tables (rows from before a lifted suspension never suspend it again). One query per table is
grouped by agent, at most once per run. The first signal found suspends the agent: `auto:signals` with the
signal as the reason, its counts in the event's `detail`, plus an event and a notice that names the signal and the
counts.

| Signal | Rule (defaults) | Source |
|---|---|---|
| `outcome_unknown_spike` | >= 3 rows whose `last_error_code` is an unknown outcome | a2a: `outcome_unknown:%`, `vic_order_outcome_unknown`, `money_result_seen`; shop_pay: `complete_outcome_unknown`, `create_outcome_unknown`; reap: `checkout_unresolvable:%` |
| `excluded_seller_attempts` | >= 10 rows refused or failed with `seller_excluded`, AND >= 50% of the agent's rows in the window (rev 3: buyers paste links to excluded sellers all the time; only a pattern is the agent's doing) | a2a / reap `refusal_reason` or `last_error_code` |
| `refusal_spike` | >= 10 rows `refused` or `failed`, and >= 50% of the agent's rows in the window | all three |
| `dispute` | not computed | **gap**: no dispute or chargeback is linked to an agent purchase today (`dispute_records` has no agent or purchase id). The reason code is reserved. |

**Gap:** create-time refusals, excluded-seller ones included, write nothing per agent today. Only worker-side refusals
are counted. A per-agent refusal counter is a follow-up.

## 6. Suspend semantics (controller condition 4)

- Suspension, by staff or signals, removes the agent from the snapshot. **New creates refuse within about 30 s** on
  every instance. A selection or basket refuses at its next gate.
- **Open purchases finish or expire as today.** The A2A worker re-checks seller exclusions and run conditions before
  each send, never the agent lists (`a2a_rail_worker._seller_cause` / `_run_condition_unmet`). The buyer's passkey is
  still required for any charge. A test covers both halves.
- An agent **on an env list is still admitted when suspended**, because the env list is the override. The staff list
  shows `on_env_list` as a conflict: "this suspension does not stop it; remove it from the env list".

## 7. Notices to Peng

Channel: **the ops webhook that already receives new-agent registrations**, `AGENT_REGISTRATION_NOTIFY_WEBHOOK_URL`
(Slack incoming-webhook compatible, `services/agent_registration_notify.py`). `AGENT_GO_LIVE_NOTIFY_WEBHOOK_URL`
overrides it when set.

- The job sends every history row past the row's `notified_event_id`, oldest first, then advances the cursor. A
  failed send is retried at the next run (outbox).
- The text names the agent (name and id), the event, the actor kind (`auto:*` or "staff", never an email) and the
  reason code. A signal's notice adds which signal fired and its counts: "... suspended · by auto:signals · reason
  excluded_seller_attempts · last 24 h: rows=20 refused=10 unknown=0 excluded=10".
- A terms version bump's `unapproved` / `terms_changed` events are notices too.
- Unset means no notice; the history still holds every row.

## 8. Staff and partner surfaces

Backend `routes/agent_go_live.py`, behind `AGENT_GO_LIVE_ROUTES_ENABLED` (404 when off; 503 before 333):

- `GET /employee/go-live/agents?status=` (any staff): rows with checks, suspension reason, caps state,
  `on_env_list`, and the five newest history rows.
- `POST /employee/go-live/agents/{id}/suspend` (any staff, from any status).
- `POST /employee/go-live/agents/{id}/lift-suspension` (admins). The row goes back to `not_ready` with approval and
  caps lift cleared; the job's next run approves it again only if every check passes. **This is not an approval**,
  and without it a suspension could only be undone by a database write.
- No Approve route exists.

Partner: `GET /agents/{id}/go-live` (owner-scoped). It returns:
- status `not_ready` / `live` / `paused`;
- each check with its fix link (API keys, Buyer identity, Sandbox, Partner terms);
- `starter_limits` while the caps apply.

Partner terms: `GET` / `POST /agents/{id}/go-live/terms` (section 3a).

Portals: the agents portal `/go-live` page, with an "Accept partner terms" step showing the text in-page, and the
employee portal "Go-live" page, **Suspend + Lift only**, with the env-list conflict, the history and each signal's
counts.

## Never asked of a partner

`consent_version` (sent per `start_purchase`), store domains, product URL lists, seller lists.

## Rollout (each step its own go in the controller)

1. Merge and deploy; every switch is off.
2. Apply 333 in the sandbox, then prod.
3. Sandbox: job and routes on, then read on (URL access from the table).
4. Prod: job and routes on. Statuses fill in; owners can accept the terms page, but no production agent is approved
   while the version is the placeholder.
5. Peng supplies the real terms (text + version; a small PR adds them to `TEXTS`, then the env is set). The gateway
   change for `agent_daily_limit_reached` (section 4) is deployed. The notice webhook is checked. Then prod read on.
6. Later: retire the env lists.

## Chance AI

- Prod `agent_e20b4b3d56563d4f`: the job sees it only with an active portal membership. The controller's read
  answers that.
- Sandbox `agent_183de83f1760ff93` was made by hand and has no owner row. Chance presses "Get started" on the
  portal's Sandbox page to get a portal-owned sandbox agent and link, or adopting the hand-made one gets its own go.

## Follow-ups (not built)

- The gateway's `agent_daily_limit_reached` mapping and wording (section 4), before prod read on.
- The real partner-terms text and version (Peng).
- A per-agent create-refusal counter (section 5 gap).
- Linking disputes to agent purchases.
- A "Check now" button.
- Retiring the env lists.

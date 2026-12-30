"""APScheduler instance + lifecycle for the auto-re-audit cron.

Started in main.startup_event, stopped in main.shutdown_event. The
scheduler runs in-process (not a separate worker) — fine at current
scale. If the audit pipeline ever needs to outlive the API process or
scale horizontally, swap to arq / celery / Redis-backed scheduler.

Job registration happens at start-up time. Currently registers:
- `daily_audit_check` — fires at 03:00 UTC daily, calls
  jobs/scheduled_audit_job.run_scheduled_audits which queries
  catalog_merchants for due re-audits.
- `audit_run_worker_tick` — fires every 10 seconds, calls
  services/audit_run_worker.run_audit_worker_tick which drains
  STAGE_QUEUED rows from merchant_audit_runs (P2.2).
- `audit_run_lease_reaper` — fires every 60 seconds, calls
  services/audit_run_worker.run_stale_lease_reaper_tick to
  release expired worker leases as a backstop.
- `executor_run_worker_tick` — fires every 5 seconds, calls
  services/executor_run_worker.run_executor_worker_tick which
  drains STAGE_QUEUED rows from executor_runs (P3.2). Faster
  cadence than audit_run_worker because executor agents are
  individual short-lived actions, not multi-minute audits.
- `executor_run_lease_reaper` — fires every 60 seconds, calls
  services/executor_run_worker.run_executor_lease_reaper_tick.
- `verification_run_worker_tick` — fires every 30 seconds, calls
  services/verification_run_worker.run_verification_worker_tick
  which drains pending verification_runs rows (P5.2). Slower
  cadence than executor worker because verifiers are not latency-
  critical.
- `verification_run_lease_reaper` — fires every 60 seconds.
- `external_seed_catalog_materialization` — fires every 15 minutes,
  materializes newly crawled external_product_seeds into guarded catalog
  mirrors without public-serving promotion.
- `settlement_file_generate` — in-process monthly day-5 UTC cron,
  generates prior-month partner settlement files from snapshots.
- `settlement_file_transfer` — in-process monthly day-10 UTC cron,
  transfers prior-month pending settlement files through Stripe Connect.
  DORMANT unless SETTLEMENT_FILE_TRANSFER_ENABLED is literally 'true' (O-05);
  T7/T8 (paused) likewise need INVOICE_GENERATION_MONTHLY_ENABLED /
  PARTNER_SETTLEMENT_MONTHLY_ENABLED to do anything once resumed.
- `store_lifecycle_reconciliation` — hourly at :17, probes connected stores
  upstream (Shopify shop.json / Wix products query) and disconnects the ones
  the platform no longer recognises, then re-derives
  catalog_merchants.status from merchant_stores (issue #1648).
- `catalog_import_drain_tick` — every 30 seconds, claims and runs one ready
  Shopify row from platform_import_tasks (merchant "Sync products"). Paired with
  `catalog_import_stale_reaper` every 5 minutes, which returns `running` rows
  abandoned by a revision swap to the queue. The drain is ON by default;
  CATALOG_IMPORT_DRAIN_ENABLED=false stops it (scheduler lane only — the Sync
  endpoint's BackgroundTask does not consult it). The reaper is NOT gated on
  that flag, so pulling the switch mid-run does not strand the in-flight row.
- `catalog_sync_drain_tick` — every 30 seconds, claims and runs one pending
  catalog_sync_jobs row (the catalog ingest behind merchant "Sync products",
  the Shopify catalog webhook and /v1/catalog/sync/jobs), which a request
  handler enqueued. Paired with `catalog_sync_stale_reaper` every 5 minutes.
  CATALOG_SYNC_DRAIN_ENABLED=false stops the drain (not the reaper).
- `cafe24_reconciliation` — every 15 minutes, replays Cafe24 webhook and
  Data Bridge logs for a bounded least-recently-run store batch. It is dormant
  unless CAFE24_RECONCILIATION_ENABLED is explicitly enabled.
- `a2a_rail_purchase_poll` — every A2A_RAIL_POLL_INTERVAL_SECONDS (default 20): advance A2A token
  rail purchases one step each (jobs/a2a_rail_purchase_poll). Dormant unless A2A_RAIL_WORKER_ENABLED
  and the rail client is configured. With A2A_RAIL_FAST_STEPS_ENABLED (default off) a run looks for due
  purchases about once a second until the next run takes over, and steps several side by side.
- `shop_pay_rail_purchase_poll` — every SHOP_PAY_RAIL_POLL_INTERVAL_SECONDS (default 20): advance Shop Pay
  rail purchases one step each (jobs/shop_pay_rail_purchase_poll). Dormant unless SHOP_PAY_RAIL_WORKER_ENABLED
  and the buyer-token key ring opens; its complete_checkout has its own flag (SHOP_PAY_COMPLETE_ENABLED).
- `a2a_rail_contact_purge` — cron at :03/:18/:33/:48: delete the buyer's email and address from A2A
  purchases opened more than 71 h ago (jobs/a2a_rail_contact_purge), whatever the rail's own dials.
  On by default; A2A_RAIL_CONTACT_PURGE_DISABLED is its kill switch. Each run also spends the request
  fingerprint of purchase keys (both rails) past 71 h whose purchase is terminal or never opened
  (db/purchase_key_retention), once PURCHASE_KEY_HASH_SPEND_ENABLED is on (off by default).
- `login_otp_purge` — cron at :07/:22/:37/:52: delete email login codes that expired more than 70
  minutes ago (jobs/login_otp_purge). On by default; LOGIN_OTP_PURGE_DISABLED is its off switch.
- `vic_recovery` — cron every 5 minutes outside :26-:44 (:01/:06/:11/:16/:46/:51/:56, so even a late :16 run ends
  before the DDL window): READ the reusable-Visa operations whose answer was lost, with no buyer present
  (jobs/vic_recovery). Off by default: AGENPAS_VIC_RECOVERY_ENABLED=1 turns it on.
- `agent_product_selection_purge` — cron at :06/:21/:51/:56 (outside the :26-:44 DDL window): clear product-selection snapshots and delete selections
  that never opened a purchase, 72 h after expiry (jobs/agent_product_selection_purge); skips while migration 325's
  table is absent. On by default; AGENT_PRODUCT_SELECTION_PURGE_DISABLED is its off switch.
- `agent_purchase_access_check` — cron at :02/:17/:47 (a run ends by :25, outside the :26-:44 DDL window): check
  where each portal-owned partner agent stands on purchase access and record it (migration 333,
  jobs/agent_purchase_access_check). Production: an agent passing all five checks (the owner's acceptance of the
  partner terms in force among them) is approved automatically (`auto:checks`); the job also suspends on signals,
  lifts starter caps and sends notices. Sandbox: a ready agent is approved for URL purchases. Off by default
  (AGENT_PURCHASE_ACCESS_JOB_ENABLED); skips while 333 is absent.
- `agent_product_basket_place` — every minute: move approved baskets' stores through their purchases (ADR-035 D7,
  jobs/agent_product_basket_place). No placer exists yet, so it only expires stores whose approval window ran out.
  Inert until migration 327 is applied and while AGENT_PRODUCT_BASKET_ENABLED is off (read inside the job);
  AGENT_PRODUCT_BASKET_PLACE_DISABLED is the off switch.
- `agent_product_basket_purge` — cron at :13/:43: clear basket snapshots and delete never-approved baskets
  72 h after expiry (jobs/agent_product_basket_purge). Inert until migration 327 is applied; on by
  default; AGENT_PRODUCT_BASKET_PURGE_DISABLED is its off switch.
- `agent_purchase_events` — every AGENT_PURCHASE_EVENTS_INTERVAL_SECONDS (default 30):
  detect purchase.* webhook events from the agent_purchases ledger and hand them to the agent
  webhook sender. Dormant unless AGENT_PURCHASE_WEBHOOKS_ENABLED and AGENT_PURCHASE_LEDGER_ENABLED.
- `reap_agentic_purchase_poll` — every REAP_AGENTIC_POLL_INTERVAL_SECONDS
  (default 30), drives jobs/reap_agentic_purchase_poll: requeue stale claims,
  expire overdue purchases (the PII deadline), fail attempt-exhausted ones, then
  claim due rows and take ONE state-machine step on each. Dormant unless
  REAP_AGENTIC_ENABLED is set AND the Reap client is configured — the gate is
  inside the job, so registering it here is inert.
- `merchant_purchasability_sweep` is deliberately NOT registered here (it was until
  2026-09-27). It renders merchant checkouts, and every job in this module runs
  on the `worker`, whose egress is the default NAT — the address payment
  partners allowlist; and an interval job here restarts its clock on every
  worker deploy, which with ~hourly merges starved it (one report in four hours
  measured on 2026-09-27). It is a Cloud Run Job on the crawl subnet instead:
  infra/gcp/setup_merchant_purchasability_sweep_job.sh. Do not add it back.

Best-effort: scheduler init failure logs a warning but does not crash
the API. The audit endpoints still work; only the cron is degraded.

Every job registered here goes through `_add_job`, which wraps it with
services.scheduler_job_runner.wrap_job: each run executes in a fresh
contextvars.Context (its own `databases` Connection — on databases 0.7.0 all
jobs otherwise SHARE the Connection this startup context created, the root
cause of the #1754 all-jobs wedge) and is bounded by `_JOB_RUN_DEADLINES`.
Per-run state is on /__scheduler_health (`runs`, `stalled`); an operator can
force a run with POST /admin/scheduler/jobs/{id}/run-now.

SCHEDULER_JOB_ALLOWLIST (services/scheduler_job_allowlist.py) narrows a worker to
the job ids it names; unset or empty it filters nothing. Skipped ids are
reported on /__scheduler_health. Runbook: docs/runbooks/scheduler_job_allowlist.md.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from typing import Dict, Optional

from config.platform import is_deployed, platform_env, service_name
from services.worker_flag import worker_flag_override  # the one AUDIT_WORKER_ENABLED parser

logger = logging.getLogger(__name__)


_SCHEDULER = None  # type: Optional[object]

# Boot diagnostics surfaced by /__scheduler_health. APScheduler's `running`
# property is `state != STOPPED`, which is TRUE even when PAUSED — so a paused
# scheduler (every job next_run_time=None, nothing fires) reports "running:True"
# and looks healthy. These capture the REAL state + any boot exception so the
# silent-stall class (all 26 jobs next_run=None, 2026-07) is visible without
# log-spelunking on Railway (where INFO logs are filtered).
_BOOT_ERROR = None  # type: Optional[str]
_BOOT_DIAG = None   # type: Optional[dict]

_STATE_NAMES = {0: "STOPPED", 1: "RUNNING", 2: "PAUSED"}

# Per-job RUN DEADLINE (seconds) — issue #1754. Every job registered through
# `_add_job` runs isolated (fresh contextvars.Context => its own `databases`
# Connection, see services/scheduler_job_runner.py) AND bounded by this
# deadline: on expiry the run is cancelled/abandoned so the job's next tick can
# proceed instead of `max_instances=1` skipping it forever. Values are backstops
# against a WEDGE (an await that never returns), not performance budgets — each
# is set well above the job's worst legitimate runtime. A job missing from this
# table gets `_DEFAULT_RUN_DEADLINE_SECONDS` and a boot warning;
# tests/test_scheduler_job_isolation.py fails if a registered job lacks an
# explicit entry, so nobody inherits the default by accident.
_DEFAULT_RUN_DEADLINE_SECONDS = 3600.0
_JOB_RUN_DEADLINES = {
    "official_domain_liveness": 180,
    # daily / weekly crons: heavy sweeps. daily_audit_check runs LLM audits
    # INLINE (gather of 3, each routinely >15 min): 4h.
    "daily_audit_check": 14400,
    "worker_deal_retention": 600,
    "nightly_index_health": 7200,
    # Mostly a one-read no-op; when it does re-run the job it is the same ~5 min
    # run as nightly_index_health, so the same backstop.
    "nightly_index_health_catch_up": 7200,
    "outcome_aggregation_daily": 7200,
    "catalog_invariant_sweep": 7200,
    "identity_reconcile_sweep": 7200,
    "gmv_aggregation_daily": 3600,
    "agent_share_accrual_daily": 3600,
    "cps_commission_accrual_daily": 3600,
    "gmv_invoice_credit_daily": 3600,
    "audit_stability_canary": 1800,
    # 6-hourly catalog sweeps (bounded per run, stalest-first)
    "pdp_scope_backfill": 7200,
    "catalog_row_trust_backfill": 7200,
    # hourly CRAWL_FRESH decay recheck (bounded; under the next run's start)
    "catalog_row_trust_crawl_fresh_recheck": 1800,
    "agent_pdp_view_reconcile": 7200,
    "pdp_will_render_reconcile": 7200,
    # monthly money crons (external calls, must never wedge silently)
    "invoice_generation_monthly": 3600,
    "partner_settlement_monthly": 3600,
    "settlement_file_generate": 3600,
    "settlement_file_transfer": 3600,
    # hourly-ish
    "store_lifecycle_reconciliation": 1800,
    "cafe24_reconciliation": 900,
    "audit_health_tick": 600,
    "catalog_onboard_queue_drain": 1500,
    # hourly; a few hundred job rows plus one evidence read, then at most MAX_PER_RUN inserts
    "retailer_ingest_weekly_reenqueue": 900,
    "external_conversion_poll": 600,
    "external_seed_catalog_materialization": 600,
    # Orphan card revocation: up to AGENT_CARD_REVOCATION_BATCH (100) orphans per run, each one
    # a serial issuer call.
    #
    # THE ADAPTER'S `timeout=15.0` IS NOT A 15s BUDGET PER CALL. httpx spreads a bare float
    # across connect, read, write AND pool as 15s EACH, so one revoke can legitimately take
    # ~60s before it gives up — 100 of them is up to ~6000s, well past this deadline, not the
    # 1500s the arithmetic here used to claim. That is fine and is what the deadline is FOR:
    # 1800s cuts a wedged run well inside the hourly cadence so it cannot overlap the next one,
    # and rule 2 of the sweep makes the cut harmless — retry is unbounded by design, so the
    # orphans a cut run did not reach are simply the head of the next run's oldest-first queue.
    # What the deadline must not be read as is a guarantee that a full batch completes; only a
    # smaller AGENT_CARD_REVOCATION_BATCH, or a real total-timeout on the adapter, would buy
    # that. Idle runs are a single indexed query.
    "agent_card_revocation_sweep": 1800,
    # queue drainers: MAX_RUNS_PER_TICK runs each, serial. Audits routinely
    # run >15 min each (a cut run loses its LLM spend and re-runs after the
    # 15-min lease expires) so 3 get 2h; executor agents (sitemap fetch, GSC
    # submit for large catalogs) can be slow and side-effecting, 30 min. The
    # quality backfill walks an UNCAPPED catalog; its tick requeues the row on
    # cancel (db.product_quality_backfill_jobs.requeue_quality_backfill_job)
    # so a cut run resumes rather than stranding the merchant.
    "audit_run_worker_tick": 7200,
    "executor_run_worker_tick": 1800,
    "verification_run_worker_tick": 300,
    "quality_backfill_drain_tick": 3600,
    # Platform catalog import (Shopify Admin pagination): bounded per run by
    # SHOPIFY_MAX_RUNTIME_SECONDS (default 600) plus upsert time for up to
    # SHOPIFY_MAX_PRODUCTS_PER_RUN rows. 30 min is well above that; a cut run
    # shields a `retry_scheduled` write on CancelledError, so it resumes on a
    # later tick rather than stranding the merchant.
    #
    # This deadline is deliberately LONGER than STALE_RUNNING_AFTER_SECONDS
    # (900), which looks inverted — the reaper would appear able to requeue a run
    # the scheduler still permits. It cannot: the import heartbeats
    # `updated_at` after every page, so the reaper's window is measured from the
    # last page and never elapses while a run is making progress. The heartbeat
    # is what reconciles the two numbers; see db/platform_import_tasks.py.
    "catalog_import_drain_tick": 1800,
    # Catalog sync drain (catalog_sync_jobs): ONE job per tick — an optional
    # Shopify re-pull (force_refresh: webhook, admin reconcile) and then an
    # ingest of the merchant's products_cache into the catalog tree. Production
    # runs so far took ~1s on small catalogs; the bound here is the quality
    # backfill's, the same order of work. A cut run requeues its own row on
    # CancelledError (services.catalog_sync_service.requeue_catalog_sync_job),
    # and a job still unfinished CATALOG_SYNC_GIVE_UP_AFTER_SECONDS after it was
    # created is failed instead of re-run forever.
    #
    # The stale reaper's window (services.catalog_sync_drain.
    # DEFAULT_STALE_AFTER_SECONDS, 7200) is measured from the claim with NO
    # heartbeat, so it must exceed this deadline plus the cancel grace, or the
    # reaper would requeue a run the scheduler still permits and a second
    # runner would ingest the same merchant concurrently. Raise this and that
    # must move with it; tests/services/test_catalog_sync_drain.py pins it.
    "catalog_sync_drain_tick": 3600,
    # DB-only reapers (60s / 5min cadence)
    "audit_run_lease_reaper": 120,
    "audit_run_abandoned_reaper": 120,
    "executor_run_lease_reaper": 120,
    "verification_run_lease_reaper": 120,
    "metering_expire_reservations": 120,
    "stamp_attribution_reaper": 120,
    "catalog_import_stale_reaper": 120,
    "catalog_sync_stale_reaper": 120,
    # money path: 50 orders x (PSP verify + finalize + Shopify order); 2 ticks'
    # worth so a slow PSP is not cut off, but a wedge is bounded at 10 min.
    "payment_reconcile_tick": 600,
    # money path: 20 jobs x (store read + token resolve + 2 Shopify calls at a
    # 10s timeout). Comfortably over the worst realistic tick, under the 300s
    # job lease so a cut run's lease expires and a sibling re-claims it.
    # 20 serial merchant-order creates, each a Shopify round trip — well past
    # the old 240s, which was sized when this queue carried only rare refunds.
    # Kept UNDER the 300s job lease so a cut run's job is re-claimable rather
    # than stranded.
    "merchant_order_sync_worker_tick": 280,
    "merchant_order_sync_lease_reaper": 120,
    # Two COUNT(*)s over `orders` plus a bounded listing.
    "merchant_order_gap_alert": 300,
    # A bounded SELECT plus one INSERT per lost enqueue; no platform calls.
    "merchant_order_create_reconcile": 300,
    # Reap agentic purchase poller. The job carries its OWN wall-clock budget
    # (REAP_AGENTIC_POLL_BUDGET_SECONDS, default 240) which stops it STARTING new
    # work; a row already in flight runs to completion, so a run can legitimately
    # exceed the budget by one whole step. This deadline must therefore sit above
    # budget + the slowest SINGLE step.
    #
    # THE SLOWEST STEP IS NOT ~40s. That figure was inherited from WP2b's runbook
    # and is wrong for `_step_quoting` as it now stands. Re-derived from
    # services/reap_agentic_client's per-path read timeouts:
    #   resolve_our_row   up to MAX_SEARCH_ATTEMPTS (3) products/search at 25s,
    #                     plus one products/variant at 25s          -> 100s
    #   request_quote     35s   (13-16s measured across nine merchants)
    #   create_checkout   35s
    #                                                    worst realistic  170s
    # 240 + 170 = 410; 600 leaves headroom for the three bulk sweeps that run
    # before any claiming. Raise the budget and this must move with it.
    #
    # AND EVEN 600 IS NOT A GUARANTEE, deliberately. The client hands httpx a
    # BARE FLOAT timeout, which httpx spreads across connect, read, write AND
    # pool as that value EACH -- the same trap the agent_card_revocation_sweep
    # note above describes -- so the strict bound on one `quoting` step is ~4x
    # 170s. This deadline is a backstop against a WEDGE, not a promise that a
    # batch completes. That is safe here because the job wraps its row loop in a
    # try/finally that releases every claim on CancelledError, so a cut run
    # strands no leases and the next tick simply re-claims what it did not reach.
    "reap_agentic_purchase_poll": 600,
    # Detect reads at most 200 candidates; hand-over starts no new round of 10 after 150 s and one
    # POST is capped at 10 s, so a tick ends well inside 300 s (a cut tick releases its claims).
    "agent_purchase_events": 300,
    # Starts no new step after 60 s. One step is a card read plus at most one write; each call is
    # bounded by the client's total deadline (60 s) and the first may also mint a token (another
    # 60 s), so a step is <= 180 s and a tick <= ~240 s. A cut tick releases every claim it did not
    # step, and a write cut mid-call stays pending for the next holder to reconcile. With the rail's fast steps on
    # the same holds for a run of its loop (a2a_rail_loop.LOOK_FOR_SECONDS), and a cut run cuts every step it has.
    "a2a_rail_purchase_poll": 300,
    "shop_pay_rail_purchase_poll": 300,
    # At most 25 bounded UPDATEs of <= 200 rows each on the A2A ledger, then as many on the purchase
    # key table (db/purchase_key_retention); no outside call.
    "a2a_rail_contact_purge": 120,
    # At most 20 bounded DELETEs of <= 500 rows each on one table; no outside call.
    "login_otp_purge": 120,
    # At most 20 operations, none started after 180 s (one makes at most three reads of at most 20 s each),
    # two counts, one DELETE.
    "vic_recovery": 300,
    # One transaction of two statements on one table (bounded by the table); no outside call.
    "agent_product_selection_purge": 120,
    # At most 20 agents, each cut off after 20 s (a pinned JWKS read, one signed sandbox call), none started past
    # 180 s; then the table's own rows.
    "agent_purchase_access_check": 240,
    # Three statements on the two basket tables (one transaction); no outside call.
    "agent_product_basket_purge": 120,
    "agent_product_basket_place": 50,
}


#: Deadlines of jobs registered ONLY while their flag is on (R-03). Kept out of
#: `_JOB_RUN_DEADLINES` so that table still names exactly the jobs registered with every flag off
#: (tests/test_scheduler_job_isolation.py holds that both ways).
_FLAGGED_JOB_RUN_DEADLINES: Dict[str, float] = {
    # R-03 over the protocol directory: the directory's own build (waited on for at most 15 s), the
    # sweep's population reads (cart-mint lane from its cache) and three small table reads.
    "freshness_directory_check": 300,
}


def run_deadline_for(job_id: str) -> float:
    d = _JOB_RUN_DEADLINES.get(job_id, _FLAGGED_JOB_RUN_DEADLINES.get(job_id))
    if d is None:
        logger.warning(
            "audit_scheduler: job %r has no entry in _JOB_RUN_DEADLINES; using "
            "default %gs", job_id, _DEFAULT_RUN_DEADLINE_SECONDS,
        )
        return _DEFAULT_RUN_DEADLINE_SECONDS
    return float(d)


# Money jobs with no agreed commission model behind them (FIX_PLAN O-05 / D-04). Each runs only
# when its flag is literally "true" (case and surrounding spaces ignored; "1"/"yes"/"on" do NOT
# arm it). Read at RUN time, so an operator arms or disarms without a redeploy, and a forced
# run-now (POST /admin/scheduler/jobs/{id}/run-now) or a resume obeys the same gate.
#   settlement_file_transfer    — Stripe Connect transfers to channel partners (money OUT).
#   partner_settlement_monthly  — T8: settlement snapshots + legacy pending payout rows.
#   invoice_generation_monthly  — T7: Stripe invoices to merchants for GMV take.
# The flags and the literal-true parse live in services/money_flags.py (one parser for the
# scheduler and the services that move money); re-exported here under the same names.
from services.money_flags import (  # noqa: E402
    INVOICE_GENERATION_MONTHLY_FLAG,
    PARTNER_SETTLEMENT_MONTHLY_FLAG,
    SETTLEMENT_FILE_TRANSFER_FLAG,
    money_job_enabled,
)


def _skip_money_job(job_id: str, flag: str) -> None:
    # The "pivota" logger: prod drops a module logger's INFO, and a skipped money job must be
    # visible in the run's logs.
    from utils.logger import logger as operator_logger

    operator_logger.warning(
        "audit_scheduler: %s SKIPPED — %s is not 'true' (raw %r); no money job ran",
        job_id, flag, os.getenv(flag),
    )


def scheduler_diagnostics() -> dict:
    """Read-only report of the scheduler's real runtime state for
    /__scheduler_health — state name, boot error, worker gate, and how many
    registered jobs actually have a next_run_time (0 => firing nothing)."""
    sched = _SCHEDULER
    state = getattr(sched, "state", None) if sched is not None else None
    jobs = []
    fireable = 0
    try:
        for job in (sched.get_jobs() if sched is not None else []):
            nrt = getattr(job, "next_run_time", None)
            if nrt is not None:
                fireable += 1
    except Exception:  # noqa: BLE001
        pass
    # Per-job run registry (issue #1754): is anything running, for how long,
    # last outcome, deadline hits, zombies. `stalled` names jobs whose run has
    # outlived its deadline+grace — should always be empty; non-empty means the
    # watchdog itself is not firing.
    runs: dict = {}
    stalled: dict = {}
    try:
        from services.scheduler_job_runner import registry_snapshot, stalled_jobs
        runs = registry_snapshot()
        stalled = stalled_jobs()
    except Exception:  # noqa: BLE001
        pass
    return {
        "state": state,
        "state_name": _STATE_NAMES.get(state, "UNKNOWN") if state is not None else "NOT_STARTED",
        "boot_error": _BOOT_ERROR,
        "boot_diag": _BOOT_DIAG,
        "worker_enabled": _queue_worker_enabled(),
        "fireable_job_count": fireable,
        "runs": runs,
        "stalled": stalled,
        # job_allowlist / skipped_by_allowlist / job_allowlist_unknown_ids — present ONLY when
        # SCHEDULER_JOB_ALLOWLIST is set, so this payload is unchanged everywhere else.
        **_allowlist_diagnostics(),
    }


def _allowlist_diagnostics() -> dict:
    try:
        from services.scheduler_job_allowlist import diagnostics
        return diagnostics()
    except Exception as exc:  # noqa: BLE001 — diagnostics must never break the health endpoint
        # NOT `{}`: that is exactly what an unset allowlist reports, so a broken read would
        # look like "no filter" on the one page an operator checks. Type only, no message.
        return {"job_allowlist_error": type(exc).__name__}


def _queue_worker_enabled() -> bool:
    """Whether THIS process should drain the shared async-run queues
    (audit / executor / verification worker ticks + their lease reapers).

    These workers claim work by polling the queue tables with NO environment
    filter, so the database boundary is what keeps one environment's worker off
    another's runs. This gate was written in
    the Railway era, when production and staging SHARED one Postgres and a
    staging service running the drainers POACHED production-enqueued runs it
    couldn't complete (no prod secrets such as PROMOTIONS_ADMIN_KEY, possibly
    older code), then silently failed them (0 probes, "succeeded" empty audit).
    On GCP they no longer share one: prod and staging each run their own Cloud
    SQL instance (infra/gcp/README.md, verified 2026-09-29). The gate still
    keeps the singleton crons and drainers off staging/preview services by
    default, and the claim still has no environment filter — so verify a
    worker's DATABASE_URL host is its own project's instance before arming it.

    Fail-safe toward ENABLED: only disable when this is clearly a staging/preview
    service, or AUDIT_WORKER_ENABLED is explicitly false — so a detection miss
    can never accidentally stop the PRODUCTION worker (worst case = no change).
    """
    override = worker_flag_override()
    if override is not None:
        return override
    service = (service_name() or "").lower()
    if "staging" in service or "preview" in service:
        return False
    # Off a managed platform we cannot prove anything, so stay ENABLED — the
    # pre-shim code reached the same answer via an empty RAILWAY_ENVIRONMENT.
    # On a managed host, only production drains the shared queue; the shim's
    # fail-closed "production" therefore keeps the prod worker running, which
    # is the direction this gate has always erred in.
    # The partner sandbox (PIVOTA_ENV=sandbox) is off by default like staging: its worker opts in
    # with AUDIT_WORKER_ENABLED=true, and config.sandbox_guard then requires a
    # SCHEDULER_JOB_ALLOWLIST naming only sandbox-safe jobs.
    if is_deployed() and platform_env() in ("staging", "sandbox", "development", "test"):
        return False
    return True


def get_scheduler():
    """Return the module-level scheduler instance (or None if not
    started). Tests can monkey-patch this."""
    return _SCHEDULER


async def start_scheduler() -> None:
    """Initialize APScheduler + register all cron jobs. Idempotent —
    safe to call multiple times (subsequent calls are no-ops)."""
    global _SCHEDULER, _BOOT_ERROR, _BOOT_DIAG
    if _SCHEDULER is not None:
        logger.info("audit_scheduler: already started; skipping")
        return
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
    except ImportError:
        logger.warning(
            "audit_scheduler: apscheduler not installed; "
            "auto-re-audit cron disabled"
        )
        return

    try:
        scheduler = AsyncIOScheduler(timezone="UTC")
        # Only the production worker drains the async-run queues by default.
        # (Written when staging shared prod's DB and would have poached
        # prod-enqueued runs; each environment now has its own instance.)
        worker_enabled = _queue_worker_enabled()
        if not worker_enabled:
            logger.warning(
                "audit_scheduler: shared-queue worker ticks DISABLED on this "
                "service (service_name=%r platform_env=%r) — it "
                "will NOT drain prod audit/executor/verification queues. Set "
                "AUDIT_WORKER_ENABLED=true to override.",
                service_name(),
                platform_env(),
            )

        from services.scheduler_job_runner import wrap_job
        from services import scheduler_job_allowlist as job_allowlist

        # SCHEDULER_JOB_ALLOWLIST (services/scheduler_job_allowlist.py): None when unset/empty,
        # which is NO FILTER — every branch below that consults it is then a no-op. Outside
        # production with AUDIT_WORKER_ENABLED explicitly true, unset means ALLOW-NOTHING.
        allowlist, allowlist_source = job_allowlist.resolve_allowlist()
        job_allowlist.begin_scheduler_boot()
        # Every id `_add_job` is asked for on a worker, registered or not — what an allowlist
        # entry is checked against, so a typo is reported rather than silently starting nothing.
        seen_job_ids: set = set()

        def _add_job(func, *args, **kwargs):
            # Register a scheduled job ONLY on the production worker, so a
            # staging service does not run these singleton crons (daily audit
            # check, settlement, billing, reconcile, backfills) or drain the
            # queues. Written when prod+staging shared one Postgres and staging
            # would have double-fired them against prod's rows; staging now has
            # its own instance (infra/gcp/README.md). Gates everything
            # uniformly — the explicit `if worker_enabled:` blocks below are now
            # redundant but harmless.
            #
            # Every job is wrapped by services.scheduler_job_runner.wrap_job
            # (issue #1754): each RUN executes in a fresh contextvars.Context —
            # so it gets its OWN `databases` Connection instead of the one this
            # startup context inherited into every job task on databases 0.7.0 —
            # and is bounded by the job's run deadline, so a run that never
            # completes cannot make `max_instances=1` skip every future tick.
            if worker_enabled:
                job_id = kwargs.get("id") or getattr(func, "__name__", repr(func))
                seen_job_ids.add(job_id)
                # Skipped BEFORE wrap_job, so a skipped id is also absent from the runner's
                # registry: run-now answers 404 job_not_registered for it, not a forced run.
                if not job_allowlist.is_allowed(job_id, allowlist):
                    job_allowlist.note_skipped(job_id, job_allowlist.KIND_SCHEDULER_JOB)
                    return
                wrapped = wrap_job(
                    job_id, func, deadline_seconds=run_deadline_for(job_id),
                )
                scheduler.add_job(wrapped, *args, **kwargs)

        # Register the daily check that picks up due merchants. Hour
        # chosen to land off-peak (most merchants in US/EU; 03:00 UTC
        # = 23:00 EDT / 04:00 CET).
        from jobs.scheduled_audit_job import run_scheduled_audits
        _add_job(
            run_scheduled_audits,
            "cron",
            hour=3,
            minute=0,
            id="daily_audit_check",
            replace_existing=True,
            misfire_grace_time=3600,  # tolerate 1 hour late
            coalesce=True,            # only run once if multiple firings queued
        )

        # Preserve the ten cleanup opportunities per UTC day after the price
        # crawler retires. This registration is dormant until a separate cutover.
        from jobs import worker_deal_retention
        if worker_deal_retention.enabled():
            _add_job(
                worker_deal_retention.run_worker_deal_retention,
                "cron",
                hour="2,6,8,10,13,15,17,19,21,23",
                minute=12,
                id="worker_deal_retention",
                replace_existing=True,
                max_instances=1,
                misfire_grace_time=900,
                coalesce=True,
                **worker_deal_retention.initial_schedule(),
            )

        # Index health consolidation: reads quality snapshots, seed audit,
        # identity graph, and offer presence; writes index_pipeline_state +
        # domain_extractor_baselines. Offset 1h from daily_audit_check
        # to avoid Postgres query contention.
        from jobs.nightly_index_health_job import run_nightly_index_health
        _add_job(
            run_nightly_index_health,
            "cron",
            hour=4,
            minute=0,
            id="nightly_index_health",
            replace_existing=True,
            misfire_grace_time=3600,
            coalesce=True,
        )

        # Same-day catch-up for nightly_index_health. This schedule lives in
        # memory, so a redeploy that cancels the 04:00 run mid-flight (2026-09-23,
        # 2026-09-27; see db/scheduler_job_slots.py) used to lose it until the
        # next day: the new instance's cron is already past 04:00. The first tick
        # comes ~90s after boot, which is exactly the redeploy case. By then the
        # old instance has been shut down and its lock released. After that it
        # ticks every 10 minutes and re-runs the job only when today's slot has
        # no completed run. The job's advisory lock covers that decision, so it
        # never overlaps a run in flight here or on another instance.
        from datetime import datetime as _dt_cu, timedelta as _td_cu, timezone as _tz_cu
        from jobs.nightly_index_health_job import run_nightly_index_health_catch_up
        _add_job(
            run_nightly_index_health_catch_up,
            "interval",
            minutes=10,
            next_run_time=_dt_cu.now(_tz_cu.utc) + _td_cu(seconds=90),
            id="nightly_index_health_catch_up",
            replace_existing=True,
            misfire_grace_time=600,
            coalesce=True,
        )

        # Orphan card revocation: kill cards that exist at the issuer but that we refused to
        # accept because the constraints came back unconfirmed or contradicted. Runs HOURLY, not
        # daily, and that is the point — an orphan may be an uncapped, unlocked card, so the
        # window in which it is spendable is the thing being minimised. Cheap when idle: one
        # indexed query that returns nothing unless a mint actually failed that way.
        # Its own kill switch (AGENT_CARD_REVOCATION_SWEEP_ENABLED, default off) gates the
        # provider calls, so registering it here is inert until that is set.
        from jobs.agent_card_revocation_sweep import run_agent_card_revocation_sweep
        _add_job(
            run_agent_card_revocation_sweep,
            "cron",
            minute=17,          # off the hour, away from the :00 cron pile-up
            id="agent_card_revocation_sweep",
            replace_existing=True,
            misfire_grace_time=1800,
            coalesce=True,
        )

        # Outcome aggregation: roll the decision -> order -> paid/refund loop into
        # per-merchant + per-product outcome metrics (aggregated_outcomes). Daily at
        # 05:00 UTC (after nightly_index_health). Min-sample-gated, so it surfaces
        # nothing until real transaction volume exists — a safe no-op pre-launch.
        from services.outcome_aggregation_service import refresh_all_outcomes
        # _add_job (NOT scheduler.add_job) so this singleton cron runs only on
        # the production worker, like every other job. It used the raw
        # add_job and slipped the env gate every other job respects.
        _add_job(
            refresh_all_outcomes,
            "cron",
            hour=5,
            minute=0,
            id="outcome_aggregation_daily",
            replace_existing=True,
            misfire_grace_time=3600,
            coalesce=True,
        )

        # T2-2b external-conversion polling floor: for merchants we hold
        # `read_orders` for but that have NOT registered an `orders/paid`
        # webhook (App-Store installs; the connected TEST merchant), poll recent
        # Shopify orders, recover the T2-1 `pivota_click_id` from note_attributes
        # and close each conversion via the SAME idempotent primitive the webhook
        # uses. OFF BY DEFAULT — poll_external_conversions_batch no-ops unless
        # EXTERNAL_CONVERSION_POLLER_ENABLED is set, so deploying never starts
        # autonomous Shopify polling (mirrors catalog_onboard_queue). Every
        # 15 min; scoped to merchants with a click in the last 30 days.
        from services.external_conversion_poller import poll_external_conversions_batch
        _add_job(
            poll_external_conversions_batch,
            "interval",
            minutes=15,
            id="external_conversion_poll",
            replace_existing=True,
            misfire_grace_time=600,
            coalesce=True,
        )

        # Reap agentic purchase poller (WP3): the only thing that moves a
        # buyer-funded Reap purchase through its state machine. There are NO
        # WEBHOOKS on that rail, so this poll is the sole way a checkout outcome
        # is ever learned, and it is also what runs the two bulk sweeps — the PII
        # deadline for purchases waiting on a buyer, and the attempt ceiling.
        #
        # OFF BY DEFAULT and the gate is INSIDE the job (REAP_AGENTIC_ENABLED plus
        # a configured Reap client), exactly like external_conversion_poll above:
        # registering it here is inert, so deploying this never starts autonomous
        # partner polling, and arming the rail needs an env var rather than a
        # scheduler restart. A SECOND gate here would be a second thing to keep
        # in step with the first.
        #
        # `max_instances=1` is explicit rather than inherited from APScheduler's
        # default: two overlapping runs would each mint their own worker id and
        # claim disjoint rows, so it is not a correctness fence — it is what stops
        # a slow tick stacking partner call chains on a partner that rate-limits.
        # `misfire_grace_time` is deliberately SHORT (one interval): a poll tick
        # that missed its slot has nothing to catch up on, because the next tick
        # selects on `next_poll_at <= now` and therefore sees everything the
        # skipped one would have.
        from jobs.reap_agentic_purchase_poll import (
            job_interval_seconds,
            run_reap_agentic_purchase_poll,
        )
        _reap_agentic_interval = job_interval_seconds()
        _add_job(
            run_reap_agentic_purchase_poll,
            "interval",
            seconds=_reap_agentic_interval,
            id="reap_agentic_purchase_poll",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=_reap_agentic_interval,
            coalesce=True,
        )

        # Rail-purchase webhook events (payment orchestration P1): detect events from the
        # agent_purchases ledger and hand them to the agent webhook sender. Dormant unless
        # AGENT_PURCHASE_WEBHOOKS_ENABLED and AGENT_PURCHASE_LEDGER_ENABLED (checked inside the job).
        # max_instances=1 + coalesce: a slow tick never stacks; the hand-over claim is the fence.
        from jobs.agent_purchase_events import (
            job_interval_seconds as _ape_interval_seconds,
            run_agent_purchase_events,
        )
        _ape_interval = _ape_interval_seconds()
        _add_job(
            run_agent_purchase_events,
            "interval",
            seconds=_ape_interval,
            id="agent_purchase_events",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=_ape_interval,
            coalesce=True,
        )

        # The A2A token rail's purchase worker (payment orchestration P2b): one step per claimed
        # purchase. Dormant unless A2A_RAIL_WORKER_ENABLED and the rail client is configured (both
        # checked inside the job). max_instances=1 + coalesce (with the rail's fast steps on, as many as
        # its loop needs: `scheduling`); the ledger claim is the fence.
        from jobs.a2a_rail_purchase_poll import (
            job_interval_seconds as _a2a_interval_seconds,
            run_a2a_rail_purchase_poll,
            scheduling as _a2a_scheduling,
        )
        _a2a_interval = _a2a_interval_seconds()
        _add_job(
            run_a2a_rail_purchase_poll,
            "interval",
            seconds=_a2a_interval,
            id="a2a_rail_purchase_poll",
            replace_existing=True,
            misfire_grace_time=_a2a_interval,
            coalesce=True,
            **_a2a_scheduling(),
        )

        # The Shop Pay rail's purchase worker (ADR-036): one step per claimed purchase. Dormant unless
        # SHOP_PAY_RAIL_WORKER_ENABLED and the buyer-token key ring opens (both checked inside the job); its one
        # complete_checkout has its own flag. max_instances=1 + coalesce; the ledger claim is the fence.
        from jobs.shop_pay_rail_purchase_poll import (
            job_interval_seconds as _shop_pay_interval_seconds,
            run_shop_pay_rail_purchase_poll,
        )
        _shop_pay_interval = _shop_pay_interval_seconds()
        _add_job(
            run_shop_pay_rail_purchase_poll,
            "interval",
            seconds=_shop_pay_interval,
            id="shop_pay_rail_purchase_poll",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=_shop_pay_interval,
            coalesce=True,
        )

        # The A2A buyer-contact purge on its OWN clock: the worker's tick purges too, but only while the
        # rail's dials are on, and the buyer terms promise deletion within 72 h regardless. On by default;
        # A2A_RAIL_CONTACT_PURGE_DISABLED (checked inside the job) is the kill switch. Cron, not interval: a
        # redeploy must not push the next run back (jobs/a2a_rail_contact_purge has the arithmetic).
        from jobs.a2a_rail_contact_purge import run_a2a_rail_contact_purge
        _add_job(
            run_a2a_rail_contact_purge,
            "cron",
            minute="3,18,33,48",
            id="a2a_rail_contact_purge",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=900,
            coalesce=True,
        )

        # Email login codes past their use, with their email and IP (jobs/login_otp_purge). On by default;
        # LOGIN_OTP_PURGE_DISABLED (checked inside the job) is the off switch. Cron, not interval: a
        # redeploy must not push the next run back.
        from jobs.login_otp_purge import run_login_otp_purge
        _add_job(
            run_login_otp_purge,
            "cron",
            minute="7,22,37,52",
            id="login_otp_purge",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=900,
            coalesce=True,
        )

        # Reusable-Visa operations whose answer was lost, read with no buyer present (jobs/vic_recovery). Reads
        # only. Off unless AGENPAS_VIC_RECOVERY_ENABLED=1 (checked inside the job, so registering it is inert).
        # Every 5 minutes except the :26-:44 window kept quiet for hand-applied migrations: no run starts in it, and
        # the last run before it (:16, at most 240 s late, at most 300 s long) has ended by :25, so it holds no lock
        # an ALTER would wait on.
        from jobs.vic_recovery import run_vic_recovery
        _add_job(
            run_vic_recovery,
            "cron",
            minute="1,6,11,16,46,51,56",
            id="vic_recovery",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=240,
            coalesce=True,
        )

        # Product-selection data past its use (jobs/agent_product_selection_purge): 72 h after expiry, the page's
        # snapshot is cleared and a selection that opened nothing is deleted. Skips until migration 325's table
        # exists. On by default; AGENT_PRODUCT_SELECTION_PURGE_DISABLED (checked inside the job) is the off switch.
        from jobs.agent_product_selection_purge import run_agent_product_selection_purge
        _add_job(
            run_agent_product_selection_purge,
            "cron",
            minute="6,21,51,56",
            id="agent_product_selection_purge",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=240,  # a late :21 run starts by :25, never inside the :26-:44 DDL window
            coalesce=True,
        )

        # Partner agents' purchase access (jobs/agent_purchase_access_check, migration 333): records each check,
        # approves an agent automatically once all pass (production: `auto:checks`, the partner terms included;
        # sandbox: `auto:sandbox`), suspends on signals and lifts starter caps. Off by default
        # (AGENT_PURCHASE_ACCESS_JOB_ENABLED, read inside the job).
        from jobs.agent_purchase_access_check import run_agent_purchase_access_check
        _add_job(
            run_agent_purchase_access_check,
            "cron",
            minute="2,17,47",
            id="agent_purchase_access_check",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=240,  # a late :17 run starts by :21 and ends by :25 (deadline 240 s): never :26-:44
            coalesce=True,
        )

        # Basket snapshots and never-approved baskets, 72 h after expiry (jobs/agent_product_basket_purge).
        # Skips until migration 327 is applied; AGENT_PRODUCT_BASKET_PURGE_DISABLED (checked inside the job)
        # is the off switch. Not behind AGENT_PRODUCT_BASKET_ENABLED: the 72 h deletion never pauses.
        from jobs.agent_product_basket_purge import run_agent_product_basket_purge
        _add_job(
            run_agent_product_basket_purge,
            "cron",
            minute="13,43",
            id="agent_product_basket_purge",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=900,
            coalesce=True,
        )

        # Basket placing (ADR-035 D7, jobs/agent_product_basket_place): every minute. Skips until migration 327 is
        # applied and while AGENT_PRODUCT_BASKET_ENABLED is off; AGENT_PRODUCT_BASKET_PLACE_DISABLED (both checked
        # inside the job) is the off switch.
        from jobs.agent_product_basket_place import run_agent_product_basket_place
        _add_job(
            run_agent_product_basket_place,
            "cron",
            minute="*",
            id="agent_product_basket_place",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=50,
            coalesce=True,
        )

        # Store-lifecycle reconciliation (issue #1648): probe stores we believe
        # are connected against their upstream platform and disconnect the ones
        # that are gone, then re-derive catalog_merchants.status from
        # merchant_stores. Exists because store lifecycle was PUSH-only — miss
        # one app/uninstalled webhook and the row says 'active' forever
        # (92sfrj-bi sat 'active' for ~3 weeks while its products served).
        #
        # CRON not `interval`: an interval job's first fire is start+N, reset by
        # every redeploy, so on a service that recycles often it can starve (same
        # reasoning as the stability canary below). Hourly at :17 — the sweep half
        # is a 12-row query, and the probe half is rate-limited by the 6h
        # per-store probe interval, so an hourly tick means at most a handful of
        # outbound calls a day while keeping reconnect latency under an hour.
        from services.store_lifecycle_service import run_store_lifecycle_reconciliation_tick
        _add_job(
            run_store_lifecycle_reconciliation_tick,
            "cron",
            minute=17,
            id="store_lifecycle_reconciliation",
            replace_existing=True,
            misfire_grace_time=600,
            coalesce=True,
            max_instances=1,
        )

        # Cafe24 webhook/Data Bridge recovery: the platform explicitly advises
        # reading both log APIs because real-time webhook delivery can be missed.
        # Registered through the production-only isolated scheduler path, but
        # DORMANT until CAFE24_RECONCILIATION_ENABLED=true. Least-recently-run
        # stores are processed first inside the bounded tick.
        from jobs.cafe24_reconciliation_job import run_cafe24_reconciliation_tick
        _add_job(
            run_cafe24_reconciliation_tick,
            "cron",
            minute="7,22,37,52",
            id="cafe24_reconciliation",
            replace_existing=True,
            misfire_grace_time=600,
            coalesce=True,
            max_instances=1,
        )

        # W7 audit-health: the alarm the no-fallback main line assumes. Computes
        # run-failure + honest-failure (brief unavailable_*) rates over a rolling
        # window and alerts on breach. Observational — no merchant-facing effect.
        # Hourly.
        from services.audit_health_metrics import run_audit_health_tick
        _add_job(
            run_audit_health_tick,
            "interval",
            minutes=60,
            id="audit_health_tick",
            replace_existing=True,
            misfire_grace_time=600,
            coalesce=True,
        )

        # W7 stability canary: auto-detect same-basis re-runs (any merchant) inside a
        # tight window and assert they land within tolerance — validates W2 / catches
        # measurement-system noise. Twice daily so a 48h-window pair is reliably caught
        # (create_alert dedups a persistent breach).
        #
        # CRON trigger, NOT `interval` — same restart-starvation reasoning as the
        # catalog_row_trust backfill below: a 12h interval job's first fire is
        # start+12h, reset on every redeploy, so on a service that recycles more
        # often than every 12h it would never fire. Fixed 05:30/17:30 UTC slots.
        from services.audit_stability_canary import run_stability_canary
        _add_job(
            run_stability_canary,
            "cron",
            hour="5,17",
            minute=30,
            id="audit_stability_canary",
            replace_existing=True,
            misfire_grace_time=3600,
            coalesce=True,
        )

        # Catalog-coverage unattended growth: drain the catalog-onboard queue
        # (curated brands + audit-discovered competitors → commerce-index anchors).
        # OFF BY DEFAULT — run_catalog_onboard_queue no-ops unless
        # CATALOG_ONBOARD_ENABLED is set, so deploying never starts autonomous
        # catalog writes; flip the flag to enable. 30-min interval.
        from jobs.catalog_onboard_job import run_catalog_onboard_queue
        _add_job(
            run_catalog_onboard_queue,
            "interval",
            minutes=30,
            id="catalog_onboard_queue_drain",
            replace_existing=True,
            misfire_grace_time=600,
            coalesce=True,
        )

        # Re-enqueue of every done retailer-ingest cohort before its last price read ages out, each with an
        # explicit options.market (services/retailer_ingest/weekly_reenqueue.py). Hourly; a cohort is due
        # when its last applied read is INTERVAL_HOURS old. OFF BY DEFAULT: the tick returns before touching
        # the database unless RETAILER_INGEST_WEEKLY_REENQUEUE_ENABLED is set. Database-only (it crawls
        # nothing), so it runs here rather than in the crawl-subnet drain, whose image is pinned and rolled
        # by hand.
        from jobs.retailer_ingest_weekly_reenqueue import run_retailer_ingest_weekly_reenqueue_tick
        _add_job(
            run_retailer_ingest_weekly_reenqueue_tick,
            "cron",
            minute=11,
            id="retailer_ingest_weekly_reenqueue",
            replace_existing=True,
            misfire_grace_time=1800,
            coalesce=True,
            max_instances=1,
        )

        # P2.2: drive queued audit_runs through the async lifecycle.
        # No production traffic flows here until P2.3 ships POST
        # /api/audits, so the tick is a safe no-op until then. 10s
        # interval keeps queue latency low without hammering the DB.
        from services.audit_run_worker import (
            run_audit_worker_tick,
            run_stale_lease_reaper_tick,
            run_abandoned_run_reaper_tick,
        )
        if worker_enabled:
            _add_job(
                run_audit_worker_tick,
                "interval",
                seconds=10,
                id="audit_run_worker_tick",
                replace_existing=True,
                # Don't queue up multiple ticks if one runs long; one
                # tick already drains MAX_RUNS_PER_TICK runs.
                coalesce=True,
                max_instances=1,
            )
            _add_job(
                run_stale_lease_reaper_tick,
                "interval",
                seconds=60,
                id="audit_run_lease_reaper",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
            # Terminal backstop: force-fail runs abandoned past an
            # absolute age (no live lease). Catches the URL-audit wedge's
            # bare-asyncio orphans and pre-lease-era runs that the
            # lease reaper above (re-queue only) can't reach. 5-min
            # cadence is plenty — these are a tail-cleanup, not hot path.
            _add_job(
                run_abandoned_run_reaper_tick,
                "interval",
                minutes=5,
                id="audit_run_abandoned_reaper",
                replace_existing=True,
                misfire_grace_time=60,
                coalesce=True,
                max_instances=1,
            )

        # P3.2: drive queued executor_runs through the durable work
        # queue. No production traffic flows here until P3.3 migrates
        # the dispatcher to enqueue instead of fire-and-forget. 5s
        # interval (faster than audit worker) since executor agents
        # are short-lived (seconds, not minutes).
        from services.executor_run_worker import (
            run_executor_worker_tick,
            run_executor_lease_reaper_tick,
        )
        if worker_enabled:
            _add_job(
                run_executor_worker_tick,
                "interval",
                seconds=5,
                id="executor_run_worker_tick",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
            _add_job(
                run_executor_lease_reaper_tick,
                "interval",
                seconds=60,
                id="executor_run_lease_reaper",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )

        # P5.2: drive verification_runs through the durable queue.
        # P5.3: import services.verifiers to trigger register_verifier
        # side-effects (each verifier module registers itself at
        # import time).
        from services.verification_run_worker import (
            run_verification_worker_tick,
            run_verification_lease_reaper_tick,
        )
        try:
            import services.verifiers  # noqa: F401 — side-effect import
        except Exception as exc:  # noqa: BLE001
            # If verifier imports break, the worker still ticks
            # against an empty registry — better than scheduler
            # init failing entirely.
            logger.warning(
                "audit_scheduler: verifier registration failed: %s",
                exc,
            )
        if worker_enabled:
            _add_job(
                run_verification_worker_tick,
                "interval",
                seconds=30,
                id="verification_run_worker_tick",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
            _add_job(
                run_verification_lease_reaper_tick,
                "interval",
                seconds=60,
                id="verification_run_lease_reaper",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )

        # External crawl/backfill sessions write external_product_seeds first.
        # This catch-up materializes only missing catalog mirrors in small
        # batches. It mints sig_* for new catalog rows, but public PDP serving
        # remains gated by nightly_index_health and agent_pdp_view.
        from jobs.external_seed_catalog_materialization_job import (
            run_external_seed_catalog_materialization_tick,
        )
        _add_job(
            run_external_seed_catalog_materialization_tick,
            "interval",
            minutes=15,
            id="external_seed_catalog_materialization",
            replace_existing=True,
            misfire_grace_time=300,
            coalesce=True,
            max_instances=1,
        )

        # ===== v1.3 monetization cron jobs =====
        # Stage 1: T6 GMV aggregation + T5 reservation reaper run ACTIVE.
        # Stage 4: T7 invoice generation + T8 partner settlement registered
        # PAUSED (next_run_time=None) so promotion is a one-line resume call
        # rather than a code-change + redeploy cycle. See
        # docs/monetization/deploy/STAGE_1_SHADOW_MODE_ROLLOUT.md §0.

        from services.metering_service import expire_stale_reservations
        from services.gmv_aggregation_service import run_nightly_rollup
        from services.invoice_generation_service import run_billing_cycle
        from services.partner_settlement_service import run_settlement
        from services import settlement_file_service
        from jobs.stamp_attribution_reaper_job import run_stamp_attribution_reaper_tick
        from db.database import database

        from datetime import datetime as _dt, timedelta as _td, timezone as _tz

        async def _run_gmv_aggregation_yesterday() -> None:
            """T6 daily wrapper: roll up yesterday into gmv_attribution_daily, then re-roll every
            earlier day whose edges changed after it was rolled up (run_nightly_rollup)."""
            await run_nightly_rollup()

        async def _run_billing_cycle_previous_month() -> None:
            """T7 monthly wrapper: invoice the previous calendar month.

            Picks the calendar month that ENDED before today. E.g., run on
            2026-07-02 -> period = 2026-06-01..2026-06-30. Idempotent on
            billing_runs.idempotency_key.
            """
            if not money_job_enabled(INVOICE_GENERATION_MONTHLY_FLAG):
                _skip_money_job("invoice_generation_monthly", INVOICE_GENERATION_MONTHLY_FLAG)
                return
            today = _dt.now(_tz.utc).date()
            first_of_this_month = today.replace(day=1)
            last_of_prev_month = first_of_this_month - _td(days=1)
            period_start = last_of_prev_month.replace(day=1)
            period_end = last_of_prev_month
            run_id = await run_billing_cycle(period_start, period_end)
            logger.info("audit_scheduler: invoice_generation_monthly %s..%s -> billing_run_id=%s",
                        period_start, period_end, run_id)

        async def _run_partner_settlement_latest() -> None:
            """T8 monthly wrapper: settle the latest completed billing_runs row.

            Pairs with T7 — runs on day 3 (one day after T7's day 2) so the
            invoice cycle has finished. Picks the most recent billing_runs
            row whose status='completed' and runs settlement against it.
            """
            if not money_job_enabled(PARTNER_SETTLEMENT_MONTHLY_FLAG):
                _skip_money_job("partner_settlement_monthly", PARTNER_SETTLEMENT_MONTHLY_FLAG)
                return
            row = await database.fetch_one(
                "SELECT id, period_start, period_end FROM billing_runs "
                "WHERE status = 'completed' ORDER BY completed_at DESC LIMIT 1"
            )
            if not row:
                logger.info("audit_scheduler: partner_settlement_monthly: no completed billing_runs row; skipping")
                return
            billing_run_id = int(row["id"])
            n_payouts = await run_settlement(billing_run_id)
            logger.info(
                "audit_scheduler: partner_settlement_monthly billing_run_id=%s -> %d payout rows",
                billing_run_id, n_payouts,
            )

        async def _generate_prior_month_for_all_partners() -> None:
            """PR #8 day-5 wrapper: generate prior-month settlement files."""
            today = _dt.now(_tz.utc).date()
            prior_month = (today.replace(day=1) - _td(days=1)).replace(day=1)
            file_ids = await settlement_file_service.generate_for_all_active_partners(
                prior_month
            )
            logger.info(
                "audit_scheduler: settlement_file_generate %s -> %d file rows",
                prior_month,
                len(file_ids),
            )

        async def _transfer_prior_month_for_all_partners() -> None:
            """PR #8 day-10 wrapper: transfer prior-month pending settlement files.

            Real Stripe Connect transfers in production. Runs only when
            SETTLEMENT_FILE_TRANSFER_ENABLED is literally 'true' (O-05: no agreed commission
            model yet). Off, it reads and writes nothing: pending files stay pending.
            """
            if not money_job_enabled(SETTLEMENT_FILE_TRANSFER_FLAG):
                _skip_money_job("settlement_file_transfer", SETTLEMENT_FILE_TRANSFER_FLAG)
                return
            today = _dt.now(_tz.utc).date()
            prior_month = (today.replace(day=1) - _td(days=1)).replace(day=1)
            results = await settlement_file_service.transfer_all_pending_for_month(
                prior_month
            )
            logger.info(
                "audit_scheduler: settlement_file_transfer %s -> %d file rows",
                prior_month,
                len(results),
            )

        # T5 — credit reservation reaper, every 5 minutes (ACTIVE).
        # No-op when no reservations are outstanding (current state in
        # production), so safe to run continuously from Stage 1 onward.
        _add_job(
            expire_stale_reservations,
            "interval",
            minutes=5,
            id="metering_expire_reservations",
            replace_existing=True,
            misfire_grace_time=60,
            coalesce=True,
            max_instances=1,
        )

        # T9 — stamping reaper, every 5 minutes (ACTIVE).
        # Catches up on paid orders whose synchronous T9 stamp silently
        # failed (psp_payment_finalizer.py:226-238 swallows stamping
        # exceptions so payment success isn't blocked by observability
        # hiccups). Without this, an unstamped paid edge is invisible to
        # T6 forever. 2-minute grace + 24h window are encoded in the
        # job's SQL query.
        _add_job(
            run_stamp_attribution_reaper_tick,
            "interval",
            minutes=5,
            id="stamp_attribution_reaper",
            replace_existing=True,
            misfire_grace_time=60,
            coalesce=True,
            max_instances=1,
        )

        # T6 — GMV aggregation, daily at 02:00 UTC (ACTIVE).
        # Aggregates the previous UTC day's stamped attribution edges into
        # gmv_attribution_daily. Output feeds T7's monthly invoice run.
        _add_job(
            _run_gmv_aggregation_yesterday,
            "cron",
            hour=2,
            minute=0,
            id="gmv_aggregation_daily",
            replace_existing=True,
            misfire_grace_time=900,
            coalesce=True,
            max_instances=1,
        )

        # ADR-025 D5 — agent share accrual, daily at 02:30 UTC. It credits agents a share of what
        # was INVOICED (billing_run_items), and reverses lines a dispute or a void cancelled since.
        # DARK: returns at once unless AGENT_SHARE_ACCRUAL_ENABLED is set; with no rows in
        # agent_share_rates, or no invoices (T7 is paused), it writes nothing.
        async def _run_agent_share_accrual() -> None:
            from services.agent_share_accrual import accrue_recent, is_enabled as _share_enabled

            if not _share_enabled():
                return
            summary = await accrue_recent()
            logger.info("audit_scheduler: agent_share_accrual_daily -> %s", summary)

        _add_job(
            _run_agent_share_accrual,
            "cron",
            hour=2,
            minute=30,
            id="agent_share_accrual_daily",
            replace_existing=True,
            misfire_grace_time=900,
            coalesce=True,
            max_instances=1,
        )

        # CPS commission accrual, daily at 02:45 UTC (PAUSED): one ledger row per sale sent to a store under a
        # live direct CPS deal, priced under the terms in force when it sold; pending entries past their return
        # window approved; test orders and reported refunds reversed (services/cps_commission_accrual, migration
        # 314). Resuming it is its own go, and it also needs CPS_COMMISSION_ACCRUAL_ENABLED; with 311/314 not
        # applied it writes nothing (ledger_ready).
        async def _run_cps_commission_accrual() -> None:
            from services.cps_commission_accrual import is_enabled as _cps_enabled, run_once as _cps_run

            if not _cps_enabled():
                return
            summary = await _cps_run()
            logger.info("audit_scheduler: cps_commission_accrual_daily -> %s", summary)

        _add_job(
            _run_cps_commission_accrual,
            "cron",
            hour=2,
            minute=45,
            id="cps_commission_accrual_daily",
            replace_existing=True,
            misfire_grace_time=900,
            coalesce=True,
            max_instances=1,
            next_run_time=None,  # paused: resuming is its own go
        )

        # GMV invoice credits, daily at 02:15 UTC: what recent refunds took off days already invoiced,
        # computed as PENDING credits. Nothing reaches Stripe here; an admin approves each credit
        # (/admin/billing/invoice-credits). Also decides the channel partner's share of issued
        # credits once their period is settled. With no invoices (T7 is paused) it writes nothing.
        # Runs before agent_share_accrual_daily (02:30) so a credit issued that day nets first.
        async def _run_gmv_invoice_credits() -> None:
            from services.gmv_invoice_credits import run_daily
            # The "pivota" logger, not the module one: prod leaves root at WARNING, so a module
            # logger's INFO never reaches stdout (#2266).
            from utils.logger import logger as operator_logger

            summary = await run_daily()
            operator_logger.info("audit_scheduler: gmv_invoice_credit_daily -> %s", summary)

        _add_job(
            _run_gmv_invoice_credits,
            "cron",
            hour=2,
            minute=15,
            id="gmv_invoice_credit_daily",
            replace_existing=True,
            misfire_grace_time=900,
            coalesce=True,
            max_instances=1,
        )

        # T7 — invoice generation, monthly on day 2 03:00 UTC (PAUSED).
        # Registered paused so Stage 4 promotion is `scheduler.resume_job(
        # "invoice_generation_monthly")` — no code change, no redeploy.
        _add_job(
            _run_billing_cycle_previous_month,
            "cron",
            day=2,
            hour=3,
            minute=0,
            id="invoice_generation_monthly",
            replace_existing=True,
            misfire_grace_time=3600,
            coalesce=True,
            max_instances=1,
            next_run_time=None,  # paused — see Stage 1 §0 and Stage 4 promotion
        )

        # T8 — partner settlement, monthly on day 3 04:00 UTC (PAUSED).
        # Day after T7 so the invoice cycle has finalized. Same paused
        # pattern as T7 — Stage 4 resume call enables.
        _add_job(
            _run_partner_settlement_latest,
            "cron",
            day=3,
            hour=4,
            minute=0,
            id="partner_settlement_monthly",
            replace_existing=True,
            misfire_grace_time=3600,
            coalesce=True,
            max_instances=1,
            next_run_time=None,  # paused — see Stage 1 §0 and Stage 4 promotion
        )

        # PR #8 — settlement file generation, monthly on day 5 02:00 UTC.
        # Generates DB-only settlement_files rows for the previous calendar
        # month. Safe in staging because no external call is made.
        _add_job(
            _generate_prior_month_for_all_partners,
            "cron",
            day=5,
            hour=2,
            minute=0,
            id="settlement_file_generate",
            replace_existing=True,
            misfire_grace_time=3600,
            coalesce=True,
            max_instances=1,
        )

        # PR #8 — Stripe Connect transfer, monthly on day 10 02:00 UTC.
        # Registered in-process alongside the audit scheduler; the service
        # itself gates real Stripe transfers to production unless an explicit
        # staging override env var is set. The job body is a no-op unless
        # SETTLEMENT_FILE_TRANSFER_ENABLED is literally 'true' (O-05).
        _add_job(
            _transfer_prior_month_for_all_partners,
            "cron",
            day=10,
            hour=2,
            minute=0,
            id="settlement_file_transfer",
            replace_existing=True,
            misfire_grace_time=3600,
            coalesce=True,
            max_instances=1,
        )

        # C1 Phase 2d — catalog_row_trust defensive backfill, every 6h.
        # Catches rows missed by the dual-write producer hooks (Phase 2b/2c).
        # Idempotent UPSERT means idle runs (no drift) emit zero writes.
        # Disable via CATALOG_TRUST_BACKFILL_ENABLED=false without a deploy.
        #
        # CRON trigger (fixed 6-hourly slots), NOT `interval`. An interval job's
        # first fire is `process_start + interval`, and every restart re-registers
        # it (replace_existing) resetting that timer to now+interval. This service
        # redeploys on push + recycles far more often than every 6h, so a 6h
        # interval job NEVER reached its first fire — the backfill effectively
        # never ran (stale trust rows sat blocked for days; see
        # docs/catalog_row_trust_freshness_crawled_finding_2026-07-13.md in the
        # PIVOTA-Agent repo). A cron trigger fires at wall-clock slots regardless
        # of restart cadence; the job only needs to be alive at (or within
        # misfire_grace_time of) a slot.
        # ADR-012 Phase 0b — daily serving-surface invariant sweep. CRON
        # trigger for the same restart-starvation reason as the trust backfill.
        from jobs.catalog_invariant_sweep_job import run_catalog_invariant_sweep_tick
        _add_job(
            run_catalog_invariant_sweep_tick,
            "cron",
            hour=4,
            minute=50,  # after nightly_index_health (04:00) has reconciled IPS
            id="catalog_invariant_sweep",
            replace_existing=True,
            misfire_grace_time=3600,
            coalesce=True,
            max_instances=1,
        )

        # pdp_scope promotion — D3 of docs/PDP_SCOPE_REDESIGN.md. PROMOTE-ONLY
        # (one predicate-driven UPDATE; unqualified rows STAY 'unverified' and
        # stay re-checkable — see the job docstring for why the classify()
        # loop must never run here). The scheduled promotion path for
        # 'unverified' rows, so a P4-demoted row that later gains a second
        # seller is promoted by the next tick. :31 offsets it from the :17
        # trust slots and :43 reconciler so the 6-hourly catalog sweeps never
        # contend on the shared Postgres. DISABLED BY DEFAULT
        # (PDP_SCOPE_BACKFILL_ENABLED, a stated deviation from house style):
        # the first enabled tick is serving-visible; enabling is an operator
        # step documented in the doc.
        from jobs.pdp_scope_backfill_cron import run_pdp_scope_backfill_tick
        _add_job(
            run_pdp_scope_backfill_tick,
            "cron",
            hour="*/6",
            minute=31,
            id="pdp_scope_backfill",
            replace_existing=True,
            misfire_grace_time=1800,
            coalesce=True,
            max_instances=1,
        )

        from jobs.catalog_row_trust_backfill_cron import (
            run_catalog_row_trust_backfill_tick,
            run_catalog_row_trust_crawl_fresh_recheck_tick,
        )
        _add_job(
            run_catalog_row_trust_backfill_tick,
            "cron",
            hour="*/6",
            minute=17,  # off the top of the hour to avoid contending with :00 crons
            id="catalog_row_trust_backfill",
            replace_existing=True,
            misfire_grace_time=1800,  # fire up to 30min late (post-restart) not skip
            coalesce=True,
            max_instances=1,
        )
        # CRAWL_FRESH decay recheck (services/catalog_row_trust_upserter), hourly:
        # a crawl-fresh row whose read aged past N is re-derived within the hour.
        # A bounded GIN-index read that writes nothing while no row carries the code.
        _add_job(
            run_catalog_row_trust_crawl_fresh_recheck_tick,
            "cron",
            minute=47,
            id="catalog_row_trust_crawl_fresh_recheck",
            replace_existing=True,
            misfire_grace_time=1800,
            coalesce=True,
            max_instances=1,
        )

        # ADR-012 Phase 1 slice 1 — agent_pdp_view convergent reconciler.
        # Sweeps stale/missing view rows back to catalog truth via the
        # canonical refresh primitive; bounded per run, stalest-first, with
        # a post-pass drift alarm (also on /__catalog_health). CRON trigger
        # for the same restart-starvation reason as the trust backfill; :43
        # offsets it from the :17 trust slots and the :00 crons so the two
        # 6-hourly catalog sweeps never contend on the shared Postgres.
        # Disable via AGENT_PDP_VIEW_RECONCILE_ENABLED=false without a deploy.
        from jobs.agent_pdp_view_reconciler_cron import (
            run_agent_pdp_view_reconcile_tick,
        )
        _add_job(
            run_agent_pdp_view_reconcile_tick,
            "cron",
            hour="*/6",
            minute=43,
            id="agent_pdp_view_reconcile",
            replace_existing=True,
            misfire_grace_time=1800,
            coalesce=True,
            max_instances=1,
        )

        # P1.13 — converge catalog_products.pdp_will_render with the live
        # predicate. #1604 shipped the column and both refresh entry points with
        # NO CALLER on purpose (per-writer invalidation was measured at ~14min
        # per 1,000-product sync and produces a biased trickle); this is the
        # drift reconciler that module asked for.
        #
        # :53 keeps it clear of the :17 trust slots, :43 agent_pdp_view and the
        # :00 crons — the three 6-hourly catalog sweeps must not contend on the
        # shared Postgres. Disable via PDP_WILL_RENDER_RECONCILE_ENABLED=false.
        from jobs.pdp_renderability_reconciler_cron import (
            run_pdp_will_render_reconcile_tick,
        )
        _add_job(
            run_pdp_will_render_reconcile_tick,
            "cron",
            hour="*/6",
            minute=53,
            id="pdp_will_render_reconcile",
            replace_existing=True,
            misfire_grace_time=1800,
            coalesce=True,
            max_instances=1,
        )

        # Onboarding→audit readiness: drain quality-backfill jobs enqueued at the
        # end of catalog sync. The scorer is deterministic (no LLM), so a 30s
        # interval is cheap; this populates product_quality_snapshot so a freshly
        # synced merchant becomes v3-audit-ready without any manual step.
        from services.product_quality_backfill_service import (
            process_next_quality_backfill_job,
        )
        _add_job(
            process_next_quality_backfill_job,
            "interval",
            seconds=30,
            id="quality_backfill_drain_tick",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )

        # Merchant catalog import (Shopify "Sync products"): drain the
        # platform_import_tasks queue. jobs/catalog_import_worker defined the
        # drainer but NOTHING called it — the only runner was the request-scoped
        # BackgroundTask in routes/merchant_api_extensions.py, which is not
        # retried and dies with the process on a Cloud Run revision swap or
        # scale-down, stranding the row `pending` forever. The endpoint still
        # kicks its task off for interactive latency; both paths now go through
        # an atomic claim (db.platform_import_tasks.claim_import_task) so the
        # two firing at once cannot import the same catalog twice.
        # 30s matches quality_backfill_drain_tick; one task per fire, and
        # max_instances=1 keeps a slow import from stacking ticks.
        #
        # ON by default; CATALOG_IMPORT_DRAIN_ENABLED=false is the kill switch.
        # It shipped dormant (#1964) while the credential resolver could still
        # hand a disconnected merchant the PLATFORM's store; #1989 closed that,
        # and with it closed a dormant drain protects nothing while rows keep
        # stranding on every revision swap. Unlike catalog_onboard_queue_drain
        # and payment_reconcile_tick above, this is not autonomous work — it
        # drains imports merchants explicitly requested. Rationale in
        # jobs.catalog_import_worker._catalog_import_drain_enabled.
        # Scoped to source_type='connector'/connector='shopify'; any other row in
        # the table is left over from importers removed in Dec 2026.
        from jobs.catalog_import_worker import (
            _catalog_import_drain_enabled,
            run_catalog_import_drain_tick,
            run_catalog_import_stale_reaper_tick,
        )
        _add_job(
            run_catalog_import_drain_tick,
            "interval",
            seconds=30,
            id="catalog_import_drain_tick",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )

        # Backstop for the above. A run cut by its DEADLINE recovers itself —
        # _process_import_task_record shields a `retry_scheduled` write on
        # CancelledError — but a process that simply dies (revision swap,
        # scale-down, OOM) never reaches that handler and leaves the row
        # `running`, which get_next_scheduled_task never reconsiders and the
        # endpoint's de-dupe branch reports as "already in progress". Own job
        # rather than a step inside the drain tick, because that tick can
        # legitimately be busy for ten minutes and recovery must not wait behind
        # it.
        _add_job(
            run_catalog_import_stale_reaper_tick,
            "interval",
            seconds=300,
            id="catalog_import_stale_reaper",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=120,
        )

        # Catalog sync drain (catalog_sync_jobs): the step BEFORE the quality
        # backfill above. `create_catalog_sync_job` writes a pending row from a
        # request handler — POST /integrations/shopify/products/sync, the Shopify
        # products/* + inventory_levels/update webhook, POST /v1/catalog/sync/jobs
        # and the admin reconcile route — and this tick runs it. Those rows used
        # to be run by a FastAPI BackgroundTask in the `web` process instead: no
        # retry, no supervision, and a revision swap between the 200 and the
        # task's end dropped the ingest with a `pending`/`running` row as the
        # only trace. (2026-08-29: a second merchant's ingest failed inside
        # that task after the endpoint had answered 200
        # catalog_ingest_queued=true; the `failed` row was the only record.)
        #
        # Same shape as catalog_import_drain_tick above: one job per fire, 30s,
        # max_instances=1, a code-default-ON kill switch checked inside the
        # tick (CATALOG_SYNC_DRAIN_ENABLED=false), and a separate stale reaper
        # that is NOT gated on that switch.
        from services.catalog_sync_drain import (
            run_catalog_sync_drain_tick,
            run_catalog_sync_stale_reaper_tick,
        )
        _add_job(
            run_catalog_sync_drain_tick,
            "interval",
            seconds=30,
            id="catalog_sync_drain_tick",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
        _add_job(
            run_catalog_sync_stale_reaper_tick,
            "interval",
            seconds=300,
            id="catalog_sync_stale_reaper",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=120,
        )

        # Pending-payment reconcile sweep: safety net behind the Stripe webhook.
        # Re-checks orders still awaiting_payment but already carrying a PSP
        # reference and finalizes the ones the PSP says actually succeeded, so a
        # missing/mis-correlated webhook can't strand a real charge. 5min keeps
        # recovery latency low without hammering the PSP API. The tick is DORMANT
        # unless PAYMENT_RECONCILE_SWEEP_ENABLED is set — it auto-finalizes
        # payments, so enable deliberately.
        from services.payment_reconcile import run_payment_reconcile_tick
        _add_job(
            run_payment_reconcile_tick,
            "interval",
            seconds=300,
            id="payment_reconcile_tick",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=120,
        )

        # Durable merchant-order sync queue (migration 207). Replaces
        # `background_tasks.add_task` on the refund path, where a dropped task
        # left no state any reconciler could find. 30s keeps merchant-visible
        # refund state close to real time; the claim is SKIP LOCKED so a second
        # drainer would be safe, and `_add_job` already restricts this to the
        # production worker. NOT flag-gated: unlike the reconcile sweep this
        # only acts on rows a request explicitly enqueued, so a drainer cannot
        # invent work — and gating it would recreate
        # the silent-loss failure it exists to remove.
        from services.merchant_order_sync_drain import (
            run_merchant_order_sync_lease_reaper_tick,
            run_merchant_order_sync_worker_tick,
        )
        _add_job(
            run_merchant_order_sync_worker_tick,
            "interval",
            seconds=30,
            id="merchant_order_sync_worker_tick",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=60,
        )
        _add_job(
            run_merchant_order_sync_lease_reaper_tick,
            "interval",
            seconds=60,
            id="merchant_order_sync_lease_reaper",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )

        # Makes `paid_missing_merchant_order_count` an actual signal. It has
        # carried `page_if_greater_than_zero_for_live_merchants` since #1967
        # while being served only by an admin pull that nothing scrapes — and
        # the durable-queue work leaned on it three times as the standing trace
        # for a create that cannot be retried. Read-only, so not flag-gated.
        from services.merchant_order_gap_alert import run_merchant_order_gap_alert_tick
        _add_job(
            run_merchant_order_gap_alert_tick,
            "interval",
            seconds=900,
            id="merchant_order_gap_alert",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )

        # R-03 (FIX_PLAN): a read-only freshness check over the protocol directory that writes alert
        # lines. REGISTERED ONLY WHILE ITS FLAG IS ON, so with the flag off the registered job set (and
        # /__scheduler_health) is exactly what it was. A flag change is an env change, i.e. a new
        # revision, so a registration-time read is the same as a per-tick one here.
        #
        # CRON not `interval`: the worker redeploys on every merge, and an interval clock restarts
        # with it (see the merchant_purchasability_sweep note in the module docstring), which would
        # starve the check and make its went-silent policy page with the job healthy. Hourly at
        # :34 (services/freshness_clock_check.py says why that minute).
        from services import freshness_clock_check
        if freshness_clock_check.directory_check_enabled():
            _add_job(
                freshness_clock_check.run_freshness_directory_check_tick,
                "cron",
                minute=freshness_clock_check.DIRECTORY_CRON_MINUTE,
                id=freshness_clock_check.DIRECTORY_JOB_ID,
                replace_existing=True,
                misfire_grace_time=freshness_clock_check.DIRECTORY_MISFIRE_GRACE_SECONDS,
                coalesce=True,
                max_instances=1,
            )

        # Repairs orders whose merchant-order create was never QUEUED — an
        # enqueue lost to a DB failure, or an order predating the queue. It
        # ENQUEUES rather than creating, and skips any order that already has a
        # create job in any state, so it cannot re-attempt work the queue owns.
        #
        # Flag-gated anyway: it writes on the money path, and its first prod
        # run will pick up the pre-queue backlog. Arm it deliberately after a
        # `--dry-run` has sized that.
        from jobs.agentic_commerce_reconciliation import (
            run_merchant_order_create_reconcile_tick,
        )
        _add_job(
            run_merchant_order_create_reconcile_tick,
            "interval",
            seconds=900,
            id="merchant_order_create_reconcile",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=120,
        )

        # B1 official-domain seeding + liveness. DORMANT unless
        # OFFICIAL_DOMAIN_LIVENESS_ENABLED is set (the tick checks the flag
        # itself, like identity_reconcile_sweep below): the first prod run
        # seeds merchant_official_domains for EVERY merchant, and
        # official_domains is a comparability field, so it moves attribution
        # and makes the next re-audit of every merchant non-comparable.
        # Arm it after a dry run has sized the seed.
        from jobs.official_domain_liveness import (
            liveness_job_enabled,
            run_official_domain_liveness_tick,
        )
        _add_job(
            run_official_domain_liveness_tick, "interval", hours=6,
            id="official_domain_liveness", replace_existing=True,
            coalesce=True, max_instances=1, misfire_grace_time=120,
        )

        # ADR-010 D-2 Phase B: weekly catalog identity-reconcile sweep —
        # classify -> propose -> auto-apply ONLY the mechanical allowlist
        # (same_url_dup, junk_url) -> review batches for the rest -> alert
        # if a duplication gauge rises. DORMANT unless
        # ENABLE_IDENTITY_RECONCILE_SWEEP is set (the tick checks the flag
        # itself), so enable deliberately.
        # docs/plans/adr010_d2_catalog_reconciliation_at_scale.md.
        from services.identity_reconcile_sweep import (
            run_identity_reconcile_sweep_tick,
        )
        _add_job(
            run_identity_reconcile_sweep_tick,
            "cron",
            day_of_week="mon",
            hour=4,
            minute=30,
            id="identity_reconcile_sweep",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=21600,  # fire up to 6h late rather than skip a week
        )

        if allowlist_source != job_allowlist.SOURCE_UNSET:
            _report_allowlist(allowlist, seen_job_ids, worker_enabled, scheduler)

        scheduler.start()
        _SCHEDULER = scheduler

        # SELF-HEAL + DIAGNOSE the silent-stall class. `scheduler.start()` can
        # leave the scheduler in STATE_PAUSED (its `running` property is still
        # True), or otherwise fail to compute next_run_time for its jobs — in
        # both cases every job has next_run_time=None and NOTHING ever fires,
        # while /__scheduler_health reports "running:True". Detect it, resume if
        # paused, and record the outcome for the health endpoint.
        _BOOT_ERROR = None
        try:
            from apscheduler.schedulers.base import STATE_PAUSED

            resumed = False
            if getattr(scheduler, "state", None) == STATE_PAUSED:
                logger.warning(
                    "audit_scheduler: came up PAUSED (running property masks it) "
                    "— resuming so jobs actually fire"
                )
                scheduler.resume()
                resumed = True

            all_jobs = scheduler.get_jobs()
            fireable = [j for j in all_jobs if getattr(j, "next_run_time", None) is not None]
            _BOOT_DIAG = {
                "state": getattr(scheduler, "state", None),
                "resumed_from_paused": resumed,
                "job_count": len(all_jobs),
                "fireable_job_count": len(fireable),
            }
            if all_jobs and not fireable:
                # Registered but not schedulable — the exact silent stall. Surface
                # loudly; logs are filtered on prod so the health endpoint carries it.
                logger.error(
                    "audit_scheduler: %d jobs registered but NONE have a "
                    "next_run_time (state=%s) — scheduler is firing NOTHING",
                    len(all_jobs), getattr(scheduler, "state", None),
                )
        except Exception as diag_exc:  # noqa: BLE001 — diagnostics must never break boot
            logger.warning("audit_scheduler: self-heal/diag failed: %s", diag_exc)

        logger.info(
            "audit_scheduler: started with daily_audit_check (03:00 UTC) "
            "+ nightly_index_health (04:00 UTC) "
            "+ audit_run_worker_tick (10s) "
            "+ audit_run_lease_reaper (60s) "
            "+ executor_run_worker_tick (5s) "
            "+ executor_run_lease_reaper (60s) "
            "+ verification_run_worker_tick (30s) "
            "+ verification_run_lease_reaper (60s) "
            "+ external_seed_catalog_materialization (15min, ACTIVE) "
            "+ metering_expire_reservations (5min, ACTIVE) "
            "+ stamp_attribution_reaper (5min, ACTIVE) "
            "+ gmv_aggregation_daily (02:00 UTC, ACTIVE) "
            "+ gmv_invoice_credit_daily (02:15 UTC, pending credits only) "
            "+ agent_share_accrual_daily (02:30 UTC, flag AGENT_SHARE_ACCRUAL_ENABLED) "
            "+ cps_commission_accrual_daily (02:45 UTC, PAUSED, and flag CPS_COMMISSION_ACCRUAL_ENABLED) "
            "+ invoice_generation_monthly (day 2 03:00 UTC, PAUSED, and flag "
            "INVOICE_GENERATION_MONTHLY_ENABLED resolved now as %s) "
            "+ partner_settlement_monthly (day 3 04:00 UTC, PAUSED, and flag "
            "PARTNER_SETTLEMENT_MONTHLY_ENABLED resolved now as %s) "
            "+ settlement_file_generate (day 5 02:00 UTC, ACTIVE) "
            "+ settlement_file_transfer (day 10 02:00 UTC, DORMANT unless "
            "SETTLEMENT_FILE_TRANSFER_ENABLED is literally 'true' — resolved now as %s) "
            "+ catalog_row_trust_backfill (cron */6h :17, ACTIVE) "
            "+ agent_pdp_view_reconcile (cron */6h :43, ACTIVE) "
            "+ cafe24_reconciliation (15min, flag-gated CAFE24_RECONCILIATION_ENABLED) "
            "+ payment_reconcile_tick (5min, flag-gated PAYMENT_RECONCILE_SWEEP_ENABLED) "
            "+ merchant_order_sync_worker_tick (30s, ACTIVE) "
            "+ merchant_order_sync_lease_reaper (60s, ACTIVE) "
            "+ merchant_order_gap_alert (15min, ACTIVE) "
            "+ merchant_order_create_reconcile (15min, flag-gated "
            "MERCHANT_ORDER_CREATE_RECONCILE_ENABLED) "
            "+ identity_reconcile_sweep (Mon 04:30 UTC, flag-gated ENABLE_IDENTITY_RECONCILE_SWEEP) "
            # RAW VALUE AND PARSED POSTURE, both, for the same reason the
            # drain line below carries a resolved posture — and one more.
            # `liveness_job_enabled` arms on the LITERAL string "true", so
            # OFFICIAL_DOMAIN_LIVENESS_ENABLED=1 (or "yes", or "True " with a
            # stray space, which does strip and lower fine, or "TRUE" which
            # also arms) is an operator who believes they armed a job that is
            # still parked. Printing only the posture hides the typo; printing
            # only the raw value makes every reader re-derive the rule. The
            # first prod run of this job seeds merchant_official_domains for
            # every merchant in the catalog and makes each of their next
            # re-audits non-comparable, so "did I actually arm it?" has to be
            # answerable from the boot line alone.
            "+ official_domain_liveness (6h, DORMANT unless "
            "OFFICIAL_DOMAIN_LIVENESS_ENABLED is literally 'true' — raw %r, "
            "resolved now as %s) "
            # Both listed so a mistyped kill switch is not indistinguishable from
            # a working one: the drain resolves its flag per-run and returns
            # {"reason": "disabled"} silently, so this line is the one place an
            # operator can see what posture the process booted with.
            "+ catalog_import_drain_tick (30s, ON by default; kill switch "
            "CATALOG_IMPORT_DRAIN_ENABLED=false — resolved now as %s) "
            "+ catalog_import_stale_reaper (5min, ACTIVE, not flag-gated)",
            "ON" if money_job_enabled(INVOICE_GENERATION_MONTHLY_FLAG) else "OFF",
            "ON" if money_job_enabled(PARTNER_SETTLEMENT_MONTHLY_FLAG) else "OFF",
            "ON" if money_job_enabled(SETTLEMENT_FILE_TRANSFER_FLAG) else "OFF",
            os.getenv("OFFICIAL_DOMAIN_LIVENESS_ENABLED"),
            "ON" if liveness_job_enabled() else "OFF",
            "ON" if _catalog_import_drain_enabled() else "OFF",
        )
    except Exception as exc:  # noqa: BLE001
        _BOOT_ERROR = repr(exc)
        logger.warning(
            "audit_scheduler: start failed (continuing degraded): %s",
            exc,
        )


def _report_allowlist(allowlist, seen_job_ids, worker_enabled: bool, scheduler) -> None:
    """Boot-time report for an ACTIVE SCHEDULER_JOB_ALLOWLIST — a list, `*`, or the
    non-production fail-closed. Never called when it is unset (source "unset").

    Through the "pivota" logger at WARNING: prod leaves root at WARNING, so a module logger's
    lines here could be dropped, and "which jobs did this worker decline to start" is exactly the
    question someone arming a single-purpose worker needs answered from the logs alone.
    """
    from services import scheduler_job_allowlist as job_allowlist
    from utils.logger import logger as operator_logger

    # Only on a worker: with the worker gate off `_add_job` records no ids (and the
    # `if worker_enabled:` blocks never call it), so every entry would read as a typo.
    # allowlist None here means `*` (source "all"): no ids to check, but still an ACTIVE line.
    unknown = (
        job_allowlist.unknown_ids(allowlist, seen_job_ids)
        if worker_enabled and allowlist is not None else []
    )
    job_allowlist.record_unknown(unknown)
    if unknown:
        operator_logger.warning(
            "audit_scheduler: %s names %d id(s) that match no scheduler job or process loop: "
            "%s (matching is exact and case-sensitive; known ids are on /__scheduler_health "
            "and in docs/runbooks/scheduler_job_allowlist.md)",
            job_allowlist.ENV_VAR, len(unknown), unknown,
        )
    try:
        registered = sorted(j.id for j in scheduler.get_jobs())
    except Exception:  # noqa: BLE001 — a report must never break boot
        registered = []
    operator_logger.warning(
        "audit_scheduler: %s ACTIVE allowlist=%s worker_enabled=%s registered=%s "
        "skipped_by_allowlist=%d",
        job_allowlist.ENV_VAR,
        [job_allowlist.ALL_JOBS] if allowlist is None else sorted(allowlist),
        worker_enabled, registered,
        len(job_allowlist.skipped_ids()),
    )


async def restart_scheduler() -> dict:
    """Force a clean re-init of the scheduler without a redeploy: shut down the
    current instance (if any), clear the module state, and re-run
    start_scheduler(). Returns the post-restart diagnostics. Admin-triggered
    recovery lever for the silent-stall class."""
    global _SCHEDULER
    old = _SCHEDULER
    if old is not None:
        try:
            old.shutdown(wait=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("audit_scheduler: shutdown during restart failed: %s", exc)
    _SCHEDULER = None
    await start_scheduler()
    return scheduler_diagnostics()


# How long shutdown may wait for in-flight runs before cancelling them.
#
# SMALL ON PURPOSE, and the ceiling is not ours to choose: Cloud Run sends SIGTERM and then
# kills the container, and uvicorn is started with no --timeout-graceful-shutdown, so it waits
# on this lifespan indefinitely. Overrun the platform's grace and the process is SIGKILLed
# MID-DRAIN, before `database.disconnect()` has run -- losing the connection teardown to save a
# job is a strictly worse trade than cancelling the job.
#
# That sentence is only true because main.app_lifespan now calls shutdown_event() BEFORE
# shutdown(); when it was the other way round the pool was already closed by the time this
# ran, so the drain could not let a DB-touching job finish at all -- it just gave it a few
# seconds to fail its recording write. If that ordering is ever reverted, this budget argument
# stops holding and so does the drain.
# Set SCHEDULER_DRAIN_SECONDS=0 to restore the previous cancel-immediately behaviour.
# 3s, not 5. The drain now runs BEFORE `database.disconnect()`, so it and the pool close share
# one grace budget of roughly 10s -- 5s was half of it for a benefit that is almost entirely
# realised in the first second. The jobs this helps are the short ticks (an indexed query on an
# idle queue) which land in milliseconds; the ones that would use the full budget are the long
# drainers, and an audit run that "routinely runs >15 min" is not going to land in 5s either.
# So the extra 2s buys almost nothing and spends a fifth of the shutdown window.
_DRAIN_DEFAULT_SECONDS = 3.0
# An absolute ceiling on what the env var may ask for. Not a tuning limit — a blast-radius
# bound: the whole argument above is that overrunning the platform's grace loses
# `database.disconnect()`, so a value that does that is never what anyone meant. Chosen
# against Cloud Run's documented ~10s SIGTERM grace, leaving room for the rest of
# main.shutdown_event. A larger request is honoured up to here and says so.
_DRAIN_MAX_SECONDS = 8.0


def _read_drain_seconds() -> float:
    """SCHEDULER_DRAIN_SECONDS, parsed so a typo cannot cost more than the drain.

    THIS FUNCTION EXISTS BECAUSE THE ONE-LINER IT REPLACED WAS A LANDMINE. It was
    `float(os.getenv(...))` evaluated at IMPORT, so `SCHEDULER_DRAIN_SECONDS=5s` raised
    ValueError while this module was being imported — and main.py:891 imports it inside
    `except Exception`, which turns that into "audit_scheduler boot failed (continuing
    degraded ... no worker will drain them)". A typo in a shutdown-timing knob would have
    silently disabled EVERY cron and drainer on the worker. That is not a proportionate
    consequence, so nothing here may raise.
    """
    raw = (os.getenv("SCHEDULER_DRAIN_SECONDS") or "").strip()
    if not raw:
        return _DRAIN_DEFAULT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        logger.warning(
            "audit_scheduler: SCHEDULER_DRAIN_SECONDS=%r is not a number - using the "
            "default %.1fs. Set 0 to disable the shutdown drain.", raw, _DRAIN_DEFAULT_SECONDS,
        )
        return _DRAIN_DEFAULT_SECONDS
    # NON-FINITE FIRST, because the comparisons below cannot reject them: `nan <= 0` is
    # False AND `nan > _DRAIN_MAX_SECONDS` is False, so a value of `nan` would fall straight
    # through both guards and reach `asyncio.wait(timeout=nan)`, which never fires — shutdown
    # hangs until the platform kills the container. `inf` is caught by the ceiling below, but
    # is rejected here too so the reason in the log is the true one.
    if not math.isfinite(value):
        logger.warning(
            "audit_scheduler: SCHEDULER_DRAIN_SECONDS=%r is not a finite number - using the "
            "default %.1fs.", raw, _DRAIN_DEFAULT_SECONDS,
        )
        return _DRAIN_DEFAULT_SECONDS
    if value <= 0:
        return 0.0          # explicit opt-out
    if value > _DRAIN_MAX_SECONDS:
        logger.warning(
            "audit_scheduler: SCHEDULER_DRAIN_SECONDS=%s exceeds the %.1fs ceiling and would "
            "risk the container being killed mid-shutdown, losing database.disconnect(). "
            "Using %.1fs.", raw, _DRAIN_MAX_SECONDS, _DRAIN_MAX_SECONDS,
        )
        return _DRAIN_MAX_SECONDS
    return value


_DRAIN_SECONDS = _read_drain_seconds()

#: After the shutdown has cancelled what still ran: how long those runs get to end (`_let_cut_runs_end`), within the ceiling
#: above with the drain. A cut A2A step still writes for 3.5 s at most (a2a_rail_loop.CUT_SECONDS), then gives its claims back.
_CUT_RUNS_SECONDS = 4.5


async def _drain_running_jobs(seconds: float) -> None:
    """Wait, briefly, for in-flight scheduler runs to finish. Never raises."""
    if seconds <= 0:
        return
    try:
        from services.scheduler_job_runner import active_tasks
        tasks = active_tasks()
    except Exception as exc:  # noqa: BLE001
        logger.warning("audit_scheduler: could not read in-flight runs: %s", exc)
        return
    if not tasks:
        return
    # WARNING, not info: this process ships no logging config, so the root logger sits at
    # WARNING and every logger.info is dropped. A drain that only logged at info would be
    # invisible in exactly the situation someone is reading logs to understand.
    logger.warning("audit_scheduler: draining %d in-flight run(s), up to %.1fs", len(tasks), seconds)
    try:
        _done, pending = await asyncio.wait(tasks, timeout=seconds)
    except Exception as exc:  # noqa: BLE001
        logger.warning("audit_scheduler: drain failed, cancelling instead: %s", exc)
        return
    if pending:
        logger.warning(
            "audit_scheduler: %d run(s) still going after %.1fs - cancelling them",
            len(pending), seconds,
        )


async def _let_cut_runs_end(runs: set, spent: float) -> None:
    """Wait, briefly, for the runs the shutdown just cancelled. Never raises.

    `AsyncIOScheduler.shutdown` only ASKS for the cancels: they reach the runs in the loop's next turns, and what a cut run
    still writes then (a claim given back, a write resolved, a row requeued) needs the database pool, which
    main.shutdown_event closes as soon as `stop_scheduler` returns. Without this wait none of it was ever written: a purchase
    cut by a release stayed claimed for ten minutes, or was held for a person. Only runs really cancelled are waited for."""
    try:
        # The cancel goes through the run's wrapper first (scheduler_job_runner.run_isolated): a few turns of the loop, however
        # long each takes. A sleep of some milliseconds can be over before them (uvloop runs a due timer first).
        for _ in range(5):
            await asyncio.sleep(0)
        cut = {task for task in runs if not task.done() and task.cancelling()}
        if not cut:
            return
        _done, pending = await asyncio.wait(cut, timeout=max(1.0, min(_CUT_RUNS_SECONDS, _DRAIN_MAX_SECONDS - spent)))
        if pending:
            logger.warning("audit_scheduler: %d cancelled run(s) had not ended when the scheduler stopped", len(pending))
    except Exception as exc:  # noqa: BLE001
        logger.warning("audit_scheduler: cancelled runs not waited for: %s", exc)


async def stop_scheduler() -> None:
    """Shut the scheduler down, letting in-flight runs finish first if they can.

    WHY THIS IS NOT JUST `shutdown(wait=True)`, which is what this function used to claim
    it wanted. For an AsyncIOScheduler the `wait` argument IS A NO-OP. APScheduler 3.11's
    AsyncIOExecutor.shutdown says so in its own body -- "there is no way to honor wait=True
    without converting this method into a coroutine method" -- and then cancels every pending
    future regardless of the flag. So `wait=True` and `wait=False` are byte-identical here,
    and the old comment ("we prefer wait=True ... capped at 30s") described behaviour that
    could not exist: `shutdown()` takes no timeout either. Flipping the flag would have
    turned a visible mismatch into an invisible one.

    Draining therefore has to be done BY US, before handing control to APScheduler, and the
    runner already tracks the real asyncio.Tasks so no private state is touched.

    WHY IT IS WORTH DOING AT ALL. Since 2026-09-06 the worker is rolled on every push to main
    (15-34 merges/day), so this path now runs constantly rather than at a human's pace. Every
    cancelled in-flight run takes `run_isolated`'s wrapper-cancelled branch, which adopts it
    as a ZOMBIE: an ERROR log naming the #1754 wedge class, plus its DB connection terminated
    if it has not unwound within its cancel grace.
    Those are the right responses to a run that would not unwind; they are noise for an
    ordinary redeploy, and repeated dozens of times a day they teach people to ignore an
    error that elsewhere means something is genuinely stuck. THAT is the benefit, and it is
    the idle and short ticks that supply it.

    What this does NOT promise: that a tick with real work will land. `payment_reconcile_tick`
    is 50 orders x (PSP verify + finalize + Shopify order); `merchant_order_sync_worker_tick`
    is 20 jobs x 2 Shopify calls at 10s timeouts. Neither finishes in 3s, and neither was ever
    going to — they are cancelled at the cap exactly as before. Read this as "settlement runs
    are now safe from redeploys" and it will mislead you.

    Best-effort throughout: nothing here may raise, and nothing may hang.
    """
    global _SCHEDULER
    sched = _SCHEDULER
    if sched is None:
        return
    began, running = time.monotonic(), set()
    try:
        # PAUSE FIRST. Without it the timer keeps firing during the drain and we would be
        # waiting on a set of runs that grows while we wait.
        try:
            sched.pause()
        except Exception as exc:  # noqa: BLE001
            logger.warning("audit_scheduler: pause before drain failed: %s", exc)
        # A run that keeps looking for work through its interval takes nothing new from here on, so the drain
        # below waits only for what it already has in hand.
        try:
            from services.scheduler_job_runner import begin_closing

            begin_closing()
        except Exception as exc:  # noqa: BLE001
            logger.warning("audit_scheduler: runs not told that the scheduler stops: %s", exc)
        await _drain_running_jobs(_DRAIN_SECONDS)
    except Exception as exc:  # noqa: BLE001
        logger.warning("audit_scheduler: stop error: %s", exc)
    finally:
        # SHUTDOWN GOES IN THE `finally`, and this is not tidiness. The drain introduced an
        # await into a function that used to be entirely synchronous, so a CancelledError can
        # now land in the middle of it — and CancelledError is not an Exception, so it would
        # sail past the handler above, SKIP the shutdown, and still hit `_SCHEDULER = None`
        # below. That leaves APScheduler RUNNING with its timer armed and no reference left to
        # stop it, while shutdown_event's own `finally` closes the pool underneath it.
        # Measured, not theorised: `sched.calls == ['pause']` with `_SCHEDULER is None`.
        #
        # main.py:911's `finally: await database.disconnect()` was added in the same review
        # round on exactly this premise; this is the same premise applied one level down.
        try:
            from services.scheduler_job_runner import active_tasks

            running = active_tasks()
        except Exception as exc:  # noqa: BLE001
            logger.warning("audit_scheduler: could not read the runs that are cut: %s", exc)
        try:
            # Whatever is still running is cancelled here, exactly as before.
            sched.shutdown(wait=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("audit_scheduler: shutdown error: %s", exc)
        try:
            from services.scheduler_job_runner import end_closing

            end_closing()
        except Exception as exc:  # noqa: BLE001
            logger.warning("audit_scheduler: closing mark not cleared: %s", exc)
        _SCHEDULER = None
    # Not in the `finally`: a stop that is itself cancelled has no time left to give.
    await _let_cut_runs_end(running, time.monotonic() - began)

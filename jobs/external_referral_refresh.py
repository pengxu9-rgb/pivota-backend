"""Re-read the price and availability of the external seeds we serve.

ARMED. Cloud Scheduler `external-referral-refresh-cron` (us-west1, `15 5 * * *` UTC) invokes the
Cloud Run job `external-referral-refresh`, which runs `--limit 4000 --budget-seconds 3300` on
subnet `pivota-crawl` — the reserved crawl-egress NAT, without which most brand hosts answer a bot
challenge. Verified running daily 2026-09-06. (This docstring previously said "nothing schedules
this"; that was true when written and is not now. A GitHub Actions cron remains impossible — Cloud
SQL `pivota-pg` is private-IP only, so a runner has no route to the DB, `tests/test_run_oneoff_job.py`.)

WHAT THE JOB DOES NOT DO, and why the exit code matters. It refreshes `external_product_seeds`.
The search/offers lane reads the seed, so it sees fresh prices; the PDP (`agent_pdp_view`) and the
index's `serving_eligible.has_price` gate read `catalog_offers`, which is re-projected only when
`EXTERNAL_OFFER_DUAL_WRITE_ENABLED` is armed (see
`routes/employee_products._project_refreshed_seed_to_serving_surfaces`). With that flag off this
job runs green while a quarter of the catalogue serves a stale price on the product page.

The image is pinned on the Cloud Run job and does NOT auto-deploy on merge — a change here ships
only when someone rebuilds and updates the job.

Usage:

    python3 -m jobs.external_referral_refresh --limit 500 [--budget-seconds 3300] [--host-concurrency 4]
        [--global-rps 0.5] [--max-new-hosts-per-minute 6] [--ip-throttle-cooldown-seconds 900]

STRICT GLOBAL PACING (2026-10-16). Cloudflare challenge-listed the crawl NAT address after nights of
2.5-4.0 origin reads/s from it; `--host-concurrency` capped hosts in flight but nothing capped the
IP. Every origin request now also waits on one shared bucket (`services.crawl_global_pacer`,
`--global-rps`, `--max-new-hosts-per-minute`), and the IP breaker trips earlier, on 3 hosts
answering a Cloudflare challenge within 120 s, first into a cool-down at half rate and only on its
second trip out of the run (`crawl_ip_throttle.StagedIpThrottleBreaker`).

NO KNOB HAS AN "OFF" VALUE (2026-10-17 review). `--global-rps`, `--max-new-hosts-per-minute`,
`--budget-seconds` and their env vars resolve through `crawl_global_pacer.resolve_setting`: 0, a
negative, NaN or garbage logs an ERROR and uses the default; the rate is clamped to [0.05, 1.0] and
the new-host cap rounds up to at least 1. The one kill switch is `CRAWL_GLOBAL_PACER_DISABLED=true`,
the exact word (any case): `1`, `yes`, `on` or anything else is unreadable, logged at ERROR, and the
run stays paced. There is no per-lane alias. It logs at ERROR on every run and still leaves the
breaker's cool-down, its stop and the budget's deadline in force.

A FIRST TRIP LATE IN THE RUN ENDS IT AS A BUDGET STOP, EXIT 1, NOT 3 (review L3). The cool-down is
900 s and the default budget 3,300 s, so a first trip after ~2,400 s leaves a cool-down that ends past
the budget. The run does not wait into the 3,600 s task timeout for it: it stops starting rows
(`stopped_early`, `skipped_for_budget`), and `budget_reach` is usually under `min_budget_reach`, so
the night reports `degraded` and exits 1. `breaker_trips: 1`, `cooldowns: 1` and the IP_THROTTLE line
say what happened; read them before reading a 1 as "slow hosts". Exit 3 (`ip_throttled`) is only the
SECOND trip. Likewise a request whose global slot falls past the deadline is refused, not sent: the
row is deferred unstamped and counted in `skipped_for_budget`.

ROWS THE PACER REFUSED ARE NEVER STAMPED (review M1). When the breaker's final trip or the budget
stops the pacer, a row already in flight gets `GlobalPaceStopped` instead of a request;
`resolve_external_offer` and `_refresh_external_seed_by_id` re-raise it (no cached snapshot is
written, `last_crawl_attempt_at` is untouched), and the batch counts the row in
`skipped_for_ip_throttle` or `skipped_for_budget`, so it leads tomorrow's queue.

COVERAGE, measured 2026-09-27 (image 8f7605b1e, serial): 3,282 rows in 3,300s, 2,220 origin
reads, a ~12-day cycle over ~23.8k active seeds. The launch target is every SERVED seed re-read
within 3 days. Three levers, all in this job: the queue puts served, stale seeds first and skips
suppressed, quarantined and retired ones (`get_external_referral_refresh_candidate_seed_ids`); a
host that gives no answer five rows in a row stops costing rows (`_host_unreachable_trip`); and
`--host-concurrency` reads several hosts at once while each host still sees one request at a
time, paced by `crawl_politeness` as before.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import time
from typing import Any, Dict, Optional

from config.settings import settings
from db.database import database
from jobs.deal_code_maintenance import run_deal_code_maintenance_steps
from routes.employee_products import _refresh_external_seed_by_id
from services import deal_code_capture
from services import deal_code_retention
from services import deal_code_verifier
from services import shopify_edge_pacer
from services.external_referral_readiness import run_external_referral_refresh_batch


logger = logging.getLogger(__name__)

# Default-unchanged cutover switch: keeps retention and verification inside this job until
# `jobs.deal_code_maintenance` is scheduled and verified, then set strictly to "false".
DEAL_MAINTENANCE_FLAG = "EXTERNAL_REFERRAL_REFRESH_DEAL_MAINTENANCE_ENABLED"


def deal_maintenance_enabled() -> bool:
    """True unless EXTERNAL_REFERRAL_REFRESH_DEAL_MAINTENANCE_ENABLED is strictly 'false' (any case)."""
    raw = os.getenv(DEAL_MAINTENANCE_FLAG)
    if raw is None or not raw.strip():
        return True
    value = raw.strip().lower()
    if value == "true":
        return True
    if value == "false":
        return False
    logger.warning(
        "external referral refresh: unrecognized %s=%r (expected 'true' or 'false'); "
        "keeping deal maintenance enabled",
        DEAL_MAINTENANCE_FLAG,
        raw,
    )
    return True


async def _refresh_unbounded(
    seed_id: str, *, catalogue_read: Any = None, page_read_column: bool = False
) -> Dict[str, Any]:
    """The batch's patience is UNBOUNDED, and it has to say so.

    `crawl_politeness` refuses a slot further out than the caller allows, and the default
    ceiling (CRAWL_MAX_WAIT_SECONDS, 10s) exists for the interactive route where a human is
    waiting. In a batch that ceiling is actively harmful: most of the backoff curve sits
    beyond it, so a host that has 429'd a couple of times can never be waited for. The
    refusal surfaces as a generic failure, every remaining row on that host resolves in
    milliseconds, and the run reports them as unreadable when in fact we declined to wait.

    `max_wait=0` disables the ceiling (`crawl_politeness.before_request`: the refusal is
    guarded on `ceiling > 0`). The pacing itself is unchanged — we still wait our turn; we
    simply stop giving up on the turn. The sibling destination sweep already does this.

    UNBOUNDED PATIENCE IS NOT UNBOUNDED TIME, and it used to be. `max_wait=0` removed the only
    ceiling that ever clamped a host's `Crawl-delay`, so one host serving `Crawl-delay: 86400`
    made a single row sleep 24h and pushed every remaining row on that host a day out.
    `CRAWL_MAX_ROBOTS_DELAY_SECONDS` now bounds what any ONE row here can cost, and
    `--budget-seconds` bounds the run. Both are prerequisites for ever putting this job on a
    schedule.

    NOR IS IT PATIENCE FOR ONE HOST AT THE EXPENSE OF ALL THE OTHERS. The loop is serial, so every
    second spent waiting out one host's hold is a second no other host is read. On 09-20/21/22
    fentybeauty.com's 429 cycle (x9 up to the 300s cap, one request through, repeat) spent the
    entire 3300s budget and the run refreshed 81-85 of 4,000 rows. The batch now stops asking a
    host once it has answered `EXTERNAL_REFERRAL_REFRESH_HOST_BLOCK_TRIP` 429/503s in a row
    (`services.external_referral_readiness.host_backoff_tripped`). That is strictly MORE polite,
    not less — the host gets no further requests this run — and its rows stay unstamped at the
    head of tomorrow's queue. Per-row patience is unchanged.

    `catalogue_read` is the batch's catalogue price lane handing over this seed's entry from its host's
    `/products.json` (EXTERNAL_REFERRAL_REFRESH_CATALOGUE_ENABLED, default off); without it the page is
    read as always. `page_read_column` (the lane's run found `last_page_read_at`) is passed through.
    """
    kwargs: Dict[str, Any] = {}
    if catalogue_read is not None:
        kwargs["catalogue_read"] = catalogue_read
    if page_read_column:
        kwargs["page_read_column"] = True
    return await _refresh_external_seed_by_id(seed_id, max_wait=0, **kwargs)


async def run_daily_external_referral_refresh(
    *,
    limit: int = 500,
    budget_seconds: Optional[float] = None,
    host_concurrency: Optional[int] = None,
    ip_throttle_trip_hosts: Optional[int] = None,
    ip_throttle_window_seconds: Optional[float] = None,
    ip_throttle_enabled: Optional[bool] = None,
    global_rps: Optional[float] = None,
    max_new_hosts_per_minute: Optional[float] = None,
    ip_challenge_trip_hosts: Optional[int] = None,
    ip_challenge_window_seconds: Optional[float] = None,
    ip_throttle_cooldown_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    started = time.monotonic()
    if settings.deal_code_capture_shadow:
        # The counters are per run: a process that runs the job twice must not report the first run again.
        deal_code_capture.reset_stats()
    summary = await run_external_referral_refresh_batch(
        refresh_seed_by_id=_refresh_unbounded,
        limit=limit,
        budget_seconds=budget_seconds,
        host_concurrency=host_concurrency,
        ip_throttle_trip_hosts=ip_throttle_trip_hosts,
        ip_throttle_window_seconds=ip_throttle_window_seconds,
        ip_throttle_enabled=ip_throttle_enabled,
        global_rps=global_rps,
        max_new_hosts_per_minute=max_new_hosts_per_minute,
        ip_challenge_trip_hosts=ip_challenge_trip_hosts,
        ip_challenge_window_seconds=ip_challenge_window_seconds,
        ip_throttle_cooldown_seconds=ip_throttle_cooldown_seconds,
    )
    if shopify_edge_pacer.enabled():
        # Only with the flag on, so the summary is unchanged while the pacer is dark. Every fetch
        # of this job reaches the shared budget through `crawl_politeness.await_slot`.
        summary["shopify_edge_pacer"] = shopify_edge_pacer.stats()
    if settings.deal_code_capture_shadow:
        # ADR-027 code collection, shadow: what the promo regions of the pages this run read printed.
        summary["deal_code_capture"] = deal_code_capture.stats()
    # ADR-027 Q18 retention and ADR-027 D3 verifier, gated by EXTERNAL_REFERRAL_REFRESH_DEAL_MAINTENANCE_ENABLED
    # (default unchanged: runs here until cut over to standalone `jobs.deal_code_maintenance`).
    # Retention runs whatever DEAL_CODE_CAPTURE_WRITE says; verifier is off unless its flags, key, and https URL are
    # set and runs after retention inside the job's task timeout (review P2-2).
    if deal_maintenance_enabled():
        summary.update(
            await run_deal_code_maintenance_steps(
                started=started,
                verifier_deadline_offset=verifier_deadline_seconds(),
                retention_runner=deal_code_retention.run,
                verifier_runner=deal_code_verifier.run,
            )
        )
    else:
        logger.warning(
            "external referral refresh: %s=false; skipping inline deal code retention and verifier "
            "(owned by jobs.deal_code_maintenance)",
            DEAL_MAINTENANCE_FLAG,
        )
    return summary


# The Cloud Run task timeout (infra/gcp/setup_scheduler.sh: --task-timeout 3600s) and what the verifier step leaves
# for everything after it (the summary, the stdout lines, the exit). The verifier starts no cart past
# started + (timeout - margin).
TASK_TIMEOUT_SECONDS_DEFAULT = 3600
VERIFIER_DEADLINE_MARGIN_SECONDS = 120


def verifier_deadline_seconds() -> float:
    """Seconds from the start of the run by which the verifier step must be done. The task timeout comes from
    EXTERNAL_REFERRAL_REFRESH_TASK_TIMEOUT_SECONDS when it is a whole number of seconds from 600 to 86400, else 3600."""
    try:
        timeout = int((os.getenv("EXTERNAL_REFERRAL_REFRESH_TASK_TIMEOUT_SECONDS") or "").strip())
    except ValueError:
        timeout = TASK_TIMEOUT_SECONDS_DEFAULT
    if not 600 <= timeout <= 86400:
        timeout = TASK_TIMEOUT_SECONDS_DEFAULT
    return float(timeout - VERIFIER_DEADLINE_MARGIN_SECONDS)


# Exit codes. Both non-zero ones fail the Cloud Run execution, so an alert on a failed execution
# fires for either; the code (and the log line before it) says which it was.
EXIT_OK = 0
EXIT_DEGRADED = 1
# A shared edge (Shopify's, on 09-30) throttled our egress IP and the run stopped asking the hosts
# that throttled it (`services.crawl_ip_throttle`). Distinct from 1 because the fix is different: nothing on
# our side is broken, the crawl rate from one IP is. Not 2, which argparse uses for bad arguments.
EXIT_IP_THROTTLED = 3


PRICE_REFRESH_KEYS = (
    "price_changed",
    "price_unchanged",
    "price_filled",
    "price_unavailable",
    "price_skipped_non_positive",
    "price_skipped_incomplete_pair",
    "price_skipped_currency_mismatch",
    "price_skipped_unreadable",
    "price_not_read",
    "availability_not_read",
    "price_unreadable_reasons",
    "price_unreadable_top_hosts",
    # Rows whose price was NOT re-read because their host answered HTTP 423 three times in a row
    # (`_HOST_LOCKED_TRIP_DEFAULT`): beside the price outcomes, since they are prices left as they were.
    "skipped_for_host_423",
    "host_423_stamped",
)


def handleless_read_line(summary: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The run's handle-less read decisions, as the one `HANDLELESS_READ` log line carries them, or None when the
    run decided none (the flag is off, or no row's served URL lacked a handle)."""
    block = summary.get("handleless_read")
    if not isinstance(block, dict) or not (block.get("totals") or {}).get("decided"):
        return None
    return block


def ambiguous_price_line(summary: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The run's ambiguous-price guard decisions (EXTERNAL_SEED_AMBIGUOUS_PRICE_GUARD), as the one `AMBIGUOUS_PRICE`
    log line carries them, or None when the flag is off or the run decided no row."""
    block = summary.get("ambiguous_price")
    if not isinstance(block, dict) or not (block.get("totals") or {}).get("decided"):
        return None
    return block


def unconfirmed_hide_line(summary: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The run's unconfirmed-dead hide (EXTERNAL_SEED_DEAD_UNCONFIRMED_HIDE), as the one `UNCONFIRMED_HIDE` log
    line carries it, or None when the flag is off or the run recorded no observation."""
    block = summary.get("unconfirmed_hide")
    if not isinstance(block, dict) or block.get("mode") == "off" or not (block.get("totals") or {}).get("observed"):
        return None
    return block


def price_refresh_line(summary: Dict[str, Any]) -> Dict[str, Any]:
    """The run's price outcomes, as the one `PRICE_REFRESH` log line carries them."""
    line = {key: summary.get(key) for key in PRICE_REFRESH_KEYS}
    if "price_skipped_ambiguous" in summary:
        # The ambiguous-price guard's own bucket, only with its flag on or in shadow.
        line["price_skipped_ambiguous"] = summary["price_skipped_ambiguous"]
    return line


def ip_throttle_line(summary: Dict[str, Any]) -> Dict[str, Any]:
    """The IP breaker's outcome and the 429/503 diagnostics, as the `IP_THROTTLE` line carries them."""
    keys = [k for k in summary if k.startswith("ip_throttle")]
    keys += ["skipped_for_ip_throttle", "throttle_diagnostics", "status", "status_without_ip_throttle"]
    # The global pacer and the staged breaker (2026-10-16): what rate the run ran at, how long it
    # waited for it, and whether it tripped, cooled down and resumed.
    keys += [
        "global_rps", "final_rate", "global_pacer_disabled", "max_new_hosts_per_minute", "paced_requests",
        "new_hosts_contacted", "paces_waited_seconds", "breaker_trips", "breaker_trip_events",
        "cooldowns", "cooldown_seconds",
    ]
    return {key: summary.get(key) for key in keys}


def main() -> int:
    parser = argparse.ArgumentParser(description="Refresh active external referral seeds for runtime gating.")
    parser.add_argument("--limit", type=int, default=500, help="Maximum number of referral seeds to refresh")
    parser.add_argument(
        "--budget-seconds",
        type=float,
        default=None,
        help=(
            "Wall-clock ceiling for the run; stop starting rows once it is spent. "
            "Defaults to EXTERNAL_REFERRAL_REFRESH_BUDGET_SECONDS, then to "
            "services.external_referral_readiness.EXTERNAL_REFERRAL_REFRESH_BUDGET_SECONDS (3300). "
            "Must be > 0: 0, negative or garbage is logged at ERROR and the default is used."
        ),
    )
    parser.add_argument(
        "--host-concurrency",
        type=int,
        default=None,
        help=(
            "Hosts read at once, never two rows of one host at a time (1 = serial). Defaults to "
            "EXTERNAL_REFERRAL_REFRESH_HOST_CONCURRENCY, then 1. Clamped to [1, 8]."
        ),
    )
    parser.add_argument(
        "--ip-throttle-trip-hosts",
        type=int,
        default=None,
        help=(
            "Distinct hosts answering 429 (or 503 + Retry-After) within the window that trip the "
            "IP breaker. Defaults to CRAWL_IP_THROTTLE_TRIP_HOSTS, then 10. <= 0 disables this rule "
            "only (the challenge rule, --ip-challenge-trip-hosts, has its own)."
        ),
    )
    parser.add_argument(
        "--ip-throttle-window-seconds",
        type=float,
        default=None,
        help=(
            "The IP breaker's sliding window. Defaults to CRAWL_IP_THROTTLE_WINDOW_SECONDS, then 60. "
            "A value <= 0 is invalid and falls back to 60; use --no-ip-throttle-breaker to disable."
        ),
    )
    parser.add_argument(
        "--global-rps",
        type=float,
        default=None,
        help=(
            "The IP's total origin-request rate for this run, shared by every host worker, each gap "
            "jittered +-30%%. Every page fetch, retry and robots.txt read takes a slot. Defaults to "
            "EXTERNAL_REFERRAL_REFRESH_GLOBAL_RPS, then 0.5. Clamped to [0.05, 1.0]; 0, negative or "
            "garbage is logged at ERROR and the default is used (CRAWL_GLOBAL_PACER_DISABLED=true is "
            "the only off switch)."
        ),
    )
    parser.add_argument(
        "--max-new-hosts-per-minute",
        # float, so a fractional value reaches the helper and is rounded UP, never truncated to 0.
        type=float,
        default=None,
        help=(
            "Hosts contacted for the first time in any 60s window, however fast they answer. "
            "Defaults to EXTERNAL_REFERRAL_REFRESH_MAX_NEW_HOSTS_PER_MINUTE, then 6. Rounded up, at "
            "least 1; 0, negative or garbage is logged at ERROR and the default is used."
        ),
    )
    parser.add_argument(
        "--ip-challenge-trip-hosts",
        type=int,
        default=None,
        help=(
            "Distinct hosts answering a Cloudflare challenge (cf-mitigated: challenge) within the "
            "challenge window that trip the IP breaker. Defaults to CRAWL_IP_CHALLENGE_TRIP_HOSTS, "
            "then 8. <= 0 disables this rule only."
        ),
    )
    parser.add_argument(
        "--ip-challenge-window-seconds",
        type=float,
        default=None,
        help="The challenge rule's sliding window. Defaults to CRAWL_IP_CHALLENGE_WINDOW_SECONDS, then 120.",
    )
    parser.add_argument(
        "--ip-throttle-cooldown-seconds",
        type=float,
        default=None,
        help=(
            "After the breaker's FIRST trip, pause every origin read this long, then resume at half "
            "the global rate; a second trip ends the run. Defaults to "
            "CRAWL_IP_THROTTLE_COOLDOWN_SECONDS, then 900. <= 0: the first trip ends the run."
        ),
    )
    parser.add_argument(
        "--no-ip-throttle-breaker",
        action="store_true",
        help=(
            "Kill switch: never trip the IP breaker (diagnostics are still collected). "
            "CRAWL_IP_THROTTLE_BREAKER_ENABLED=false does the same without a flag."
        ),
    )
    args = parser.parse_args()

    # THE POOL DOES NOT EXIST UNTIL SOMEONE OPENS IT. Inside the API process the lifespan hook
    # connects `database` before any route runs; a CLI entrypoint has no lifespan, so it has to
    # do it itself. Without this the first query raises AssertionError("DatabaseBackend is not
    # running") out of `db.database`'s patched `PostgresConnection.acquire` — i.e. this job could
    # never have completed a single run against Postgres. It looked fine locally only because the
    # sqlite backend has no such guard, which is why the regression test around this asserts on
    # the CONNECT CALL rather than on a run succeeding.
    async def _run() -> Dict[str, Any]:
        await database.connect()
        try:
            return await run_daily_external_referral_refresh(
                limit=args.limit,
                budget_seconds=args.budget_seconds,
                host_concurrency=args.host_concurrency,
                ip_throttle_trip_hosts=args.ip_throttle_trip_hosts,
                ip_throttle_window_seconds=args.ip_throttle_window_seconds,
                # None, not True, when the flag is absent: the env var still gets its say.
                ip_throttle_enabled=False if args.no_ip_throttle_breaker else None,
                global_rps=args.global_rps,
                max_new_hosts_per_minute=args.max_new_hosts_per_minute,
                ip_challenge_trip_hosts=args.ip_challenge_trip_hosts,
                ip_challenge_window_seconds=args.ip_challenge_window_seconds,
                ip_throttle_cooldown_seconds=args.ip_throttle_cooldown_seconds,
            )
        finally:
            await database.disconnect()

    summary = asyncio.run(_run())
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    # ONE LINE, PREFIXED, for the price outcomes. The dump above is multi-line (one log entry per
    # line in Cloud Logging) and the logger.info below is dropped in prod (root at WARNING), so
    # neither can be filtered for a night's price counts. The prefix keeps it textPayload.
    print("PRICE_REFRESH " + json.dumps(price_refresh_line(summary), separators=(",", ":"), default=str))
    # Same reason, for the IP breaker and the 429/503 header aggregate: one filterable line a night.
    print("IP_THROTTLE " + json.dumps(ip_throttle_line(summary), separators=(",", ":"), default=str))
    if "deal_code_capture" in summary:
        print("DEAL_CODE_CAPTURE " + json.dumps(summary["deal_code_capture"], separators=(",", ":"), default=str))
    if "deal_code_verifier" in summary:
        print("DEAL_CODE_VERIFIER " + json.dumps(summary["deal_code_verifier"], separators=(",", ":"), default=str))
    if not deal_maintenance_enabled():
        print("DEAL_CODE_MAINTENANCE " + json.dumps({"enabled": False, "skipped": True}, separators=(",", ":")))
    # And for the catalogue price lane: hosts read, pages, rows priced, why the rest kept their page read.
    print("CATALOGUE_REFRESH " + json.dumps(summary.get("catalogue"), separators=(",", ":"), default=str))
    # And for the handle-less read rule (EXTERNAL_SEED_HANDLELESS_READ): only on a run that decided a row.
    line = handleless_read_line(summary)
    if line is not None:
        print("HANDLELESS_READ " + json.dumps(line, separators=(",", ":"), default=str))
    # And for the unconfirmed-dead hide: only with the flag on or in shadow, on a run that observed a row.
    line = unconfirmed_hide_line(summary)
    if line is not None:
        print("UNCONFIRMED_HIDE " + json.dumps(line, separators=(",", ":"), default=str))
    # And for the ambiguous-price guard: only with the flag on or in shadow, on a run that decided a row.
    line = ambiguous_price_line(summary)
    if line is not None:
        print("AMBIGUOUS_PRICE " + json.dumps(line, separators=(",", ":"), default=str))
    logger.info("external referral refresh completed", extra={"summary": summary})
    # EXIT CODE FOLLOWS THE SUMMARY. This used to `return 0` unconditionally, so Cloud Run
    # showed a green tick over every run — including nights that stopped on budget with 659
    # rows untouched, or that served half their rows from cache without reaching an origin.
    # A scheduler tick is the only place anyone would notice, so the summary has to reach it.
    # `maxRetries` is 0 on the job, so a non-zero exit surfaces the run without a retry storm.
    status = str(summary.get("status") or "").strip().lower()
    if status == "ip_throttled":
        logger.error(
            "external referral refresh finished ip_throttled: the IP breaker tripped %s time(s) "
            "(%s cool-down(s); last trip %s distinct hosts; first throttle %s, ended %s); %s rows "
            "deferred to the next run (skipped_for_ip_throttle). Without the IP throttle this run "
            "would read %s (origin_yield=%s)",
            summary.get("breaker_trips"),
            summary.get("cooldowns"),
            summary.get("ip_throttle_trip_host_count"),
            summary.get("ip_throttle_first_429_at"),
            summary.get("ip_throttle_tripped_at"),
            summary.get("skipped_for_ip_throttle"),
            summary.get("status_without_ip_throttle"),
            summary.get("origin_yield"),
        )
        return EXIT_IP_THROTTLED
    if status != "success":
        logger.warning(
            "external referral refresh finished %s (stopped_early=%s budget_reach=%s "
            "origin_yield=%s host_backoff_skips=%s reasons=%s)",
            status,
            summary.get("stopped_early"),
            summary.get("budget_reach"),
            summary.get("origin_yield"),
            summary.get("host_backoff_skips"),
            summary.get("degraded_reason_counts"),
        )
        return EXIT_DEGRADED
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())

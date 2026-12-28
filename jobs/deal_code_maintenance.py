"""Standalone promo-code retention, opt-out deletion, and verification job.

Decouples ADR-027 Q18 retention (`services.deal_code_retention`) and ADR-027 D3 verification
(`services.deal_code_verifier`) from `jobs.external_referral_refresh`, so promo codes kept by live
agent reads (`AGENPAZ_PROMOTION_CODE_KEEP_ENABLED=1`, `dlc_live_` prefix) and previously crawled
codes (`dlc_` prefix) continue to expire, honor `deal_lane_optout`, clear stale `terms_text`, purge
old refusal hashes, and (when verifier flags are armed) be verified even after
`external-referral-refresh-cron` is paused.

Does NOT crawl storefront pages and does NOT need the `pivota-crawl` NAT subnet: retention talks
only to Postgres (`pivota-pg`, private IP), and the verifier calls the gateway's internal route
(`DEAL_VERIFY_ROUTE_URL`) when armed.

Usage:

    python3 -m jobs.deal_code_maintenance [--budget-seconds 600]

Bounded and idempotent:
  - Retention deletes in batches of `BATCH` (500), capped at `MAX_ROWS_PER_RULE` (5000) per rule, and
    re-checks every rule condition in each `DELETE`. Runs regardless of `DEAL_CODE_CAPTURE_WRITE`
    unless `DEAL_CODE_RETENTION_PAUSED=true`.
  - Verifier runs AFTER retention (never tests a row retention just deleted), is a no-op (`{}`)
    unless `DEAL_VERIFY_JOB_ENABLED=true`, `DEAL_VERIFY_NONCONNECTED_ENABLED=true`,
    `DEAL_VERIFY_INTERNAL_KEY` (>= 43 chars), and an `https://` `DEAL_VERIFY_ROUTE_URL` are all set,
    and stops starting carts before `budget_seconds - VERIFIER_DEADLINE_MARGIN_SECONDS` (counted
    from the start of the job, including retention time) as well as its own run/host/daily caps.

Counts only are returned and printed — never a code, a seller, or a URL.

Exit codes:
  0 — completed within budget without retention or verifier errors (including when retention is paused or verifier is off).
  1 — wall-clock budget exceeded (`status="timeout"`), or retention reported `errors`, or verifier reported `errors`,
      `route_errors`, `refusals_unreadable`, or `optout_unreadable`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import time
from typing import Any, Awaitable, Callable, Dict, Optional, Sequence

from services import deal_code_retention
from services import deal_code_verifier

logger = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_DEGRADED = 1

TASK_TIMEOUT_SECONDS_DEFAULT = 600
VERIFIER_DEADLINE_MARGIN_SECONDS = 60
_VERIFIER_ERROR_KEYS = ("errors", "route_errors", "refusals_unreadable", "optout_unreadable")


def maintenance_timeout_seconds(env_value: Optional[str] = None) -> float:
    """Return the job timeout from `DEAL_CODE_MAINTENANCE_TASK_TIMEOUT_SECONDS` when in [120, 86400], else 600."""
    raw = os.getenv("DEAL_CODE_MAINTENANCE_TASK_TIMEOUT_SECONDS") if env_value is None else env_value
    try:
        timeout = int((raw or "").strip())
    except ValueError:
        timeout = TASK_TIMEOUT_SECONDS_DEFAULT
    if not 120 <= timeout <= 86400:
        timeout = TASK_TIMEOUT_SECONDS_DEFAULT
    return float(timeout)


def resolve_budget_seconds(budget_seconds: Optional[float] = None) -> float:
    """Resolve and validate the positive finite wall-clock ceiling for the maintenance run."""
    if budget_seconds is None:
        return maintenance_timeout_seconds()
    value = float(budget_seconds)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"budget_seconds must be a finite number > 0 (got {budget_seconds!r})")
    return value


def verifier_deadline_offset_seconds(budget_seconds: Optional[float] = None) -> float:
    """Seconds from the start of the run by which the verifier step must be done."""
    budget = resolve_budget_seconds(budget_seconds)
    return max(0.0, budget - VERIFIER_DEADLINE_MARGIN_SECONDS)


def has_maintenance_errors(results: Dict[str, Dict[str, int]]) -> bool:
    """True when retention or verifier reported operational errors (counts only)."""
    retention = results.get("deal_code_retention") or {}
    if int(retention.get("errors") or 0) > 0:
        return True
    verifier = results.get("deal_code_verifier") or {}
    return any(int(verifier.get(key) or 0) > 0 for key in _VERIFIER_ERROR_KEYS)


async def run_deal_code_maintenance_steps(
    *,
    started: float,
    verifier_deadline_offset: float,
    retention_runner: Optional[Callable[[], Awaitable[Dict[str, int]]]] = None,
    verifier_runner: Optional[Callable[..., Awaitable[Dict[str, int]]]] = None,
    hard_deadline: Optional[float] = None,
    results_out: Optional[Dict[str, Dict[str, int]]] = None,
) -> Dict[str, Dict[str, int]]:
    """Run retention then verifier, returning only non-empty/non-zero summary blocks.

    Shared with `jobs.external_referral_refresh` so cutover keeps ordering and summary shape identical.
    When `hard_deadline` is provided, enforces the wall-clock ceiling across both steps via task
    cancellation (`asyncio.wait_for`) and never enters verification once `hard_deadline` has passed.
    """
    retention_fn = deal_code_retention.run if retention_runner is None else retention_runner
    verifier_fn = deal_code_verifier.run if verifier_runner is None else verifier_runner
    results: Dict[str, Dict[str, int]] = results_out if results_out is not None else {}

    if hard_deadline is not None:
        remaining = hard_deadline - time.monotonic()
        if remaining <= 0:
            raise asyncio.TimeoutError("deal code maintenance budget exhausted before retention")
        retention_task = asyncio.ensure_future(retention_fn())
        try:
            retention = await asyncio.wait_for(retention_task, timeout=remaining)
        except (asyncio.TimeoutError, TimeoutError):
            if retention_task.done() and not retention_task.cancelled() and retention_task.exception() is None:
                late_retention = retention_task.result()
                if isinstance(late_retention, dict) and any(late_retention.values()):
                    results["deal_code_retention"] = late_retention
            raise
    else:
        retention = await retention_fn()
    if isinstance(retention, dict) and any(retention.values()):
        results["deal_code_retention"] = retention
    if hard_deadline is not None and time.monotonic() > hard_deadline:
        raise asyncio.TimeoutError("deal code maintenance budget exceeded during retention")

    verifier_deadline = started + verifier_deadline_offset
    if hard_deadline is not None:
        verifier_deadline = min(hard_deadline, verifier_deadline)
        remaining = hard_deadline - time.monotonic()
        if remaining <= 0:
            raise asyncio.TimeoutError("deal code maintenance budget exhausted before verifier")
        verifier_task = asyncio.ensure_future(verifier_fn(deadline=verifier_deadline))
        try:
            verifier = await asyncio.wait_for(verifier_task, timeout=remaining)
        except (asyncio.TimeoutError, TimeoutError):
            if verifier_task.done() and not verifier_task.cancelled() and verifier_task.exception() is None:
                late_verifier = verifier_task.result()
                if isinstance(late_verifier, dict) and late_verifier:
                    results["deal_code_verifier"] = late_verifier
            raise
    else:
        verifier = await verifier_fn(deadline=verifier_deadline)
    if isinstance(verifier, dict) and verifier:
        results["deal_code_verifier"] = verifier
    if hard_deadline is not None and time.monotonic() > hard_deadline:
        raise asyncio.TimeoutError("deal code maintenance budget exceeded during verifier")
    return results


async def run_deal_code_maintenance(
    *,
    budget_seconds: Optional[float] = None,
    retention_runner: Optional[Callable[[], Awaitable[Dict[str, int]]]] = None,
    verifier_runner: Optional[Callable[..., Awaitable[Dict[str, int]]]] = None,
) -> Dict[str, Any]:
    """Run standalone promo-code maintenance once under a strict wall-clock ceiling."""
    budget = resolve_budget_seconds(budget_seconds)
    started = time.monotonic()
    hard_deadline = started + budget
    deadline_offset = verifier_deadline_offset_seconds(budget)
    results: Dict[str, Dict[str, int]] = {}
    try:
        await run_deal_code_maintenance_steps(
            started=started,
            verifier_deadline_offset=deadline_offset,
            retention_runner=retention_runner,
            verifier_runner=verifier_runner,
            hard_deadline=hard_deadline,
            results_out=results,
        )
        if time.monotonic() > hard_deadline:
            raise asyncio.TimeoutError("deal code maintenance exceeded hard deadline")
    except (asyncio.TimeoutError, TimeoutError):
        summary_timeout: Dict[str, Any] = {
            "status": "timeout",
            "timed_out": True,
            "budget_seconds": round(budget, 3),
            "duration_seconds": round(max(0.0, time.monotonic() - started), 3),
        }
        summary_timeout.update(results)
        return summary_timeout

    degraded = has_maintenance_errors(results)
    summary: Dict[str, Any] = {
        "status": "degraded" if degraded else "success",
        "duration_seconds": round(max(0.0, time.monotonic() - started), 3),
    }
    summary.update(results)
    return summary


def _parse_positive_budget(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be a finite number > 0 (got {raw!r})") from exc
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError(f"must be a finite number > 0 (got {raw!r})")
    return value


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="jobs.deal_code_maintenance",
        description="Run promo-code retention, opt-out cleanup, and (when armed) verification.",
    )
    parser.add_argument(
        "--budget-seconds",
        type=_parse_positive_budget,
        default=None,
        help=(
            "Wall-clock ceiling for the run; verifier stops before budget minus "
            f"{VERIFIER_DEADLINE_MARGIN_SECONDS}s. Defaults to "
            "DEAL_CODE_MAINTENANCE_TASK_TIMEOUT_SECONDS, then "
            f"{TASK_TIMEOUT_SECONDS_DEFAULT}s."
        ),
    )
    args = parser.parse_args(argv)

    from db.database import database

    async def _run() -> Dict[str, Any]:
        await database.connect()
        try:
            return await run_deal_code_maintenance(budget_seconds=args.budget_seconds)
        finally:
            try:
                await asyncio.shield(database.disconnect())
            except Exception:  # noqa: BLE001
                logger.warning("deal code maintenance database disconnect failed", exc_info=True)

    summary = asyncio.run(_run())
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    if "deal_code_retention" in summary:
        print("DEAL_CODE_RETENTION " + json.dumps(summary["deal_code_retention"], separators=(",", ":"), default=str))
    if "deal_code_verifier" in summary:
        print("DEAL_CODE_VERIFIER " + json.dumps(summary["deal_code_verifier"], separators=(",", ":"), default=str))
    print("DEAL_CODE_MAINTENANCE " + json.dumps(summary, separators=(",", ":"), default=str))
    if summary.get("status") != "success":
        logger.warning("deal code maintenance finished degraded: %s", summary)
        return EXIT_DEGRADED
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

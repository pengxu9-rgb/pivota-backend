"""Post-crawler cleanup on the singleton worker. No storefront reads or verification."""

import logging
import os
from datetime import datetime, timezone

from config.platform import service_name
from services.worker_flag import worker_flag_override

logger = logging.getLogger(__name__)


def enabled() -> bool:
    # Require the actual Cloud Run service and explicit environment as well as the
    # logical service name. Missing platform information must never authorize deletes.
    return (
        os.getenv("WORKER_DEAL_RETENTION_ENABLED") == "true"
        and os.getenv("PIVOTA_ENV") == "production"
        and os.getenv("K_SERVICE") == "worker"
        and service_name() == "worker"
        and worker_flag_override() is True
    )


def first_run_override(now: datetime) -> dict:
    """Move the missed cutover slot once, without registering a second job.

    APScheduler uses next_run_time for the first fire only. The ordinary cron
    resumes at 13:12 UTC. A restart at or after the replacement never replays it.
    """
    missed = datetime(2026, 12, 30, 10, 12, tzinfo=timezone.utc)
    replacement = missed.replace(hour=11)
    if missed < now < replacement:
        return {"next_run_time": replacement}
    return {}


def initial_schedule() -> dict:
    return first_run_override(datetime.now(timezone.utc))


async def run_worker_deal_retention() -> None:
    if not enabled():
        raise RuntimeError("Worker deal retention is no longer enabled")
    from services import deal_code_retention

    # Use the existing worker connection pool and the identical, bounded ADR-027
    # opt-out and expiry rules. Never enter the verifier, even if its flag is set.
    counts = await deal_code_retention.run()
    if counts.get("paused"):
        logger.warning("worker_deal_retention paused")
        return
    if counts.get("errors") or "deleted_optout" not in counts:
        raise RuntimeError("Worker deal retention incomplete")
    logger.info("worker_deal_retention complete")

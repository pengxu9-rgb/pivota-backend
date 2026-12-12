"""Scheduler job: delete the buyer's email and shipping address from A2A-rail purchases, on its own clock.

The buyer terms promise that contact details are deleted when the purchase ends, and no later than 72
hours after it opens. The worker's tick (jobs/a2a_rail_purchase_poll) already purges them, but that
tick only runs while A2A_RAIL_WORKER_ENABLED is on AND the rail client is configured: with either dial
off (a rollback, a paused rail), nothing purges and the promise silently lapses. This job runs the same
purge (db/a2a_rail_ledger.purge_stale_contact) with NO dependency on the rail's dials or its client.

Its own threshold is one hour SHORTER than the worker's (71 h, `PURGE_AGE_SECONDS`), and it runs at four
fixed minutes of every hour (services/audit_scheduler.py, cron "3,18,33,48"), so a contact is gone by
71 h + 15 min plus one run, with room for two missed runs in a row before 72 h. Cron, not `interval`: an
interval job's first fire is start + N and every redeploy resets it.

The purge only NULLs `buyer_email` and `shipping_address` on rows opened more than 71 h ago, in any
state, without moving the state. A purged row can no longer enter `quoting` (the ledger's transition
guard), which every live purchase has long passed by then. Bounded: at most `BATCH` rows per statement
and `MAX_BATCHES` statements per run; a backlog finishes over several runs. Logs counts only, never an
id or a value.

THE PURCHASE KEYS TOO (both rails). After the contact purge each run also spends the request fingerprint of
idempotency keys opened more than 71 h ago whose purchase is terminal or that never opened one
(db/purchase_key_retention: the row stays, so the key still stops a second purchase; only `request_hash`, a
digest of the request with the buyer's email and address in it, is overwritten). Same bounds, its own count
(`request_hashes_spent`). It runs AFTER the contact purge's heartbeat is stamped, so it can never withhold
it (the heartbeat gates A2A creates on the CONTACT promise, not on this): not by raising, and not by stalling
until the scheduler's 120 s deadline cancels the run (a `CancelledError` is no `Exception`). It has its own
budget, `SPEND_BUDGET_SECONDS`, well inside that deadline, so a stalled spend still ends in the summary line.
A failure is logged by type and reported as `"request_hashes": "failed"`, a stall as `"request_hashes":
"timeout"`.

DARK UNTIL TURNED ON: PURCHASE_KEY_HASH_SPEND_ENABLED ("1", "true", "on", "yes", read per run). Off, the
summary says `"request_hashes": "off"` and no key row is touched. The first run after turning it on
overwrites every key already past the window at once (bounded per run, finishing over runs), so it is turned
on after the backlog has been counted, not by a deploy.

FAIL CLOSED. Every enabled run that finished its purge stamps its own heartbeat
(db/a2a_rail_ledger.record_contact_purge_heartbeat, migration 299) and prints one summary line,
`a2a_rail_contact_purge: {...}`, on the pivota logger. The create route opens no A2A purchase unless that
heartbeat is under 50 minutes old (CONTACT_PURGE_HEARTBEAT_MAX_AGE_SECONDS), and the "went silent" alert
in infra/gcp/monitoring/money_path_alerts.json reads the summary line. A disabled run, or one that failed or was killed
before its purge finished, stamps nothing and prints nothing, so the kill switch also stops new A2A purchases.

ON BY DEFAULT. A2A_RAIL_CONTACT_PURGE_DISABLED ("1", "true", "on", "yes", read per run) is the kill switch;
anything else, unset included, leaves it running. It does not follow the rail's dials: rolling the rail
back leaves it on. It runs only where the scheduler registers jobs (the production worker).

    POST /admin/scheduler/jobs/a2a_rail_contact_purge/run-now    # one forced run, same path
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any, Dict

import db.a2a_rail_ledger as a2a_ledger
import db.purchase_key_retention as key_retention
from utils.logger import logger as pivota_logger

logger = logging.getLogger(__name__)

#: The per-run summary on the pivota logger (stdout, kept by Cloud Run): the alert's heartbeat input.
SUMMARY_PREFIX = "a2a_rail_contact_purge: "

DISABLED_ENV = "A2A_RAIL_CONTACT_PURGE_DISABLED"
SPEND_ENABLED_ENV = "PURCHASE_KEY_HASH_SPEND_ENABLED"
_TRUTHY = frozenset({"1", "true", "on", "yes"})

#: One hour inside the 72 h promise (the worker's own sweep keeps CONTACT_RETENTION_SECONDS_DEFAULT).
PURGE_AGE_SECONDS = a2a_ledger.CONTACT_RETENTION_SECONDS_DEFAULT - 3600
BATCH = 200
MAX_BATCHES = 25
#: The key spend's share of a run, well inside the scheduler's 120 s deadline for this job
#: (services/audit_scheduler): a stalled spend ends here, so the run still prints its summary line.
SPEND_BUDGET_SECONDS = 45


def is_enabled() -> bool:
    """True unless the kill switch is set: the default is ON."""
    return (os.getenv(DISABLED_ENV) or "").strip().lower() not in _TRUTHY


def spend_enabled() -> bool:
    """The key-fingerprint spend's dial: OFF unless set truthy."""
    return (os.getenv(SPEND_ENABLED_ENV) or "").strip().lower() in _TRUTHY


async def _spend_request_hashes() -> Dict[str, Any]:
    """The key fingerprints' share of the run: a count, or `failed` (never raises into the contact purge)."""
    if not spend_enabled():
        return {"request_hashes": "off"}
    spent = 0
    try:
        for _ in range(MAX_BATCHES):
            n = await key_retention.spend_stale_request_hashes(max_age_seconds=PURGE_AGE_SECONDS, limit=BATCH)
            spent += n
            if n < BATCH:
                return {"request_hashes_spent": spent}
    except Exception as exc:  # noqa: BLE001 - the contact purge ran; this one retries next run
        logger.warning("a2a_rail_contact_purge: request hash spend failed error_type=%s", type(exc).__name__)
        return {"request_hashes_spent": spent, "request_hashes": "failed"}
    return {"request_hashes_spent": spent, "request_hashes_more": True}


async def run_a2a_rail_contact_purge() -> Dict[str, Any]:
    if not is_enabled():
        return {"skipped": "disabled"}
    purged = 0
    batches = 0
    while batches < MAX_BATCHES:
        batches += 1
        n = await a2a_ledger.purge_stale_contact(max_age_seconds=PURGE_AGE_SECONDS, limit=BATCH)
        purged += n
        if n < BATCH:
            break
    result: Dict[str, Any] = {"contact_purged": purged, "batches": batches}
    if batches >= MAX_BATCHES and n >= BATCH:
        result["more"] = True
    # THE HEARTBEAT FIRST: the contact purge is done, and that is what it attests. Nothing after this line
    # (the key spend: a raise, a stall, the scheduler's cancellation) can take the stamp back.
    beat = True
    try:
        await a2a_ledger.record_contact_purge_heartbeat()
    except Exception as exc:  # noqa: BLE001 - the purge itself ran; creates close once the stamp ages out
        logger.warning("a2a_rail_contact_purge: heartbeat write failed error_type=%s", type(exc).__name__)
        result["heartbeat"] = "failed"
        beat = False
    try:
        result.update(await asyncio.wait_for(_spend_request_hashes(), timeout=SPEND_BUDGET_SECONDS))
    except asyncio.TimeoutError:
        logger.warning("a2a_rail_contact_purge: request hash spend timed out after %ds", SPEND_BUDGET_SECONDS)
        result["request_hashes"] = "timeout"
    if not beat:
        return result
    # One line per finished run, counts only: the "went silent" alert's input.
    pivota_logger.info("%s%s", SUMMARY_PREFIX, json.dumps(result, sort_keys=True, separators=(",", ":")))
    return result

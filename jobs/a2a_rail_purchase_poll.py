"""Scheduler job: advance A2A-rail purchases one step at a time (services/payment_orchestration/a2a_rail_worker).

Registered on the worker by services/audit_scheduler.py every A2A_RAIL_POLL_INTERVAL_SECONDS (default
20). Dormant unless A2A_RAIL_WORKER_ENABLED is on AND the rail client is configured (A2A_RAIL_ENABLED,
A2A_RAIL_BASE_URL, A2A_RAIL_API_KEY); the checks are inside the job, so registering it changes nothing
until armed. An armed tick first stamps the worker's heartbeat (db/a2a_rail_ledger), which the create
route reads: while no tick runs, no new A2A purchase is opened. One client per process: its per-member token cache is what keeps the token exchange off
every call.

With A2A_RAIL_FAST_STEPS_ENABLED on (services/payment_orchestration/a2a_rail_pace, default off) a run does not end with
one pass: it goes on looking for due purchases until the next run takes over (services/payment_orchestration/a2a_rail_loop).
"""

from __future__ import annotations

import logging
import os
import socket
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import db.a2a_rail_ledger as a2a_ledger
from services.payment_orchestration import a2a_rail, a2a_rail_loop, a2a_rail_pace, a2a_rail_worker, vic_order

logger = logging.getLogger(__name__)

A2A_RAIL_WORKER_ENABLED_ENV = "A2A_RAIL_WORKER_ENABLED"
_INTERVAL_ENV = "A2A_RAIL_POLL_INTERVAL_SECONDS"
_TRUTHY = frozenset({"1", "true", "on", "yes"})
#: After the scheduler starts, which is before the boot's own migrations: long enough for them.
FIRST_RUN_SECONDS = 5

_client: Optional[Any] = None


def is_enabled() -> bool:
    return (os.getenv(A2A_RAIL_WORKER_ENABLED_ENV) or "").strip().lower() in _TRUTHY


def job_interval_seconds() -> int:
    try:
        value = int(str(os.getenv(_INTERVAL_ENV) or 20).strip())
    except ValueError:
        value = 20
    # A run of the loop looks for LOOK_FOR_SECONDS at most, and the next one must have started by then.
    return max(10, min(30 if a2a_rail_pace.enabled() else 600, value))


def scheduling() -> Dict[str, Any]:
    """How services/audit_scheduler registers the job beside its interval. With the fast steps on: a run may still wait for
    its last steps when the next one starts, and the first one comes right after boot, not a whole interval later (a
    release is then no pause for the buyers who are on a page)."""
    if not a2a_rail_pace.enabled():
        return {"max_instances": 1}
    return {"max_instances": a2a_rail_loop.runs_at_once(),
            "next_run_time": datetime.now(timezone.utc) + timedelta(seconds=FIRST_RUN_SECONDS)}


def _worker_id() -> str:
    """Unique PER RUN, not per process: a scheduled tick and an admin run-now in one process must not
    share a claim identity, or one could write to a row the other holds (jobs/reap_agentic_purchase_poll
    has the same rule)."""
    return f"a2a-{socket.gethostname()[:24]}-{os.getpid()}-{uuid.uuid4().hex[:8]}"


def _get_client() -> Optional[Any]:
    global _client
    if _client is None:
        _client = a2a_rail.from_env()
        if _client is not None and a2a_rail.stops_before_checkout():
            logger.warning("a2a_rail_purchase_poll: %s is on: an approved purchase ends before its cart and its checkout, "
                           "nothing reaches a store", a2a_rail.A2A_RAIL_STOP_BEFORE_CHECKOUT_ENV)
    return _client


async def run_a2a_rail_purchase_poll() -> Dict[str, Any]:
    if not is_enabled():
        return {"skipped": "disabled"}
    client = _get_client()
    if client is None:
        return {"skipped": "client_not_configured"}
    try:
        # Read by the create route (another service): no fresh heartbeat, no new A2A purchase.
        await a2a_ledger.record_worker_heartbeat()
    except Exception as exc:  # noqa: BLE001 - the tick still steps what is open; creates pause meanwhile
        logger.warning("a2a_rail_purchase_poll: heartbeat write failed error_type=%s", type(exc).__name__)
    # The VIC order step's client: None until its dial is on AND a transport exists. The rail has not
    # published its order API, so no transport is passed yet: the step stays off in every process.
    if a2a_rail_pace.enabled():
        counts = await a2a_rail_loop.run(client, _worker_id, vic=vic_order.from_env())
    else:
        counts = await a2a_rail_worker.run_tick(client, _worker_id(), vic=vic_order.from_env())
    if set(counts) - _QUIET_OUTCOMES:
        # WARNING, not INFO: prod drops module-logger INFO, and an operator arming the dial needs to see
        # that ticks stepped something. Quiet ticks (only parked or waiting rows) stay silent.
        logger.warning("a2a_rail_purchase_poll: %s", counts)
    return counts


#: `orphan_tokens` is a standing count, not an event: the worker logs it itself, at most hourly.
#: `waiting_on_quote` is a row asking the provider again on its backoff; what ends it is logged.
_QUIET_OUTCOMES = frozenset({"parked", "waiting_on_buyer", "waiting_on_quote", "orphan_tokens"})

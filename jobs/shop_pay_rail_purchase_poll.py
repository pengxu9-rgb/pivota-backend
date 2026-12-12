"""Scheduler job: advance Shop Pay rail purchases one step at a time (services/payment_orchestration/shop_pay_rail_worker).

Registered on the worker by services/audit_scheduler.py every SHOP_PAY_RAIL_POLL_INTERVAL_SECONDS (default 20). Dormant
unless SHOP_PAY_RAIL_WORKER_ENABLED is on AND the buyer-token key ring (SHOP_PAY_TOKEN_KEYS) opens: without the ring no
token opens, and every waiting purchase would end as if its token had expired. An armed tick first stamps the worker's
heartbeat (db/shop_pay_rail_ledger), which the create route reads: while no tick runs, no new Shop Pay purchase opens.
The one `complete_checkout` has its own flag (SHOP_PAY_COMPLETE_ENABLED, checked by the sender).
"""

from __future__ import annotations

import logging
import os
import socket
import uuid
from typing import Any, Dict

import db.shop_pay_rail_ledger as ledger
from services.payment_orchestration import shop_pay_login, shop_pay_rail_worker

logger = logging.getLogger(__name__)

SHOP_PAY_RAIL_WORKER_ENABLED_ENV = "SHOP_PAY_RAIL_WORKER_ENABLED"
_INTERVAL_ENV = "SHOP_PAY_RAIL_POLL_INTERVAL_SECONDS"
_TRUTHY = frozenset({"1", "true", "on", "yes"})


def is_enabled() -> bool:
    return (os.getenv(SHOP_PAY_RAIL_WORKER_ENABLED_ENV) or "").strip().lower() in _TRUTHY


def job_interval_seconds() -> int:
    try:
        value = int(str(os.getenv(_INTERVAL_ENV) or 20).strip())
    except ValueError:
        value = 20
    return max(10, min(600, value))


def _worker_id() -> str:
    """Unique PER RUN (jobs/a2a_rail_purchase_poll has the same rule): two runs in one process never share a claim."""
    return f"sp-{socket.gethostname()[:24]}-{os.getpid()}-{uuid.uuid4().hex[:8]}"


async def run_shop_pay_rail_purchase_poll() -> Dict[str, Any]:
    if not is_enabled():
        return {"skipped": "disabled"}
    if shop_pay_login.token_cipher() is None:
        return {"skipped": "token_keys_missing"}
    try:
        await ledger.record_worker_heartbeat()
    except Exception as exc:  # noqa: BLE001 - the tick still steps what is open; creates pause meanwhile
        logger.warning("shop_pay_rail_purchase_poll: heartbeat write failed error_type=%s", type(exc).__name__)
    counts = await shop_pay_rail_worker.run_tick(_worker_id())
    if set(counts) - _QUIET_OUTCOMES:
        # WARNING, not INFO: prod drops module-logger INFO, and whoever arms the rail needs to see a tick step.
        logger.warning("shop_pay_rail_purchase_poll: %s", counts)
    return counts


#: Outcomes that repeat on every tick while a buyer or a store is slow; what ends them is logged.
_QUIET_OUTCOMES = frozenset({"waiting", "waiting_on_buyer_step", "held_waiting_on_store", "complete_sender_off"})

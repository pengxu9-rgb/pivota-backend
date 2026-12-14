"""Scheduler job: advance Shop Pay rail purchases one step at a time (services/payment_orchestration/shop_pay_rail_worker).

Registered on the worker by services/audit_scheduler.py every SHOP_PAY_RAIL_POLL_INTERVAL_SECONDS (default 20). Dormant
unless SHOP_PAY_RAIL_WORKER_ENABLED is on AND the buyer-token key ring (SHOP_PAY_TOKEN_KEYS) opens: without the ring no
token opens, and every waiting purchase would end as if its token had expired. An armed tick first stamps the worker's
heartbeat (db/shop_pay_rail_ledger), which the create route reads: while no tick runs, no new Shop Pay purchase opens.
The one `complete_checkout` has its own flag (SHOP_PAY_COMPLETE_ENABLED, checked by the sender).

THE HELD-COMPLETE ALERT (H6) runs on every tick, the worker's flag or key ring OFF included (a rail switched off
mid-purchase is when it matters): a purchase in `completing` for longer than HELD_ALERT_AFTER_SECONDS (a complete was
sent, or may have been, and no outcome is known; no order webhook reads them yet) writes the money alert
`shop_pay_completing_held_long`, at most once per HELD_ALERT_EVERY_SECONDS per process. Read only, and only where 316's
tables are meant to exist (SHOP_PAY_RAIL_SCHEMA_ENABLED on Postgres; SQLite always).
"""

from __future__ import annotations

import logging
import os
import socket
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import db.shop_pay_rail_ledger as ledger
from db.database import IS_POSTGRES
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


HELD_ALERT_AFTER_SECONDS = 15 * 60
HELD_ALERT_EVERY_SECONDS = 10 * 60
_last_held_alert: Dict[str, float] = {}


async def alert_long_held_completing() -> Optional[int]:
    """The H6 read: how many purchases have been `completing` for too long (None: not read). Writes the alert line
    when there is one, rate-limited per process. Never raises."""
    if IS_POSTGRES and not ledger.shop_pay_rail_schema_enabled():
        return None
    try:
        found = await ledger.long_held_completing(older_than_seconds=HELD_ALERT_AFTER_SECONDS)
    except Exception as exc:  # noqa: BLE001 - the tick goes on; the read is retried next tick
        logger.warning("shop_pay_rail_purchase_poll: held-complete read failed error_type=%s", type(exc).__name__)
        return None
    held = found["held"]
    now = time.monotonic()
    if held and now - _last_held_alert.get("at", float("-inf")) >= HELD_ALERT_EVERY_SECONDS:
        from utils import money_alerts

        oldest = found["oldest_started_at"]
        minutes = int((datetime.now(timezone.utc) - oldest).total_seconds() // 60) if oldest else None
        money_alerts.emit("shop_pay_completing_held_long", held=held, oldest_minutes=minutes,
                          first_purchase_id=found["first_id"])
        _last_held_alert["at"] = now
    return held


async def run_shop_pay_rail_purchase_poll() -> Dict[str, Any]:
    held = await alert_long_held_completing()
    extra = {"completing_held_long": held} if held else {}
    if not is_enabled():
        return {"skipped": "disabled", **extra}
    if shop_pay_login.token_cipher() is None:
        return {"skipped": "token_keys_missing", **extra}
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

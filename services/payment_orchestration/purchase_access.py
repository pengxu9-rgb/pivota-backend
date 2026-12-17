"""The purchase gates' view of migration 333: which agents are approved for purchases in THIS environment.

Design: reports/agent_self_service_go_live_design_2026_12_17.md, section 2.

The gates that read it (``router.pilot_agents``, ``agenpaz_eligibility.approved``,
``routes.agent_commerce_purchases._sandbox_link_agents``) are synchronous and are called several times per request,
so they read a per-process SNAPSHOT of the approved rows, never the database:

* ``approved_agents(environment)`` (sync): the snapshot, for this process's own environment only
  (``config.platform.is_sandbox()``: the sandbox's rows in the sandbox, production's everywhere else). EMPTY when
  AGENT_PURCHASE_ACCESS_READ_ENABLED is off, when ``environment`` is not this process's, and when the snapshot is
  older than MAX_AGE_SECONDS: a process that cannot read the table falls back to the env lists alone.
* ``await ensure_fresh()``: re-reads the table when the snapshot is older than REFRESH_SECONDS, one read at a time
  per process, bounded by READ_TIMEOUT_SECONDS. A failed read keeps the old snapshot until it ages out. No I/O at
  all while the switch is off. Awaited at the purchase doors' two shared chokepoints
  (``_prepare_link_selection`` and ``_create_attempt``), so a gate later in the same request sees a snapshot at most
  REFRESH_SECONDS old: a staff Suspend reaches every instance within that.

The env lists stay as the emergency override: the gates take their union with this. Turning the switch off drops
every table approval at once.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import FrozenSet, Optional

from config.platform import is_sandbox
from db import agent_purchase_access as store

logger = logging.getLogger(__name__)

READ_ENABLED_ENV = "AGENT_PURCHASE_ACCESS_READ_ENABLED"
REFRESH_SECONDS = 30.0
MAX_AGE_SECONDS = 120.0
READ_TIMEOUT_SECONDS = 2.0
_TRUTHY = frozenset({"1", "true", "on", "yes"})

_snapshot: FrozenSet[str] = frozenset()
_loaded_at: Optional[float] = None
_lock: Optional[asyncio.Lock] = None


def read_enabled() -> bool:
    return (os.getenv(READ_ENABLED_ENV) or "").strip().lower() in _TRUTHY


def current_environment() -> str:
    return store.SANDBOX if is_sandbox() else store.PRODUCTION


def _fresh_for(seconds: float) -> bool:
    return _loaded_at is not None and (time.monotonic() - _loaded_at) <= seconds


def approved_agents(environment: str) -> FrozenSet[str]:
    if not read_enabled() or environment != current_environment() or not _fresh_for(MAX_AGE_SECONDS):
        return frozenset()
    return _snapshot


async def _read() -> FrozenSet[str]:
    if not await store.table_present():
        return frozenset()
    return frozenset(await store.approved_agent_ids(current_environment()))


async def ensure_fresh() -> None:
    """Never raises: a purchase is never refused because this read failed (the env lists still answer)."""
    global _snapshot, _loaded_at, _lock
    if not read_enabled() or _fresh_for(REFRESH_SECONDS):
        return
    if _lock is None:
        _lock = asyncio.Lock()
    async with _lock:
        if _fresh_for(REFRESH_SECONDS):
            return
        try:
            _snapshot = await asyncio.wait_for(_read(), READ_TIMEOUT_SECONDS)
            _loaded_at = time.monotonic()
        except Exception as exc:  # noqa: BLE001 - timeouts included; the snapshot ages out on its own
            logger.warning("purchase_access: approved-agent read failed error_type=%s", type(exc).__name__)


def reset_for_tests() -> None:
    global _snapshot, _loaded_at, _lock
    _snapshot, _loaded_at, _lock = frozenset(), None, None

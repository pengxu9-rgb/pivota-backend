"""The purchase gates' view of migration 333: which agents are approved for purchases in THIS environment.

Design: reports/agent_self_service_go_live_design_2026_12_17.md, section 2.

The gates that read it (``router.pilot_agents``, ``agenpaz_eligibility.approved``,
``routes.agent_commerce_purchases._sandbox_link_agents``) are synchronous and are called several times per request,
so they read a per-process SNAPSHOT of the approved rows, never the database:

* ``approved_agents(environment)`` (sync): the snapshot, for this process's own environment only
  (``config.platform.is_sandbox()``: the sandbox's rows in the sandbox, production's everywhere else). EMPTY when
  AGENT_PURCHASE_ACCESS_READ_ENABLED is off, when ``environment`` is not this process's, and when the snapshot is
  older than MAX_AGE_SECONDS: a process that cannot read the table falls back to the env lists alone.
* ``starter(agent_id)`` (sync): True while an approved agent's starter caps still apply (services/payment_orchestration/
  starter_caps.py enforces them at create).
* ``await ensure_fresh()``: when the snapshot is older than REFRESH_SECONDS, starts ONE background refresh per process
  (a server-side ``statement_timeout`` of READ_STATEMENT_TIMEOUT_MS bounds its read; it is never cancelled from the
  client side, which would poison a pooled connection, see db/database.py). A request with a usable snapshot (younger
  than MAX_AGE_SECONDS) never waits for it. A request with none waits at most READ_WAIT_SECONDS, then carries on with
  the env lists alone. A failed refresh keeps the previous snapshot until it ages out. No I/O while the switch is off.
  Awaited at the purchase doors' chokepoints, so a suspension reaches every instance within about REFRESH_SECONDS.
  The refresh runs as a task in an EMPTY context (the repo's ``_own_task`` pattern, services/seller_admission/
  exclusion_check.py): ``databases`` keeps a request's connection in a context variable that a plain task inherits, so
  the refresh's transaction and its SET LOCAL statement_timeout would otherwise land on the request's own connection.
* ONE VIEW PER REQUEST: ``ensure_fresh`` pins the view it judged (usable or not, and its rows) in a context variable,
  and every gate after it in that request reads the pinned view, never the clock again. So the A2A gate's admission
  and the starter caps' "is this agent capped" are always answered from the same snapshot, even across the
  MAX_AGE_SECONDS boundary. A caller with no pin (a job, a test) judges at the moment it asks, as before. The read
  switch is still read live: turning it off drops table approvals at once, pinned or not.

The env lists stay as the emergency override: the gates take their union with this. Turning the switch off drops
every table approval at once.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import time
from dataclasses import dataclass
from typing import Dict, FrozenSet, Mapping, Optional

from config.platform import is_sandbox
from db import agent_purchase_access as store

logger = logging.getLogger(__name__)

READ_ENABLED_ENV = "AGENT_PURCHASE_ACCESS_READ_ENABLED"
REFRESH_SECONDS = 30.0
MAX_AGE_SECONDS = 120.0
READ_WAIT_SECONDS = 2.0
READ_STATEMENT_TIMEOUT_MS = 1500
_TRUTHY = frozenset({"1", "true", "on", "yes"})

#: agent_id -> True while its starter caps apply.
_snapshot: Dict[str, bool] = {}
_loaded_at: Optional[float] = None
_task: "Optional[asyncio.Task[None]]" = None
#: Bumped by reset_for_tests, so a pin left in a reused context from before a reset is never read.
_generation = 0


@dataclass(frozen=True)
class _View:
    generation: int
    usable: bool
    environment: str
    rows: Mapping[str, bool]


_pinned: "contextvars.ContextVar[Optional[_View]]" = contextvars.ContextVar("purchase_access_view", default=None)


def read_enabled() -> bool:
    return (os.getenv(READ_ENABLED_ENV) or "").strip().lower() in _TRUTHY


def current_environment() -> str:
    return store.SANDBOX if is_sandbox() else store.PRODUCTION


def _clock() -> float:
    """The snapshot's age clock (time.monotonic); its own name so a test can move it without moving the loop's."""
    return time.monotonic()


def _fresh_for(seconds: float) -> bool:
    return _loaded_at is not None and (_clock() - _loaded_at) <= seconds


def _usable(environment: str) -> bool:
    return read_enabled() and environment == current_environment() and _fresh_for(MAX_AGE_SECONDS)


def _judge() -> _View:
    environment = current_environment()
    return _View(_generation, _usable(environment), environment, _snapshot)


def _view() -> _View:
    """The view pinned by this request's ``ensure_fresh``, else one judged now."""
    pinned = _pinned.get()
    return pinned if pinned is not None and pinned.generation == _generation else _judge()


def approved_agents(environment: str) -> FrozenSet[str]:
    view = _view()
    # read_enabled() again, live: a pin never outlives the kill switch.
    usable = view.usable and read_enabled() and environment == view.environment
    return frozenset(view.rows) if usable else frozenset()


def starter(agent_id: str) -> bool:
    """True when ``agent_id`` is approved in this environment's table and its starter caps still apply."""
    view = _view()
    return view.usable and read_enabled() and bool(view.rows.get(agent_id))


def _own_task(coro) -> "asyncio.Task[None]":
    """``coro`` as a task in an EMPTY context, so it takes its own pooled connection (see the module docstring)."""
    return asyncio.get_running_loop().create_task(coro, context=contextvars.Context())


async def _read() -> Dict[str, bool]:
    from db.database import IS_POSTGRES, database

    async with database.transaction():
        if IS_POSTGRES:
            await database.execute(f"SET LOCAL statement_timeout = '{int(READ_STATEMENT_TIMEOUT_MS)}'")
        if not await store.table_present():
            return {}
        return await store.approved_agents(current_environment())


async def _refresh() -> None:
    global _snapshot, _loaded_at
    try:
        _snapshot = dict(await _read())
        _loaded_at = _clock()
    except Exception as exc:  # noqa: BLE001 - the previous snapshot stays until it ages out
        logger.warning("purchase_access: approved-agent read failed error_type=%s", type(exc).__name__)


async def ensure_fresh() -> None:
    """Never raises, and never holds a request that has a usable snapshot (see the module docstring)."""
    try:
        await _ensure_fresh()
    finally:
        _pinned.set(_judge())


async def _ensure_fresh() -> None:
    global _task
    if not read_enabled() or _fresh_for(REFRESH_SECONDS):
        return
    if _task is None or _task.done():
        _task = _own_task(_refresh())
    if _fresh_for(MAX_AGE_SECONDS):
        return
    try:
        await asyncio.wait_for(asyncio.shield(_task), READ_WAIT_SECONDS)
    except Exception:  # noqa: BLE001 - timeout: the env lists answer alone this time
        pass


def reset_for_tests() -> None:
    global _snapshot, _loaded_at, _task, _generation
    _snapshot, _loaded_at, _task = {}, None, None
    _generation += 1

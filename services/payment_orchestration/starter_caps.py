"""Starter caps: a newly approved partner agent's daily order count and spend, enforced at create (migration 333).

Design: reports/agent_self_service_go_live_design_2026_12_17.md, section 4 (Peng 12-17: automatic approval, made
safe by starter limits that lift after clean orders).

SWITCH: AGENT_STARTER_CAPS_ENABLED, OFF by default (Peng 12-17: "since it's just launch for the first partner now, we
should not put a limit on the first partner and watch the data for two weeks, then we decide"). Off, ``applies`` is
False for every agent, so ``enforce`` and ``recheck_at_write`` return at once with no database read and no lock, on
every path. The caps, their defaults, the lift and the gateway's refusal stay built; the decision data is the
read-only report in services/payment_orchestration/starter_caps_report.py (design note section 4a).

WHO IS CAPPED: in production, an agent approved in migration 333's table whose caps have not lifted
(``purchase_access.starter``, from the same per-request view that admitted it). Not capped:
* an agent on A2A_RAIL_PILOT_AGENT_IDS, the list that admits it to the A2A rail by itself (the override). Being on
  another list (AGENPAZ_DYNAMIC_PURCHASE_AGENT_IDS) does not exempt an agent the table admits to the A2A rail;
* the sandbox (nothing is charged there, and the caps never lift there).
Nothing here reads the database for any other agent.

WHAT IS COUNTED, per UTC day, from the agent's own rows in the rail tables a create can open (a2a_rail_purchases,
shop_pay_purchases when present, reap_agentic_purchases), excluding the states that never charge (failed, refused,
expired):
* the order count, against AGENT_STARTER_CAPS_ORDERS_PER_DAY (default 10);
* spend in the attempt's own currency, ``our_price_minor * quantity`` summed plus this attempt's, against
  AGENT_STARTER_CAPS_SPEND_PER_DAY (``CUR:minor`` entries, the A2A_RAIL_MAX_TOTAL_MINOR format; default
  USD:50000,CAD:70000,SGD:70000,AUD:75000). A currency with no entry is refused for a capped agent (fail closed).
A refusal is 429 ``agent_daily_limit_reached`` and says nothing else.

The caps are PER CURRENCY: each currency's spend is checked against its own entry, so an agent that buys in all four
default currencies can spend about USD 1.9k in a day in all (500 USD + 700 CAD + 700 SGD + 750 AUD). Spend is our
price times quantity: shipping and tax are not counted.

WHEN, twice:
* ``enforce``: at the first point of ``_create_attempt_scoped`` that sees new attempts only (after the replay branches
  and the required price, before the router and any write), so a replay is never capped and a refusal costs nothing;
* ``recheck_at_write``: again INSIDE the A2A and Shop Pay rails' purchase-writing transaction, right before the
  insert, under a per-agent ``pg_advisory_xact_lock``. Parallel creates for one agent (its many buyers at once) all
  pass the first check; at the write they queue on the lock, each counts the rows the ones before it committed, and
  the one past the cap is refused there and writes nothing. (The Reap rail, which the table does not open, has only
  the first check.) On SQLite the writer is already serialized.
Each read runs under its own statement_timeout; the lock wait under a lock_timeout. A timeout there is an error
(nothing is written; the caller's outcome is unknown and it retries the same key), never a silent pass.

LIFT: the job (jobs/agent_purchase_access_check.py) lifts them once the agent has AGENT_STARTER_CAPS_LIFT_AFTER_CLEAN_ORDERS
(default 20) completed purchases since its approval.
"""
from __future__ import annotations

import os
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional

from db.database import IS_POSTGRES, database

ENABLED_ENV = "AGENT_STARTER_CAPS_ENABLED"
ORDERS_ENV = "AGENT_STARTER_CAPS_ORDERS_PER_DAY"
SPEND_ENV = "AGENT_STARTER_CAPS_SPEND_PER_DAY"
LIFT_ENV = "AGENT_STARTER_CAPS_LIFT_AFTER_CLEAN_ORDERS"
DEFAULT_ORDERS = 10
DEFAULT_SPEND = "USD:50000,CAD:70000,SGD:70000,AUD:75000"
DEFAULT_LIFT = 20
REFUSAL = "agent_daily_limit_reached"
READ_STATEMENT_TIMEOUT_MS = 1500
LOCK_TIMEOUT_MS = 3000

#: The rail tables a create can open, each with its agent column and states that never charge. One `failed` ending was charged
#: first: `operator_confirmed_refunded`, whose money went back in full, so its amount is released like the others'.
RAIL_TABLES = ("a2a_rail_purchases", "shop_pay_purchases", "reap_agentic_purchases")
NEVER_CHARGED = ("failed", "refused", "expired")

_CAP_RE = re.compile(r"^([A-Z]{3}):([1-9][0-9]{0,11})$")


@dataclass(frozen=True)
class Caps:
    orders_per_day: int
    spend_per_day_minor: Mapping[str, int] = field(default_factory=dict)
    lift_after_clean_orders: int = DEFAULT_LIFT


def _int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else default


def _spend(raw: str) -> Dict[str, int]:
    caps: Dict[str, int] = {}
    for entry in raw.split(","):
        match = _CAP_RE.match(entry.replace(" ", "").upper())
        if match:
            caps[match[1]] = int(match[2])
    return caps


def settings() -> Caps:
    """The caps in force, read per call. An unusable value falls back to its default, never to no cap."""
    spend = _spend(os.getenv(SPEND_ENV) or "") or _spend(DEFAULT_SPEND)
    return Caps(orders_per_day=_int(ORDERS_ENV, DEFAULT_ORDERS), spend_per_day_minor=spend,
                lift_after_clean_orders=_int(LIFT_ENV, DEFAULT_LIFT))


def enabled() -> bool:
    """AGENT_STARTER_CAPS_ENABLED: off unless set to a true value."""
    return (os.getenv(ENABLED_ENV) or "").strip().lower() in ("1", "true", "yes", "on")


def applies(agent_id: str) -> bool:
    """Capped: the switch on, production, approved in the table with caps not lifted, and not on the A2A rail's own
    env list."""
    from db import agent_purchase_access as store
    from services.payment_orchestration import purchase_access, router

    return (enabled()
            and purchase_access.current_environment() == store.PRODUCTION
            and purchase_access.starter(agent_id)
            and agent_id not in router.env_pilot_agents())


def _day_start(now: datetime) -> datetime:
    return now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


async def _present_tables(db: Any) -> tuple:
    if IS_POSTGRES:
        row = dict(await db.fetch_one(
            "SELECT " + ", ".join(f"to_regclass('public.{t}') IS NOT NULL AS {t}" for t in RAIL_TABLES)))
        return tuple(t for t in RAIL_TABLES if row.get(t))
    found = await db.fetch_all(
        "SELECT name AS t FROM sqlite_master WHERE type = 'table' AND name IN "
        "('a2a_rail_purchases', 'shop_pay_purchases', 'reap_agentic_purchases')")
    present = {str(dict(r)["t"]) for r in found}
    return tuple(t for t in RAIL_TABLES if t in present)


@asynccontextmanager
async def _local_settings(db: Any, **settings: str):
    """Inside a transaction: ``SET LOCAL`` each setting for the body, then put back what was there, so a bound taken
    here never reaches the rest of the caller's transaction (a SET LOCAL inside a savepoint outlives its release).
    Not put back when the body raised: the transaction is aborted and rolls back anyway. Postgres only."""
    if not IS_POSTGRES:
        yield
        return
    before = {}
    for name, value in settings.items():
        before[name] = await db.fetch_val("SELECT current_setting(:name)", {"name": name})
        await db.execute("SELECT set_config(:name, :value, true)", {"name": name, "value": value})
    yield
    for name, value in before.items():
        await db.execute("SELECT set_config(:name, :value, true)", {"name": name, "value": value})


async def usage_today(agent_id: str, currency: str, *, now: Optional[datetime] = None,
                      db: Any = None) -> Dict[str, int]:
    """{"orders": n, "spend_minor": m}: the agent's purchases since 00:00 UTC that may charge, and their spend in
    ``currency``."""
    db = database if db is None else db
    since = _day_start(now or datetime.now(timezone.utc))
    orders = spend = 0
    for table in await _present_tables(db):
        row = await db.fetch_one(
            f"SELECT COUNT(*) AS n, COALESCE(SUM(CASE WHEN currency = :currency "
            f"THEN our_price_minor * quantity ELSE 0 END), 0) AS spend FROM {table} "
            f"WHERE agent_id = :agent_id AND created_at >= :since "
            f"AND state NOT IN ('failed', 'refused', 'expired')",
            {"agent_id": agent_id, "since": since, "currency": currency})
        d = dict(row) if row is not None else {}
        orders += int(d.get("n") or 0)
        spend += int(d.get("spend") or 0)
    return {"orders": orders, "spend_minor": spend}


async def enforce(agent_id: str, *, unit_minor: int, quantity: int, currency: str,
                  now: Optional[datetime] = None, db: Any = None) -> None:
    """Raise PurchaseRefused(REFUSAL) when this new attempt would pass a capped agent's daily caps. No read at all
    for an agent the caps do not apply to."""
    if not applies(agent_id):
        return
    db = database if db is None else db
    async with db.transaction():
        async with _local_settings(db, statement_timeout=f"{READ_STATEMENT_TIMEOUT_MS}ms"):
            await _check(agent_id, unit_minor=unit_minor, quantity=quantity, currency=currency, now=now, db=db)


async def recheck_at_write(agent_id: str, *, unit_minor: int, quantity: int, currency: str,
                           now: Optional[datetime] = None, db: Any = None) -> None:
    """The same check, inside the caller's purchase-writing transaction and before its insert, under a per-agent
    advisory lock held to that transaction's end (see the module docstring). Raises PurchaseRefused(REFUSAL), which
    rolls the caller's transaction back. Nothing at all for an agent the caps do not apply to."""
    if not applies(agent_id):
        return
    db = database if db is None else db
    async with _local_settings(db, lock_timeout=f"{LOCK_TIMEOUT_MS}ms",
                               statement_timeout=f"{READ_STATEMENT_TIMEOUT_MS}ms"):
        if IS_POSTGRES:
            await db.execute("SELECT pg_advisory_xact_lock(CAST(hashtext(CAST(:k AS text)) AS bigint))",
                             {"k": f"starter_caps:{agent_id}"})
        await _check(agent_id, unit_minor=unit_minor, quantity=quantity, currency=currency, now=now, db=db)


async def _check(agent_id: str, *, unit_minor: int, quantity: int, currency: str, now: Optional[datetime],
                 db: Any) -> None:
    from services.reap_agentic_purchase import PurchaseRefused

    caps = settings()
    code = str(currency or "").upper()
    cap = caps.spend_per_day_minor.get(code)
    if cap is None:
        raise PurchaseRefused(REFUSAL)
    used = await usage_today(agent_id, code, now=now, db=db)
    if used["orders"] + 1 > caps.orders_per_day or used["spend_minor"] + int(unit_minor) * int(quantity) > cap:
        raise PurchaseRefused(REFUSAL)

"""What the starter caps WOULD have refused: per agent, per UTC day, from the rail tables, read-only.

Peng 12-17: the caps ship off (AGENT_STARTER_CAPS_ENABLED); "watch the data for two weeks, then we decide" (around
12-31). This is that data. No table and no write: one SELECT per rail table over the window, then the caps' own rule
(starter_caps.settings, the same order and per-currency spend check as starter_caps._check) replayed in memory, in
creation order, per agent and UTC day.

Per agent and UTC day:
  created              rows created (every create that reached a rail row; a refusal at the door before any row
                       was written is not here: no per-agent record of those exists, design note section 5)
  completed            rows now `completed`
  spend_minor          {currency: our_price_minor * quantity} over the rows that may charge (state not failed,
                       refused or expired). ITEM PRICES ONLY: shipping and tax are not in these columns.
  refusals             {reason: n} over rows `refused` or `failed`: refusal_reason, else last_error_code, else the state
  would_refuse         {"orders": n, "spend": n, "no_cap_currency": n}: the rows the caps in force would have
                       refused at create, and why (first reason that applies)
  would_refuse_spend_minor
                       {currency: what those rows would have spent}
  capped_if_on         would the caps apply to this agent NOW if the switch were on (production, approved in
                       migration 333's table, caps not lifted, not on A2A_RAIL_PILOT_AGENT_IDS). Today's state, not the
                       day's.

The replay is an approximation, stated: a row that later failed, was refused or expired counted against the caps
only while it was in flight; here it never counts (its state is read now). A row the caps would have refused is not
counted for the rows after it, as it would never have been created.

Run (a production read: needs Peng's go in the controller session, through the one-off gate):
    python -m services.payment_orchestration.starter_caps_report --since 2026-12-17 --until 2026-12-31
It prints one JSON object per line, agent and day; nothing else is read or written.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from db.database import database
from services.payment_orchestration import starter_caps

NEVER_CHARGED = frozenset(starter_caps.NEVER_CHARGED)


def _utc(value: Any) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


async def _rows(since: datetime, until: datetime, db: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for table in await starter_caps._present_tables(db):
        for r in await db.fetch_all(
                f"SELECT agent_id, created_at, state, currency, our_price_minor, quantity, refusal_reason, "
                f"last_error_code FROM {table} WHERE created_at >= :since AND created_at < :until",
                {"since": since, "until": until}):
            out.append({**dict(r), "rail_table": table})
    return out


def _capped_if_on(agent_id: str, table_rows: Dict[str, Dict[str, Any]]) -> bool:
    from services.payment_orchestration import router

    row = table_rows.get(agent_id)
    return bool(row and row.get("status") == "approved" and row.get("caps_lifted_at") is None
                and agent_id not in router.env_pilot_agents())


async def _access_rows(db: Any) -> Dict[str, Dict[str, Any]]:
    """Production rows of migration 333's table, when it exists (read-only)."""
    from db import agent_purchase_access as store

    try:
        rows = await db.fetch_all(
            "SELECT agent_id, status, caps_lifted_at FROM agent_purchase_access WHERE environment = :e",
            {"e": store.PRODUCTION})
    except Exception:  # not applied yet: nobody is approved by the table
        return {}
    return {str(dict(r)["agent_id"]): dict(r) for r in rows}


async def report(since: datetime, until: datetime, *, db: Any = None) -> List[Dict[str, Any]]:
    """One dict per (agent, UTC day) with any row created in [since, until), sorted by agent then day."""
    db = database if db is None else db
    caps = starter_caps.settings()
    table_rows = await _access_rows(db)
    days: Dict[tuple, List[Dict[str, Any]]] = defaultdict(list)
    for r in await _rows(since, until, db):
        at = _utc(r["created_at"])
        days[(str(r["agent_id"]), at.date().isoformat())].append({**r, "created_at": at})
    out = []
    for (agent_id, day), rows in sorted(days.items()):
        rows.sort(key=lambda r: (r["created_at"], r["rail_table"]))
        spend: Counter = Counter()
        refusals: Counter = Counter()
        would: Counter = Counter()
        would_spend: Counter = Counter()
        kept_orders = 0
        kept_spend: Counter = Counter()
        for r in rows:
            currency = str(r["currency"] or "").upper()
            amount = int(r["our_price_minor"] or 0) * int(r["quantity"] or 0)
            state = str(r["state"])
            charges = state not in NEVER_CHARGED
            if charges:
                spend[currency] += amount
            if state in ("refused", "failed"):
                refusals[str(r["refusal_reason"] or r["last_error_code"] or state)] += 1
            cap = caps.spend_per_day_minor.get(currency)
            why = ("no_cap_currency" if cap is None
                   else "orders" if kept_orders + 1 > caps.orders_per_day
                   else "spend" if kept_spend[currency] + amount > cap else None)
            if why is not None:
                would[why] += 1
                would_spend[currency] += amount
            elif charges:
                kept_orders += 1
                kept_spend[currency] += amount
        out.append({
            "agent_id": agent_id, "day": day, "created": len(rows),
            "completed": sum(1 for r in rows if r["state"] == "completed"),
            "spend_minor": dict(sorted(spend.items())), "refusals": dict(sorted(refusals.items())),
            "would_refuse": {k: int(would[k]) for k in ("orders", "spend", "no_cap_currency")},
            "would_refuse_spend_minor": dict(sorted(would_spend.items())),
            "capped_if_on": _capped_if_on(agent_id, table_rows),
        })
    return out


def _day(raw: str) -> datetime:
    return datetime.combine(date.fromisoformat(raw), datetime.min.time(), tzinfo=timezone.utc)


async def _main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--since", required=True, help="first UTC day, YYYY-MM-DD")
    parser.add_argument("--until", required=True, help="last UTC day, YYYY-MM-DD (inclusive)")
    args = parser.parse_args(argv)
    await database.connect()
    try:
        for line in await report(_day(args.since), _day(args.until) + timedelta(days=1)):
            print(json.dumps(line, sort_keys=True, separators=(",", ":")))
    finally:
        await database.disconnect()


if __name__ == "__main__":
    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    asyncio.run(_main())

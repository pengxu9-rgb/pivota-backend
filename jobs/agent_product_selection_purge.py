"""Scheduler job: clear product-selection snapshots, and delete selections that never opened a purchase, 72 hours after
they expire (db/agent_product_selections.purge, RETENTION_SECONDS). What the ledger's docstring and migration 325 promise:
no picker data kept past its use (no buyer contact is ever stored there; `data` holds the page's snapshot and quote).

A row that opened a purchase keeps its non-contact columns (the agent's client_reference -> purchase link); a row in
`starting` is never touched (the open's retry settles it). One transaction per run; the statements are bounded by the
table, which holds at most one row per (agent, buyer, client_reference).

UNTIL MIGRATION 325 IS APPLIED there is no table: the run reads that first and answers {"skipped": "no_table"},
touching nothing. Cron at four fixed minutes of every hour (services/audit_scheduler.py).

ON BY DEFAULT. AGENT_PRODUCT_SELECTION_PURGE_DISABLED ("1", "true", "on", "yes", read per run) is the off switch.

    POST /admin/scheduler/jobs/agent_product_selection_purge/run-now    # one forced run, same path
"""

from __future__ import annotations

import json
import os
import time
from typing import Any, Dict

import db.agent_product_selections as selections
from db.database import IS_POSTGRES
from utils.logger import logger as pivota_logger

JOB_ID = "agent_product_selection_purge"
SUMMARY_PREFIX = "agent_product_selection_purge: "
DISABLED_ENV = "AGENT_PRODUCT_SELECTION_PURGE_DISABLED"
_TRUTHY = frozenset({"1", "true", "on", "yes"})


def is_enabled() -> bool:
    """True unless the off switch is set: the default is ON."""
    return (os.getenv(DISABLED_ENV) or "").strip().lower() not in _TRUTHY


async def _table_present() -> bool:
    """The ledger's own handle and search_path (the table is created unqualified, like every migration's)."""
    database = selections.database
    if IS_POSTGRES:
        found = await database.fetch_one("SELECT to_regclass(:name) IS NOT NULL AS present", {"name": selections.TABLE})
        return bool(found and dict(found)["present"])
    found = await database.fetch_one(
        "SELECT 1 AS present FROM sqlite_master WHERE type = 'table' AND name = :name", {"name": selections.TABLE})
    return found is not None


async def run_agent_product_selection_purge() -> Dict[str, Any]:
    if not is_enabled():
        return {"skipped": "disabled"}
    if not await _table_present():
        return {"skipped": "no_table"}
    result: Dict[str, Any] = dict(await selections.purge(now=int(time.time())))
    pivota_logger.info("%s%s", SUMMARY_PREFIX, json.dumps(result, sort_keys=True, separators=(",", ":")))
    return result

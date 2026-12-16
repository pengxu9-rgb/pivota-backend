"""Scheduler job: clear basket snapshots, and delete baskets the buyer never approved, 72 hours after they expire.

The basket ledger (db/agent_product_baskets, migration 327, ADR-035 D7) keeps the buyer's picks in `data` while a
basket is open. purge() clears that snapshot RETENTION_SECONDS after the basket's expiry, and deletes a basket (with
its store rows) that never reached the buyer's approval. An approved basket keeps its non-contact columns and its
stores: they link the agent's client_reference to each store's purchase. A basket still approved or placing keeps its
snapshot until it finishes.

Inert until migration 327 is applied: the job reads whether the table exists first and skips without it. Cron at
two fixed minutes of every hour (services/audit_scheduler.py). Logs counts only.

ON BY DEFAULT. AGENT_PRODUCT_BASKET_PURGE_DISABLED ("1", "true", "on", "yes", read per run) is the off switch.

NOT behind the basket dial (AGENT_PRODUCT_BASKET_ENABLED), unlike the placing job: the 72 h deletion is a privacy
promise (buyer data kept at most 72 h past expiry), so turning the dial off after real baskets exist, a rollback,
must never pause it. On empty tables (327 applied, dial never on) a run writes nothing.

    POST /admin/scheduler/jobs/agent_product_basket_purge/run-now    # one forced run, same path
"""

from __future__ import annotations

import json
import os
import time
from typing import Any, Dict

from db import agent_product_baskets as baskets
from db.database import IS_POSTGRES
from utils.logger import logger as pivota_logger

SUMMARY_PREFIX = "agent_product_basket_purge: "
DISABLED_ENV = "AGENT_PRODUCT_BASKET_PURGE_DISABLED"
_TRUTHY = frozenset({"1", "true", "on", "yes"})


def is_enabled() -> bool:
    """True unless the off switch is set: the default is ON."""
    return (os.getenv(DISABLED_ENV) or "").strip().lower() not in _TRUTHY


async def _installed() -> bool:
    if IS_POSTGRES:
        # Unqualified, as the ledger's own statements name it: resolved through the connection's search_path.
        row = await baskets.database.fetch_one(
            "SELECT to_regclass(:name) IS NOT NULL AS present", {"name": baskets.TABLE})
    else:
        row = await baskets.database.fetch_one(
            "SELECT count(*) = 1 AS present FROM sqlite_master WHERE type = 'table' AND name = :name",
            {"name": baskets.TABLE})
    return bool(row and row["present"])


async def run_agent_product_basket_purge() -> Dict[str, Any]:
    if not is_enabled():
        return {"skipped": "disabled"}
    if not await _installed():
        return {"skipped": "not_installed"}
    result: Dict[str, Any] = await baskets.purge(now=int(time.time()))
    pivota_logger.info("%s%s", SUMMARY_PREFIX, json.dumps(result, sort_keys=True, separators=(",", ":")))
    return result

"""Signals that suspend an approved partner agent, and the clean orders that lift its starter caps (migration 333).

Design: reports/agent_self_service_go_live_design_2026_12_17.md, sections 4 and 5. Read by the job only
(jobs/agent_purchase_access_check.py), never on a request path.

The source is the agent's own rows in the rail tables a create can open (a2a_rail_purchases, shop_pay_purchases when
present, reap_agentic_purchases). One grouped query per table per run. Reads only state and code columns: no buyer,
store, product or price.

Signals over the last WINDOW, counting only rows created since the agent's current approval, first match wins:
  outcome_unknown_spike      >= OUTCOME_UNKNOWN_MIN rows whose last_error_code is an unknown outcome
                             (a2a: outcome_unknown:*, vic_order_outcome_unknown, money_result_seen; shop_pay:
                             complete_outcome_unknown, create_outcome_unknown; reap: checkout_unresolvable:*)
  excluded_seller_attempts   >= EXCLUDED_SELLER_MIN rows refused or failed with seller_excluded AND at least
                             EXCLUDED_SELLER_SHARE of the agent's rows (controller 12-17: buyers paste links to
                             excluded sellers all the time; only a pattern, never a few, is the agent's doing)
  refusal_spike              >= REFUSAL_MIN rows refused or failed AND at least REFUSAL_SHARE of the agent's rows

Each signal carries its counts ("rows=12 refused=7 unknown=3 excluded=0"), kept on the suspension's history row and
named in its notice.

Not computed (gaps, named in the design): a create-time refusal writes no per-agent row, so only worker-side
refusals count; no dispute or chargeback is linked to an agent purchase, so `dispute` is reserved.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, Optional, Tuple

from db.database import database
from services.payment_orchestration.starter_caps import _present_tables

WINDOW = timedelta(hours=24)
OUTCOME_UNKNOWN_MIN = 3
EXCLUDED_SELLER_MIN = 10
EXCLUDED_SELLER_SHARE = 0.5
REFUSAL_MIN = 10
REFUSAL_SHARE = 0.5

_UNKNOWN = {
    "a2a_rail_purchases": ("last_error_code LIKE 'outcome_unknown:%' "
                           "OR last_error_code IN ('vic_order_outcome_unknown', 'money_result_seen')"),
    "shop_pay_purchases": "last_error_code IN ('complete_outcome_unknown', 'create_outcome_unknown')",
    "reap_agentic_purchases": "last_error_code LIKE 'checkout_unresolvable:%'",
}


async def tallies(*, since: datetime, db: Any = None) -> Dict[str, Dict[str, int]]:
    """approved production agent -> {"rows", "refused", "unknown", "excluded"} over its rows created since ``since``
    AND since its current approval (so rows from before a lifted suspension never suspend it again)."""
    db = database if db is None else db
    out: Dict[str, Dict[str, int]] = {}
    for table in await _present_tables(db):
        unknown = _UNKNOWN[table].replace("last_error_code", "t.last_error_code")
        rows = await db.fetch_all(
            f"SELECT t.agent_id AS agent_id, COUNT(*) AS n_rows, "
            f"SUM(CASE WHEN t.state IN ('refused', 'failed') THEN 1 ELSE 0 END) AS n_refused, "
            f"SUM(CASE WHEN {unknown} THEN 1 ELSE 0 END) AS n_unknown, "
            f"SUM(CASE WHEN t.state IN ('refused', 'failed') AND (t.refusal_reason = 'seller_excluded' "
            f"OR t.last_error_code = 'seller_excluded') THEN 1 ELSE 0 END) AS n_excluded "
            f"FROM {table} t JOIN agent_purchase_access p ON p.agent_id = t.agent_id "
            f"AND p.environment = 'production' AND p.status = 'approved' "
            f"WHERE t.created_at >= :since AND t.created_at >= p.approved_at GROUP BY t.agent_id",
            {"since": since})
        for r in rows:
            d = dict(r)
            t = out.setdefault(str(d["agent_id"]), {"rows": 0, "refused": 0, "unknown": 0, "excluded": 0})
            t["rows"] += int(d["n_rows"] or 0)
            t["refused"] += int(d["n_refused"] or 0)
            t["unknown"] += int(d["n_unknown"] or 0)
            t["excluded"] += int(d["n_excluded"] or 0)
    return out


def detail(t: Dict[str, int]) -> str:
    """The counts a signal is judged on, as the history row's ``detail``."""
    return " ".join(f"{k}={int(t[k])}" for k in ("rows", "refused", "unknown", "excluded"))


def signal(t: Dict[str, int]) -> Optional[Tuple[str, str]]:
    """(suspend reason, counts) these tallies call for, or None."""
    if t["unknown"] >= OUTCOME_UNKNOWN_MIN:
        return "outcome_unknown_spike", detail(t)
    if t["excluded"] >= EXCLUDED_SELLER_MIN and t["excluded"] / t["rows"] >= EXCLUDED_SELLER_SHARE:
        return "excluded_seller_attempts", detail(t)
    if t["refused"] >= REFUSAL_MIN and t["refused"] / t["rows"] >= REFUSAL_SHARE:
        return "refusal_spike", detail(t)
    return None


async def completed_since(agent_id: str, since: datetime, *, db: Any = None) -> int:
    """The agent's completed purchases created since ``since`` (its approval): the clean orders that lift caps."""
    db = database if db is None else db
    total = 0
    for table in await _present_tables(db):
        total += int(await db.fetch_val(
            f"SELECT COUNT(*) FROM {table} WHERE agent_id = :agent_id AND state = 'completed' "
            f"AND created_at >= :since", {"agent_id": agent_id, "since": since}) or 0)
    return total

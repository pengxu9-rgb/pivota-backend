"""Agent-scoped, internal hold inputs for outstanding buyer actions."""

from typing import Any, Dict, Optional

from db.database import IS_POSTGRES, database


_ACTION_GUARDS = {
    "a2a": """SELECT state, last_error_code, pending_write, order_id,
                     (payment_token_id IS NOT NULL) AS payment_token_id FROM a2a_rail_purchases
              WHERE id = :id AND agent_id = :agent_id""",
    "reap": """SELECT state, last_error_code, dispatch_tracking_version, checkout_dispatch_key,
                      reap_checkout_id FROM reap_agentic_purchases
               WHERE id = :id AND agent_id = :agent_id""",
}


async def action_guard(rail: str, rail_id: str, agent_id: str, *, lock: bool) -> Optional[Dict[str, Any]]:
    """Internal hold inputs only. Lock inside a transaction to serialize a buyer action with worker holds."""
    if rail not in _ACTION_GUARDS:
        return None
    if lock and not IS_POSTGRES:
        # SQLite starts deferred transactions. Reserve the writer before the
        # read so simultaneous form submissions cannot deadlock on upgrade.
        # Reserve against the mutable rail table only. The empty predicate
        # changes no rows and fires no SQLite row triggers. Consents are insert-only.
        if rail == "a2a":
            await database.execute("UPDATE a2a_rail_purchases SET updated_at = updated_at WHERE 1 = 0")
        else:
            await database.execute("UPDATE reap_agentic_purchases SET updated_at = updated_at WHERE 1 = 0")
    sql = _ACTION_GUARDS[rail] + (" FOR UPDATE" if lock and IS_POSTGRES else "")
    row = await database.fetch_one(sql, {"id": rail_id, "agent_id": agent_id})
    return dict(row) if row is not None else None

"""The Shop Pay rail's stop rows: the runtime kill switch for its one `complete_checkout` (ADR-036, H5).

While a row here is not cleared, no Shop Pay purchase is begun: `db/shop_pay_rail_ledger.begin_complete_as_holder`
writes the journal (`completing`) only `AND NOT EXISTS` an active stop, in the SAME statement, so a stop written
before that statement commits stops it, and there is no window between a check and the begin. The sender also reads
the stop before its fresh store read (`complete_stopped`), so a stopped rail makes no store call at all.

Unlike SHOP_PAY_COMPLETE_KILL_SWITCH (an env value: a new revision on web and worker), a stop needs no deploy. It
stops BEGINS only: a purchase already `completing` is read as before (it may have been charged), never resent.

  stop_completes   writes the stop. Idempotent: an active stop is left as it is (one active row at most, a partial
                   unique index). Written by an operator (scripts/ops/shop_pay_complete_stop.py, a gated one-off) or by
                   the sender itself when a store completes a purchase for an amount other than the buyer's tap.
  clear_stop       only a named person clears one, with a note (a CHECK holds it). Nothing clears a stop by itself.
  complete_stopped True while a stop is active, AND whenever the table cannot be read: fail closed.

The same DDL is in db/migrations/323_shop_pay_rail_stops.sql.disabled (HAND-APPLIED by its kit). The boot builds it
where it builds 316 (db/shop_pay_rail_ledger.ensure_shop_pay_rail_schema): SQLite always, Postgres only with
SHOP_PAY_RAIL_SCHEMA_ENABLED on, and production never. Until it is applied, every begin is refused.
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any, Dict, Optional

from db.database import IS_POSTGRES, database

logger = logging.getLogger(__name__)

SCOPE = "complete"
#: Who wrote a stop: a person, or the sender on a completed amount that is not the buyer's tap.
STOP_TRIGGERS = ("operator", "amount_mismatch")

_REASON_RE = re.compile(r"^[a-z0-9_:.-]{1,64}\Z")
_PERSON_RE = re.compile(r"^[A-Za-z0-9_.@+:-]{1,128}\Z")
_PURCHASE_RE = re.compile(r"^sp_[0-9a-f]{24}\Z")
_NOTE_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,500}\Z")

_CREATE_STOPS_PG = """
CREATE TABLE IF NOT EXISTS shop_pay_rail_stops (
    stop_id VARCHAR(40) PRIMARY KEY,
    scope VARCHAR(16) NOT NULL DEFAULT 'complete' CONSTRAINT ck_shop_pay_rail_stops_scope CHECK (scope = 'complete'),
    stop_trigger VARCHAR(16) NOT NULL
        CONSTRAINT ck_shop_pay_rail_stops_trigger CHECK (stop_trigger::text IN ('operator', 'amount_mismatch')),
    reason VARCHAR(64) NOT NULL,
    purchase_id VARCHAR(40),
    stopped_by VARCHAR(128) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    cleared_at TIMESTAMPTZ,
    cleared_by VARCHAR(128),
    clear_note VARCHAR(500),
    CONSTRAINT ck_shop_pay_rail_stops_cleared_by_person
        CHECK (cleared_at IS NULL OR (cleared_by IS NOT NULL AND clear_note IS NOT NULL))
)
"""
_CREATE_STOPS_SQLITE = (_CREATE_STOPS_PG.replace("TIMESTAMPTZ", "TIMESTAMP")
                        .replace("clock_timestamp()", "CURRENT_TIMESTAMP").replace("stop_trigger::text", "stop_trigger"))
_CREATE_ACTIVE_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS uq_shop_pay_rail_stops_active ON shop_pay_rail_stops (scope)
 WHERE cleared_at IS NULL
"""
#: 323 missing, read with no DDL (production's boot).
STOPS_TABLE_ABSENT = "to_regclass('shop_pay_rail_stops') IS NULL"

#: The predicate `begin_complete_as_holder` adds to its UPDATE (the table name is unqualified, as every statement of
#: the rail's ledger is: the app's search_path).
ACTIVE_STOP_EXISTS = "EXISTS (SELECT 1 FROM shop_pay_rail_stops WHERE scope = 'complete' AND cleared_at IS NULL)"


async def ensure_shop_pay_rail_stops_schema(*, postgres_build: bool) -> None:
    """Self-heal parity with migration 323, called by `ensure_shop_pay_rail_schema` after 316's objects.
    `postgres_build` is that function's own decision (flag on, not production); False on Postgres: no DDL."""
    if IS_POSTGRES:
        if not postgres_build:
            return
        await database.execute(_CREATE_STOPS_PG)
        from db.schema_guard import _ensure_index

        await _ensure_index(_CREATE_ACTIVE_INDEX)
        return
    await database.execute(_CREATE_STOPS_SQLITE)
    await database.execute(_CREATE_ACTIVE_INDEX)


def _row(row: Any) -> Optional[Dict[str, Any]]:
    return dict(row) if row is not None else None


_SELECT_ACTIVE_SQL = "SELECT * FROM shop_pay_rail_stops WHERE scope = 'complete' AND cleared_at IS NULL"


async def active_stop() -> Optional[Dict[str, Any]]:
    """The active stop, or None. Raises on a database error (a missing table included): see `complete_stopped`."""
    return _row(await database.fetch_one(_SELECT_ACTIVE_SQL))


async def complete_stopped() -> bool:
    """True when no complete may begin: a stop is active, or the stops cannot be read (fail closed)."""
    try:
        return await active_stop() is not None
    except Exception as err:  # noqa: BLE001 - unreadable is stopped
        logger.error("shop_pay_rail_stops: the stop table cannot be read (error_type=%s); every complete is refused",
                     type(err).__name__)
        return True


_INSERT_STOP_SQL = """
    INSERT INTO shop_pay_rail_stops (stop_id, scope, stop_trigger, reason, purchase_id, stopped_by)
    VALUES (:stop_id, 'complete', :stop_trigger, :reason, :purchase_id, :stopped_by)
    ON CONFLICT (scope) WHERE cleared_at IS NULL DO NOTHING
    RETURNING *
"""


async def stop_completes(*, stop_trigger: str, reason: str, stopped_by: str,
                         purchase_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Write the stop. Returns the new row, or None when a stop was already active (that one stays). Raises
    ValueError on a bad argument and the database's error on a failed write: a caller that must not fail logs it."""
    if stop_trigger not in STOP_TRIGGERS:
        raise ValueError("stop_trigger is not one of STOP_TRIGGERS")
    if not isinstance(reason, str) or not _REASON_RE.match(reason):
        raise ValueError("reason must be a short code")
    if not isinstance(stopped_by, str) or not _PERSON_RE.match(stopped_by):
        raise ValueError("stopped_by must name who stopped it")
    if purchase_id is not None and (not isinstance(purchase_id, str) or not _PURCHASE_RE.match(purchase_id)):
        raise ValueError("purchase_id must be an sp_ id")
    values = {"stop_id": f"sps_{uuid.uuid4().hex[:24]}", "stop_trigger": stop_trigger, "reason": reason,
              "purchase_id": purchase_id, "stopped_by": stopped_by}
    written = _row(await database.fetch_one(_INSERT_STOP_SQL, values))
    if written is not None:
        from utils import money_alerts

        money_alerts.emit("shop_pay_complete_stopped", stop_id=written["stop_id"], stop_trigger=stop_trigger,
                          reason=reason, purchase_id=purchase_id)
    return written


_CLEAR_STOP_SQL_PG = """
    UPDATE shop_pay_rail_stops
       SET cleared_at = clock_timestamp(), cleared_by = :cleared_by, clear_note = :clear_note
     WHERE scope = 'complete' AND cleared_at IS NULL
    RETURNING *
"""
_CLEAR_STOP_SQL_SQLITE = _CLEAR_STOP_SQL_PG.replace("clock_timestamp()", "CURRENT_TIMESTAMP")


async def clear_stop(*, cleared_by: str, clear_note: str) -> Optional[Dict[str, Any]]:
    """Clear the active stop: a named person, with a note. None when no stop was active."""
    if not isinstance(cleared_by, str) or not _PERSON_RE.match(cleared_by):
        raise ValueError("cleared_by must name the person")
    if not isinstance(clear_note, str) or not _NOTE_RE.match(clear_note.strip() or "\x00"):
        raise ValueError("clear_note must say why")
    values = {"cleared_by": cleared_by, "clear_note": clear_note.strip()}
    sql = _CLEAR_STOP_SQL_PG if IS_POSTGRES else _CLEAR_STOP_SQL_SQLITE
    return _row(await database.fetch_one(sql, values))

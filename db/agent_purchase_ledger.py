"""The rail-neutral purchase ledger (migration 264): one `agent_purchases` row per purchase on ANY
payment rail, pointing at that rail's own purchase row.

Payment orchestration P0. Two rails, both executor `rail_managed` (the rail places the order):
Reap (`reap_agentic_purchases`) and the A2A token rail (`a2a_rail_purchases`, migration 268).

── THE PARENT HAS NO STATE, ON PURPOSE ──────────────────────────────────────────────────────

The rail's own row is the state machine, and on Reap it is moved by a dozen writers: the
fenced transition, the claim/release, three sweeps, the operator resolutions. A `state` column
here would be a second copy of that answer, and this driver cannot hold a transaction across the
two writes (db/reap_agentic_ledger.py, driver properties 1-6), so the copy WOULD drift. So the
parent holds only what never changes after the purchase opens -- which rail, which executor,
whose purchase, how the rail was chosen -- and every status read goes to the child.
`services/payment_orchestration/rails.py` maps the child's state onto the shared vocabulary.

── WRITTEN AFTER THE RAIL'S OWN COMMIT, AND HEALED ──────────────────────────────────────────

`ensure_reap_parent` copies identity FROM the committed child row in one INSERT ... SELECT, so
the parent cannot disagree with the child about who owns it or when it was opened. It is called
by the Reap create route after that route's own transaction commits, best-effort and behind
`AGENT_PURCHASE_LEDGER_ENABLED`; it is never inside the rail's transaction, so a fault here can
never fail or roll back a Reap purchase. A parent that was never written is not an error: the
unified read heals it on first touch (`heal_reap_parents_for_owner`) and
`backfill_reap_parents` heals the rest. Both are idempotent on the (rail, rail_purchase_id)
unique index, so any number of concurrent healers leave exactly one row.

This module opens no database transactions (same reason as the Reap ledger:
databases==0.7.0 scopes connections by ContextVar, so a held transaction swallows concurrent
tasks' writes). The one nesting it does: a healer called inside a caller's transaction gives each
row a SAVEPOINT (see HEALING, ONE ROW AT A TIME). Every statement is a module-level string literal passed by name, with dialect splits as
`if`/`else` statements, so the PREPARE gate (tests/test_repo_sql_prepare_postgres.py) plans each one; a
test in tests/test_agent_purchase_ledger_postgres.py holds that.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from collections import Counter
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from db.database import IS_POSTGRES, database

# Generic row decoders, shared with the Reap ledger rather than copied: jsonb arrives as text on
# raw SQL and SQLite timestamps arrive as text; both come out of here as Python values.
from db.reap_agentic_ledger import _decode_dt, _decode_json

logger = logging.getLogger(__name__)

AGENT_PURCHASE_LEDGER_ENABLED_ENV = "AGENT_PURCHASE_LEDGER_ENABLED"
_TRUTHY = frozenset({"1", "true", "on", "yes"})

#: The vocabularies. The CHECKs in `_CREATE_TABLE_PG` hold the same strings; a test parses them
#: back out so the two cannot disagree. The CHECKs are NAMED so the next rail's migration can
#: `DROP CONSTRAINT ck_agent_purchases_rail` and re-add it (CREATE TABLE IF NOT EXISTS never alters).
RAILS = ("reap", "a2a", "shop_pay")
EXECUTORS = ("rail_managed", "ucp_complete")


def is_enabled() -> bool:
    """Default OFF. An allowlist of truthy spellings, like every dial on the payment rails."""
    return (os.getenv(AGENT_PURCHASE_LEDGER_ENABLED_ENV) or "").strip().lower() in _TRUTHY


# ── schema ───────────────────────────────────────────────────────────────────────────────────
#
# db/migrations/264_agent_purchases.sql is the same DDL. Which of the two builds the table in a given
# environment depends on its startup mode (a fast-mode boot skips db/migrations/; the boot runner
# applies unledgered files otherwise), so BOTH must be safe and identical:
# db/schema_guard.ensure_required_schema_light calls `ensure_agent_purchase_schema` on both dialects,
# and tests/test_agent_purchase_ledger_postgres.py proves the two build the same columns, indexes and
# CHECKs. The DDL is a new, empty table and two indexes on it: it locks no existing table, so it is
# safe under the boot runner's single transaction without a lock_timeout.

_CREATE_TABLE_PG = """
CREATE TABLE IF NOT EXISTS agent_purchases (
    id VARCHAR(64) PRIMARY KEY,
    rail VARCHAR(16) NOT NULL CONSTRAINT ck_agent_purchases_rail CHECK (rail::text IN ('reap', 'a2a', 'shop_pay')),
    executor VARCHAR(24) NOT NULL
        CONSTRAINT ck_agent_purchases_executor CHECK (executor::text IN ('rail_managed', 'ucp_complete')),
    rail_purchase_id VARCHAR(64) NOT NULL,
    agent_id VARCHAR(128),
    agent_user_ref_hash VARCHAR(64),
    routing_plan JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""
_CREATE_TABLE_SQLITE = (
    _CREATE_TABLE_PG.replace("TIMESTAMPTZ", "TIMESTAMP")
    .replace("JSONB", "TEXT")
    .replace("now()", "CURRENT_TIMESTAMP")
    .replace("::text IN (", " IN (")  # SQLite has no `::` cast
)

#: One parent per rail purchase. This is the index every healer's ON CONFLICT names.
_CREATE_RAIL_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_purchases_rail_purchase
    ON agent_purchases (rail, rail_purchase_id)
"""

#: The owner's history, newest first.
_CREATE_OWNER_INDEX = """
CREATE INDEX IF NOT EXISTS idx_agent_purchases_owner
    ON agent_purchases (agent_id, agent_user_ref_hash, created_at)
"""


#: Migrations 268 and 316 widened the rail CHECK (316 the executor CHECK too: the Shop Pay rail, ADR-036). A table
#: built before them keeps the narrow ones (CREATE TABLE IF NOT EXISTS never alters), so the heal re-adds them. On Postgres, on a LIVE table, in two guarded steps
#: (schema_guard.guarded_ddl: each runs only while a lock-free catalog read says it is still needed,
#: under the heal lock_timeout, and a timeout defers it to the next boot):
#:   1. DROP + ADD ... NOT VALID, in one transaction: ACCESS EXCLUSIVE only for a catalog change, no
#:      scan, and the wide CHECK binds every new row from that moment;
#:   2. VALIDATE CONSTRAINT: the scan of existing rows, under SHARE UPDATE EXCLUSIVE, which blocks
#:      neither reads nor writes.
#: Once the constraint is wide and validated, neither step's guard is true and neither ALTER runs.
#: (Step 1's guard calls pg_get_constraintdef, which takes ACCESS SHARE on the table: it waits only
#: behind an ACCESS EXCLUSIVE holder, and guarded_ddl sets its lock_timeout inside the IF, after the
#: guard, so that wait is bounded by the startup DDL deadline rather than by the heal's 500 ms.)
#: On SQLite, which cannot alter a CHECK, by rebuilding the table (local and test databases only).
#: Written `rail::text IN (...)` since 316 (as 311 and 313 write theirs): the one spelling PostgreSQL prints back the
#: same after a dump and restore, so a restored database matches this text and its boot takes no lock here. (264's
#: `rail IN (...)` printed back as another text after a restore: every boot of a restored copy re-did the ALTER.)
_RAIL_CHECK_PG_DEF = "CHECK (((rail)::text = ANY (ARRAY['reap'::text, 'a2a'::text, 'shop_pay'::text])))"
_WIDEN_RAIL_CHECK_PG = """
    ALTER TABLE agent_purchases DROP CONSTRAINT IF EXISTS ck_agent_purchases_rail;
    ALTER TABLE agent_purchases ADD CONSTRAINT ck_agent_purchases_rail CHECK (rail::text IN ('reap', 'a2a', 'shop_pay')) NOT VALID;
"""
_VALIDATE_RAIL_CHECK_PG = """
    ALTER TABLE agent_purchases VALIDATE CONSTRAINT ck_agent_purchases_rail;
"""
#: Step 1 is needed while no constraint of that name has the wide list, validated or not.
_RAIL_CHECK_WIDE_ABSENT = (
    "NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = to_regclass('agent_purchases') "
    "AND conname = 'ck_agent_purchases_rail' "
    "AND replace(pg_get_constraintdef(oid), ' NOT VALID', '') = $def$" + _RAIL_CHECK_PG_DEF + "$def$)"
)
#: Step 2 is needed while that constraint exists and is not yet validated.
_RAIL_CHECK_UNVALIDATED = (
    "EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = to_regclass('agent_purchases') "
    "AND conname = 'ck_agent_purchases_rail' AND NOT convalidated)"
)
#: The executor CHECK, the same two guarded steps (migration 316).
_EXECUTOR_CHECK_PG_DEF = "CHECK (((executor)::text = ANY (ARRAY['rail_managed'::text, 'ucp_complete'::text])))"
_WIDEN_EXECUTOR_CHECK_PG = """
    ALTER TABLE agent_purchases DROP CONSTRAINT IF EXISTS ck_agent_purchases_executor;
    ALTER TABLE agent_purchases ADD CONSTRAINT ck_agent_purchases_executor CHECK (executor::text IN ('rail_managed', 'ucp_complete')) NOT VALID;
"""
_VALIDATE_EXECUTOR_CHECK_PG = """
    ALTER TABLE agent_purchases VALIDATE CONSTRAINT ck_agent_purchases_executor;
"""
_EXECUTOR_CHECK_WIDE_ABSENT = (
    "NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = to_regclass('agent_purchases') "
    "AND conname = 'ck_agent_purchases_executor' "
    "AND replace(pg_get_constraintdef(oid), ' NOT VALID', '') = $def$" + _EXECUTOR_CHECK_PG_DEF + "$def$)"
)
_EXECUTOR_CHECK_UNVALIDATED = (
    "EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = to_regclass('agent_purchases') "
    "AND conname = 'ck_agent_purchases_executor' AND NOT convalidated)"
)
_SQLITE_TABLES_SQL = (
    "SELECT name, sql FROM sqlite_master WHERE type = 'table' "
    "AND name IN ('agent_purchases', 'agent_purchases_pre268')"
)
_SQLITE_RENAME_OLD = "ALTER TABLE agent_purchases RENAME TO agent_purchases_pre268"
_SQLITE_COPY_OLD = """
    INSERT OR IGNORE INTO agent_purchases (id, rail, executor, rail_purchase_id, agent_id, agent_user_ref_hash,
                                 routing_plan, created_at)
    SELECT id, rail, executor, rail_purchase_id, agent_id, agent_user_ref_hash, routing_plan, created_at
      FROM agent_purchases_pre268
"""
_SQLITE_DROP_OLD = "DROP TABLE agent_purchases_pre268"


async def _sqlite_tables() -> Dict[str, str]:
    return {str(r["name"]): str(r["sql"]) for r in await database.fetch_all(_SQLITE_TABLES_SQL)}


async def _sqlite_widen_rail_check() -> None:
    """Rebuild a narrow-CHECK table, resumably. The four steps are separate statements, so a crash
    can stop between any two; every boot first finishes whatever an earlier one left:
      only `_pre268`           -> crashed after the rename: create, copy, drop;
      both                     -> crashed after the create or the copy: copy (INSERT OR IGNORE), drop;
      only a narrow table      -> start: rename, create, copy, drop.
    The old table is dropped BEFORE the indexes are created: it owns their names until then."""
    # SQLite only. The early return is also what tells the PREPARE gate the statements below are
    # SQLite's (INSERT OR IGNORE is not Postgres).
    if IS_POSTGRES:
        return
    tables = await _sqlite_tables()
    # The newest vocabulary decides: a table without 'shop_pay' (migration 316) is rebuilt, whatever it has. The
    # scratch table keeps its 268 name, so a rebuild a 268-era boot left half-done is finished the same way.
    if "agent_purchases" in tables and "'shop_pay'" not in tables["agent_purchases"] and "agent_purchases_pre268" not in tables:
        await database.execute(_SQLITE_RENAME_OLD)
        tables = await _sqlite_tables()
    await database.execute(_CREATE_TABLE_SQLITE)
    if "agent_purchases_pre268" in tables:
        await database.execute(_SQLITE_COPY_OLD)
        await database.execute(_SQLITE_DROP_OLD)


async def ensure_agent_purchase_schema() -> None:
    """Self-heal parity with migrations 264, 268 and 316. Idempotent; called at every startup."""
    # `if`/`else` statements, not a conditional expression: the PREPARE gate resolves only a literal or a
    # module-level name as the first argument, and an IfExp hides BOTH statements from it.
    if IS_POSTGRES:
        await database.execute(_CREATE_TABLE_PG)
        from db.schema_guard import _heal_guarded
        from db.shop_pay_rail_ledger import shop_pay_rail_schema_enabled

        # 316's widening of a live table runs at boot only once 316 is meant to be there (applied by its kit, then
        # SHOP_PAY_RAIL_SCHEMA_ENABLED on): a deploy never changes these CHECKs by itself. With it off the boot runs
        # no heal here at all, 268's included: these guards compare with 316's text, so a 268-only heal would narrow
        # an applied 316 back. 268 is on every database this boots against (production's A2A rail writes 'a2a'
        # parents; a fresh database gets the CREATE above, which has the full lists); the 316 kit reads it first.
        if shop_pay_rail_schema_enabled():
            from config.platform import is_production

            if is_production():
                # Production never builds 316 at boot, even with the flag on: its kit applies it under its own go. Not
                # in place, a Shop Pay parent is refused by the CHECK (the rail's create writes nothing): fail closed.
                from db.schema_guard import heal_still_needed

                for needed in (_RAIL_CHECK_WIDE_ABSENT, _EXECUTOR_CHECK_WIDE_ABSENT):
                    if await heal_still_needed(needed):
                        logger.error(
                            "agent_purchases: SHOP_PAY_RAIL_SCHEMA_ENABLED is on but migration 316's CHECKs are not "
                            "applied; production never applies them at boot. Shop Pay parents are refused until its "
                            "kit applies it.")
                        break
            else:
                await _heal_guarded("agent_purchases", _RAIL_CHECK_WIDE_ABSENT, _WIDEN_RAIL_CHECK_PG)
                await _heal_guarded("agent_purchases", _RAIL_CHECK_UNVALIDATED, _VALIDATE_RAIL_CHECK_PG)
                await _heal_guarded("agent_purchases", _EXECUTOR_CHECK_WIDE_ABSENT, _WIDEN_EXECUTOR_CHECK_PG)
                await _heal_guarded("agent_purchases", _EXECUTOR_CHECK_UNVALIDATED, _VALIDATE_EXECUTOR_CHECK_PG)
        # A bare CREATE INDEX IF NOT EXISTS takes the table's SHARE lock BEFORE it looks for the name,
        # so on this live table every boot would queue behind any open writer, and every later
        # writer behind the boot. schema_guard._ensure_index builds only while the index is missing
        # (a lock-free pg_class read) and defers on its lock_timeout.
        from db.schema_guard import _ensure_index

        await _ensure_index(_CREATE_RAIL_INDEX)
        await _ensure_index(_CREATE_OWNER_INDEX)
    else:
        await _sqlite_widen_rail_check()
        await database.execute(_CREATE_RAIL_INDEX)
        await database.execute(_CREATE_OWNER_INDEX)


# ── writes ───────────────────────────────────────────────────────────────────────────────────


def new_purchase_id() -> str:
    return f"pp_{uuid.uuid4().hex[:24]}"


_POLICY_RE = re.compile(r"^[a-z0-9_]{1,32}$")
_MARKET_RE = re.compile(r"^[A-Z]{2}$")


def _routing_plan(
    basis: str, rail: str = "reap", dropped: Optional[Mapping[str, str]] = None, *,
    policy: Optional[str] = None, market: Optional[str] = None,
) -> str:
    """How this purchase came to be on its rail: who decided (the agent called a rail's route itself,
    the router chose, or the row predates the ledger and was backfilled) and, when the router chose,
    every rail it did not take with the named reason, the router's rule set (`policy`) and the buyer's
    market (services/payment_orchestration/router.decision_record). `policy` and `market` are written
    only when well-formed: a value that is not is left out, never stored as given and never an error
    (this runs on the best-effort parent write, after the purchase has committed)."""
    # The rail's executor, as the parent row's own column says it (services/payment_orchestration/rails.RAIL_EXECUTOR).
    plan: Dict[str, Any] = {"rail": rail, "executor": "ucp_complete" if rail == "shop_pay" else "rail_managed",
                            "basis": basis}
    if dropped:
        plan["dropped"] = {str(k): str(v) for k, v in dropped.items()}
    if isinstance(policy, str) and _POLICY_RE.fullmatch(policy):
        plan["policy"] = policy
    if isinstance(market, str) and _MARKET_RE.fullmatch(market):
        plan["market"] = market
    return json.dumps(plan, separators=(",", ":"), sort_keys=True)


#: Identity is COPIED from the committed child, never passed in: the parent cannot disagree with
#: the child about who owns the purchase or when it opened. No child row -> nothing inserted.
_INSERT_REAP_PARENT_SQL = """
    INSERT INTO agent_purchases (
        id, rail, executor, rail_purchase_id, agent_id, agent_user_ref_hash, routing_plan,
        created_at
    )
    SELECT :id, 'reap', 'rail_managed', r.id, r.agent_id, r.agent_user_ref_hash,
           CAST(:routing_plan AS JSONB), r.created_at
      FROM reap_agentic_purchases r
     WHERE r.id = :rail_purchase_id
    ON CONFLICT (rail, rail_purchase_id) DO NOTHING
"""
_INSERT_REAP_PARENT_SQL_SQLITE = _INSERT_REAP_PARENT_SQL.replace(
    "CAST(:routing_plan AS JSONB)", ":routing_plan"
)

_SELECT_PARENT_ID_SQL = """
    SELECT id FROM agent_purchases WHERE rail = :rail AND rail_purchase_id = :rail_purchase_id
"""


async def ensure_reap_parent(
    rail_purchase_id: str, *, basis: str = "agent_selected_rail", dropped: Optional[Mapping[str, str]] = None,
    policy: Optional[str] = None, market: Optional[str] = None,
) -> Optional[str]:
    """The parent id for a Reap purchase, writing it if absent. None when no such Reap row exists.

    `dropped`, `policy` and `market` are the router's decision, given only when the rail-neutral route
    chose this rail (the default is an agent that called the Reap route itself: nothing was dropped).

    Idempotent and race-safe: the INSERT is ON CONFLICT DO NOTHING on (rail, rail_purchase_id),
    and the id is read back afterwards, so a concurrent writer's row is the answer either way.
    """
    rail_purchase_id = str(rail_purchase_id or "").strip()
    if not rail_purchase_id:
        return None
    values = {
        "id": new_purchase_id(),
        "routing_plan": _routing_plan(basis, "reap", dropped, policy=policy, market=market),
        "rail_purchase_id": rail_purchase_id,
    }
    # Statement form, not an IfExp, so the PREPARE gate plans the Postgres INSERT (see the schema note).
    if IS_POSTGRES:
        await database.execute(_INSERT_REAP_PARENT_SQL, values)
    else:
        await database.execute(_INSERT_REAP_PARENT_SQL_SQLITE, values)
    row = await database.fetch_one(
        _SELECT_PARENT_ID_SQL, {"rail": "reap", "rail_purchase_id": rail_purchase_id}
    )
    return str(row["id"]) if row else None


_INSERT_A2A_PARENT_SQL = """
    INSERT INTO agent_purchases (
        id, rail, executor, rail_purchase_id, agent_id, agent_user_ref_hash, routing_plan,
        created_at
    )
    SELECT :id, 'a2a', 'rail_managed', r.id, r.agent_id, r.agent_user_ref_hash,
           CAST(:routing_plan AS JSONB), r.created_at
      FROM a2a_rail_purchases r
     WHERE r.id = :rail_purchase_id
    ON CONFLICT (rail, rail_purchase_id) DO NOTHING
"""
_INSERT_A2A_PARENT_SQL_SQLITE = _INSERT_A2A_PARENT_SQL.replace(
    "CAST(:routing_plan AS JSONB)", ":routing_plan"
)


async def ensure_a2a_parent(
    rail_purchase_id: str, *, basis: str = "orchestrator_selected_rail", dropped: Optional[Mapping[str, str]] = None,
    policy: Optional[str] = None, market: Optional[str] = None,
) -> Optional[str]:
    """The parent id for an A2A-rail purchase, writing it if absent; None when no such child row.
    Same contract as `ensure_reap_parent`: identity copied from the committed child, idempotent (an
    existing parent keeps the plan it was written with)."""
    rail_purchase_id = str(rail_purchase_id or "").strip()
    if not rail_purchase_id:
        return None
    values = {
        "id": new_purchase_id(),
        "routing_plan": _routing_plan(basis, "a2a", dropped, policy=policy, market=market),
        "rail_purchase_id": rail_purchase_id,
    }
    if IS_POSTGRES:
        await database.execute(_INSERT_A2A_PARENT_SQL, values)
    else:
        await database.execute(_INSERT_A2A_PARENT_SQL_SQLITE, values)
    row = await database.fetch_one(
        _SELECT_PARENT_ID_SQL, {"rail": "a2a", "rail_purchase_id": rail_purchase_id}
    )
    return str(row["id"]) if row else None


_INSERT_SHOP_PAY_PARENT_SQL = """
    INSERT INTO agent_purchases (
        id, rail, executor, rail_purchase_id, agent_id, agent_user_ref_hash, routing_plan,
        created_at
    )
    SELECT :id, 'shop_pay', 'ucp_complete', r.id, r.agent_id, r.agent_user_ref_hash,
           CAST(:routing_plan AS JSONB), r.created_at
      FROM shop_pay_purchases r
     WHERE r.id = :rail_purchase_id
    ON CONFLICT (rail, rail_purchase_id) DO NOTHING
"""
_INSERT_SHOP_PAY_PARENT_SQL_SQLITE = _INSERT_SHOP_PAY_PARENT_SQL.replace(
    "CAST(:routing_plan AS JSONB)", ":routing_plan"
)


async def ensure_shop_pay_parent(
    rail_purchase_id: str, *, basis: str = "orchestrator_selected_rail", dropped: Optional[Mapping[str, str]] = None,
    policy: Optional[str] = None, market: Optional[str] = None,
) -> Optional[str]:
    """The parent id for a Shop Pay purchase (ADR-036), writing it if absent; None when no such child row. Same
    contract as `ensure_a2a_parent`: identity copied from the committed child, idempotent (an existing parent keeps
    the plan it was written with). The executor is the rail's own (`ucp_complete`)."""
    rail_purchase_id = str(rail_purchase_id or "").strip()
    if not rail_purchase_id:
        return None
    values = {
        "id": new_purchase_id(),
        "routing_plan": _routing_plan(basis, "shop_pay", dropped, policy=policy, market=market),
        "rail_purchase_id": rail_purchase_id,
    }
    if IS_POSTGRES:
        await database.execute(_INSERT_SHOP_PAY_PARENT_SQL, values)
    else:
        await database.execute(_INSERT_SHOP_PAY_PARENT_SQL_SQLITE, values)
    row = await database.fetch_one(
        _SELECT_PARENT_ID_SQL, {"rail": "shop_pay", "rail_purchase_id": rail_purchase_id}
    )
    return str(row["id"]) if row else None


_SELECT_SHOP_PAY_MISSING_PARENTS_FOR_OWNER_SQL = """
    SELECT r.id
      FROM shop_pay_purchases r
     WHERE r.agent_id = :agent_id
       AND r.agent_user_ref_hash = :agent_user_ref_hash
       AND NOT EXISTS (
            SELECT 1 FROM agent_purchases p
             WHERE p.rail = 'shop_pay' AND p.rail_purchase_id = r.id
           )
     ORDER BY r.created_at DESC, r.id DESC
     LIMIT :limit
"""


_SELECT_REAP_MISSING_PARENTS_SQL = """
    SELECT r.id
      FROM reap_agentic_purchases r
     WHERE NOT EXISTS (
            SELECT 1 FROM agent_purchases p
             WHERE p.rail = 'reap' AND p.rail_purchase_id = r.id
           )
     ORDER BY r.created_at, r.id
     LIMIT :limit
"""

_COUNT_REAP_MISSING_PARENTS_SQL = """
    SELECT COUNT(*) AS missing
      FROM reap_agentic_purchases r
     WHERE NOT EXISTS (
            SELECT 1 FROM agent_purchases p
             WHERE p.rail = 'reap' AND p.rail_purchase_id = r.id
           )
"""


async def count_missing_reap_parents() -> int:
    row = await database.fetch_one(_COUNT_REAP_MISSING_PARENTS_SQL)
    return int(row["missing"]) if row else 0


_SELECT_REAP_MISSING_PARENTS_FOR_OWNER_SQL = """
    SELECT r.id
      FROM reap_agentic_purchases r
     WHERE r.agent_id = :agent_id
       AND r.agent_user_ref_hash = :agent_user_ref_hash
       AND NOT EXISTS (
            SELECT 1 FROM agent_purchases p
             WHERE p.rail = 'reap' AND p.rail_purchase_id = r.id
           )
     ORDER BY r.created_at DESC, r.id DESC
     LIMIT :limit
"""


def _clamp(limit: Any, *, maximum: int) -> int:
    return max(1, min(maximum, int(limit)))


# ── HEALING, ONE ROW AT A TIME ───────────────────────────────────────────────────────────────
#
# Every healer below (the two backfills and the two owner heals) gives each row its own attempt:
#   * A row whose parent cannot be written is logged and skipped; the rows after it are still healed.
#   * It is then left alone by that kind of heal (in this process): the backfills for
#     `HEAL_RETRY_AFTER_SECONDS`, so a row that fails every time neither logs on every detector tick nor
#     holds its oldest-first place in the per-run budget (the read fetches that many more rows, and the
#     skipped ones do not count against `limit`); the owner heals, which run on a list read, for only
#     `HEAL_OWNER_RETRY_AFTER_SECONDS`, so a one-off error does not keep a row off the owner's history
#     for long. The two kinds keep separate memories.
#   * `HEAL_STOP_AFTER_FAILURES_IN_A_ROW` failures in a row end the run (database trouble, or a CHECK
#     the parent cannot meet): a few lines per run instead of one per row. The rows tried are deferred,
#     so the next run starts after them.
#   * Inside a caller's transaction each row gets a SAVEPOINT, so on Postgres a row's failed statement
#     rolls back only that row instead of aborting the transaction -- which would fail every later row
#     and make the caller's COMMIT a silent rollback. Outside one (the detector, the routes, the
#     script: the normal case) nothing is opened: this module opens no transaction of its own.
#     NEVER call a healer from a task that shares its connection with a sibling's transaction (a
#     `gather` under one request): the SAVEPOINT would sit above the sibling's transaction, and the
#     sibling's COMMIT would then end out of order and be turned into a ROLLBACK (db/database.py `_end`).

#: Seconds a row whose parent could not be written is skipped by the backfills in this process.
HEAL_RETRY_AFTER_SECONDS = 600.0
#: The same for the owner heals (a list read): short, so a one-off error is retried on the next reads.
HEAL_OWNER_RETRY_AFTER_SECONDS = 30.0
#: Failures in a row that end a heal run.
HEAL_STOP_AFTER_FAILURES_IN_A_ROW = 5
#: Deferred rows remembered at most; past it the oldest entry is forgotten (that row is just retried).
_HEAL_DEFERRED_MAX = 1000
_heal_deferred_until: Dict[Tuple[str, str, str], float] = {}  # (scope, rail, rail_purchase_id)
_clock: Callable[[], float] = time.monotonic


def _deferred_ids(scope: str, rail: str) -> frozenset:
    """The rows this kind of heal (`backfill` or `owner`) skips now on this rail; expired entries are
    dropped on the way."""
    now = _clock()
    for key in [key for key, until in _heal_deferred_until.items() if until <= now]:
        del _heal_deferred_until[key]
    return frozenset(rid for (s, r, rid) in _heal_deferred_until if s == scope and r == rail)


def _defer(scope: str, rail: str, rail_purchase_id: str) -> None:
    wait = HEAL_RETRY_AFTER_SECONDS if scope == "backfill" else HEAL_OWNER_RETRY_AFTER_SECONDS
    _heal_deferred_until.pop((scope, rail, rail_purchase_id), None)
    while len(_heal_deferred_until) >= _HEAL_DEFERRED_MAX:
        del _heal_deferred_until[next(iter(_heal_deferred_until))]
    _heal_deferred_until[(scope, rail, rail_purchase_id)] = _clock() + wait


def _in_transaction() -> bool:
    """Whether this task's connection holds an open `databases` transaction (0.7.0 keeps them on the
    connection's stack; tests/test_agent_purchase_ledger.py pins that this still reads it)."""
    return bool(database.connection()._transaction_stack)


async def _heal_rows(
    scope: str,
    rail: str,
    rows: Sequence[Mapping[str, Any]],
    ensure: Callable[..., Awaitable[Optional[str]]],
    *,
    deferred: frozenset,
    limit: int,
    tally: Counter,
) -> int:
    """Give each row a parent with `ensure`, one at a time (the rules above). Returns how many rows now
    have one. `tally` gains `failed`, `deferred` (rows read this run that were skipped because they are
    still within their retry wait) and `stopped`."""
    savepoint = _in_transaction()
    skipped = sum(1 for row in rows if str(row["id"]) in deferred)
    if skipped:
        tally["deferred"] += skipped
    healed = attempted = failures_in_a_row = 0
    for row in rows:
        rail_purchase_id = str(row["id"])
        if rail_purchase_id in deferred:
            continue
        if attempted >= limit:
            break
        attempted += 1
        try:
            if savepoint:
                async with database.transaction():  # nested, so a SAVEPOINT
                    parent = await ensure(rail_purchase_id, basis="backfill")
            else:
                parent = await ensure(rail_purchase_id, basis="backfill")
        except Exception as exc:  # noqa: BLE001 - one bad row must not stop the heal of the rest
            failures_in_a_row += 1
            tally["failed"] += 1
            _defer(scope, rail, rail_purchase_id)
            logger.warning("agent_purchase_ledger: %s parent heal failed purchase=%s error_type=%s",
                           rail, rail_purchase_id, type(exc).__name__)
            if failures_in_a_row >= HEAL_STOP_AFTER_FAILURES_IN_A_ROW:
                tally["stopped"] += 1
                logger.warning("agent_purchase_ledger: %s parent heal stopped after %d failures in a row",
                               rail, failures_in_a_row)
                break
            continue
        failures_in_a_row = 0
        if parent is not None:
            healed += 1
    return healed



async def backfill_reap_parents(*, limit: int = 500, tally: Optional[Counter] = None) -> int:
    """Give up to `limit` parentless Reap purchases a parent, oldest first, row by row (see HEALING,
    ONE ROW AT A TIME). Returns how many now have one (this call's, or a concurrent healer's). Run
    until it returns 0; a row that fails is in `tally["failed"]` and is not retried for a while."""
    deferred = _deferred_ids("backfill", "reap")
    rows = await database.fetch_all(
        _SELECT_REAP_MISSING_PARENTS_SQL, {"limit": _clamp(limit + len(deferred), maximum=5000)}
    )
    return await _heal_rows("backfill", "reap", rows, ensure_reap_parent, deferred=deferred,
                            limit=_clamp(limit, maximum=5000), tally=tally if tally is not None else Counter())


_SELECT_A2A_MISSING_PARENTS_FOR_OWNER_SQL = """
    SELECT r.id
      FROM a2a_rail_purchases r
     WHERE r.agent_id = :agent_id
       AND r.agent_user_ref_hash = :agent_user_ref_hash
       AND NOT EXISTS (
            SELECT 1 FROM agent_purchases p
             WHERE p.rail = 'a2a' AND p.rail_purchase_id = r.id
           )
     ORDER BY r.created_at DESC, r.id DESC
     LIMIT :limit
"""


#: A2A purchases with no parent that ENTERED THEIR STATE within the lookback, oldest first. The create
#: route writes the parent after the child commits, best effort; a parent that was not written leaves
#: the purchase invisible to the event detector (it reads parents), so the detector heals these before
#: it reads. The bound is the detector's own (`state_entered_at`, db/agent_purchase_events
#: `_A2A_CANDIDATES_SQL`), so every row the detector could announce is one this can heal, whenever it
#: was created; a row that has sat in one state past the lookback is one the detector would not read
#: either (the owner read still heals it). The bound limits what this RETURNS, not what it reads: no
#: index leads on `state_entered_at`, so it scans `a2a_rail_purchases`, as the candidate read does.
_SELECT_A2A_MISSING_PARENTS_SQL = """
    SELECT r.id
      FROM a2a_rail_purchases r
     WHERE r.state_entered_at > clock_timestamp() - (:lookback_hours * INTERVAL '1 hour')
       AND NOT EXISTS (
            SELECT 1 FROM agent_purchases p
             WHERE p.rail = 'a2a' AND p.rail_purchase_id = r.id
           )
     ORDER BY r.state_entered_at, r.id
     LIMIT :limit
"""
_SELECT_A2A_MISSING_PARENTS_SQL_SQLITE = """
    SELECT r.id
      FROM a2a_rail_purchases r
     WHERE r.state_entered_at > datetime('now', '-' || :lookback_hours || ' hours')
       AND NOT EXISTS (
            SELECT 1 FROM agent_purchases p
             WHERE p.rail = 'a2a' AND p.rail_purchase_id = r.id
           )
     ORDER BY r.state_entered_at, r.id
     LIMIT :limit
"""


async def backfill_a2a_parents(
    *, limit: int = 50, lookback_hours: int = 72, tally: Optional[Counter] = None
) -> int:
    """Give up to `limit` parentless A2A purchases that entered their state within `lookback_hours` a
    parent, oldest first, row by row (see HEALING, ONE ROW AT A TIME). Returns how many it gave a
    parent. A row that fails is counted in `tally["failed"]`, skipped by the next runs for
    `HEAL_RETRY_AFTER_SECONDS` without using up `limit`, then tried again in its place."""
    deferred = _deferred_ids("backfill", "a2a")
    values = {"limit": _clamp(limit + len(deferred), maximum=5000),
              "lookback_hours": max(1, min(24 * 30, int(lookback_hours)))}
    if IS_POSTGRES:
        rows = await database.fetch_all(_SELECT_A2A_MISSING_PARENTS_SQL, values)
    else:
        rows = await database.fetch_all(_SELECT_A2A_MISSING_PARENTS_SQL_SQLITE, values)
    return await _heal_rows("backfill", "a2a", rows, ensure_a2a_parent, deferred=deferred,
                            limit=_clamp(limit, maximum=5000), tally=tally if tally is not None else Counter())


async def heal_a2a_parents_for_owner(
    agent_id: str, agent_user_ref_hash: str, *, limit: int = 100
) -> int:
    """The owner-scoped heal for the A2A token rail, newest first (see `heal_reap_parents_for_owner`)."""
    deferred = _deferred_ids("owner", "a2a")
    rows = await database.fetch_all(
        _SELECT_A2A_MISSING_PARENTS_FOR_OWNER_SQL,
        {
            "agent_id": agent_id,
            "agent_user_ref_hash": agent_user_ref_hash,
            "limit": _clamp(limit + len(deferred), maximum=500),
        },
    )
    return await _heal_rows("owner", "a2a", rows, ensure_a2a_parent, deferred=deferred,
                            limit=_clamp(limit, maximum=500), tally=Counter())


async def heal_shop_pay_parents_for_owner(
    agent_id: str, agent_user_ref_hash: str, *, limit: int = 100
) -> int:
    """The owner-scoped heal for the Shop Pay rail, newest first (see `heal_reap_parents_for_owner`). Reads nothing
    while the rail's table is not built (SHOP_PAY_RAIL_SCHEMA off): 0, as with no rows."""
    from db.shop_pay_rail_ledger import shop_pay_rail_schema_enabled

    if not shop_pay_rail_schema_enabled():
        return 0
    deferred = _deferred_ids("owner", "shop_pay")
    rows = await database.fetch_all(
        _SELECT_SHOP_PAY_MISSING_PARENTS_FOR_OWNER_SQL,
        {
            "agent_id": agent_id,
            "agent_user_ref_hash": agent_user_ref_hash,
            "limit": _clamp(limit + len(deferred), maximum=500),
        },
    )
    return await _heal_rows("owner", "shop_pay", rows, ensure_shop_pay_parent, deferred=deferred,
                            limit=_clamp(limit, maximum=500), tally=Counter())


async def heal_reap_parents_for_owner(
    agent_id: str, agent_user_ref_hash: str, *, limit: int = 100
) -> int:
    """The same backfill, scoped to one owner and NEWEST first (the order the list pages in), so the
    first page is complete the first time it is read rather than after the next backfill run. Row by
    row (see HEALING, ONE ROW AT A TIME); returns how many now have a parent."""
    deferred = _deferred_ids("owner", "reap")
    rows = await database.fetch_all(
        _SELECT_REAP_MISSING_PARENTS_FOR_OWNER_SQL,
        {
            "agent_id": agent_id,
            "agent_user_ref_hash": agent_user_ref_hash,
            "limit": _clamp(limit + len(deferred), maximum=500),
        },
    )
    return await _heal_rows("owner", "reap", rows, ensure_reap_parent, deferred=deferred,
                            limit=_clamp(limit, maximum=500), tally=Counter())


# ── owner-scoped reads ───────────────────────────────────────────────────────────────────────
#
# BOTH OWNER CONJUNCTS IN THE SQL, as on the Reap ledger: "not yours" and "does not exist" are
# the same None from the same statement, so these reads cannot be used to probe for ids.

# Plain literals, not f-strings: the PREPARE gate (tests/test_repo_sql_prepare_postgres.py) only
# resolves a statement bound to a string LITERAL, so a composed one would ship unplanned.
_SELECT_FOR_OWNER_SQL = """
    SELECT id, rail, executor, rail_purchase_id, routing_plan, created_at
      FROM agent_purchases
     WHERE id = :id
       AND agent_id = :agent_id
       AND agent_user_ref_hash = :agent_user_ref_hash
"""

_SELECT_BY_RAIL_ID_FOR_OWNER_SQL = """
    SELECT id, rail, executor, rail_purchase_id, routing_plan, created_at
      FROM agent_purchases
     WHERE rail = :rail
       AND rail_purchase_id = :rail_purchase_id
       AND agent_id = :agent_id
       AND agent_user_ref_hash = :agent_user_ref_hash
"""

# The server-to-server read (routes/agent_internal_commerce_purchases.py): scoped by the AGENT only, for
# a caller that holds the internal key and the agent id a signed link carries, but no end-user identity.
# Both conjuncts in the SQL, as above: another agent's purchase and no purchase are the same None. It also
# returns the parent's owner hash, which that route passes to the rail's owner-scoped view (the view
# builders take it) and never returns.
_SELECT_FOR_AGENT_SQL = """
    SELECT id, rail, executor, rail_purchase_id, routing_plan, created_at, agent_user_ref_hash
      FROM agent_purchases
     WHERE id = :id
       AND agent_id = :agent_id
"""

_SELECT_BY_RAIL_ID_FOR_AGENT_SQL = """
    SELECT id, rail, executor, rail_purchase_id, routing_plan, created_at, agent_user_ref_hash
      FROM agent_purchases
     WHERE rail = :rail
       AND rail_purchase_id = :rail_purchase_id
       AND agent_id = :agent_id
"""

_LIST_FOR_OWNER_SQL = """
    SELECT id, rail, executor, rail_purchase_id, routing_plan, created_at
      FROM agent_purchases
     WHERE agent_id = :agent_id
       AND agent_user_ref_hash = :agent_user_ref_hash
     ORDER BY created_at DESC, id DESC
     LIMIT :limit OFFSET :offset
"""


def _parent(row: Any) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    out = dict(row)
    out["routing_plan"] = _decode_json(out.get("routing_plan"))
    out["created_at"] = _decode_dt(out.get("created_at"))
    return out


async def get_for_owner(
    purchase_id: str, agent_id: str, agent_user_ref_hash: str
) -> Optional[Dict[str, Any]]:
    return _parent(
        await database.fetch_one(
            _SELECT_FOR_OWNER_SQL,
            {"id": purchase_id, "agent_id": agent_id, "agent_user_ref_hash": agent_user_ref_hash},
        )
    )


async def get_by_rail_id_for_owner(
    rail: str, rail_purchase_id: str, agent_id: str, agent_user_ref_hash: str
) -> Optional[Dict[str, Any]]:
    return _parent(
        await database.fetch_one(
            _SELECT_BY_RAIL_ID_FOR_OWNER_SQL,
            {
                "rail": rail,
                "rail_purchase_id": rail_purchase_id,
                "agent_id": agent_id,
                "agent_user_ref_hash": agent_user_ref_hash,
            },
        )
    )


async def get_for_agent(purchase_id: str, agent_id: str) -> Optional[Dict[str, Any]]:
    """The parent of `purchase_id` if it is `agent_id`'s, with its `agent_user_ref_hash`. Internal reads
    only: the hash must never reach a response."""
    return _parent(await database.fetch_one(_SELECT_FOR_AGENT_SQL, {"id": purchase_id, "agent_id": agent_id}))


async def get_by_rail_id_for_agent(rail: str, rail_purchase_id: str, agent_id: str) -> Optional[Dict[str, Any]]:
    """`get_for_agent` by a rail's own id (`rp_`, `ap_`)."""
    return _parent(
        await database.fetch_one(
            _SELECT_BY_RAIL_ID_FOR_AGENT_SQL,
            {"rail": rail, "rail_purchase_id": rail_purchase_id, "agent_id": agent_id},
        )
    )


async def list_for_owner(
    agent_id: str, agent_user_ref_hash: str, *, limit: int = 20, offset: int = 0
) -> List[Dict[str, Any]]:
    rows = await database.fetch_all(
        _LIST_FOR_OWNER_SQL,
        {
            "agent_id": agent_id,
            "agent_user_ref_hash": agent_user_ref_hash,
            "limit": _clamp(limit, maximum=500),
            "offset": max(0, int(offset)),
        },
    )
    return [p for p in (_parent(r) for r in rows) if p is not None]

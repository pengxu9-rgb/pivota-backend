"""Where each partner agent stands on purchase access (migration 333): the table's only writer and reader.

Design: reports/agent_self_service_go_live_design_2026_12_17.md.

agent_purchase_access   one row per (agent_id, environment): status, checked_at, approved_by/at, suspended_by/at
agent_purchase_access_checks   one row per check: passed, a reason CODE, checked_at

Who writes what:
* The job (jobs/agent_purchase_access_check.py) writes checks through ``record_checks``. In production it moves a row
  only between ``not_ready`` and ``ready_for_review``; it never writes ``approved`` there (the owner's rule: the
  approved-purchasing-agent gate stays human), and a CHECK in 333 refuses an ``auto:`` approver outside the sandbox.
  In the sandbox, where nothing is charged, a ready row is approved by ``auto:sandbox`` and an auto-approved row
  that stops passing goes back to ``not_ready``. A ``suspended`` row, and a staff-approved row, keep their status in
  both environments: the job refreshes their checks only.
* Staff write ``approve`` / ``suspend`` (routes/agent_go_live.py), production only.

Every status move is ONE conditional UPDATE (its WHERE names the statuses it may move from), so a job run and a
staff action that race cannot overwrite each other.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence

from db.database import IS_POSTGRES, database

TABLE = "agent_purchase_access"
CHECKS_TABLE = "agent_purchase_access_checks"

PRODUCTION = "production"
SANDBOX = "sandbox"
ENVIRONMENTS = (PRODUCTION, SANDBOX)

NOT_READY = "not_ready"
READY_FOR_REVIEW = "ready_for_review"
APPROVED = "approved"
SUSPENDED = "suspended"
STATUSES = (NOT_READY, READY_FOR_REVIEW, APPROVED, SUSPENDED)

AUTO_SANDBOX = "auto:sandbox"

AGENT_ACTIVE_KEY = "agent_active_key"
ISSUER_REGISTERED = "issuer_registered"
SANDBOX_ISSUER = "sandbox_issuer"
SANDBOX_PURCHASE_COMPLETED = "sandbox_purchase_completed"
#: The checks each environment's job runs, in the order the portal shows them. Approval needs every one passing.
CHECKS: Mapping[str, tuple] = {
    PRODUCTION: (AGENT_ACTIVE_KEY, ISSUER_REGISTERED, SANDBOX_ISSUER, SANDBOX_PURCHASE_COMPLETED),
    SANDBOX: (AGENT_ACTIVE_KEY, ISSUER_REGISTERED),
}
#: Migration 333's reason CHECK, the same list.
REASONS = frozenset({
    "ok", "agent_missing", "agent_inactive", "no_live_key", "no_issuer", "jwks_unreachable", "sandbox_not_set_up",
    "no_sandbox_issuer", "no_completed_purchase", "sandbox_unavailable", "check_failed",
})
#: Staff may approve only on checks at most this old.
APPROVE_MAX_CHECK_AGE = timedelta(hours=24)


@dataclass(frozen=True)
class CheckResult:
    name: str
    reason: str

    @property
    def passed(self) -> bool:
        return self.reason == "ok"

    def __post_init__(self) -> None:
        if self.reason not in REASONS:
            raise ValueError("unknown check reason")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def as_datetime(value: Any) -> Optional[datetime]:
    """A timestamp as an aware UTC datetime: Postgres gives one, SQLite gives the ISO text it stored."""
    if value is None or isinstance(value, datetime):
        return value if value is None or value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _check_environment(environment: str) -> None:
    if environment not in ENVIRONMENTS:
        raise ValueError("environment must be production or sandbox")


async def table_present(db: Any = None) -> bool:
    db = database if db is None else db
    if IS_POSTGRES:
        found = await db.fetch_one(
            "SELECT to_regclass('public.agent_purchase_access') IS NOT NULL "
            "AND to_regclass('public.agent_purchase_access_checks') IS NOT NULL AS present")
        return bool(found and dict(found)["present"])
    found = await db.fetch_val(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' "
        "AND name IN ('agent_purchase_access', 'agent_purchase_access_checks')")
    return int(found or 0) == 2


# --- reads ------------------------------------------------------------------------------------------------------


async def approved_agent_ids(environment: str, *, db: Any = None) -> List[str]:
    """Every agent whose row in ``environment`` is approved: what the purchase readers' snapshot holds."""
    _check_environment(environment)
    db = database if db is None else db
    rows = await db.fetch_all(
        "SELECT agent_id FROM agent_purchase_access WHERE environment = :env AND status = 'approved'",
        {"env": environment})
    return [str(dict(r)["agent_id"]) for r in rows]


def _row(row: Any) -> Dict[str, Any]:
    d = dict(row)
    for key in ("checked_at", "approved_at", "suspended_at", "created_at", "updated_at"):
        if key in d:
            d[key] = as_datetime(d[key])
    return d


async def _checks_for(agent_ids: Sequence[str], environment: str, db: Any) -> Dict[str, List[Dict[str, Any]]]:
    out: Dict[str, List[Dict[str, Any]]] = {a: [] for a in agent_ids}
    if not agent_ids:
        return out
    names = {f"a{i}": a for i, a in enumerate(agent_ids)}
    rows = await db.fetch_all(
        f"SELECT agent_id, check_name, passed, reason, checked_at FROM agent_purchase_access_checks "
        f"WHERE environment = :env AND agent_id IN ({', '.join(':' + k for k in names)})",
        {"env": environment, **names})
    order = {name: i for i, name in enumerate(CHECKS[environment])}
    for r in rows:
        d = dict(r)
        out.setdefault(str(d["agent_id"]), []).append({
            "name": d["check_name"], "passed": bool(d["passed"]), "reason": d["reason"],
            "checked_at": as_datetime(d["checked_at"])})
    for checks in out.values():
        checks.sort(key=lambda c: order.get(c["name"], len(order)))
    return out


async def get(agent_id: str, environment: str, *, db: Any = None) -> Optional[Dict[str, Any]]:
    """The agent's row with its checks (``checks``: a list in the portal's order), or None."""
    _check_environment(environment)
    db = database if db is None else db
    row = await db.fetch_one(
        "SELECT * FROM agent_purchase_access WHERE agent_id = :agent_id AND environment = :env",
        {"agent_id": agent_id, "env": environment})
    if row is None:
        return None
    out = _row(row)
    out["checks"] = (await _checks_for([agent_id], environment, db))[agent_id]
    return out


async def list_rows(environment: str, *, status: Optional[str] = None, limit: int = 200,
                    db: Any = None) -> List[Dict[str, Any]]:
    """Rows of ``environment`` (optionally one status), with checks and the agent's name, most recently changed first."""
    _check_environment(environment)
    if status is not None and status not in STATUSES:
        raise ValueError("unknown status")
    db = database if db is None else db
    rows = await db.fetch_all(
        "SELECT p.*, a.agent_name AS agent_name FROM agent_purchase_access p "
        "LEFT JOIN agents a ON a.agent_id = p.agent_id "
        "WHERE p.environment = :env" + (" AND p.status = :status" if status else "")
        + " ORDER BY p.updated_at DESC, p.agent_id LIMIT :limit",
        {"env": environment, "limit": int(limit), **({"status": status} if status else {})})
    out = [_row(r) for r in rows]
    checks = await _checks_for([r["agent_id"] for r in out], environment, db)
    for r in out:
        r["checks"] = checks.get(r["agent_id"], [])
    return out


# --- the job's write ---------------------------------------------------------------------------------------------


_UPSERT_CHECK = (
    "INSERT INTO agent_purchase_access_checks (agent_id, environment, check_name, passed, reason, checked_at) "
    "VALUES (:agent_id, :env, :name, :passed, :reason, :now) "
    "ON CONFLICT (agent_id, environment, check_name) DO UPDATE SET "
    "passed = excluded.passed, reason = excluded.reason, checked_at = excluded.checked_at")


async def record_checks(agent_id: str, environment: str, results: Sequence[CheckResult], *,
                        now: Optional[datetime] = None, db: Any = None) -> str:
    """Write one run's checks for one agent and move its status as the module docstring says. Returns the status
    the row has afterwards. Every check of the environment must be present, once."""
    _check_environment(environment)
    names = [r.name for r in results]
    if sorted(names) != sorted(CHECKS[environment]):
        raise ValueError("a run records every check of its environment, once")
    db = database if db is None else db
    now = now or _now()
    ready = all(r.passed for r in results)
    key = {"agent_id": agent_id, "env": environment}
    async with db.transaction():
        await db.execute(
            "INSERT INTO agent_purchase_access (agent_id, environment, status, created_at, updated_at) "
            "VALUES (:agent_id, :env, 'not_ready', :now, :now) ON CONFLICT (agent_id, environment) DO NOTHING",
            {**key, "now": now})
        for r in results:
            await db.execute(_UPSERT_CHECK, {**key, "name": r.name, "passed": r.passed, "reason": r.reason,
                                             "now": now})
        await db.execute(
            "UPDATE agent_purchase_access SET checked_at = :now WHERE agent_id = :agent_id AND environment = :env",
            {**key, "now": now})
        if environment == PRODUCTION:
            # not_ready <-> ready_for_review only. approved and suspended are staff decisions: never moved here.
            await db.execute(
                "UPDATE agent_purchase_access SET status = :status, updated_at = :now "
                "WHERE agent_id = :agent_id AND environment = :env "
                "AND status IN ('not_ready', 'ready_for_review') AND status <> :status",
                {**key, "now": now, "status": READY_FOR_REVIEW if ready else NOT_READY})
        elif ready:
            await db.execute(
                "UPDATE agent_purchase_access SET status = 'approved', approved_by = :auto, approved_at = :now, "
                "updated_at = :now WHERE agent_id = :agent_id AND environment = :env "
                "AND status IN ('not_ready', 'ready_for_review')",
                {**key, "now": now, "auto": AUTO_SANDBOX})
        else:
            # Only an approval the job itself made is taken back; a staff approval or suspension stays.
            await db.execute(
                "UPDATE agent_purchase_access SET status = 'not_ready', approved_by = NULL, approved_at = NULL, "
                "updated_at = :now WHERE agent_id = :agent_id AND environment = :env "
                "AND ((status = 'approved' AND approved_by = :auto) OR status = 'ready_for_review')",
                {**key, "now": now, "auto": AUTO_SANDBOX})
        status = await db.fetch_val(
            "SELECT status FROM agent_purchase_access WHERE agent_id = :agent_id AND environment = :env", key)
    return str(status)


# --- staff decisions (production) ------------------------------------------------------------------------------


class NotFound(Exception):
    pass


class NotReady(Exception):
    """Approve refused: not every check passed at a run inside APPROVE_MAX_CHECK_AGE."""


def _staff(by: str) -> str:
    text = " ".join(str(by or "").split()).lower()[:254]
    if not text or text.startswith("auto:"):
        raise ValueError("a staff decision names the staff login")
    return text


def all_checks_passed(row: Mapping[str, Any], *, now: Optional[datetime] = None) -> bool:
    """Every production check present and passing, at a run inside APPROVE_MAX_CHECK_AGE."""
    now = now or _now()
    checked_at = as_datetime(row.get("checked_at"))
    if checked_at is None or now - checked_at > APPROVE_MAX_CHECK_AGE:
        return False
    passing = {c["name"] for c in row.get("checks") or () if c.get("passed")}
    return passing >= set(CHECKS[PRODUCTION])


async def approve(agent_id: str, *, by: str, now: Optional[datetime] = None, db: Any = None) -> Dict[str, Any]:
    """Staff approval of production purchases. Idempotent on an approved row (the first approver is kept).
    NotFound when the job never checked the agent; NotReady unless every check passes on a fresh run."""
    staff = _staff(by)
    db = database if db is None else db
    now = now or _now()
    row = await get(agent_id, PRODUCTION, db=db)
    if row is None:
        raise NotFound(agent_id)
    if row["status"] == APPROVED:
        return row
    if not all_checks_passed(row, now=now):
        raise NotReady(agent_id)
    n = len(CHECKS[PRODUCTION])
    # The WHERE re-proves the checks inside the UPDATE: a job run between the read and here that failed a check has
    # already written it, and the count no longer matches.
    updated = await db.fetch_one(
        "UPDATE agent_purchase_access SET status = 'approved', approved_by = :by, approved_at = :now, "
        "updated_at = :now WHERE agent_id = :agent_id AND environment = 'production' "
        "AND status IN ('ready_for_review', 'suspended') "
        "AND (SELECT COUNT(*) FROM agent_purchase_access_checks c WHERE c.agent_id = :agent_id "
        "AND c.environment = 'production' AND c.reason = 'ok') = :n RETURNING agent_id",
        {"agent_id": agent_id, "by": staff, "now": now, "n": n})
    if updated is None:
        current = await get(agent_id, PRODUCTION, db=db)
        if current is not None and current["status"] == APPROVED:
            return current
        raise NotReady(agent_id)
    return await get(agent_id, PRODUCTION, db=db)


async def suspend(agent_id: str, *, by: str, now: Optional[datetime] = None, db: Any = None) -> Dict[str, Any]:
    """Staff suspension of production purchases, from any status. NotFound when there is no row."""
    staff = _staff(by)
    db = database if db is None else db
    now = now or _now()
    updated = await db.fetch_one(
        "UPDATE agent_purchase_access SET status = 'suspended', suspended_by = :by, suspended_at = :now, "
        "updated_at = :now WHERE agent_id = :agent_id AND environment = 'production' RETURNING agent_id",
        {"agent_id": agent_id, "by": staff, "now": now})
    if updated is None:
        raise NotFound(agent_id)
    return await get(agent_id, PRODUCTION, db=db)

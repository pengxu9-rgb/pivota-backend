"""Where each partner agent stands on purchase access (migration 333): the tables' only writer and reader.

Design: reports/agent_self_service_go_live_design_2026_12_17.md (rev 2: Peng 12-17, no hand approval).

agent_purchase_access          one row per (agent_id, environment): status, checked_at, the automatic approval,
                               a suspension (by, at, reason code), caps_lifted_at, notified_event_id
agent_purchase_access_checks   one row per check: passed, a reason CODE, checked_at
agent_purchase_access_events   APPEND-ONLY history: every status change and caps lift, written in the same
                               transaction as the change (a trigger refuses UPDATE, DELETE and TRUNCATE); a signal
                               suspension carries its counts in ``detail``
agent_terms_acceptances        APPEND-ONLY partner-terms acceptances: agent, accepting portal identity, version, the
                               SHA-256 of the text shown, when (services/agent_partner_terms.py)

Who writes what:
* The job (jobs/agent_purchase_access_check.py) writes checks through ``record_checks``. A ``not_ready`` row whose
  required checks all pass is APPROVED by the job (``auto:checks`` in production, ``auto:sandbox`` in the sandbox): approval
  is automatic only, and a CHECK in 333 allows no other approver. In production an approved row keeps its status when
  a check later fails (a JWKS outage must not take a live agent down; the purchase-time verifier already refuses a
  token it cannot verify); in the sandbox it goes back to ``not_ready``. ONE EXCEPTION in production: a failing
  partner-terms check (a new terms version, or none accepted) takes an approved agent back to ``not_ready`` (an
  ``unapproved`` / ``terms_changed`` event); its caps lift is kept. A ``suspended`` row keeps its status: the job
  refreshes its checks only.
* The job also suspends on signals (``suspend(by=AUTO_SIGNALS, reason=...)``) and lifts starter caps
  (``lift_caps``) after clean orders.
* Staff suspend (any staff role) and lift a suspension (admins), routes/agent_go_live.py. Lifting returns the row to
  ``not_ready``; the job's next run approves it again only if every required check passes. Staff never approve.

Every status move is ONE conditional UPDATE (its WHERE names the statuses it may move from, RETURNING proves it
happened) followed by its event row, in one transaction, so a job run and a staff action that race cannot overwrite
each other and no change goes unrecorded.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence

from config.platform import raw_environment_label
from db.database import IS_POSTGRES, database

TABLE = "agent_purchase_access"
CHECKS_TABLE = "agent_purchase_access_checks"
EVENTS_TABLE = "agent_purchase_access_events"
ACCEPTANCES_TABLE = "agent_terms_acceptances"

PRODUCTION = "production"
SANDBOX = "sandbox"
ENVIRONMENTS = (PRODUCTION, SANDBOX)

NOT_READY = "not_ready"
APPROVED = "approved"
SUSPENDED = "suspended"
STATUSES = (NOT_READY, APPROVED, SUSPENDED)

#: The only approvers 333 allows, one per environment.
AUTO_APPROVER = {PRODUCTION: "auto:checks", SANDBOX: "auto:sandbox"}
AUTO_SANDBOX = AUTO_APPROVER[SANDBOX]
#: The job's suspensions on signals.
AUTO_SIGNALS = "auto:signals"

AGENT_ACTIVE_KEY = "agent_active_key"
ISSUER_REGISTERED = "issuer_registered"
SANDBOX_ISSUER = "sandbox_issuer"
SANDBOX_PURCHASE_COMPLETED = "sandbox_purchase_completed"
OWNER_TERMS_ACCEPTED = "owner_terms_accepted"
#: Full set in portal order. required_checks determines which checks the job runs.
CHECKS: Mapping[str, tuple] = {
    PRODUCTION: (AGENT_ACTIVE_KEY, ISSUER_REGISTERED, SANDBOX_ISSUER, SANDBOX_PURCHASE_COMPLETED, OWNER_TERMS_ACCEPTED),
    SANDBOX: (AGENT_ACTIVE_KEY, ISSUER_REGISTERED),
}
#: Migration 333's reason CHECK, the same list.
REASONS = frozenset({
    "ok", "agent_missing", "agent_inactive", "no_live_key", "no_issuer", "jwks_unreachable", "sandbox_not_set_up",
    "no_sandbox_issuer", "no_completed_purchase", "sandbox_unavailable", "terms_placeholder", "terms_not_accepted",
    "no_owner", "check_failed",
})
#: The terms check's failures that take an approved production agent back to not_ready (no_owner: the agent has no
#: current portal owner, so nobody accountable has accepted the terms).
TERMS_FAILURES = frozenset({"terms_placeholder", "terms_not_accepted", "no_owner"})
#: Migration 333's suspend_reason CHECK: who or what suspended the agent, as a code.
SUSPEND_REASONS = frozenset({"staff", "refusal_spike", "outcome_unknown_spike", "excluded_seller_attempts", "dispute"})
#: Migration 333's events CHECKs.
EVENTS = frozenset({"approved", "unapproved", "suspended", "suspension_lifted", "caps_lifted"})
EVENT_REASONS = frozenset({"checks_passed", "check_failing", "terms_changed", "owner_left", "clean_orders"}) | SUSPEND_REASONS
_DETAIL_RE = re.compile(r"^[a-z_]{1,20}=[0-9]{1,9}( [a-z_]{1,20}=[0-9]{1,9}){0,7}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class CheckResult:
    name: str
    reason: str
    #: Terms check only, with terms_not_accepted: the terms in force WERE accepted, but only by people who are no longer
    #: the agent's owners (the owner who accepted left; another owner remains and has not accepted). Not stored: it only
    #: names an un-approval `owner_left` rather than `terms_changed`; the check's stored reason stays terms_not_accepted.
    accepter_left: bool = False

    @property
    def passed(self) -> bool:
        return self.reason == "ok"

    def __post_init__(self) -> None:
        if self.reason not in REASONS:
            raise ValueError("unknown check reason")
        if self.accepter_left and (self.name != OWNER_TERMS_ACCEPTED or self.reason != "terms_not_accepted"):
            raise ValueError("accepter_left belongs only to a terms check that found no current owner's acceptance")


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


# Chance AI's production registration only. Never match on a display name or a caller-supplied flag.
# Require an explicit production label. The platform default for an unknown managed host is also
# production, which must never opt it into a waiver. Future checks apply by default.
_CHANCE_AGENT_ID = "agent_e20b4b3d56563d4f"


def required_checks(agent_id: str, environment: str) -> tuple[str, ...]:
    names = CHECKS[environment]
    if environment == PRODUCTION and agent_id == _CHANCE_AGENT_ID and raw_environment_label() == PRODUCTION:
        return tuple(name for name in names if name not in (SANDBOX_ISSUER, SANDBOX_PURCHASE_COMPLETED))
    return names


def _check_environment(environment: str) -> None:
    if environment not in ENVIRONMENTS:
        raise ValueError("environment must be production or sandbox")


async def table_present(db: Any = None) -> bool:
    db = database if db is None else db
    if IS_POSTGRES:
        found = await db.fetch_one(
            "SELECT to_regclass('public.agent_purchase_access') IS NOT NULL "
            "AND to_regclass('public.agent_purchase_access_checks') IS NOT NULL "
            "AND to_regclass('public.agent_purchase_access_events') IS NOT NULL "
            "AND to_regclass('public.agent_terms_acceptances') IS NOT NULL AS present")
        return bool(found and dict(found)["present"])
    found = await db.fetch_val(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name IN ('agent_purchase_access', "
        "'agent_purchase_access_checks', 'agent_purchase_access_events', 'agent_terms_acceptances')")
    return int(found or 0) == 4


# --- reads ------------------------------------------------------------------------------------------------------


async def approved_agent_ids(environment: str, *, db: Any = None) -> List[str]:
    """Every agent whose row in ``environment`` is approved."""
    return sorted((await approved_agents(environment, db=db)).keys())


async def approved_agents(environment: str, *, db: Any = None) -> Dict[str, bool]:
    """What the purchase readers' snapshot holds: each approved agent, True while its starter caps still apply."""
    _check_environment(environment)
    db = database if db is None else db
    rows = await db.fetch_all(
        "SELECT agent_id, caps_lifted_at FROM agent_purchase_access WHERE environment = :env AND status = 'approved'",
        {"env": environment})
    return {str(dict(r)["agent_id"]): dict(r)["caps_lifted_at"] is None for r in rows}


def _row(row: Any) -> Dict[str, Any]:
    d = dict(row)
    for key in ("checked_at", "approved_at", "suspended_at", "caps_lifted_at", "created_at", "updated_at", "at",
                "accepted_at"):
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


async def events(agent_id: str, environment: str, *, limit: int = 20, db: Any = None) -> List[Dict[str, Any]]:
    """The agent's newest history rows, newest first."""
    _check_environment(environment)
    db = database if db is None else db
    rows = await db.fetch_all(
        "SELECT event_id, event, actor, reason, detail, at FROM agent_purchase_access_events "
        "WHERE agent_id = :agent_id AND environment = :env ORDER BY event_id DESC LIMIT :limit",
        {"agent_id": agent_id, "env": environment, "limit": int(limit)})
    return [_row(r) for r in rows]


async def recent_events(environment: str, *, limit: int = 5, db: Any = None) -> Dict[str, List[Dict[str, Any]]]:
    """Every agent's ``limit`` newest history rows in one query (the staff list), newest first per agent."""
    _check_environment(environment)
    db = database if db is None else db
    rows = await db.fetch_all(
        "SELECT agent_id, event_id, event, actor, reason, detail, at FROM ("
        "  SELECT e.*, ROW_NUMBER() OVER (PARTITION BY e.agent_id ORDER BY e.event_id DESC) AS n "
        "    FROM agent_purchase_access_events e WHERE e.environment = :env) ranked "
        "WHERE n <= :limit ORDER BY agent_id, event_id DESC",
        {"env": environment, "limit": int(limit)})
    out: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        d = _row(r)
        out.setdefault(str(d.pop("agent_id")), []).append(d)
    return out


# --- writes ------------------------------------------------------------------------------------------------------


_UPSERT_CHECK = (
    "INSERT INTO agent_purchase_access_checks (agent_id, environment, check_name, passed, reason, checked_at) "
    "VALUES (:agent_id, :env, :name, :passed, :reason, :now) "
    "ON CONFLICT (agent_id, environment, check_name) DO UPDATE SET "
    "passed = excluded.passed, reason = excluded.reason, checked_at = excluded.checked_at")


async def _event(db: Any, agent_id: str, environment: str, event: str, actor: str, reason: str,
                 now: datetime, detail: Optional[str] = None) -> None:
    if event not in EVENTS or reason not in EVENT_REASONS:
        raise ValueError("unknown event or reason")
    if detail is not None and not _DETAIL_RE.match(detail):
        raise ValueError("an event's detail is name=count pairs")
    await db.execute(
        "INSERT INTO agent_purchase_access_events (agent_id, environment, event, actor, reason, detail, at) "
        "VALUES (:agent_id, :env, :event, :actor, :reason, :detail, :now)",
        {"agent_id": agent_id, "env": environment, "event": event, "actor": actor[:254], "reason": reason,
         "detail": detail, "now": now})


async def record_checks(agent_id: str, environment: str, results: Sequence[CheckResult], *,
                        now: Optional[datetime] = None, db: Any = None) -> str:
    """Write one run's checks for one agent and move its status as the module docstring says. Returns the status
    the row has afterwards. Each required check must appear exactly once."""
    _check_environment(environment)
    names = [r.name for r in results]
    required = required_checks(agent_id, environment)
    if sorted(names) != sorted(required):
        raise ValueError("a run records every required check once")
    db = database if db is None else db
    now = now or _now()
    ready = all(r.passed for r in results)
    key = {"agent_id": agent_id, "env": environment}
    auto = AUTO_APPROVER[environment]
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
        if ready:
            moved = await db.fetch_one(
                "UPDATE agent_purchase_access SET status = 'approved', approved_by = :auto, approved_at = :now, "
                "updated_at = :now WHERE agent_id = :agent_id AND environment = :env AND status = 'not_ready' "
                "RETURNING agent_id", {**key, "now": now, "auto": auto})
            if moved is not None:
                await _event(db, agent_id, environment, "approved", auto, "checks_passed", now,
                             detail="sandbox_waived=2" if required != CHECKS[environment] else None)
        elif environment == SANDBOX:
            moved = await db.fetch_one(
                "UPDATE agent_purchase_access SET status = 'not_ready', approved_by = NULL, approved_at = NULL, "
                "updated_at = :now WHERE agent_id = :agent_id AND environment = :env AND status = 'approved' "
                "RETURNING agent_id", {**key, "now": now})
            if moved is not None:
                await _event(db, agent_id, environment, "unapproved", auto, "check_failing", now)
        elif any(r.name == OWNER_TERMS_ACCEPTED and r.reason in TERMS_FAILURES for r in results):
            # Production: a new terms version (or none accepted), or an owner gone, un-approves; the caps lift is kept.
            why = "owner_left" if any(r.name == OWNER_TERMS_ACCEPTED and (r.reason == "no_owner" or r.accepter_left)
                                      for r in results) else "terms_changed"
            moved = await db.fetch_one(
                "UPDATE agent_purchase_access SET status = 'not_ready', approved_by = NULL, approved_at = NULL, "
                "updated_at = :now WHERE agent_id = :agent_id AND environment = :env AND status = 'approved' "
                "RETURNING agent_id", {**key, "now": now})
            if moved is not None:
                await _event(db, agent_id, environment, "unapproved", auto, why, now)
        status = await db.fetch_val(
            "SELECT status FROM agent_purchase_access WHERE agent_id = :agent_id AND environment = :env", key)
    return str(status)


class NotFound(Exception):
    pass


class NotSuspended(Exception):
    """Lift refused: the row is not suspended."""


def _staff(by: str) -> str:
    text = " ".join(str(by or "").split()).lower()[:254]
    if not text or text.startswith("auto:"):
        raise ValueError("a staff decision names the staff login")
    return text


async def suspend(agent_id: str, environment: str = PRODUCTION, *, by: str, reason: str = "staff",
                  detail: Optional[str] = None, create: bool = False, now: Optional[datetime] = None,
                  db: Any = None) -> Dict[str, Any]:
    """Suspend purchases, from any status: staff (``reason='staff'``, ``by`` = their login) or the job's signals
    (``by=AUTO_SIGNALS``, ``reason`` = the signal, ``detail`` = its counts). Idempotent: an already suspended row
    keeps its first suspension and writes no event. With ``create`` (staff only), an agent the job has not checked
    yet gets its row here, suspended, so staff can block it ahead of any approval; the job keeps checking it and
    never approves a suspended row. Otherwise NotFound when there is no row."""
    _check_environment(environment)
    if reason not in SUSPEND_REASONS:
        raise ValueError("unknown suspend reason")
    if by == AUTO_SIGNALS:
        if reason == "staff":
            raise ValueError("a signal suspension names its signal")
        actor = AUTO_SIGNALS
    else:
        if reason != "staff":
            raise ValueError("a staff suspension has reason 'staff'")
        actor = _staff(by)
    if create and actor == AUTO_SIGNALS:
        raise ValueError("only staff create a row by suspending")
    db = database if db is None else db
    now = now or _now()
    key = {"agent_id": agent_id, "env": environment}
    async with db.transaction():
        if create:
            await db.execute(
                "INSERT INTO agent_purchase_access (agent_id, environment, status, created_at, updated_at) "
                "VALUES (:agent_id, :env, 'not_ready', :now, :now) ON CONFLICT (agent_id, environment) DO NOTHING",
                {**key, "now": now})
        moved = await db.fetch_one(
            "UPDATE agent_purchase_access SET status = 'suspended', suspended_by = :by, suspended_at = :now, "
            "suspend_reason = :reason, updated_at = :now WHERE agent_id = :agent_id AND environment = :env "
            "AND status <> 'suspended' RETURNING agent_id", {**key, "by": actor, "now": now, "reason": reason})
        if moved is not None:
            await _event(db, agent_id, environment, "suspended", actor, reason, now,
                         detail if actor == AUTO_SIGNALS else None)
    row = await get(agent_id, environment, db=db)
    if row is None:
        raise NotFound(agent_id)
    return row


async def lift_suspension(agent_id: str, environment: str = PRODUCTION, *, by: str,
                          now: Optional[datetime] = None, db: Any = None) -> Dict[str, Any]:
    """Staff lift a suspension: the row goes back to ``not_ready`` (approval and caps lift cleared), and the job's
    next run approves it again only if every check passes. NotFound with no row; NotSuspended unless suspended."""
    _check_environment(environment)
    actor = _staff(by)
    db = database if db is None else db
    now = now or _now()
    key = {"agent_id": agent_id, "env": environment}
    async with db.transaction():
        moved = await db.fetch_one(
            "UPDATE agent_purchase_access SET status = 'not_ready', suspended_by = NULL, suspended_at = NULL, "
            "suspend_reason = NULL, approved_by = NULL, approved_at = NULL, caps_lifted_at = NULL, "
            "updated_at = :now WHERE agent_id = :agent_id AND environment = :env AND status = 'suspended' "
            "RETURNING agent_id", {**key, "now": now})
        if moved is not None:
            await _event(db, agent_id, environment, "suspension_lifted", actor, "staff", now)
    row = await get(agent_id, environment, db=db)
    if row is None:
        raise NotFound(agent_id)
    if moved is None:
        raise NotSuspended(agent_id)
    return row


async def lift_caps(agent_id: str, environment: str = PRODUCTION, *, now: Optional[datetime] = None,
                    db: Any = None) -> bool:
    """The job lifts an approved agent's starter caps after enough clean orders. True when it did just now."""
    _check_environment(environment)
    db = database if db is None else db
    now = now or _now()
    key = {"agent_id": agent_id, "env": environment}
    async with db.transaction():
        moved = await db.fetch_one(
            "UPDATE agent_purchase_access SET caps_lifted_at = :now, updated_at = :now "
            "WHERE agent_id = :agent_id AND environment = :env AND status = 'approved' AND caps_lifted_at IS NULL "
            "RETURNING agent_id", {**key, "now": now})
        if moved is not None:
            await _event(db, agent_id, environment, "caps_lifted", AUTO_APPROVER[environment], "clean_orders", now)
    return moved is not None


# --- notices -----------------------------------------------------------------------------------------------------


async def pending_notices(environment: str, *, limit: int = 50, db: Any = None) -> List[Dict[str, Any]]:
    """History rows not yet sent as a notice (past the row's notified_event_id), oldest first, with the agent's
    name. The job sends them and marks each with ``mark_notified``; a failed send is retried at the next run."""
    _check_environment(environment)
    db = database if db is None else db
    rows = await db.fetch_all(
        "SELECT e.event_id, e.agent_id, e.event, e.actor, e.reason, e.detail, e.at, a.agent_name AS agent_name "
        "FROM agent_purchase_access_events e "
        "JOIN agent_purchase_access p ON p.agent_id = e.agent_id AND p.environment = e.environment "
        "LEFT JOIN agents a ON a.agent_id = e.agent_id "
        "WHERE e.environment = :env AND e.event_id > p.notified_event_id ORDER BY e.event_id LIMIT :limit",
        {"env": environment, "limit": int(limit)})
    return [_row(r) for r in rows]


async def mark_notified(agent_id: str, environment: str, event_id: int, *, db: Any = None) -> None:
    db = database if db is None else db
    await db.execute(
        "UPDATE agent_purchase_access SET notified_event_id = :event_id "
        "WHERE agent_id = :agent_id AND environment = :env AND notified_event_id < :event_id",
        {"agent_id": agent_id, "env": environment, "event_id": int(event_id)})


# --- partner-terms acceptances (services/agent_partner_terms.py) ---------------------------------------------------


#: The business legal name an owner types when accepting (migration 333's VARCHAR(200)).
LEGAL_NAME_MAX = 200


def business_legal_name(value: Any) -> Optional[str]:
    """The name as typed, outer whitespace trimmed; None when it is blank, longer than LEGAL_NAME_MAX, or holds a
    control or format character (a line break, a NUL, a bidi override or a zero-width character): what is recorded is
    what the owner saw in the field."""
    name = str(value or "").strip() if isinstance(value, str) else ""
    if not name or len(name) > LEGAL_NAME_MAX:
        return None
    if any(unicodedata.category(ch) in ("Cc", "Cf") for ch in name):
        return None
    return name


async def record_acceptance(agent_id: str, identity_id: str, terms_version: str, text_sha256: str,
                            legal_name: str, *, now: Optional[datetime] = None, db: Any = None) -> Dict[str, Any]:
    """Append one acceptance: the agent (the account the terms bind), the accepting portal identity, the business legal
    name the owner typed, the version, the text's SHA-256 and the time. The caller (routes/agent_go_live.py) has proved
    ``identity_id`` is the agent's portal owner, that the owner ticked the authority statement, and that the version and
    hash are the terms in force. Never updated or deleted (a trigger refuses both)."""
    identity = str(identity_id or "").strip()
    version = str(terms_version or "").strip()
    digest = str(text_sha256 or "").strip().lower()
    name = business_legal_name(legal_name)
    if not identity or len(identity) > 64 or not version or len(version) > 64 or not _SHA256_RE.match(digest):
        raise ValueError("an acceptance names the identity, the version and the text's SHA-256")
    if name is None:
        raise ValueError("an acceptance names the business it binds")
    db = database if db is None else db
    # The same owner accepting the same terms for the same business again writes nothing: the first row stands (it
    # bounds the table's growth; a new version, text, business name or owner is a new row).
    same = await db.fetch_one(
        "SELECT accepted_at FROM agent_terms_acceptances WHERE agent_id = :agent_id AND identity_id = :identity_id "
        "AND terms_version = :version AND text_sha256 = :digest AND business_legal_name = :name "
        "ORDER BY acceptance_id LIMIT 1",
        {"agent_id": agent_id, "identity_id": identity, "version": version, "digest": digest, "name": name})
    if same is not None:
        return {"agent_id": agent_id, "identity_id": identity, "terms_version": version, "text_sha256": digest,
                "business_legal_name": name, "accepted_at": as_datetime(dict(same)["accepted_at"]), "repeat": True}
    now = now or _now()
    await db.execute(
        "INSERT INTO agent_terms_acceptances (agent_id, identity_id, terms_version, text_sha256, business_legal_name, "
        "accepted_at) VALUES (:agent_id, :identity_id, :version, :digest, :name, :now)",
        {"agent_id": agent_id, "identity_id": identity, "version": version, "digest": digest, "name": name, "now": now})
    return {"agent_id": agent_id, "identity_id": identity, "terms_version": version, "text_sha256": digest,
            "business_legal_name": name, "accepted_at": now, "repeat": False}


async def latest_acceptance(agent_id: str, terms_version: str, text_sha256: str, *,
                            db: Any = None) -> Optional[Dict[str, Any]]:
    """The newest acceptance of exactly these terms (version AND text hash) for the agent BY ONE OF ITS CURRENT
    portal owners (an active `agent` membership of an active identity, the link login_agent admits), or None. An
    acceptance by someone who has since lost the agent does not count."""
    db = database if db is None else db
    row = await db.fetch_one(
        "SELECT t.identity_id, t.terms_version, t.text_sha256, t.business_legal_name, t.accepted_at "
        "FROM agent_terms_acceptances t "
        "WHERE t.agent_id = :agent_id AND t.terms_version = :version AND t.text_sha256 = :digest "
        "AND EXISTS (SELECT 1 FROM auth_memberships m JOIN auth_identities i ON i.identity_id = m.identity_id "
        "            WHERE m.identity_id = t.identity_id AND m.membership_type = 'agent' "
        "              AND m.entity_id = t.agent_id AND m.status = 'active' AND i.status = 'active') "
        "ORDER BY t.acceptance_id DESC LIMIT 1",
        {"agent_id": agent_id, "version": terms_version, "digest": text_sha256})
    return _row(row) if row is not None else None


async def accepted_only_by_former_owners(agent_id: str, terms_version: str, text_sha256: str, *,
                                        db: Any = None) -> bool:
    """These exact terms were accepted for the agent by someone who is no longer one of its current portal owners
    (latest_acceptance's owner test, negated). Asked only after latest_acceptance found no current owner's acceptance:
    then True means the terms did not change, the owner who accepted them left."""
    db = database if db is None else db
    found = await db.fetch_val(
        "SELECT COUNT(*) FROM agent_terms_acceptances t "
        "WHERE t.agent_id = :agent_id AND t.terms_version = :version AND t.text_sha256 = :digest "
        "AND NOT EXISTS (SELECT 1 FROM auth_memberships m JOIN auth_identities i ON i.identity_id = m.identity_id "
        "                WHERE m.identity_id = t.identity_id AND m.membership_type = 'agent' "
        "                  AND m.entity_id = t.agent_id AND m.status = 'active' AND i.status = 'active')",
        {"agent_id": agent_id, "version": terms_version, "digest": text_sha256})
    return int(found or 0) > 0


async def has_owner(agent_id: str, *, db: Any = None) -> bool:
    """The agent has at least one current portal owner (an active `agent` membership of an active identity)."""
    db = database if db is None else db
    found = await db.fetch_val(
        "SELECT COUNT(*) FROM auth_memberships m JOIN auth_identities i ON i.identity_id = m.identity_id "
        "WHERE m.membership_type = 'agent' AND m.entity_id = :agent_id AND m.status = 'active' "
        "AND i.status = 'active'", {"agent_id": agent_id})
    return int(found or 0) > 0


async def is_owner(agent_id: str, identity_id: str, *, db: Any = None) -> bool:
    """``identity_id`` holds an active `agent` membership for ``agent_id`` and is itself active."""
    if not identity_id:
        return False
    db = database if db is None else db
    found = await db.fetch_val(
        "SELECT COUNT(*) FROM auth_memberships m JOIN auth_identities i ON i.identity_id = m.identity_id "
        "WHERE m.identity_id = :identity_id AND m.membership_type = 'agent' AND m.entity_id = :agent_id "
        "AND m.status = 'active' AND i.status = 'active'",
        {"identity_id": str(identity_id), "agent_id": agent_id})
    return int(found or 0) > 0

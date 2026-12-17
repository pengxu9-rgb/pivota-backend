"""Partner go-live: where an agent stands on purchase access, and the staff gate (migration 333).

Design: reports/agent_self_service_go_live_design_2026_12_17.md, sections 4 and 5.

Partner (developer portal, the agent's own portal login; the identity-issuers route's owner-or-staff rule):
  GET  /agents/{agent_id}/go-live                         status, each check (done or not, with its reason code)

Staff (employee portal):
  GET  /employee/go-live/agents?status=                   production rows with their checks
  POST /employee/go-live/agents/{agent_id}/approve        admins only; every check passing on a run < 24 h old
  POST /employee/go-live/agents/{agent_id}/suspend        any staff; from any status
(Not under /employee/agents/: its GET /employee/agents/{agent_id} would take "go-live" as an agent id.)

Rules every route keeps:
* **Dark.** Unless AGENT_GO_LIVE_ROUTES_ENABLED is on, every route answers 404 before the login check or the
  database. Before migration 333 is applied: 503 ``go_live_unavailable``.
* **Reads only the table.** The partner's page runs no check: no JWKS fetch, no sandbox call. The job
  (jobs/agent_purchase_access_check.py) is the only thing that checks.
* **Production approval is human.** Approve records the staff login's email and the time; the job never approves
  production. The partner is never asked for a consent version, store domains, product URLs or a seller list.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Any, Dict, Mapping, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from db import agent_purchase_access as store
from db.database import database
from utils.auth import ADMIN_ROLES, EMPLOYEE_STAFF_ROLES, get_current_user
from utils.tenant_scope import assert_agent_scope_or_owner, is_scope_staff

logger = logging.getLogger(__name__)

ROUTES_ENABLED_ENV = "AGENT_GO_LIVE_ROUTES_ENABLED"
_TRUTHY = frozenset({"1", "true", "on", "yes"})
#: The job's cadence (:02, :17, :47): the longest a partner waits for the next check.
NEXT_CHECK_WITHIN_MINUTES = 30

#: What the partner sees. `suspended` is "paused": the partner cannot fix it on the page.
PARTNER_STATUS = {store.NOT_READY: "not_ready", store.READY_FOR_REVIEW: "in_review", store.APPROVED: "live",
                  store.SUSPENDED: "paused"}
#: Where each check is fixed in the portal (a portal section name; the portal maps it to its own route).
FIX = {store.AGENT_ACTIVE_KEY: "api_keys", store.ISSUER_REGISTERED: "buyer_identity",
       store.SANDBOX_ISSUER: "sandbox", store.SANDBOX_PURCHASE_COMPLETED: "sandbox"}


def routes_enabled() -> bool:
    return (os.getenv(ROUTES_ENABLED_ENV) or "").strip().lower() in _TRUTHY


def require_enabled() -> None:
    if not routes_enabled():
        raise HTTPException(status_code=404, detail="Not Found")


router = APIRouter(tags=["agent-go-live"], dependencies=[Depends(require_enabled)])
employee_router = APIRouter(prefix="/employee", tags=["employee-agent-go-live"],
                            dependencies=[Depends(require_enabled)])


def _iso(value: Any) -> Optional[str]:
    value = store.as_datetime(value)
    return value.isoformat() if isinstance(value, datetime) else None


async def _require_table() -> None:
    if not await store.table_present():
        raise HTTPException(status_code=503, detail="go_live_unavailable")


def _checks(row: Optional[Mapping[str, Any]]) -> list:
    found = {c["name"]: c for c in (row or {}).get("checks") or ()}
    out = []
    for name in store.CHECKS[store.PRODUCTION]:
        c = found.get(name)
        out.append({"name": name, "passed": bool(c and c["passed"]),
                    "reason": c["reason"] if c else "not_checked_yet", "fix": FIX[name],
                    "checked_at": _iso(c["checked_at"]) if c else None})
    return out


def partner_view(agent_id: str, row: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    return {
        "agent_id": agent_id,
        "status": PARTNER_STATUS[row["status"]] if row else "not_ready",
        "checked_at": _iso(row["checked_at"]) if row else None,
        "next_check_within_minutes": NEXT_CHECK_WITHIN_MINUTES,
        "checks": _checks(row),
    }


@router.get("/agents/{agent_id}/go-live")
async def get_go_live(agent_id: str, current_user: dict = Depends(get_current_user)):
    await assert_agent_scope_or_owner(database, current_user, agent_id, staff_roles=EMPLOYEE_STAFF_ROLES)
    await _require_table()
    row = await store.get(agent_id, store.PRODUCTION)
    return partner_view(agent_id, row)


# --- staff --------------------------------------------------------------------------------------------------------


def _require_staff(current_user: Optional[Mapping[str, Any]], roles) -> str:
    if not is_scope_staff(dict(current_user or {}), roles):
        raise HTTPException(status_code=403, detail="Not authorized")
    email = str((current_user or {}).get("email") or "").strip()
    if not email:
        raise HTTPException(status_code=403, detail="Not authorized")
    return email


def staff_view(row: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "agent_id": row["agent_id"],
        "agent_name": row.get("agent_name"),
        "status": row["status"],
        "checked_at": _iso(row.get("checked_at")),
        "approved_by": row.get("approved_by"),
        "approved_at": _iso(row.get("approved_at")),
        "suspended_by": row.get("suspended_by"),
        "suspended_at": _iso(row.get("suspended_at")),
        "updated_at": _iso(row.get("updated_at")),
        "can_approve": row["status"] != store.APPROVED and store.all_checks_passed(row),
        "checks": _checks(row),
    }


@employee_router.get("/go-live/agents")
async def list_go_live(status: Optional[str] = Query(None), current_user: dict = Depends(get_current_user)):
    _require_staff(current_user, EMPLOYEE_STAFF_ROLES)
    if status is not None and status not in store.STATUSES:
        raise HTTPException(status_code=422, detail="unknown_status")
    await _require_table()
    rows = await store.list_rows(store.PRODUCTION, status=status)
    return {"agents": [staff_view(r) for r in rows]}


@employee_router.post("/go-live/agents/{agent_id}/approve")
async def approve_go_live(agent_id: str, current_user: dict = Depends(get_current_user)):
    staff = _require_staff(current_user, ADMIN_ROLES)
    await _require_table()
    try:
        row = await store.approve(agent_id, by=staff)
    except store.NotFound:
        raise HTTPException(status_code=404, detail="not_checked_yet") from None
    except store.NotReady:
        raise HTTPException(status_code=409, detail="not_ready") from None
    # WARNING, not INFO: prod drops INFO from plain module loggers, and this is an audit line.
    logger.warning("Agent purchase access approved agent=%s by=%s", agent_id, row.get("approved_by"))
    return staff_view(row)


@employee_router.post("/go-live/agents/{agent_id}/suspend")
async def suspend_go_live(agent_id: str, current_user: dict = Depends(get_current_user)):
    staff = _require_staff(current_user, EMPLOYEE_STAFF_ROLES)
    await _require_table()
    try:
        row = await store.suspend(agent_id, by=staff)
    except store.NotFound:
        raise HTTPException(status_code=404, detail="not_checked_yet") from None
    logger.warning("Agent purchase access suspended agent=%s by=%s", agent_id, row.get("suspended_by"))
    return staff_view(row)

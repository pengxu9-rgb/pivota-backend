"""Partner go-live: where an agent stands on purchase access, and staff's stop (migration 333).

Design: reports/agent_self_service_go_live_design_2026_12_17.md (rev 2: Peng 12-17, no hand approval).

Partner (developer portal, the agent's own portal login; the identity-issuers route's owner-or-staff rule):
  GET  /agents/{agent_id}/go-live                                  status, each check, starter limits
  GET  /agents/{agent_id}/go-live/terms                            the partner terms in force, shown in-page, and
                                                                   whether a current owner accepted them
  POST /agents/{agent_id}/go-live/terms                            the OWNER accepts them (staff never do), ticking
                                                                   the authority statement for the business legal
                                                                   name they type: records the agent, the portal
                                                                   identity, the name, version, text SHA-256, time

Public (no login; the agents portal's /partner-terms/<version> page):
  GET  /partner-terms/{version}                                    a real version's exact text and its SHA-256

Staff (employee portal):
  GET  /employee/go-live/agents?status=                            production rows: checks, history, env-list conflict
  POST /employee/go-live/agents/{agent_id}/suspend                 any staff; from any status
  POST /employee/go-live/agents/{agent_id}/lift-suspension         admins; back to not_ready, the job re-checks
(Not under /employee/agents/: its GET /employee/agents/{agent_id} would take "go-live" as an agent id.)

Rules every route keeps:
* **Dark.** Unless AGENT_GO_LIVE_ROUTES_ENABLED is on, every route answers 404 before the login check or the
  database. Before migration 333 is applied: 503 ``go_live_unavailable``.
* **Reads only the tables.** The partner's page runs no check: no JWKS fetch, no sandbox call. The job
  (jobs/agent_purchase_access_check.py) is the only thing that checks, approves, and suspends on signals.
* **Nobody approves by hand** (Peng 12-17). Staff stop an agent; lifting a stop does not approve it. The partner is
  never asked for a consent version, store domains, product URLs or a seller list.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Any, Dict, Mapping, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from db import agent_purchase_access as store
from db.database import database
from services import agent_partner_terms as partner_terms
from services.payment_orchestration import starter_caps
from utils.auth import ADMIN_ROLES, EMPLOYEE_STAFF_ROLES, get_current_employee, get_current_user
from utils.tenant_scope import assert_agent_scope_or_owner, is_scope_staff

logger = logging.getLogger(__name__)

ROUTES_ENABLED_ENV = "AGENT_GO_LIVE_ROUTES_ENABLED"
_TRUTHY = frozenset({"1", "true", "on", "yes"})
#: The job's cadence (:02, :17, :47): the longest a partner waits for the next check.
NEXT_CHECK_WITHIN_MINUTES = 30

#: What the partner sees. `suspended` is "paused": the partner cannot fix it on the page.
PARTNER_STATUS = {store.NOT_READY: "not_ready", store.APPROVED: "live", store.SUSPENDED: "paused"}
#: Where each check is fixed in the portal (a portal section name; the portal maps it to its own route).
FIX = {store.AGENT_ACTIVE_KEY: "api_keys", store.ISSUER_REGISTERED: "buyer_identity",
       store.SANDBOX_ISSUER: "sandbox", store.SANDBOX_PURCHASE_COMPLETED: "sandbox",
       store.OWNER_TERMS_ACCEPTED: "partner_terms"}


def routes_enabled() -> bool:
    return (os.getenv(ROUTES_ENABLED_ENV) or "").strip().lower() in _TRUTHY


def require_enabled() -> None:
    if not routes_enabled():
        raise HTTPException(status_code=404, detail="Not Found")


router = APIRouter(tags=["agent-go-live"], dependencies=[Depends(require_enabled)])
#: No login: the public copy of the partner terms (dark like the rest, 404 while the switch is off).
public_router = APIRouter(tags=["agent-go-live"], dependencies=[Depends(require_enabled)])
employee_router = APIRouter(prefix="/employee", tags=["employee-agent-go-live"],
                            dependencies=[Depends(require_enabled)])


def _iso(value: Any) -> Optional[str]:
    value = store.as_datetime(value)
    return value.isoformat() if isinstance(value, datetime) else None


async def _require_table() -> None:
    if not await store.table_present():
        raise HTTPException(status_code=503, detail="go_live_unavailable")


def _checks(agent_id: str, row: Optional[Mapping[str, Any]], *, staff: bool = False) -> list:
    found = {c["name"]: c for c in (row or {}).get("checks") or ()}
    out = []
    required = store.required_checks(agent_id, store.PRODUCTION)
    for name in store.CHECKS[store.PRODUCTION]:
        if name not in required:
            # Staff count required checks only. The partner client validates five ordered slots.
            # Never display stale sandbox failures or claim that a skipped check passed.
            if not staff:
                out.append({"name": name, "waived": True, "passed": False, "reason": "not_checked_yet",
                            "fix": FIX[name], "checked_at": None})
            continue
        c = found.get(name)
        out.append({"name": name, "passed": bool(c and c["passed"]),
                    "reason": c["reason"] if c else "not_checked_yet", "fix": FIX[name],
                    "checked_at": _iso(c["checked_at"]) if c else None})
    return out


def _limits(row: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """The starter caps while they apply to a live agent (services/payment_orchestration/starter_caps.py), else None.
    None too while AGENT_STARTER_CAPS_ENABLED is off: no limit is enforced, so none is shown."""
    if (not starter_caps.enabled() or not row or row["status"] != store.APPROVED
            or row.get("caps_lifted_at") is not None):
        return None
    caps = starter_caps.settings()
    return {"orders_per_day": caps.orders_per_day, "spend_per_day_minor": dict(caps.spend_per_day_minor),
            "lift_after_clean_orders": caps.lift_after_clean_orders}


def partner_view(agent_id: str, row: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    return {
        "agent_id": agent_id,
        "status": PARTNER_STATUS[row["status"]] if row else "not_ready",
        "checked_at": _iso(row["checked_at"]) if row else None,
        "next_check_within_minutes": NEXT_CHECK_WITHIN_MINUTES,
        "checks": _checks(agent_id, row),
        "starter_limits": _limits(row),
    }


@router.get("/agents/{agent_id}/go-live")
async def get_go_live(agent_id: str, current_user: dict = Depends(get_current_user)):
    await assert_agent_scope_or_owner(database, current_user, agent_id, staff_roles=EMPLOYEE_STAFF_ROLES)
    await _require_table()
    row = await store.get(agent_id, store.PRODUCTION)
    return partner_view(agent_id, row)


# --- partner terms (the fifth check's step) -------------------------------------------------------------------------


class TermsAcceptance(BaseModel):
    """What the page showed (the version and the SHA-256 of the text, both as GET gave them), the business legal name
    the owner typed, and the owner's tick of the authority statement ("I am authorized to bind [name] and agree on its
    behalf to the Pivota Partner Terms, version <v>.")."""
    terms_version: str = Field(..., min_length=1, max_length=64)
    text_sha256: str = Field(..., min_length=64, max_length=64)
    business_legal_name: str = Field(..., min_length=1, max_length=2 * store.LEGAL_NAME_MAX)
    authorized: bool


def _terms_in_force() -> partner_terms.Terms:
    terms = partner_terms.current()
    if terms is None:  # AGENT_PARTNER_TERMS_VERSION names a version with no text: nothing is offered
        raise HTTPException(status_code=503, detail="terms_unavailable")
    return terms


async def terms_view(agent_id: str, terms: partner_terms.Terms, identity_id: Optional[str]) -> Dict[str, Any]:
    accepted = await store.latest_acceptance(agent_id, terms.version, terms.text_sha256)
    return {
        "agent_id": agent_id,
        "terms_version": terms.version,
        "text": terms.text,
        "text_sha256": terms.text_sha256,
        "placeholder": terms.placeholder,
        "accepted_at": _iso(accepted["accepted_at"]) if accepted else None,
        "business_legal_name": accepted["business_legal_name"] if accepted else None,
        "can_accept": bool(identity_id) and await store.is_owner(agent_id, str(identity_id)),
    }


def _identity(current_user: Optional[Mapping[str, Any]]) -> Optional[str]:
    value = (current_user or {}).get("identity_id")
    return str(value) if value else None


@public_router.get("/partner-terms/{version}")
async def get_published_partner_terms(version: str):
    """The public, immutable copy of a real terms version (no login): the agents portal's /partner-terms/<version>
    renders it. Reads no table and nothing about any agent. 404 for a placeholder or a version with no text."""
    terms = partner_terms.published(version)
    if terms is None:
        raise HTTPException(status_code=404, detail="terms_not_found")
    return JSONResponse({"version": terms.version, "text": terms.text, "sha256": terms.text_sha256},
                        headers={"Cache-Control": "public, max-age=300"})


@router.get("/agents/{agent_id}/go-live/terms")
async def get_go_live_terms(agent_id: str, current_user: dict = Depends(get_current_user)):
    await assert_agent_scope_or_owner(database, current_user, agent_id, staff_roles=EMPLOYEE_STAFF_ROLES)
    await _require_table()
    return await terms_view(agent_id, _terms_in_force(), _identity(current_user))


@router.post("/agents/{agent_id}/go-live/terms")
async def accept_go_live_terms(agent_id: str, body: TermsAcceptance,
                               current_user: dict = Depends(get_current_user)):
    # The agent's own login only (no staff role passes), and that login's identity must be a current owner.
    await assert_agent_scope_or_owner(database, current_user, agent_id, staff_roles=())
    await _require_table()
    identity_id = _identity(current_user)
    if not identity_id or not await store.is_owner(agent_id, identity_id):
        raise HTTPException(status_code=403, detail="owner_only")
    terms = _terms_in_force()
    if body.terms_version != terms.version or body.text_sha256.lower() != terms.text_sha256:
        raise HTTPException(status_code=409, detail="terms_changed")  # the page showed other terms: reload
    if body.authorized is not True:
        raise HTTPException(status_code=422, detail="authorization_required")
    legal_name = store.business_legal_name(body.business_legal_name)
    if legal_name is None:
        raise HTTPException(status_code=422, detail="business_legal_name_invalid")
    recorded = await store.record_acceptance(agent_id, identity_id, terms.version, terms.text_sha256, legal_name)
    logger.warning("Agent partner terms accepted agent=%s version=%s repeat=%s", agent_id, terms.version,
                   recorded["repeat"])
    return await terms_view(agent_id, terms, identity_id)


# --- staff --------------------------------------------------------------------------------------------------------


def _require_staff(current_user: Optional[Mapping[str, Any]], roles) -> str:
    if not is_scope_staff(dict(current_user or {}), roles):
        raise HTTPException(status_code=403, detail="Not authorized")
    email = str((current_user or {}).get("email") or "").strip()
    if not email:
        raise HTTPException(status_code=403, detail="Not authorized")
    return email


async def _agent_exists(agent_id: str) -> bool:
    from db.database import database

    return bool(await database.fetch_val("SELECT COUNT(*) FROM agents WHERE agent_id = :agent_id",
                                         {"agent_id": agent_id}))


def _on_env_lists(agent_id: str) -> bool:
    """The agent is on an emergency env list, which admits it whatever its row says (a suspension does not stop it)."""
    from services.payment_orchestration import agenpaz_eligibility, router as rail_router

    return agent_id in (rail_router.env_pilot_agents() | agenpaz_eligibility.env_agents())


def staff_view(row: Mapping[str, Any], history: Optional[list] = None) -> Dict[str, Any]:
    return {
        "agent_id": row["agent_id"],
        "agent_name": row.get("agent_name"),
        "status": row["status"],
        "checked_at": _iso(row.get("checked_at")),
        "approved_by": row.get("approved_by"),
        "approved_at": _iso(row.get("approved_at")),
        "suspended_by": row.get("suspended_by"),
        "suspended_at": _iso(row.get("suspended_at")),
        "suspend_reason": row.get("suspend_reason"),
        "caps_lifted_at": _iso(row.get("caps_lifted_at")),
        "updated_at": _iso(row.get("updated_at")),
        "on_env_list": _on_env_lists(str(row["agent_id"])),
        "checks": _checks(str(row["agent_id"]), row, staff=True),
        "history": [{"event": e["event"], "actor": e["actor"], "reason": e["reason"], "detail": e.get("detail"),
                     "at": _iso(e["at"])} for e in history or ()],
    }


@employee_router.get("/go-live/agents")
async def list_go_live(status: Optional[str] = Query(None), current_user: dict = Depends(get_current_employee)):
    _require_staff(current_user, EMPLOYEE_STAFF_ROLES)
    if status is not None and status not in store.STATUSES:
        raise HTTPException(status_code=422, detail="unknown_status")
    await _require_table()
    rows = await store.list_rows(store.PRODUCTION, status=status)
    history = await store.recent_events(store.PRODUCTION, limit=5)
    # starter_caps_enabled: AGENT_STARTER_CAPS_ENABLED (off by default): whether any starter limit is enforced at all.
    return {"agents": [staff_view(r, history.get(str(r["agent_id"]), [])) for r in rows],
            "starter_caps_enabled": starter_caps.enabled()}


@employee_router.post("/go-live/agents/{agent_id}/suspend")
async def suspend_go_live(agent_id: str, current_user: dict = Depends(get_current_employee)):
    """Stops NEW purchase creates for this agent within about 30 s (the gates' snapshot refresh). Purchases already
    open complete or expire as they would. Refused (409 ``on_env_list``, nothing written) while an emergency env list
    names the agent: the list admits it whatever its row says, so the suspension could not take effect; take it off
    the list first. An agent the job has not checked yet gets its row here, suspended (404 ``unknown_agent`` for an
    id that is no agent)."""
    staff = _require_staff(current_user, EMPLOYEE_STAFF_ROLES)
    await _require_table()
    if _on_env_lists(agent_id):
        raise HTTPException(status_code=409, detail="on_env_list")
    if not await _agent_exists(agent_id):
        raise HTTPException(status_code=404, detail="unknown_agent")
    row = await store.suspend(agent_id, store.PRODUCTION, by=staff, create=True)
    # WARNING, not INFO: prod drops INFO from plain module loggers. The history row is the record; this is the alert.
    logger.warning("Agent purchase access suspended agent=%s by=staff", agent_id)
    return staff_view(row, await store.events(agent_id, store.PRODUCTION, limit=5))


@employee_router.post("/go-live/agents/{agent_id}/lift-suspension")
async def lift_go_live_suspension(agent_id: str, current_user: dict = Depends(get_current_employee)):
    staff = _require_staff(current_user, ADMIN_ROLES)
    await _require_table()
    try:
        row = await store.lift_suspension(agent_id, store.PRODUCTION, by=staff)
    except store.NotFound:
        raise HTTPException(status_code=404, detail="not_checked_yet") from None
    except store.NotSuspended:
        raise HTTPException(status_code=409, detail="not_suspended") from None
    logger.warning("Agent purchase access suspension lifted agent=%s by=staff", agent_id)
    return staff_view(row, await store.events(agent_id, store.PRODUCTION, limit=5))


@public_router.post("/internal/go-live/sandbox-readiness/{agent_id}", include_in_schema=False)
async def worker_sandbox_readiness(agent_id: str, request: Request):
    """Dedicated service identity only. The web service resolves the owner and sandbox itself."""
    import asyncio
    from db import sandbox_agent_links
    from services import go_live_readiness as bridge, sandbox_provision_client as sandbox
    from services import sandbox_provision_contract as contract
    from utils import gateway_oidc_auth as oidc

    auth = request.headers.getlist("authorization")
    if (not bridge.production_service("web") or not sandbox.portal_provision_enabled()
            or len(auth) != 1 or not auth[0].startswith("Bearer ")):
        raise HTTPException(404)
    try:
        await asyncio.wait_for(asyncio.to_thread(
            oidc.verify_google_service_identity, auth[0][7:], audience=bridge.AUDIENCE, allowed={bridge.WORKER}
        ), oidc.VERIFY_TIMEOUT_SECONDS)
    except Exception:
        raise HTTPException(403) from None
    link = await sandbox_agent_links.active_link_for_app(agent_id)
    if not link:
        raise HTTPException(404)
    try:
        ready = await sandbox.client_from_env().readiness_get(
            sub=contract.sub_for_user(int(link["user_id"])), agent_id=str(link["sandbox_agent_id"]))
    except (sandbox.SandboxProvisionError, ValueError):
        raise HTTPException(503) from None
    return {"sandbox_agent_id": link["sandbox_agent_id"], "issuer_registered": ready.issuer_registered,
            "test_purchase_completed": ready.test_purchase_completed}

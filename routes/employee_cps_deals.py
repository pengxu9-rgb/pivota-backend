"""/employee/cps/deals: direct CPS deals for staff (services/cps_deals). The employee portal's Revenue > Deals and
the CPS deal page (Phase 4a, reports/employee_portal_phase4_plan_2026_12_10.md).

Dark behind CPS_DEALS_ENABLED (default off: 404, as if the route did not exist, before auth), the same pattern as
routes/employee_orders. Reads: staff (utils.auth.EMPLOYEE_STAFF_ROLES). Writes: admins (utils.auth.ADMIN_ROLES),
each recorded under the caller's user id; approving terms needs a second admin (plan decision 4).

While migration 311 is not applied whole (services/cps_deals.deals_ready), every route answers 503.
Load: at most RATE_LIMIT_PER_MINUTE calls per staff user per minute (429 beyond). Every refusal's message is a
fixed code; none carries a value the caller sent.
"""

from __future__ import annotations

import os
import time
from collections import defaultdict, deque
from typing import Any, Deque, Dict, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, ConfigDict, Field

from utils.auth import ADMIN_ROLES, EMPLOYEE_STAFF_ROLES, get_current_user

ENABLED_ENV = "CPS_DEALS_ENABLED"
_TRUTHY = frozenset({"1", "true", "yes", "on"})
RATE_LIMIT_PER_MINUTE = 60


def cps_deals_enabled() -> bool:
    return str(os.getenv(ENABLED_ENV) or "").strip().lower() in _TRUTHY


def _require_enabled() -> None:
    """A router dependency, so it runs BEFORE the auth one: while the flag is off every caller gets a 404."""
    if not cps_deals_enabled():
        raise HTTPException(status_code=404, detail="Not Found")


router = APIRouter(prefix="/employee/cps", tags=["employee-cps-deals"], dependencies=[Depends(_require_enabled)])

_calls: Dict[str, Deque[float]] = defaultdict(deque)


def _allow(user_key: str, now: float) -> bool:
    calls = _calls[user_key]
    while calls and now - calls[0] >= 60:
        calls.popleft()
    if len(calls) >= RATE_LIMIT_PER_MINUTE:
        return False
    calls.append(now)
    return True


def _reset_for_tests() -> None:
    _calls.clear()


def _caller(current_user: dict, roles) -> str:
    if current_user.get("role") not in roles:
        raise HTTPException(status_code=403, detail="Not authorized")
    user_key = str(current_user.get("sub") or "").strip()
    if not user_key:
        raise HTTPException(status_code=403, detail="Not authorized")
    if not _allow(user_key, time.monotonic()):
        raise HTTPException(status_code=429, detail="Too many requests")
    return user_key


async def _run(call):
    from services import cps_deals

    if not await cps_deals.deals_ready():
        raise HTTPException(status_code=503, detail="cps_deals_not_set_up")
    try:
        return await call(cps_deals)
    except cps_deals.DealError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.code)


_DEAL_ID = Path(..., min_length=1, max_length=40)
_TERMS_ID = Path(..., min_length=1, max_length=40)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NewDeal(_Strict):
    display_name: str = Field(..., max_length=200)
    domains: list = Field(..., max_length=50)
    merchant_id: Optional[str] = Field(None, max_length=64)
    contract_signed_on: Optional[str] = Field(None, max_length=10)


class DomainBody(_Strict):
    domain: str = Field(..., max_length=300)


class TermsBody(_Strict):
    base_rate_bp: Any = None
    category_rates: Optional[Dict[str, Any]] = None
    basis: Optional[str] = Field(None, max_length=64)
    return_window_days: Any = None
    invoice_currency: Any = None
    payment_due_days: Any = None
    agent_share_bp: Any = None


class StatusBody(_Strict):
    action: Literal["go_live", "pause", "resume", "end"]


@router.get("/deals")
async def list_deals(status: Optional[str] = Query(None, max_length=16),
                     current_user: dict = Depends(get_current_user)):
    _caller(current_user, EMPLOYEE_STAFF_ROLES)
    return await _run(lambda s: s.list_deals(status))


@router.get("/deals/{deal_id}")
async def get_deal(deal_id: str = _DEAL_ID, current_user: dict = Depends(get_current_user)):
    _caller(current_user, EMPLOYEE_STAFF_ROLES)
    return await _run(lambda s: s.get_deal(deal_id))


@router.post("/deals", status_code=201)
async def create_deal(body: NewDeal, current_user: dict = Depends(get_current_user)):
    actor = _caller(current_user, ADMIN_ROLES)
    return await _run(lambda s: s.create_deal(actor, body.model_dump()))


@router.post("/deals/{deal_id}/domains")
async def add_domain(body: DomainBody, deal_id: str = _DEAL_ID, current_user: dict = Depends(get_current_user)):
    actor = _caller(current_user, ADMIN_ROLES)
    return await _run(lambda s: s.add_domain(actor, deal_id, body.domain))


@router.post("/deals/{deal_id}/domains/release")
async def release_domain(body: DomainBody, deal_id: str = _DEAL_ID, current_user: dict = Depends(get_current_user)):
    actor = _caller(current_user, ADMIN_ROLES)
    return await _run(lambda s: s.release_domain(actor, deal_id, body.domain))


@router.post("/deals/{deal_id}/terms", status_code=201)
async def propose_terms(body: TermsBody, deal_id: str = _DEAL_ID, current_user: dict = Depends(get_current_user)):
    actor = _caller(current_user, ADMIN_ROLES)
    return await _run(lambda s: s.propose_terms(actor, deal_id, body.model_dump(exclude_none=True)))


@router.post("/deals/{deal_id}/terms/{terms_id}/{action}")
async def decide_terms(action: Literal["approve", "reject", "withdraw"], deal_id: str = _DEAL_ID,
                       terms_id: str = _TERMS_ID, current_user: dict = Depends(get_current_user)):
    actor = _caller(current_user, ADMIN_ROLES)
    return await _run(lambda s: s.decide_terms(actor, deal_id, terms_id, action))


@router.post("/deals/{deal_id}/status")
async def change_status(body: StatusBody, deal_id: str = _DEAL_ID, current_user: dict = Depends(get_current_user)):
    actor = _caller(current_user, ADMIN_ROLES)
    return await _run(lambda s: s.change_status(actor, deal_id, body.action))

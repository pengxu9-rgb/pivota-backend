"""GET /employee/agent-activity: per-agent purchase activity for staff (services/agent_activity_report).

Dark behind EMPLOYEE_AGENT_ACTIVITY_ENABLED (default off: 404, as if the route did not exist). Staff only
(utils.auth.EMPLOYEE_STAFF_ROLES, the /employee/agents dependency). Read-only; counts and money per source
only, no buyer data.

The path is /employee/agent-activity, not /employee/agents/activity: the agent CRUD router answers
GET /employee/agents/{agent_id}, which would take "activity" as an agent id whichever router is mounted
first.

Load: at most RATE_LIMIT_PER_MINUTE calls per staff user per minute (429 beyond), and one answer per
(from, to, agent_id) is kept CACHE_SECONDS in this process.
"""

from __future__ import annotations

import os
import time
from collections import defaultdict, deque
from typing import Any, Deque, Dict, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query

from utils.auth import EMPLOYEE_STAFF_ROLES, get_current_user

ENABLED_ENV = "EMPLOYEE_AGENT_ACTIVITY_ENABLED"
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def agent_activity_enabled() -> bool:
    return str(os.getenv(ENABLED_ENV) or "").strip().lower() in _TRUTHY


def _require_enabled() -> None:
    """A router dependency, so it runs BEFORE the auth one: while the flag is off every caller, signed in or
    not, gets the 404 of a route that does not exist, never the 401/403 that would say it does."""
    if not agent_activity_enabled():
        raise HTTPException(status_code=404, detail="Not Found")


router = APIRouter(prefix="/employee", tags=["employee-agent-activity"], dependencies=[Depends(_require_enabled)])
RATE_LIMIT_PER_MINUTE = 6
CACHE_SECONDS = 60
_CACHE_MAX_ENTRIES = 64

_calls: Dict[str, Deque[float]] = defaultdict(deque)
_cache: Dict[Tuple[str, str, str], Tuple[float, Dict[str, Any]]] = {}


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
    _cache.clear()


@router.get("/agent-activity")
async def get_agent_activity(
    from_: Optional[str] = Query(None, alias="from", description="First UTC day, YYYY-MM-DD"),
    to: Optional[str] = Query(None, description="Last UTC day, YYYY-MM-DD (inclusive)"),
    agent_id: Optional[str] = Query(None, max_length=128),
    current_user: dict = Depends(get_current_user),
):
    if current_user.get("role") not in EMPLOYEE_STAFF_ROLES:
        raise HTTPException(status_code=403, detail="Not authorized")

    from services import agent_activity_report as report

    try:
        window = report.resolve_window(from_, to)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    now = time.monotonic()
    user_key = str(current_user.get("sub") or current_user.get("email") or "").strip()
    if not user_key:
        # No identity to count calls against: refused, never pooled into one shared "" bucket.
        raise HTTPException(status_code=403, detail="Not authorized")
    if not _allow(user_key, now):
        raise HTTPException(status_code=429, detail="Too many requests")

    key = (window.start.isoformat(), window.end.isoformat(), str(agent_id or ""))
    hit = _cache.get(key)
    if hit and now - hit[0] < CACHE_SECONDS:
        return {**hit[1], "cached": True}
    body = await report.build_report(window, agent_id=agent_id or None)
    if len(_cache) >= _CACHE_MAX_ENTRIES:
        _cache.clear()
    _cache[key] = (now, body)
    return {**body, "cached": False}


@router.get("/offer-scorecard")
async def get_offer_scorecard(
    agent_id: str = Query(..., min_length=1, max_length=128),
    channel: str = Query("agent"),
    hours: int = Query(168),
    test: bool = Query(False),
    from_: Optional[str] = Query(None, alias="from"),
    to: Optional[str] = Query(None, alias="to"),
    current_user: dict = Depends(get_current_user),
):
    """Acquisition cohorts. Require the existing staff guard as well as the trace flag."""
    from services import agent_activity_report, offer_scorecard, offer_trace

    if not offer_trace.enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    subject = str(current_user.get("sub") or current_user.get("email") or "").strip()
    if current_user.get("role") not in EMPLOYEE_STAFF_ROLES or not subject:
        raise HTTPException(status_code=403, detail="Not authorized")
    if not _allow(subject, time.monotonic()):
        raise HTTPException(status_code=429, detail="Too many requests")
    try:
        window = agent_activity_report.resolve_window(from_, to)
        return await offer_scorecard.report(channel=channel, agent_id=agent_id, window=window, hours=hours, test=test)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

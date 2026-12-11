"""GET /employee/rails: the last 24 h on each rail (UCP, VIC, Agent Pay, the MCP door), for staff.

services/rails_report counts; how each rail works and its rules are static text in the portal.

Dark behind EMPLOYEE_RAILS_ENABLED (default off: 404, as if the route did not exist). Staff only
(utils.auth.EMPLOYEE_STAFF_ROLES). Read-only; counts and money per currency only, no buyer data.

Load: at most RATE_LIMIT_PER_MINUTE calls per staff user per minute (429 beyond), and the one answer is
kept CACHE_SECONDS in this process (the window is rolling, so there is nothing to key it by).
"""

from __future__ import annotations

import os
import time
from collections import defaultdict, deque
from typing import Any, Deque, Dict, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException

from utils.auth import EMPLOYEE_STAFF_ROLES, get_current_user

ENABLED_ENV = "EMPLOYEE_RAILS_ENABLED"
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def rails_enabled() -> bool:
    return str(os.getenv(ENABLED_ENV) or "").strip().lower() in _TRUTHY


def _require_enabled() -> None:
    """A router dependency, so it runs BEFORE the auth one: while the flag is off every caller, signed in or
    not, gets the 404 of a route that does not exist, never the 401/403 that would say it does."""
    if not rails_enabled():
        raise HTTPException(status_code=404, detail="Not Found")


router = APIRouter(prefix="/employee", tags=["employee-rails"], dependencies=[Depends(_require_enabled)])
RATE_LIMIT_PER_MINUTE = 6
CACHE_SECONDS = 60

_calls: Dict[str, Deque[float]] = defaultdict(deque)
_cache: Dict[str, Optional[Tuple[float, Dict[str, Any]]]] = {"answer": None}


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
    _cache["answer"] = None


@router.get("/rails")
async def get_rails(current_user: dict = Depends(get_current_user)):
    if current_user.get("role") not in EMPLOYEE_STAFF_ROLES:
        raise HTTPException(status_code=403, detail="Not authorized")

    now = time.monotonic()
    user_key = str(current_user.get("sub") or current_user.get("email") or "").strip()
    if not user_key:
        # No identity to count calls against: refused, never pooled into one shared "" bucket.
        raise HTTPException(status_code=403, detail="Not authorized")
    if not _allow(user_key, now):
        raise HTTPException(status_code=429, detail="Too many requests")

    hit = _cache["answer"]
    if hit and now - hit[0] < CACHE_SECONDS:
        return {**hit[1], "cached": True}

    from services import rails_report

    body = await rails_report.build_rails()
    _cache["answer"] = (now, body)
    return {**body, "cached": False}

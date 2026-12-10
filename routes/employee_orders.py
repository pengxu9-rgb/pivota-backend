"""GET /employee/orders and /employee/orders/{source}/{order_id}: every order on every rail, for staff
(services/employee_orders). The employee portal's Orders page.

Dark behind EMPLOYEE_ORDERS_ENABLED (default off: 404, as if the route did not exist), the same pattern as
routes/employee_agent_activity. Staff only (utils.auth.EMPLOYEE_STAFF_ROLES). Read-only: no order is changed
here; a held order's close stays a gated one-off (plan decision 3).

Load: at most RATE_LIMIT_PER_MINUTE calls per staff user per minute, list and detail together (429 beyond).
No answer is cached: a page and its cursor must agree with the rows as they are.
"""

from __future__ import annotations

import os
import re
import time
from collections import defaultdict, deque
from datetime import date, datetime, timezone
from typing import Deque, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query

from utils.auth import EMPLOYEE_STAFF_ROLES, get_current_user

ENABLED_ENV = "EMPLOYEE_ORDERS_ENABLED"
_TRUTHY = frozenset({"1", "true", "yes", "on"})

RATE_LIMIT_PER_MINUTE = 30


def employee_orders_enabled() -> bool:
    return str(os.getenv(ENABLED_ENV) or "").strip().lower() in _TRUTHY


def _require_enabled() -> None:
    """A router dependency, so it runs BEFORE the auth one: while the flag is off every caller, signed in or
    not, gets the 404 of a route that does not exist, never the 401/403 that would say it does."""
    if not employee_orders_enabled():
        raise HTTPException(status_code=404, detail="Not Found")


router = APIRouter(prefix="/employee", tags=["employee-orders"], dependencies=[Depends(_require_enabled)])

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


_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
#: The days a window may name. Outside them a date's arithmetic can overflow (to=9999-12-31), and no order
#: exists there anyway.
_FIRST_YEAR = 2000


def _day(value: Optional[str], what: str) -> Optional[date]:
    """A UTC day, or a 400 with a fixed message (never the value) for anything else."""
    if value is None:
        return None
    if not _DAY.fullmatch(value):
        raise HTTPException(status_code=400, detail=f"{what} must be a day, YYYY-MM-DD")
    try:
        day = date.fromisoformat(value)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{what} must be a day, YYYY-MM-DD")
    last = datetime.now(timezone.utc).date().year + 1
    if not _FIRST_YEAR <= day.year <= last:
        raise HTTPException(status_code=400, detail=f"{what} is outside the years orders exist in")
    return day


def _staff(current_user: dict) -> None:
    if current_user.get("role") not in EMPLOYEE_STAFF_ROLES:
        raise HTTPException(status_code=403, detail="Not authorized")
    user_key = str(current_user.get("sub") or current_user.get("email") or "").strip()
    if not user_key:
        # No identity to count calls against: refused, never pooled into one shared "" bucket.
        raise HTTPException(status_code=403, detail="Not authorized")
    if not _allow(user_key, time.monotonic()):
        raise HTTPException(status_code=429, detail="Too many requests")


@router.get("/orders")
async def list_orders(
    from_: Optional[str] = Query(None, alias="from", max_length=10, description="First UTC day, YYYY-MM-DD"),
    to: Optional[str] = Query(None, max_length=10, description="Last UTC day, YYYY-MM-DD (inclusive)"),
    rail: str = Query("all", max_length=32),
    status: str = Query("any", max_length=32),
    q: str = Query("", max_length=100),
    cursor: Optional[str] = Query(None, max_length=512),
    limit: int = Query(50, ge=1, le=100),
    current_user: dict = Depends(get_current_user),
):
    _staff(current_user)
    from services import agent_activity_report as report
    from services import employee_orders as orders

    start, end = _day(from_, "from"), _day(to, "to")
    try:
        window = report.resolve_window(start.isoformat() if start else None, end.isoformat() if end else None)
        return await orders.build_list(window, rail=rail, status=status, q=q, cursor=cursor, limit=limit)
    except (ValueError, OverflowError) as exc:
        # Every ValueError raised on this path carries a fixed message, never the caller's input.
        detail = str(exc) if isinstance(exc, ValueError) else "the window is outside the days orders exist in"
        raise HTTPException(status_code=400, detail=detail)


@router.get("/orders/{source}/{order_id}")
async def get_order(
    source: str = Path(..., max_length=32),
    order_id: str = Path(..., min_length=1, max_length=128),
    current_user: dict = Depends(get_current_user),
):
    _staff(current_user)
    from services import employee_orders as orders

    if source not in orders.SOURCES:
        raise HTTPException(status_code=404, detail="Not Found")
    try:
        body = await orders.build_detail(source, order_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except LookupError:
        raise HTTPException(status_code=503, detail="Order source unavailable")
    if body is None:
        raise HTTPException(status_code=404, detail="Order not found")
    return body

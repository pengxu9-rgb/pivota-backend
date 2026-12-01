"""A person clears a whole seller (ADR-033 Amendment 2; owner, 2026-12-01). Dark; admin sign-in only.

    POST /admin/seller-holds/clear      {domain, reason, owner_go_ref}

services/seller_admission/hold_clear.py says what it does and does not release. It records the token's subject and email,
refuses a blank or templated reason, and refuses an owner_go_ref that is not a message a person can look up.
docs/runbooks/seller_hold_clear.md is the one procedure that sets the dial and unsets it. DIAL: SELLER_HOLD_CLEAR_WRITE, default off,
read per request; off, the route answers 404 before the sign-in and the body are looked at. AUTH: an admin or super_admin
sign-in JWT, so the record names a person; never a shared admin key.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from services.seller_admission import hold_clear
from utils.auth import require_admin
from utils.runtime_safety import env_flag

logger = logging.getLogger(__name__)

FLAG = "SELLER_HOLD_CLEAR_WRITE"
PREFIX = "/admin/seller-holds"


def _require_enabled() -> None:
    if not env_flag(FLAG):
        raise HTTPException(status_code=404, detail="Not Found")


# The dial comes FIRST, on the router: a route added here later inherits both.
router = APIRouter(prefix=PREFIX, tags=["admin-seller-holds"],
                   dependencies=[Depends(_require_enabled), Depends(require_admin)])


class ClearRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    domain: str = Field(..., min_length=1, max_length=2048)
    reason: str = Field(..., min_length=3, max_length=2000)
    owner_go_ref: str = Field(..., min_length=1, max_length=500)

    @field_validator("reason", "owner_go_ref")
    @classmethod
    def _has_text(cls, value: str, info) -> str:
        value = value.strip()
        if len(value) < (3 if info.field_name == "reason" else 1):
            raise ValueError("must not be blank")
        return value


@router.post("/clear")
async def clear_seller_hold(body: ClearRequest, current_user: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    actor = str(current_user.get("sub") or "").strip()[:200]
    email = str(current_user.get("email") or "").strip()[:320]
    if not actor or actor in hold_clear.NOT_A_PERSON or "@" not in email:
        raise HTTPException(status_code=403, detail="the token names no person")
    try:
        result = await hold_clear.clear_seller(
            host=body.domain, reason=body.reason, owner_go_ref=body.owner_go_ref, actor=actor, actor_email=email)
    except hold_clear.ClearRefused as exc:
        raise HTTPException(status_code=409 if exc.code == "nothing_to_clear" else 422, detail={"refused": exc.code})
    except Exception:
        logger.error("seller hold clear failed", exc_info=True)
        raise HTTPException(status_code=503, detail="seller holds are unavailable; retry shortly")
    logger.info("seller hold cleared: record %s by %s", result["clear_id"], actor)
    return result

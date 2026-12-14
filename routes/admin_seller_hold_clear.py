"""A person clears a whole seller (ADR-033 Amendment 2; owner, 2026-12-01). Dark; admin sign-in only.

    POST /admin/seller-holds/clear      {domain, reason, owner_go_ref, record_ids}

services/seller_admission/hold_clear.py says what it does and does not release. `record_ids` are the records that stand, as
the person read them; any other list is refused (409 records_changed). It records the token's subject and email, refuses a
blank or templated reason, and refuses an owner_go_ref that is not a message a person can look up.
docs/runbooks/seller_hold_clear.md is the one procedure that sets the dial and unsets it.

DIAL: SELLER_HOLD_CLEAR_WRITE, default off, read per request; off, SellerHoldClearDarkMiddleware (main.py) answers every
request under the prefix an absent path's 404, whatever its method and body. AUTH: an admin or super_admin sign-in JWT, so
the record names a person; never a shared admin key. The body is read only after the sign-in.

Nothing typed and nothing of the token is logged or echoed (a subject is an email for most sign-ins): a made clear logs its
id, a failure the exception's type only (a database error prints the whole row), and a bad body answers the names of the
fields this route knows.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, ValidationError, field_validator

from routes.dark_prefix import DarkPrefixMiddleware
from services.seller_admission import hold_clear
from utils.auth import require_admin
from utils.runtime_safety import env_flag

logger = logging.getLogger(__name__)

FLAG = "SELLER_HOLD_CLEAR_WRITE"
PREFIX = "/admin/seller-holds"
MAX_REQUEST_BYTES = 131072
MAX_RECORD_IDS = 5000


def write_enabled() -> bool:
    return env_flag(FLAG)


def _require_enabled() -> None:
    if not write_enabled():
        raise HTTPException(status_code=404, detail="Not Found")


class SellerHoldClearDarkMiddleware(DarkPrefixMiddleware):
    prefix = PREFIX
    enabled = staticmethod(lambda: write_enabled())


# The dial comes FIRST, on the router: a route added here later inherits both.
router = APIRouter(prefix=PREFIX, tags=["admin-seller-holds"],
                   dependencies=[Depends(_require_enabled), Depends(require_admin)])


class ClearRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    domain: StrictStr = Field(..., min_length=1, max_length=2048)
    reason: StrictStr = Field(..., min_length=3, max_length=2000)
    owner_go_ref: StrictStr = Field(..., min_length=1, max_length=500)
    record_ids: List[StrictInt] = Field(..., min_length=1, max_length=MAX_RECORD_IDS)

    @field_validator("reason", "owner_go_ref")
    @classmethod
    def _has_text(cls, value: str, info) -> str:
        value = value.strip()
        if len(value) < (3 if info.field_name == "reason" else 1):
            raise ValueError("must not be blank")
        return value

    @field_validator("record_ids")
    @classmethod
    def _ids(cls, value: List[int]) -> List[int]:
        if any(not 0 < i < 2 ** 63 for i in value) or len(set(value)) != len(value):
            raise ValueError("record ids, each once")
        return value


class _TooLarge(Exception):
    pass


async def _read_capped(request: Request) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_REQUEST_BYTES:
            raise _TooLarge()
    return bytes(body)


def _refused(status: int, code: str, **more: Any) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": {"refused": code, **more}})


@router.post("/clear")
async def clear_seller_hold(request: Request, current_user: Dict[str, Any] = Depends(require_admin)):
    actor, email = current_user.get("sub"), current_user.get("email")
    if not isinstance(actor, str) or not isinstance(email, str) or not hold_clear.is_a_person(actor, email):
        raise HTTPException(status_code=403, detail="the token names no person")
    try:
        body = ClearRequest.model_validate(json.loads(await _read_capped(request)))
    except _TooLarge:
        return _refused(413, "payload_too_large")
    except ValidationError as error:  # before ValueError, which it is
        return _refused(422, "invalid_body", fields=[
            {"loc": ".".join(str(p) for p in e.get("loc") or () if isinstance(p, int) or p in ClearRequest.model_fields),
             "type": str(e.get("type") or "")}
            for e in error.errors(include_url=False, include_input=False, include_context=False)])
    except (ValueError, RecursionError):
        return _refused(422, "invalid_body", fields=[])
    try:
        result = await hold_clear.clear_seller(
            host=body.domain, reason=body.reason, owner_go_ref=body.owner_go_ref, record_ids=body.record_ids, actor=actor,
            actor_email=email)
    except hold_clear.ClearRefused as exc:
        return _refused(409 if exc.code in ("nothing_to_clear", "records_changed") else 422, exc.code)
    except Exception as exc:  # noqa: BLE001 - never its text: a database error carries the row
        logger.error("seller hold clear failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="seller holds are unavailable; retry shortly") from None
    logger.info("seller hold cleared: record %s", result["clear_id"])
    return result

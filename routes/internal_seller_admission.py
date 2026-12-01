"""The gateway's agent admission of a seller found live (ADR-033 Amendment 1 and 2). Service caller only.

    POST /internal/sellers/v1/live-admission
         {request_id, market, seller_host, brand,
          door_facts: {store_answered: bool, currency: str|null, brand_listed: bool|null, brand_in_stock: bool|null,
                       read_at}}
         -> {show, tier, reason, checks_stage, mode, written[, would][, decision_token]}
         decision_token: only when this call admitted the seller; the full checks must carry it back.
         The live checks of one request, read at the seller's own UCP door by the gateway. null: the door answered but
         that fact could not be read from its answer (held for a person). The backend computes the selling domain and
         the brand key with P1's own functions (services.seller_admission), decides with migration 304's
         seller_may_show, and in `on` writes the agent's row.

    POST /internal/sellers/v1/full-checks
         {request_id, market, seller_host, brand,
          full_checks: {legal_identity, contact, shipping_policy, returns_policy: {found: bool|null, source, read_at}},
          decision_token}
         -> the same shape. Reported right after the answer, with the decision_token /live-admission answered when it
         admitted the seller (409 {"error": "decision_token_mismatch"} without the matching one; nothing is written).
         All found: checks_stage 'full'. Any not found: withdrawn. Any unreadable (found null) and none not found: held.

    GET /internal/sellers/v1/mode
         -> {mode: 'report' | 'on', live_check_fail_action: 'refuse' | 'hold'}; 404 when off, like every path and method here
         (SellerLiveAdmissionDarkMiddleware, main.py). Reads no admission table (the caller's key is looked up and counted
         as on any call). A measuring pass asks it first and does not run unless it reads report and refuse.

    Both POSTs take an optional `require_mode` ('report'): when the switch says anything else, 409 {"error":
    "mode_mismatch"} before the body is used, so a caller that may only measure cannot be answered by a writer even if the
    switch moves between its mode read and its call.

    services/seller_admission/agent_admission.py holds the rules, the order, and how SELLER_ADMISSION_AGENT and
    migration 303's admission_mode work together.

ORDER: the switch (SELLER_ADMISSION_AGENT, read per call: off answers the app's own 404 to every caller, before any
authentication, and reads no body), then the caller's key (get_agent_context: 401), then the caller must be one of
Pivota's own services (routes.agent_auth._is_service_caller, as routes/agent_internal_merchant_facts.py does: 403), then
the body (413 over MAX_REQUEST_BYTES, read as a stream that stops at the cap; 400 for anything malformed, naming the
member's location and error type only), then the decision. Nothing could be decided: 503 {"error": "no_decision"}.

NOTHING IS ECHOED OR LOGGED: no domain, brand, market, request id or evidence value; the service logs one line of
counts and reasons. `request_id` is checked for shape and kept nowhere.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StrictStr, ValidationError, field_validator

from routes import agent_auth
from routes.agent_auth import AgentContext, get_agent_context
from routes.dark_prefix import DarkPrefixMiddleware
from services.seller_admission import agent_admission

logger = logging.getLogger(__name__)

PREFIX = "/internal/sellers/v1"
LIVE_PATH = f"{PREFIX}/live-admission"
FULL_PATH = f"{PREFIX}/full-checks"
MODE_PATH = f"{PREFIX}/mode"
FLAG = agent_admission.SWITCH

#: A well-formed call is under 2 KB; anything near this is not one.
MAX_REQUEST_BYTES = 8192

_REQUEST_ID = r"^[A-Za-z0-9_.:-]{1,128}$"


def _require_enabled() -> None:
    if agent_admission.agent_mode() == agent_admission.MODE_OFF:
        raise HTTPException(status_code=404, detail="Not Found")


class SellerLiveAdmissionDarkMiddleware(DarkPrefixMiddleware):
    prefix = PREFIX
    enabled = staticmethod(lambda: agent_admission.agent_mode() != agent_admission.MODE_OFF)


# The switch comes FIRST, on the router, so with it off an anonymous caller gets the same 404 as the gateway and
# nothing shows that the surface exists. A route added here later inherits it.
router = APIRouter(prefix=PREFIX, tags=["internal-seller-admission"], dependencies=[Depends(_require_enabled)])


class DoorFactsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    store_answered: StrictBool
    currency: Optional[StrictStr] = Field(..., pattern=r"^[A-Za-z]{3}$")
    brand_listed: Optional[StrictBool]
    brand_in_stock: Optional[StrictBool]
    read_at: AwareDatetime


class _SellerBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: StrictStr = Field(..., pattern=_REQUEST_ID)
    market: StrictStr = Field(..., min_length=2, max_length=8)
    seller_host: StrictStr = Field(..., min_length=1, max_length=253)
    brand: StrictStr = Field(..., min_length=1, max_length=200)
    # Only 'report' can be required: nothing may ask to be answered by the writer. Left out, nothing is required; an
    # explicit null is malformed, so a caller that meant to require a mode is never answered without one.
    require_mode: Literal["report"] = None  # type: ignore[assignment]


class LiveAdmissionBody(_SellerBody):
    door_facts: DoorFactsBody


class FullCheckBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    found: Optional[StrictBool]
    source: StrictStr = Field(..., min_length=1, max_length=512)
    read_at: AwareDatetime

    @field_validator("source")
    @classmethod
    def _source_shape(cls, value: str) -> str:
        if not agent_admission.source_ok(value):
            raise ValueError("a token or an http(s) link with a lower-case host and no query, fragment or user info")
        return value


class FullChecksSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    legal_identity: FullCheckBody
    contact: FullCheckBody
    shipping_policy: FullCheckBody
    returns_policy: FullCheckBody


class FullChecksBody(_SellerBody):
    full_checks: FullChecksSet
    # The token /live-admission answered for this row's admission: a call without the matching one is refused (409).
    decision_token: StrictStr = Field(..., pattern=r"^[A-Za-z0-9_-]{43}$")


def _answer(status: int, content: Dict[str, Any]) -> JSONResponse:
    return JSONResponse(status_code=status, content=content)


def _invalid_fields(error: ValidationError) -> List[Dict[str, str]]:
    """The failing members' locations and error types: never their values."""
    return [
        # An unknown member's name is the caller's text: the location stops before it.
        {"loc": ".".join(str(part) for part in (err.get("loc") or ())[:-1 if err.get("type") == "extra_forbidden" else None]),
         "type": str(err.get("type") or "")}
        for err in error.errors(include_url=False, include_input=False, include_context=False)
    ]


class _TooLarge(Exception):
    pass


async def _read_capped(request: Request) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_REQUEST_BYTES:
            raise _TooLarge()
    return bytes(body)


async def _guarded_body(request: Request, model: type) -> Any:
    """The caller check, then the body: a JSONResponse to answer at once, or the validated body."""
    if not await agent_auth._is_service_caller(agent_auth.request_api_key(request)):
        return _answer(403, {"error": "service_caller_required"})
    declared = (request.headers.get("content-length") or "").strip()
    if re.fullmatch(r"[0-9]+", declared) and (len(declared) > 9 or int(declared) > MAX_REQUEST_BYTES):
        return _answer(413, {"error": "payload_too_large"})
    try:
        raw = await _read_capped(request)
    except _TooLarge:
        return _answer(413, {"error": "payload_too_large"})
    try:
        payload = json.loads(raw or b"")
    except (ValueError, RecursionError):
        return _answer(400, {"error": "invalid_body", "fields": []})
    try:
        return model.model_validate(payload)
    except ValidationError as error:
        return _answer(400, {"error": "invalid_body", "fields": _invalid_fields(error)})


async def _decide(body: _SellerBody, run) -> JSONResponse:
    mode = agent_admission.agent_mode()
    if mode == agent_admission.MODE_OFF:  # switched off since the dependency read it
        return _answer(404, {"detail": "Not Found"})
    if body.require_mode is not None and body.require_mode != mode:  # the same read the decision runs under
        return _answer(409, {"error": "mode_mismatch"})
    try:
        result = await run(mode)
    except agent_admission.TokenRefused:
        logger.warning("seller_agent_admission: full checks refused (decision token)")
        return _answer(409, {"error": "decision_token_mismatch"})
    except agent_admission.NoDecision as nothing:
        logger.warning("seller_agent_admission: no decision (%s)", nothing.reason)
        unattested = nothing.reason.startswith(agent_admission.RECORD_UNATTESTED)
        return _answer(503, {"error": agent_admission.RECORD_UNATTESTED if unattested else "no_decision"})
    except Exception as exc:  # noqa: BLE001 - never a value in the log: the exception's type only
        logger.error("seller_agent_admission: no decision (%s)", type(exc).__name__)
        return _answer(503, {"error": "no_decision"})
    return _answer(200, result)


@router.get("/mode")
async def admission_mode(request: Request, caller: AgentContext = Depends(get_agent_context)):
    if not await agent_auth._is_service_caller(agent_auth.request_api_key(request)):
        return _answer(403, {"error": "service_caller_required"})
    mode = agent_admission.agent_mode()
    if mode == agent_admission.MODE_OFF:
        return _answer(404, {"detail": "Not Found"})
    return _answer(200, {"mode": mode, "live_check_fail_action": agent_admission.LIVE_CHECK_FAIL_ACTION})


@router.post("/live-admission")
async def live_admission(request: Request, caller: AgentContext = Depends(get_agent_context)):
    body = await _guarded_body(request, LiveAdmissionBody)
    if isinstance(body, JSONResponse):
        return body
    facts = agent_admission.DoorFacts(
        store_answered=body.door_facts.store_answered,
        currency=body.door_facts.currency,
        brand_listed=body.door_facts.brand_listed,
        brand_in_stock=body.door_facts.brand_in_stock,
        read_at=body.door_facts.read_at,
    )
    return await _decide(body, lambda mode: agent_admission.run_live_admission(
        mode=mode, seller_host=body.seller_host, brand=body.brand, market=body.market, facts=facts))


@router.post("/full-checks")
async def full_checks(request: Request, caller: AgentContext = Depends(get_agent_context)):
    body = await _guarded_body(request, FullChecksBody)
    if isinstance(body, JSONResponse):
        return body
    checks = {
        name: agent_admission.FullCheckFact(found=item.found, source=item.source, read_at=item.read_at)
        for name, item in ((n, getattr(body.full_checks, n)) for n in agent_admission.FULL_CHECKS)
    }
    return await _decide(body, lambda mode: agent_admission.run_full_checks(
        mode=mode, seller_host=body.seller_host, brand=body.brand, market=body.market, checks=checks,
        decision_token=body.decision_token))

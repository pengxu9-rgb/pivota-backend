"""`POST /internal/identity/v1/judge`: the same-product judge the gateway calls during get_offers.

ADR-032 Amendment 1 items 1 and 9 and Amendment 2. The engine is services/identity_request_judge:
for each candidate against the anchor, the normaliser and every veto first (a vetoed pair makes no
model call), then a matcher and a sceptic on two different models, in parallel, under the
request's deadline. A pair whose listings are not both Shopify listings is never sent to a model
vendor (not_shown, reason `source_terms`).

ORDER: the caller's key (get_agent_context: 401 without a valid key), then the caller must be one
of Pivota's own services, the gateway (routes.agent_auth._is_service_caller, as
routes/agent_storefront_handoffs.py and the merchant-facts door read do: 403), then the switch,
then the body (413 / 400), then the model configuration (503), then the judge.

THE SWITCH. `IDENTITY_REQUEST_JUDGE` = off (default, and any unknown value) | shadow | on, read per
call. Off answers 404 {"error": "judge_off"} before the body is read. Shadow and on judge
identically and echo `mode`; what the gateway does with a shadow verdict is the gateway's.

Request:
    {"request_id": str, "market": "US", "deadline_ms": int, "anchor": Listing, "candidates": [Listing, 1..8]}
    Listing: {"source": "pivota_catalog" | "partner_input" | "shopify_global_catalog" | "shopify_door",
              "host": str, "url": str, "title": str, "variant_title": str|null, "brand": str|null,
              "price": number|null, "currency": str|null, "image_url": str|null, "gtin": str|null,
              "product_id": str|null, "variant_id": str|null}
    Every string is at most 2000 characters and must encode as UTF-8 (a lone surrogate is
    refused); market is two upper-case letters; an unknown member is refused; deadline_ms is a
    positive integer, capped at 2500 by the server. gtin, product_id, variant_id, source and
    market are validated and are not shown to the agents (the judge sees the citable fields only).

Response 200:
    {"judge_version", "models": {"matcher", "sceptic"}, "prompt_versions": {"matcher", "sceptic"},
     "mode": "shadow" | "on", "deadline_hit": bool,
     "results": [{"index", "verdict": "confirmed" | "likely" | "not_shown", "reasons": [str],
                  "fields": {brand, line, size, shade, form, price: agree|differ|unknown|not_applicable},
                  "grain": "variant" | "family", "elapsed_ms": int}]}
    `index` is the candidate's position in `candidates`.

Refusals (the app's error middleware wraps a 4xx/5xx body; the route's own content is `detail`):
    401 / 403 {"error": "service_caller_required"}
    404 {"error": "judge_off"}
    413 {"error": "payload_too_large"}
    400 {"error": "invalid_body", "fields": [{"loc", "type"}]}   (never the values)
    503 {"error": "judge_misconfigured"}   the two role models are equal or not Gemini ids

One structured log line per call (`identity_request_judge`): request id, mode, counts by verdict
and reason, model ids, per-stage elapsed ms and deadline_hit. Listing text, titles, URLs and prices
are never logged, echoed in an error or stored.
"""

from __future__ import annotations

import json
import math
import time
from typing import Any, Dict, List, Literal, Optional, Union

from typing_extensions import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import (AfterValidator, BaseModel, ConfigDict, Field, StrictFloat, StrictInt, StrictStr,
                      ValidationError, field_validator)

from routes import agent_auth
from routes.agent_auth import AgentContext, get_agent_context
from services import identity_request_judge as rj

PATH = "/internal/identity/v1/judge"
MAX_STRING = 2000
#: Nine listings of eleven strings each, at most 2000 characters, JSON-escaped up to six times.
MAX_REQUEST_BYTES = 1024 * 1024

router = APIRouter(prefix="/internal/identity/v1", tags=["internal-identity-judge"])

Source = Literal["pivota_catalog", "partner_input", "shopify_global_catalog", "shopify_door"]


def _utf8(v: Any) -> Any:
    """A string that UTF-8 can encode: a lone surrogate (JSON carries it, UTF-8 cannot) is refused."""
    if isinstance(v, str):
        try:
            v.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("string_unicode") from exc
    return v


#: A strict string (never a number or null coerced), at most MAX_STRING characters, UTF-8 encodable.
Text = Annotated[StrictStr, Field(max_length=MAX_STRING), AfterValidator(_utf8)]


class Listing(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: Source
    host: Text
    url: Text
    title: Text
    variant_title: Optional[Text] = None
    brand: Optional[Text] = None
    price: Optional[Union[StrictInt, StrictFloat]] = None
    currency: Optional[Text] = None
    image_url: Optional[Text] = None
    gtin: Optional[Text] = None
    product_id: Optional[Text] = None
    variant_id: Optional[Text] = None

    @field_validator("price")
    @classmethod
    def _finite(cls, v: Any) -> Any:
        if v is not None and not math.isfinite(float(v)):
            raise ValueError("not a finite number")
        return v


class JudgeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: Annotated[Text, Field(min_length=1)]
    market: Text = Field(pattern=r"^[A-Z]{2}$")
    deadline_ms: StrictInt = Field(ge=1)
    anchor: Listing
    candidates: List[Listing] = Field(min_length=1, max_length=rj.MAX_CANDIDATES)


def listing_view(listing: Listing) -> Dict[str, Any]:
    """A listing as identity_live_judge reads one side: only the fields it knows."""
    return {"host": listing.host, "url": listing.url, "title": listing.title,
            "variant_title": listing.variant_title, "brand": listing.brand, "price": listing.price,
            "currency": listing.currency, "image_url": listing.image_url}


def pair_views(body: JudgeBody) -> List[Dict[str, Any]]:
    anchor = listing_view(body.anchor)
    return [{"pair_id": f"{body.request_id}#{i}", "a": anchor, "b": listing_view(c)}
            for i, c in enumerate(body.candidates)]


def _answer(status: int, content: Dict[str, Any]) -> JSONResponse:
    return JSONResponse(status_code=status, content=content)


def _invalid_fields(error: ValidationError) -> List[Dict[str, str]]:
    """The failing members' locations and error types: never their values."""
    return [{"loc": ".".join(str(p) for p in err.get("loc") or ()), "type": str(err.get("type") or "")}
            for err in error.errors(include_url=False, include_input=False, include_context=False)]


class _TooLarge(Exception):
    pass


async def _read_capped(request: Request) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_REQUEST_BYTES:
            raise _TooLarge()
    return bytes(body)


def _make_judge() -> rj.RequestJudge:
    """The judge as configured (raises JudgeMisconfigured). Tests replace it with fake agents."""
    return rj.RequestJudge.from_env()


@router.post("/judge")
async def judge(request: Request, caller: AgentContext = Depends(get_agent_context)):
    if not await agent_auth._is_service_caller(agent_auth.request_api_key(request)):
        return _answer(403, {"error": "service_caller_required"})
    mode = rj.mode()
    if mode == "off":
        return _answer(404, {"error": "judge_off"})

    started = time.monotonic()
    declared = (request.headers.get("content-length") or "").strip()
    if declared.isdigit() and int(declared) > MAX_REQUEST_BYTES:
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
        body = JudgeBody.model_validate(payload)
    except ValidationError as error:
        return _answer(400, {"error": "invalid_body", "fields": _invalid_fields(error)})
    parsed = time.monotonic()

    try:
        judge_ = _make_judge()
    except rj.JudgeMisconfigured:
        return _answer(503, {"error": "judge_misconfigured"})

    run = await judge_.run(pair_views(body), deadline_ms=body.deadline_ms)
    stages = {"parse_ms": int(round((parsed - started) * 1000)), **run["stages_ms"]}
    rj.log_call(request_id=body.request_id, mode_=mode, run=run, models=judge_.models, stages_ms=stages)
    return {
        "judge_version": rj.JUDGE_VERSION,
        "models": dict(judge_.models),
        "prompt_versions": dict(judge_.prompt_versions),
        "mode": mode,
        "deadline_hit": run["deadline_hit"],
        "results": run["results"],
    }

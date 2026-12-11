"""`POST /internal/identity/v1/judge`: the same-product judge the gateway calls during get_offers.

ADR-032 Amendment 1 items 1 and 9 and Amendment 2. The engine is services/identity_request_judge:
for each candidate against the anchor, the normaliser and every veto first (a vetoed pair makes no
model call), then a matcher and a sceptic on two different models, in parallel, under the
request's deadline. A listing declared `partner_input` is sent as product text only (brand, title,
variant title; owner 2026-11-29) and only as the anchor, against a candidate that reads as a Shopify
listing; any other pair needs both listings to read as Shopify listings. Anything else is never
sent to a model vendor (not_shown, reason `source_terms`). No image is
read yet, so nothing is `confirmed` on this path: a confirmed pair is capped at `likely` with reason
`unknown:image` (Amendment 1 items 1 and 2).

THE DEADLINE STARTS AT HANDLER ENTRY. The first dependency (_started_at) takes a monotonic time
before the caller's key is checked, so auth and parsing count against the client's deadline_ms
(capped at 2500 ms unless IDENTITY_REQUEST_JUDGE_MAX_DEADLINE_MS sets another cap, at most 15000 ms; less a
50 ms margin for the response).

ORDER: the caller's key (get_agent_context: 401 without a valid key), then the caller must be one
of Pivota's own services, the gateway (routes.agent_auth._is_service_caller, as
routes/agent_storefront_handoffs.py and the merchant-facts door read do: 403), then the switch,
then the body (413 / 400), then the model configuration (503), then the judge.

THE SWITCH. `IDENTITY_REQUEST_JUDGE` = off (default, and any unknown value) | shadow | on, read per
call. Off answers 404 {"error": "judge_off"} before the body is read. Shadow and on judge
identically and echo `mode`; what the gateway does with a shadow verdict is the gateway's. `on`
holds only while `IDENTITY_LANE_INTAKE` is on (Amendment 1 item 9), and is HELD as shadow in code
(identity_request_judge.REQUEST_JUDGE_ON_PERMITTED = False) until the write-back (item 7) and the M11
fix-first items (item 8) exist; held, the call runs and echoes as shadow, with one warning per
process. With the switch off, a caller still passes get_agent_context first (a quota count and an
update_agent_stats write) before the 403 or the 404.

Request:
    {"request_id": str ([A-Za-z0-9_.:-]{1,128}), "market": "US", "deadline_ms": int, "anchor": Listing, "candidates": [Listing, 1..8]}
    Listing: {"source": "pivota_catalog" | "partner_input" | "shopify_global_catalog" | "shopify_door",
              "host": str, "url": str, "title": str, "variant_title": str|null, "brand": str|null,
              "price": number|null, "currency": str|null, "image_url": str|null, "gtin": str|null,
              "product_id": str|null, "variant_id": str|null}
    host and url may be absent or null on a `partner_input` listing, and only there.
    The body is strict UTF-8 JSON with no duplicate key. Every string is at most 2000 characters
    and must encode as UTF-8 (a lone surrogate is refused); market is two upper-case letters; an
    unknown member is refused; deadline_ms is a positive integer, capped by the server (2500, or IDENTITY_REQUEST_JUDGE_MAX_DEADLINE_MS up to 15000). gtin, product_id, variant_id, source and
    market are validated and are not shown to the agents (the judge sees the citable fields only).

Response 200:
    {"judge_version", "models": {"matcher", "sceptic"}, "prompt_versions": {"matcher", "sceptic"},
     "mode": "shadow" | "on", "deadline_hit": bool,
     "results": [{"index", "verdict": "confirmed" | "likely" | "not_shown", "reasons": [str],
                  "fields": {brand, line, size, shade, form, price: agree|differ|unknown|not_applicable},
                  "grain": "variant" | "family", "view_version": "ts1" | "pa2", "elapsed_ms": int}]}
    `index` is the candidate's position in `candidates`. `view_version` names the prompt view: ts1
    is the truth set's shape (the offline prompt byte for byte), pa2 a `partner_input` anchor sent
    as product text only with the partner notice and its product-line rule (services/identity_request_judge). The log line
    counts `partner_anchor_pairs` and never carries partner text.

Refusals (the app's error middleware wraps a 4xx/5xx body; the route's own content is `detail`):
    401 / 403 {"error": "service_caller_required"}
    404 {"error": "judge_off"}
    413 {"error": "payload_too_large"}
    400 {"error": "invalid_body", "fields": [{"loc", "type"}]}   (never the values; each loc segment
        is capped at 64 characters and an unknown member's name is reported as `<extra>`)
    503 {"error": "judge_misconfigured"}   the two role models are equal or not Gemini ids

One structured log line per call (`identity_request_judge`): request id, mode, counts by verdict
and reason, model ids, per-stage elapsed ms and deadline_hit. Listing text, titles, URLs and prices
are never logged, echoed in an error or stored.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from typing import Any, Dict, List, Literal, Mapping, Optional, Union

from typing_extensions import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import (AfterValidator, BaseModel, ConfigDict, Field, StrictFloat, StrictInt, StrictStr,
                      ValidationError, field_validator, model_validator)

from routes import agent_auth
from routes.agent_auth import AgentContext, get_agent_context
from services import identity_request_judge as rj

logger = logging.getLogger(__name__)

PATH = "/internal/identity/v1/judge"
MAX_STRING = 2000
#: Nine listings of eleven strings each, at most 2000 characters, JSON-escaped up to six times.
MAX_REQUEST_BYTES = 1024 * 1024
MAX_LOC_SEGMENT = 64
REQUEST_ID_PATTERN = r"^[A-Za-z0-9_.:-]{1,128}$"  # middleware/synthetic_call._BODY_ID_RE
PLATFORM_LOOKUP_TIMEOUT = "platform_lookup_timeout"
#: The client-side bound on the platform read waits this much past the server's statement_timeout,
#: so the server's cancel normally lands first; inside rj.DEADLINE_MARGIN_MS.
CLIENT_LOOKUP_GRACE_S = 0.03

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
    # A `partner_input` listing is a partner's own line: it may have no host and no link (its model view is the
    # allow-list only, so neither would reach a prompt). Every other listing names both.
    host: Optional[Text] = None
    url: Optional[Text] = None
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

    @model_validator(mode="after")
    def _host_and_url(self) -> "Listing":
        if self.source != "partner_input" and (self.host is None or self.url is None):
            raise ValueError("host and url are required unless the listing is partner_input")
        return self


class JudgeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: Annotated[StrictStr, Field(pattern=REQUEST_ID_PATTERN)]
    market: Text = Field(pattern=r"^[A-Z]{2}$")
    deadline_ms: StrictInt = Field(ge=1)
    anchor: Listing
    candidates: List[Listing] = Field(min_length=1, max_length=rj.MAX_CANDIDATES)


def catalog_product_ids(body: JudgeBody) -> List[str]:
    """The product ids of the pivota_catalog listings: the only ones whose platform is looked up."""
    return [x.product_id for x in [body.anchor, *body.candidates]
            if x.source == "pivota_catalog" and x.product_id]


def _stored(listing: Listing, platforms: Mapping[str, str], failed: bool) -> Optional[str]:
    if listing.source != "pivota_catalog" or not listing.product_id:
        return None
    if failed:
        return rj.STORED_LOOKUP_FAILED
    return platforms.get(listing.product_id)


def pair_views(body: JudgeBody, platforms: Optional[Mapping[str, str]] = None, *,
               lookup_failed: bool = False) -> List[Dict[str, Any]]:
    """One view per candidate, built as the truth set builds one (rj.request_view), with the two
    declared sources and the stored platforms of pivota_catalog sides beside it."""
    platforms = platforms or {}
    anchor = body.anchor.model_dump()
    a_stored = _stored(body.anchor, platforms, lookup_failed)
    # A partner's line is its three text fields (the owner's grant): a gtin it sends is never read, not even by the rules.
    a_gtin = body.anchor.gtin if body.anchor.source != "partner_input" else None
    return [rj.request_view(f"{body.request_id}#{i}", anchor, c.model_dump(),
                            sources={"a": body.anchor.source, "b": c.source},
                            platforms={"a": a_stored, "b": _stored(c, platforms, lookup_failed)},
                            gtins={"a": a_gtin, "b": c.gtin if c.source != "partner_input" else None})
            for i, c in enumerate(body.candidates)]


def _answer(status: int, content: Dict[str, Any]) -> JSONResponse:
    return JSONResponse(status_code=status, content=content)


def _invalid_fields(error: ValidationError) -> List[Dict[str, str]]:
    """The failing members' locations and error types: never their values. An unknown member's name
    is the caller's text, so it is reported as `<extra>`; every segment is capped."""
    out = []
    for err in error.errors(include_url=False, include_input=False, include_context=False):
        loc = [str(p)[:MAX_LOC_SEGMENT] for p in err.get("loc") or ()]
        typ = str(err.get("type") or "")
        if typ == "extra_forbidden" and loc:
            loc[-1] = "<extra>"
        out.append({"loc": ".".join(loc), "type": typ[:MAX_LOC_SEGMENT]})
    return out


def _no_duplicate_keys(pairs: List[Any]) -> Dict[str, Any]:
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key")
    return dict(pairs)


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


def _started_at() -> float:
    """The handler's first dependency: the monotonic time the deadline counts from."""
    return time.monotonic()


@router.post("/judge")
async def judge(request: Request, started: float = Depends(_started_at),
                caller: AgentContext = Depends(get_agent_context)):
    if not await agent_auth._is_service_caller(agent_auth.request_api_key(request)):
        return _answer(403, {"error": "service_caller_required"})
    mode = rj.mode()
    if mode == "off":
        return _answer(404, {"error": "judge_off"})

    declared = (request.headers.get("content-length") or "").strip()
    if declared.isdigit() and int(declared) > MAX_REQUEST_BYTES:
        return _answer(413, {"error": "payload_too_large"})
    try:
        raw = await _read_capped(request)
    except _TooLarge:
        return _answer(413, {"error": "payload_too_large"})
    try:
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
    except (ValueError, RecursionError):  # UnicodeDecodeError and a duplicate key are ValueErrors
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

    # the backend's own record of each pivota_catalog listing's platform: one batched read, none at
    # all when no such listing carries a product id (shopify_door and shopify_global_catalog never)
    # The read runs inside the request's deadline (less the response margin). Postgres bounds it
    # itself (SET LOCAL statement_timeout sized to the time left, in lookup_stored_platforms), so the
    # statement stops on the server and its connection returns usable; the client wait_for, a little
    # later (still inside the response margin), is only the last resort. Out of time, or a read
    # slower than the time left, is a failed lookup and those sides are refused.
    deadline = rj.deadline_at(started, body.deadline_ms)
    ids = catalog_product_ids(body)
    platforms: Dict[str, str] = {}
    lookup_failed = False
    lookup = "none"
    if ids:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            lookup_failed, lookup = True, PLATFORM_LOOKUP_TIMEOUT
        else:
            try:
                platforms = await asyncio.wait_for(rj.lookup_stored_platforms(ids, deadline=deadline),
                                                   timeout=remaining + CLIENT_LOOKUP_GRACE_S)
                lookup = "ok"
            except (asyncio.TimeoutError, rj.PlatformLookupTimeout):
                lookup_failed, lookup = True, PLATFORM_LOOKUP_TIMEOUT
            except Exception as exc:  # noqa: BLE001 -- those sides are refused, never guessed
                lookup_failed, lookup = True, "platform_lookup_failed"
                logger.warning(f"{rj.LOG_EVENT}: platform lookup failed: {type(exc).__name__}")
        if lookup == PLATFORM_LOOKUP_TIMEOUT:
            logger.warning(f"{rj.LOG_EVENT}: {PLATFORM_LOOKUP_TIMEOUT}")
    looked_up = time.monotonic()
    run = await judge_.run(pair_views(body, platforms, lookup_failed=lookup_failed), deadline=deadline)
    run = {**run, "platform_lookup": lookup}
    stages = {"parse_ms": int(round((parsed - started) * 1000)),
              "platform_lookup_ms": int(round((looked_up - parsed) * 1000)), **run["stages_ms"]}
    rj.log_call(request_id=body.request_id, mode_=mode, run=run, models=judge_.models, stages_ms=stages,
                thinking=getattr(judge_, "thinking", None))
    return {
        "judge_version": rj.JUDGE_VERSION,
        "models": dict(judge_.models),
        "prompt_versions": dict(judge_.prompt_versions),
        "mode": mode,
        "deadline_hit": run["deadline_hit"],
        "results": run["results"],
        **({"rules_first": run["rules_first"]} if "rules_first" in run else {}),
        **({"grounding_floor": run["grounding_floor"]} if "grounding_floor" in run else {}),
    }

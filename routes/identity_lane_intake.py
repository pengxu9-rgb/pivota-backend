"""`/internal/identity/v1/lane-intake` and `/lane-pointers`: the write-back of live get_offers.

ADR-032 Amendment 1 item 7 (a decision made in a request is an M7 membership), M8 (pointers), and
ADR-031 Amendment 1 item 3 (after the answer: from a DOOR we keep the pointer, our verdict, which
fields agreed and a fingerprint of the inputs; from a PLATFORM CATALOG nothing until open dependency 1
is answered in writing). The store is db/identity_lane_memberships (migration 305), its own table: no
seed, offer or catalog product row is written (ADR-033 Amendment 2 item 5), and no existing reader
(the catalog arm, the group lane, the autogrouper) reads it.

  POST /internal/identity/v1/lane-intake    the judged pairs of one get_offers answer (at most 8)
  POST /internal/identity/v1/lane-pointers  the active door pointers for one anchor in one market

THE SWITCH, `IDENTITY_LANE_INTAKE` (off | shadow | on, read per call; anything else is off):
  * off (the default): both paths answer 404 `not_available` before anything else runs: no
    authentication, no body read, nothing touched.
  * shadow: the intake validates the body and classifies every pair, logs the counts, and writes
    nothing (it sends no statement at all). The pointer read runs and logs its count, and answers NO
    pointers (`would_return` says how many): shadow never changes what the gateway serves.
  * on: the intake writes; the pointer read answers the pointers.

ORDER: the switch (404), the caller's key (get_agent_context: 401), one of Pivota's own services
(routes.agent_auth._is_service_caller, as be#2969's door-read route: 403), the body (413 over its cap,
read as a stream that stops at the cap; 400 on anything malformed or unknown, as a whole).

PER PAIR, IN THIS ORDER:
  * `source` = `shopify_global_catalog`: refused, `catalog_not_kept`, counted. Nothing from the
    catalog is kept, not even its pointer.
  * a seller domain that is not a bare registrable domain in its normal form: `seller_domain_refused`.
    It is never repaired (a repaired key could land on another seller's row).
  * the same model as matcher and sceptic: `one_model` (Amendment 1 item 1 needs two different models).
  * otherwise the store's write rules (db/identity_lane_memberships): a not_shown pair only reverts
    an existing row; a reverted row is re-activated only on a changed fingerprint or judge version.

NO TEXT. The body schema has no member that can carry a title, URL, image, price or description, and
an unknown member anywhere is refused (400). Ids are digits (a Shopify gid is accepted and kept as its
bare number), names and versions are short tokens, fingerprints are sha256 hex.

ONE LOG LINE PER CALL (`identity_lane_intake`, `identity_lane_pointers`): the mode and counts only,
never a domain, an id, the anchor or the request id. A refusal names the failing member's location and
error type, never its value.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError, field_validator, model_validator

from db import identity_lane_memberships as store
from jobs import merchant_protocol_profile_census as census
from routes import agent_auth
from routes.agent_auth import AgentContext, get_agent_context
from services.identity_live_judge import FIELDS as JUDGE_FIELDS
from services.seller_identity import _plausible_registrable, etld1

logger = logging.getLogger(__name__)

FLAG = "IDENTITY_LANE_INTAKE"
MODES = ("off", "shadow", "on")
PREFIX = "/internal/identity/v1"
INTAKE_PATH = f"{PREFIX}/lane-intake"
POINTERS_PATH = f"{PREFIX}/lane-pointers"

MAX_PAIRS = 8
#: The whole request: eight pairs of keys and tokens fit in a few KB.
MAX_REQUEST_BYTES = 32 * 1024

DOOR = "shopify_door"
CATALOG = "shopify_global_catalog"

# Per-pair refusals, before the store.
CATALOG_NOT_KEPT = "catalog_not_kept"
SELLER_DOMAIN_REFUSED = "seller_domain_refused"
ONE_MODEL = "one_model"
# Shadow's classification (no statement is sent).
WOULD_KEEP = "would_keep"
WOULD_REVERT = "would_revert_if_present"


def intake_mode() -> str:
    """`IDENTITY_LANE_INTAKE`, read per call. Anything but `shadow` or `on` is off."""
    raw = str(os.getenv(FLAG) or "").strip().lower()
    return raw if raw in MODES else "off"


def _dark_unless_enabled() -> None:
    """Runs before every other dependency: off is one 404 for every request, whoever sends it."""
    if intake_mode() == "off":
        raise HTTPException(status_code=404, detail={"error": "not_available"})


router = APIRouter(prefix=PREFIX, tags=["identity-lane-intake"], dependencies=[Depends(_dark_unless_enabled)])


def _anchored(pattern: str) -> str:
    return f"^(?:{pattern})$"


_SHA256 = _anchored(r"[0-9a-f]{64}")
_TOKEN = _anchored(r"[a-z0-9][a-z0-9._-]{0,63}")
_PROMPT = _anchored(r"[a-z0-9][a-z0-9._-]{0,31}")
_PRODUCT_KEY = _anchored(r"[A-Za-z0-9][A-Za-z0-9_.:/@+-]{0,254}")
_MARKET = _anchored(r"[A-Z]{2}")
_REQUEST_ID = _anchored(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_PRODUCT_ID = _anchored(r"[0-9]{1,20}|gid://shopify/Product/[0-9]{1,20}")
_VARIANT_ID = _anchored(r"[0-9]{1,20}|gid://shopify/ProductVariant/[0-9]{1,20}")


def _bare_id(value: str) -> str:
    """A Shopify gid's number; a bare id as it is."""
    return value.rsplit("/", 1)[-1]


class Anchor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_key: Optional[StrictStr] = Field(default=None, pattern=_PRODUCT_KEY)
    partner_anchor_fingerprint: Optional[StrictStr] = Field(default=None, pattern=_SHA256)

    @model_validator(mode="after")
    def _exactly_one(self) -> "Anchor":
        if (self.product_key is None) == (self.partner_anchor_fingerprint is None):
            raise ValueError("exactly one of product_key and partner_anchor_fingerprint")
        return self

    def kind_and_key(self) -> tuple:
        if self.product_key is not None:
            return "product_key", self.product_key
        return "partner_anchor", self.partner_anchor_fingerprint


class Roles(BaseModel):
    model_config = ConfigDict(extra="forbid")

    matcher: StrictStr = Field(pattern=_TOKEN)
    sceptic: StrictStr = Field(pattern=_TOKEN)


class PromptVersions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    matcher: StrictStr = Field(pattern=_PROMPT)
    sceptic: StrictStr = Field(pattern=_PROMPT)


class JudgedPair(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: Literal["shopify_door", "shopify_global_catalog"]
    seller_domain: StrictStr = Field(min_length=1, max_length=253)
    store_product_id: StrictStr = Field(pattern=_PRODUCT_ID)
    store_variant_id: StrictStr = Field(pattern=_VARIANT_ID)
    verdict: Literal["confirmed", "likely", "not_shown"]
    grain: Optional[Literal["variant", "family"]] = None
    fields: List[Literal[JUDGE_FIELDS]] = Field(default_factory=list, max_length=len(JUDGE_FIELDS))  # type: ignore[valid-type]
    judge_version: StrictStr = Field(pattern=_anchored(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}"))
    models: Roles
    prompt_versions: PromptVersions
    input_fingerprint: StrictStr = Field(pattern=_SHA256)

    @field_validator("fields")
    @classmethod
    def _no_repeats(cls, value: List[str]) -> List[str]:
        if len(set(value)) != len(value):
            raise ValueError("a field is named twice")
        return value

    @model_validator(mode="after")
    def _kept_verdict_has_a_grain(self) -> "JudgedPair":
        if self.verdict != "not_shown" and self.grain is None:
            raise ValueError("a confirmed or likely pair needs its grain")
        return self


class IntakeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: StrictStr = Field(pattern=_REQUEST_ID)
    market: StrictStr = Field(pattern=_MARKET)
    anchor: Anchor
    pairs: List[JudgedPair] = Field(min_length=1, max_length=MAX_PAIRS)


class PointersBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    market: StrictStr = Field(pattern=_MARKET)
    anchor: Anchor


def _answer(status: int, content: Dict[str, Any]) -> JSONResponse:
    return JSONResponse(status_code=status, content=content)


def _invalid_fields(error: ValidationError) -> List[Dict[str, str]]:
    """The failing members' locations and error types: never their values."""
    return [
        {"loc": ".".join(str(part) for part in err.get("loc") or ()), "type": str(err.get("type") or "")}
        for err in error.errors(include_url=False, include_input=False, include_context=False)
    ]


class _TooLarge(Exception):
    pass


async def _read_capped(request: Request) -> bytes:
    declared = (request.headers.get("content-length") or "").strip()
    if declared.isdigit() and int(declared) > MAX_REQUEST_BYTES:
        raise _TooLarge()
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_REQUEST_BYTES:
            raise _TooLarge()
    return bytes(body)


async def _caller_and_body(request: Request, model: type) -> Any:
    """The service-caller check, then the capped, strict body. A JSONResponse on refusal."""
    if not await agent_auth._is_service_caller(agent_auth.request_api_key(request)):
        return _answer(403, {"error": "service_caller_required"})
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


def registrable_seller_domain(raw: str) -> Optional[str]:
    """`raw` itself when it is a bare public hostname in its normal form (lower case, no `www.`, no
    scheme, path or port) AND its own registrable domain; else None. Never repairs."""
    normal = census.normalize_domain(raw)
    if normal is None or normal != raw:
        return None
    if etld1(normal) != normal or not _plausible_registrable(normal):
        return None
    return normal


def _door_pair(body: IntakeBody, pair: JudgedPair, seller_domain: str) -> store.Pair:
    kind, key = body.anchor.kind_and_key()
    return store.Pair(
        anchor_kind=kind,
        anchor_key=key,
        seller_domain=seller_domain,
        store_product_id=_bare_id(pair.store_product_id),
        store_variant_id=_bare_id(pair.store_variant_id),
        market=body.market,
        verdict=pair.verdict,
        grain=pair.grain,
        fields_agreed=tuple(f for f in JUDGE_FIELDS if f in set(pair.fields)),
        judge_version=pair.judge_version,
        matcher_model=pair.models.matcher,
        sceptic_model=pair.models.sceptic,
        matcher_prompt_version=pair.prompt_versions.matcher,
        sceptic_prompt_version=pair.prompt_versions.sceptic,
        input_fingerprint=pair.input_fingerprint,
    )


def _refusal(pair: JudgedPair) -> Optional[str]:
    """The per-pair refusal that comes before the store, or None."""
    if pair.source == CATALOG:
        return CATALOG_NOT_KEPT  # nothing from the platform catalog is kept (ADR-031 D1, open dependency 1)
    if registrable_seller_domain(pair.seller_domain) is None:
        return SELLER_DOMAIN_REFUSED
    if pair.models.matcher == pair.models.sceptic:
        return ONE_MODEL
    return None


_KEPT = (store.INSERTED, store.UPDATED, store.REACTIVATED)


@router.post("/lane-intake")
async def lane_intake(request: Request, caller: AgentContext = Depends(get_agent_context)):
    body = await _caller_and_body(request, IntakeBody)
    if isinstance(body, JSONResponse):
        return body
    mode = intake_mode()
    outcomes: List[str] = []
    for pair in body.pairs:
        refused = _refusal(pair)
        if refused is not None:
            outcomes.append(refused)
        elif mode != "on":
            outcomes.append(WOULD_REVERT if pair.verdict == store.NOT_SHOWN else WOULD_KEEP)
        else:
            outcomes.append(await store.record_pair(_door_pair(body, pair, pair.seller_domain)))
    counts: Dict[str, int] = {}
    for outcome in outcomes:
        counts[outcome] = counts.get(outcome, 0) + 1
    kept = sum(counts.get(o, 0) for o in _KEPT)
    logger.info(
        "identity_lane_intake mode=%s pairs=%d kept=%d %s",
        mode, len(outcomes), kept, " ".join(f"{k}={v}" for k, v in sorted(counts.items())),
    )
    return _answer(200, {
        "mode": mode,
        "written": mode == "on" and kept + counts.get(store.REVERTED_OUTCOME, 0) > 0,
        "counts": dict(sorted(counts.items())),
        "pairs": [{"index": i, "outcome": o} for i, o in enumerate(outcomes)],
    })


@router.post("/lane-pointers")
async def lane_pointers(request: Request, caller: AgentContext = Depends(get_agent_context)):
    body = await _caller_and_body(request, PointersBody)
    if isinstance(body, JSONResponse):
        return body
    mode = intake_mode()
    kind, key = body.anchor.kind_and_key()
    pointers = await store.read_pointers(kind, key, body.market, limit=store.MAX_POINTERS)
    if pointers is None:
        logger.info("identity_lane_pointers mode=%s read=false pointers=0", mode)
        return _answer(503, {"error": "store_unavailable"})
    logger.info("identity_lane_pointers mode=%s read=true pointers=%d", mode, len(pointers))
    if mode != "on":
        return _answer(200, {"mode": mode, "pointers": [], "would_return": len(pointers)})
    # Pointers only. Price and stock are re-read live from each door by the gateway; never claimed here.
    return _answer(200, {"mode": mode, "pointers": pointers})

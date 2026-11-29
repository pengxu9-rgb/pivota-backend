"""`/internal/identity/v1/lane-intake` and `/lane-pointers`: the write-back of live get_offers.

ADR-032 Amendment 1 item 7 (a decision made in a request is an M7 membership), M8 (pointers), and
ADR-031 Amendment 1 item 3 (after the answer: from a DOOR we keep the pointer, our verdict, which
fields agreed and a fingerprint of the inputs; from a PLATFORM CATALOG nothing until open dependency 1
is answered in writing). The store is db/identity_lane_memberships (migration 305), its own table: no
seed, offer or catalog product row is written (ADR-033 Amendment 2 item 5), and no existing reader
(the catalog arm, the group lane, the autogrouper) reads it.

  POST /internal/identity/v1/lane-intake    the judged pairs of one get_offers answer (at most 8)
  POST /internal/identity/v1/lane-pointers  for one anchor in one market: the active door pointers, and
                                            the reverted pairs (`blocked`, ids only) not to judge again

THE CONTRACT WITH THE GATEWAY:
  * lane-intake is called only AFTER the get_offers answer has been sent. It is never on the answer's
    path, and its result changes nothing in that answer.
  * a 503 from lane-pointers means "no pointers": the gateway never fails get_offers on it, and judges
    what its live search returns as if nothing were stored. Any other non-200 means the same.
  * price and stock are always re-read live from each door; neither endpoint ever claims them.

THE SWITCH, `IDENTITY_LANE_INTAKE` (off | shadow | on, read per call; anything else is off):
  * off (the default): both paths answer 404 `not_available` before anything else runs: no
    authentication, no body read, nothing touched.
  * shadow: the intake validates the body and classifies every pair, logs the counts, and writes
    nothing (it sends no statement at all). The pointer read runs and logs its counts, and answers NO
    pointers and NO blocked pairs (`would_return` / `would_block` say how many): shadow never changes
    what the gateway serves or judges.
  * on: the intake writes; the pointer read answers the pointers and the blocked pairs.

THE SUB-SWITCH, `IDENTITY_LANE_INTAKE_CATALOG_FOUND` (off | on, read per call; anything else is off).
A door pair whose seller the platform CATALOG found (`found_by` = `catalog`) is refused,
`catalog_found_not_kept`, while it is off. It WAITS FOR ADR-031 OPEN DEPENDENCY 1 (the catalog
operator's written yes) to be recorded in the ADR; until then it stays off. `door_search` pairs are
unaffected.

ORDER: the switch (404), the caller's key (get_agent_context: 401), one of Pivota's own services
(routes.agent_auth._is_service_caller, as be#2969's door-read route: 403), the body (413 over its cap,
read as a stream that stops at the cap; 400 on anything malformed or unknown, as a whole).

PER PAIR, IN THIS ORDER:
  * `source` = `shopify_global_catalog`: refused, `catalog_not_kept`, counted. Nothing from the
    catalog is kept, not even its pointer.
  * `found_by` = `catalog` while the sub-switch is off: refused, `catalog_found_not_kept`, counted.
  * a seller domain that is not a bare registrable domain in its normal form: `seller_domain_refused`.
    It is never repaired (a repaired key could land on another seller's row).
  * the same model as matcher and sceptic: `one_model` (Amendment 1 item 1 needs two different models).
  * otherwise the store's write rules (db/identity_lane_memberships). A not_shown pair carries its
    `not_shown_reason`: `veto` reverts an active row or keeps a row born reverted; `disagreed` reverts
    an active row only; `not_run` (deadline, agent error, source terms) writes nothing,
    `not_run_kept`. A reverted row is re-activated only when the input fingerprint differs from the one
    that reverted it AND one of the five versions does (ADR-032 Amendment 1 item 6).

NO TEXT. The body schema has no member that can carry a title, URL, image, price or description, and
an unknown member anywhere is refused (400). Ids are digits (a Shopify gid is accepted and kept as its
bare number), names and versions are short tokens, fingerprints are sha256 hex, and a product key is
one of the shapes we mint (`prod::`, `ext:`, `sig_`), never a URL, a path or anything with whitespace.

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
#: Waits for ADR-031 open dependency 1 (the catalog operator's written yes) to be recorded in the ADR.
CATALOG_FOUND_FLAG = "IDENTITY_LANE_INTAKE_CATALOG_FOUND"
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
CATALOG_FOUND_NOT_KEPT = "catalog_found_not_kept"
SELLER_DOMAIN_REFUSED = "seller_domain_refused"
ONE_MODEL = "one_model"
# Shadow's classification (no statement is sent).
WOULD_KEEP = "would_keep"
WOULD_REVERT = "would_revert_if_present"
WOULD_VETO = "would_revert_or_keep_veto"


def intake_mode() -> str:
    """`IDENTITY_LANE_INTAKE`, read per call. Anything but `shadow` or `on` is off."""
    raw = str(os.getenv(FLAG) or "").strip().lower()
    return raw if raw in MODES else "off"


def catalog_found_enabled() -> bool:
    """`IDENTITY_LANE_INTAKE_CATALOG_FOUND`, read per call. Only `on` is on. Stays off until ADR-031 open
    dependency 1 is recorded as answered in the ADR."""
    return str(os.getenv(CATALOG_FOUND_FLAG) or "").strip().lower() == "on"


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
#: The shapes we mint (docs/IDENTITY_REFERENCE.md section 2): `prod::{merchant}::{platform}::{source id}`
#: (services/catalog_sync_service.make_catalog_product_key), `ext:{slug}::{hash}`
#: (services/catalog_enrichment_agent/ingestion.derive_product_key) and `sig_<32 hex>`
#: (make_pivota_signature_id). No `/`, so no URL or path, and no whitespace.
_PRODUCT_KEY = _anchored(r"prod::[A-Za-z0-9_.:@+-]{1,249}|ext:[A-Za-z0-9_.:@+-]{1,251}|sig_[0-9a-f]{32}")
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
    found_by: Literal["door_search", "catalog"]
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
    not_shown_reason: Optional[Literal["veto", "disagreed", "not_run"]] = None

    @field_validator("fields")
    @classmethod
    def _no_repeats(cls, value: List[str]) -> List[str]:
        if len(set(value)) != len(value):
            raise ValueError("a field is named twice")
        return value

    @model_validator(mode="after")
    def _verdict_shape(self) -> "JudgedPair":
        if self.verdict == "not_shown":
            if self.not_shown_reason is None:
                raise ValueError("a not_shown pair needs its not_shown_reason")
        else:
            if self.grain is None:
                raise ValueError("a confirmed or likely pair needs its grain")
            if self.not_shown_reason is not None:
                raise ValueError("only a not_shown pair carries a not_shown_reason")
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
        found_by=pair.found_by,
        verdict=pair.verdict,
        grain=pair.grain,
        fields_agreed=tuple(f for f in JUDGE_FIELDS if f in set(pair.fields)),
        judge_version=pair.judge_version,
        matcher_model=pair.models.matcher,
        sceptic_model=pair.models.sceptic,
        matcher_prompt_version=pair.prompt_versions.matcher,
        sceptic_prompt_version=pair.prompt_versions.sceptic,
        input_fingerprint=pair.input_fingerprint,
        not_shown_reason=pair.not_shown_reason,
    )


def _refusal(pair: JudgedPair) -> Optional[str]:
    """The per-pair refusal that comes before the store, or None."""
    if pair.source == CATALOG:
        return CATALOG_NOT_KEPT  # nothing from the platform catalog is kept (ADR-031 D1, open dependency 1)
    if pair.found_by == "catalog" and not catalog_found_enabled():
        return CATALOG_FOUND_NOT_KEPT  # waits for ADR-031 open dependency 1 to be recorded in the ADR
    if registrable_seller_domain(pair.seller_domain) is None:
        return SELLER_DOMAIN_REFUSED
    if pair.models.matcher == pair.models.sceptic:
        return ONE_MODEL
    return None


_KEPT = (store.INSERTED, store.UPDATED, store.REACTIVATED)
_WRITTEN = _KEPT + (store.REVERTED_OUTCOME, store.INSERTED_REVERTED)


def _shadow_outcome(pair: JudgedPair) -> str:
    """What `on` would do with a pair that passed the refusals, without a statement."""
    if pair.verdict != store.NOT_SHOWN:
        return WOULD_KEEP
    if pair.not_shown_reason == store.NOT_RUN:
        return store.NOT_RUN_KEPT
    return WOULD_VETO if pair.not_shown_reason == store.VETO else WOULD_REVERT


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
            outcomes.append(_shadow_outcome(pair))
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
        "written": mode == "on" and sum(counts.get(o, 0) for o in _WRITTEN) > 0,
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
    lane = await store.read_lane(kind, key, body.market, limit=store.MAX_POINTERS)
    if lane is None:
        # The contract: a 503 here is "no pointers"; the gateway never fails get_offers on it.
        logger.info("identity_lane_pointers mode=%s read=false pointers=0 blocked=0", mode)
        return _answer(503, {"error": "store_unavailable"})
    pointers, blocked = lane["pointers"], lane["blocked"]
    logger.info("identity_lane_pointers mode=%s read=true pointers=%d blocked=%d", mode, len(pointers), len(blocked))
    if mode != "on":
        return _answer(200, {"mode": mode, "pointers": [], "blocked": [],
                             "would_return": len(pointers), "would_block": len(blocked)})
    # Pointers and ids only. Price and stock are re-read live from each door by the gateway; never claimed here.
    return _answer(200, {"mode": mode, "pointers": pointers, "blocked": blocked})

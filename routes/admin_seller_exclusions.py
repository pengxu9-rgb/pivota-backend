"""A person's exclusion of a seller (ADR-033 S4; Amendment 3 items 1, 2, 7 and 8). Dark; admin sign-in only.

    POST /admin/seller-exclusions/dry-run      {domain, brand, evidence[], requested_by_brand}
         Every refusal first; then the record key, `as_of`, and what the exclusion would touch: active seed
         rows, unsuppressed offers, catalog products, links issued in the 7 days up to `as_of`, checkouts open
         at `as_of`, and whether marking the stored rows would stop for review (BACKMARK_CAP_ROWS). Read-only.

    POST /admin/seller-exclusions              {domain, brand, evidence[], owner_go_ref, confirm_counts, as_of,
                                                requested_by_brand}
         Writes one `excluded` record with the wildcard market and the reviewer taken from the token.
         `owner_go_ref` is the owner's go for this exclusion (Amendment 3 item 2); `as_of` and `confirm_counts`
         are a dry run's, at most 15 minutes old, and every count must be readable and equal; more rows to mark
         than BACKMARK_CAP_ROWS is refused (`over_backmark_cap`, 409). Refusals:
         services.seller_admission.exclusions.EXCLUSION_REFUSALS (409 for a state refusal, 422 otherwise).
         It marks no stored row and starts nothing: it answers `backmark: "pending"` with the record id and the
         exact one-off commands (dry run, then `--apply`) of jobs/seller_exclusion_backmark.py, which runs as its
         own gated one-off with the owner's go. `marking` says whether seller_admission_settings.marking is on;
         when it is off the record is still stored and `marking_note` says that nothing is marked.

    POST /admin/seller-exclusions/{id}/lift    {owner_go_ref, reason}
         Withdraws the record. Nothing is deleted. Answers `backmark: "pending"` the same way: the back-mark's
         clear pass for this record is its own gated one-off.

DIAL: SELLER_EXCLUSION_WRITE, default off, read per request. Off, every request whose path is PREFIX or below it
gets the app's own 404 for an absent path ({"detail": "Not Found"}), for any method and any body, from
SellerExclusionsDarkMiddleware (registered in main.py) before routing, body parsing or authentication: no 405
and no 400 shows that the surface exists. OPTIONS is left alone, as RegistryDarkMiddleware leaves it: the app
answers OPTIONS on every path alike, so it reveals nothing. The router dependency repeats the check for an app
that mounts the router without the middleware. Nothing reads the records yet, so a record written here changes
no serving either way.

AUTH: `Depends(require_admin)` on the router: an admin or super_admin sign-in JWT, so the record names a person.
Never `require_admin_or_key`: a shared admin key cannot say who wrote an exclusion, and it is refused.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.responses import JSONResponse

from services.seller_admission import exclusions
from utils.auth import require_admin
from utils.runtime_safety import env_flag

logger = logging.getLogger(__name__)

FLAG = "SELLER_EXCLUSION_WRITE"
PREFIX = "/admin/seller-exclusions"


def write_enabled() -> bool:
    return env_flag(FLAG)


def _require_enabled() -> None:
    if not write_enabled():
        raise HTTPException(status_code=404, detail="Not Found")


class SellerExclusionsDarkMiddleware:
    """Pure ASGI. With the dial off, any HTTP request under PREFIX gets the 404 an absent path gets, before routing,
    body parsing or authentication. OPTIONS passes, as in RegistryDarkMiddleware."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and scope.get("method") != "OPTIONS":
            path = scope.get("path") or ""
            if (path == PREFIX or path.startswith(PREFIX + "/")) and not write_enabled():
                await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, send)
                return
        await self.app(scope, receive, send)


# The dial comes FIRST, so with it off an anonymous caller gets the same 404 as an admin. The guard is on the
# ROUTER (tests/test_unauthenticated_admin_ops_routes.py says why): a route added here later inherits both.
router = APIRouter(
    prefix=PREFIX,
    tags=["admin-seller-exclusions"],
    dependencies=[Depends(_require_enabled), Depends(require_admin)],
)


class EvidenceItem(BaseModel):
    """One piece of evidence, with its source and the date it was read (S1). Extra fields are kept."""

    model_config = ConfigDict(extra="allow")

    source: str = Field(..., min_length=1, max_length=2000)
    read_at: date

    @field_validator("source")
    @classmethod
    def _source_has_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("source must say where the evidence was read")
        return value


class DryRunRequest(BaseModel):
    domain: str = Field(..., min_length=1, max_length=2048)
    brand: str = Field(..., min_length=1, max_length=500)
    evidence: List[EvidenceItem] = Field(default_factory=list)
    requested_by_brand: bool = False


class ExclusionRequest(BaseModel):
    domain: str = Field(..., min_length=1, max_length=2048)
    brand: str = Field(..., min_length=1, max_length=500)
    evidence: List[EvidenceItem] = Field(..., min_length=1)
    owner_go_ref: str = Field(..., min_length=1, max_length=500)
    # Checked in the service, not coerced here: a confirmed count must be the integer the dry run gave.
    confirm_counts: Dict[str, Any]
    as_of: datetime
    requested_by_brand: bool = False

    @field_validator("owner_go_ref")
    @classmethod
    def _go_has_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("owner_go_ref must name the owner's go for this exclusion")
        return value


class LiftRequest(BaseModel):
    owner_go_ref: str = Field(..., min_length=1, max_length=500)
    reason: str = Field(..., min_length=3, max_length=2000)

    @field_validator("owner_go_ref", "reason")
    @classmethod
    def _has_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


def _actor(current_user: Dict[str, Any]) -> str:
    actor = current_user.get("email") or current_user.get("sub") or ""
    return str(actor).strip()[:200]


def _refused(exc: exclusions.ExclusionRefused) -> HTTPException:
    status = 409 if exc.code in exclusions.STATE_REFUSALS else 422
    return HTTPException(status_code=status, detail={"refused": exc.code, "message": exc.message, **exc.detail})


def _unavailable() -> HTTPException:
    return HTTPException(status_code=503, detail="seller exclusions are unavailable; retry shortly")


@router.post("/dry-run")
async def dry_run_seller_exclusion(
    body: DryRunRequest, current_user: Dict[str, Any] = Depends(require_admin)
) -> Dict[str, Any]:
    try:
        result = await exclusions.dry_run(body.domain, body.brand, requested_by_brand=body.requested_by_brand)
    except exclusions.ExclusionRefused as exc:
        raise _refused(exc)
    except Exception:
        logger.error("seller exclusion dry run failed", exc_info=True)
        raise _unavailable()
    return {"dry_run": True, **result}


@router.post("")
async def write_seller_exclusion(
    body: ExclusionRequest, current_user: Dict[str, Any] = Depends(require_admin)
) -> Dict[str, Any]:
    reviewer = _actor(current_user)
    if not reviewer:
        raise HTTPException(status_code=403, detail="the token names no person")
    try:
        result = await exclusions.write_exclusion(
            domain=body.domain,
            brand=body.brand,
            evidence=[item.model_dump(mode="json") for item in body.evidence],
            owner_go_ref=body.owner_go_ref,
            confirm_counts=body.confirm_counts,
            as_of=body.as_of,
            requested_by_brand=body.requested_by_brand,
            reviewer=reviewer,
        )
    except exclusions.ExclusionRefused as exc:
        raise _refused(exc)
    except Exception:
        logger.error("seller exclusion write failed", exc_info=True)
        raise _unavailable()
    logger.info(
        "seller exclusion written: record %s for %s / %s by %s",
        result["record_id"], result["key"]["selling_domain"], result["key"]["brand_key"], reviewer,
    )
    return result


@router.post("/{record_id}/lift")
async def lift_seller_exclusion(
    body: LiftRequest,
    record_id: int = Path(..., ge=1),
    current_user: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    actor = _actor(current_user)
    if not actor:
        raise HTTPException(status_code=403, detail="the token names no person")
    try:
        result = await exclusions.lift_exclusion(
            record_id=record_id, owner_go_ref=body.owner_go_ref, reason=body.reason, actor=actor
        )
    except exclusions.ExclusionRefused as exc:
        raise _refused(exc)
    except exclusions.RecordNotFound:
        raise HTTPException(status_code=404, detail="no such record")
    except exclusions.NotLiftable:
        raise HTTPException(status_code=409, detail={"refused": "not_a_live_exclusion"})
    except Exception:
        logger.error("seller exclusion lift failed", exc_info=True)
        raise _unavailable()
    logger.info("seller exclusion lifted: record %s by %s", record_id, actor)
    return result

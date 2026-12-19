"""Read-only seller proof verdicts for the gateway. No slot claims or purchase writes."""

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, field_validator

from db import seller_proof_check as check
from db.seller_proof_writer import enabled as proof_enabled
from utils.gateway_oidc_auth import require_admin_or_gateway_identity


class _ProofRoute(APIRoute):
    """Hide the endpoint before body parsing or identity resolution while disabled."""

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def enabled(request):
            if not proof_enabled():
                raise HTTPException(404, "Not Found")
            return await handle(request)

        return enabled


router = APIRouter(route_class=_ProofRoute, prefix="/internal/seller-proof", tags=["internal-seller-proof"],
                   dependencies=[Depends(require_admin_or_gateway_identity)])


class Offer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    host: str = ""
    market: str = Field(pattern=r"^[a-zA-Z]{2}$")
    total_minor: int | None
    currency: str = Field(pattern=r"^[a-zA-Z]{3}$")

    @field_validator("host", mode="before")
    @classmethod
    def bounded_host(cls, value):
        # An unseatable host fails just this offer. Never echo an arbitrary URL or object.
        if not isinstance(value, str) or len(value) > 254 or not value.isascii():
            return ""
        return value if all(c.isalnum() or c in ".-" for c in value) else ""


@router.post("/verdicts")
async def verdicts(offers: list[Offer] = Body(max_length=check.BATCH_LIMIT)):
    """Answer in request order, preserving the original host and market even for duplicate sellers."""
    answers = await check.batch_verdicts([offer.model_dump() for offer in offers])
    return [{"host": offer.host, "market": offer.market, "allowed": answer.allowed, "reason": answer.reason}
            for offer, answer in zip(offers, answers, strict=True)]

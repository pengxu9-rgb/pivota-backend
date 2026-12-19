"""Read-only seller proof verdicts for the gateway. No slot claims or purchase writes."""

from fastapi import APIRouter, Body, Depends
from pydantic import BaseModel, ConfigDict, Field

from db import seller_proof_check as check
from utils.gateway_oidc_auth import require_admin_or_gateway_identity

router = APIRouter(prefix="/internal/seller-proof", tags=["internal-seller-proof"],
                   dependencies=[Depends(require_admin_or_gateway_identity)])


class Offer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    host: str = Field(min_length=1, max_length=254, pattern=r"^[a-zA-Z0-9.-]+$")
    market: str = Field(pattern=r"^[a-zA-Z]{2}$")
    total_minor: int | None
    currency: str = Field(pattern=r"^[a-zA-Z]{3}$")


@router.post("/verdicts")
async def verdicts(offers: list[Offer] = Body(max_length=check.BATCH_LIMIT)):
    """Answer in request order, preserving the original host and market even for duplicate sellers."""
    answers = await check.batch_verdicts([offer.model_dump() for offer in offers])
    return [{"host": offer.host, "market": offer.market, "allowed": answer.allowed, "reason": answer.reason}
            for offer, answer in zip(offers, answers, strict=True)]

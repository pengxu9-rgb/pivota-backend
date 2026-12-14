"""Keep Shopping Agent observations separate from authenticated partner activity."""
import os
import secrets
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ValidationError

from db.buyer_vault import resolve_agent_user_ref_hash
from routes.agent_auth import AgentContext, get_agent_context
from routes.agent_user_auth import AgentUserContext, get_agent_user_context
from services import offer_trace


def _require_enabled():
    if not offer_trace.enabled():
        raise HTTPException(404, detail="Not Found")


router = APIRouter(tags=["offer-trace"], dependencies=[Depends(_require_enabled)])


async def _parse(request, schema):
    # Avoid FastAPI echoing rejected input or caller-supplied credentials.
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 4096:
            raise HTTPException(413, detail="Trace too large")
        raw.extend(chunk)
    try:
        return schema.model_validate_json(raw)
    except ValidationError:
        raise HTTPException(400, detail="Invalid trace") from None


@router.post("/agent/v2/commerce/offer-intents", status_code=202)
async def intent(request: Request, context: AgentContext = Depends(get_agent_context),
                 agent_user: Optional[AgentUserContext] = Depends(get_agent_user_context)):
    if not agent_user or not agent_user.agent_user_ref:
        raise HTTPException(401, detail="Agent user required")
    agent_id = str(context.agent_id)
    if not offer_trace.allowed(agent_id):
        raise HTTPException(404, detail="Not Found")
    owner = await resolve_agent_user_ref_hash(agent_id, agent_user.agent_user_ref)
    if not owner:
        raise HTTPException(401, detail="Agent user required")
    trace = await _parse(request, offer_trace.Trace)
    await offer_trace.accept_intent(agent_id, owner, trace)
    return {"accepted": True}


@router.post("/internal/commerce/offer-trace", status_code=202)
async def observation(request: Request):
    secret = os.getenv("OFFER_TRACE_INTERNAL_SECRET", "")
    header = request.headers.get("authorization", "")
    if len(secret.strip()) < 32 or not secrets.compare_digest(header.encode(), ("Bearer " + secret).encode()):
        raise HTTPException(404, detail="Not Found")
    obs = await _parse(request, offer_trace.Observation)
    if not obs.is_test or obs.market != "US":
        raise HTTPException(400, detail="Only US test observations are enabled")
    await offer_trace.observe(obs)
    return {"accepted": True}

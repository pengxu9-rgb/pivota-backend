"""Acquisition and offer evidence. No client events have financial authority."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any, Literal, Optional
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, ValidationError

from config.platform import is_sandbox
from db.database import database

logger = logging.getLogger(__name__)
_UUID = r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
_DIGEST = r"^[0-9a-f]{64}$"


def enabled() -> bool:
    return os.getenv("OFFER_TRACE_ENABLED") == "1"


def allowed(agent_id: str) -> bool:
    """Explicit admission keeps a Shopping Agent canary off other partners."""
    return enabled() and agent_id in {
        s.strip() for s in os.getenv("OFFER_TRACE_AGENT_IDS", "").split(",") if s.strip()
    }


def _is_test(agent_id: str) -> bool:
    return is_sandbox() or agent_id in {
        s.strip() for s in os.getenv("OFFER_TRACE_TEST_AGENT_IDS", "").split(",") if s.strip()
    }


class Trace(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(pattern=_UUID)
    action_id: str = Field(pattern=_UUID)
    entry_mode: Literal["external_link", "recommendation"]
    provider: Optional[Literal["shopify_global", "pivota", "external_link"]] = None
    market: Optional[str] = Field(None, pattern=r"^[A-Z]{2}$")
    decision_id: Optional[str] = Field(None, pattern=_UUID)


class Observation(Trace):
    event: Literal["requested", "delivered", "rendered", "selected", "checkout_started", "outbound"]
    prior_action_id: Optional[str] = Field(None, pattern=_UUID)
    choice_action_id: Optional[str] = Field(None, pattern=_UUID)
    actor_alias: Optional[str] = Field(None, pattern=_DIGEST)
    offer_ref: Optional[str] = Field(None, pattern=_DIGEST)
    product_ref: Optional[str] = Field(None, pattern=_DIGEST)
    variant_ref: Optional[str] = Field(None, pattern=_DIGEST)
    merchant_ref: Optional[str] = Field(None, pattern=_DIGEST)
    price_minor: Optional[StrictInt] = Field(None, ge=0, le=1_000_000_000)
    rank: Optional[StrictInt] = Field(None, ge=1, le=10_000)
    quantity: Optional[StrictInt] = Field(None, ge=1, le=10_000)
    currency: Optional[str] = Field(None, pattern=r"^[A-Z]{3}$")
    is_test: StrictBool = False


async def _intent(*, agent_id, owner, trace, market=None, shopping=False):
    # The request identifier cannot attach another buyer's activity to a purchase.
    scope = dict(channel="shopping" if shopping else "agent", agent_id=agent_id,
                 owner_hash=owner, request_id=trace.request_id)
    await database.execute("""
        INSERT INTO offer_intents
          (channel, agent_id, owner_hash, request_id, entry_mode, provider, market, decision_id, identity_basis, is_test)
        VALUES (:channel,:agent_id,:owner_hash,:request_id,:mode,:provider,:market,:decision_id,:basis,:test)
        ON CONFLICT (channel,agent_id,owner_hash,request_id) DO NOTHING
    """, {**scope, "mode": trace.entry_mode, "provider": trace.provider,
          "market": market or trace.market, "decision_id": trace.decision_id,
          "basis": ("account" if trace.actor_alias else "guest") if shopping else "agent_asserted",
          "test": _is_test(agent_id) or (shopping and trace.is_test)})
    return scope


async def accept_intent(agent_id: str, owner: str, trace: Trace):
    await _intent(agent_id=agent_id, owner=owner, trace=trace)


async def observe(obs: Observation):
    # No persistent anonymous UID. A guest has one pseudonym for this request only.
    async with database.transaction():
        scope = await _intent(agent_id="shopping-agent", owner=obs.actor_alias or obs.request_id,
                              trace=obs, shopping=True)
        await database.execute("""
            INSERT INTO offer_observations
              (channel,agent_id,owner_hash,request_id,action_id,event,prior_action_id,choice_action_id,
               provider,offer_ref,merchant_ref,product_ref,variant_ref,rank,price_minor,currency,quantity)
            VALUES (:channel,:agent_id,:owner_hash,:request_id,:action_id,:event,:prior_action_id,:choice_action_id,
                    :provider,:offer_ref,:merchant_ref,:product_ref,:variant_ref,:rank,:price_minor,:currency,:quantity)
            ON CONFLICT (channel,agent_id,owner_hash,request_id,action_id,event) DO NOTHING
        """, {**scope, **obs.model_dump(exclude={"entry_mode", "market", "decision_id", "actor_alias", "is_test"})})


async def bind_winner(*, trace: Any, agent_id: str, owner: str, rail: str, purchase_id: str,
                      merchant_domain: str, product_key: str, variant_id: str, platform: str,
                      market: str, unit_minor: int, currency: str, quantity: int, routing: dict):
    """Called inside the winning child transaction only. The savepoint isolates
    any measurement outage from payment behavior. Missing context stays unknown.
    """
    if not allowed(agent_id):
        return
    try:
        try:
            context = Trace.model_validate(trace)
        except ValidationError:
            context = Trace.model_construct(request_id=str(uuid4()), action_id=str(uuid4()),
                                            entry_mode="unattributed")
        async with database.transaction(), asyncio.timeout(0.25):
            scope = await _intent(agent_id=agent_id, owner=owner, trace=context, market=market)
            await database.execute("""
                INSERT INTO offer_checkout_bindings
                  (channel,agent_id,owner_hash,request_id,action_id,snapshot_id,rail,rail_purchase_id,
                   merchant_domain,product_key,variant_id,platform,market,unit_minor,currency,quantity,route_decision)
                VALUES (:channel,:agent_id,:owner_hash,:request_id,:action_id,:snapshot,:rail,:purchase,
                        :merchant,:product,:variant,:platform,:market,:unit,:currency,:qty,:routing)
                ON CONFLICT (rail,rail_purchase_id) DO NOTHING
            """, {**scope, "action_id": context.action_id, "snapshot": str(uuid4()),
                  "rail": rail, "purchase": purchase_id, "merchant": merchant_domain,
                  "product": product_key, "variant": str(variant_id), "platform": platform,
                  "market": market, "unit": unit_minor, "currency": currency, "qty": quantity,
                  "routing": json.dumps(routing, sort_keys=True)})
    except Exception as exc:
        logger.warning("offer_trace_binding_unavailable rail=%s error_type=%s", rail, type(exc).__name__)

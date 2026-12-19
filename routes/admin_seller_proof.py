"""Admin inspection and audited lifts for seller proof. Available in report and on."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from db import agenpaz_store_verdicts
from db.database import IS_POSTGRES, database
from routes.dark_prefix import DarkPrefixMiddleware
from services import seller_proof_state as sps
from services.seller_admission.admin_reason import MAX_REASON, MIN_REASON, is_a_person, reason_is_typed
from utils.auth import require_admin

PREFIX = "/admin/seller-proof"


def _enabled() -> bool:
    return sps.mode() != "off"


class SellerProofDarkMiddleware(DarkPrefixMiddleware):
    prefix = PREFIX
    enabled = staticmethod(_enabled)


async def _require_enabled():
    if not _enabled():
        raise HTTPException(404, "Not Found")


router = APIRouter(prefix=PREFIX, tags=["admin-seller-proof"],
                   dependencies=[Depends(_require_enabled), Depends(require_admin)])


class LiftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)

    canonical_domain: str = Field(min_length=1, max_length=253, pattern=r"^[A-Za-z0-9.-]+$")
    market: str = Field(pattern=r"^[a-zA-Z]{2}$")
    reason: str = Field(min_length=MIN_REASON, max_length=MAX_REASON)


@router.get("")
async def list_states(state: Literal["trial", "proven", "blocked"] | None = None,
                      limit: int = Query(50, ge=1, le=200)):
    sql = """SELECT canonical_domain AS domain, market, state, good_orders, blocked_code, blocked_at, updated_at
               FROM seller_proof_state"""
    values = {"limit": limit}
    if state is not None:
        sql += " WHERE state = :state"
        values["state"] = state
    sql += " ORDER BY updated_at DESC, canonical_domain, market LIMIT :limit"
    return [dict(row) for row in await database.fetch_all(sql, values)]


_LOCK = """SELECT state, good_orders, blocked_code FROM seller_proof_state
            WHERE canonical_domain = :domain AND market = :market""" + (" FOR UPDATE" if IS_POSTGRES else "")
# Record the time after acquiring the lock, even if the transaction waited behind a new block.
_NOW = "clock_timestamp()" if IS_POSTGRES else "CURRENT_TIMESTAMP"
_AUDIT = f"""INSERT INTO seller_proof_lifts (canonical_domain, market, blocked_code, reason, lifted_by, lifted_at)
             VALUES (:domain, :market, :code, :reason, :actor, {_NOW}) RETURNING id"""
_UPDATE = f"""UPDATE seller_proof_state
                 SET state = :state, blocked_code = NULL, blocked_at = NULL, updated_at = {_NOW}
               WHERE canonical_domain = :domain AND market = :market AND state = 'blocked'
               RETURNING good_orders"""


@router.post("/lift")
async def lift_block(body: LiftRequest, admin: dict = Depends(require_admin)):
    if not reason_is_typed(body.reason):
        raise HTTPException(422, "reason_not_typed")
    actor = str(admin.get("sub") or "").strip()
    if not is_a_person(actor, str(admin.get("email") or "").strip()):
        raise HTTPException(403, "Admin id required")
    domain = agenpaz_store_verdicts.fold(body.canonical_domain)
    market = body.market.upper()
    key = {"domain": domain, "market": market}
    try:
        async with database.transaction():
            row = await database.fetch_one(_LOCK, key)
            if row is None or row["state"] != sps.BLOCKED:
                raise HTTPException(409, "not_blocked")
            before = sps.ProofState(domain, market, state=row["state"], good_orders=row["good_orders"],
                                    blocked_code=row["blocked_code"])
            after = sps.lift(before, reason=body.reason, lifted_by=actor).after
            audit = await database.fetch_one(_AUDIT, {
                **key, "code": before.blocked_code, "reason": body.reason, "actor": actor,
            })
            updated = await database.fetch_one(_UPDATE, {**key, "state": after.state})
            if updated is None:
                raise HTTPException(409, "not_blocked")
    except HTTPException:
        raise
    except Exception:
        # A database error can include the entire audit row, including the typed reason.
        raise HTTPException(503, "proof_state_unavailable") from None
    return {**key, "lift_id": audit["id"], "state": after.state, "good_orders": updated["good_orders"]}

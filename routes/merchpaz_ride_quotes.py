"""Authenticated developer pilot. Service discovery has no transaction operations."""

import os
import re
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy import select

from db import agents as agent_db
from routes.agent_auth import AgentContext, get_agent_context, issuing_excluded_agent_ids
from routes.agent_user_auth import get_agent_user_identity
from services import merchpaz_ride_quotes as rides
from services.agent_user_jwt import AgentUserIdentity

PATH = "/agent/v2/travel/rides/quotes"
ERRORS = {
    401: "RIDE_AUTH_REQUIRED", 403: "RIDE_NOT_ALLOWED", 404: "RIDE_QUOTES_DISABLED",
    422: "INVALID_RIDE_REQUEST", 429: "RIDE_RATE_LIMITED", 502: "RIDE_INVALID_RESPONSE",
    503: "RIDE_UNAVAILABLE",
}
PRIVATE = {"Cache-Control": "private, no-store"}
# Charge an admitted attempt once, with a safe terminal outcome even on
# cancellation, process loss or a failed accounting transaction.
FAILED_ATTEMPT = 503


def _ride_quote_reject(status):
    return JSONResponse({"error": ERRORS[status]}, status_code=status, headers=PRIVATE)


def _clarify():
    return JSONResponse({
        "status": "CLARIFY_REQUIRED", "availability_status": "UNKNOWN", **rides.QUOTE_ONLY, "quotes": [],
    }, status_code=422, headers=PRIVATE)


class _PilotRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def protected(request: Request):
            if not rides.enabled():
                return _ride_quote_reject(404)
            # Only the partner's ordinary key plus signed traveler identity. Reject
            # checkout or alternative credentials before any dependency selects one.
            headers = request.headers
            if any(k in headers for k in (
                "authorization", "x-admin-key", "x-internal-key", "x-checkout-token", "x-agent-api-key", "x-pivota-purchase-oauth",
                "x-travel-payment-token", "x-travel-authorized-charge-no",
                "x-pivota-buyer-token", "x-buyer-ref", "x-pivota-issuing-agent", "idempotency-key",
            )):
                return _ride_quote_reject(403)
            if any(len(headers.getlist(k)) != 1 or not headers[k].strip() or "," in headers[k]
                   for k in ("x-api-key", "x-agent-user-jwt")):
                return _ride_quote_reject(401)
            if (request.scope.get("query_string") or len(headers.getlist("content-type")) != 1
                    or headers["content-type"].split(";")[0].strip().lower() != "application/json"):
                return _ride_quote_reject(422)
            try:
                return await handler(request)
            except HTTPException as exc:
                return _ride_quote_reject(exc.status_code if exc.status_code in (401, 403, 429) else 503)
            except RequestValidationError:
                return _ride_quote_reject(422)

        return protected


router = APIRouter(route_class=_PilotRoute, include_in_schema=False)


def _merchant_allowed(context: AgentContext) -> bool:
    return (
        (context.agent.get("allowed_merchants") is None or context.allowed_merchants is not None)
        and context.can_access_merchant(rides.SOURCE)
    )


def _allowed(context: AgentContext, identity: AgentUserIdentity) -> bool:
    agent = context.agent_id
    ids = {v.strip() for v in os.getenv("MERCHPAZ_RIDE_QUOTE_AGENT_IDS", "").split(",") if v.strip()}
    return (
        rides.enabled()
        and agent in ids
        and all(re.fullmatch(r"agent_[0-9a-f]{8,64}", v) for v in ids)
        and agent not in issuing_excluded_agent_ids()
        and getattr(context, "purchase_api_key_verified", False) is True
        and getattr(context.request.state, "agent_auth_source", None) in ("api_keys", "cache_hit")
        and _merchant_allowed(context)
        and identity.federated_agent_id == agent
        and not identity.conflicting_subject_alias
        and bool(identity.subject and identity.agent_user_ref)
        and type(identity.claims.get("exp")) in (float, int)
        and time.time() < identity.claims["exp"] < 253402300800
    )


async def _fresh_partner(context: AgentContext) -> bool:
    # A warm shared cache entry does not identify the key table. Verify the presented key
    # against the current active row without accepting a legacy table or plaintext fallback.
    key = context.request.headers["x-api-key"]
    try:
        row, source, table = await agent_db._lookup_agent_from_key_table(
            api_key=key, key_hash_sha256=agent_db._agent_auth_cache_key(key),
        )
    except Exception:
        raise rides.Unavailable from None
    return bool(
        row and source == table == "api_keys" and row.get("agent_id") == context.agent_id
        and agent_db.agent_is_active(row) and "allowed_merchants" in row
        and _merchant_allowed(AgentContext(row, context.request))
    )


async def _access_denial(context, identity):
    # The key, partner scope and identity can change independently while we await I/O.
    try:
        if not _allowed(context, identity) or not await _fresh_partner(context) or not _allowed(context, identity):
            return _ride_quote_reject(403)
    except Exception:
        return _ride_quote_reject(503)
    return None


async def _reserve_usage(context: AgentContext):
    # UsageLoggerMiddleware counts v1 only. Charge this admission before supplier egress.
    # The common writer deliberately swallows insert failures, so verify the row exists.
    request_id = await agent_db.log_agent_usage(
        agent_id=context.agent_id, endpoint=PATH, method="POST", status_code=FAILED_ATTEMPT,
        response_time_ms=context.response_time_ms,
    )
    usage = agent_db.agent_usage_logs
    attempt = (
        (usage.c.agent_id == context.agent_id) & (usage.c.request_id == request_id)
        & (usage.c.endpoint == PATH) & (usage.c.method == "POST")
    )
    reserved = attempt & (usage.c.status_code == FAILED_ATTEMPT)
    if not request_id or not await agent_db.database.fetch_one(select(usage.c.request_id).where(reserved)):
        raise rides.Unavailable
    return attempt, request_id


async def _read_quote(context, identity, query):
    denied = await _access_denial(context, identity)
    if denied is not None:
        return denied
    try:
        result = await rides.quote(query)
    except ValueError:
        return _clarify()
    except rides.InvalidReply:
        return _ride_quote_reject(502)
    except rides.Unavailable:
        return _ride_quote_reject(503)
    denied = await _access_denial(context, identity)
    return denied if denied is not None else result


async def _record_withheld(context, request_id, denial):
    # Failures must propagate out of the transaction to roll back an unverified 200.
    row = await agent_db.database.fetch_one(
        """UPDATE agent_usage_logs SET status_code = :status, response_time_ms = :elapsed
           WHERE request_id = :request AND agent_id = :agent AND endpoint = :endpoint
             AND method = 'POST' AND status_code = 200 RETURNING status_code""",
        {"status": denial.status_code, "elapsed": context.response_time_ms,
         "request": request_id, "agent": context.agent_id, "endpoint": PATH},
    )
    if row is None or row["status_code"] != denial.status_code:
        raise rides.Unavailable


async def _release_denial(context, identity, query, result):
    denied = await _access_denial(context, identity)
    if denied is not None:
        return denied
    now = int(time.time())
    if now >= query.pickup_time or any(q["expires_at"] <= now for q in result["quotes"]):
        return _ride_quote_reject(503)
    return None


async def _finish(context, identity, query, result, attempt, request_id):
    # The initial 503 debit is already durable. No transaction spans supplier I/O.
    usage = agent_db.agent_usage_logs
    status = 200 if isinstance(result, dict) else result.status_code
    async with agent_db.database.transaction():
        await agent_db.database.execute(usage.update().where(attempt & (usage.c.status_code == FAILED_ATTEMPT)).values(
            status_code=status, response_time_ms=context.response_time_ms,
        ))
        recorded = await agent_db.database.fetch_one(select(usage.c.status_code).where(attempt))
        if recorded is None or recorded["status_code"] != status:
            raise rides.Unavailable
        if not isinstance(result, dict):
            return result
        denied = await _release_denial(context, identity, query, result)
        if denied is not None:
            await _record_withheld(context, request_id, denied)
            return denied
    # A commit can itself outlast permission or fare freshness. Never send a
    # withheld fare, even if the final accounting correction cannot be written.
    denied = await _release_denial(context, identity, query, result)
    if denied is not None:
        await _record_withheld(context, request_id, denied)
        return denied
    return JSONResponse(result, headers=PRIVATE)


@router.post(PATH)
async def ride_quotes(
    request: Request,
    context: AgentContext = Depends(get_agent_context),
    identity: AgentUserIdentity | None = Depends(get_agent_user_identity),
):
    if not identity:
        return _ride_quote_reject(401)
    if not _allowed(context, identity):
        return _ride_quote_reject(403)
    try:
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 2048:
                return _ride_quote_reject(422)
            body.extend(chunk)
        fields = rides.parse_json(bytes(body))
    except (ValueError, RecursionError, ArithmeticError):
        return _ride_quote_reject(422)
    if not isinstance(fields, dict) or fields.keys() - rides.RideRequest.model_fields.keys():
        return _ride_quote_reject(422)
    try:
        query = rides.RideRequest.model_validate(fields)
    except ValueError:
        return _clarify()
    if not query.valid_at(int(time.time())):
        return _clarify()
    denied = await _access_denial(context, identity)
    if denied is not None:
        return denied
    try:
        rides._key()  # Reject incomplete supplier configuration before counting an attempt.
        attempt, request_id = await _reserve_usage(context)
    except Exception:
        return _ride_quote_reject(503)
    result = await _read_quote(context, identity, query)
    try:
        return await _finish(context, identity, query, result, attempt, request_id)
    except Exception:
        return _ride_quote_reject(503)

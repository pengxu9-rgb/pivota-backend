"""Authenticate partner-only inputs before any offers.resolve catalog work.

Direct agent keys and the gateway's service key are distinct trust channels. Only a
service can assert a subject, using a fresh, single-use assertion over this request.
The separate v1 attribution header, request metadata and partner labels grant nothing.
"""
from __future__ import annotations

from typing import Optional

from routes import agent_auth
from services import assertion_replay_guard, issuing_agent_assertion
from services.bound_issuing_assertion import (
    MAX_SKEW_SECONDS_V2,
    body_sha256,
    verify_bound_issuing_agent_assertion,
)

HEADER = "X-Pivota-Offers-Partner"
OP = "offers.resolve.partner_input"


async def authorized(request, caller_api_key: Optional[str]) -> bool:
    if request is None or not caller_api_key:
        return False
    try:
        headers = request.headers
        if (len(headers.getlist(HEADER)) > 1 or len(headers.getlist("x-api-key")) > 1
                or len(headers.getlist("authorization")) > 1 or headers.get("x-checkout-token")):
            return False
        if agent_auth.request_api_key(request) != caller_api_key:
            return False
        # The gateway sends the same service key in both channels. Disagreeing
        # credentials never select one by precedence.
        if headers.get("x-api-key") and "authorization" in headers:
            method, _, other = headers["authorization"].partition(" ")
            if method.lower() != "bearer" or other.strip() != caller_api_key:
                return False
        token = headers.get(HEADER)
        excluded = agent_auth.issuing_excluded_agent_ids()
        if token is None:
            agent = await agent_auth.resolve_issuing_agent_id(caller_api_key)
            return bool(agent and await issuing_agent_assertion._active_agent_id(agent, excluded))

        if not await agent_auth._is_service_caller(caller_api_key):
            return False
        raw = request.scope.get("raw_path")
        path = raw.decode("latin-1").split("?", 1)[0] if raw else request.url.path
        if request.method != "POST" or path != "/agent/shop/v1/invoke":
            return False
        body = await request.body()
        if not body:
            return False
        subject = verify_bound_issuing_agent_assertion(
            token, ops=[OP], method=request.method, path=path, resource_id=None,
            body_hash=body_sha256(body),
        ).subject
        if subject is None:
            return False
        if subject.kind == "agent":
            agent = subject.agent_id
        elif subject.kind == "oauth":
            agent = await issuing_agent_assertion.agent_for_oauth_client(subject.issuer, subject.client_id)
        else:
            return False
        if not agent or not await issuing_agent_assertion._active_agent_id(agent, excluded):
            return False
        # A process-local nonce cache cannot protect multiple workers or revisions.
        first, store = await assertion_replay_guard.claim(subject.jti, 2 * MAX_SKEW_SECONDS_V2 + 10)
        return first and store == "redis"
    except Exception:
        return False

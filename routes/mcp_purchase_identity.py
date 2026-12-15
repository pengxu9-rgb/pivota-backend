"""A narrowly scoped second buyer credential for native MCP purchase routes only."""
import hashlib
import json
import os
from typing import Optional

import jwt
from fastapi import Depends, HTTPException, Request

from routes.agent_auth import AgentContext, get_agent_context
from routes.agent_user_auth import AgentUserContext, get_agent_user_context
from services import issuing_agent_assertion, mcp_oauth_as
from services.payment_orchestration import purchase_consent


class OAuthBuyer(AgentUserContext):
    """A signed-in buyer using the hosted consent flow, never an acceptance assertion."""


async def purchase_buyer(
    request: Request,
    context: AgentContext = Depends(get_agent_context),
    ordinary: Optional[AgentUserContext] = Depends(get_agent_user_context),
) -> Optional[AgentUserContext]:
    tokens = request.headers.getlist("x-pivota-purchase-oauth")
    if not tokens:
        return ordinary
    denied = HTTPException(status_code=401, detail="Purchase identity unavailable")
    resource = os.getenv("MCP_PURCHASE_RESOURCE", "")
    client = os.getenv("MCP_PURCHASE_CLIENT_ID", "")
    if (os.getenv("MCP_PURCHASE_OAUTH_ENABLED") != "1" or ordinary is not None
            or len(tokens) != 1 or not client or not resource.endswith("/mcp")
            or resource not in mcp_oauth_as.allowed_resources()
            or request.headers.get("x-checkout-token") or request.headers.get("x-agent-user-jwt")
            or len(request.headers.getlist("x-api-key")) != 1 or not request.headers.get("x-api-key", "").strip()
            or not os.getenv("MCP_OAUTH_AS_PRIVATE_KEY_PEM", "").strip()):
        raise denied
    try:
        issuer = mcp_oauth_as.issuer()
        key = jwt.PyJWK.from_dict(mcp_oauth_as.build_jwks()["keys"][0])
        claims = jwt.decode(tokens[0], key.key, algorithms=["RS256"], audience=resource, issuer=issuer,
                            options={"strict_aud": True, "require": ["iat", "exp", "nbf", "sub", "jti"]})
        sub = claims["sub"]
        if (claims.get("token_type") != "access" or claims.get("client_id") != client
                or not isinstance(sub, str) or not sub.strip() or mcp_oauth_as.is_guest_subject(sub)
                or not isinstance(claims.get("scope"), str) or "pivota.checkout" not in claims["scope"].split()):
            raise denied
    except (jwt.PyJWTError, mcp_oauth_as.McpOAuthAsError, ValueError, TypeError, KeyError):
        raise denied from None
    agent = await issuing_agent_assertion.agent_for_oauth_client(issuer, client)
    if not agent or agent != str(context.agent_id) or agent != os.getenv("MCP_PURCHASE_AGENT_ID"):
        raise denied
    # Isolation from ordinary partner subjects and between client registrations.
    ref = hashlib.sha256(json.dumps([issuer, client, sub]).encode()).hexdigest()
    return OAuthBuyer(agent_user_ref="mcp_" + ref, issuer=issuer, subject=sub)


def hosted_terms():
    cfg = purchase_consent.config()
    if (cfg and purchase_consent.gate_on() and purchase_consent.write_ready()
            and os.getenv("AGENPAS_INTERNAL_READ_ENABLED", "").lower() in {"1", "true", "on", "yes"}):
        return cfg.terms_version
    return None

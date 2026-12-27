"""A narrowly scoped second buyer credential for native MCP purchase routes only."""
import hashlib
import json
import os
from typing import Optional

import jwt
from fastapi import Depends, HTTPException, Request

from routes.agent_auth import AgentContext, get_agent_context, issuing_excluded_agent_ids
from services import url_pilot_registry as isolated
from routes.agent_user_auth import AgentUserContext, get_agent_user_context
from services import agent_rollout, buyer_access_token, issuing_agent_assertion, mcp_oauth_as, mcp_open_discovery
from services.mcp_purchase_clients import purchase_agent_id, url_resource_allowed
from services.payment_orchestration import purchase_consent


class OAuthBuyer(AgentUserContext):
    """A signed-in buyer using the hosted consent flow, never an acceptance assertion."""

    client_id: str = ""
    checkout_scope: bool = False
    pilot: bool = False


class GeminiReviewer(OAuthBuyer):
    """Read-only identity for one public product link. No purchase owner rights."""


def permits_gemini_read(agent, buyer):
    return (isinstance(buyer, GeminiReviewer) and not buyer.checkout_scope and not buyer.pilot
            and agent_rollout.gemini_reviewer(agent, buyer.issuer, buyer.client_id, buyer.subject))


def url_identity(agent, buyer):
    """Verified channel for a known receipt. Grant expiry must not strand a buyer."""
    mode = agent_rollout.profile(agent).mode
    if not buyer or not buyer.issuer or not buyer.subject:
        return False
    if isinstance(buyer, OAuthBuyer):
        return (mode == "url_pilot" and buyer.checkout_scope and buyer.client_id != "direct"
                and purchase_agent_id(buyer.client_id) == agent)
    # A signed custom user_ref can differ from sub. Require the same stable subject
    # for grants, receipt ownership and idempotency, and an agent-bound issuer.
    return (mode == "url_partner" and buyer.federated_agent_id == agent
            and buyer.issuer == buyer.issuer.strip() and buyer.subject == buyer.subject.strip()
            and not mcp_oauth_as.is_guest_subject(buyer.subject)
            and not buyer.subject.startswith(f"{buyer.issuer}:") and not buyer.conflicting_subject_alias
            and buyer.agent_user_ref == f"{buyer.issuer}:{buyer.subject}")


def permits_url(agent, buyer):
    if not agent_rollout.url_pilot(agent):
        return permits(agent, buyer)
    return url_identity(agent, buyer) and agent_rollout.url_granted(
        agent, buyer.issuer, buyer.client_id if isinstance(buyer, OAuthBuyer) else "direct", buyer.subject)


def permits(agent, buyer, *, reading=False):
    if isolated.reserved(agent) or agent_rollout.url_pilot(agent):
        return False
    if isinstance(buyer, OAuthBuyer):
        if reading:
            return agent_rollout.readable(agent, buyer.issuer, buyer.client_id, buyer.subject)
        return buyer.checkout_scope and buyer.pilot
    if not agent_rollout.managed(agent):
        # Legacy partner JWTs can carry a verified user ref without a sub.
        # The existing routes require the buyer before admission and return
        # their original 401 if missing. Don't turn that error into a dark 404.
        return True
    if not buyer or not buyer.agent_user_ref.strip():
        return False
    if reading:
        return agent_rollout.readable(agent, buyer.issuer, "direct", buyer.subject)
    return agent_rollout.pilot(agent, buyer.issuer, "direct", buyer.subject)


async def purchase_buyer(
    request: Request,
    context: AgentContext = Depends(get_agent_context),
    ordinary: Optional[AgentUserContext] = Depends(get_agent_user_context),
) -> Optional[AgentUserContext]:
    tokens = request.headers.getlist("x-pivota-purchase-oauth")
    denied = HTTPException(status_code=401, detail="Purchase identity unavailable")
    agent = str(context.agent_id)
    gemini = isolated.gemini_agent(agent)
    if isolated.reserved(agent):
        # Before any key replay or known-receipt read, require a dedicated key,
        # the correct credential type and the gateway's signed purchase identity.
        from config.platform import is_sandbox
        from services import a2a_door_live_proof as proof

        row = isolated.binding(agent)
        headers = request.headers
        if (not row or is_sandbox() or agent in issuing_excluded_agent_ids()
                or getattr(context, "purchase_api_key_verified", False) is not True
                or len(headers.getlist("x-api-key")) != 1
                or len(headers.getlist(proof.GATEWAY_IDENTITY_HEADER)) != 1
                or any(k in headers for k in ("authorization", "x-checkout-token", "x-agent-api-key",
                                             "x-pivota-buyer-token", "x-buyer-ref"))
                or len(tokens) != int(row.mode in ("url_pilot", "gemini_review"))
                or (gemini and (row.mode != "gemini_review" or request.method != "POST"
                                or request.scope.get("path") != isolated.PREPARE_PATH
                                or any("," in headers.get(name, "") for name in
                                       ("x-api-key", proof.GATEWAY_IDENTITY_HEADER, "x-pivota-purchase-oauth"))
                                or os.getenv("MCP_OAUTH_AS_ENABLED") != "1"))
                or len(headers.getlist("x-agent-user-jwt")) != int(row.mode == "url_partner")
                or (row.mode == "url_partner" and not url_identity(agent, ordinary))
                or not await proof.from_gateway(headers, state=request.state)):
            raise denied
    if not tokens:
        return ordinary
    resource = isolated.GEMINI_RESOURCE if gemini else os.getenv("MCP_PURCHASE_RESOURCE", "")
    if (os.getenv("MCP_PURCHASE_OAUTH_ENABLED") != "1" or ordinary is not None
            or len(tokens) != 1 or not resource.endswith("/mcp")
            or (not gemini and resource not in mcp_oauth_as.allowed_resources())
            or request.headers.get("x-checkout-token") or request.headers.get("x-agent-user-jwt")
            or len(request.headers.getlist("x-api-key")) != 1 or not request.headers.get("x-api-key", "").strip()
            or not os.getenv("MCP_OAUTH_AS_PRIVATE_KEY_PEM", "").strip()):
        raise denied
    try:
        # The shared verifier: RS256 under our own kid and PEM, one string audience among the allowed resources,
        # our issuer, an access token of at most the minted lifetime, 8 KB at most, no guest subject, the scope.
        if gemini:
            verified = buyer_access_token.verify_gemini_reviewer_token(tokens[0])
        else:
            try:
                verified = buyer_access_token.verify_buyer_access_token(tokens[0], required_scope="pivota.checkout")
            except buyer_access_token.BuyerTokenError:
                verified = buyer_access_token.verify_buyer_access_token(tokens[0], required_scope="pivota.discovery")
        if "pivota.discovery" in verified.scopes and len(verified.scopes) != 1:
            raise denied
        # Signature already verified above: read the claims it does not return, for exact equality.
        claims = jwt.decode(tokens[0], options={"verify_signature": False})
        issuer = mcp_oauth_as.issuer()
        sub = verified.account_id
        client = verified.client_id
        if gemini:
            if (client != row.client or mcp_open_discovery.reserved_resource(resource)
                    or claims.get("scope") != mcp_open_discovery.SCOPE or "scp" in claims
                    or claims.get("azp", client) != client
                    or not agent_rollout.gemini_reviewer(agent, issuer, client, sub)):
                raise denied
            expected_agent = row.agent
        else:
            expected_agent = purchase_agent_id(client)
        if not gemini and expected_agent and agent_rollout.url_pilot(expected_agent):
            # Scope sets lose duplicates and whitespace. Inspect the signed claims.
            if (agent_rollout.profile(expected_agent).mode != "url_pilot" or not url_resource_allowed(resource)
                    or claims.get("scope") != "pivota.checkout" or "scp" in claims
                    or claims.get("azp", client) != client or sub != sub.strip()):
                raise denied
        if (not expected_agent or claims.get("aud") != resource or claims.get("client_id") != client
                or claims.get("sub") != sub
                or not isinstance(claims.get("jti"), str) or not claims["jti"]):
            raise denied
    except (buyer_access_token.BuyerTokenError, jwt.PyJWTError, mcp_oauth_as.McpOAuthAsError, ValueError, TypeError,
            KeyError):
        raise denied from None
    agent = await issuing_agent_assertion.agent_for_oauth_client(issuer, client)
    if agent != expected_agent or agent != str(context.agent_id):
        raise denied
    # Reviewers may present the host's default checkout scope. Authorize
    # discovery separately in permits(). Owner polling still checks scope
    # and the exact owner, even after reviewer or pilot access expires.
    # Isolation from ordinary partner subjects and between client registrations.
    ref = hashlib.sha256(json.dumps([issuer, client, sub]).encode()).hexdigest()
    if gemini:
        return GeminiReviewer(agent_user_ref="mcp_" + ref, issuer=issuer, subject=sub, client_id=client)
    return OAuthBuyer(agent_user_ref="mcp_" + ref, issuer=issuer, subject=sub, client_id=client,
                      checkout_scope="pivota.checkout" in verified.scopes,
                      pilot=agent_rollout.pilot(agent, issuer, client, sub))


def hosted_terms():
    cfg = purchase_consent.config()
    if (cfg and purchase_consent.gate_on() and purchase_consent.write_ready()
            and os.getenv("AGENPAS_INTERNAL_READ_ENABLED", "").lower() in {"1", "true", "on", "yes"}):
        return cfg.terms_version
    return None

"""
MCP OAuth Authorization Server — protocol flow over a pluggable store.

Holds the authorization-code grant + refresh logic so it can be unit-tested end-to-end with an
in-memory store (no DB). The router (routes/mcp_oauth_as.py) provides a Postgres-backed store and
the HTTP/login/consent glue. FAIL CLOSED on every error.

Codes and refresh tokens are stored ONLY as sha256 hashes (a DB leak must not yield usable creds).
"""

from __future__ import annotations

import os
import re
import time
from threading import Lock
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol

from services import mcp_oauth_as as core, mcp_open_discovery as discovery
from db.mcp_open_discovery import RegistrationLimited
from services import agent_rollout, issuing_agent_assertion, url_pilot_registry as isolated
from services.mcp_purchase_clients import (
    purchase_agent_id, reserved_url_client, url_callback_allowed, url_resource_allowed,
)


class OAuthFlowError(Exception):
    def __init__(self, error: str, description: str = "", status: int = 400):
        super().__init__(description or error)
        self.error = error  # OAuth error code, e.g. invalid_grant
        self.description = description
        self.status = status


# --------------------------------------------------------------------------- store

class OAuthStore(Protocol):
    async def discovery_grant(self, client_id, account): ...
    async def discovery_account(self, client_id, grant_id): ...
    async def discovery_apps(self, account): ...
    async def revoke_discovery(self, account, client_id, grant_id): ...
    async def save_client(self, record: Dict[str, Any]) -> None: ...
    async def save_discovery_client(self, record: Dict[str, Any], origin: str) -> None: ...
    async def get_client(self, client_id: str) -> Optional[Dict[str, Any]]: ...
    async def save_code(self, code_hash: str, data: Dict[str, Any]) -> None: ...
    async def get_code(self, code_hash: str) -> Optional[Dict[str, Any]]: ...
    async def consume_code(self, code_hash: str) -> bool:
        """Atomically mark a code consumed; return False if already consumed/missing."""
        ...
    async def save_refresh(self, token_hash: str, data: Dict[str, Any]) -> None: ...
    async def get_refresh(self, token_hash: str) -> Optional[Dict[str, Any]]: ...
    async def revoke_refresh(self, token_hash: str) -> bool:
        """Atomically revoke a refresh token. Only the first caller can rotate it."""
        ...


@dataclass
class InMemoryStore:
    clients: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    codes: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    consumed: set = field(default_factory=set)
    refresh: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    grants: Dict[tuple, str] = field(default_factory=dict)
    inactive: set = field(default_factory=set)

    async def discovery_grant(self, client_id, account):
        if account in self.inactive:
            return None
        return self.grants.setdefault((account, client_id), discovery.new_grant_id())

    async def discovery_account(self, client_id, grant_id):
        return next((a for (a, c), g in self.grants.items()
                     if g == grant_id and c == client_id and a not in self.inactive), None)

    async def discovery_apps(self, account):
        return [dict(self.clients[c], grant_id=g) for (a, c), g in self.grants.items() if a == account]

    async def revoke_discovery(self, account, client_id, grant_id):
        key = (account, client_id)
        if self.grants.get(key) == grant_id:
            del self.grants[key]

    registrations: Dict[str, tuple] = field(default_factory=dict)
    registration_lock: Lock = field(default_factory=Lock)

    async def save_discovery_client(self, record, origin):
        with self.registration_lock:
            now = _now()
            counts = {}
            for name, (seconds, maximum) in discovery.LIMITS.items():
                key = discovery.quota_key(name, origin)
                window = now // seconds
                old, hits = self.registrations.get(key, (window, 0))
                count = (hits if old == window else 0) + 1
                if count > maximum:
                    raise RegistrationLimited(name)
                counts[key] = (window, count)
            self.registrations = {k: v for k, v in self.registrations.items()
                                  if k in ("day", "minute") or v[0] == now // (86400 if k.startswith("day:") else 60)}
            self.registrations.update(counts)
            self.clients[record["client_id"]] = dict(record)

    async def save_client(self, record):
        self.clients[record["client_id"]] = dict(record)

    async def get_client(self, client_id):
        if discovery.discovery_client(client_id) and not discovery.resource():
            return None  # Match the SQL store when discovery is off.
        c = self.clients.get(client_id)
        return dict(c) if c and not c.get("disabled_at") else None

    async def save_code(self, code_hash, data):
        self.codes[code_hash] = dict(data)

    async def get_code(self, code_hash):
        c = self.codes.get(code_hash)
        return dict(c) if c else None

    async def consume_code(self, code_hash):
        if code_hash in self.consumed or code_hash not in self.codes:
            return False
        self.consumed.add(code_hash)
        return True

    async def save_refresh(self, token_hash, data):
        self.refresh[token_hash] = dict(data)

    async def get_refresh(self, token_hash):
        r = self.refresh.get(token_hash)
        return dict(r) if r else None

    async def revoke_refresh(self, token_hash):
        return self.refresh.pop(token_hash, None) is not None


def _now() -> int:
    return int(time.time())


AUTH_CODE_TTL_SECONDS = 300
REFRESH_TTL_SECONDS = 60 * 60 * 24 * 30


# --------------------------------------------------------------------------- DCR

async def register_client(
    store: OAuthStore, body: Dict[str, Any], *, discovery_origin: Optional[str] = None
) -> Dict[str, Any]:
    if discovery_origin is not None:
        if not discovery.resource() or not re.fullmatch("[a-f0-9]{64}", discovery_origin):
            raise core.McpOAuthAsError("discovery unavailable")
        shaped = discovery.registration(body)
    else:
        shaped = core.shape_registration_request(body)
    record = {
        "client_id": shaped.client_id,
        "client_secret_hash": core.hash_secret(shaped.client_secret) if shaped.client_secret else None,
        "redirect_uris": list(shaped.redirect_uris),
        "token_endpoint_auth_method": shaped.token_endpoint_auth_method,
        "client_name": shaped.client_name,
        "created_at": _now(),
    }
    if discovery_origin is not None:
        await store.save_discovery_client(record, discovery_origin)
    else:
        await store.save_client(record)
    out = {
        "client_id": shaped.client_id,
        "redirect_uris": shaped.redirect_uris,
        "token_endpoint_auth_method": shaped.token_endpoint_auth_method,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    }
    if discovery_origin is not None:
        out["scope"] = discovery.SCOPE
        if shaped.client_secret:
            out["client_secret_expires_at"] = 0
    if shaped.client_name:
        out["client_name"] = shaped.client_name
    if shaped.client_secret:
        out["client_secret"] = shaped.client_secret  # returned ONCE, only the hash is stored
    return out


# --------------------------------------------------------------------------- authorize

def url_client(client_id):
    """Reserved clients never fall back to ordinary OAuth, even during rollback."""
    if reserved_url_client(client_id):
        return True
    agent = purchase_agent_id(client_id)
    return bool(agent and agent_rollout.url_pilot(agent))


async def check_url_grant(client_id, client, grant, *, params=None, subject=None):
    """Validate raw values before normalization, code consumption or rotation."""
    gemini = isolated.gemini_client(client_id)
    review = isolated.gemini_binding(client_id) if gemini else None
    if gemini and (not review or os.getenv("MCP_OAUTH_AS_ENABLED") != "1"
                   or not discovery._https(os.getenv("MCP_OAUTH_AS_ISSUER", ""), path="")):
        raise OAuthFlowError("invalid_client", status=401)
    agent = review.agent if gemini else purchase_agent_id(client_id)
    if (os.getenv("MCP_PURCHASE_OAUTH_ENABLED") != "1" or not agent
            or (not gemini and agent_rollout.profile(agent).mode != "url_pilot") or not client
            or client.get("client_id") != client_id or not client.get("client_secret_hash")
            or client.get("token_endpoint_auth_method") not in ("client_secret_basic", "client_secret_post")):
        raise OAuthFlowError("invalid_client", status=401)
    callbacks = client.get("redirect_uris")
    if (not url_callback_allowed(callbacks) or (gemini and not isolated.gemini_provisionable(agent, callbacks))
            or grant.get("redirect_uri", callbacks[0]) != callbacks[0]
            or (params is not None and params.get("redirect_uri", callbacks[0]) != callbacks[0])):
        raise OAuthFlowError("invalid_request", "invalid URL pilot callback")
    if gemini:
        resource = isolated.GEMINI_RESOURCE
        if not core.gemini_resource_enabled():
            raise OAuthFlowError("invalid_target")
    else:
        resource = os.getenv("MCP_PURCHASE_RESOURCE", "")
        if not url_resource_allowed(resource) or resource not in core.allowed_resources():
            raise OAuthFlowError("invalid_target")
    if (discovery.reserved_resource(resource) or grant.get("resource") != resource
            or (params is not None and params.get("resource", resource) != resource)):
        raise OAuthFlowError("invalid_target")
    scope = discovery.SCOPE if gemini else "pivota.checkout"
    if (grant.get("scope") != scope or (params is not None and params.get("scope", scope) != scope)):
        raise OAuthFlowError("invalid_scope")
    if subject is not None and (not isinstance(subject, str) or not subject or subject != subject.strip()
                                or core.is_guest_subject(subject)):
        raise OAuthFlowError("invalid_grant")
    if gemini and subject is not None and not agent_rollout.gemini_reviewer(
            agent, core.issuer(), client_id, subject):
        raise OAuthFlowError("access_denied", status=403)
    if await issuing_agent_assertion.agent_for_oauth_client(core.issuer(), client_id) != agent:
        raise OAuthFlowError("invalid_client", status=401)


async def validate_authorization_request(store: OAuthStore, params: Dict[str, Any]) -> Dict[str, Any]:
    """Validate an /authorize request BEFORE the user logs in / consents. Returns normalized params."""
    if str(params.get("response_type") or "").strip() != "code":
        raise OAuthFlowError("unsupported_response_type", "only response_type=code is supported")
    client_id = str(params.get("client_id") or "")
    client = await store.get_client(client_id)
    if not client:
        raise OAuthFlowError("invalid_client", "unknown client_id", status=401)
    redirect_uri = str(params.get("redirect_uri") or "")
    if redirect_uri not in (client.get("redirect_uris") or []):
        # never redirect to an unregistered URI
        raise OAuthFlowError("invalid_request", "redirect_uri does not match a registered value")
    code_challenge = str(params.get("code_challenge") or "").strip()
    method = str(params.get("code_challenge_method") or "").strip().upper()
    if not code_challenge or method != "S256":
        raise OAuthFlowError("invalid_request", "PKCE code_challenge with S256 is required")
    resource = str(params.get("resource") or "").strip()
    if not resource:
        raise OAuthFlowError("invalid_target", "resource (RFC 8707) is required")
    if url_client(client_id):
        if (params.get("code_challenge_method") != "S256"
                or not re.fullmatch(r"[A-Za-z0-9_-]{43}", params.get("code_challenge") or "")):
            raise OAuthFlowError("invalid_request", "invalid PKCE challenge")
        await check_url_grant(client_id, client, params)
    is_open = discovery.discovery_client(client_id)
    if is_open:
        if not discovery.valid_grant(client_id, resource, discovery.SCOPE):
            raise OAuthFlowError("invalid_target", "unavailable discovery resource")
        if params.get("scope", discovery.SCOPE) != discovery.SCOPE:
            raise OAuthFlowError("invalid_scope", "discovery only")
        if not discovery.valid_callback(redirect_uri) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", code_challenge):
            raise OAuthFlowError("invalid_request", "invalid discovery redirect or challenge")
    elif isolated.gemini_client(client_id):
        # check_url_grant above checked the unnormalized value, scope and registration.
        if resource != isolated.GEMINI_RESOURCE:
            raise OAuthFlowError("invalid_target")
    elif discovery.reserved_resource(resource) or resource not in core.allowed_resources():
        # exact-match allowlist; unset MCP_OAUTH_AS_ALLOWED_RESOURCES allows nothing
        raise OAuthFlowError("invalid_target", "resource is not an allowed audience")
    default_scope = discovery.SCOPE if is_open else " ".join(core.DEFAULT_SCOPES)
    scope = str(params.get("scope") or "").strip() or default_scope
    unsupported = [s for s in scope.split() if s not in core.SUPPORTED_SCOPES]
    if unsupported:
        # refuse unknown scopes outright rather than silently dropping them, so a client
        # never believes it holds a scope the AS won't grant
        raise OAuthFlowError("invalid_scope", f"unsupported scope(s): {' '.join(unsupported)}")
    return {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": code_challenge,
        "scope": scope,
        "resource": resource,
        "state": str(params.get("state") or ""),
    }


async def issue_authorization_code(
    store: OAuthStore, *, validated: Dict[str, Any], subject: str, now: Optional[int] = None
) -> str:
    """Called AFTER the buyer has authenticated and consented. Returns the opaque code."""
    if not subject:
        raise OAuthFlowError("access_denied", "no authenticated subject", status=401)
    if validated["resource"] == isolated.GEMINI_RESOURCE and not isolated.gemini_client(validated["client_id"]):
        raise OAuthFlowError("invalid_target")
    if url_client(validated["client_id"]):
        client = await store.get_client(validated["client_id"])
        await check_url_grant(validated["client_id"], client, validated, subject=subject)
    now = now or _now()
    code = core.new_authorization_code()
    # Clamp to what this subject may hold. A guest subject is stripped of pivota.account here —
    # the stored code (and every token minted from it, incl. refreshes) carries only the
    # clamped scope, so the reduction cannot be undone downstream.
    scopes = validated["scope"].split()
    if "pivota.discovery" in scopes and (core.is_guest_subject(subject) or scopes != ["pivota.discovery"]):
        raise OAuthFlowError("invalid_scope", "discovery requires its own signed-in grant")
    if discovery.discovery_client(validated["client_id"]):
        client = await store.get_client(validated["client_id"])
        if (not client or not discovery.valid_callback(validated["redirect_uri"])
                or validated["redirect_uri"] not in client["redirect_uris"]
                or not discovery.valid_grant(validated["client_id"], validated["resource"], validated["scope"], subject)):
            raise OAuthFlowError("access_denied", "discovery unavailable")
        subject = await store.discovery_grant(validated["client_id"], subject)
        if not subject:
            raise OAuthFlowError("access_denied", "discovery unavailable")
    granted_scope = core.clamp_scope_for_subject(validated["scope"], subject)
    await store.save_code(
        core.hash_secret(code),
        {
            "client_id": validated["client_id"],
            "redirect_uri": validated["redirect_uri"],
            "code_challenge": validated["code_challenge"],
            "scope": granted_scope,
            "resource": validated["resource"],
            "subject": subject,
            "expires_at": now + AUTH_CODE_TTL_SECONDS,
            "created_at": now,
        },
    )
    return code


# --------------------------------------------------------------------------- token

def _authenticate_client(client: Dict[str, Any], provided_secret: Optional[str]) -> None:
    method = client.get("token_endpoint_auth_method") or "none"
    if method == "none":
        return  # public client; PKCE is the proof
    if not provided_secret or not client.get("client_secret_hash"):
        raise OAuthFlowError("invalid_client", "client authentication required", status=401)
    import secrets as _s
    if not _s.compare_digest(core.hash_secret(provided_secret), client["client_secret_hash"]):
        raise OAuthFlowError("invalid_client", "bad client secret", status=401)


def _check_token_request(client_id, params, grant):
    # Reject stale codes, refresh records and explicit retargets before consumption.
    gemini = isolated.gemini_client(client_id)
    if not gemini and isolated.GEMINI_RESOURCE in (grant["resource"], params.get("resource")):
        raise OAuthFlowError("invalid_target")
    if not discovery.discovery_client(client_id):
        if discovery.reserved_resource(grant["resource"]) or discovery.reserved_resource(params.get("resource")):
            raise OAuthFlowError("invalid_target")
        resource = grant.get("resource")
        if gemini:
            # Both exchanges already validated the live client, reviewer and scope in
            # check_url_grant. The private audience is excluded from the shared list.
            if resource != isolated.GEMINI_RESOURCE or not core.gemini_resource_enabled():
                raise OAuthFlowError("invalid_target")
        elif not resource or resource not in core.allowed_resources():
            # Re-validate against MCP_OAUTH_AS_ALLOWED_RESOURCES so de-allowlisting an
            # audience immediately refuses code exchange and refresh-token rotation.
            raise OAuthFlowError("invalid_target", "resource is not an allowed audience")
        requested_resource = params.get("resource")
        if requested_resource is not None and requested_resource != resource:
            raise OAuthFlowError("invalid_target", "resource does not match granted audience")
        return
    if not re.fullmatch(r"mcpdg_[0-9a-f]{64}", grant.get("subject") or "") or not discovery.valid_grant(
        client_id, grant["resource"], grant["scope"], grant["subject"]
    ):
        raise OAuthFlowError("invalid_grant")
    if params.get("resource", grant["resource"]) != grant["resource"]:
        raise OAuthFlowError("invalid_target")
    if params.get("scope", discovery.SCOPE) != discovery.SCOPE:
        raise OAuthFlowError("invalid_scope")


async def exchange_authorization_code(
    store: OAuthStore, *, params: Dict[str, Any], client_secret: Optional[str] = None, now: Optional[int] = None
) -> Dict[str, Any]:
    now = now or _now()
    client_id = str(params.get("client_id") or "")
    code = str(params.get("code") or "").strip()
    redirect_uri = str(params.get("redirect_uri") or "")
    code_verifier = str(params.get("code_verifier") or "").strip()

    client = await store.get_client(client_id)
    if not client:
        raise OAuthFlowError("invalid_client", "unknown client_id", status=401)
    _authenticate_client(client, client_secret)

    code_hash = core.hash_secret(code)
    record = await store.get_code(code_hash)
    if not record:
        raise OAuthFlowError("invalid_grant", "unknown or expired code")
    # Bindings: code must match the client + redirect_uri it was issued for.
    if record["client_id"] != client_id:
        raise OAuthFlowError("invalid_grant", "code was issued to a different client")
    if record["redirect_uri"] != redirect_uri:
        raise OAuthFlowError("invalid_grant", "redirect_uri mismatch")
    if int(record["expires_at"]) < now:
        raise OAuthFlowError("invalid_grant", "authorization code expired")
    if url_client(client_id):
        if (not isinstance(params.get("code_verifier"), str)
                or not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", params["code_verifier"])
                or not record.get("subject")):
            raise OAuthFlowError("invalid_grant")
        await check_url_grant(client_id, client, record, params=params, subject=record["subject"])
    _check_token_request(client_id, params, record)
    if discovery.discovery_client(client_id) and not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", code_verifier):
        raise OAuthFlowError("invalid_grant", "invalid code verifier")
    if not core.verify_pkce(code_verifier=code_verifier, code_challenge=record["code_challenge"]):
        raise OAuthFlowError("invalid_grant", "PKCE verification failed")
    # single-use: atomic consume AFTER all checks
    if not await store.consume_code(code_hash):
        raise OAuthFlowError("invalid_grant", "authorization code already used")

    return await _mint_grant(store, subject=record["subject"], resource=record["resource"],
                             scope=record["scope"], client_id=client_id, now=now)


async def exchange_refresh_token(
    store: OAuthStore, *, params: Dict[str, Any], client_secret: Optional[str] = None, now: Optional[int] = None
) -> Dict[str, Any]:
    now = now or _now()
    client_id = str(params.get("client_id") or "")
    refresh_token = str(params.get("refresh_token") or "").strip()
    client = await store.get_client(client_id)
    if not client:
        raise OAuthFlowError("invalid_client", "unknown client_id", status=401)
    _authenticate_client(client, client_secret)

    rt_hash = core.hash_secret(refresh_token)
    rec = await store.get_refresh(rt_hash)
    if not rec or rec["client_id"] != client_id:
        raise OAuthFlowError("invalid_grant", "unknown refresh token")
    if int(rec["expires_at"]) < now:
        raise OAuthFlowError("invalid_grant", "refresh token expired")
    if url_client(client_id):
        if not rec.get("subject"):
            raise OAuthFlowError("invalid_grant")
        await check_url_grant(client_id, client, rec, params=params, subject=rec["subject"])
    _check_token_request(client_id, params, rec)
    # Concurrent requests can both read the old grant. Only the winner may mint its successor.
    if not await store.revoke_refresh(rt_hash):
        raise OAuthFlowError("invalid_grant", "unknown refresh token")
    return await _mint_grant(store, subject=rec["subject"], resource=rec["resource"],
                             scope=rec["scope"], client_id=client_id, now=now)


async def _mint_grant(store, *, subject, resource, scope, client_id, now) -> Dict[str, Any]:
    scope_list = scope.split() if isinstance(scope, str) else list(scope or [])
    # RFC 9068 `client_id`: which registered OAuth client this grant was issued to. The gateway reads
    # it to credit links issued over MCP to the agent the client's redirect origin is registered to
    # (ADR-025 D1; services/issuing_agent_assertion.py). Registered claims cannot be overridden.
    is_open = discovery.discovery_client(client_id)
    if is_open and not discovery.valid_grant(client_id, resource, scope, subject):
        raise OAuthFlowError("invalid_grant")
    public_subject = subject
    if is_open:
        account = await store.discovery_account(client_id, subject)
        if not account or core.is_guest_subject(account):
            raise OAuthFlowError("invalid_grant")
        public_subject = discovery.buyer_subject(account)
    ttl = discovery.TTL if is_open or isolated.gemini_client(client_id) else core.ACCESS_TOKEN_TTL_SECONDS_DEFAULT
    access_token = core.mint_access_token(
        discovery_only=is_open, ttl_seconds=ttl,
        subject=public_subject, audience=resource, scope=scope_list, extra_claims={"client_id": client_id}
    )
    refresh_token = core.new_refresh_token()
    await store.save_refresh(
        core.hash_secret(refresh_token),
        {
            "client_id": client_id,
            "subject": subject,
            "resource": resource,
            "scope": scope,
            "expires_at": now + REFRESH_TTL_SECONDS,
            "created_at": now,
        },
    )
    return {
        "access_token": access_token,
        "token_type": "Bearer",
        "expires_in": ttl,
        "refresh_token": refresh_token,
        "scope": scope,
    }

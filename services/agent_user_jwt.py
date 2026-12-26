"""
Agent-tools user identity JWT verification (agent_user_jwt -> agent_user_ref).

Threat model:
- Requests are authenticated at the *agent* level via Agent API key.
- The *end-user* identity is supplied by the Agent tools surface (frontend/backend) as a JWT.
- Pivota must verify this JWT via JWKS before using it for authorization, attribution, or audit.

JWKS URLs (a registered issuer's ``jwks_uri``, and the global AGENT_USER_JWKS_URL) are fetched at use time
through services/pinned_fetch.py in its production mode (``refuse_prod_targets=False``): https on 443, the name
resolved once, every address public (no private, CGNAT, loopback, link-local/metadata, ULA, or IPv4 hidden in
IPv6), the connection pinned to a checked address, no redirect, no proxy from the env, one deadline
(AGENT_USER_JWKS_HTTP_TIMEOUT_SECONDS, default 5 s, at most pinned_fetch.MAX_DEADLINE_SECONDS) and a body cap
(JWKS_MAX_BYTES). A name whose DNS was changed after registration to point at an internal address (rebinding)
is refused. The sandbox-only rules (prod-reference host names, refused load-balancer digests) do not apply: a
legitimately registered issuer may serve its JWKS from a Pivota or AgenPaz host. A failed fetch is one message,
"Failed to fetch JWKS"; pinned_fetch logs the reason.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
from dataclasses import dataclass, replace
from typing import Any, Dict, Iterable, Optional, Tuple

import jwt
from jwt import algorithms

from services import pinned_fetch

logger = logging.getLogger(__name__)

#: A JWKS bigger than this is not a key set (large public IdPs publish a few KiB to a few tens of KiB).
JWKS_MAX_BYTES = 256 * 1024
JWKS_DEFAULT_TIMEOUT_SECONDS = 5.0
FETCH_FAILED = "Failed to fetch JWKS"


@dataclass(frozen=True)
class AgentUserIdentity:
    agent_user_ref: str
    issuer: Optional[str]
    subject: Optional[str]
    claims: Dict[str, Any]
    federated_agent_id: Optional[str] = None
    conflicting_subject_alias: bool = False


class AgentUserJwtError(Exception):
    pass


_JWKS_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}


def _env_list(name: str) -> Optional[list[str]]:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return None
    return [p.strip() for p in raw.split(",") if p.strip()]


def _get_allowed_algs() -> list[str]:
    return _env_list("AGENT_USER_JWT_ALGS") or ["RS256"]


def _get_expected_issuers() -> Optional[list[str]]:
    return _env_list("AGENT_USER_JWT_ISSUERS") or _env_list("AGENT_USER_JWT_ISSUER")


def _get_expected_audience() -> Optional[str]:
    aud = (os.getenv("AGENT_USER_JWT_AUDIENCE") or "").strip()
    return aud or None


def _jwks_sources() -> list[Tuple[str, str]]:
    sources: list[Tuple[str, str]] = []
    jwks_json = (os.getenv("AGENT_USER_JWKS_JSON") or "").strip()
    jwks_file = (os.getenv("AGENT_USER_JWKS_FILE") or "").strip()
    jwks_url = (os.getenv("AGENT_USER_JWKS_URL") or "").strip()
    if jwks_json:
        sources.append(("json", jwks_json))
    if jwks_file:
        sources.append(("file", jwks_file))
    if jwks_url:
        sources.append(("url", jwks_url))
    return sources


def _load_jwks(*, refresh: bool = False, sources: Optional[list[Tuple[str, str]]] = None) -> Dict[str, Any]:
    if sources is None:
        sources = _jwks_sources()
    if not sources:
        raise AgentUserJwtError(
            "Missing JWKS configuration (set AGENT_USER_JWKS_URL or AGENT_USER_JWKS_JSON or AGENT_USER_JWKS_FILE)"
        )

    ttl_s = float(os.getenv("AGENT_USER_JWKS_TTL_SECONDS") or "600")
    now = time.time()

    # Cache by the first configured source to keep behavior deterministic.
    cache_key = f"{sources[0][0]}:{sources[0][1]}"
    if not refresh:
        cached = _JWKS_CACHE.get(cache_key)
        if cached:
            expires_at, jwks = cached
            if expires_at > now:
                return jwks

    kind, value = sources[0]
    if kind == "json":
        jwks = json.loads(value)
    elif kind == "file":
        with open(value, "r", encoding="utf-8") as f:
            jwks = json.load(f)
    elif kind == "url":
        jwks = _fetch_jwks_url_blocking(value)
    else:
        raise AgentUserJwtError("Unsupported JWKS source")

    if not isinstance(jwks, dict) or not isinstance(jwks.get("keys"), list):
        raise AgentUserJwtError("Invalid JWKS format: expected {keys: []}")

    _JWKS_CACHE[cache_key] = (now + ttl_s, jwks)
    return jwks


def _iter_jwk_candidates(jwks: Dict[str, Any], *, kid: Optional[str]) -> Iterable[Dict[str, Any]]:
    keys = jwks.get("keys") or []
    if not isinstance(keys, list):
        return []
    if kid:
        return [k for k in keys if isinstance(k, dict) and k.get("kid") == kid]
    # If no kid provided, allow only when there's exactly one key to avoid ambiguous verification.
    dict_keys = [k for k in keys if isinstance(k, dict)]
    return dict_keys if len(dict_keys) == 1 else []


def _public_key_from_jwk(jwk_dict: Dict[str, Any]):
    try:
        kty = jwk_dict.get("kty")
        jwk_json = json.dumps(jwk_dict)
        if kty == "RSA":
            return algorithms.RSAAlgorithm.from_jwk(jwk_json)
        if kty == "EC":
            return algorithms.ECAlgorithm.from_jwk(jwk_json)
        if kty == "OKP" and hasattr(algorithms, "OKPAlgorithm"):
            return algorithms.OKPAlgorithm.from_jwk(jwk_json)
    except Exception as e:
        raise AgentUserJwtError("Failed to parse JWK") from e
    raise AgentUserJwtError("Unsupported JWK kty")


def _normalize_agent_user_ref(*, issuer: Optional[str], raw_ref: str) -> str:
    ref = (raw_ref or "").strip()
    if not ref:
        raise AgentUserJwtError("Missing agent user reference")
    iss = (issuer or "").strip()
    if not iss:
        return ref
    # Prevent accidental double-prefixing if caller already embeds issuer.
    if ref.startswith(f"{iss}:"):
        return ref
    return f"{iss}:{ref}"


def verify_agent_user_jwt(token: str) -> AgentUserIdentity:
    """
    Verify an agent-user JWT against the GLOBAL (env-configured) issuer and return a stable
    agent_user_ref. For a per-agent (federated) issuer use `verify_agent_user_jwt_for_agent`.

    Required env (one of):
    - AGENT_USER_JWKS_URL
    - AGENT_USER_JWKS_JSON
    - AGENT_USER_JWKS_FILE

    Optional env:
    - AGENT_USER_JWT_ISSUER / AGENT_USER_JWT_ISSUERS (comma-separated)
    - AGENT_USER_JWT_AUDIENCE
    - AGENT_USER_JWT_ALGS (comma-separated, default RS256)
    """
    return _verify_against(
        token,
        jwks_sources=None,
        expected_issuers=_get_expected_issuers(),
        expected_audience=_get_expected_audience(),
        allowed_algs=_get_allowed_algs(),
    )


def _peek_unverified_issuer(token: str) -> Optional[str]:
    """The `iss` claim WITHOUT verification — only ever used to SELECT a registered binding; the
    signature is then checked against that binding's pinned JWKS and iss is re-checked there."""
    try:
        claims = jwt.decode(token, options={"verify_signature": False, "verify_exp": False})
    except Exception:
        return None
    iss = claims.get("iss") if isinstance(claims, dict) else None
    return iss if isinstance(iss, str) and iss.strip() else None


async def verify_agent_user_jwt_for_agent(token: str, agent_id: Optional[str]) -> AgentUserIdentity:
    """
    Verify an agent-user JWT for a SPECIFIC calling agent.

    Order: if the token's (unverified) `iss` is an ACTIVE issuer registered to `agent_id`
    (db.agent_identity_issuers), verify against THAT binding — its JWKS, audience and alg
    allowlist. Otherwise fall back to the global env issuer. A token from an issuer registered to
    a DIFFERENT agent never matches here and is not accepted by the fallback either (unless ops
    also configured it globally), which is the binding this exists to enforce.
    """
    token = (token or "").strip()
    if not token:
        raise AgentUserJwtError("Missing token")
    if agent_id:
        iss = _peek_unverified_issuer(token)
        # A GLOBAL issuer is verified by the global verifier, never by a binding — a binding for such
        # an issuer cannot be registered (reserved), and this check holds even if one existed.
        from db.agent_identity_issuers import get_active_issuer, is_global_issuer  # late import: db layer

        if iss and not is_global_issuer(iss):
            binding = await get_active_issuer(str(agent_id), iss)
            if binding:
                jwks_uri = binding["jwks_uri"]
                # Async dereference: the URL is agent-supplied now, so it must never block the loop,
                # and an unknown `kid` may force ONE refresh per URL per window, not one per request.
                jwks = await _load_remote_jwks_async(jwks_uri)
                try:
                    kid = (jwt.get_unverified_header(token).get("kid") or "").strip() or None
                except Exception as e:
                    raise AgentUserJwtError("Invalid JWT header") from e
                if not list(_iter_jwk_candidates(jwks, kid=kid)):
                    # Unknown kid: ONE rate-capped async refresh, then verify against whatever we hold.
                    jwks = await _load_remote_jwks_async(jwks_uri, refresh=True)
                verified = _verify_against(
                    token,
                    jwks_sources=[("url", jwks_uri)],
                    preloaded_jwks=jwks,
                    refresh_jwks=lambda jwks=jwks: jwks,
                    expected_issuers=[binding["issuer"]],
                    expected_audience=binding["audience"],
                    allowed_algs=[a for a in (binding.get("algs") or []) if _ALLOWED_ALG_RE.match(str(a))] or ["RS256"],
                    authorized_party=binding.get("authorized_party"),
                    required_scopes=binding.get("required_scopes"),
                    require_claims=FEDERATED_REQUIRED_CLAIMS,
                    max_age_seconds=_federated_max_age_seconds(),
                )
                return replace(verified, federated_agent_id=str(agent_id))
    return await _verify_global_async(token)


# ── federated JWKS loading (async, bounded) ───────────────────────────────────

FEDERATED_REQUIRED_CLAIMS = ("iss", "sub", "aud", "exp", "iat")
_ALLOWED_ALG_RE = re.compile(r"^(?:RS|PS|ES)\d{3}$|^EdDSA$")
_JWKS_REFRESH_MIN_INTERVAL_SECONDS = 60.0
_JWKS_LAST_REFRESH: Dict[str, float] = {}


def _federated_max_age_seconds() -> float:
    try:
        return max(60.0, float(os.getenv("AGENT_FEDERATED_JWT_MAX_AGE_SECONDS") or "3600"))
    except ValueError:
        return 3600.0


async def _load_remote_jwks_async(url: str, *, refresh: bool = False) -> Dict[str, Any]:
    cache_key = f"url:{url}"
    ttl_s = float(os.getenv("AGENT_USER_JWKS_TTL_SECONDS") or "600")
    now = time.time()
    if not refresh:
        cached = _JWKS_CACHE.get(cache_key)
        if cached and cached[0] > now:
            return cached[1]
    if refresh:
        last = _JWKS_LAST_REFRESH.get(url, 0.0)
        if now - last < _JWKS_REFRESH_MIN_INTERVAL_SECONDS:
            cached = _JWKS_CACHE.get(cache_key)
            if cached:
                return cached[1]
        _JWKS_LAST_REFRESH[url] = now
    jwks = await _fetch_jwks_url(url)
    _JWKS_CACHE[cache_key] = (now + ttl_s, jwks)
    return jwks


def _jwks_timeout_seconds() -> float:
    """AGENT_USER_JWKS_HTTP_TIMEOUT_SECONDS as one deadline for the whole fetch: unset, unparseable, not finite
    or not positive is the default; more than pinned_fetch.MAX_DEADLINE_SECONDS is that maximum."""
    try:
        value = float(os.getenv("AGENT_USER_JWKS_HTTP_TIMEOUT_SECONDS") or JWKS_DEFAULT_TIMEOUT_SECONDS)
    except ValueError:
        return JWKS_DEFAULT_TIMEOUT_SECONDS
    if not math.isfinite(value) or value <= 0:
        return JWKS_DEFAULT_TIMEOUT_SECONDS
    return min(value, pinned_fetch.MAX_DEADLINE_SECONDS)


async def _fetch_jwks_url(url: str) -> Dict[str, Any]:
    """One pinned GET of a JWKS URL (production mode; see the module docstring), parsed and shape-checked."""
    try:
        raw = await pinned_fetch.fetch(url, refuse_prod_targets=False, deadline=_jwks_timeout_seconds(),
                                       max_bytes=JWKS_MAX_BYTES)
    except pinned_fetch.PinnedFetchRefused:
        raise AgentUserJwtError(FETCH_FAILED) from None
    try:
        jwks = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise AgentUserJwtError("Invalid JWKS JSON") from e
    if not isinstance(jwks, dict) or not isinstance(jwks.get("keys"), list):
        raise AgentUserJwtError("Invalid JWKS format: expected {keys: []}")
    return jwks


def _fetch_jwks_url_blocking(url: str) -> Dict[str, Any]:
    """The synchronous verifier's URL fetch: the same pinned fetch, run to completion when no event loop is
    running in this thread. Inside a running loop it refuses rather than block the loop: request handlers use
    ``verify_agent_user_jwt_for_agent``, which fetches asynchronously."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_fetch_jwks_url(url))
    logger.warning("agent_user_jwt: the synchronous verifier was called inside an event loop with a JWKS URL; "
                   "use verify_agent_user_jwt_for_agent")
    raise AgentUserJwtError(FETCH_FAILED)


async def _verify_global_async(token: str) -> AgentUserIdentity:
    """The global (env) issuer from inside the event loop. A JWKS URL is fetched asynchronously, with the same
    TTL cache as the synchronous loader and the federated path's rate-capped refresh for an unknown kid; a JSON
    or file JWKS goes through :func:`verify_agent_user_jwt` (no network)."""
    sources = _jwks_sources()
    if not sources or sources[0][0] != "url":
        return verify_agent_user_jwt(token)
    allowed_algs = _get_allowed_algs()
    _, kid = _checked_header(token, allowed_algs)  # a malformed token or refused alg causes no fetch
    url = sources[0][1]
    jwks = await _load_remote_jwks_async(url)
    if not list(_iter_jwk_candidates(jwks, kid=kid)):
        jwks = await _load_remote_jwks_async(url, refresh=True)
    return _verify_against(
        token,
        jwks_sources=sources,
        preloaded_jwks=jwks,
        refresh_jwks=lambda jwks=jwks: jwks,
        expected_issuers=_get_expected_issuers(),
        expected_audience=_get_expected_audience(),
        allowed_algs=allowed_algs,
    )


def _checked_header(token: str, allowed_algs: list[str]) -> Tuple[str, Optional[str]]:
    """``(alg, kid)`` from the unverified header, refusing a malformed header or an alg outside the allowlist."""
    try:
        unverified_header = jwt.get_unverified_header(token)
    except Exception as e:
        raise AgentUserJwtError("Invalid JWT header") from e

    alg = (unverified_header.get("alg") or "").strip()
    kid = (unverified_header.get("kid") or "").strip() or None
    if not alg or alg not in allowed_algs or not _ALLOWED_ALG_RE.match(alg):
        raise AgentUserJwtError("Unsupported JWT alg")
    return alg, kid


def _verify_against(
    token: str,
    *,
    jwks_sources: Optional[list[Tuple[str, str]]],
    expected_issuers: Optional[list[str]],
    expected_audience: Optional[str],
    allowed_algs: list[str],
    authorized_party: Optional[str] = None,
    required_scopes: Optional[list[str]] = None,
    preloaded_jwks: Optional[Dict[str, Any]] = None,
    refresh_jwks=None,
    require_claims: Tuple[str, ...] = ("exp",),
    max_age_seconds: Optional[float] = None,
) -> AgentUserIdentity:
    token = (token or "").strip()
    if not token:
        raise AgentUserJwtError("Missing token")

    alg, kid = _checked_header(token, allowed_algs)

    jwks = preloaded_jwks if preloaded_jwks is not None else _load_jwks(refresh=False, sources=jwks_sources)
    candidates = list(_iter_jwk_candidates(jwks, kid=kid))
    if not candidates:
        # Retry once with refreshed JWKS to handle rotation. The federated path supplies an async,
        # rate-capped refresher; the global path keeps its sync loader.
        if refresh_jwks is not None:
            jwks = refresh_jwks()
        else:
            jwks = _load_jwks(refresh=True, sources=jwks_sources)
        candidates = list(_iter_jwk_candidates(jwks, kid=kid))
    if not candidates:
        raise AgentUserJwtError("No matching JWKS key")

    single_issuer = expected_issuers[0] if expected_issuers and len(expected_issuers) == 1 else None

    last_err: Optional[Exception] = None
    for jwk_dict in candidates:
        try:
            key = _public_key_from_jwk(jwk_dict)
            claims = jwt.decode(
                token,
                key=key,
                algorithms=[alg],
                options={
                    "require": list(require_claims),
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_iat": True,
                    "verify_nbf": True,
                    "verify_aud": bool(expected_audience),
                    "verify_iss": bool(single_issuer),
                },
                audience=expected_audience,
                issuer=single_issuer,
            )
        except Exception as e:
            last_err = e
            continue
        if max_age_seconds is not None:
            iat = claims.get("iat")
            if not isinstance(iat, (int, float)) or (time.time() - float(iat)) > max_age_seconds:
                last_err = AgentUserJwtError("Token too old")
                continue

        issuer = claims.get("iss")
        # Even with a shared signing key and an unwisely broad global verifier,
        # a discovery-only credential can never serve as an agent-user assertion.
        if (isinstance(issuer, str) and issuer.endswith("/oauth/discovery")
                and str(claims.get("client_id", "")).startswith("mcpd_")):
            raise AgentUserJwtError("Discovery credential is not a buyer identity")
        if expected_issuers:
            if not issuer or issuer not in expected_issuers:
                last_err = AgentUserJwtError("Invalid issuer")
                continue
        if authorized_party:
            azp = claims.get("azp") if isinstance(claims.get("azp"), str) else claims.get("client_id")
            if azp != authorized_party:
                last_err = AgentUserJwtError("Token authorized party not allowed")
                continue
        if required_scopes:
            raw_scope = claims.get("scope")
            if isinstance(raw_scope, str):
                granted = set(raw_scope.split())
            elif isinstance(claims.get("scp"), list):
                granted = {str(x) for x in claims.get("scp")}
            else:
                granted = set()
            if not all(sc in granted for sc in required_scopes):
                last_err = AgentUserJwtError("Token missing a required scope")
                continue

        subject = claims.get("sub")
        raw_ref = (
            claims.get("agent_user_ref")
            or claims.get("agentUserRef")
            or claims.get("user_ref")
            or claims.get("userRef")
            or subject
            or claims.get("user_id")
            or claims.get("uid")
        )
        if not isinstance(raw_ref, str):
            raise AgentUserJwtError("Missing agent user ref claim")

        agent_user_ref = _normalize_agent_user_ref(issuer=issuer if isinstance(issuer, str) else None, raw_ref=raw_ref)
        return AgentUserIdentity(
            agent_user_ref=agent_user_ref,
            # Preserve legacy precedence, but let URL-only routes reject even a
            # contradictory lower-priority alias without exposing raw claims.
            conflicting_subject_alias=any(
                claims[key] not in (subject, f"{issuer}:{subject}")
                for key in ("agent_user_ref", "agentUserRef", "user_ref", "userRef") if key in claims
            ),
            issuer=issuer if isinstance(issuer, str) else None,
            subject=subject if isinstance(subject, str) else None,
            claims={k: v for k, v in (claims or {}).items() if k in {"iss", "sub", "aud", "exp", "iat", "nbf", "scope"}},
        )

    raise AgentUserJwtError("JWT verification failed") from last_err

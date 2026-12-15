"""Explicit local-only Agenzo token sandbox. No default origin, key or live factory.

The A2A testing host is an upper bound on egress, not evidence that a token
account is enabled there. A token-service origin and key must be supplied
separately. No agent, link or production worker constructs this transport.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time

import httpx

from config import platform
from services.payment_orchestration import a2a_rail, evonet_vic_wire as wire
from services.payment_orchestration import saved_card_evidence as evidence, vic_review_binding as review
from services.payment_orchestration.vic_provider import Request
from utils.runtime_safety import is_production_runtime


PREFIX = "AGENPAS_VIC_SANDBOX_"
# The token host's edge answers 403 text/html to a request with no User-Agent (measured 12-16 on the testing host:
# the same member GET is 403 without one and 200 with one). httpx.AsyncClient adds a default; a bare transport
# does not, so name the client explicitly. A fixed product token: no version, host or environment detail.
USER_AGENT = "pivota-backend"
REMEDIATION = "AGENPAS_VIC_REMEDIATION_ENABLED"


class Unavailable(Exception):
    """Never include a URL, body, secret or provider exception."""


def _get(name: str) -> str:
    return os.getenv(PREFIX + name, "")


def _wire_debug() -> bool:
    # httpcore may log complete response headers (including Location and
    # Set-Cookie) before we can reject even a redirect. Check effective
    # levels, including any inherited from an ancestor or the root logger.
    return any(logging.getLogger(name).isEnabledFor(logging.DEBUG)
               for name in ("httpcore.connection", "httpcore.http11", "httpcore.http2"))


def _origin() -> str:
    raw = _get("BASE_URL")
    if (os.getenv("PIVOTA_ENV") != "test" or platform.platform_env() != "test"
            or is_production_runtime()
            or platform.is_deployed({k: v for k, v in os.environ.items() if k != "PIVOTA_PLATFORM"})
            or any(os.getenv(k, "").strip().lower() not in ("", "test")
                   for k in ("ENVIRONMENT", "APP_ENV", "NODE_ENV"))
            or _get("ENABLED") != "1" or os.getenv("TEST_ALLOW_NETWORK") != "1"
            or _wire_debug() or os.getenv("SSLKEYLOGFILE") or not re.fullmatch(r"https://[a-z0-9.-]+", raw)
            or a2a_rail.validate_sandbox_base_url(raw) != raw):
        raise Unavailable
    return raw


def _key() -> str:
    # No fallback to the A2A credential or a production client.
    key = _get("API_KEY")
    if not re.fullmatch(r"[!-~]{16,512}", key):
        raise Unavailable
    return key


def _member() -> str:
    member = _get("MEMBER_ID")
    if not wire._identifier(member):
        raise Unavailable
    return member


def _allowed(action: str) -> bool:
    issuing = os.getenv(review.ENABLED) == "1" and os.getenv(evidence.ENABLED) == "1"
    remediation = os.getenv(REMEDIATION) == "1" and action in ("read", "revoke")
    if not (issuing or remediation):
        return False
    return action == "read" or (action in ("create", "draw", "revoke") and _get("WRITES_ENABLED") == "1")


def configured() -> bool:
    """Check the read-only prerequisites without making any network request."""
    try:
        return bool(_origin() and _key() and _member())
    except Exception:
        return False


async def _request(*, req: Request | None = None, action: str = "probe", lookup_id: str | None = None,
                   member_id: str | None = None, method_id: str | None = None, provider_id: str | None = None,
                   root_id: str | None = None, deadline: int | None = None) -> tuple[int, bytes]:
    # This private boundary takes only locally constructed requests. No
    # AsyncClient logs of token paths, redirects, cookies, proxies or retries.
    try:
        origin = _origin()
        if req is None:
            if action != "probe":
                raise Unavailable
            message = wire.Wire("GET", "/api/token/v1/payment-methods?member_id=" + _member(), {}, None)
        else:
            read = action == "read"
            if (not _allowed(action) or read != (lookup_id is not None)
                    or (not read and action != req.operation)
                    or member_id != _member() or method_id != _get("METHOD_ID")
                    or req.merchant != _get("MERCHANT")
                    or provider_id != _get("PROVIDER_ID") or req.agent_id != os.getenv(evidence.AGENT)
                    or (provider_id == wire.SANDBOX_DEFAULT_STORE and _get("ALLOW_DEFAULT_STORE") != "1")
                    or (not read and action != "revoke"
                        and (type(deadline) is not int or deadline > req.expires_at or int(time.time()) >= deadline))):
                raise Unavailable
            message = wire.build(req, now=int(time.time()), lookup_id=lookup_id, member_id=member_id,
                                 method_id=method_id, root_id=root_id, provider_id=provider_id)
            if message.method != ("GET" if read else "POST"):
                raise Unavailable
            if action == "create":
                # The test operator opens the one-time passkey link locally.
                # Avoid an unsolicited email and a second competing entry.
                message.body["notify_cardholder"] = False
        request = httpx.Request(
            message.method, origin + message.path, json=message.body,
            headers={**message.headers, "X-Api-Key": _key(), "Accept-Encoding": "identity", "User-Agent": USER_AGENT},
            extensions={"timeout": dict(connect=3., read=5., write=3., pool=1.)},
        )
        async with asyncio.timeout(8):
            async with httpx.AsyncHTTPTransport(verify=True, trust_env=False, retries=0) as transport:
                if _wire_debug() or (deadline is not None and int(time.time()) >= deadline):
                    raise Unavailable
                response = await transport.handle_async_request(request)
                try:
                    if (response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity"
                            or response.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json"):
                        raise Unavailable
                    buf = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(buf) + len(chunk) > 65_536:
                            raise Unavailable
                        buf.extend(chunk)
                    return response.status_code, bytes(buf)
                finally:
                    await response.aclose()
    except Exception:
        pass
    raise Unavailable


async def check_member() -> bool:
    """One explicit, member-scoped GET. Success confirms only list access.

    Never return a method, count or card detail. No payment operation is
    reachable from the probe, even with the sandbox write flag enabled.
    """
    try:
        _, raw = await _request()
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=wire._unique,
                          parse_constant=wire._reject_number)
        return (type(data) is dict and not data.keys() - {"code", "message", "data"}
                and data.get("code") == "0000" and type(data.get("data")) is list
                and all(type(item) is dict and item.get("member_id", _member()) == _member()
                        and wire._identifier(item.get("id")) for item in data["data"]))
    except Exception:
        return False


class SandboxTransport:
    """An explicit capability for a test session with a separate trusted broker."""

    def permitted(self, action: str) -> bool:
        return _allowed(action) and configured()

    async def _observe(self, req: Request, *, action: str, lookup_id: str | None, member_id: str,
                      method_id: str, provider_id: str, root_id: str | None, deadline: int | None) -> wire.Observation:
        """Rebuild a closed set of token requests. No general URL or header input."""
        try:
            ids = dict(member_id=member_id, method_id=method_id, provider_id=provider_id, root_id=root_id)
            status, raw = await _request(req=req, action=action, lookup_id=lookup_id, deadline=deadline, **ids)
            observed = wire.parse(status, raw, request=req, lookup_id=lookup_id, **ids)
            if observed.payment_url and not observed.payment_url.startswith(_origin() + "/"):
                raise Unavailable
            return observed
        except Exception:
            pass
        raise Unavailable

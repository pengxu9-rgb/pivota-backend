"""The self-service issuer owns only discovery clients on one dedicated resource.

These credentials are deliberately separate from commerce registrations so an
older application revision cannot upgrade a client to its default checkout grant.
"""
from __future__ import annotations

import hmac
import ipaddress
import logging
import os
import re
import threading
import time
from dataclasses import replace
from hashlib import sha256
from urllib.parse import parse_qsl, unquote, urlsplit

from config.platform import is_deployed
from services import mcp_oauth_as as core
from services.mcp_purchase_clients import purchase_agent_id

SCOPE = "pivota.discovery"
PREFIX = "mcpd_"
TTL = 900
LIMITS = {"minute": (60, 60), "day": (86400, 5000), "origin": (60, 5), "origin_day": (86400, 50)}
_LOG = logging.getLogger(__name__)
_ID = re.compile(r"mcpd_[a-f0-9]{32}")
_HOST = re.compile(r"(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)*[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")


class RegistrationAdmission:
    """Shed bursts before obtaining a DB connection. Fleet quotas still apply separately."""

    def __init__(self):
        self._lock = threading.Lock()
        self._minute = -1
        self._slots = 0
        self._attempts = {}
        self._used = 0

    def enter(self, origin):
        with self._lock:
            minute = int(time.monotonic() // 60)
            if minute != self._minute:
                self._minute = minute
                self._attempts.clear()
                self._used = 0
            count = self._attempts.get(origin, 0)
            if self._used >= 120 or count >= 10 or self._slots >= 3:
                return False
            self._attempts[origin] = count + 1
            self._used += 1
            self._slots += 1
            return True

    def leave(self):
        with self._lock:
            self._slots -= 1


admission = RegistrationAdmission()


def observe(operation, outcome):
    # Only callers in this module and the AS supply these fixed labels.
    _LOG.info("mcp_open_discovery operation=%s outcome=%s", operation, outcome)


def discovery_client(client_id):
    return isinstance(client_id, str) and client_id.startswith(PREFIX)


def _https(url, *, path):
    try:
        parts = urlsplit(url)
        return (
            parts.scheme == "https" and parts.hostname and _HOST.fullmatch(parts.hostname)
            and url == "https://" + parts.hostname + path
        )
    except ValueError:
        return False


def resource():
    """None means closed, including a crossed commerce resource or malformed configuration."""
    if os.getenv("MCP_OPEN_DISCOVERY_ENABLED") != "1" or os.getenv("MCP_OAUTH_AS_ENABLED") != "1":
        return None
    if is_deployed() and (
        os.getenv("MCP_OAUTH_AS_STORE", "").strip() == "memory"
        or not os.getenv("MCP_OAUTH_AS_PRIVATE_KEY_PEM", "").strip()
        or not os.getenv("MCP_OAUTH_AS_REQUEST_SECRET", "").strip()
        or not trusted_edges()
    ):
        return None
    url = os.getenv("MCP_OPEN_DISCOVERY_RESOURCE", "")
    if not _https(url, path="/discovery/mcp"):
        return None
    if url in core.allowed_resources() or url == os.getenv("MCP_PURCHASE_RESOURCE"):
        return None
    try:
        return url if _https(core.issuer(), path="") else None
    except core.McpOAuthAsError:
        return None


def reserved_resource(value):
    return bool(value) and (
        value == os.getenv("MCP_OPEN_DISCOVERY_RESOURCE") or _https(value, path="/discovery/mcp")
    )


def metadata():
    base = core.issuer()
    return {
        **core.authorization_server_metadata(),
        "issuer": f"{base}/oauth/discovery",
        "registration_endpoint": f"{base}/oauth/discovery/register",
        "scopes_supported": [SCOPE],
        "authorization_response_iss_parameter_supported": True,
    }


def valid_grant(client_id, audience, scope, subject=None):
    if not isinstance(client_id, str) or not _ID.fullmatch(client_id):
        return False
    if purchase_agent_id(client_id) is not None or client_id == os.getenv("MCP_PURCHASE_CLIENT_ID"):
        return False
    if not audience or audience != resource() or scope != SCOPE:
        return False
    return subject is None or (
        isinstance(subject, str) and bool(subject.strip()) and not subject.startswith(("guest:", "mcpguest_"))
    )


def valid_callback(uri):
    """No wildcard, fragment, reserved response keys, authority escapes or ambiguous host."""
    if not isinstance(uri, str) or not 1 <= len(uri) <= 1024 or not uri.isascii():
        return False
    if "#" in uri or "*" in uri or any(ch.isspace() for ch in uri):
        return False
    if any(c == "\\" or not c.isprintable() for c in unquote(uri)):
        return False
    try:
        parsed = urlsplit(uri)
        if not parsed.hostname or any(ch in parsed.netloc for ch in "@%") or parsed.port == 0:
            return False
        if parsed.hostname.rstrip(".").lower().split(".")[-1] == "localhost":
            return False
        if parsed.scheme == "http":
            if parsed.hostname not in ("127.0.0.1", "::1") or not parsed.port:
                return False
        elif parsed.scheme != "https" or not _HOST.fullmatch(parsed.hostname):
            return False
        if parsed.netloc.lower() != (
            ("[::1]" if parsed.hostname == "::1" else parsed.hostname)
            + (f":{parsed.port}" if parsed.port else "")
        ):
            return False
    except ValueError:
        return False
    reserved = {"code", "state", "error", "error_description", "error_uri", "iss"}
    return not any(k.lower() in reserved for k, _ in parse_qsl(parsed.query, keep_blank_values=True))


def validate_registration(body):
    """Only allow non-privileged DCR metadata. Never fetch URLs in client metadata."""

    redirects = body.get("redirect_uris")
    name = body.get("client_name", "")
    if (
        body.get("scope", SCOPE) != SCOPE
        or body.get("response_types", ["code"]) != ["code"]
        or body.get("grant_types", ["authorization_code"]) not in (
            ["authorization_code"], ["authorization_code", "refresh_token"], ["refresh_token", "authorization_code"]
        )
        or not isinstance(redirects, list) or not 1 <= len(redirects) <= 5
        or not all(valid_callback(uri) for uri in redirects)
        or not isinstance(name, str) or len(name) > 80 or not name.isprintable()
        or body.get("token_endpoint_auth_method", "none") not in ("none", "client_secret_basic", "client_secret_post")
        or any(k in body for k in ("agent_id", "client_id", "client_secret", "software_statement", "source_grants"))
    ):
        raise core.McpOAuthAsError("invalid discovery client metadata")


def registration(body):
    import secrets
    validate_registration(body)
    return replace(core.shape_registration_request(body), client_id=PREFIX + secrets.token_hex(16))


def subject_id(secret, account):
    # Share a quota key across self-service clients only. Client rotation cannot
    # multiply the buyer's quota and no commerce account ID leaves in the JWT.
    return "mcpdu_" + hmac.new(secret, b"discovery-subject:" + account.encode(), sha256).hexdigest()


def trusted_edges(setting="MCP_OPEN_DISCOVERY_LB_IPS"):
    try:
        return {ipaddress.ip_address(s.strip()) for s in os.getenv(setting, "").split(",")}
    except ValueError:
        return set()


def registration_origin(request, *, edge_setting="MCP_OPEN_DISCOVERY_LB_IPS"):
    from utils.edge_client_ip import edge_client_ip
    if is_deployed():
        # Only accept the two entries appended by the configured LB. The
        # service must additionally enforce LB-only ingress at deployment.
        lines = request.headers.getlist("x-forwarded-for")
        if not lines:
            return None
        try:
            parts = lines[-1].split(",")
            if len(parts) < 2 or ipaddress.ip_address(parts[-1].strip()) not in trusted_edges(edge_setting):
                return None
            ipaddress.ip_address(parts[-2].strip())
        except ValueError:
            return None
    return edge_client_ip(request)


def quota_key(name, origin):
    if name == "origin_day":
        return "day:" + origin
    return origin if name == "origin" else name


def origin_key(secret, address, *, purpose=b"discovery-registration:"):
    try:
        ip = ipaddress.ip_address(address)
        if ip.version == 6:
            address = str(ipaddress.IPv6Network((ip, 48), strict=False).network_address)
    except ValueError:
        address = "unknown"
    return hmac.new(secret, purpose + address.encode(), sha256).hexdigest()


def new_grant_id():
    import secrets
    return "mcpdg_" + secrets.token_hex(32)


def buyer_subject(account):
    secret = (os.getenv("MCP_OAUTH_AS_REQUEST_SECRET") or os.getenv("CONFIRMATION_SECRET") or "").strip()
    if not secret:
        raise core.McpOAuthAsError("discovery unavailable")
    return subject_id(secret.encode(), account)

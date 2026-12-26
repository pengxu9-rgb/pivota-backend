"""Server-only allowlist for native MCP purchases, shared in shape with the gateway.

Each extra row is [OAuth client ID, agent ID, gateway key suffix]. The suffix
is a public identifier, never a key. The backend independently verifies the
actual API key and the live confidential-client registration on each call.
"""
import json
import os
import re
from typing import Optional
from urllib.parse import parse_qsl, unquote, urlsplit

from services import url_pilot_registry as isolated


_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_SLOT = re.compile(r"[A-Z][A-Z0-9_]{0,31}")
URL_CLIENT_PREFIX = "mcpc_url_"


def reserved_url_client(client_id):
    # Recognize even malformed IDs before consulting mutable deployment settings.
    return isinstance(client_id, str) and client_id.strip().startswith(URL_CLIENT_PREFIX)


def purchase_callback_allowed(uri: str) -> bool:
    """An exact registered URI is mandatory. Purchase connectors additionally require HTTPS."""
    if "#" in uri or any(c.isspace() for c in uri):
        return False
    if any(c == "\\" or not c.isprintable() for c in unquote(uri)):
        return False
    try:
        parsed = urlsplit(uri)
        if (parsed.scheme != "https" or not parsed.hostname or "@" in parsed.netloc
                or "%" in parsed.netloc or parsed.port == 0):
            return False
    except ValueError:
        return False
    reserved = {"code", "state", "error", "error_description", "error_uri", "iss"}
    return not any(name.lower() in reserved for name, _ in parse_qsl(parsed.query, keep_blank_values=True))


def url_callback_allowed(uris):
    """One exact HTTPS callback, checked offline and again against the stored client."""
    if not isinstance(uris, (list, tuple)) or len(uris) != 1:
        return False
    uri = uris[0]
    if (not isinstance(uri, str) or len(uri) > 2048 or not uri.isascii()
            or not uri.startswith("https://") or not purchase_callback_allowed(uri)
            or "*" in unquote(uri) or re.search(r"%(?![0-9a-fA-F]{2})", uri)):
        return False
    parsed = urlsplit(uri)
    host = parsed.hostname
    # Hostnames only. Exclude wildcard, numeric/loopback and user-supplied authority syntax.
    labels = host.split(".")
    authority = host + (f":{parsed.port}" if parsed.port else "")
    return (len(host) <= 253 and len(labels) >= 2 and parsed.netloc.lower() == authority
            and labels[-1] != "localhost" and labels[-1][0:1].isalpha()
            and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels))


def url_resource_allowed(resource: str) -> bool:
    """The native resource is exactly one HTTPS authority and the path /mcp."""
    return (url_callback_allowed([resource])
            and re.fullmatch(r"https://[^/?#]+/mcp", resource) is not None)


def purchase_agent_id(client_id: str) -> Optional[str]:
    """Resolve one exact client. A bad supplemental list cannot alter the legacy pairing."""
    if not isinstance(client_id, str) or not _ID.fullmatch(client_id):
        return None
    legacy_client = os.getenv("MCP_PURCHASE_CLIENT_ID")
    legacy_agent = os.getenv("MCP_PURCHASE_AGENT_ID")
    if reserved_url_client(client_id) and (
            client_id == legacy_client or not re.fullmatch(r"mcpc_url_[0-9a-f]{32}", client_id)):
        return None
    if reserved_url_client(client_id):
        dedicated = isolated.agent_for_client(client_id)
        if dedicated:
            return dedicated
    if client_id == legacy_client:
        return legacy_agent if legacy_agent and _ID.fullmatch(legacy_agent) and not isolated.reserved(legacy_agent) else None

    raw = os.getenv("MCP_PURCHASE_CLIENTS_JSON")
    if not raw:
        return None
    try:
        if len(raw.encode("utf-8")) > 32768:
            return None
        rows = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(rows, list) or len(rows) > 64:
        return None

    clients = {legacy_client}
    agents = {legacy_agent}
    slots = set()
    match = None
    for row in rows:
        if not isinstance(row, list) or len(row) != 3 or not all(isinstance(v, str) for v in row):
            return None
        client, agent, slot = row
        if not (_ID.fullmatch(client) and _ID.fullmatch(agent) and _SLOT.fullmatch(slot)):
            return None
        if client in clients or agent in agents or slot in slots:
            return None
        clients.add(client)
        agents.add(agent)
        slots.add(slot)
        if client == client_id:
            match = agent
    # Never return a partial match before validating every row.
    if isolated.reserved(match):
        return None
    if match and reserved_url_client(client_id):
        from services.agent_rollout import profile

        if profile(match).mode != "url_pilot":
            return None
    return match

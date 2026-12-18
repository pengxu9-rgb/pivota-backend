"""Server-only allowlist for native MCP purchases, shared in shape with the gateway.

Each extra row is [OAuth client ID, agent ID, gateway key suffix]. The suffix
is a public identifier, never a key. The backend independently verifies the
actual API key and the live confidential-client registration on each call.
"""
import json
import os
import re
from typing import Optional


_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_SLOT = re.compile(r"[A-Z][A-Z0-9_]{0,31}")


def purchase_agent_id(client_id: str) -> Optional[str]:
    """Resolve one exact client. A bad supplemental list cannot alter the legacy pairing."""
    if not isinstance(client_id, str) or not _ID.fullmatch(client_id):
        return None
    legacy_client = os.getenv("MCP_PURCHASE_CLIENT_ID")
    legacy_agent = os.getenv("MCP_PURCHASE_AGENT_ID")
    if client_id == legacy_client:
        return legacy_agent if legacy_agent and _ID.fullmatch(legacy_agent) else None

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
    return match

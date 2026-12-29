"""Single-account permission for a nonbinding selected US Shopify link preview.

The server setting holds exactly [[digest, issued_unix_seconds, expires_unix_seconds, true]].
The digest binds this purpose to the authenticated agent, issuer, client and subject.
Never store the permission on a selection or in purchase evidence.
"""
from dataclasses import dataclass
import json
import os
import time
from typing import Callable, Optional

from config.platform import is_sandbox
from services import agent_rollout
from services.mcp_purchase_clients import purchase_agent_id


GRANT = "AGENPAZ_SHOPIFY_SELECTED_US_PREVIEW_GRANT_JSON"
PURPOSE = "shopify-selected-us-preview-v1"
MAX_AGE = 7 * 24 * 60 * 60


def _window(digest: str) -> Optional[tuple[int, int]]:
    raw = os.getenv(GRANT, "")
    if not raw or len(raw) > 512:
        return None
    try:
        rows = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], list) or len(rows[0]) != 4:
        return None
    key, issued, expires, allowed = rows[0]
    if (key == digest and allowed is True and type(issued) is int and type(expires) is int
            and 0 <= issued <= time.time() < expires < 2**53 and expires - issued <= MAX_AGE):
        return issued, expires
    return None


@dataclass(frozen=True, repr=False)
class Grant:
    digest: str
    window: tuple[int, int]
    admitted: Callable[[], bool]

    def active(self) -> bool:
        # A replacement grant, even to the same buyer, requires a fresh request.
        return self.window is not None and self.admitted() and _window(self.digest) == self.window


def bind(agent: str, issuer: str, client: str, subject: str) -> Optional[Grant]:
    """Called only with the authenticated hosted checkout buyer following normal admission."""
    def admitted() -> bool:
        return (not is_sandbox() and os.getenv("MCP_PURCHASE_OAUTH_ENABLED") == "1"
                and client == os.getenv("MCP_PURCHASE_CLIENT_ID") and purchase_agent_id(client) == agent
                and agent_rollout.pilot(agent, issuer, client, subject))

    if not admitted():
        return None
    try:
        digest = agent_rollout.fingerprint(PURPOSE, agent, issuer, client, subject)
    except ValueError:
        return None
    window = _window(digest)
    return Grant(digest, window, admitted) if window else None

"""Single-account permission for a nonbinding selected US Shopify link preview.

Both private settings hold exactly [[digest, issued_unix_seconds, expires_unix_seconds, true]].
The preview must fit within the separately pinned original search enrollment.
Never store the permission on a selection or in purchase evidence.
"""
from dataclasses import dataclass
import hashlib
import json
import os
import time
from typing import Callable, Optional

from config.platform import is_sandbox
from services import agent_rollout
from services.mcp_purchase_clients import purchase_agent_id


GRANT = "AGENPAZ_SHOPIFY_SELECTED_US_PREVIEW_GRANT_JSON"
PURPOSE = "shopify-selected-us-preview-v1"
SCOPE = "SHOPIFY_HOSTED_TRIAL_SCOPE_JSON"
MAX_AGE = 7 * 24 * 60 * 60


def _row(setting: str, now: float) -> Optional[tuple[str, int, int]]:
    raw = os.getenv(setting, "")
    if not raw or len(raw) > 512:
        return None
    try:
        rows = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], list) or len(rows[0]) != 4:
        return None
    key, issued, expires, allowed = rows[0]
    if (isinstance(key, str) and allowed is True and type(issued) is int and type(expires) is int
            and 0 <= issued <= now < expires < 2**53 and expires - issued <= MAX_AGE):
        return key, issued, expires
    return None


def _windows(digest: str, search_digest: str) -> Optional[tuple[int, int, int, int]]:
    now = time.time()
    grant = _row(GRANT, now)
    scope = _row(SCOPE, now)
    if not scope or not grant or grant[0] != digest:
        return None
    _, issued, expires = grant
    pin, start, end = scope
    if issued < start or expires > end:
        return None
    # Match the gateway's original enrollment, including the exact numeric
    # timestamps. A renewed preview grant cannot extend the trial.
    data = json.dumps(["shopify-hosted-scope-v1", search_digest, start, end], separators=(",", ":"))
    if pin != hashlib.sha256(data.encode()).hexdigest():
        return None
    return issued, expires, start, end


@dataclass(frozen=True, repr=False)
class Grant:
    digest: str
    search_digest: str
    windows: tuple[int, int, int, int]
    admitted: Callable[[], bool]

    def active(self) -> bool:
        # Replacing either approval, even for the same buyer, requires a fresh request.
        return (self.windows is not None and self.admitted()
                and _windows(self.digest, self.search_digest) == self.windows)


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
        search_digest = agent_rollout.fingerprint("search-v1", agent, issuer, client, subject)
    except ValueError:
        return None
    windows = _windows(digest, search_digest)
    return Grant(digest, search_digest, windows, admitted) if windows else None

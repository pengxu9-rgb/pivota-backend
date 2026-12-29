"""Agent purchase access. Trust signed identities and stored owners only."""
import hashlib
import json
import logging
import os
import re
import time
from collections import Counter
from functools import lru_cache
from typing import NamedTuple

from config import platform
from services import url_pilot_registry as isolated
from services.mcp_purchase_clients import purchase_agent_id

PLATFORMS = isolated.PLATFORMS
URL_MODES = ("url_pilot", "url_partner")
ROLLOUT = "MCP_AGENT_ROLLOUT_JSON"
PILOTS = "MCP_PILOT_BUYERS_JSON"
URL_BUYERS = "MCP_URL_PILOT_BUYERS_JSON"
REVIEWERS = "MCP_REVIEWERS_JSON"
MAX_AGE = {URL_BUYERS: 30 * 86400, PILOTS: 30 * 86400, REVIEWERS: 7 * 86400}
logger = logging.getLogger(__name__)


class Profile(NamedTuple):
    platform: str
    mode: str


DISCOVERY = Profile("custom", "discovery")


def fingerprint(*parts: str) -> str:
    if not all(isinstance(p, str) and p.strip() for p in parts):
        raise ValueError("Missing identity")
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _rows(raw, limit):
    if len(raw.encode()) > 32768:
        raise ValueError
    rows = json.loads(raw)
    if not isinstance(rows, list) or len(rows) > limit:
        raise ValueError
    return rows


@lru_cache(maxsize=2)
def profiles(raw):
    result = {}
    try:
        for row in _rows(raw, 65):
            if (not isinstance(row, list) or not row or not isinstance(row[0], str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", row[0])):
                logger.warning("Skipping invalid rollout entry")
                continue
            agent = row[0]
            # A duplicate or invalid named entry disables only its own agent.
            if (agent in result or len(row) != 4 or row[1] not in PLATFORMS
                    or row[2] not in ("off", "review", "discovery", "pilot", "pilot_open", *URL_MODES)
                    or type(row[3]) is not int or not 1 <= row[3] <= 600):
                logger.warning("Disabled an invalid or duplicate rollout entry")
                result[agent] = Profile("custom", "off")
                continue
            result[agent] = Profile(row[1], row[2])
    except (ValueError, TypeError, RecursionError):
        logger.error("Invalid MCP_AGENT_ROLLOUT_JSON. No purchase grants available")
        return None
    return result


def profile(agent):
    if isolated.reserved(agent):
        row = isolated.binding(agent)
        return Profile(row.platform, row.mode) if row else Profile("custom", "off")
    return (profiles(os.getenv(ROLLOUT, "[]")) or {}).get(agent, DISCOVERY)


def managed(agent):
    if isolated.reserved(agent):
        return True
    # Direct partners keep their existing authenticated rail/owner checks
    # until a registry is supplied. Even an empty string is explicit.
    raw = os.getenv(ROLLOUT)
    if raw is None:
        return False
    if platform.is_production():
        return True
    rows = profiles(raw)
    return rows is None or agent in rows


def _digest(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)


def _digest_counts(rows, slot):
    # Count malformed copies too. Never resolve conflicting permissions by order.
    return Counter(row[slot] for row in rows
                   if isinstance(row, list) and len(row) > slot and _digest(row[slot]))


@lru_cache(maxsize=6)
def _grants(variable, raw):
    result = {}
    owners = {}
    try:
        rows = _rows(raw, 350)
    except (ValueError, TypeError, RecursionError):
        logger.error("Invalid or oversized grant list for %s. No grants available", variable)
        return {}, {}
    keys = _digest_counts(rows, 0)
    owner_keys = _digest_counts(rows, 4) if variable == PILOTS else {}
    for row in rows:
        if not isinstance(row, list) or len(row) not in (4, 5):
            continue
        digest, issued, expires, allowed, *owner = row
        if (not _digest(digest) or keys[digest] != 1
                or (owner and (not _digest(owner[0]) or owner_keys.get(owner[0]) != 1))
                or type(issued) is not int or type(expires) is not int
                or not 0 <= issued < expires < 2**53 or expires - issued > MAX_AGE[variable]
                or type(allowed) is not bool):
            continue
        if owner:
            owners[owner[0]] = digest
        result[digest] = (issued, expires, allowed)
    if len(result) != len(rows):
        logger.warning("Skipped invalid or duplicate grants in %s", variable)
    return result, owners


def _current(grants, key):
    issued, expires, allowed = grants.get(key, (0, 0, None))
    return allowed if issued <= time.time() < expires else None


def evidence(variable, *parts):
    try:
        key = fingerprint(*parts)
    except ValueError:
        return None
    return _current(_grants(variable, os.getenv(variable, "[]"))[0], key)


def url_pilot(agent):
    return profile(agent).mode in URL_MODES


def url_granted(agent, issuer, client, subject):
    """Separate purpose from ordinary pilot grants. Never usable for baskets, history or other rails."""
    return (url_pilot(agent) and _signed_in(issuer, subject)
            and evidence(URL_BUYERS, "url-buyer-v1", agent, issuer, client, subject) is True)


def readable(agent, issuer, client, subject):
    mode = profile(agent).mode
    if isolated.gemini_agent(agent):
        # The only read is a dedicated product-read request with gateway proof.
        return False
    if mode == "review":
        return evidence(REVIEWERS, "review-v1", agent, issuer, client, subject) is True
    return mode != "off" and mode not in URL_MODES


def gemini_reviewer(agent, issuer, client, subject):
    row = isolated.gemini_binding(client)
    return bool(row and row.agent == agent and _signed_in(issuer, subject)
                and subject == subject.strip() and not subject.startswith("guest:")
                and evidence(REVIEWERS, "review-v1", agent, issuer, client, subject) is True)


def _signed_in(issuer, subject):
    # Use only claims from the route's verified buyer. A guest subject
    # can hold a checkout scope but cannot buy.
    from services.mcp_oauth_as import is_guest_subject

    return (all(isinstance(s, str) and s.strip() for s in (issuer, subject))
            and not is_guest_subject(subject.strip()))


def pilot(agent, issuer, client, subject):
    if isolated.reserved(agent):
        return False
    if not _signed_in(issuer, subject) or not isinstance(client, str) or not client.strip():
        return False
    if ROLLOUT not in os.environ:
        # Only the original hosted registration inherits access. The route
        # also checks the live client mapping, API key, scope and audience.
        return bool(agent and client == os.getenv("MCP_PURCHASE_CLIENT_ID")
                    and purchase_agent_id(client) == agent)
    mode = profile(agent).mode
    return mode == "pilot_open" or (mode == "pilot"
                                   and evidence(PILOTS, "buyer-v1", agent, issuer, client, subject) is True)


def stored_owner(agent, owner, buyer=None):
    """Page and worker calls use the original owner from the scoped server record."""
    if isolated.reserved(agent):
        return False
    if not managed(agent):
        return not platform.is_production() or bool(_digest(owner))
    if not _digest(owner):
        return False
    mode = profile(agent).mode
    if mode == "pilot_open":
        # Creation already derived owner from the verified agent/user pair.
        # Later page and worker calls have a stored owner and no buyer JWT.
        return buyer is None or _signed_in(buyer.issuer, buyer.subject)
    if mode != "pilot":
        return False
    grants, owners = _grants(PILOTS, os.getenv(PILOTS, "[]"))
    key = owners.get(fingerprint("owner-v1", agent, owner))
    if buyer is not None:
        if not buyer.issuer or not buyer.subject or key != fingerprint(
                "buyer-v1", agent, buyer.issuer, "direct", buyer.subject):
            return False
    return _current(grants, key) is True

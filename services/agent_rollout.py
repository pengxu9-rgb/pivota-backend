"""Agent purchase access. Trust signed identities and stored owners only."""
import hashlib
import json
import logging
import os
import re
import time
from functools import lru_cache
from typing import NamedTuple

from config import platform

PLATFORMS = ("chatgpt", "claude", "gemini", "grok", "muse", "chance", "custom")
PILOTS = "MCP_PILOT_BUYERS_JSON"
REVIEWERS = "MCP_REVIEWERS_JSON"
CARDS = "AGENPAZ_VIC_EVIDENCE_JSON"
MAX_AGE = {PILOTS: 30 * 86400, REVIEWERS: 7 * 86400, CARDS: 86400}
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
    if not isinstance(rows, list) or len(rows) > limit or not all(isinstance(r, list) for r in rows):
        raise ValueError
    return rows


@lru_cache(maxsize=2)
def profiles(raw):
    result = {}
    try:
        for agent, host, mode, rpm in _rows(raw, 65):
            # The gateway owns admission limits. Validate the shared shape here.
            if (not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", agent) or agent in result or host not in PLATFORMS
                    or mode not in ("off", "review", "discovery", "pilot") or type(rpm) is not int or not 1 <= rpm <= 600):
                raise ValueError
            result[agent] = Profile(host, mode)
    except (ValueError, TypeError, RecursionError):
        logger.error("Invalid MCP_AGENT_ROLLOUT_JSON. No purchase grants available")
        return None
    return result


def profile(agent):
    return (profiles(os.getenv("MCP_AGENT_ROLLOUT_JSON", "[]")) or {}).get(agent, DISCOVERY)


def managed(agent):
    # Require opt-in for every production buyer. Unlisted sandbox agents
    # retain their simulated routes. Hosted OAuth always checks a pilot grant.
    if platform.is_production():
        return True
    rows = profiles(os.getenv("MCP_AGENT_ROLLOUT_JSON", "[]"))
    return rows is None or agent in rows


def _digest(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)


@lru_cache(maxsize=6)
def _grants(variable, raw):
    result = {}
    owners = {}
    try:
        for row in _rows(raw, 350):
            digest, issued, expires, allowed, *owner = row
            if (not _digest(digest) or digest in result or type(issued) is not int or type(expires) is not int
                    or not 0 <= issued < expires < 2**53 or expires - issued > MAX_AGE[variable]
                    or type(allowed) is not bool):
                raise ValueError
            if owner:
                if variable != PILOTS or len(owner) != 1 or not _digest(owner[0]) or owner[0] in owners:
                    raise ValueError
                owners[owner[0]] = digest
            result[digest] = (issued, expires, allowed)
    except (ValueError, TypeError, RecursionError):
        logger.error("Invalid or oversized grant list for %s. No grants available", variable)
        return {}, {}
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


def readable(agent, issuer, client, subject):
    mode = profile(agent).mode
    if mode == "review":
        return evidence(REVIEWERS, "review-v1", agent, issuer, client, subject) is True
    return mode != "off"


def pilot(agent, issuer, client, subject):
    return (profile(agent).mode == "pilot"
            and evidence(PILOTS, "buyer-v1", agent, issuer, client, subject) is True)


def stored_owner(agent, owner, buyer=None):
    """Pages have no JWT. Resolve the original server-derived owner to the same expiring direct grant."""
    if not managed(agent):
        return True
    if profile(agent).mode != "pilot" or not _digest(owner):
        return False
    grants, owners = _grants(PILOTS, os.getenv(PILOTS, "[]"))
    key = owners.get(fingerprint("owner-v1", agent, owner))
    if buyer is not None:
        if not buyer.issuer or not buyer.subject or key != fingerprint(
                "buyer-v1", agent, buyer.issuer, "direct", buyer.subject):
            return False
    return _current(grants, key) is True


def card_refusal(row):
    """The new purchase transaction fixes the policy. A deployment or a grant change
    cannot enroll an existing purchase. Never infer eligibility from provider text.
    """
    if not row.get("vic_evidence_required"):
        return None
    allowed = evidence(CARDS, "vic-v1", row.get("agent_id"), row.get("member_id"), row.get("payment_method_id"))
    if allowed is True:
        return None
    return "vic_card_ineligible" if allowed is False else "vic_eligibility_unknown"

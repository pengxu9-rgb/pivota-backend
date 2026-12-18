"""Server-side agent policy. No grants from client arguments, store data or user roles."""
import hashlib
import json
import os
import re
import time
from functools import lru_cache
from typing import NamedTuple

from config import platform

PLATFORMS = ("chatgpt", "claude", "gemini", "grok", "muse", "chance", "custom")


class Profile(NamedTuple):
    platform: str
    mode: str
    rpm: int


OFF = Profile("custom", "off", 1)
DISCOVERY = Profile("custom", "discovery", 30)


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
            if (not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", agent) or agent in result or host not in PLATFORMS
                    or mode not in ("off", "review", "discovery", "pilot") or type(rpm) is not int or not 1 <= rpm <= 600):
                return None
            result[agent] = Profile(host, mode, rpm)
    except (ValueError, TypeError, RecursionError):
        return None
    return result


def profile(agent):
    raw = os.getenv("MCP_AGENT_ROLLOUT_JSON")
    if raw is None:
        return DISCOVERY
    rows = profiles(raw)
    return rows.get(agent, OFF) if rows is not None else OFF


def managed():
    return (any(name in os.environ for name in ("MCP_AGENT_ROLLOUT_JSON", "MCP_PILOT_BUYERS_JSON", "MCP_REVIEWERS_JSON"))
            or platform.is_production() or platform.is_deployed())


@lru_cache(maxsize=4)
def _grants(raw):
    result = {}
    try:
        for digest, expires, allowed in _rows(raw, 350):
            if (not re.fullmatch("[0-9a-f]{64}", digest) or digest in result
                    or type(expires) is not int or not 0 < expires < 2**53 or type(allowed) is not bool):
                return {}
            result[digest] = (expires, allowed)
    except (ValueError, TypeError, RecursionError):
        return {}
    return result


def evidence(variable, *parts):
    try:
        key = fingerprint(*parts)
    except ValueError:
        return None
    expiry, allowed = _grants(os.getenv(variable, "[]")).get(key, (0, None))
    return allowed if time.time() < expiry else None


def readable(agent, issuer, client, subject):
    mode = profile(agent).mode
    if mode == "review":
        return evidence("MCP_REVIEWERS_JSON", "review-v1", agent, issuer, client, subject) is True
    return mode != "off"


def pilot(agent, issuer, client, subject):
    return (profile(agent).mode == "pilot"
            and evidence("MCP_PILOT_BUYERS_JSON", "buyer-v1", agent, issuer, client, subject) is True)


def card_refusal(row):
    """Require a current provider attestation for this exact member/method before a new write.
    Never interpret ACTIVE, BIN, brand, free text or a past token result as VIC eligibility.
    """
    if not managed() and "AGENPAZ_VIC_EVIDENCE_JSON" not in os.environ:
        return None
    agent = row.get("agent_id")
    if profile(agent).mode != "pilot":
        return "vic_eligibility_unknown"
    allowed = evidence("AGENPAZ_VIC_EVIDENCE_JSON", "vic-v1", agent, row.get("member_id"),
                       row.get("payment_method_id"))
    if allowed is True:
        return None
    return "vic_card_ineligible" if allowed is False else "vic_eligibility_unknown"

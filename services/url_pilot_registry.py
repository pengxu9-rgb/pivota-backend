"""Separate, fail-closed registration for private product-link agents.

Never add these identities to the ordinary registry. An absent or invalid row
removes access, including when the legacy configuration would allow everything.
"""
import json
import os
import re
from functools import lru_cache
from typing import NamedTuple, Optional

PLATFORMS = ("chatgpt", "claude", "gemini", "grok", "muse", "chance", "copilot", "perplexity", "custom")
REGISTRY = "MCP_URL_PILOT_REGISTRY_JSON"
GEMINI_REGISTRY = "MCP_GEMINI_REVIEW_JSON"
NATIVE_RESOURCE = "https://commerce.mcp.pivota.cc/mcp"
GEMINI_RESOURCE = "https://commerce.mcp.pivota.cc/gemini/mcp"
GEMINI_CLIENT_PREFIX = "mcpc_url_g_"
GEMINI_AGENT_PREFIX = "agent_url_g_"
PREPARE_PATH = "/agent/v2/commerce/purchases/prepare"
PREFIX = "agent_url_"
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_SLOT = re.compile(r"[A-Z][A-Z0-9_]{0,31}")
_OAUTH = re.compile(r"agent_url_o_[0-9a-f]{16}")
_DIRECT = re.compile(r"agent_url_d_[0-9a-f]{16}")
_CLIENT = re.compile(r"mcpc_url_[0-9a-f]{32}")
_GEMINI_AGENT = re.compile(r"agent_url_g_[0-9a-f]{16}")
_GEMINI_CLIENT = re.compile(r"mcpc_url_g_[0-9a-f]{32}")
_GEMINI_SLOT = re.compile(r"GEMINI_[A-Z0-9_]{1,25}")
_GOOGLE_CALLBACK = re.compile(
    r"https://oauth-redirect(?:-sandbox|-test)?\.googleusercontent\.com/[ar]"
    r"/[A-Za-z0-9_-]{1,256}"
)

_BASE = "/agent/v2/commerce/purchases"
BUYER_ENDPOINTS = frozenset({
    ("POST", _BASE + "/prepare"), ("POST", _BASE), ("GET", _BASE + "/{purchase_id}"),
})


class Binding(NamedTuple):
    agent: str
    platform: str
    mode: str
    rpm: int
    client: Optional[str]
    slot: Optional[str]


def reserved(agent):
    return isinstance(agent, str) and agent.strip().startswith(PREFIX)


def oauth_agent(agent):
    return isinstance(agent, str) and _OAUTH.fullmatch(agent) is not None


def gemini_agent(agent):
    return isinstance(agent, str) and agent.strip().startswith(GEMINI_AGENT_PREFIX)


def gemini_client(client):
    return isinstance(client, str) and client.strip().startswith(GEMINI_CLIENT_PREFIX)


def gemini_provisionable(agent, callbacks):
    return (isinstance(agent, str) and _GEMINI_AGENT.fullmatch(agent) is not None
            and isinstance(callbacks, (list, tuple)) and len(callbacks) == 1
            and isinstance(callbacks[0], str) and _GOOGLE_CALLBACK.fullmatch(callbacks[0]) is not None)


def _rows(raw, limit):
    if len(raw.encode("utf-8")) > 32768:
        raise ValueError
    rows = json.loads(raw)
    if not isinstance(rows, list) or len(rows) > limit:
        raise ValueError
    return rows


@lru_cache(maxsize=2)
def _bindings(raw, primary, client_id, existing, supplemental, gemini=None):
    # Only the isolated lane depends on this collision check. Never modify or
    # discard an existing host when new configuration is invalid.
    try:
        agents, clients, slots = {primary}, {client_id}, set()
        if ((primary and not _ID.fullmatch(primary)) or (client_id and not _ID.fullmatch(client_id))
                or reserved(primary)):
            return {}
        for row in _rows(existing, 65):
            if (not isinstance(row, list) or len(row) != 4 or not _ID.fullmatch(row[0])
                    or reserved(row[0])):
                return {}
            agents.add(row[0])
        for row in _rows(supplemental, 64):
            if not isinstance(row, list) or len(row) != 3:
                return {}
            client, agent, slot = row
            if (not _ID.fullmatch(client) or not _ID.fullmatch(agent)
                    or not _SLOT.fullmatch(slot) or reserved(agent)):
                return {}
            agents.add(agent)
            clients.add(client)
            slots.add(slot)
        result = {}
        for row in _rows(raw, 32):
            if not isinstance(row, list) or len(row) != 6:
                return {}
            agent, platform, mode, rpm, client, slot = row
            if (agent in agents or platform not in PLATFORMS or type(rpm) is not int or not 1 <= rpm <= 600):
                return {}
            if mode == "url_pilot":
                if (not oauth_agent(agent) or platform == "chance" or not _CLIENT.fullmatch(client)
                        or client in clients or not _SLOT.fullmatch(slot) or slot in slots):
                    return {}
                clients.add(client)
                slots.add(slot)
            elif mode == "url_partner":
                if (not _DIRECT.fullmatch(agent) or platform not in ("chance", "custom")
                        or client is not None or slot is not None):
                    return {}
            else:
                return {}
            agents.add(agent)
            result[agent] = Binding(*row)
        if gemini is not None:
            # Validate collisions against the same snapshot, never change the URL registry.
            row = _rows(gemini, 6)
            agent, platform, mode, rpm, client, slot = row
            if (not _GEMINI_AGENT.fullmatch(agent) or agent in agents
                    or platform != "gemini" or mode != "gemini_review"
                    or type(rpm) is not int or not 1 <= rpm <= 60
                    or not _GEMINI_CLIENT.fullmatch(client) or client in clients
                    or not _GEMINI_SLOT.fullmatch(slot) or slot in slots):
                return {}
            return {agent: Binding(*row)}
        return result
    except (ValueError, TypeError, RecursionError):
        return {}


def _current(*, gemini=False):
    raw = os.getenv(REGISTRY, "[]")
    extra = os.getenv(GEMINI_REGISTRY) if gemini else None
    if not raw or (gemini and not extra):
        return {}
    return _bindings(raw, os.getenv("MCP_PURCHASE_AGENT_ID"), os.getenv("MCP_PURCHASE_CLIENT_ID"),
                     os.getenv("MCP_AGENT_ROLLOUT_JSON", "[]"), os.getenv("MCP_PURCHASE_CLIENTS_JSON", "[]"), extra)


def configured():
    return bool(_current() or _current(gemini=True))


def binding(agent):
    return _current(gemini=gemini_agent(agent)).get(agent) if reserved(agent) else None


def gemini_binding(client):
    if gemini_client(client):
        return next((row for row in _current(gemini=True).values() if row.client == client), None)
    return None


def agent_for_client(client):
    return next((row.agent for row in _current().values() if row.client and row.client == client), None)

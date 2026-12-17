"""Shared registry cases, mirrored in PIVOTA-Agent/tests/fixtures/mcp_purchase_clients.json."""
import json
from pathlib import Path

import pytest

from services.mcp_purchase_clients import purchase_agent_id


CASES = json.loads((Path(__file__).parent / "fixtures" / "mcp_purchase_clients.json").read_text())


@pytest.mark.parametrize("case, rows, valid", CASES, ids=[row[0] for row in CASES])
def test_registry_contract(monkeypatch, case, rows, valid):
    monkeypatch.setenv("MCP_PURCHASE_CLIENT_ID", "mcpc_chatgpt")
    monkeypatch.setenv("MCP_PURCHASE_AGENT_ID", "agent_chatgpt")
    monkeypatch.setenv("MCP_PURCHASE_CLIENTS_JSON", rows if isinstance(rows, str) else json.dumps(rows))
    expected = {"mcpc_chatgpt": "agent_chatgpt"}
    if valid:
        expected.update({client: agent for client, agent, _ in rows})
    for client in {*expected, "mcpc_grok", "mcpc_gemini", "MCPC_GROK", "mcpc_grok ", "unknown", "client", "1"}:
        assert purchase_agent_id(client) == expected.get(client), case


def test_registry_size_boundaries(monkeypatch):
    monkeypatch.delenv("MCP_PURCHASE_CLIENT_ID", raising=False)
    monkeypatch.delenv("MCP_PURCHASE_AGENT_ID", raising=False)
    client, agent, slot = "c" * 128, "a" * 128, "S" * 32
    rows = [[client, agent, slot]] + [[f"c{i}", f"a{i}", f"S{i}"] for i in range(63)]
    exact = json.dumps(rows).ljust(32768)
    monkeypatch.setenv("MCP_PURCHASE_CLIENTS_JSON", exact)
    assert purchase_agent_id(client) == agent
    assert purchase_agent_id("c62") == "a62"
    for raw in [exact + " ", json.dumps(rows + [["other", "agent", "Z"]]),
                json.dumps([[client + "c", agent, slot], *rows[1:]]),
                json.dumps([[client, agent + "a", slot], *rows[1:]]),
                json.dumps([[client, agent, slot + "S"], *rows[1:]])]:
        monkeypatch.setenv("MCP_PURCHASE_CLIENTS_JSON", raw)
        assert purchase_agent_id("c62") is None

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


def test_reserved_url_client_needs_one_exact_supplemental_registration(monkeypatch):
    cid = "mcpc_url_" + "a" * 32
    monkeypatch.setenv("MCP_PURCHASE_CLIENT_ID", "primary")
    monkeypatch.setenv("MCP_PURCHASE_AGENT_ID", "original")
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", '[["agent","copilot","url_pilot",20]]')
    for malformed in ("mcpc_url_", cid[:-1], cid + "b", cid[:-1] + "A"):
        monkeypatch.setenv("MCP_PURCHASE_CLIENTS_JSON", json.dumps([[malformed, "agent", "HOST"]]))
        assert purchase_agent_id(malformed) is None
        assert purchase_agent_id("primary") == "original"
    row = [cid, "agent", "HOST"]
    monkeypatch.setenv("MCP_PURCHASE_CLIENTS_JSON", json.dumps([row]))
    assert purchase_agent_id(cid) == "agent"
    monkeypatch.setenv("MCP_PURCHASE_CLIENTS_JSON", json.dumps([row, row]))
    assert purchase_agent_id(cid) is None
    monkeypatch.delenv("MCP_PURCHASE_CLIENTS_JSON")
    monkeypatch.setenv("MCP_PURCHASE_CLIENT_ID", cid)
    monkeypatch.setenv("MCP_PURCHASE_AGENT_ID", "agent")
    assert purchase_agent_id(cid) is None


def test_reserved_url_client_rechecks_agent_mode_without_changing_other_bindings(monkeypatch):
    cid = "mcpc_url_" + "a" * 32
    monkeypatch.setenv("MCP_PURCHASE_CLIENT_ID", "primary")
    monkeypatch.setenv("MCP_PURCHASE_AGENT_ID", "original")
    monkeypatch.setenv("MCP_PURCHASE_CLIENTS_JSON", json.dumps([
        [cid, "host_agent", "HOST"], ["mcpc_ordinary", "ordinary_agent", "OTHER"],
    ]))
    rollout = "MCP_AGENT_ROLLOUT_JSON"
    valid = [["host_agent", "copilot", "url_pilot", 20]]
    monkeypatch.setenv(rollout, json.dumps(valid))
    assert purchase_agent_id(cid) == "host_agent"

    # Keep the supplemental binding intact while withdrawing its URL-only mode.
    wrong_modes = (json.dumps([["host_agent", "copilot", mode, 20]]) for mode in (
        "discovery", "review", "pilot", "pilot_open", "off", "url_partner",
    ))
    for raw in (None, "[]", "{", json.dumps(valid * 2), *wrong_modes):
        if raw is None:
            monkeypatch.delenv(rollout, raising=False)
        else:
            monkeypatch.setenv(rollout, raw)
        assert purchase_agent_id(cid) is None, raw
        assert purchase_agent_id("primary") == "original"
        assert purchase_agent_id("mcpc_ordinary") == "ordinary_agent"
    monkeypatch.setenv(rollout, json.dumps(valid))
    assert purchase_agent_id(cid) == "host_agent"


def test_url_pilot_callback_preflight_is_offline_and_redacted(monkeypatch, capsys):
    from scripts import agent_oauth_client as cli

    for name in ("DATABASE_URL", "MCP_OAUTH_AS_ISSUER", "OAUTH_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    base = ["provision", "--url-pilot", "--agent-id", "host", "--client-name", "Test",
            "--registered-by", "operator", "--redirect-uri"]
    valid = "https://host.example/oauth/callback?channel=alpha"
    assert cli.main(base + [valid]) == 0
    assert json.loads(capsys.readouterr().out) == {"callback_eligible": True, "written": False}
    bad = ["http://localhost/callback", "https://localhost/callback", "https://127.0.0.1/cb",
           "app:/native", valid + "#fragment", " " + valid, valid + " ", valid + "&%63ode=test",
           valid + "&STATE=x", "https://a@host.example/cb", "https://*.example/cb",
           "https://host.example:0443/cb", "https://host.example/*", "https://host.example/%2a",
           "https://host.example:65536/cb", "https://host.example/%0a", "https://host.example/%5c"]
    for args in [[value] for value in bad] + [[valid, "--redirect-uri", valid]]:
        assert cli.main(base + args) == 2
        assert json.loads(capsys.readouterr().out) == {"callback_eligible": False, "written": False}


@pytest.mark.asyncio
async def test_operator_url_provisioning_and_rotation(monkeypatch):
    from unittest.mock import AsyncMock
    from services import agent_oauth_clients as svc
    from services.mcp_oauth_flow import InMemoryStore

    monkeypatch.setenv("MCP_OAUTH_AS_ISSUER", "https://issuer.example")
    monkeypatch.setattr(svc, "_check_agent", AsyncMock(return_value="agent"))
    save = AsyncMock(return_value={"agent_id": "agent"})
    monkeypatch.setattr(svc, "_write_registration", save)
    store = InMemoryStore()
    uri = "https://host.example/callback"
    options = dict(agent_id="agent", client_name="host", registered_by="operator", store=store,
                   client_secret="x" * 64)
    with pytest.raises(svc.OAuthClientRegistrationError):
        await svc.provision_oauth_client(**options, url_pilot=True, redirect_uris=[uri + " "])
    assert not store.clients
    await svc.provision_oauth_client(**options, url_pilot=True, redirect_uris=[uri])
    cid = save.await_args.args[1]
    assert cid.startswith("mcpc_url_") and len(cid) == 41 and int(cid[9:], 16) >= 0
    assert store.clients[cid]["redirect_uris"] == [uri]
    assert store.clients[cid]["token_endpoint_auth_method"] == "client_secret_basic"
    assert "x" * 64 not in json.dumps(store.clients)
    with pytest.raises(svc.OAuthClientRegistrationError):
        await svc.register_oauth_client(client_id=cid, agent_id="other", registered_by="operator")
    await svc.provision_oauth_client(**options, redirect_uris=["native:/callback"])
    assert not save.await_args.args[1].startswith("mcpc_url_")

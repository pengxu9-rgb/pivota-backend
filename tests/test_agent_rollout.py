import json
import pytest

from routes.mcp_purchase_identity import permits, AgentUserContext
from services import agent_rollout as policy


@pytest.mark.parametrize('host', policy.PLATFORMS)
def test_direct_agent_isolation(monkeypatch, host):
    buyer = AgentUserContext(agent_user_ref="user", issuer="https://issuer.example", subject="alice")
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", json.dumps([["a", host, "pilot", 40], ["b", host, "pilot", 40]]))
    key = policy.fingerprint("buyer-v1", "a", buyer.issuer, "direct", buyer.subject)
    assert not permits("a", buyer)
    for data in [[[key, 1, True]], [[key, 2147483647, False]], [[key, 2147483647, True]] * 2, {}]:
        monkeypatch.setenv("MCP_PILOT_BUYERS_JSON", json.dumps(data))
        assert not permits("a", buyer)
    monkeypatch.setenv("MCP_PILOT_BUYERS_JSON", json.dumps([[key, 2147483647, True]]))
    assert permits("a", buyer) and not permits("b", buyer)
    assert not policy.pilot("a", buyer.issuer, "oauth", buyer.subject)
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", '[["a","chance","off",30]]')
    assert not permits("a", buyer) and not permits("a", buyer, reading=True)


def test_card_bound_to_member_and_agent(monkeypatch):
    row = dict(agent_id="a", member_id="member", payment_method_id="card")
    key = policy.fingerprint("vic-v1", "a", "member", "card")
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", '[["a","chatgpt","pilot",10]]')
    monkeypatch.setenv("AGENPAZ_VIC_EVIDENCE_JSON", json.dumps([[key, 2147483647, True]]))
    assert policy.card_refusal(row) is None
    for field in row:
        assert policy.card_refusal({**row, field: "other"}) == "vic_eligibility_unknown"
    for raw in ['[]', 'null', 'xxx', '[["a","chatgpt","pilot",true]]', '[["a","chatgpt","pilot",1]]' * 2]:
        monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", raw)
        assert not policy.profile("a").mode == "pilot"
        assert policy.card_refusal(row) == "vic_eligibility_unknown"


def test_review_is_read_only_and_expires(monkeypatch):
    from scripts.agent_access_grant import compile_grant
    monkeypatch.setattr(policy.time, "time", lambda: 100)
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", '[["a","gemini","review",15]]')
    who = ["a", "https://issuer.example", "client", "reviewer"]
    grant = compile_grant(["review", who, 110, True], 100)
    assert "reviewer" not in json.dumps(grant)
    monkeypatch.setenv("MCP_REVIEWERS_JSON", json.dumps(grant["MCP_REVIEWERS_JSON"]))
    assert policy.readable(*who)
    assert not policy.pilot(*who)
    assert not policy.readable(*who[:-1], "someone-else")
    monkeypatch.setattr(policy.time, "time", lambda: 110)
    assert not policy.readable(*who)
    with pytest.raises(ValueError):
        compile_grant(["review", who, 999999, True], 100)

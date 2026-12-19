import json
import pytest

from routes.mcp_purchase_identity import permits, AgentUserContext
from services import agent_rollout as policy


@pytest.mark.parametrize('host', policy.PLATFORMS)
def test_direct_agent_isolation(monkeypatch, host):
    now = int(policy.time.time())
    buyer = AgentUserContext(agent_user_ref="user", issuer="https://issuer.example", subject="alice")
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", json.dumps([["a", host, "pilot", 40], ["b", host, "pilot", 40]]))
    key = policy.fingerprint("buyer-v1", "a", buyer.issuer, "direct", buyer.subject)
    assert not permits("a", buyer)
    for data in [[[key, 1, True]], [[key, now, now + 600, False]], [[key, now, now + 600, True]] * 2, {}]:
        monkeypatch.setenv("MCP_PILOT_BUYERS_JSON", json.dumps(data))
        assert not permits("a", buyer)
    monkeypatch.setenv("MCP_PILOT_BUYERS_JSON", json.dumps([[key, now, now + 600, True]]))
    assert permits("a", buyer) and not permits("b", buyer)
    assert not policy.pilot("a", buyer.issuer, "oauth", buyer.subject)
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", '[["a","chance","off",30]]')
    assert not permits("a", buyer) and not permits("a", buyer, reading=True)


def test_card_bound_to_member_and_agent(monkeypatch):
    now = int(policy.time.time())
    row = dict(agent_id="a", member_id="member", payment_method_id="card")
    key = policy.fingerprint("vic-v1", "a", "member", "card")
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", '[["a","chatgpt","pilot",10]]')
    monkeypatch.setenv("AGENPAZ_VIC_EVIDENCE_JSON", json.dumps([[key, now, now + 600, True]]))
    assert policy.card_refusal(row) is None
    row["vic_evidence_required"] = True
    assert policy.card_refusal(row) is None
    for field in ("agent_id", "member_id", "payment_method_id"):
        assert policy.card_refusal({**row, field: "other"}) == "vic_eligibility_unknown"
    for raw in ['[]', 'null', 'xxx', '[["a","chatgpt","pilot",true]]', '[["a","chatgpt","pilot",1]]' * 2]:
        monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", raw)
        assert not policy.profile("a").mode == "pilot"
        assert policy.card_refusal(row) is None  # rollout changes never reclassify admitted rows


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


@pytest.mark.parametrize("variable", [policy.PILOTS, policy.REVIEWERS, policy.CARDS])
def test_runtime_grant_lifetime_is_bounded_even_near_expiry(monkeypatch, variable, caplog):
    max_age = policy.MAX_AGE[variable]
    key = policy.fingerprint("fixture")
    monkeypatch.setattr(policy.time, "time", lambda: 100 + max_age - 1)
    for start, end, expected in [(100, 100 + max_age, True), (99, 100 + max_age, None),
                                 (100 + max_age, 101 + max_age, None)]:
        monkeypatch.setenv(variable, json.dumps([[key, start, end, True]]))
        assert policy.evidence(variable, "fixture") is expected
    for raw in [" " * 32769, json.dumps([[]] * 351)]:
        monkeypatch.setenv(variable, raw)
        assert policy.evidence(variable, "fixture") is None
    assert variable in caplog.text and key not in caplog.text


def test_stored_owner_and_direct_identity_share_revocation(monkeypatch):
    from scripts.agent_access_grant import compile_grant
    buyer = AgentUserContext(agent_user_ref="x", issuer="https://issuer.example", subject="alice")
    monkeypatch.setattr(policy.time, "time", lambda: 100)
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", '[["a","chance","pilot",50]]')
    grant = compile_grant(["pilot", ["a", buyer.issuer, "direct", "alice"], 120, True, "f"*64], 95)
    monkeypatch.setenv(policy.PILOTS, json.dumps(grant[policy.PILOTS]))
    assert permits("a", buyer)
    assert policy.stored_owner("a", "f"*64, buyer) and policy.stored_owner("a", "f"*64)
    assert not policy.stored_owner("a", "d"*64)
    assert not policy.stored_owner("a", "f"*64, buyer.model_copy(update={"subject": "bob"}))
    monkeypatch.setattr(policy.time, "time", lambda: 120)
    assert not policy.stored_owner("a", "f"*64) and not permits("a", buyer)


@pytest.mark.parametrize("raw", ['[["a","chatgpt","pilot",20]]', 'invalid', '[]'])
def test_unlisted_live_product_read_does_not_grant_purchases(monkeypatch, raw):
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", raw)
    monkeypatch.setenv("PIVOTA_ENV", "production")
    buyer = AgentUserContext(agent_user_ref="x", issuer="https://issuer.example", subject="alice")
    assert permits("b", buyer, reading=True) and not permits("b", buyer)
    assert not policy.stored_owner("b", "f"*64)


def test_unconfigured_sandbox_does_not_enroll_unrelated_partners(monkeypatch):
    monkeypatch.setenv("PIVOTA_ENV", "sandbox")
    monkeypatch.delenv("MCP_AGENT_ROLLOUT_JSON", raising=False)
    assert not policy.managed("partner")

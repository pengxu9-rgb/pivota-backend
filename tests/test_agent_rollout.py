import json
import pytest

from routes.mcp_purchase_identity import permits, AgentUserContext
from services import agent_rollout as policy


def test_absent_registry_preserves_primary_pair_and_existing_direct_checks(monkeypatch):
    monkeypatch.setenv("PIVOTA_ENV", "production")
    monkeypatch.delenv(policy.ROLLOUT, raising=False)
    monkeypatch.setenv("MCP_PURCHASE_CLIENT_ID", "primary")
    monkeypatch.setenv("MCP_PURCHASE_AGENT_ID", "a")
    monkeypatch.setenv("MCP_PURCHASE_CLIENTS_JSON", '[["second","b","SECOND"]]')
    issuer = "https://issuer.example"
    assert policy.pilot("a", issuer, "primary", "alice")
    assert not policy.pilot("a", issuer, "primary", "mcpguest_x")
    assert not policy.pilot("b", issuer, "primary", "alice")
    assert not policy.pilot("a", issuer, "second", "alice")
    assert not policy.pilot("b", issuer, "second", "alice")
    # Legacy signed partner identities need only the established user ref.
    # Their rail and merchant permissions are still checked downstream.
    legacy = AgentUserContext(agent_user_ref="verified-ref")
    assert not policy.managed("partner")
    assert permits("partner", legacy)
    assert policy.stored_owner("partner", "a"*64)
    assert not policy.stored_owner("partner", "")


@pytest.mark.parametrize("raw", ["", "null", "[", "[]", " " * 32769, '[["b","custom","pilot_open",20]]',
                                 '[["a","chatgpt","pilot_open",0]]',
                                 '[["a","chatgpt","pilot_open",10],["a","chatgpt","off",10]]'])
def test_explicit_registry_never_restores_defaults(monkeypatch, raw):
    monkeypatch.setenv("PIVOTA_ENV", "production")
    monkeypatch.setenv(policy.ROLLOUT, raw)
    monkeypatch.setenv("MCP_PURCHASE_CLIENT_ID", "primary")
    monkeypatch.setenv("MCP_PURCHASE_AGENT_ID", "a")
    buyer = AgentUserContext(agent_user_ref="x", issuer="https://issuer.example", subject="alice")
    assert not policy.pilot("a", buyer.issuer, "primary", buyer.subject)
    assert not permits("a", buyer)
    assert not policy.stored_owner("a", "a"*64)


@pytest.mark.parametrize("host", policy.PLATFORMS)
def test_open_buyers_are_isolated_from_grant_only_agents(monkeypatch, host):
    monkeypatch.setenv("PIVOTA_ENV", "production")
    monkeypatch.setenv(policy.ROLLOUT, json.dumps([
        ["a", host, "pilot_open", 30], ["b", host, "pilot", 30], ["c", host, "review", 30],
    ]))
    alice = AgentUserContext(agent_user_ref="x", issuer="https://issuer.example", subject="alice")
    bob = AgentUserContext(agent_user_ref="y", issuer=alice.issuer, subject="bob")
    monkeypatch.setattr(policy.time, "time", lambda: 100)
    monkeypatch.setenv(policy.PILOTS, json.dumps([
        [policy.fingerprint("buyer-v1", "b", bob.issuer, "direct", bob.subject), 90, 110, True],
        [policy.fingerprint("buyer-v1", "a", alice.issuer, "direct", alice.subject), 90, 110, False],
    ]))
    assert permits("a", alice) and permits("a", bob)
    assert not permits("a", None)
    assert permits("b", bob) and not permits("b", alice)
    assert not permits("c", bob) and not permits("unlisted", bob)
    owner = "a"*64
    assert policy.stored_owner("a", owner, alice) and policy.stored_owner("a", owner)
    assert not policy.stored_owner("a", "bogus")
    assert not policy.stored_owner("b", owner)
    for values in ({"issuer": None}, {"subject": None}, {"subject": " "}, {"subject": "mcpguest_s"}):
        invalid = alice.model_copy(update=values)
        assert not permits("a", invalid)
        assert not policy.stored_owner("a", owner, invalid)
    monkeypatch.setenv(policy.ROLLOUT, json.dumps([["a", host, "discovery", 30]]))
    assert not permits("a", alice) and not policy.stored_owner("a", owner)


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


@pytest.mark.parametrize("variable", [policy.PILOTS, policy.REVIEWERS])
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


@pytest.mark.parametrize("variable", [policy.PILOTS, policy.REVIEWERS])
def test_bad_rows_only_block_affected_grants(monkeypatch, variable, caplog):
    monkeypatch.setattr(policy.time, "time", lambda: 100)
    good = [policy.fingerprint("good"), 90, 120, True]
    bad = [policy.fingerprint("bad"), 90, 120, True]
    for conflicts in [
        [None, {}, [], [[]], [bad[0], 90, 91 + policy.MAX_AGE[variable], True]],
        [bad, [bad[0]]], [bad, [bad[0], 90, 120, False]], [bad, bad], [[*bad, {}]],
    ]:
        for rows in [[good, *conflicts], [*reversed(conflicts), good]]:
            monkeypatch.setenv(variable, json.dumps(rows))
            assert policy.evidence(variable, "good") is True
            assert policy.evidence(variable, "bad") is None
    for raw in ["[", "{}", json.dumps([good] + [None]*350), json.dumps([good]) + " "*32768]:
        monkeypatch.setenv(variable, raw)
        assert policy.evidence(variable, "good") is None
    assert good[0] not in caplog.text and bad[0] not in caplog.text


def test_ambiguous_stored_owner_cannot_authorize_either_buyer(monkeypatch):
    monkeypatch.setattr(policy.time, "time", lambda: 100)
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", '[["a","custom","pilot",30]]')
    def grant(subject, owner):
        return [policy.fingerprint("buyer-v1", "a", "issuer", "direct", subject),
                90, 120, True, policy.fingerprint("owner-v1", "a", owner)]

    good = grant("good", "a"*64)
    bad = grant("bad", "b"*64)
    for conflict in [grant("other", "b"*64), [[], 90, 120, True, bad[4]], [bad[0]]]:
        for rows in [[good, bad, conflict], [conflict, bad, good]]:
            monkeypatch.setenv(policy.PILOTS, json.dumps(rows))
            assert policy.stored_owner("a", "a"*64)
            assert policy.pilot("a", "issuer", "direct", "good")
            assert not policy.stored_owner("a", "b"*64)
            assert not policy.pilot("a", "issuer", "direct", "bad")
            assert not policy.pilot("a", "issuer", "direct", "other")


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


def test_invalid_entries_do_not_disable_other_agents(monkeypatch):
    for bad in (None, {}, ["b"], ["b", "custom", "pilot", 0], ["b", [], "pilot", 3]):
        rows = [["a", "chatgpt", "pilot", 30], bad, ["c", "custom", "review", 2]]
        monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", json.dumps(rows))
        assert policy.profile("a").mode == "pilot"
        assert policy.profile("b").mode != "pilot"
        assert policy.profile("c").mode == "review"
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", json.dumps([rows[0], rows[0], rows[-1]]))
    assert policy.profile("a").mode == "off" and policy.profile("c").mode == "review"

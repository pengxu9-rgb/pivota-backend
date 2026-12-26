import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException, Request

from routes import mcp_purchase_identity as bridge
from services import mcp_oauth_as as oauth
from services.payment_orchestration import a2a_rail_worker as worker


@pytest.mark.parametrize("binding", [None, "agent_federated"])
def test_buyer_context_uses_verifier_binding_only(binding):
    from routes.agent_user_auth import get_agent_user_context
    from services.agent_user_jwt import AgentUserIdentity

    identity = AgentUserIdentity(
        agent_user_ref="https://issuer.example:alice", issuer="https://issuer.example", subject="alice",
        claims={"federated_agent_id": "untrusted_other_agent"}, federated_agent_id=binding,
    )
    buyer = get_agent_user_context(ident=identity)
    assert buyer.federated_agent_id == binding
    assert buyer.agent_user_ref == identity.agent_user_ref
    assert "federated_agent_id" not in buyer.model_dump()
    assert get_agent_user_context(ident=None) is None


@pytest.mark.asyncio
async def test_purchase_token_binding(monkeypatch):
    monkeypatch.delenv("MCP_AGENT_ROLLOUT_JSON", raising=False)
    monkeypatch.delenv("MCP_PILOT_BUYERS_JSON", raising=False)
    resource = "https://commerce.example/mcp"
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    for name, value in {
        "MCP_OAUTH_AS_PRIVATE_KEY_PEM": pem, "MCP_OAUTH_AS_ISSUER": "https://auth.example",
        "MCP_OAUTH_AS_ALLOWED_RESOURCES": resource, "MCP_PURCHASE_RESOURCE": resource,
        "MCP_PURCHASE_CLIENT_ID": "client", "MCP_PURCHASE_AGENT_ID": "agent",
        "MCP_PURCHASE_OAUTH_ENABLED": "1",
    }.items():
        monkeypatch.setenv(name, value)
    lookup = AsyncMock(return_value="agent")
    monkeypatch.setattr(bridge.issuing_agent_assertion, "agent_for_oauth_client", lookup)

    async def verify(sub="alice", aud=resource, client="client", scope="pivota.checkout", agent="agent",
                     ttl=120, ordinary=None, **extra):
        token = oauth.mint_access_token(subject=sub, audience=aud, scope=[scope], ttl_seconds=ttl,
                                        extra_claims={"client_id": client, **extra})
        req = Request({"type": "http", "headers": [(b"x-pivota-purchase-oauth", token.encode()),
                                                    (b"x-api-key", b"fixture")]})
        return await bridge.purchase_buyer(req, SimpleNamespace(agent_id=agent), ordinary)

    alice = await verify()
    assert alice.agent_user_ref == (await verify()).agent_user_ref
    assert alice.agent_user_ref != (await verify(sub="bob")).agent_user_ref
    for args in (dict(sub="mcpguest_x"), dict(aud="other"), dict(client="unknown"), dict(agent="other"),
                 dict(scope="pivota.account"), dict(ttl=-1), dict(ordinary=alice)):
        with pytest.raises(HTTPException):
            await verify(**args)
    from services.agent_rollout import fingerprint
    # Existing primary registration keeps checkout on upgrade. Only the exact
    # configured scope, client and signed buyer can use it.
    assert bridge.permits("agent", alice)
    assert bridge.permits("agent", await verify(sub="bob"))
    assert not bridge.permits("agent", await verify(scope="pivota.discovery"))
    for registry in ("", "broken", "[]", '[["agent","chatgpt","off",30]]',
                     '[["agent","chatgpt","pilot",30]]', '[["other","custom","pilot_open",30]]'):
        monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", registry)
        assert not bridge.permits("agent", await verify())
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", '[["agent","chatgpt","pilot_open",30]]')
    assert bridge.permits("agent", await verify())
    assert not bridge.permits("agent", await verify(scope="pivota.discovery"))
    with pytest.raises(HTTPException):
        await verify(sub="mcpguest_x")
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", '[["agent","chatgpt","pilot",30]]')
    import time
    now = int(time.time())
    key = fingerprint("buyer-v1", "agent", alice.issuer, "client", "alice")
    monkeypatch.setenv("MCP_PILOT_BUYERS_JSON", json.dumps([[key, now, now + 600, True]]))
    assert bridge.permits("agent", await verify())
    assert not bridge.permits("agent", await verify(sub="bob"))
    read = await verify(scope="pivota.discovery")
    assert bridge.permits("agent", read, reading=True) and not bridge.permits("agent", read)
    with pytest.raises(HTTPException):
        await verify(scope="pivota.checkout pivota.discovery")
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", '[["agent","chatgpt","review",30]]')
    reviewer = fingerprint("review-v1", "agent", alice.issuer, "client", "alice")
    monkeypatch.setenv("MCP_REVIEWERS_JSON", json.dumps([[reviewer, now, now + 300, True]]))
    for scope in ("pivota.discovery", "pivota.checkout"):
        identity = await verify(scope=scope)
        assert bridge.permits("agent", identity, reading=True)
        assert not bridge.permits("agent", identity)
    monkeypatch.delenv("MCP_REVIEWERS_JSON")
    owner = await verify()
    assert owner.checkout_scope and owner.agent_user_ref == alice.agent_user_ref
    assert not bridge.permits("agent", owner, reading=True) and not bridge.permits("agent", owner)
    monkeypatch.delenv("MCP_AGENT_ROLLOUT_JSON")
    # Multiple hosts can prepare for the same buyer without sharing owner references.
    clients = [[f"client_{slot}", f"agent_{slot}", slot] for slot in ("GROK", "GEMINI", "MUSE", "FUTURE_1")]
    monkeypatch.setenv("MCP_PURCHASE_CLIENTS_JSON", json.dumps(clients))
    owners = {alice.agent_user_ref}
    for client_id, agent_id, _ in clients:
        lookup.return_value = agent_id
        hosted = await verify(client=client_id, agent=agent_id)
        assert not bridge.permits(agent_id, hosted)
        lookup.assert_awaited_with("https://auth.example", client_id)
        again = await verify(client=client_id, agent=agent_id)
        assert hosted.agent_user_ref == again.agent_user_ref
        assert hosted.agent_user_ref not in owners
        owners.add(hosted.agent_user_ref)
        for invalid in (dict(agent="agent"), dict(sub="mcpguest_x"), dict(scope="pivota.account"),
                        dict(client=client_id.lower()), dict(client=" " + client_id)):
            with pytest.raises(HTTPException):
                await verify(**{"client": client_id, "agent": agent_id, **invalid})
    monkeypatch.setenv("MCP_PURCHASE_CLIENTS_JSON", json.dumps(clients + [clients[0]]))
    with pytest.raises(HTTPException):
        await verify(client=client_id, agent=agent_id)
    lookup.return_value = "agent"
    assert (await verify()).agent_user_ref == alice.agent_user_ref
    # Owner recovery needs an exact original identity and scope, but no live buyer grant.
    url_id = "mcpc_url_" + "3" * 32
    lookup.return_value = "agent_url"
    monkeypatch.setenv("MCP_PURCHASE_CLIENTS_JSON", json.dumps([[url_id, "agent_url", "TEST"]]))
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", '[["agent_url","copilot","url_pilot",20]]')
    owner = await verify(client=url_id, agent="agent_url")
    assert bridge.url_identity("agent_url", owner) and not bridge.permits_url("agent_url", owner)
    for bad in ({"scope": "pivota.checkout "}, {"scope": "pivota.checkout pivota.checkout"},
                {"scope": "pivota.checkout pivota.account"}, {"scope": "pivota.discovery"},
                {"scp": ["pivota.checkout"]}, {"azp": "other"}, {"sub": "alice "}):
        with pytest.raises(HTTPException):
            await verify(client=url_id, agent="agent_url", **bad)
    for bad in ("http://commerce.example/mcp", "https://commerce.example/ucp/mcp",
                "https://commerce.example/commerce/mcp", resource + "?path=/mcp"):
        with monkeypatch.context() as local:
            local.setenv("MCP_PURCHASE_RESOURCE", bad)
            local.setenv("MCP_OAUTH_AS_ALLOWED_RESOURCES", bad)
            with pytest.raises(HTTPException):
                await verify(client=url_id, agent="agent_url", aud=bad)
    monkeypatch.delenv("MCP_AGENT_ROLLOUT_JSON")
    with pytest.raises(HTTPException):
        await verify(client=url_id, agent="agent_url")
    lookup.return_value = None
    with pytest.raises(HTTPException):
        await verify()
    monkeypatch.delenv("MCP_PURCHASE_OAUTH_ENABLED")
    with pytest.raises(HTTPException):
        await verify()


@pytest.mark.asyncio
async def test_gate_shutdown_parks_hosted_purchase(monkeypatch):
    monkeypatch.setattr(worker.purchase_consent, "gate_on", lambda: False)
    release = AsyncMock()
    monkeypatch.setattr(worker.ledger, "release_claim", release)
    for state in ("opened", "needs_payment_method", "quoting"):
        release.reset_mock()
        row = {"id": "ap_test", "member_id": "buyer", "hosted_terms_version": "v1", "state": state}
        assert await worker.step(Mock(), row, "worker") == "hosted_consent_unavailable"
        release.assert_awaited_once()
        assert release.await_args.kwargs["last_error_code"] == "hosted_consent_unavailable"


@pytest.mark.asyncio
async def test_gate_shutdown_never_strands_an_approved_or_writing_hosted_purchase(monkeypatch):
    monkeypatch.setattr(worker.purchase_consent, "gate_on", lambda: False)
    monkeypatch.setattr(worker.ledger, "release_claim", AsyncMock())
    seen = []

    async def fake_step(s):
        seen.append(s.row["state"])
        return "handled"

    monkeypatch.setitem(worker._STEPS, "awaiting_authorization", fake_step)
    monkeypatch.setitem(worker._STEPS, "opened", fake_step)
    approved = {"id": "ap_a", "member_id": "buyer", "hosted_terms_version": "v1", "state": "awaiting_authorization"}
    assert await worker.step(Mock(), approved, "worker") != "hosted_consent_unavailable"
    ordinary = {"id": "ap_o", "member_id": "buyer", "hosted_terms_version": None, "state": "opened"}
    assert await worker.step(Mock(), ordinary, "worker") != "hosted_consent_unavailable"
    assert seen == ["awaiting_authorization", "opened"]


def test_sentry_redacts_the_purchase_bearers():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "config" / "sentry_config.py").read_text()
    assert '"x-pivota-purchase-oauth"' in text and '"x-agent-user-jwt"' in text


def test_url_grant_is_not_portable_across_agents_subjects_or_surfaces(monkeypatch):
    import time
    from services import agent_rollout as policy
    from scripts.agent_access_grant import compile_grant

    now = int(time.time())
    issuer = "https://issuer.example"
    agent = "test_url_agent"
    other = "other_agent"
    row = compile_grant(["url", [agent, issuer, "direct", "alice"], now + 1800, True], now)[policy.URL_BUYERS][0]
    monkeypatch.setenv(policy.ROLLOUT, json.dumps([[a, "custom", "url_partner", 12] for a in (agent, other)]))
    monkeypatch.setenv(policy.URL_BUYERS, json.dumps([row]))
    buyer = bridge.AgentUserContext(issuer=issuer, subject="alice", agent_user_ref=issuer + ":alice",
                                    federated_agent_id=agent)
    assert bridge.permits_url(agent, buyer)
    assert not bridge.permits(agent, buyer)
    assert not bridge.permits(agent, buyer, reading=True)
    assert not policy.stored_owner(agent, "a" * 64)
    assert not bridge.permits_url(other, buyer.model_copy(update={"federated_agent_id": other}))
    for change in ({"federated_agent_id": other}, {"federated_agent_id": None},
                   {"agent_user_ref": issuer + ":bob"}, {"subject": "bob", "agent_user_ref": issuer + ":bob"}):
        assert not bridge.permits_url(agent, buyer.model_copy(update=change))
    for invalid in ([row, row], [[*row, "b" * 64]], [[*row[:3], False]], [], [[row[0], 1, 2, True]]):
        monkeypatch.setenv(policy.URL_BUYERS, json.dumps(invalid))
        assert not bridge.permits_url(agent, buyer)
        assert bridge.url_identity(agent, buyer)
    monkeypatch.setenv(policy.URL_BUYERS, json.dumps([row]))
    monkeypatch.setenv(policy.ROLLOUT, json.dumps([[agent, "custom", "url_pilot", 12]]))
    assert not bridge.url_identity(agent, buyer)
    assert not bridge.permits_url(agent, buyer)

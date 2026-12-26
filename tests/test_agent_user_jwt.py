import json
import time

import pytest
import jwt
from jwt import algorithms
from cryptography.hazmat.primitives.asymmetric import rsa

from services.agent_user_jwt import AgentUserJwtError, verify_agent_user_jwt


def _mk_rsa_jwks(kid: str = "k1"):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update({"kid": kid, "use": "sig", "alg": "RS256"})
    return key, {"keys": [jwk]}


def test_verify_agent_user_jwt_accepts_rs256_and_prefixes_issuer(monkeypatch):
    private_key, jwks = _mk_rsa_jwks(kid="kid_1")
    monkeypatch.setenv("AGENT_USER_JWKS_JSON", json.dumps(jwks))
    monkeypatch.setenv("AGENT_USER_JWT_ISSUER", "https://agent.tools.example")
    monkeypatch.setenv("AGENT_USER_JWT_AUDIENCE", "pivota")

    now = int(time.time())
    token = jwt.encode(
        {"iss": "https://agent.tools.example", "sub": "user_123", "aud": "pivota", "iat": now, "exp": now + 60},
        key=private_key,
        algorithm="RS256",
        headers={"kid": "kid_1"},
    )

    ident = verify_agent_user_jwt(token)
    assert ident.agent_user_ref == "https://agent.tools.example:user_123"
    assert ident.issuer == "https://agent.tools.example"
    assert ident.subject == "user_123"


def test_verify_agent_user_jwt_rejects_wrong_audience(monkeypatch):
    private_key, jwks = _mk_rsa_jwks(kid="kid_1")
    monkeypatch.setenv("AGENT_USER_JWKS_JSON", json.dumps(jwks))
    monkeypatch.setenv("AGENT_USER_JWT_ISSUER", "https://agent.tools.example")
    monkeypatch.setenv("AGENT_USER_JWT_AUDIENCE", "pivota")

    now = int(time.time())
    token = jwt.encode(
        {"iss": "https://agent.tools.example", "sub": "user_123", "aud": "other", "iat": now, "exp": now + 60},
        key=private_key,
        algorithm="RS256",
        headers={"kid": "kid_1"},
    )

    with pytest.raises(AgentUserJwtError):
        verify_agent_user_jwt(token)



def test_url_partner_rejects_conflicting_signed_aliases_only_for_the_pilot(monkeypatch):
    from dataclasses import replace
    from routes.agent_user_auth import get_agent_user_context
    from routes.mcp_purchase_identity import url_identity

    key, jwks = _mk_rsa_jwks()
    issuer = "https://agent.tools.example"
    monkeypatch.setenv("AGENT_USER_JWKS_JSON", json.dumps(jwks))
    monkeypatch.setenv("AGENT_USER_JWT_ISSUER", issuer)
    monkeypatch.setenv("AGENT_USER_JWT_AUDIENCE", "pivota")
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", '[["host","perplexity","url_partner",10]]')
    now = int(time.time())

    def buyer(**extra):
        token = jwt.encode({"iss": issuer, "sub": "alice", "aud": "pivota", "iat": now,
                            "exp": now + 60, **extra}, key, algorithm="RS256", headers={"kid": "k1"})
        ident = replace(verify_agent_user_jwt(token), federated_agent_id="host")
        return get_agent_user_context(ident=ident)

    assert url_identity("host", buyer())
    for alias in ("agent_user_ref", "agentUserRef", "user_ref", "userRef"):
        for value in ("alice", issuer + ":alice"):
            assert url_identity("host", buyer(**{alias: value}))
        for bad in ("bob", None, "", "alice "):
            assert not url_identity("host", buyer(**{alias: bad}))
    for sub in (" alice", "alice ", issuer + ":alice", "mcpguest_user"):
        assert not url_identity("host", buyer(sub=sub))
    ambiguous = buyer(agent_user_ref="alice", userRef="bob")
    assert ambiguous.agent_user_ref == issuer + ":alice"
    assert "conflicting_subject_alias" not in ambiguous.model_dump()
    assert not url_identity("host", ambiguous)

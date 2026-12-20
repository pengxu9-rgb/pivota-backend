"""Exercise the public issuer, an actual JWT, consent and quota enforcement offline."""

import base64
import hashlib
import json
import re
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes import mcp_oauth_as as router
from services import agent_user_jwt, buyer_access_token, mcp_oauth_as as core, mcp_oauth_flow as flow
from services import mcp_open_discovery as discovery

AS = "https://auth.example"
ISSUER = AS + "/oauth/discovery"
METADATA = "/.well-known/oauth-authorization-server/oauth/discovery"
REGISTER = "/oauth/discovery/register"
REDIRECT = "https://connector.example/callback"
RESOURCE = "https://gateway.example/discovery/mcp"
COMMERCE = "https://gateway.example/mcp"
VERIFIER = "a" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
SCOPE = "pivota.discovery"


@pytest.fixture()
def client(monkeypatch):
    for name, value in {
        "MCP_OAUTH_AS_ENABLED": "1", "MCP_OPEN_DISCOVERY_ENABLED": "1",
        "MCP_OAUTH_AS_ISSUER": AS, "MCP_OAUTH_AS_ALLOWED_RESOURCES": COMMERCE,
        "MCP_OAUTH_AS_REQUEST_SECRET": "synthetic-request-secret", "MCP_OAUTH_AS_ALLOW_EPHEMERAL_KEY": "1",
        "MCP_OAUTH_AS_STORE": "memory", "MCP_OPEN_DISCOVERY_RESOURCE": RESOURCE,
        "MCP_OAUTH_AS_GUEST_SUBJECTS": "1", "MCP_OAUTH_AS_LOGIN_URL": AS + "/oauth/login",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("MCP_OAUTH_AS_PRIVATE_KEY_PEM", raising=False)
    monkeypatch.setattr(router, "_MEMORY_STORE", flow.InMemoryStore())
    monkeypatch.setattr(discovery, "is_deployed", lambda: False)
    monkeypatch.setattr(discovery, "admission", discovery.RegistrationAdmission())
    monkeypatch.setattr(core, "_KEY_CACHE", {})
    monkeypatch.setattr(agent_user_jwt, "_JWKS_CACHE", {})

    async def subject(request):
        return request.headers.get("x-test-buyer", "private-id")

    async def audit(*args):
        pass

    monkeypatch.setattr(router, "resolve_buyer_subject", subject)
    monkeypatch.setattr(router, "_record_agent_consent", audit)
    app = FastAPI()
    app.include_router(router.router)
    http = TestClient(app)
    http.follow_redirects = False
    return http


def register(client, **attrs):
    r = client.post(REGISTER, json={"redirect_uris": [REDIRECT], **attrs})
    assert r.status_code == 201 and r.headers["cache-control"] == "no-store"
    assert r.json()["scope"] == SCOPE
    return r.json()


def query(cid, **overrides):
    return {
        "response_type": "code", "client_id": cid, "redirect_uri": REDIRECT,
        "resource": RESOURCE, "state": "state", "code_challenge_method": "S256",
        "code_challenge": CHALLENGE, **overrides,
    }


def consent_form(client, cid):
    page = client.get("/oauth/authorize", params=query(cid))
    assert page.status_code == 200
    assert "pseudonymous ID" in page.text and "https://connector.example" in page.text
    assert "private-id" not in page.text and "pivota.checkout" not in page.text
    assert page.headers["cache-control"] == "no-store" and page.headers["x-frame-options"] == "DENY"
    return {"signed_request": re.search(r'name="signed_request" value="([^"]+)"', page.text)[1],
            "decision": "approve"}


def approved(client, cid):
    result = client.post("/oauth/authorize/decision", data=consent_form(client, cid))
    assert result.status_code == 302 and not result.cookies
    args = parse_qs(urlsplit(result.headers["location"]).query)
    assert args["state"] == ["state"] and args["iss"] == [ISSUER]
    return {"client_id": cid, "redirect_uri": REDIRECT, "grant_type": "authorization_code",
            "code_verifier": VERIFIER, "code": args["code"][0]}


def claims(client, response):
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    out = response.json()
    assert out["scope"] == SCOPE and out["expires_in"] == 900
    key = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(client.get("/.well-known/jwks.json").json()["keys"][0]))
    body = jwt.decode(out["access_token"], key=key, algorithms=["RS256"], audience=RESOURCE, issuer=ISSUER)
    assert re.fullmatch(r"mcpdu_[0-9a-f]{64}", body["sub"])
    assert body["exp"] - body["iat"] == 900 and body["aud"] == RESOURCE and body["jti"]
    assert body["token_type"] == "access" and body["scope"] == SCOPE
    assert "private-id" not in str(body)
    return body


def test_automatic_onboarding_and_rotation(client, caplog, monkeypatch):
    caplog.set_level("INFO", logger="services.mcp_open_discovery")
    meta = client.get(METADATA).json()
    assert meta["issuer"] == ISSUER and meta["scopes_supported"] == [SCOPE]
    assert meta["registration_endpoint"] == AS + REGISTER
    assert meta["authorization_endpoint"] == AS + "/oauth/authorize"
    assert meta["token_endpoint"] == AS + "/oauth/token"
    assert meta["code_challenge_methods_supported"] == ["S256"]
    assert client.get("/.well-known/oauth-authorization-server").json() == core.authorization_server_metadata()

    cid = register(client)["client_id"]
    assert re.fullmatch("mcpd_[0-9a-f]{32}", cid)
    form = approved(client, cid)
    for field, value in (("scope", "pivota.checkout"), ("resource", COMMERCE), ("code_verifier", "é" * 50)):
        assert client.post("/oauth/token", data={**form, field: value}).status_code == 400
    result = client.post("/oauth/token", data=form)
    payload = claims(client, result)
    assert payload["client_id"] == cid
    assert client.post("/oauth/token", data=form).status_code == 400
    refresh = {"grant_type": "refresh_token", "client_id": cid, "refresh_token": result.json()["refresh_token"]}
    for field, value in (("scope", "pivota.account"), ("resource", COMMERCE)):
        assert client.post("/oauth/token", data={**refresh, field: value}).status_code == 400
    updated = client.post("/oauth/token", data=refresh)
    assert claims(client, updated)["sub"] == payload["sub"]
    assert client.post("/oauth/token", data=refresh).status_code == 400
    other = register(client)["client_id"]
    assert claims(client, client.post("/oauth/token", data=approved(client, other)))["sub"] == payload["sub"]
    messages = "\n".join(r.getMessage() for r in caplog.records if r.name == discovery.__name__)
    assert "outcome=issued" in messages and "outcome=refreshed" in messages and "outcome=rejected" in messages
    assert not any(s in messages for s in (cid, "private-id", REDIRECT, VERIFIER, refresh["refresh_token"]))

    token = result.json()["access_token"]
    with pytest.raises(buyer_access_token.BuyerTokenError):
        buyer_access_token.verify_buyer_access_token(token, required_scope=SCOPE)
    monkeypatch.setenv("AGENT_USER_JWKS_JSON", json.dumps(core.build_jwks()))
    monkeypatch.setenv("AGENT_USER_JWT_ISSUERS", ISSUER)
    monkeypatch.setenv("AGENT_USER_JWT_AUDIENCE", RESOURCE)
    with pytest.raises(agent_user_jwt.AgentUserJwtError, match="Discovery credential"):
        agent_user_jwt.verify_agent_user_jwt(token)


@pytest.mark.parametrize("metadata", [
    {"scope": "pivota.checkout"}, {"scope": "pivota.account pivota.discovery"}, {"grant_types": ["password"]},
    {"client_id": "mcpc_private"}, {"source_grants": "*"}, {"agent_id": "agent_1"},
    {"redirect_uris": ["http://invalid.example"]}, {"redirect_uris": ["javascript:noop"]},
    {"redirect_uris": ["https://first.example@second.example"]}, {"redirect_uris": ["https://*.example"]},
    {"redirect_uris": ["https://test.example:0"]}, {"redirect_uris": [REDIRECT + "#code"]},
    {"redirect_uris": [REDIRECT + "?%63ode=bad"]}, {"redirect_uris": [REDIRECT + "%0a"]},
    {"redirect_uris": [REDIRECT + "%5C"]}, {"redirect_uris": [REDIRECT + "?iss=hello"]},
    {"redirect_uris": ["https://foo:65536"]}, {"redirect_uris": ["https://foo/%00"]},
    {"redirect_uris": ["http://localhost.evil.example:8080"]}, {"redirect_uris": [REDIRECT] * 6},
])
def test_self_serve_metadata_restrictions(client, metadata):
    response = client.post(REGISTER, json={"redirect_uris": [REDIRECT], **metadata})
    assert response.status_code == 400 and not router._MEMORY_STORE.clients


def test_exact_scope_on_standard_dcr_and_legacy_separation(client, monkeypatch):
    base = {"redirect_uris": [REDIRECT]}
    tagged = client.post("/oauth/register", json={**base, "scope": SCOPE}).json()
    assert tagged["client_id"].startswith("mcpd_")
    legacy = client.post("/oauth/register", json=base).json()["client_id"]
    assert legacy.startswith("mcpc_")
    assert client.get("/oauth/authorize", params=query(legacy, scope=SCOPE)).status_code == 400
    monkeypatch.setenv("MCP_OAUTH_AS_ALLOWED_RESOURCES", f"{COMMERCE},{RESOURCE}")
    assert client.get("/oauth/authorize", params=query(legacy)).status_code == 400
    assert client.get(METADATA).status_code == 404
    assert client.get("/oauth/authorize", params=query(legacy, resource=COMMERCE)).status_code == 200


def test_limits_use_observed_address_and_never_trust_the_first_hop(client):
    req = {"redirect_uris": ["http://127.0.0.1:3123/callback"]}
    for i in range(6):
        response = client.post(REGISTER if i < 5 else "/oauth/register", json={**req, "scope": SCOPE},
                               headers={"x-forwarded-for": f"192.0.2.{i}, 198.51.100.3, 198.51.100.1"})
        assert response.status_code == (201 if i < 5 else 429)
    assert response.headers["retry-after"] == "60"
    assert client.post(REGISTER, json=req, headers={"x-forwarded-for": "198.51.100.5, 198.51.100.1"}).status_code == 201
    assert "198.51.100" not in str(router._MEMORY_STORE.registrations)


def test_login_binding_deny_and_real_consent_required(client):
    cid = register(client)["client_id"]
    page = client.get("/oauth/authorize", params=query(cid), headers={"x-test-buyer": ""})
    assert page.status_code == 302 and page.headers["location"].startswith(AS + "/oauth/login?")
    form = consent_form(client, cid)
    for identity in ("", "mcpguest_fake", "other-user"):
        resp = client.post("/oauth/authorize/decision", data=form, headers={"x-test-buyer": identity})
        assert resp.status_code in (400, 401) and not resp.cookies
    denied = client.post("/oauth/authorize/decision", data={**form, "decision": "deny"})
    assert denied.status_code == 302 and "access_denied" in denied.headers["location"]
    assert not router._MEMORY_STORE.codes


@pytest.mark.parametrize("overrides", [
    {"scope": "pivota.account"}, {"scope": "pivota.checkout"}, {"scope": SCOPE + " pivota.checkout"},
    {"resource": COMMERCE}, {"resource": RESOURCE + "/"}, {"code_challenge": "x"},
    {"code_challenge_method": "plain"}, {"redirect_uri": REDIRECT + "/"},
])
def test_discovery_client_cannot_broaden_request(client, overrides):
    cid = register(client)["client_id"]
    assert client.get("/oauth/authorize", params=query(cid, **overrides)).status_code == 400


def test_disabled_and_revoked_clients_cannot_authorize_redeem_or_refresh(client, monkeypatch):
    cid = register(client)["client_id"]
    result = client.post("/oauth/token", data=approved(client, cid))
    refresh = {"grant_type": "refresh_token", "client_id": cid, "refresh_token": result.json()["refresh_token"]}
    pending_code = approved(client, cid)
    pending_approval = consent_form(client, cid)
    for flag, revoked in [("0", None), ("1", 1)]:
        monkeypatch.setenv("MCP_OPEN_DISCOVERY_ENABLED", flag)
        router._MEMORY_STORE.clients[cid]["disabled_at"] = revoked
        assert client.post("/oauth/authorize/decision", data=pending_approval).status_code >= 400
        assert client.post("/oauth/token", data=pending_code).status_code >= 400
        assert client.post("/oauth/token", data=refresh).status_code >= 400
        assert client.get("/oauth/authorize", params=query(cid)).status_code >= 400
    monkeypatch.delenv("MCP_OPEN_DISCOVERY_ENABLED")
    assert client.get(METADATA).status_code == 404
    assert client.post(REGISTER, json={}).status_code == 404
    assert client.post("/oauth/register", json={"redirect_uris": [REDIRECT], "scope": SCOPE}).status_code == 404


def test_no_plaintext_secret_and_confidential_auth(client):
    result = register(client, token_endpoint_auth_method="client_secret_basic")
    cid, secret = result["client_id"], result["client_secret"]
    assert result["client_secret_expires_at"] == 0
    assert secret not in str(router._MEMORY_STORE.clients)
    req = approved(client, cid)
    assert client.post("/oauth/token", data=req).status_code == 401
    claims(client, client.post("/oauth/token", data=req, auth=(cid, secret)))


def test_duplicate_parameters_and_oversized_metadata_refused(client):
    assert client.post(REGISTER, content='{"scope":"x","scope":"x"}').status_code == 400
    assert client.post(REGISTER, json={"client_name": "a" * 17000}).status_code == 400
    cid = register(client)["client_id"]
    assert client.get("/oauth/authorize", params=query(cid, scope=["pivota.checkout", SCOPE])).status_code == 400
    assert client.post("/oauth/token", data={"client_id": cid, "resource": [COMMERCE, RESOURCE]}).status_code == 400


def test_preflight_slots_and_invalid_attempt_limit_are_bounded(client):
    for _ in range(3):
        assert discovery.admission.enter("synthetic")
    assert client.post(REGISTER, json={"redirect_uris": [REDIRECT]}).status_code == 429
    discovery.admission.leave()
    for i in range(11):
        response = client.post(REGISTER, json={})
        assert response.status_code == (400 if i < 10 else 429)
    assert not router._MEMORY_STORE.clients


def test_storage_errors_deny_enrollment_and_redact_details(client, monkeypatch, caplog):
    async def unavailable(*args):
        raise RuntimeError("private-db-message")

    monkeypatch.setattr(router._MEMORY_STORE, "save_discovery_client", unavailable)
    for _ in range(4):
        response = client.post(REGISTER, json={"redirect_uris": [REDIRECT]})
        assert response.status_code == 503
        assert "private-db-message" not in response.text + caplog.text


def test_unsafe_issuer_config_does_not_advertise_or_enroll(client, monkeypatch):
    monkeypatch.setattr(discovery, "is_deployed", lambda: True)
    assert client.get(METADATA).status_code == 404
    monkeypatch.setattr(discovery, "is_deployed", lambda: False)
    for resource in (COMMERCE, "http://gateway.example/discovery/mcp", RESOURCE + "?", RESOURCE + "/"):
        monkeypatch.setenv("MCP_OPEN_DISCOVERY_RESOURCE", resource)
        assert client.get(METADATA).status_code == 404
        assert client.post(REGISTER, json={"redirect_uris": [REDIRECT]}).status_code == 404

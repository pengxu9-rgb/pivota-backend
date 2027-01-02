"""Router-level e2e for the MCP OAuth AS (isolated app, in-memory store, stubbed buyer login)."""

from __future__ import annotations

import base64
import hashlib
import json
import re

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import services.mcp_oauth_as as core
import routes.mcp_oauth_as as as_router

ISSUER = "https://api.pivota.cc"
RESOURCE = "https://pivota-agent-production.up.railway.app/mcp"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("MCP_OAUTH_AS_ENABLED", "1")
    monkeypatch.setenv("MCP_OAUTH_AS_ISSUER", ISSUER)
    monkeypatch.setenv("MCP_OAUTH_AS_ALLOW_EPHEMERAL_KEY", "1")
    monkeypatch.setenv("MCP_OAUTH_AS_KEY_ID", "router-kid")
    monkeypatch.setenv("MCP_OAUTH_AS_STORE", "memory")
    monkeypatch.setenv("MCP_OAUTH_AS_REQUEST_SECRET", "router-test-secret-0123456789")
    monkeypatch.setenv("MCP_OAUTH_AS_ALLOWED_RESOURCES", RESOURCE)
    core._KEY_CACHE.clear()
    as_router._MEMORY_STORE.clients.clear()
    as_router._MEMORY_STORE.codes.clear()
    as_router._MEMORY_STORE.consumed.clear()
    as_router._MEMORY_STORE.refresh.clear()

    async def _fake_subject(request):
        return "buyer-test"
    monkeypatch.setattr(as_router, "resolve_buyer_subject", _fake_subject)

    app = FastAPI()
    app.include_router(as_router.router)
    return TestClient(app)


def pkce_pair():
    verifier = base64.urlsafe_b64encode(b"v" * 48).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def test_discovery_and_jwks(client):
    m = client.get("/.well-known/oauth-authorization-server").json()
    assert m["issuer"] == ISSUER
    assert m["registration_endpoint"].endswith("/oauth/register")
    j = client.get("/.well-known/jwks.json").json()
    assert j["keys"][0]["kty"] == "RSA"


def test_full_browser_flow_to_access_token(client):
    # 1. DCR
    reg = client.post("/oauth/register", json={"redirect_uris": [REDIRECT], "client_name": "Claude"})
    assert reg.status_code == 201, reg.text
    client_id = reg.json()["client_id"]

    # 2. /authorize -> consent page (buyer is "logged in" via the stub)
    verifier, challenge = pkce_pair()
    auth = client.get("/oauth/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
        "scope": "pivota.checkout", "state": "s1",
        "code_challenge": challenge, "code_challenge_method": "S256", "resource": RESOURCE,
    })
    assert auth.status_code == 200, auth.text
    signed = re.search(r'name="signed_request" value="([^"]+)"', auth.text).group(1)
    signed = signed.replace("&amp;", "&")

    # 3. approve -> redirect with code
    dec = client.post("/oauth/authorize/decision",
                      data={"signed_request": signed, "decision": "approve", "state": "s1"},
                      follow_redirects=False)
    assert dec.status_code == 302, dec.text
    loc = dec.headers["location"]
    assert loc.startswith(REDIRECT)
    code = re.search(r"[?&]code=([^&]+)", loc).group(1)
    assert re.search(r"[?&]state=s1", loc)

    # 4. token exchange
    tok = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "client_id": client_id, "code": code,
        "redirect_uri": REDIRECT, "code_verifier": verifier,
    })
    assert tok.status_code == 200, tok.text
    body = tok.json()
    assert body["token_type"] == "Bearer"
    assert body["refresh_token"]

    # 5. the access token verifies against the published JWKS, bound to buyer + resource
    jwks = client.get("/.well-known/jwks.json").json()
    key = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(jwks["keys"][0]))
    claims = jwt.decode(body["access_token"], key=key, algorithms=["RS256"], audience=RESOURCE, issuer=ISSUER)
    assert claims["sub"] == "buyer-test"
    assert claims["aud"] == RESOURCE


def test_deny_redirects_with_access_denied(client):
    reg = client.post("/oauth/register", json={"redirect_uris": [REDIRECT]})
    client_id = reg.json()["client_id"]
    _, challenge = pkce_pair()
    auth = client.get("/oauth/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
        "code_challenge": challenge, "code_challenge_method": "S256", "resource": RESOURCE})
    signed = re.search(r'name="signed_request" value="([^"]+)"', auth.text).group(1).replace("&amp;", "&")
    dec = client.post("/oauth/authorize/decision",
                      data={"signed_request": signed, "decision": "deny", "state": ""},
                      follow_redirects=False)
    assert dec.status_code == 302
    assert "error=access_denied" in dec.headers["location"]


def test_authorize_refuses_unlisted_resource(client):
    reg = client.post("/oauth/register", json={"redirect_uris": [REDIRECT]})
    client_id = reg.json()["client_id"]
    _, challenge = pkce_pair()
    auth = client.get("/oauth/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
        "code_challenge": challenge, "code_challenge_method": "S256",
        "resource": RESOURCE + "/other"})
    assert auth.status_code == 400
    assert auth.json()["error"] == "invalid_target"


def test_disabled_returns_404(monkeypatch):
    monkeypatch.setenv("MCP_OAUTH_AS_ENABLED", "0")
    app = FastAPI()
    app.include_router(as_router.router)
    c = TestClient(app)
    assert c.get("/.well-known/oauth-authorization-server").status_code == 404
    assert c.post("/oauth/register", json={"redirect_uris": [REDIRECT]}).status_code == 404


def test_token_rejects_tampered_pkce(client):
    reg = client.post("/oauth/register", json={"redirect_uris": [REDIRECT]})
    client_id = reg.json()["client_id"]
    _, challenge = pkce_pair()
    auth = client.get("/oauth/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
        "code_challenge": challenge, "code_challenge_method": "S256", "resource": RESOURCE})
    signed = re.search(r'name="signed_request" value="([^"]+)"', auth.text).group(1).replace("&amp;", "&")
    dec = client.post("/oauth/authorize/decision",
                      data={"signed_request": signed, "decision": "approve", "state": ""},
                      follow_redirects=False)
    code = re.search(r"[?&]code=([^&]+)", dec.headers["location"]).group(1)
    tok = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "client_id": client_id, "code": code,
        "redirect_uri": REDIRECT, "code_verifier": "y" * 64})  # wrong verifier
    assert tok.status_code == 400
    assert tok.json()["error"] == "invalid_grant"


# ---------------------------------------------------------------- guest-subject mode

@pytest.fixture()
def guest_client(monkeypatch):
    """AS with guest subjects ENABLED and NO account session (resolve_buyer_subject -> None)."""
    monkeypatch.setenv("MCP_OAUTH_AS_ENABLED", "1")
    monkeypatch.setenv("MCP_OAUTH_AS_ISSUER", ISSUER)
    monkeypatch.setenv("MCP_OAUTH_AS_ALLOW_EPHEMERAL_KEY", "1")
    monkeypatch.setenv("MCP_OAUTH_AS_KEY_ID", "guest-kid")
    monkeypatch.setenv("MCP_OAUTH_AS_STORE", "memory")
    monkeypatch.setenv("MCP_OAUTH_AS_REQUEST_SECRET", "router-test-secret-0123456789")
    monkeypatch.setenv("MCP_OAUTH_AS_ALLOWED_RESOURCES", RESOURCE)
    monkeypatch.setenv("MCP_OAUTH_AS_GUEST_SUBJECTS", "1")
    core._KEY_CACHE.clear()
    for attr in ("clients", "codes", "consumed", "refresh"):
        getattr(as_router._MEMORY_STORE, attr).clear()

    async def _no_subject(request):
        return None
    monkeypatch.setattr(as_router, "resolve_buyer_subject", _no_subject)

    app = FastAPI()
    app.include_router(as_router.router)
    # https base_url so the Secure guest cookie is actually stored+sent across requests
    return TestClient(app, base_url="https://testserver")


def _authorize_and_get_signed(c, client_id, challenge, scope="pivota.checkout"):
    auth = c.get("/oauth/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
        "scope": scope, "state": "g1",
        "code_challenge": challenge, "code_challenge_method": "S256", "resource": RESOURCE})
    assert auth.status_code == 200, auth.text
    return re.search(r'name="signed_request" value="([^"]+)"', auth.text).group(1).replace("&amp;", "&")


def _decode(c, access_token):
    jwks = c.get("/.well-known/jwks.json").json()
    key = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(jwks["keys"][0]))
    return jwt.decode(access_token, key=key, algorithms=["RS256"], audience=RESOURCE, issuer=ISSUER)


def test_guest_disabled_returns_login_required(client, monkeypatch):
    # the default `client` fixture logs a buyer in; drop that so no subject resolves and guests
    # are OFF — must reproduce the pre-feature login_required behavior byte-for-byte.
    async def _no_subject(request):
        return None
    monkeypatch.setattr(as_router, "resolve_buyer_subject", _no_subject)
    monkeypatch.delenv("MCP_OAUTH_AS_GUEST_SUBJECTS", raising=False)
    reg = client.post("/oauth/register", json={"redirect_uris": [REDIRECT]})
    client_id = reg.json()["client_id"]
    _, challenge = pkce_pair()
    auth = client.get("/oauth/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
        "code_challenge": challenge, "code_challenge_method": "S256", "resource": RESOURCE})
    assert auth.status_code == 401
    assert auth.json()["error"] == "login_required"


def test_guest_full_flow_mints_namespaced_subject(guest_client):
    reg = guest_client.post("/oauth/register", json={"redirect_uris": [REDIRECT]})
    client_id = reg.json()["client_id"]
    verifier, challenge = pkce_pair()
    signed = _authorize_and_get_signed(guest_client, client_id, challenge)
    dec = guest_client.post("/oauth/authorize/decision",
                            data={"signed_request": signed, "decision": "approve", "state": "g1"},
                            follow_redirects=False)
    assert dec.status_code == 302, dec.text
    # a guest cookie is set on approval
    assert as_router.GUEST_COOKIE_NAME in dec.headers.get("set-cookie", "")
    code = re.search(r"[?&]code=([^&]+)", dec.headers["location"]).group(1)
    tok = guest_client.post("/oauth/token", data={
        "grant_type": "authorization_code", "client_id": client_id, "code": code,
        "redirect_uri": REDIRECT, "code_verifier": verifier})
    assert tok.status_code == 200, tok.text
    claims = _decode(guest_client, tok.json()["access_token"])
    assert claims["sub"].startswith("mcpguest_")
    assert claims["scope"] == "pivota.checkout"


def test_guest_cannot_obtain_account_scope(guest_client):
    reg = guest_client.post("/oauth/register", json={"redirect_uris": [REDIRECT]})
    client_id = reg.json()["client_id"]
    verifier, challenge = pkce_pair()
    # request BOTH scopes; the account scope must be stripped for a guest
    signed = _authorize_and_get_signed(guest_client, client_id, challenge,
                                       scope="pivota.checkout pivota.account")
    dec = guest_client.post("/oauth/authorize/decision",
                            data={"signed_request": signed, "decision": "approve", "state": "g1"},
                            follow_redirects=False)
    code = re.search(r"[?&]code=([^&]+)", dec.headers["location"]).group(1)
    tok = guest_client.post("/oauth/token", data={
        "grant_type": "authorization_code", "client_id": client_id, "code": code,
        "redirect_uri": REDIRECT, "code_verifier": verifier})
    claims = _decode(guest_client, tok.json()["access_token"])
    assert "pivota.account" not in claims["scope"].split()
    assert claims["scope"] == "pivota.checkout"


def test_guest_refresh_cannot_widen_scope(guest_client):
    # A guest's refresh must re-mint from the STORED (clamped) scope, never from a scope the
    # client re-supplies at /token — otherwise a guest could refresh its way into pivota.account.
    reg = guest_client.post("/oauth/register", json={"redirect_uris": [REDIRECT]})
    client_id = reg.json()["client_id"]
    verifier, challenge = pkce_pair()
    signed = _authorize_and_get_signed(guest_client, client_id, challenge)
    dec = guest_client.post("/oauth/authorize/decision",
                            data={"signed_request": signed, "decision": "approve", "state": "g1"},
                            follow_redirects=False)
    code = re.search(r"[?&]code=([^&]+)", dec.headers["location"]).group(1)
    tok = guest_client.post("/oauth/token", data={
        "grant_type": "authorization_code", "client_id": client_id, "code": code,
        "redirect_uri": REDIRECT, "code_verifier": verifier})
    refresh_token = tok.json()["refresh_token"]

    # attempt to widen on refresh
    tok2 = guest_client.post("/oauth/token", data={
        "grant_type": "refresh_token", "client_id": client_id,
        "refresh_token": refresh_token, "scope": "pivota.checkout pivota.account"})
    assert tok2.status_code == 200, tok2.text
    claims = _decode(guest_client, tok2.json()["access_token"])
    assert "pivota.account" not in claims["scope"].split()
    assert claims["scope"] == "pivota.checkout"
    assert claims["sub"].startswith("mcpguest_")


def test_authorize_rejects_unsupported_scope(guest_client):
    reg = guest_client.post("/oauth/register", json={"redirect_uris": [REDIRECT]})
    client_id = reg.json()["client_id"]
    _, challenge = pkce_pair()
    auth = guest_client.get("/oauth/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
        "scope": "pivota.checkout pivota.admin",
        "code_challenge": challenge, "code_challenge_method": "S256", "resource": RESOURCE})
    assert auth.status_code == 400
    assert auth.json()["error"] == "invalid_scope"


def test_guest_cookie_reused_gives_stable_subject(guest_client):
    reg = guest_client.post("/oauth/register", json={"redirect_uris": [REDIRECT]})
    client_id = reg.json()["client_id"]

    def one_round():
        verifier, challenge = pkce_pair()
        signed = _authorize_and_get_signed(guest_client, client_id, challenge)
        dec = guest_client.post("/oauth/authorize/decision",
                                data={"signed_request": signed, "decision": "approve", "state": "g1"},
                                follow_redirects=False)
        code = re.search(r"[?&]code=([^&]+)", dec.headers["location"]).group(1)
        tok = guest_client.post("/oauth/token", data={
            "grant_type": "authorization_code", "client_id": client_id, "code": code,
            "redirect_uri": REDIRECT, "code_verifier": verifier})
        return _decode(guest_client, tok.json()["access_token"])["sub"]

    # TestClient persists cookies across requests, so the 2nd authorize carries the 1st cookie
    sub1 = one_round()
    sub2 = one_round()
    assert sub1 == sub2


def test_guest_cookie_tamper_is_ignored(guest_client):
    reg = guest_client.post("/oauth/register", json={"redirect_uris": [REDIRECT]})
    client_id = reg.json()["client_id"]
    # a forged cookie value (attacker-chosen subject, bad/missing MAC) must not be honored:
    # the flow ignores it and mints a fresh subject instead of adopting the injected one.
    guest_client.cookies.set(as_router.GUEST_COOKIE_NAME, "mcpguest_ATTACKERCHOSEN.deadbeef")
    verifier, challenge = pkce_pair()
    signed = _authorize_and_get_signed(guest_client, client_id, challenge)
    dec = guest_client.post("/oauth/authorize/decision",
                            data={"signed_request": signed, "decision": "approve", "state": "g1"},
                            follow_redirects=False)
    code = re.search(r"[?&]code=([^&]+)", dec.headers["location"]).group(1)
    tok = guest_client.post("/oauth/token", data={
        "grant_type": "authorization_code", "client_id": client_id, "code": code,
        "redirect_uri": REDIRECT, "code_verifier": verifier})
    claims = _decode(guest_client, tok.json()["access_token"])
    assert claims["sub"] != "mcpguest_ATTACKERCHOSEN"
    assert claims["sub"].startswith("mcpguest_")


def test_consent_request_expires(guest_client, monkeypatch):
    reg = guest_client.post("/oauth/register", json={"redirect_uris": [REDIRECT]})
    client_id = reg.json()["client_id"]
    _, challenge = pkce_pair()
    signed = _authorize_and_get_signed(guest_client, client_id, challenge)
    # jump past the consent TTL: a captured blob must not stay replayable forever
    real_time = as_router.time.time
    monkeypatch.setattr(as_router.time, "time",
                        lambda: real_time() + as_router.CONSENT_REQUEST_TTL_SECONDS + 5)
    dec = guest_client.post("/oauth/authorize/decision",
                            data={"signed_request": signed, "decision": "approve", "state": "g1"},
                            follow_redirects=False)
    assert dec.status_code == 400
    assert dec.json()["error"] == "invalid_request"


def test_guest_deny_mints_no_subject(guest_client, monkeypatch):
    monkeypatch.setattr(core, "new_guest_subject", lambda: pytest.fail("a preview or denial minted a guest subject"))
    reg = guest_client.post("/oauth/register", json={"redirect_uris": [REDIRECT]})
    client_id = reg.json()["client_id"]
    _, challenge = pkce_pair()
    signed = _authorize_and_get_signed(guest_client, client_id, challenge)
    dec = guest_client.post("/oauth/authorize/decision",
                            data={"signed_request": signed, "decision": "deny", "state": "g1"},
                            follow_redirects=False)
    assert dec.status_code == 302
    assert "error=access_denied" in dec.headers["location"]
    # a deny must not set a guest cookie
    assert as_router.GUEST_COOKIE_NAME not in dec.headers.get("set-cookie", "")


def test_purchase_client_requires_account_even_when_guests_enabled(guest_client, monkeypatch):
    reg = guest_client.post("/oauth/register", json={"redirect_uris": [REDIRECT]})
    client_id = reg.json()["client_id"]
    _, challenge = pkce_pair()
    signed = _authorize_and_get_signed(guest_client, client_id, challenge)
    monkeypatch.setenv("MCP_PURCHASE_OAUTH_ENABLED", "1")
    monkeypatch.setenv("MCP_PURCHASE_CLIENT_ID", client_id)
    monkeypatch.delenv("MCP_OAUTH_AS_LOGIN_URL", raising=False)
    auth = guest_client.get("/oauth/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
        "scope": "pivota.checkout", "state": "g1", "code_challenge": challenge,
        "code_challenge_method": "S256", "resource": RESOURCE})
    assert auth.status_code == 401 and auth.json()["error"] == "login_required"
    decision = guest_client.post("/oauth/authorize/decision",
                                 data={"signed_request": signed, "decision": "approve", "state": "g1"})
    assert decision.status_code == 401 and decision.json()["error"] == "login_required"


def test_login_page_follows_only_this_as_authorize_url(client, monkeypatch):
    monkeypatch.setenv("PUBLIC_API_BASE_URL", "https://api.pivota.cc")
    good = "https://api.pivota.cc/oauth/authorize?response_type=code&client_id=c1&state=s"
    page = client.get("/oauth/login", params={"next": good})
    assert page.status_code == 200
    csp = page.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "connect-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert "'unsafe-inline'" not in csp and page.headers["cache-control"] == "no-store"
    nonce = csp.split("'nonce-")[1].split("'")[0]
    assert page.text.count(f'nonce="{nonce}"') == 3
    assert json.dumps(good).replace("&", "\\u0026") in page.text
    assert "/accounts/auth/login" in page.text and "/accounts/auth/verify" in page.text
    for bad in ("", "https://evil.example/oauth/authorize?x=1", "https://api.pivota.cc.evil.example/oauth/authorize?x=1",
                "http://api.pivota.cc/oauth/authorize?x=1", "https://api.pivota.cc/oauth/token?x=1",
                "https://api.pivota.cc/oauth/authorize", "https://api.pivota.cc/oauth/authorize?x=1#f",
                "//evil.example/oauth/authorize?x=1", "javascript:alert(1)",
                "https://user@api.pivota.cc/oauth/authorize?x=1", "https://api.pivota.cc/oauth/authorize?x=</script>",
                "https://api.pivota.cc/oauth/authorize?x=\"", "https://api.pivota.cc:8443/oauth/authorize?x=1"):
        refused = client.get("/oauth/login", params={"next": bad})
        assert refused.status_code == 400, bad
        assert "<script" not in refused.text


def test_login_page_is_dark_with_the_as(client, monkeypatch):
    monkeypatch.setenv("MCP_OAUTH_AS_ENABLED", "0")
    assert client.get("/oauth/login", params={
        "next": "https://api.pivota.cc/oauth/authorize?x=1"}).status_code == 404


@pytest.mark.parametrize("slot", ["GROK", "GEMINI", "MUSE", "FUTURE_1"])
def test_additional_purchase_clients_require_the_same_account_on_get_and_post(guest_client, monkeypatch, slot):
    reg = guest_client.post("/oauth/register", json={"redirect_uris": [REDIRECT],
                                                      "token_endpoint_auth_method": "client_secret_basic"}).json()
    client_id = reg["client_id"]
    _, challenge = pkce_pair()
    parameters = {"response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
                  "scope": "pivota.checkout", "state": "g1", "code_challenge": challenge,
                  "code_challenge_method": "S256", "resource": RESOURCE}
    # A form served before this client was enabled has no verified account binding.
    guest_form = _authorize_and_get_signed(guest_client, client_id, challenge)
    monkeypatch.setenv("MCP_PURCHASE_OAUTH_ENABLED", "1")
    monkeypatch.setenv("MCP_PURCHASE_CLIENTS_JSON", json.dumps([[client_id, "agent_extra", slot]]))
    monkeypatch.delenv("MCP_OAUTH_AS_LOGIN_URL", raising=False)
    login = guest_client.get("/oauth/authorize", params=parameters)
    assert login.status_code == 401 and login.json()["error"] == "login_required"

    account = "signed-in-buyer"

    async def resolve(request):
        return account

    monkeypatch.setattr(as_router, "resolve_buyer_subject", resolve)

    def approve(form):
        return guest_client.post("/oauth/authorize/decision", data={
            "signed_request": form, "decision": "approve", "state": "g1"}, follow_redirects=False)

    assert approve(guest_form).status_code == 400
    signed = _authorize_and_get_signed(guest_client, client_id, challenge)
    assert account not in json.dumps(as_router._verify_request(signed))
    account = None
    assert approve(signed).status_code == 401
    account = "different-buyer"
    assert approve(signed).status_code == 400
    account = "signed-in-buyer"
    monkeypatch.delenv("MCP_PURCHASE_CLIENTS_JSON")
    assert approve(signed).status_code == 400
    assert not as_router._MEMORY_STORE.codes


def test_confidential_grants_stay_bound_to_the_correct_client_and_callback(client, monkeypatch):
    callback = "https://connector.example/callback?tenant=alpha%2Bbeta"

    def register():
        return client.post("/oauth/register", json={
            "redirect_uris": [callback], "token_endpoint_auth_method": "client_secret_basic"}).json()

    first, second = register(), register()
    a, b = first["client_id"], second["client_id"]
    auth_a, auth_b = (a, first["client_secret"]), (b, second["client_secret"])
    monkeypatch.setenv("MCP_PURCHASE_OAUTH_ENABLED", "1")
    monkeypatch.setenv("MCP_PURCHASE_CLIENT_ID", a)
    monkeypatch.setenv("MCP_PURCHASE_AGENT_ID", "agent_chatgpt")
    monkeypatch.setenv("MCP_PURCHASE_CLIENTS_JSON", json.dumps([[b, "agent_extra", "GROK"]]))
    verifier, challenge = pkce_pair()
    params = {"response_type": "code", "client_id": b, "redirect_uri": callback,
              "scope": "pivota.checkout", "state": "test", "code_challenge": challenge,
              "code_challenge_method": "S256", "resource": RESOURCE}
    for changed in ({"client_id": " " + b}, {"client_id": [a, b]}, {"redirect_uri": callback + " "}):
        assert client.get("/oauth/authorize", params={**params, **changed}).status_code in (400, 401)

    def decide(decision):
        page = client.get("/oauth/authorize", params=params)
        assert page.status_code == 200
        signed = re.search(r'name="signed_request" value="([^"]+)"', page.text).group(1)
        response = client.post("/oauth/authorize/decision", data={
            "signed_request": signed, "decision": decision, "state": "test"}, follow_redirects=False)
        assert response.status_code == 302
        assert response.headers["location"].startswith(callback + "&")
        return response.headers["location"]

    assert "error=access_denied" in decide("deny")
    approved = decide("approve")
    code = re.search(r"&code=([^&]+)", approved).group(1)
    data = {"grant_type": "authorization_code", "code": code, "redirect_uri": callback, "code_verifier": verifier}
    # Conflicting client identifiers or credential sources must never be accepted.
    assert client.post("/oauth/token", auth=(a, auth_b[1]), data={**data, "client_id": b}).status_code == 401
    assert client.post("/oauth/token", auth=auth_b, data={**data, "client_secret": auth_b[1]}).status_code == 401
    assert client.post("/oauth/token", headers={"Authorization": "Basic ???"}, data={
        **data, "client_id": b, "client_secret": auth_b[1]}).status_code == 401
    assert client.post("/oauth/token", auth=auth_b, data={**data, "client_id": [a, b]}).status_code == 400
    assert client.post("/oauth/token", auth=auth_a, data=data).json()["error"] == "invalid_grant"
    assert client.post("/oauth/token", auth=auth_b, data={**data, "redirect_uri": callback + " "}).status_code == 400
    token = client.post("/oauth/token", auth=auth_b, data={**data, "client_id": b})
    assert token.status_code == 200 and _decode(client, token.json()["access_token"])["client_id"] == b
    refresh = {"grant_type": "refresh_token", "refresh_token": token.json()["refresh_token"]}
    assert client.post("/oauth/token", auth=auth_a, data=refresh).json()["error"] == "invalid_grant"
    renewed = client.post("/oauth/token", data={**refresh, "client_id": b, "client_secret": auth_b[1]})
    assert renewed.status_code == 200
    assert _decode(client, renewed.json()["access_token"])["client_id"] == b
    assert client.post("/oauth/token", auth=auth_b, data=refresh).json()["error"] == "invalid_grant"


def test_purchase_callback_policy_is_stricter_than_native_registration(client, monkeypatch):
    uris = [
        "http://localhost:2222/callback", "native-app:/callback", "https:///callback",
        "https://user:pass@example.com/callback", "https://example.com:99999/callback",
        "https://example.com/callback#fragment", "https://example.com/%0acallback",
        "https://example.com/call\\back", "https://example.com/?code=old",
        "https://example.com/?s%74ate", "https://example.com/?tenant=42&error=override",
    ]
    registration = client.post("/oauth/register", json={"redirect_uris": uris})
    assert registration.status_code == 201
    client_id = registration.json()["client_id"]
    _, challenge = pkce_pair()
    params = {"response_type": "code", "client_id": client_id, "code_challenge": challenge,
              "code_challenge_method": "S256", "resource": RESOURCE}
    # Native, nonpurchase applications retain the existing loopback / custom scheme flow.
    for uri in uris[:2]:
        assert client.get("/oauth/authorize", params={**params, "redirect_uri": uri}).status_code == 200
    monkeypatch.setenv("MCP_PURCHASE_OAUTH_ENABLED", "1")
    monkeypatch.setenv("MCP_PURCHASE_CLIENTS_JSON", json.dumps([[client_id, "agent_extra", "GEMINI"]]))
    for uri in uris:
        refused = client.get("/oauth/authorize", params={**params, "redirect_uri": uri}, follow_redirects=False)
        assert refused.status_code == 400 and refused.json()["error"] == "invalid_request", uri
        assert "location" not in refused.headers


def test_discovery_scope_is_exclusive_and_registered(client, monkeypatch):
    reg = client.post("/oauth/register", json={"redirect_uris": [REDIRECT],
                                              "token_endpoint_auth_method": "client_secret_basic"}).json()
    cid = reg["client_id"]
    _, challenge = pkce_pair()
    params = {"response_type": "code", "client_id": cid, "redirect_uri": REDIRECT, "resource": RESOURCE,
              "scope": "pivota.discovery", "code_challenge": challenge, "code_challenge_method": "S256"}
    assert client.get("/oauth/authorize", params=params).status_code == 400
    monkeypatch.setenv("MCP_PURCHASE_OAUTH_ENABLED", "1")
    monkeypatch.setenv("MCP_PURCHASE_CLIENTS_JSON", json.dumps([[cid, "agent_claude", "CLAUDE"]]))
    page = client.get("/oauth/authorize", params=params)
    assert page.status_code == 200 and "pivota.discovery" in page.text
    params["scope"] += " pivota.checkout"
    assert client.get("/oauth/authorize", params=params).json()["error"] == "invalid_scope"
    monkeypatch.setenv("MCP_PURCHASE_RESOURCE", "https://different.example/mcp")
    params["scope"] = "pivota.checkout"
    assert client.get("/oauth/authorize", params=params).status_code == 200
    params["scope"] = "pivota.discovery"
    assert client.get("/oauth/authorize", params=params).status_code == 400


@pytest.mark.parametrize("reserved", [True, False])
def test_url_client_grant_rechecks_at_each_transition(client, monkeypatch, reserved):
    from unittest.mock import AsyncMock
    from services import issuing_agent_assertion

    # Seed our in-memory confidential store. Public DCR cannot reserve an ID.
    registration = client.post("/oauth/register", json={
        "redirect_uris": [REDIRECT], "token_endpoint_auth_method": "client_secret_basic",
        "client_id": "mcpc_url_" + "a" * 32, "url_pilot": True}).json()
    old = registration["client_id"]
    assert re.fullmatch(r"mcpc_[a-f0-9]{32}", old)
    cid = "mcpc_url_" + "a" * 32 if reserved else old
    store = as_router._MEMORY_STORE
    stored = store.clients.pop(old)
    stored["client_id"] = cid
    store.clients[cid] = stored
    auth = cid, registration["client_secret"]
    binding = AsyncMock(return_value="agent_test")
    monkeypatch.setattr(issuing_agent_assertion, "agent_for_oauth_client", binding)
    settings = {
        "MCP_PURCHASE_OAUTH_ENABLED": "1",
        "MCP_PURCHASE_RESOURCE": RESOURCE,
        "MCP_OAUTH_AS_ALLOWED_RESOURCES": RESOURCE + "," + RESOURCE + "/other",
        "MCP_PURCHASE_CLIENTS_JSON": json.dumps([[cid, "agent_test", "HOST"]]),
        "MCP_AGENT_ROLLOUT_JSON": '[["agent_test","copilot","url_pilot",35]]',
    }
    for key, value in settings.items():
        monkeypatch.setenv(key, value)

    verifier, challenge = pkce_pair()
    params = {"response_type": "code", "client_id": cid, "redirect_uri": REDIRECT, "resource": RESOURCE,
              "code_challenge": challenge, "code_challenge_method": "S256"}
    scope = "pivota.checkout"
    assert client.get("/oauth/authorize", params=params).json()["error"] == "invalid_scope"
    params["scope"] = scope
    assert client.get("/oauth/authorize", params={**params, "client_id": [cid, cid]}).status_code == 400
    for bad in ("http://host.example/mcp", "https://host.example/commerce/mcp", RESOURCE + "#/mcp",
                RESOURCE + "?path=/mcp", "https://host.example/ucp/mcp", "https://buyer@host.example/mcp"):
        with monkeypatch.context() as local:
            local.setenv("MCP_PURCHASE_RESOURCE", bad)
            local.setenv("MCP_OAUTH_AS_ALLOWED_RESOURCES", bad)
            assert client.get("/oauth/authorize", params={**params, "resource": bad}).status_code == 400
    rejects = [{"resource": RESOURCE + "/other"}, {"resource": RESOURCE + " "},
               {"scope": "pivota.account"}, {"scope": "pivota.discovery"}, {"scope": ""},
               {"scope": scope + " "}, {"scope": scope + " " + scope}, {"scope": [scope, scope]},
               {"resource": [RESOURCE, RESOURCE]}, {"scope": scope + " pivota.account"}]
    for change in rejects + [{"code_challenge": "short"}, {"code_challenge_method": "s256"}]:
        assert client.get("/oauth/authorize", params={**params, **change}).status_code == 400
    if reserved:
        for key in ("MCP_PURCHASE_CLIENTS_JSON", "MCP_AGENT_ROLLOUT_JSON", "MCP_PURCHASE_OAUTH_ENABLED"):
            with monkeypatch.context() as local:
                local.delenv(key)
                assert client.get("/oauth/authorize", params=params).status_code == 401
        for mode in ("off", "discovery", "pilot_open", "url_partner"):
            with monkeypatch.context() as local:
                local.setenv("MCP_AGENT_ROLLOUT_JSON", json.dumps([["agent_test", "perplexity", mode, 20]]))
                assert client.get("/oauth/authorize", params=params).status_code == 401

    # Buyer approval is bound to the current registration.
    page = client.get("/oauth/authorize", params=params)
    assert page.status_code == 200 and "no-store" in page.headers["cache-control"]
    signed = re.search(r'name="signed_request" value="([^"]+)"', page.text).group(1)
    def decide(**changes):
        return client.post("/oauth/authorize/decision", follow_redirects=False,
                           data={"signed_request": signed, "decision": "approve", **changes})

    assert decide(scope="pivota.account").status_code == 400
    assert decide(decision=["approve", "deny"]).status_code == 400
    stored["redirect_uris"] = [REDIRECT + "/changed"]
    for decision in ("approve", "deny"):
        refused = decide(decision=decision)
        assert refused.status_code == 400 and "location" not in refused.headers
    stored["redirect_uris"] = [REDIRECT]
    binding.return_value = "another_agent"
    assert decide().status_code == 401
    assert not store.codes
    binding.return_value = "agent_test"
    code = re.search(r"[?&]code=([^&]+)", decide().headers["location"]).group(1)
    data = {"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
            "code_verifier": verifier}

    for grant_type in ("authorization_code", "refresh_token"):
        for change in rejects + [{"redirect_uri": REDIRECT + "/other"}, {"client_id": cid},
                                 {"client_id": [cid, cid]}]:
            assert client.post("/oauth/token", auth=auth, data={**data, **change}).status_code == 400
        records = store.codes if grant_type == "authorization_code" else store.refresh
        record = next(iter(records.values()))
        for field, bad in (("subject", "mcpguest_test"), ("scope", "pivota.account"),
                           ("resource", RESOURCE + "/other"), ("subject", " buyer-test")):
            with monkeypatch.context() as local:
                local.setitem(record, field, bad)
                assert client.post("/oauth/token", auth=auth, data=data).status_code == 400
        binding.return_value = None
        assert client.post("/oauth/token", auth=auth, data=data).status_code == 401
        binding.return_value = "agent_test"
        if reserved:
            with monkeypatch.context() as local:
                local.delenv("MCP_AGENT_ROLLOUT_JSON")
                assert client.post("/oauth/token", auth=auth, data=data).status_code == 401
        # Reject all stale inputs before any destructive single-use operation.
        token = client.post("/oauth/token", auth=auth, data=data)
        assert token.status_code == 200 and token.json()["scope"] == scope
        assert client.post("/oauth/token", auth=auth, data=data).status_code == 400
        data = {"grant_type": "refresh_token", "refresh_token": token.json()["refresh_token"],
                "scope": scope, "resource": RESOURCE}


@pytest.fixture
async def hosted_registration(tmp_path, monkeypatch, client):
    """Use one disposable database for provisioning, the authorization server and registration checks."""
    from unittest.mock import AsyncMock

    from databases import Database
    from sqlalchemy import create_engine

    from db import agents, database
    from db.agent_oauth_clients import agent_oauth_clients
    from services import agent_oauth_clients as operator, issuing_agent_assertion

    path = tmp_path / "hosted.sqlite"
    engine = create_engine(f"sqlite:///{path}")
    agent_oauth_clients.create(engine)
    engine.dispose()
    monkeypatch.setattr(as_router.PostgresStore, "_ensured", False)
    monkeypatch.delenv("MCP_OAUTH_AS_STORE")
    # SQLite spells PostgreSQL's NOW() as CURRENT_TIMESTAMP.
    disable_sql = operator._DISABLE_ACTIVE_SQL.replace("NOW()", "CURRENT_TIMESTAMP")
    monkeypatch.setattr(operator, "_DISABLE_ACTIVE_SQL", disable_sql)
    agent = "agent_url_o_" + "a" * 16
    secret = "fixture_" * 8
    monkeypatch.setattr(agents, "get_agent", AsyncMock(return_value={"agent_id": agent, "is_active": True}))
    async with Database(f"sqlite+aiosqlite:///{path}") as db:
        for module in (database, operator, issuing_agent_assertion):
            monkeypatch.setattr(module, "database", db)
        registration = await operator.provision_oauth_client(
            agent_id=agent, redirect_uris=[REDIRECT], client_name="Hosted fixture",
            registered_by="fixture", client_secret=secret, url_pilot=True)
        assert registration["token_endpoint_auth_method"] == "client_secret_basic"
        yield agent, registration["client_id"], secret


@pytest.mark.asyncio
async def test_hosted_grant_requires_both_isolated_registry_and_operator_registration(
        client, hosted_registration, monkeypatch):
    from urllib.parse import parse_qs

    from services import agent_oauth_clients as operator, url_pilot_registry as isolated

    agent, cid, secret = hosted_registration
    resource = "https://commerce.mcp.pivota.cc/mcp"
    scope = "pivota.checkout"
    monkeypatch.delenv("MCP_OAUTH_AS_PRIVATE_KEY_PEM", raising=False)
    monkeypatch.setenv("MCP_PURCHASE_OAUTH_ENABLED", "1")
    monkeypatch.setenv("MCP_PURCHASE_RESOURCE", resource)
    monkeypatch.setenv("MCP_OAUTH_AS_ALLOWED_RESOURCES", f"{resource},{RESOURCE}")
    monkeypatch.setenv(isolated.REGISTRY, json.dumps([[agent, "custom", "url_pilot", 20, cid, "HOST"]]))
    verifier, challenge = pkce_pair()
    params = {"response_type": "code", "client_id": cid, "redirect_uri": REDIRECT, "resource": resource,
              "scope": scope, "state": "opaque+state", "code_challenge": challenge, "code_challenge_method": "S256"}
    for change, error in (({"redirect_uri": REDIRECT + "/"}, "invalid_request"),
                          ({"resource": RESOURCE}, "invalid_target"), ({"scope": "pivota.account"}, "invalid_scope")):
        refused = client.get("/oauth/authorize", params={**params, **change}, follow_redirects=False)
        assert refused.status_code == 400 and refused.json()["error"] == error
        assert "location" not in refused.headers

    page = client.get("/oauth/authorize", params=params, follow_redirects=False)
    assert page.status_code == 200
    signed = re.search(r'name="signed_request" value="([^"]+)"', page.text).group(1)
    decision = client.post("/oauth/authorize/decision", follow_redirects=False,
                           data={"signed_request": signed, "decision": "approve", "state": params["state"]})
    assert decision.status_code == 302
    callback, query = decision.headers["location"].split("?", 1)
    assert callback == REDIRECT
    fields = parse_qs(query)
    assert fields["state"] == [params["state"]]
    code = {"grant_type": "authorization_code", "code": fields["code"][0], "redirect_uri": REDIRECT,
            "code_verifier": verifier, "resource": resource}
    auth = cid, secret
    assert client.post("/oauth/token", auth=(cid, "wrong"), data=code).status_code == 401
    assert client.post("/oauth/token", auth=auth, data={**code, "client_secret": secret}).status_code == 401
    assert client.post("/oauth/token", auth=auth, data={**code, "client_id": cid}).status_code == 400
    assert client.post("/oauth/token", auth=auth, data={**code, "redirect_uri": REDIRECT + "/"}).status_code == 400

    jwk = client.get("/.well-known/jwks.json").json()["keys"][0]
    key = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(jwk))

    def exchange(grant):
        with monkeypatch.context() as withdrawn:
            withdrawn.delenv(isolated.REGISTRY)
            assert client.post("/oauth/token", auth=auth, data=grant).status_code == 401
        response = client.post("/oauth/token", auth=auth, data=grant)
        assert response.status_code == 200
        body = response.json()
        claims = jwt.decode(body["access_token"], key=key, algorithms=["RS256"], audience=resource, issuer=ISSUER)
        assert claims["scope"] == body["scope"] == scope and claims["aud"] == resource
        assert claims["sub"] == "buyer-test" and claims["client_id"] == cid
        return {"grant_type": "refresh_token", "refresh_token": body["refresh_token"], "resource": resource}

    refresh = exchange(code)
    rotated = exchange(refresh)
    assert rotated["refresh_token"] != refresh["refresh_token"]
    assert client.post("/oauth/token", auth=auth, data=refresh).json()["error"] == "invalid_grant"
    assert await operator.disable_oauth_client(client_id=cid)
    assert client.post("/oauth/token", auth=auth, data=rotated).status_code == 401
    assert client.get("/oauth/authorize", params=params, follow_redirects=False).status_code == 401


def test_token_refresh_refuses_deallowlisted_audience(client, monkeypatch):
    reg = client.post("/oauth/register", json={"redirect_uris": [REDIRECT]}).json()
    cid = reg["client_id"]
    verifier, challenge = pkce_pair()
    authz = client.get("/oauth/authorize", params={
        "response_type": "code", "client_id": cid, "redirect_uri": REDIRECT,
        "code_challenge": challenge, "code_challenge_method": "S256",
        "resource": RESOURCE, "scope": "pivota.checkout",
    })
    signed = re.search(r'name="signed_request" value="([^"]+)"', authz.text).group(1)
    decided = client.post(
        "/oauth/authorize/decision",
        data={"signed_request": signed, "decision": "approve", "state": ""},
        follow_redirects=False,
    )
    code = re.search(r"[?&]code=([^&]+)", decided.headers["location"]).group(1)
    tok = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "client_id": cid,
        "code": code, "redirect_uri": REDIRECT, "code_verifier": verifier,
    })
    assert tok.status_code == 200
    rt = tok.json()["refresh_token"]

    monkeypatch.setenv("MCP_OAUTH_AS_ALLOWED_RESOURCES", "https://other.example/mcp")
    refused = client.post("/oauth/token", data={
        "grant_type": "refresh_token", "client_id": cid, "refresh_token": rt,
    })
    assert refused.status_code == 400
    assert refused.json()["error"] == "invalid_target"

    monkeypatch.setenv("MCP_OAUTH_AS_ALLOWED_RESOURCES", f"https://other.example/mcp,{RESOURCE}")
    ok = client.post("/oauth/token", data={
        "grant_type": "refresh_token", "client_id": cid, "refresh_token": rt,
    })
    assert ok.status_code == 200
    assert ok.json()["refresh_token"] != rt

"""Disposable SQLite, synthetic keys and a stub storefront. No external services."""
import base64
from collections import OrderedDict
import hashlib
import json
import re
import time
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from databases import Database
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from db import agents, database
from db.agent_oauth_clients import agent_oauth_clients
from routes import agent_auth, agent_commerce_purchases as purchases, mcp_oauth_as as oauth
from services import agent_oauth_clients as operator, agent_rollout as policy, issuing_agent_assertion
from services import buyer_access_token as tokens, mcp_oauth_as as core, mcp_oauth_flow as flow
from services import url_pilot_registry as registry
from services.mcp_purchase_clients import purchase_agent_id
from services.payment_orchestration import product_read

AGENT = "agent_url_g_" + "a" * 16
CLIENT = "mcpc_url_g_" + "b" * 32
ROW = [AGENT, "gemini", "gemini_review", 15, CLIENT, "GEMINI_FIXTURE"]
CALLBACK = "https://oauth-redirect.googleusercontent.com/r/fixture-id"
ISSUER = "https://issuer.example"
NATIVE = "https://commerce.mcp.pivota.cc/mcp"
RESOURCE = "https://commerce.mcp.pivota.cc/gemini/mcp"
SCOPE = "pivota.discovery"
SUB = "reviewer"
KEY = "ak_live_" + "c" * 64
SECRET = "synthetic_" * 5
VERIFIER = "x" * 64
BASE = "/agent/v2/commerce/purchases"
PATH = BASE + "/prepare"
BODY = {"item_source": "gemini_review", "purpose": "product_read", "market_country": "US", "quantity": 1,
        "merchant_domain": "store.example", "product_url": "https://store.example/products/sample"}


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for var in (registry.REGISTRY, registry.GEMINI_REGISTRY, policy.ROLLOUT, policy.URL_BUYERS,
                policy.PILOTS, policy.REVIEWERS, "MCP_PURCHASE_CLIENT_ID", "MCP_PURCHASE_AGENT_ID",
                "MCP_PURCHASE_CLIENTS_JSON", "MCP_OPEN_DISCOVERY_RESOURCE", "MCP_OAUTH_AS_STORE",
                "AGENT_PURCHASE_GATEWAY_ONLY", "AGENT_PURCHASE_ACCESS_READ_ENABLED"):
        monkeypatch.delenv(var, raising=False)


def test_separate_registry_and_no_purchase_fallback(monkeypatch):
    pilot = ["agent_url_o_" + "a" * 16, "custom", "url_pilot", 20, "mcpc_url_" + "d" * 32, "HOST"]
    monkeypatch.setenv(registry.REGISTRY, json.dumps([pilot]))
    monkeypatch.setenv("MCP_PURCHASE_AGENT_ID", "ordinary")
    monkeypatch.setenv("MCP_PURCHASE_CLIENT_ID", "primary")
    for val in ("", "[]", "{}", "bad", json.dumps([ROW]), json.dumps(ROW * 2), json.dumps(ROW).ljust(32769)):
        monkeypatch.setenv(registry.GEMINI_REGISTRY, val)
        assert not registry.binding(AGENT)
        assert purchase_agent_id(pilot[4]) == pilot[0] and purchase_agent_id("primary") == "ordinary"
    for idx, bad in ((0, AGENT[:-1]), (0, pilot[0]), (0, AGENT + " "), (1, "custom"), (2, "url_pilot"),
                     (3, True), (3, 0), (3, 61), (3, 3.5), (4, CLIENT[:-1]), (4, pilot[4]),
                     (5, "OTHER"), (5, "GEMINI_"), (5, "GEMINI_" + "A" * 26), (5, [])):
        row = list(ROW)
        row[idx] = bad
        monkeypatch.setenv(registry.GEMINI_REGISTRY, json.dumps(row))
        assert not registry.gemini_binding(row[4]) and not registry.binding(AGENT)
        assert purchase_agent_id(pilot[4]) == pilot[0]
    monkeypatch.setenv(registry.GEMINI_REGISTRY, json.dumps(ROW))
    assert registry.gemini_binding(CLIENT) == registry.binding(AGENT) == registry.Binding(*ROW)
    assert not registry.agent_for_client(CLIENT) and not purchase_agent_id(CLIENT)
    assert not policy.readable(AGENT, ISSUER, CLIENT, SUB) and not policy.pilot(AGENT, ISSUER, CLIENT, SUB)
    assert not policy.stored_owner(AGENT, "d" * 64) and not policy.url_pilot(AGENT)
    for var, value in (
        ("MCP_PURCHASE_CLIENT_ID", CLIENT), ("MCP_PURCHASE_AGENT_ID", AGENT),
        ("MCP_PURCHASE_CLIENTS_JSON", json.dumps([[CLIENT, "other", "OTHER"]])),
        ("MCP_PURCHASE_CLIENTS_JSON", json.dumps([["other", "other", ROW[5]]])),
        (policy.ROLLOUT, json.dumps([[AGENT, "gemini", "pilot_open", 20]])),
        (registry.REGISTRY, json.dumps([[*pilot[:-1], ROW[5]]])),
    ):
        with monkeypatch.context() as local:
            local.setenv(var, value)
            assert not registry.binding(AGENT) and not purchase_agent_id(CLIENT)


@pytest.mark.parametrize("environment", ["", "-sandbox", "-test"])
@pytest.mark.parametrize("path", ["a", "r"])
def test_exact_single_google_callback(environment, path):
    uri = f"https://oauth-redirect{environment}.googleusercontent.com/{path}/fixture-id"
    assert registry.gemini_provisionable(AGENT, [uri])
    for suffix in ("?code=x", "#part", "/next", "*", "%2F", " "):
        assert not registry.gemini_provisionable(AGENT, [uri + suffix])
    assert not registry.gemini_provisionable(AGENT, [uri, uri + "-2"])


def test_unapproved_google_callbacks():
    for wrong in (CALLBACK + "/", CALLBACK + "?a=b", CALLBACK + "#", CALLBACK + "%2f", CALLBACK + "*",
                  CALLBACK + "\n", CALLBACK.replace("https", "http"), CALLBACK.replace(".com", ".com.evil"),
                  CALLBACK.replace("redirect.", "redirect-dev."), CALLBACK.replace("/r/", "/A/"),
                  CALLBACK.replace("fixture-id", ""), CALLBACK.replace("fixture-id", "a" * 257),
                  CALLBACK.replace("fixture-id", ".."), CALLBACK.replace(".com", ".com:443"),
                  CALLBACK.replace("https://", "https://user@")):
        assert not registry.gemini_provisionable(AGENT, [wrong])
    assert not registry.gemini_provisionable(AGENT, [CALLBACK, CALLBACK])
    assert not registry.gemini_provisionable("ordinary", [CALLBACK])


def grant(client_id):
    now = int(time.time())
    return [policy.fingerprint("review-v1", AGENT, ISSUER, client_id, SUB), now - 1, now + 3600, True]


@pytest.fixture()
async def connector(monkeypatch, tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    for var, val in {
        "MCP_OAUTH_AS_ENABLED": "1", "MCP_OAUTH_AS_GUEST_SUBJECTS": "1", "MCP_OAUTH_AS_ISSUER": ISSUER,
        "MCP_OAUTH_AS_ALLOWED_RESOURCES": NATIVE + ",https://other.example/mcp",
        "MCP_PURCHASE_OAUTH_ENABLED": "1", "MCP_PURCHASE_RESOURCE": NATIVE,
        "MCP_OAUTH_AS_PRIVATE_KEY_PEM": pem, "MCP_OAUTH_AS_REQUEST_SECRET": "synthetic-test-secret",
    }.items():
        monkeypatch.setenv(var, val)
    monkeypatch.setattr(core, "_KEY_CACHE", {})
    path = tmp_path / "review.sqlite"
    engine = create_engine(f"sqlite:///{path}")
    agent_oauth_clients.create(engine)
    engine.dispose()
    monkeypatch.setattr(oauth.PostgresStore, "_ensured", False)
    monkeypatch.setattr(operator, "_DISABLE_ACTIVE_SQL", operator._DISABLE_ACTIVE_SQL.replace("NOW()", "CURRENT_TIMESTAMP"))
    monkeypatch.setattr(agents, "get_agent", AsyncMock(return_value={"agent_id": AGENT, "is_active": True}))
    monkeypatch.setattr(oauth, "resolve_buyer_subject", AsyncMock(return_value=SUB))
    async with Database(f"sqlite+aiosqlite:///{path}") as db:
        for module in (database, operator, issuing_agent_assertion):
            monkeypatch.setattr(module, "database", db)
        args = dict(agent_id=AGENT, redirect_uris=[CALLBACK], client_name="Synthetic review",
                    registered_by="fixture", client_secret=SECRET)
        for bad in ({}, {"url_pilot": True}, {"gemini_review": True, "url_pilot": True},
                    {"gemini_review": True, "agent_id": "ordinary"},
                    {"gemini_review": True, "redirect_uris": [CALLBACK + "/"]}):
            with pytest.raises(operator.OAuthClientRegistrationError):
                await operator.provision_oauth_client(**{**args, **bad})
        registered = await operator.provision_oauth_client(**args, gemini_review=True)
        cid = registered["client_id"]
        assert re.fullmatch("mcpc_url_g_[0-9a-f]{32}", cid)
        assert SECRET not in str(registered)
        with pytest.raises(operator.OAuthClientRegistrationError):
            await operator.register_oauth_client(client_id=cid, agent_id="ordinary", registered_by="fixture")
        monkeypatch.setenv(registry.GEMINI_REGISTRY, json.dumps([*ROW[:4], cid, ROW[5]]))
        monkeypatch.setenv(policy.REVIEWERS, json.dumps([grant(cid)]))
        app = FastAPI()
        app.include_router(oauth.router)
        app.include_router(purchases.router)
        client = TestClient(app)
        client.follow_redirects = False
        yield client, cid


def params(cid):
    challenge = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
    return {"response_type": "code", "client_id": cid, "redirect_uri": CALLBACK, "scope": SCOPE, "state": "opaque+value",
            "resource": RESOURCE, "code_challenge_method": "S256", "code_challenge": challenge}


def consent(client, cid):
    page = client.get("/oauth/authorize", params=params(cid))
    assert page.status_code == 200 and "no-store" in page.headers["cache-control"]
    assert "cannot read account" in page.text
    signed = re.search(r'name="signed_request" value="([^"]+)"', page.text).group(1)
    return {"signed_request": signed, "decision": "approve"}


def code_grant(client, form):
    decision = client.post("/oauth/authorize/decision", data=form)
    assert decision.status_code == 302
    location = decision.headers["location"]
    assert location.split("?")[0] == CALLBACK
    query = parse_qs(urlsplit(location).query)
    assert query["state"] == ["opaque+value"]
    return {"grant_type": "authorization_code", "code": query["code"][0], "code_verifier": VERIFIER,
            "resource": RESOURCE, "redirect_uri": CALLBACK}


@pytest.mark.asyncio
async def test_guarded_gemini_consent_rechecks_owner_and_grant_before_consuming_denial(connector, monkeypatch):
    client, cid = connector
    client.base_url = ISSUER
    monkeypatch.setenv("MCP_OAUTH_AS_ADMISSION_ENABLED", "1")
    await database.database.execute(
        "CREATE TABLE mcp_oauth_admission (entry_id INTEGER PRIMARY KEY, bucket TEXT UNIQUE NOT NULL, "
        "expires_at INTEGER NOT NULL, hits INTEGER NOT NULL CHECK (hits >= 0))"
    )
    form = consent(client, cid)
    assert oauth.CONSENT_COOKIE in client.cookies
    path = "/oauth/authorize/decision"
    for decision in ("approve", "deny"):
        data = {**form, "decision": decision}
        oauth.resolve_buyer_subject.return_value = "another"
        switched = client.post(path, data=data)
        assert switched.status_code == 400 and "location" not in switched.headers
        oauth.resolve_buyer_subject.return_value = SUB
        with monkeypatch.context() as local:
            local.delenv(policy.REVIEWERS)
            withdrawn = client.post(path, data=data)
            assert withdrawn.status_code == 403 and "location" not in withdrawn.headers
    denied = client.post(path, data={**form, "decision": "deny"})
    assert denied.status_code == 302 and denied.headers["location"].split("?")[0] == CALLBACK
    assert parse_qs(urlsplit(denied.headers["location"]).query) == {"error": ["access_denied"], "state": ["opaque+value"]}
    replay = client.post(path, data=form)
    assert replay.status_code == 400 and "location" not in replay.headers
    assert await database.database.fetch_val("SELECT COUNT(*) FROM mcp_oauth_codes") == 0
    assert code_grant(client, consent(client, cid))["code"]


@pytest.mark.asyncio
async def test_google_callback_is_exact_through_consent_and_exchange(connector):
    client, cid = connector
    for suffix in ("", "-sandbox", "-test"):
        for path in ("r", "a"):
            uri = f"https://oauth-redirect{suffix}.googleusercontent.com/{path}/fixture-id"
            await database.database.execute("UPDATE mcp_oauth_clients SET redirect_uris=:callbacks WHERE client_id=:cid",
                                            {"callbacks": json.dumps([uri]), "cid": cid})
            alternate = uri.replace(f"/{path}/", "/a/" if path == "r" else "/r/")
            request = {**params(cid), "redirect_uri": uri}
            rejected = client.get("/oauth/authorize", params={**request, "redirect_uri": alternate})
            assert rejected.status_code == 400 and "location" not in rejected.headers
            page = client.get("/oauth/authorize", params=request)
            assert page.status_code == 200
            signed = re.search(r'name="signed_request" value="([^"]+)"', page.text).group(1)
            decision = client.post("/oauth/authorize/decision", data={"signed_request": signed, "decision": "approve"})
            assert decision.status_code == 302 and decision.headers["location"].split("?")[0] == uri
            code = parse_qs(urlsplit(decision.headers["location"]).query)["code"][0]
            data = {"grant_type": "authorization_code", "code": code, "code_verifier": VERIFIER, "resource": RESOURCE}
            for redirect, status in ((alternate, 400), (uri, 200)):
                response = client.post("/oauth/token", data={**data, "redirect_uri": redirect}, auth=(cid, SECRET))
                assert response.status_code == status


@pytest.mark.asyncio
async def test_private_audience_never_enters_the_shared_issuer_allowlist(connector, monkeypatch):
    client, cid = connector
    monkeypatch.setenv("MCP_OAUTH_AS_ALLOWED_RESOURCES", f"{NATIVE}, {RESOURCE} ")
    assert core.allowed_resources() == [NATIVE]
    normal = client.post("/oauth/register", json={"redirect_uris": [CALLBACK]}).json()["client_id"]
    normal_request = {**params(normal), "scope": "pivota.checkout"}
    assert client.get("/oauth/authorize", params={**normal_request, "resource": NATIVE}).status_code == 200
    mixed = core.mint_access_token(subject=SUB, audience=NATIVE, scope=[SCOPE],
                                   extra_claims={"client_id": normal, "azp": cid})
    with pytest.raises(tokens.BuyerTokenError):
        tokens.verify_buyer_access_token(mixed, required_scope=SCOPE)
    for scope in (SCOPE, "pivota.checkout"):
        result = client.get("/oauth/authorize", params={**normal_request, "scope": scope})
        assert result.status_code == 400 and result.json()["error"] == "invalid_target"
        for client_id, resource in ((normal, RESOURCE), (cid, NATIVE)):
            token = core.mint_access_token(
                subject=SUB, audience=resource, scope=[scope], extra_claims={"client_id": client_id})
            with pytest.raises(tokens.BuyerTokenError):
                tokens.verify_buyer_access_token(token, required_scope=scope)
            with pytest.raises(tokens.BuyerTokenError):
                tokens.verify_gemini_reviewer_token(token)
    for key, value in (("MCP_PURCHASE_RESOURCE", RESOURCE), ("MCP_OAUTH_AS_ALLOWED_RESOURCES", RESOURCE),
                       ("MCP_OPEN_DISCOVERY_RESOURCE", RESOURCE), ("PIVOTA_ENV", "sandbox")):
        with monkeypatch.context() as local:
            local.setenv(key, value)
            assert client.get("/oauth/authorize", params=params(cid)).status_code == 400


@pytest.mark.asyncio
async def test_private_exchange_and_refresh_recheck_native_prerequisite_without_sharing_audience(
        connector, monkeypatch):
    client, cid = connector
    auth = cid, SECRET
    data = code_grant(client, consent(client, cid))
    for grant_type in ("authorization_code", "refresh_token"):
        assert data["grant_type"] == grant_type
        # Listing the private URL never grants it and never replaces the native prerequisite.
        monkeypatch.setenv("MCP_OAUTH_AS_ALLOWED_RESOURCES", RESOURCE)
        denied = client.post("/oauth/token", auth=auth, data=data)
        assert denied.status_code == 400 and denied.json()["error"] == "invalid_target"
        monkeypatch.setenv("MCP_OAUTH_AS_ALLOWED_RESOURCES", NATIVE)
        assert core.allowed_resources() == [NATIVE]
        wrong = client.post("/oauth/token", auth=auth, data={**data, "resource": NATIVE})
        assert wrong.status_code == 400 and wrong.json()["error"] == "invalid_target"
        # The earlier denials must not consume the code or rotate a refresh token.
        result = client.post("/oauth/token", auth=auth, data=data)
        assert result.status_code == 200
        assert result.json()["scope"] == SCOPE
        assert tokens.verify_gemini_reviewer_token(result.json()["access_token"]).client_id == cid
        data = {"grant_type": "refresh_token", "refresh_token": result.json()["refresh_token"]}


@pytest.mark.asyncio
async def test_stale_grants_cannot_cross_native_and_private_profiles(connector):
    client, cid = connector
    form = consent(client, cid)
    stale = {**oauth._verify_request(form["signed_request"]), "resource": NATIVE}
    for decision in ("deny", "approve"):
        denied = client.post("/oauth/authorize/decision", data={
            "signed_request": oauth._sign_request(stale), "decision": decision})
        assert denied.status_code == 400 and "location" not in denied.headers

    store = flow.InMemoryStore()
    for client_id, source, target in ((cid, NATIVE, RESOURCE), ("ordinary", RESOURCE, NATIVE),
                                      ("ordinary", NATIVE, RESOURCE)):
        await store.save_client({"client_id": client_id, "redirect_uris": [CALLBACK],
                                 "client_secret_hash": core.hash_secret(SECRET),
                                 "token_endpoint_auth_method": "client_secret_basic"})
        grant = {**params(client_id), "resource": source, "expires_at": int(time.time()) + 300, "subject": SUB}
        ref = core.hash_secret("synthetic-code")
        await store.save_code(ref, grant)
        await store.save_refresh(ref, grant)
        for exchange in (flow.exchange_authorization_code, flow.exchange_refresh_token):
            request = {"client_id": client_id, "resource": target, "redirect_uri": CALLBACK,
                       "code_verifier": VERIFIER, "code": "synthetic-code", "refresh_token": "synthetic-code"}
            with pytest.raises(flow.OAuthFlowError, match="invalid_target"):
                await exchange(store, params=request, client_secret=SECRET)
        assert not store.consumed and await store.get_refresh(ref)


@pytest.mark.asyncio
async def test_oauth_rechecks_each_transition_and_preserves_other_clients(connector, monkeypatch):
    client, cid = connector
    dcr = client.post("/oauth/register", json={"redirect_uris": [CALLBACK], "client_id": cid,
                                               "gemini_review": True, "token_endpoint_auth_method": "client_secret_basic"})
    assert re.fullmatch("mcpc_[0-9a-f]{32}", dcr.json()["client_id"])
    for change in ({"client_id": dcr.json()["client_id"]}, {"client_id": [cid, cid]}, {"scope": ""},
                   {"scope": "pivota.checkout"}, {"scope": SCOPE + " "}, {"scope": SCOPE + " pivota.account"},
                   {"resource": RESOURCE + " "}, {"resource": "https://other.example/mcp"}, {"resource": NATIVE},
                   {"resource": RESOURCE + "/"}, {"resource": RESOURCE + "?query"}, {"resource": ""},
                   {"resource": [RESOURCE, RESOURCE]}, {"code_challenge_method": "s256"},
                   {"code_challenge": "short"}, {"redirect_uri": CALLBACK + "-another"}):
        response = client.get("/oauth/authorize", params={**params(cid), **change})
        assert response.status_code in (400, 401) and "location" not in response.headers
    for missing in ("scope", "resource"):
        incomplete = {k: v for k, v in params(cid).items() if k != missing}
        assert client.get("/oauth/authorize", params=incomplete).status_code == 400
    for sub in (None, "mcpguest_fixture", "unlisted"):
        oauth.resolve_buyer_subject.return_value = sub
        assert client.get("/oauth/authorize", params=params(cid)).status_code in (401, 403)
    oauth.resolve_buyer_subject.return_value = SUB
    form = consent(client, cid)
    for change in ({"scope": "pivota.checkout"}, {"decision": ["approve", "deny"]}):
        assert client.post("/oauth/authorize/decision", data={**form, **change}).status_code == 400
    oauth.resolve_buyer_subject.return_value = "another"
    assert client.post("/oauth/authorize/decision", data=form).status_code == 400
    oauth.resolve_buyer_subject.return_value = SUB
    for decision in ("approve", "deny"):
        with monkeypatch.context() as local:
            local.delenv(registry.GEMINI_REGISTRY)
            refused = client.post("/oauth/authorize/decision", data={**form, "decision": decision})
            assert refused.status_code == 401 and "location" not in refused.headers
    data = code_grant(client, form)
    auth = cid, SECRET
    assert client.post("/oauth/token", auth=auth, data={**data, "code_verifier": VERIFIER + " "}).status_code == 400
    assert client.post("/oauth/token", headers={"Authorization": "Bearer other"},
                       data={**data, "client_id": cid, "client_secret": SECRET}).status_code == 400
    for i in range(2):
        for change in ({"scope": "pivota.account"}, {"scope": SCOPE + " "}, {"scope": [SCOPE, SCOPE]},
                       {"resource": "https://other.example/mcp"}, {"resource": NATIVE},
                       {"resource": [RESOURCE, NATIVE]}, {"redirect_uri": CALLBACK + "-other"},
                       {"client_secret": SECRET}, {"client_id": cid}):
            assert client.post("/oauth/token", auth=auth, data={**data, **change}).status_code in (400, 401)
        assert client.post("/oauth/token", auth=(cid, "wrong"), data=data).status_code == 401
        for variable in (registry.GEMINI_REGISTRY, policy.REVIEWERS, "MCP_PURCHASE_RESOURCE",
                         "MCP_OAUTH_AS_ALLOWED_RESOURCES", "MCP_OAUTH_AS_ISSUER", "MCP_PURCHASE_OAUTH_ENABLED"):
            with monkeypatch.context() as local:
                local.delenv(variable)
                assert client.post("/oauth/token", auth=auth, data=data).status_code in (400, 401, 403)
        # The refusals did not consume or rotate a good grant. Both forms of confidential auth work.
        result = (client.post("/oauth/token", auth=auth, data=data) if i == 0 else
                  client.post("/oauth/token", data={**data, "client_id": cid, "client_secret": SECRET}))
        assert result.status_code == 200
        token = result.json()
        assert token["scope"] == SCOPE and token["expires_in"] == 900
        jwk = client.get("/.well-known/jwks.json").json()["keys"][0]
        public = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(jwk))
        claims = jwt.decode(token["access_token"], public, algorithms=["RS256"], issuer=ISSUER, audience=RESOURCE)
        assert claims["sub"] == SUB and claims["client_id"] == cid and claims["scope"] == SCOPE
        assert tokens.verify_gemini_reviewer_token(token["access_token"]).client_id == cid
        with pytest.raises(tokens.BuyerTokenError, match="bad_audience"):
            tokens.verify_buyer_access_token(token["access_token"], required_scope=SCOPE)
        assert client.post("/oauth/token", auth=auth, data=data).status_code == 400
        data = {"grant_type": "refresh_token", "refresh_token": token["refresh_token"]}
    assert await operator.disable_oauth_client(client_id=cid)
    assert client.post("/oauth/token", auth=auth, data=data).status_code == 401
    assert client.get("/oauth/authorize", params=params(cid)).status_code == 401


@pytest.mark.asyncio
async def test_product_read_only_with_real_oauth_key_lookup_and_gateway_proof(connector, monkeypatch):
    client, cid = connector
    code = code_grant(client, consent(client, cid))
    token = client.post("/oauth/token", auth=(cid, SECRET), data=code).json()["access_token"]
    digest = agents.url_pilot_key_hash(KEY)
    record = {"agent_id": AGENT, "agent_name": "Fixture", "api_key": agents.redacted_agent_api_key(AGENT),
              "api_key_hash": digest, "is_active": True, "allowed_merchants": None}

    async def lookup(*, api_key, key_hash_sha256):
        return (record if key_hash_sha256 == digest else None, "api_keys", "api_keys")

    monkeypatch.setattr(agents, "_lookup_agent_from_key_table", lookup)
    monkeypatch.setattr(agents, "_AGENT_AUTH_CACHE", OrderedDict())
    monkeypatch.setattr(agents, "_AGENT_AUTH_ENABLE_LEGACY_API_KEY_FALLBACK", False)
    monkeypatch.setattr(agent_auth, "update_agent_stats", AsyncMock())
    monkeypatch.setattr(agent_auth, "check_rate_limit", AsyncMock(return_value=(True, 1, 15)))
    monkeypatch.setattr(agent_auth, "check_daily_quota", AsyncMock(return_value=(True, 1, 15)))
    proof = AsyncMock(return_value=True)
    monkeypatch.setattr(purchases.door_live_proof, "from_gateway", proof)
    monkeypatch.setenv(product_read.FLAG, "1")
    monkeypatch.setenv("CHECKOUT_TOKEN_SECRET", "synthetic-test-secret")
    monkeypatch.setattr(product_read.live, "any_item", lambda: True)
    monkeypatch.setattr(product_read.live, "_public_host", lambda *a, **kw: True)
    monkeypatch.setattr(product_read.policy, "approved", Mock(return_value=False))
    monkeypatch.setattr(product_read.policy, "eligible", AsyncMock(return_value=True))
    monkeypatch.setattr(product_read, "_seller", AsyncMock())
    facts = product_read.Facts("Fixture", "123456", 123, True)
    observe = AsyncMock(return_value=(facts, "fixture"))
    monkeypatch.setattr(product_read, "_observe", observe)
    monkeypatch.setattr(purchases.promotion_preview, "enrich", AsyncMock(return_value={}))
    monkeypatch.setattr(purchases, "_link_prepare_enabled", Mock(return_value=True))
    monkeypatch.setattr(purchases, "_prepare_link_selection", AsyncMock())
    headers = {"X-API-Key": KEY, "X-Pivota-Gateway-Identity": "synthetic-proof",
               "X-Pivota-Purchase-OAuth": token, "X-Pivota-AgenPaz-Policy": purchases.agenpaz.VERSION}
    result = client.post(PATH, headers=headers, json=BODY)
    assert result.status_code == 200, result.text
    assert set(result.json()) == {"product_read"} and result.json()["product_read"]["variant_id"] == facts.item
    assert product_read.policy.eligible.await_count == 2
    product_read._seller.assert_awaited_once()
    product_read.policy.approved.assert_not_called()
    assert client.post(PATH, headers=headers, json={**BODY, "variant_id": facts.item}).status_code == 200
    observe.reset_mock()

    for field in headers:
        assert client.post(PATH, headers={k: v for k, v in headers.items() if k != field},
                           json=BODY).status_code in (401, 404)
        assert client.post(PATH, headers=[*headers.items(), (field, "extra")], json=BODY).status_code in (401, 404)
    for field in ("Authorization", "X-Checkout-Token", "X-Buyer-Ref", "X-Pivota-Buyer-Token", "X-Agent-API-Key"):
        assert client.post(PATH, headers={**headers, field: "other"}, json=BODY).status_code == 401
    for url in (BASE, BASE + "/pp_fixture/delivery-details"):
        assert client.post(url, headers=headers, json=BODY).status_code == 401
    for url in (BASE, BASE + "/pp_fixture"):
        assert client.get(url, headers=headers).status_code == 401

    for change in ({"purpose": "purchase"}, {"purpose": None}, {"item_source": "cart_link"},
                   {"item_source": "url_pilot"}, {"market_country": "CA"}, {"quantity": True},
                   {"quantity": 1.0}, {"quantity": 2}, {"buyer": {}}, {"variant_id": None},
                   {"payment_preference": {}}, {"product_key": None}, {"idempotency_key": "extra"}):
        assert client.post(PATH, headers=headers, json={**BODY, **change}).status_code == 404
    dupe = '{"purpose":"product_read",' + json.dumps(BODY)[1:]
    assert client.post(PATH, headers=headers, content=dupe).status_code == 404
    for field in BODY:
        assert client.post(PATH, headers=headers, json={k: v for k, v in BODY.items() if k != field}).status_code == 404
    proof.return_value = False
    assert client.post(PATH, headers=headers, json=BODY).status_code == 401
    proof.return_value = True
    for variable in (registry.GEMINI_REGISTRY, policy.REVIEWERS, "MCP_PURCHASE_RESOURCE",
                     "MCP_OAUTH_AS_ENABLED", "MCP_OAUTH_AS_ALLOWED_RESOURCES", "MCP_PURCHASE_OAUTH_ENABLED",
                     product_read.FLAG):
        with monkeypatch.context() as local:
            local.delenv(variable)
            assert client.post(PATH, headers=headers, json=BODY).status_code in (401, 404)
    line = grant(cid)
    for stale in ([line, line], [[line[0], 1, 2, True]], [[*line[:3], False]], [[line[0], 1, line[2], True]]):
        with monkeypatch.context() as local:
            local.setenv(policy.REVIEWERS, json.dumps(stale))
            assert client.post(PATH, headers=headers, json=BODY).status_code == 401
    for audience, identity in ((NATIVE, cid), ("https://other.example/mcp", cid), (RESOURCE, "ordinary")):
        other = core.mint_access_token(subject=SUB, audience=audience, scope=[SCOPE], extra_claims={"client_id": identity})
        assert client.post(PATH, headers={**headers, "X-Pivota-Purchase-OAuth": other}, json=BODY).status_code == 401
    for sub, scope, extra in ((SUB, "pivota.checkout", {}), (SUB, SCOPE + " ", {}), ("stranger", SCOPE, {}),
                              (SUB, SCOPE, {"scp": [SCOPE]}), (SUB, SCOPE, {"azp": "other"})):
        other = core.mint_access_token(subject=sub, audience=RESOURCE, scope=[scope],
                                       extra_claims={"client_id": cid, **extra})
        assert client.post(PATH, headers={**headers, "X-Pivota-Purchase-OAuth": other}, json=BODY).status_code == 401
    product_read.policy.eligible.return_value = False
    assert client.post(PATH, headers=headers, json=BODY).status_code == 404
    product_read.policy.eligible.return_value = True
    await database.database.execute("UPDATE mcp_oauth_clients SET redirect_uris=:callbacks WHERE client_id=:cid",
                                    {"callbacks": json.dumps(["https://another.example/callback"]), "cid": cid})
    assert client.post(PATH, headers=headers, json=BODY).status_code == 401
    await database.database.execute("UPDATE mcp_oauth_clients SET redirect_uris=:callbacks WHERE client_id=:cid",
                                    {"callbacks": json.dumps([CALLBACK]), "cid": cid})
    assert await operator.disable_oauth_client(client_id=cid)
    assert client.post(PATH, headers=headers, json=BODY).status_code == 401
    observe.assert_not_awaited()
    purchases._link_prepare_enabled.assert_not_called()
    purchases._prepare_link_selection.assert_not_awaited()

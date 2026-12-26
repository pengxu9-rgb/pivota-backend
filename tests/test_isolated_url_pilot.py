"""No ordinary purchase, key, worker or receipt rights implied by isolated registration."""
import json
import time
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from db import agents
from routes import agent_account, agent_internal_auth, mcp_purchase_identity as identity
from scripts import provision_url_pilot_agent as provision
from services import a2a_door_live_proof, agent_rollout as policy, url_pilot_registry as isolated
from services.mcp_purchase_clients import purchase_agent_id

OAUTH = "agent_url_o_" + "a" * 16
DIRECT = "agent_url_d_" + "b" * 16
CLIENT = "mcpc_url_" + "c" * 32
ROWS = [[OAUTH, "copilot", "url_pilot", 20, CLIENT, "HOST"],
        [DIRECT, "chance", "url_partner", 30, None, None]]
ISS = "https://buyer.example"
KEY = "ak_live_" + "a" * 64


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.delenv(policy.ROLLOUT, raising=False)
    monkeypatch.setenv("MCP_PURCHASE_AGENT_ID", "ordinary")
    monkeypatch.setenv("MCP_PURCHASE_CLIENT_ID", "primary")
    monkeypatch.setenv("MCP_PURCHASE_CLIENTS_JSON", '[["other","additional","OTHER"]]')
    monkeypatch.setenv(isolated.REGISTRY, json.dumps(ROWS))


def direct_buyer():
    return identity.AgentUserContext(agent_user_ref=ISS + ":alice", issuer=ISS,
                                     subject="alice", federated_agent_id=DIRECT)


def test_registry_does_not_cut_over_ordinary_callers(monkeypatch):
    assert policy.profile(OAUTH).mode == "url_pilot"
    assert policy.profile(DIRECT).mode == "url_partner"
    assert purchase_agent_id(CLIENT) == OAUTH
    assert policy.pilot("ordinary", ISS, "primary", "alice")
    assert identity.permits("additional", identity.AgentUserContext(agent_user_ref="ref"))
    assert policy.stored_owner("additional", "c" * 64)
    assert not policy.stored_owner(DIRECT, "c" * 64)
    assert not policy.stored_owner(OAUTH, "c" * 64)
    assert not identity.permits(DIRECT, direct_buyer(), reading=True)
    buyer = identity.OAuthBuyer(agent_user_ref="fixture", issuer=ISS, subject="alice",
                                client_id=CLIENT, checkout_scope=True)
    now = int(time.time())
    keys = [[policy.fingerprint("url-buyer-v1", agent, ISS, cid, "alice"), now, now + 90, True]
            for agent, cid in ((OAUTH, CLIENT), (DIRECT, "direct"))]
    monkeypatch.setenv(policy.URL_BUYERS, json.dumps(keys))
    assert identity.permits_url(DIRECT, direct_buyer())
    assert identity.permits_url(OAUTH, buyer)
    assert not identity.permits_url(DIRECT, buyer)
    assert not identity.permits_url(OAUTH, direct_buyer())
    monkeypatch.delenv(policy.URL_BUYERS)
    assert not identity.permits_url(OAUTH, buyer) and identity.url_identity(OAUTH, buyer)
    assert not identity.permits_url(DIRECT, direct_buyer()) and identity.url_identity(DIRECT, direct_buyer())


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", [DIRECT, OAUTH])
@pytest.mark.parametrize("allow_url_agent", [False, True])
async def test_reserved_identity_rejects_an_ordinary_key_hash(monkeypatch, agent, allow_url_agent):
    # Simulate an old ordinary key row, then an already-warm positive entry.
    row = {"agent_id": agent, "is_active": True}
    lookup = AsyncMock(return_value=(row, "api_keys", "api_keys"))
    monkeypatch.setattr(agents, "_lookup_agent_from_key_table", lookup)
    monkeypatch.setattr(agents, "_AGENT_AUTH_CACHE", OrderedDict())
    key_hash = agents._agent_auth_cache_key(KEY)
    assert key_hash != agents.url_pilot_key_hash(KEY)
    assert await agents.get_agent_by_key(KEY, allow_url_agent=allow_url_agent) is None
    lookup.assert_awaited_once_with(api_key=KEY, key_hash_sha256=key_hash)
    assert key_hash not in agents._AGENT_AUTH_CACHE
    agents._put_cached_agent_auth(key_hash, row)
    assert await agents.get_agent_by_key(KEY, allow_url_agent=allow_url_agent) is None
    lookup.assert_awaited_once()


def test_withdrawn_registration_rejects_stale_oauth_purchase_authority(monkeypatch):
    # An already-resolved buyer could still carry the older checkout decision.
    buyer = identity.OAuthBuyer(agent_user_ref="fixture", issuer=ISS, subject="alice",
                                client_id=CLIENT, checkout_scope=True, pilot=True)
    monkeypatch.delenv(isolated.REGISTRY)
    assert not policy.url_pilot(OAUTH)
    assert not identity.permits(OAUTH, buyer)
    assert not identity.permits_url(OAUTH, buyer)


def test_bad_config_does_not_restore_legacy_rights(monkeypatch):
    for raw in (None, "", "[]", "{}", "bad", json.dumps(ROWS).ljust(32769), json.dumps(ROWS * 2),
                json.dumps(ROWS + [None]), json.dumps([ROWS[0] + ["extra"]])):
        if raw is None:
            monkeypatch.delenv(isolated.REGISTRY)
        else:
            monkeypatch.setenv(isolated.REGISTRY, raw)
        for agent in (DIRECT, OAUTH, "agent_url_", OAUTH + " ", " agent_url_bad"):
            assert policy.managed(agent)
            assert policy.profile(agent).mode == "off"
            assert not policy.pilot(agent, ISS, "primary", "alice")
            assert not policy.stored_owner(agent, "a" * 64)
            assert not identity.permits_url(agent, direct_buyer())
        assert purchase_agent_id(CLIENT) is None
        assert purchase_agent_id("primary") == "ordinary"
        assert purchase_agent_id("other") == "additional"
        assert identity.permits("additional", direct_buyer())


@pytest.mark.parametrize("idx,col,value", [
    (0, 0, OAUTH[:-1]), (0, 0, OAUTH.upper()), (0, 0, DIRECT), (1, 0, OAUTH),
    (0, 1, "chance"), (1, 1, "grok"), (0, 1, "unknown"), (0, 2, "pilot_open"),
    (1, 2, "url_pilot"), (0, 3, True), (0, 3, 1.5), (1, 3, 601), (1, 3, 0),
    (1, 4, CLIENT), (1, 5, "HOST"), (0, 4, CLIENT[:-1]), (0, 4, None),
    (0, 5, "OTHER"), (0, 5, "bad"), (0, 5, "A" * 33), (0, 5, {}), (1, 0, []),
])
def test_one_bad_row_closes_only_the_isolated_lane(monkeypatch, idx, col, value):
    rows = [list(r) for r in ROWS]
    rows[idx][col] = value
    monkeypatch.setenv(isolated.REGISTRY, json.dumps(rows))
    assert not isolated.configured()
    assert purchase_agent_id(CLIENT) is None and purchase_agent_id("primary") == "ordinary"


def test_bounds_and_collisions(monkeypatch):
    rows = [[f"agent_url_o_{n:016x}", "custom", "url_pilot", 600, f"mcpc_url_{n:032x}", f"H{n}"]
            for n in range(33)]
    monkeypatch.setenv(isolated.REGISTRY, json.dumps(rows[:32]).ljust(32768))
    assert isolated.binding(rows[31][0]).rpm == 600
    monkeypatch.setenv(isolated.REGISTRY, json.dumps(rows))
    assert not isolated.configured()
    for field in (0, 4, 5):
        duplicate = list(rows[1])
        duplicate[field] = rows[0][field]
        monkeypatch.setenv(isolated.REGISTRY, json.dumps([rows[0], duplicate]))
        assert not isolated.configured()
    monkeypatch.setenv(isolated.REGISTRY, json.dumps(ROWS))
    for var, value in (
        (policy.ROLLOUT, json.dumps([[DIRECT, "custom", "pilot_open", 10]])),
        ("MCP_PURCHASE_AGENT_ID", OAUTH), ("MCP_PURCHASE_CLIENT_ID", CLIENT),
        ("MCP_PURCHASE_CLIENTS_JSON", json.dumps([[CLIENT, "other", "TEST"]])),
        ("MCP_PURCHASE_CLIENTS_JSON", json.dumps([["legacy", DIRECT, "TEST"]])),
        ("MCP_PURCHASE_CLIENTS_JSON", json.dumps([["legacy", "other", "HOST"]])),
    ):
        with monkeypatch.context() as local:
            local.setenv(var, value)
            assert not isolated.configured()
            assert not policy.pilot(DIRECT, ISS, "direct", "alice")
            assert not policy.stored_owner(DIRECT, "a" * 64)


@pytest.mark.asyncio
async def test_direct_oidc_and_mixed_credentials_rejected_before_owner_recovery(monkeypatch):
    proof = AsyncMock(return_value=True)
    monkeypatch.setattr(a2a_door_live_proof, "from_gateway", proof)
    ctx = SimpleNamespace(agent_id=DIRECT, purchase_api_key_verified=True)
    buyer = direct_buyer()
    headers = [(b"x-api-key", KEY.encode()), (b"x-agent-user-jwt", b"user"), (b"x-pivota-gateway-identity", b"oidc")]
    async def resolve(h):
        req = Request({"type": "http", "headers": h})
        return await identity.purchase_buyer(req, ctx, buyer)
    assert await resolve(headers) == buyer
    for key in ("x-api-key", "x-agent-user-jwt", "x-pivota-gateway-identity", "x-checkout-token",
                "authorization", "x-pivota-buyer-token", "x-pivota-purchase-oauth", "x-agent-api-key"):
        with pytest.raises(HTTPException):
            await resolve(headers + [(key.encode(), b"other")])
    proof.return_value = False
    with pytest.raises(HTTPException):
        await resolve(headers)
    proof.return_value = True
    monkeypatch.delenv(isolated.REGISTRY)
    with pytest.raises(HTTPException):
        await resolve(headers)


def test_internal_introspection_requires_upgraded_gateway_and_direct_binding(monkeypatch):
    monkeypatch.setenv("AGENT_AUTH_INTROSPECT_INTERNAL_KEY", "fixture")
    app = FastAPI()
    app.include_router(agent_internal_auth.router)
    client = TestClient(app)
    row = {"agent_id": DIRECT, "is_active": True}

    async def lookup(key, metrics_out, *, allow_url_agent=False):
        metrics_out["auth_source"] = "url_pilot_key"
        return row if allow_url_agent else None

    monkeypatch.setattr(agent_internal_auth, "get_agent_by_key", lookup)
    def inspect(*values):
        headers = [("X-Internal-Key", "fixture")] + [("X-Pivota-URL-Pilot-Version", v) for v in values]
        return client.post("/agent/internal/auth/introspect", headers=headers, json={"api_key": KEY}).json()
    for values in ((), ("1", "1"), ("2",), (" 1",)):
        assert not inspect(*values)["valid"]
    answer = inspect("1")
    assert answer["valid"] and answer["agent_id"] == DIRECT and answer["auth_source"] == "url_pilot_key"
    row["agent_id"] = OAUTH
    assert not inspect("1")["valid"]


@pytest.mark.asyncio
async def test_ordinary_key_rotation_is_blocked():
    for call in (agent_account.reset_agent_primary_api_key, agent_account.issue_additional_agent_key,
                 agent_account.rotate_agent_key):
        with pytest.raises(agent_account.AgentNotFoundError):
            await call(agent_id=DIRECT, created_by="fixture",
                       **({"key_id": "test"} if call == agent_account.rotate_agent_key else {}))


def test_agent_dry_run_is_offline_and_credential_free(capsys):
    assert provision.main(["--channel", "direct", "--name", "Test"]) == 0
    assert json.loads(capsys.readouterr().out) == {"channel": "direct", "written": False}


def test_real_fastapi_credentials_confined_to_three_caller_routes(monkeypatch):
    from fastapi import Depends
    from routes import agent_auth, agent_user_auth
    from services.agent_user_jwt import AgentUserIdentity

    app = FastAPI()
    base = "/agent/v2/commerce/purchases"
    marker = agents.redacted_agent_api_key(DIRECT)
    digest = agents.url_pilot_key_hash(KEY)
    record = {"agent_id": DIRECT, "agent_name": "Fixture", "api_key": marker, "is_active": True, "api_key_hash": digest}

    async def lookup(*, api_key, key_hash_sha256):
        return (record if key_hash_sha256 == digest else None, "api_keys", "api_keys")

    async def verified(token, agent):
        assert token == "signed" and agent == DIRECT
        return AgentUserIdentity(ISS + ":alice", ISS, "alice", {}, DIRECT)

    monkeypatch.setattr(agents, "_lookup_agent_from_key_table", lookup)
    monkeypatch.setattr(agents, "_AGENT_AUTH_ENABLE_LEGACY_API_KEY_FALLBACK", False)
    monkeypatch.setattr(agent_user_auth, "verify_agent_user_jwt_for_agent", verified)
    monkeypatch.setattr(agent_auth, "update_agent_stats", AsyncMock())
    monkeypatch.setattr(agent_auth, "check_rate_limit", AsyncMock(return_value=(True, 1, 10)))
    monkeypatch.setattr(agent_auth, "check_daily_quota", AsyncMock(return_value=(True, 1, 10)))
    monkeypatch.setattr(a2a_door_live_proof, "from_gateway", AsyncMock(return_value=True))

    @app.get(base)
    @app.post(base + "/{purchase_id}/delivery-details")
    @app.post(base + "/prepare")
    @app.post(base)
    @app.get(base + "/{purchase_id}")
    async def fixture(buyer=Depends(identity.purchase_buyer)):
        return {"verified": identity.url_identity(DIRECT, buyer)}

    client = TestClient(app, headers={"X-API-Key": KEY, "X-Agent-User-JWT": "signed",
                                      "X-Pivota-Gateway-Identity": "fixture"})
    assert client.get(base).status_code == 401
    assert client.post(base + "/receipt/delivery-details").status_code == 401
    assert client.get(base + "/receipt").json() == {"verified": True}
    assert client.post(base).json() == {"verified": True}
    assert client.post(base + "/prepare").json() == {"verified": True}
    monkeypatch.delenv(isolated.REGISTRY)
    assert client.get(base + "/receipt").status_code == 401


@pytest.mark.asyncio
async def test_isolated_oauth_signed_grant_requires_active_registration_and_registry(monkeypatch):
    from services import issuing_agent_assertion, mcp_oauth_flow as flow

    oauth = identity.mcp_oauth_as
    callback = "https://client.example/callback"
    resource = "https://shopping.example/mcp"
    monkeypatch.setenv("MCP_PURCHASE_OAUTH_ENABLED", "1")
    monkeypatch.setenv("MCP_PURCHASE_RESOURCE", resource)
    monkeypatch.setenv("MCP_OAUTH_AS_ISSUER", ISS)
    monkeypatch.setenv("MCP_OAUTH_AS_ALLOWED_RESOURCES", resource)
    monkeypatch.setenv("MCP_OAUTH_AS_ALLOW_EPHEMERAL_KEY", "1")
    lookup = AsyncMock(return_value=OAUTH)
    monkeypatch.setattr(issuing_agent_assertion, "agent_for_oauth_client", lookup)
    store = flow.InMemoryStore()
    secret = "fixture-value"
    await store.save_client({"client_id": CLIENT, "redirect_uris": [callback],
                             "token_endpoint_auth_method": "client_secret_basic",
                             "client_secret_hash": oauth.hash_secret(secret)})
    import base64
    import hashlib
    verifier = "a" * 64
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    request = {"client_id": CLIENT, "response_type": "code", "scope": "pivota.checkout",
               "resource": resource, "code_challenge_method": "S256", "code_challenge": challenge,
               "redirect_uri": callback}
    verified = await flow.validate_authorization_request(store, request)
    code = await flow.issue_authorization_code(store, validated=verified, subject="alice")
    params = {"client_id": CLIENT, "code": code, "redirect_uri": callback, "code_verifier": verifier}
    lookup.return_value = DIRECT
    with pytest.raises(flow.OAuthFlowError):
        await flow.exchange_authorization_code(store, params=params, client_secret=secret)
    lookup.return_value = OAUTH
    token = await flow.exchange_authorization_code(store, params=params, client_secret=secret)
    assert token["scope"] == "pivota.checkout"
    monkeypatch.delenv(isolated.REGISTRY)
    with pytest.raises(flow.OAuthFlowError):
        await flow.exchange_refresh_token(store, params={"client_id": CLIENT, "refresh_token": token["refresh_token"]},
                                          client_secret=secret)

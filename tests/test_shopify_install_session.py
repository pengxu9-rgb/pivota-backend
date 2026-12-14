"""Auto sign-in after a Shopify App Store install.

Producer to consumer: the real OAuth callback mints the session code, and the session code
in its redirect URL is what the real exchange endpoint receives. The token that exchange
issues is what the guard middleware receives. The database is an in-memory stand-in that
keeps the one-time token table's semantics (jti, used_at, expires_at), so spending and
expiry act as they do in Postgres.
"""
import hashlib
import hmac
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional
from urllib.parse import parse_qs, urlencode, urlparse

import jwt
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

_SECRET = "install-session-test-secret-0123456789abcdef"
_SHOPIFY_SECRET = "shopify_secret"
_MERCHANT = "merch_shopify_public"
_SHOP = "demo-shop.myshopify.com"


class TokenTableDatabase:
    """Just enough SQL for the callback, the exchange and the claim."""

    def __init__(self) -> None:
        self.tokens: Dict[str, dict] = {}
        self.owners: Dict[str, str] = {}  # merchant_id -> email
        self.writes: List[str] = []
        self.install_source = "app_store"

    async def fetch_one(self, query: str, values: Optional[dict] = None):
        values = values or {}
        now = datetime.now(timezone.utc)
        if "FROM shopify_oauth_states" in query and query.lstrip().startswith("SELECT"):
            return {
                "merchant_id": _MERCHANT,
                "shop_domain": _SHOP,
                "expires_at": now + timedelta(minutes=10),
                "used_at": None,
                "install_source": self.install_source,
                "return_to": "https://merchant.example.com/app/install/success",
                "host": "admin-host",
            }
        if "UPDATE shopify_oauth_states" in query:
            return {"merchant_id": _MERCHANT}
        if "FROM users WHERE merchant_id" in query:
            return {"ok": 1} if values["merchant_id"] in self.owners else None
        if "FROM users WHERE LOWER(email)" in query:
            return None
        if "shopify_store_claim_tokens" in query:
            row = self.tokens.get(values["jti_sha256"])
            live = (
                row is not None
                and row["used_at"] is None
                and row["expires_at"] > now
                and row["merchant_id"] == values["merchant_id"]
                and row["shop_domain"] == values["shop_domain"]
            )
            if not live:
                return None
            if query.lstrip().startswith("UPDATE"):
                row["used_at"] = now
                return {"merchant_id": row["merchant_id"]}
            return {"?column?": 1}
        raise AssertionError(f"unexpected fetch_one: {query}")

    async def execute(self, query: str, values: Optional[dict] = None):
        values = values or {}
        if "INSERT INTO shopify_store_claim_tokens" in query:
            self.tokens[values["jti_sha256"]] = {
                "merchant_id": values["merchant_id"],
                "shop_domain": values["shop_domain"],
                "expires_at": values["expires_at"],
                "used_at": None,
            }
            return None
        self.writes.append(query)
        if "INSERT INTO users" in query:
            self.owners[values["merchant_id"]] = values["email"]


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    import routes.merchant_store_connections as module
    import routes.auth as auth_module
    import services.shopify_integration_verify as verify_module

    db = TokenTableDatabase()

    class FakeResponse:
        def __init__(self, status_code: int, payload: dict):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url: str, json: dict):
            return FakeResponse(200, {"access_token": "admin-token"})

        async def get(self, url: str, headers: dict):
            return FakeResponse(200, {"shop": {"myshopify_domain": _SHOP, "name": "Demo Shop"}})

    async def noop(*args, **kwargs):
        return None

    async def fake_upsert_store(**kwargs):
        return "store_demo"

    async def fake_webhooks(**kwargs):
        return {"created": [], "existing": []}

    async def address_names_no_one(email, **kwargs):
        return False

    monkeypatch.setattr(module.settings, "jwt_secret_key", _SECRET)
    monkeypatch.setattr(module.settings, "shopify_client_id", "shopify_client_id")
    monkeypatch.setattr(module.settings, "shopify_client_secret", _SHOPIFY_SECRET)
    monkeypatch.setattr(
        module.settings, "shopify_redirect_uri", "https://api.example.com/integrations/shopify/oauth/callback"
    )
    monkeypatch.setattr(module, "database", db)
    monkeypatch.setattr(module, "_ensure_shopify_oauth_tables", noop)
    monkeypatch.setattr(module, "_create_storefront_access_token_best_effort", noop)
    monkeypatch.setattr(module, "_upsert_shopify_store_credentials", fake_upsert_store)
    monkeypatch.setattr(module.httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setattr(verify_module, "register_webhooks_best_effort", fake_webhooks)
    monkeypatch.setattr(auth_module, "_email_claims_existing_tenant", address_names_no_one)
    return module, db


async def _callback(module) -> Dict[str, str]:
    params = {"shop": _SHOP, "code": "oauth-code", "state": "oauth-state"}
    message = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
    params["hmac"] = hmac.new(_SHOPIFY_SECRET.encode(), message.encode(), hashlib.sha256).hexdigest()
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/integrations/shopify/oauth/callback",
            "headers": [],
            "query_string": urlencode(params).encode(),
            "server": ("api.example.com", 443),
            "scheme": "https",
        }
    )
    response = await module.shopify_oauth_callback(request)
    assert response.status_code == 302
    return {k: v[0] for k, v in parse_qs(urlparse(response.headers["location"]).query).items()}


async def _exchange(module, code: str) -> dict:
    return await module.exchange_shopify_install_session(
        module.ShopifyInstallSessionRequest(session_code=code)
    )


def _claims(token: str) -> dict:
    return jwt.decode(token, _SECRET, algorithms=["HS256"], options={"verify_aud": False})


@pytest.mark.asyncio
async def test_app_store_install_signs_the_installer_in_without_a_users_row(env) -> None:
    module, db = env
    query = await _callback(module)
    assert query["claim_token"] and query["session_code"]

    result = await _exchange(module, query["session_code"])

    claims = _claims(result["token"])
    assert claims["role"] == "merchant"
    assert claims["merchant_id"] == _MERCHANT
    assert claims["sub"] == f"shopify-install:{_MERCHANT}"
    assert claims["email"] == _SHOP and claims["shop_domain"] == _SHOP
    assert claims["install_session"] is True
    assert claims["aud"] == "merchant-portal"
    assert claims["exp"] - claims["iat"] == 3600
    assert result["expires_in"] == 3600
    # Nothing but the one-time token rows was written: no users row, no contact change.
    assert db.writes == []
    assert db.owners == {}
    # The claim token from the same redirect still works afterwards ("Finish setup").
    assert module._verify_claim_token(query["claim_token"])["merchant_id"] == _MERCHANT


@pytest.mark.asyncio
async def test_session_code_is_one_time(env) -> None:
    module, _ = env
    code = (await _callback(module))["session_code"]
    await _exchange(module, code)
    with pytest.raises(HTTPException) as exc:
        await _exchange(module, code)
    assert exc.value.status_code == 400
    assert "already been used" in exc.value.detail


@pytest.mark.asyncio
async def test_session_code_lives_five_minutes(env) -> None:
    module, db = env
    code = (await _callback(module))["session_code"]
    payload = module._verify_claim_token(
        code, expected_typ=module._SHOPIFY_INSTALL_SESSION_CODE_TYP, label="session code"
    )
    assert payload["exp"] - payload["iat"] == 300

    # Expired in the table (the clock the UPDATE reads).
    for row in db.tokens.values():
        row["expires_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    with pytest.raises(HTTPException) as exc:
        await _exchange(module, code)
    assert exc.value.status_code == 400

    # Expired by its own signed exp, before the table is touched.
    stale = module._sign_claim_token({**payload, "jti": "other", "exp": payload["iat"] - 1})
    with pytest.raises(HTTPException) as exc:
        await _exchange(module, stale)
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_claim_token_and_session_code_never_stand_in_for_each_other(env) -> None:
    module, _ = env
    query = await _callback(module)

    with pytest.raises(HTTPException) as exc:
        await _exchange(module, query["claim_token"])
    assert exc.value.status_code == 400

    with pytest.raises(HTTPException) as exc:
        await module.claim_shopify_store(
            module.ShopifyStoreClaimRequest(
                claim_token=query["session_code"], email="owner@example.com", password="a-good-password"
            )
        )
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_role_is_merchant_whatever_the_code_carries(env) -> None:
    module, db = env
    code = (await _callback(module))["session_code"]
    payload = module._verify_claim_token(
        code, expected_typ=module._SHOPIFY_INSTALL_SESSION_CODE_TYP, label="session code"
    )
    # A signed code that also names a staff role and another subject (as a future minting
    # bug could) still yields a merchant session for the code's merchant.
    loaded = module._sign_claim_token(
        {**payload, "role": "super_admin", "sub": "someone@example.com", "install_session": False}
    )
    claims = _claims((await _exchange(module, loaded))["token"])
    assert claims["role"] == "merchant"
    assert claims["sub"] == f"shopify-install:{_MERCHANT}"
    assert claims["install_session"] is True


@pytest.mark.asyncio
async def test_relaunch_after_the_exchange_signs_in_again(env) -> None:
    module, _ = env
    first = (await _callback(module))["session_code"]
    await _exchange(module, first)

    second = (await _callback(module))["session_code"]
    assert second != first
    assert _claims((await _exchange(module, second))["token"])["merchant_id"] == _MERCHANT


@pytest.mark.asyncio
async def test_after_a_claim_no_code_is_minted_and_an_old_code_gets_409(env) -> None:
    module, db = env
    query = await _callback(module)

    claimed = await module.claim_shopify_store(
        module.ShopifyStoreClaimRequest(
            claim_token=query["claim_token"], email="owner@example.com", password="a-good-password"
        )
    )
    assert claimed["user"]["merchant_id"] == _MERCHANT
    assert db.owners == {_MERCHANT: "owner@example.com"}

    with pytest.raises(HTTPException) as exc:
        await _exchange(module, query["session_code"])
    assert exc.value.status_code == 409

    relaunch = await _callback(module)
    assert "session_code" not in relaunch and "claim_token" not in relaunch


@pytest.mark.asyncio
async def test_portal_connect_flow_never_gets_a_session_code(env) -> None:
    module, db = env
    db.install_source = "merchant_portal"
    query = await _callback(module)
    assert "session_code" not in query
    assert query["claim_token"]  # unchanged from main


# ---------------------------------------------------------------------------
# The guard, fed the token the real exchange issued.


def _guarded_app() -> FastAPI:
    from middleware.install_session_guard import InstallSessionGuardMiddleware

    app = FastAPI()

    @app.get("/merchant/api-credentials")
    async def creds():
        return {"ok": True}

    @app.post("/merchants/{merchant_id}/payouts/bulk")
    async def payouts(merchant_id: str):
        return {"ok": True}

    @app.put("/merchant/profile")
    async def put_profile():
        return {"ok": True}

    @app.get("/merchant/profile")
    async def get_profile():
        return {"ok": True}

    app.add_middleware(InstallSessionGuardMiddleware)
    return app


@pytest.mark.asyncio
async def test_guard_refuses_the_install_session_on_sensitive_routes_only(env) -> None:
    module, _ = env
    token = (await _exchange(module, (await _callback(module))["session_code"]))["token"]
    from routes.auth_routes import create_jwt_token

    owner = create_jwt_token("owner@example.com", "merchant", "owner@example.com", {"merchant_id": _MERCHANT})
    client = TestClient(_guarded_app())

    def call(method: str, path: str, tok: str):
        return client.request(method, path, headers={"Authorization": f"Bearer {tok}"})

    for method, path in (
        ("GET", "/merchant/api-credentials"),
        ("POST", f"/merchants/{_MERCHANT}/payouts/bulk"),
        ("PUT", "/merchant/profile"),
    ):
        refused = call(method, path, token)
        assert refused.status_code == 403, (method, path)
        assert refused.json()["code"] == "INSTALL_SESSION_SETUP_REQUIRED"
        assert call(method, path, owner).status_code == 200, (method, path)

    assert call("GET", "/merchant/profile", token).status_code == 200
    # A forged token that only claims install_session is not decoded as one: the route answers.
    forged = jwt.encode({"install_session": True, "sub": "x", "email": "x", "role": "merchant"}, "wrong-key-0123456789abcdef0123456789")
    assert call("GET", "/merchant/api-credentials", forged).status_code == 200


@pytest.mark.asyncio
async def test_path_variants_of_a_guarded_route_never_reach_the_handler(env, monkeypatch) -> None:
    """Through the live app: a trailing slash, a case change, a doubled slash or a
    percent-encoded letter on a guarded route gets a redirect, a 404 or the 403, never the
    handler. The redirect is followed too, with the bearer header still on it."""
    import main
    import routes.merchant_dashboard_routes as dashboard

    module, _ = env
    token = (await _exchange(module, (await _callback(module))["session_code"]))["token"]

    reached: list = []

    async def handler_reached(*args, **kwargs):
        reached.append(args)
        raise AssertionError("the guarded handler ran")

    monkeypatch.setattr(dashboard, "_resolve_merchant_id", handler_reached)
    client = TestClient(main.app, raise_server_exceptions=False)  # no lifespan: no DB startup
    headers = {"Authorization": f"Bearer {token}"}

    # The plain path proves the request crosses the whole middleware stack to the guard.
    plain = client.get("/merchant/api-credentials", headers=headers)
    # ErrorHandlerMiddleware wraps the guard and re-wraps every 403 in the app's standard error
    # envelope (error.code FORBIDDEN), so the guard's own INSTALL_SESSION_SETUP_REQUIRED code does
    # not reach the client through the live app. The message survives, so this asserts on it.
    assert plain.status_code == 403
    assert "Finish account setup first" in plain.text

    oauth = client.get(
        "/integrations/shopify/oauth/start?shop=other-shop.myshopify.com", headers=headers, follow_redirects=False
    )
    assert oauth.status_code == 403 and "Finish account setup first" in oauth.text

    for path in (
        "/merchant/api-credentials/",
        "/Merchant/api-credentials",
        "/merchant/API-credentials",
        "//merchant/api-credentials",
        "/merchant/api%2Dcredentials",
    ):
        direct = client.get(path, headers=headers, follow_redirects=False)
        assert direct.status_code in (307, 308, 403, 404), (path, direct.status_code)
        followed = client.get(path, headers=headers, follow_redirects=True)
        assert followed.status_code in (403, 404), (path, followed.status_code)
    assert reached == []

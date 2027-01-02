"""OAuth admission opt-in, via ASGI and one disposable database shared by separate app instances."""
import asyncio
import base64
import contextvars
import hashlib
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from databases import Database
from fastapi import FastAPI
from fastapi.testclient import TestClient

from db import database, mcp_oauth_admission as admission
from db.sql_migrations import split_parts
from routes import mcp_oauth_as as router
from services import mcp_oauth_as as core, mcp_open_discovery as discovery

AS = "https://auth.example"
REDIRECT = "https://app.example/callback"
RESOURCE = "https://gateway.example/mcp"
DECISION = "/oauth/authorize/decision"
FLAG = "MCP_OAUTH_AS_ADMISSION_ENABLED"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
MIGRATIONS = Path(__file__).resolve().parents[1] / "db/migrations"


@pytest.fixture
async def shared(tmp_path, monkeypatch):
    for name, value in {
        FLAG: "1", "MCP_OAUTH_AS_ENABLED": "1", "MCP_OAUTH_AS_ISSUER": AS,
        "MCP_OAUTH_AS_REQUEST_SECRET": "synthetic-issuer-secret", "MCP_OAUTH_AS_ALLOWED_RESOURCES": RESOURCE,
        "MCP_OAUTH_AS_GUEST_SUBJECTS": "1", "MCP_OAUTH_AS_ALLOW_EPHEMERAL_KEY": "1",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("MCP_OAUTH_AS_PRIVATE_KEY_PEM", raising=False)
    monkeypatch.delenv("MCP_OAUTH_AS_STORE", raising=False)
    monkeypatch.setattr(router.PostgresStore, "_ensured", False)
    monkeypatch.setattr(router, "is_deployed", lambda: False)
    monkeypatch.setattr(discovery, "is_deployed", lambda: False)
    monkeypatch.setattr(core, "_KEY_CACHE", {})

    async def buyer(request):
        return request.headers.get("x-test-buyer")

    monkeypatch.setattr(router, "resolve_buyer_subject", buyer)
    async with Database(f"sqlite+aiosqlite:///{tmp_path / 'shared.db'}") as db:
        monkeypatch.setattr(database, "database", db)
        [(_, mode, up)] = split_parts((MIGRATIONS / "347_mcp_oauth_admission.sql.disabled").read_text())
        [(_, reverse, _)] = split_parts((MIGRATIONS / "down/347_mcp_oauth_admission_down.sql").read_text())
        assert mode == reverse == "transaction"
        # Reuse the migration, adapting the identity column and schema for SQLite.
        for statement in up:
            if "CREATE " in statement:
                await db.execute(statement.replace("public.", "").replace("BIGINT GENERATED ALWAYS AS IDENTITY", "INTEGER"))
        yield db


def browser(account=None):
    app = FastAPI()
    app.include_router(router.router)
    client = TestClient(app, base_url=AS)
    client.follow_redirects = False
    if account:
        client.headers["x-test-buyer"] = account
    return client


async def independent_post(client, path, **kwargs):
    # databases 0.7 caches connections in a ContextVar. Use distinct contexts to
    # model real requests with independent connections, including transaction locks.
    return await asyncio.to_thread(contextvars.Context().run, client.post, path, **kwargs)


def register(client):
    response = client.post("/oauth/register", json={"redirect_uris": [REDIRECT]})
    assert response.status_code == 201
    return response.json()["client_id"]


def query(cid):
    return {"response_type": "code", "client_id": cid, "redirect_uri": REDIRECT,
            "code_challenge_method": "S256", "code_challenge": CHALLENGE, "state": "state",
            "scope": "pivota.checkout pivota.account", "resource": RESOURCE}


def render(client, cid):
    page = client.get("/oauth/authorize", params=query(cid))
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store" and page.headers["x-frame-options"] == "DENY"
    cookie = page.headers["set-cookie"]
    assert cookie.startswith(router.CONSENT_COOKIE + "=")
    assert all(flag in cookie for flag in ["Secure", "HttpOnly", "SameSite=lax", "Path=/", "Max-Age=600"])
    assert "Domain=" not in cookie and client.cookies[router.CONSENT_COOKIE] not in page.text
    return {"signed_request": re.search(r'name="signed_request" value="([^"]+)"', page.text)[1],
            "decision": "approve"}


@pytest.mark.parametrize("account", [None, "buyer-a"])
@pytest.mark.parametrize("decision", ["approve", "deny"])
async def test_browser_and_identity_must_match_for_both_decisions(shared, account, decision):
    client = browser(account)
    cid = register(client)
    form = {**render(client, cid), "decision": decision}
    other = browser(account)
    assert other.post(DECISION, data=form).status_code == 400
    render(other, cid)
    assert other.post(DECISION, data=form).status_code == 400
    for switch in ["buyer-b", ""] if account else ["buyer-a"]:
        resp = client.post(DECISION, data=form, headers={"x-test-buyer": switch})
        assert resp.status_code == 400 and "location" not in resp.headers
    for change in ({"decision": ["approve", "deny"]}, {"decision": "other"}, {"scope": "pivota.account"}):
        assert client.post(DECISION, data={**form, **change}).status_code == 400
    assert await shared.fetch_val("SELECT COUNT(*) FROM mcp_oauth_codes") == 0
    keys = str([r["bucket"] for r in await shared.fetch_all("SELECT bucket FROM mcp_oauth_admission")])
    for private in (cid, "buyer-a", client.cookies[router.CONSENT_COOKIE], form["signed_request"]):
        assert private not in keys

    result = client.post(DECISION, data=form)
    assert result.status_code == 302
    fields = parse_qs(urlsplit(result.headers["location"]).query)
    assert fields["state"] == ["state"]
    for again in ["approve", "deny"]:
        replay = client.post(DECISION, data={**form, "decision": again})
        assert replay.status_code == 400 and "location" not in replay.headers
    if decision == "deny":
        assert fields["error"] == ["access_denied"] and router.GUEST_COOKIE_NAME not in client.cookies
        assert await shared.fetch_val("SELECT COUNT(*) FROM mcp_oauth_codes") == 0
        return
    token = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "client_id": cid, "redirect_uri": REDIRECT,
        "code": fields["code"][0], "code_verifier": VERIFIER,
    })
    assert token.status_code == 200
    assert token.json()["scope"] == ("pivota.checkout pivota.account" if account else "pivota.checkout")
    assert (router.GUEST_COOKIE_NAME in client.cookies) == (account is None)


@pytest.mark.parametrize("decisions", [("approve", "approve"), ("approve", "deny"), ("deny", "deny")])
async def test_only_one_instance_can_decide(shared, decisions):
    first, second = browser(), browser()
    form = render(first, register(first))
    second.cookies.update(first.cookies)
    responses = await asyncio.gather(*(
        independent_post(instance, DECISION, data={**form, "decision": decision})
        for instance, decision in zip((first, second), decisions)))
    assert sorted(r.status_code for r in responses) == [302, 400]
    approved = sum("code=" in r.headers.get("location", "") for r in responses)
    assert await shared.fetch_val("SELECT COUNT(*) FROM mcp_oauth_codes") == approved
    assert await shared.fetch_val("SELECT COUNT(*) FROM mcp_oauth_consents") == approved
    assert await shared.fetch_val("SELECT COUNT(*) FROM mcp_oauth_admission WHERE hits = 0") == 0


async def test_new_forms_are_independent_and_expired_records_fail_closed(shared):
    client = browser("buyer-a")
    cid = register(client)
    a, b = render(client, cid), render(client, cid)
    assert a != b
    assert client.post(DECISION, data=a).status_code == 302
    assert client.post(DECISION, data=b).status_code == 302
    expired = render(client, cid)
    await shared.execute("UPDATE mcp_oauth_admission SET expires_at=1 WHERE hits=0")
    assert client.post(DECISION, data=expired).status_code == 400
    assert await shared.fetch_val("SELECT COUNT(*) FROM mcp_oauth_admission WHERE expires_at=1") == 0


async def test_returning_guest_subject_must_be_the_one_shown(shared):
    client = browser()
    cid = register(client)
    assert client.post(DECISION, data=render(client, cid)).status_code == 302
    original = client.cookies[router.GUEST_COOKIE_NAME]
    form = render(client, cid)
    client.cookies.delete(router.GUEST_COOKIE_NAME)
    assert client.post(DECISION, data=form).status_code == 400
    client.cookies.set(router.GUEST_COOKIE_NAME, original, domain="auth.example")
    assert client.post(DECISION, data=form).status_code == 302
    assert client.cookies[router.GUEST_COOKIE_NAME] == original


async def test_mixed_workers_refuse_incompatible_forms_and_default_off_needs_no_table(shared, monkeypatch):
    client = browser()
    cid = register(client)
    new = render(client, cid)
    monkeypatch.delenv(FLAG)
    assert client.post(DECISION, data=new).status_code == 400
    await shared.execute("DROP TABLE mcp_oauth_admission")
    legacy = client.get("/oauth/authorize", params=query(register(client)))
    assert legacy.status_code == 200 and router.CONSENT_COOKIE not in legacy.cookies
    old = {"signed_request": re.search(r'name="signed_request" value="([^"]+)"', legacy.text)[1],
           "decision": "deny"}
    assert client.post(DECISION, data=old).status_code == 302
    monkeypatch.setenv(FLAG, "1")
    with pytest.raises(router.OAuthFlowError):
        router._verify_request(old["signed_request"])
    for resp in (client.post("/oauth/register", json={}), client.get("/oauth/authorize", params=query(cid)),
                 client.post(DECISION, data=new)):
        assert resp.status_code == 503 and resp.json() == {"error": "temporarily_unavailable"}
        assert "location" not in resp.headers and not resp.cookies


@pytest.mark.parametrize("operation", ["save_pending", "consume_pending"])
async def test_storage_errors_do_not_issue_codes_or_disclose_details(shared, monkeypatch, caplog, operation):
    client = browser()
    cid = register(client)
    form = render(client, cid)

    async def missing(*args):
        raise RuntimeError("private-storage-error")

    monkeypatch.setattr(admission, operation, missing)
    resp = (client.post(DECISION, data=form) if operation == "consume_pending"
            else client.get("/oauth/authorize", params=query(cid)))
    assert resp.status_code == 503 and "private-storage-error" not in resp.text + caplog.text
    assert not resp.cookies and "location" not in resp.headers
    assert not await shared.fetch_val("SELECT COUNT(*) FROM mcp_oauth_codes")


@pytest.fixture
def clock(monkeypatch):
    seconds = [86401]

    async def now(_db):
        return seconds[0]

    monkeypatch.setattr(admission, "_now", now)
    return seconds


def edge(source):
    return {"x-forwarded-for": f"192.0.2.123, 198.51.100.{source}, 192.0.2.9"}


def test_deployed_mode_requires_real_store_and_the_issuers_own_trusted_edge(shared, monkeypatch):
    client = browser()
    monkeypatch.setattr(router, "is_deployed", lambda: True)
    monkeypatch.setattr(discovery, "is_deployed", lambda: True)
    monkeypatch.setenv("MCP_OPEN_DISCOVERY_LB_IPS", "192.0.2.9")
    client.headers.update(edge(1))
    body = {"redirect_uris": [REDIRECT]}
    monkeypatch.setattr(database, "IS_POSTGRES", True)
    assert client.post("/oauth/register", json=body).status_code == 503
    monkeypatch.setenv("MCP_OAUTH_AS_LB_IPS", "192.0.2.9")
    for chain in ["", "192.0.2.9", "198.51.100.2, 192.0.2.8"]:
        assert client.post("/oauth/register", json=body, headers={"x-forwarded-for": chain}).status_code == 503
    assert client.post("/oauth/register", json=body).status_code == 201
    monkeypatch.setattr(database, "IS_POSTGRES", False)
    assert client.post("/oauth/register", json=body).status_code == 503
    monkeypatch.setattr(database, "IS_POSTGRES", True)
    monkeypatch.setenv("MCP_OAUTH_AS_STORE", "memory")
    assert client.post("/oauth/register", json=body).status_code == 503


async def test_registration_shares_minute_and_day_limits_but_isolates_addresses(shared, clock, monkeypatch):
    monkeypatch.setitem(core.ADMISSION_LIMITS, "register", ((60, 3, 2, None), (86400, 5, 3, None)))
    client, other = browser(), browser()
    client.headers.update(edge(1))
    other.headers.update(edge(1))
    body = {"redirect_uris": [REDIRECT]}
    assert client.post("/oauth/register", content="invalid").status_code == 400
    register(client)
    denied = other.post("/oauth/register", json=body)
    assert denied.status_code == 429 and denied.headers["retry-after"] == "59"
    assert denied.headers["cache-control"] == "no-store" and denied.json() == {"error": "rate_limited"}
    assert client.post("/oauth/register", json=body, headers=edge(2)).status_code == 201
    assert other.post("/oauth/register", json=body, headers=edge(3)).status_code == 429
    clock[0] += 60
    register(other)
    daily = client.post("/oauth/register", json=body)
    assert daily.status_code == 429 and daily.headers["retry-after"] == str(86400 - 61)
    assert await shared.fetch_val("SELECT COUNT(*) FROM mcp_oauth_clients") == 3
    assert "198.51.100." not in str([r["bucket"] for r in await shared.fetch_all("SELECT bucket FROM mcp_oauth_admission")])
    clock[0] += 86400
    register(client)


async def test_authorize_and_decision_limits_are_independent_and_precede_side_effects(shared, clock, monkeypatch):
    monkeypatch.setitem(core.ADMISSION_LIMITS, "authorize", ((60, 5, 2, 1),))
    monkeypatch.setitem(core.ADMISSION_LIMITS, "decision", ((60, 5, 1, None),))
    client, other = browser("buyer-a"), browser("buyer-b")
    client.headers.update(edge(1))
    other.headers.update(edge(2))
    first, second = register(client), register(client)
    a = render(client, first)
    assert client.get("/oauth/authorize", params=query(first)).status_code == 429
    b = render(client, second)  # A client-specific refusal didn't consume the origin's last slot.
    assert client.get("/oauth/authorize", params=query("unknown")).status_code == 429
    render(other, first)
    assert client.post(DECISION, data=a).status_code == 302
    limited = client.post(DECISION, data=b)
    assert limited.status_code == 429 and limited.headers["retry-after"] == "59"
    assert "location" not in limited.headers
    assert await shared.fetch_val("SELECT COUNT(*) FROM mcp_oauth_codes") == 1
    clock[0] += 60
    assert client.post(DECISION, data=b).status_code == 302


async def test_shared_atomic_registration_limit(shared, clock, monkeypatch):
    monkeypatch.setitem(core.ADMISSION_LIMITS, "register", ((60, 2, 1, None),))
    replies = await asyncio.gather(*(
        independent_post(browser(), "/oauth/register", json={"redirect_uris": [REDIRECT]}) for _ in range(2)))
    assert sorted(r.status_code for r in replies) == [201, 429]
    assert await shared.fetch_val("SELECT COUNT(*) FROM mcp_oauth_clients") == 1
    assert await shared.fetch_val("SELECT SUM(hits) FROM mcp_oauth_admission") == 2


@pytest.mark.parametrize("dedicated", [False, True])
def test_registered_purchase_and_discovery_still_require_the_original_account(shared, monkeypatch, dedicated):
    client = browser()
    if dedicated:
        # Discovery's own registry stays separate. Only consent uses the shared SQL table in this fixture.
        monkeypatch.setenv("MCP_OAUTH_AS_STORE", "memory")
        monkeypatch.setattr(router, "_MEMORY_STORE", router.InMemoryStore())
        monkeypatch.setattr(discovery, "admission", discovery.RegistrationAdmission())
        resource = "https://gateway.example/discovery/mcp"
        monkeypatch.setenv("MCP_OPEN_DISCOVERY_ENABLED", "1")
        monkeypatch.setenv("MCP_OPEN_DISCOVERY_RESOURCE", resource)
        cid = client.post("/oauth/discovery/register", json={"redirect_uris": [REDIRECT]}).json()["client_id"]
        params = {**query(cid), "scope": "pivota.discovery", "resource": resource}
    else:
        cid = register(client)
        monkeypatch.setenv("MCP_PURCHASE_OAUTH_ENABLED", "1")
        monkeypatch.setenv("MCP_PURCHASE_CLIENT_ID", cid)
        params = {**query(cid), "scope": "pivota.checkout"}
    monkeypatch.delenv("MCP_OAUTH_AS_LOGIN_URL", raising=False)
    assert client.get("/oauth/authorize", params=params).status_code == 401
    client.headers["x-test-buyer"] = "buyer-a"
    page = client.get("/oauth/authorize", params=params)
    assert page.status_code == 200
    form = {"signed_request": re.search(r'name="signed_request" value="([^"]+)"', page.text)[1],
            "decision": "approve"}
    assert client.post(DECISION, data=form, headers={"x-test-buyer": "buyer-b"}).status_code == 400
    assert client.post(DECISION, data=form, headers={"x-test-buyer": ""}).status_code == 401
    result = client.post(DECISION, data=form)
    assert result.status_code == 302 and "code=" in result.headers["location"]
    assert client.post(DECISION, data=form).status_code == 400

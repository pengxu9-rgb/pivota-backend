"""routes/agent_sandbox.py: the developer portal's sandbox routes (design rev 2.3, 4.1 [R] Production, 4.2, 5).

The sandbox is a fake behind the real client (httpx.MockTransport, a local signing key whose public half verifies
every request with contract.verify). Production's link table is an in-memory stand-in with record_link's
outcomes; tests/test_agent_sandbox_links_postgres.py runs the real SQL and the concurrency cases on Postgres."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Dict, List

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI

from db import sandbox_agent_links as real_links
from routes import agent_sandbox as routes
from services import sandbox_provision_client as sp
from services import sandbox_provision_contract as c
from utils.auth import get_current_user

NOW = 1_800_000_000
PRIV = ec.generate_private_key(ec.SECP256R1())
PUBLIC_KEYS = c.load_public_keys([PRIV.public_key().public_bytes(
    serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")])
APP = "agent_portal_app_1"
OTHER_APP = "agent_portal_app_2"
SANDBOX_AGENT = "agent_00000000000000a1"
KEY = "ak_test_" + "cd" * 32
PREFIX = KEY[:12]


def owner(user_id: Any = "42", agent_id: str = APP) -> Dict[str, Any]:
    return {"sub": "ident-1", "email": "dev@example.com", "role": "agent", "membership_type": "agent",
            "agent_id": agent_id, "user_id": user_id}


class FakeSandbox:
    """Verifies every request like the sandbox does, then answers from `answers[op]` (status, body) or a default."""

    def __init__(self):
        self.calls: List[Dict[str, Any]] = []
        self.answers: Dict[str, Any] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.rsplit("/", 1)[1]
        token = request.headers["authorization"][len(c.BEARER):]
        verified = c.verify(token, body=request.content, op=op, public_keys=PUBLIC_KEYS, now=NOW)
        body = json.loads(request.content)
        self.calls.append({"op": op, "sub": verified.sub, "body": body})
        status, answer = self.answers.get(op) or self.default(op, body)
        return httpx.Response(status, json=answer)

    @staticmethod
    def default(op, body):
        return {
            "agent.create": (200, {"result": "created", "agent_id": SANDBOX_AGENT, "key": KEY, "key_id": 1,
                                   "prefix": PREFIX}),
            "key.create": (200, {"result": "created", "key": KEY, "key_id": 2, "prefix": PREFIX}),
            "key.list": (200, {"keys": [{"key_id": 1, "prefix": PREFIX, "status": "active",
                                         "created_at": "2026-12-11T00:00:00Z", "last_used": None}]}),
            "key.revoke": (200, {"result": "revoked"}),
            "issuer.put": (200, {"result": "registered", "issuer_id": 7}),
            "issuer.delete": (200, {"result": "removed"}),
            "readiness.get": (200, {"issuer_registered": True, "test_purchase_completed": False}),
        }[op]


class FakeLinks:
    """The links module's interface over a list; record_link keeps the real function's outcomes and order."""

    INSERTED, APP_ALREADY_LINKED = real_links.INSERTED, real_links.APP_ALREADY_LINKED
    LIMIT_REACHED, SANDBOX_AGENT_TAKEN = real_links.LIMIT_REACHED, real_links.SANDBOX_AGENT_TAKEN

    def __init__(self):
        self.rows: List[Dict[str, Any]] = []
        self.calls: List[Any] = []

    async def active_link_for_app(self, prod_agent_id, *, db=None):
        self.calls.append(("active_link_for_app", prod_agent_id))
        return next((dict(r) for r in self.rows if r["prod_agent_id"] == prod_agent_id), None)

    async def count_active_links(self, user_id, *, db=None):
        self.calls.append(("count_active_links", user_id))
        return sum(1 for r in self.rows if r["user_id"] == user_id)

    async def record_link(self, prod_agent_id, user_id, sandbox_agent_id, *, db=None):
        self.calls.append(("record_link", prod_agent_id, user_id, sandbox_agent_id))
        existing = await self.active_link_for_app(prod_agent_id)
        if existing:
            return real_links.LinkOutcome(real_links.APP_ALREADY_LINKED, existing)
        if any(r["sandbox_agent_id"] == sandbox_agent_id for r in self.rows):
            return real_links.LinkOutcome(real_links.SANDBOX_AGENT_TAKEN, None)
        if await self.count_active_links(user_id) >= c.MAX_AGENTS_PER_OWNER:
            return real_links.LinkOutcome(real_links.LIMIT_REACHED, None)
        row = {"id": len(self.rows) + 1, "prod_agent_id": prod_agent_id, "user_id": user_id,
               "sandbox_agent_id": sandbox_agent_id, "status": "active"}
        self.rows.append(row)
        return real_links.LinkOutcome(real_links.INSERTED, dict(row))

    def link(self, prod_agent_id=APP, user_id=42, sandbox_agent_id=SANDBOX_AGENT):
        self.rows.append({"id": len(self.rows) + 1, "prod_agent_id": prod_agent_id, "user_id": user_id,
                          "sandbox_agent_id": sandbox_agent_id, "status": "active"})


class FakeDatabase:
    def __init__(self):
        self.queries: List[Any] = []

    async def fetch_val(self, query, values=None, **_):
        self.queries.append((query, values))
        return "My  App\x00 name"

    async def _boom(self, query=None, *a, **kw):
        raise AssertionError("unexpected query: %s" % query)

    fetch_one = fetch_all = execute = execute_many = _boom


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv(sp.ENABLED_ENV, "true")
    sandbox, links, db = FakeSandbox(), FakeLinks(), FakeDatabase()
    built = []

    def make_client():
        built.append(1)
        return sp.SandboxProvisionClient(
            base_url="https://sandbox.example.test", signer=lambda d: PRIV.sign(d, ec.ECDSA(hashes.SHA256())),
            kid="1", transport=httpx.MockTransport(sandbox), clock=lambda: NOW)

    monkeypatch.setattr(routes, "_client", make_client)
    # A fresh per-user limiter for each test (the module's own is process-wide).
    monkeypatch.setattr(routes, "_rate", routes.PerUserSlidingWindow(
        limit=routes.RATE_LIMIT_PER_MINUTE, window_seconds=routes.RATE_WINDOW_SECONDS,
        max_users=routes.RATE_MAX_TRACKED_USERS))
    monkeypatch.setattr(routes, "links", links)
    monkeypatch.setattr(routes, "database", db)
    user = {"value": owner()}
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user] = lambda: user["value"]

    class Env:
        pass

    e = Env()
    e.sandbox, e.links, e.db, e.user, e.built = sandbox, links, db, user, built
    e.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://portal.test")
    yield e


BASE = "/agents/me/sandbox/" + APP
ROUTES = [
    ("GET", BASE, None),
    ("POST", BASE + "/setup", None),
    ("GET", BASE + "/keys", None),
    ("POST", BASE + "/keys", {}),
    ("DELETE", BASE + "/keys/1", None),
    ("PUT", BASE + "/issuers", {"issuer": "https://idp.example", "jwks_uri": "https://idp.example/j", "audience": "a"}),
    ("DELETE", BASE + "/issuers/7", None),
    ("GET", BASE + "/readiness", None),
]


async def send(e, method, path, body=None, **kw):
    return await e.http.request(method, path, json=body, **kw) if body is not None else \
        await e.http.request(method, path, **kw)


def test_the_route_list_is_exactly_the_eight_routes():
    got = sorted((sorted(r.methods)[0], r.path) for r in routes.router.routes)
    assert got == sorted((m, p.replace(APP, "{prod_agent_id}").replace("/1", "/{key_id}").replace(
        "/issuers/7", "/issuers/{issuer_id}")) for m, p, _ in ROUTES)


# --- dark -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("value", [None, "", "false", "True", "1", " true"])
@pytest.mark.parametrize("method,path,body", ROUTES)
async def test_dark_every_route_is_a_plain_404_before_anything(env, monkeypatch, value, method, path, body):
    if value is None:
        monkeypatch.delenv(sp.ENABLED_ENV, raising=False)
    else:
        monkeypatch.setenv(sp.ENABLED_ENV, value)
    resp = await send(env, method, path, body)
    assert (resp.status_code, resp.json()) == (404, {"detail": "Not Found"})
    assert not env.links.calls and not env.db.queries and not env.sandbox.calls and not env.built


@pytest.mark.parametrize("method,path,body", ROUTES)
async def test_dark_beats_the_login_check_and_a_malformed_body(monkeypatch, method, path, body):
    """No dependency override here: the real get_current_user would refuse a missing token with 403/401."""
    monkeypatch.delenv(sp.ENABLED_ENV, raising=False)
    app = FastAPI()
    app.include_router(routes.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://portal.test") as http:
        for kwargs in ({}, {"content": b"{not json", "headers": {"content-type": "application/json"}}):
            resp = await http.request(method, path, **kwargs)
            assert (resp.status_code, resp.json()) == (404, {"detail": "Not Found"})


# --- who --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("user", [
    owner(agent_id=OTHER_APP),  # another app's owner
    {"sub": "u-adm", "email": "a@example.com", "role": "admin", "membership_type": "employee", "user_id": "1"},
    {"sub": "u-emp", "email": "e@example.com", "role": "employee", "membership_type": "employee", "user_id": "1"},
    {"sub": "u-m", "email": "m@example.com", "role": "merchant", "merchant_id": APP, "user_id": "1"},
    {"sub": "u-e", "email": "dev@example.com", "role": "agent", "user_id": "42"},  # claim-less agent token
])
@pytest.mark.parametrize("method,path,body", ROUTES)
async def test_only_the_apps_own_portal_user_passes(env, user, method, path, body):
    env.links.link()
    env.user["value"] = user
    resp = await send(env, method, path, body)
    assert resp.status_code == 403
    assert not env.links.calls and not env.db.queries and not env.sandbox.calls


@pytest.mark.parametrize("method,path,body", [r for r in ROUTES if r[2] is not None])
async def test_a_foreign_caller_with_a_malformed_body_is_refused_before_the_body_is_read(env, method, path, body):
    env.user["value"] = owner(agent_id=OTHER_APP)
    resp = await env.http.request(method, path, content=b"{not json" + b" " * (c.MAX_BODY_BYTES + 1),
                                  headers={"content-type": "application/json"})
    assert resp.status_code == 403


async def test_an_app_id_longer_than_313_allows_is_never_looked_up(env):
    long_app = "a" * 51
    env.user["value"] = owner(agent_id=long_app)
    resp = await send(env, "POST", "/agents/me/sandbox/%s/setup" % long_app)
    assert (resp.status_code, resp.json()) == (404, {"detail": {"error": "not_set_up"}})
    assert not env.links.calls and not env.sandbox.calls


@pytest.mark.parametrize("user_id", [None, "", "0", "-1", "abc", "042", "2147483648", "1e3", True, 4.2,
                                     "ident-1"])
async def test_a_login_without_a_portal_user_id_is_refused(env, user_id):
    env.user["value"] = owner(user_id=user_id)
    resp = await send(env, "POST", BASE + "/setup")
    assert (resp.status_code, resp.json()) == (401, {"detail": {"error": "log_in_again"}})
    assert not env.links.calls and not env.sandbox.calls


async def test_an_integer_user_id_claim_is_accepted(env):
    env.user["value"] = owner(user_id=42)
    assert (await send(env, "POST", BASE + "/setup")).status_code == 200
    assert env.sandbox.calls[0]["sub"] == "u:42"


@pytest.mark.parametrize("method,path,body", [r for r in ROUTES if r[1] != BASE + "/setup"])
async def test_a_link_another_portal_user_made_is_refused(env, method, path, body):
    env.links.link(user_id=99)
    resp = await send(env, method, path, body)
    assert (resp.status_code, resp.json()) == (403, {"detail": {"error": "not_link_owner"}})
    assert not env.sandbox.calls


async def test_setup_on_a_link_another_portal_user_made_is_refused(env):
    env.links.link(user_id=99)
    resp = await send(env, "POST", BASE + "/setup")
    assert (resp.status_code, resp.json()) == (403, {"detail": {"error": "not_link_owner"}})
    assert not env.sandbox.calls


# --- setup ------------------------------------------------------------------------------------------------


async def test_first_setup_passes_the_key_through_once_and_records_ids_only(env, caplog):
    caplog.set_level(logging.DEBUG)
    resp = await send(env, "POST", BASE + "/setup")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    assert resp.json() == {"result": "created", "sandbox_agent_id": SANDBOX_AGENT, "key_id": 1, "key": KEY,
                           "prefix": PREFIX}
    (call,) = env.sandbox.calls
    expected_key = "app:" + hashlib.sha256(APP.encode()).hexdigest()[:40]
    assert call == {"op": "agent.create", "sub": "u:42", "body": {"name": "My App name", "idempotency_key": expected_key}}
    assert c.IDEMPOTENCY_KEY_RE.match(expected_key)
    assert env.links.rows == [{"id": 1, "prod_agent_id": APP, "user_id": 42, "sandbox_agent_id": SANDBOX_AGENT,
                               "status": "active"}]
    # Production keeps no key, hash or prefix: not in any write, read, or log line.
    secrets_ = [KEY, PREFIX, hashlib.sha256(KEY.encode()).hexdigest()]
    stored = repr(env.links.calls) + repr(env.links.rows) + repr(env.db.queries)
    logged = "\n".join(r.getMessage() + repr(r.args) for r in caplog.records)
    for s in secrets_:
        assert s not in stored and s not in logged

    again = await send(env, "POST", BASE + "/setup")
    assert again.json() == {"result": "already_set_up", "sandbox_agent_id": SANDBOX_AGENT, "key_id": None,
                            "key": None, "prefix": None}
    assert len(env.sandbox.calls) == 1  # a linked app makes no sandbox call
    status = await send(env, "GET", BASE)
    assert status.json() == {"set_up": True, "sandbox_agent_id": SANDBOX_AGENT}


async def test_setup_after_a_lost_answer_is_already_done_without_a_key(env):
    env.sandbox.answers["agent.create"] = (200, {"result": "already_done", "agent_id": SANDBOX_AGENT, "key_id": 1})
    resp = await send(env, "POST", BASE + "/setup")
    assert resp.status_code == 200
    assert resp.json() == {"result": "already_done", "sandbox_agent_id": SANDBOX_AGENT, "key_id": 1, "key": None,
                           "prefix": None}
    assert env.links.rows[0]["sandbox_agent_id"] == SANDBOX_AGENT


async def test_setup_when_the_app_name_is_empty_uses_the_app_id(env, monkeypatch):
    async def none(*_a, **_k):
        return None

    monkeypatch.setattr(env.db, "fetch_val", none)
    await send(env, "POST", BASE + "/setup")
    assert env.sandbox.calls[0]["body"]["name"] == APP


async def test_a_user_at_three_links_makes_no_sandbox_call(env):
    for i in range(3):
        env.links.link(prod_agent_id="app_%d" % i, sandbox_agent_id="agent_%016x" % (i + 100))
    resp = await send(env, "POST", BASE + "/setup")
    assert (resp.status_code, resp.json()) == (409, {"detail": {"error": "too_many_agents"}})
    assert not env.sandbox.calls and len(env.links.rows) == 3


async def test_the_locked_count_still_refuses_and_names_no_key(env, monkeypatch, caplog):
    """A concurrent visit filled the third slot between the pre-check and the transaction."""
    async def at_limit(prod_agent_id, user_id, sandbox_agent_id, *, db=None):
        return real_links.LinkOutcome(real_links.LIMIT_REACHED, None)

    monkeypatch.setattr(env.links, "record_link", at_limit)
    caplog.set_level(logging.DEBUG)
    resp = await send(env, "POST", BASE + "/setup")
    assert (resp.status_code, resp.json()) == (409, {"detail": {"error": "too_many_agents"}})
    assert KEY not in resp.text
    assert any(SANDBOX_AGENT in r.getMessage() for r in caplog.records)  # the unlinked agent is named, by id


async def test_a_concurrent_visit_that_linked_the_same_agent_still_gets_its_key(env, monkeypatch):
    async def linked_meanwhile(prod_agent_id, user_id, sandbox_agent_id, *, db=None):
        return real_links.LinkOutcome(real_links.APP_ALREADY_LINKED, {
            "prod_agent_id": APP, "user_id": 42, "sandbox_agent_id": sandbox_agent_id})

    monkeypatch.setattr(env.links, "record_link", linked_meanwhile)
    resp = await send(env, "POST", BASE + "/setup")
    assert resp.json()["key"] == KEY and resp.json()["result"] == "created"


async def test_an_app_linked_meanwhile_to_another_agent_gets_no_key(env, monkeypatch):
    async def linked_other(prod_agent_id, user_id, sandbox_agent_id, *, db=None):
        return real_links.LinkOutcome(real_links.APP_ALREADY_LINKED, {
            "prod_agent_id": APP, "user_id": 42, "sandbox_agent_id": "agent_ffffffffffffffff"})

    monkeypatch.setattr(env.links, "record_link", linked_other)
    resp = await send(env, "POST", BASE + "/setup")
    assert resp.json() == {"result": "already_set_up", "sandbox_agent_id": "agent_ffffffffffffffff",
                           "key_id": None, "key": None, "prefix": None}


async def test_an_app_linked_meanwhile_by_another_user_is_refused(env, monkeypatch):
    async def linked_by_other(prod_agent_id, user_id, sandbox_agent_id, *, db=None):
        return real_links.LinkOutcome(real_links.APP_ALREADY_LINKED, {
            "prod_agent_id": APP, "user_id": 7, "sandbox_agent_id": sandbox_agent_id})

    monkeypatch.setattr(env.links, "record_link", linked_by_other)
    resp = await send(env, "POST", BASE + "/setup")
    assert (resp.status_code, resp.json()) == (403, {"detail": {"error": "not_link_owner"}})


@pytest.mark.parametrize("outcome,code", [(real_links.SANDBOX_AGENT_TAKEN, "sandbox_agent_taken"),
                                          (real_links.APP_ALREADY_LINKED, "setup_conflict")])
async def test_other_record_outcomes_refuse_without_a_key(env, monkeypatch, outcome, code):
    async def record(*_a, **_k):
        return real_links.LinkOutcome(outcome, None)

    monkeypatch.setattr(env.links, "record_link", record)
    resp = await send(env, "POST", BASE + "/setup")
    assert (resp.status_code, resp.json()) == (409, {"detail": {"error": code}})


async def test_a_sandbox_failure_during_setup_records_nothing(env):
    env.sandbox.answers["agent.create"] = (503, {})
    resp = await send(env, "POST", BASE + "/setup")
    assert (resp.status_code, resp.json()) == (503, {"detail": {"error": "sandbox_unavailable"}})
    assert not env.links.rows and not any(call[0] == "record_link" for call in env.links.calls)


# --- the other routes -------------------------------------------------------------------------------------


@pytest.mark.parametrize("method,path,body", [r for r in ROUTES if r[1] not in (BASE, BASE + "/setup")])
async def test_without_a_link_every_sandbox_route_is_not_set_up(env, method, path, body):
    resp = await send(env, method, path, body)
    assert (resp.status_code, resp.json()) == (404, {"detail": {"error": "not_set_up"}})
    assert not env.sandbox.calls


async def test_get_setup_without_a_link(env):
    resp = await send(env, "GET", BASE)
    assert resp.json() == {"set_up": False, "sandbox_agent_id": None}


async def test_the_sandbox_agent_comes_from_the_link_never_the_client(env):
    env.links.link()
    resp = await send(env, "POST", BASE + "/keys", {"agent_id": "agent_ffffffffffffffff"})
    assert (resp.status_code, resp.json()) == (422, {"detail": {"error": "invalid_request"}})
    resp = await send(env, "PUT", BASE + "/issuers", {"agent_id": "agent_ffffffffffffffff", "issuer": "i",
                                                      "jwks_uri": "j", "audience": "a"})
    assert resp.status_code == 422
    assert not env.sandbox.calls
    await send(env, "GET", BASE + "/keys?agent_id=agent_ffffffffffffffff")
    assert env.sandbox.calls[0]["body"] == {"agent_id": SANDBOX_AGENT}


async def test_key_create_passes_the_key_once_with_no_store(env):
    env.links.link()
    resp = await send(env, "POST", BASE + "/keys", {"idempotency_key": "click:0001"})
    assert resp.headers["cache-control"] == "no-store"
    assert resp.json() == {"result": "created", "sandbox_agent_id": SANDBOX_AGENT, "key_id": 2, "key": KEY,
                           "prefix": PREFIX}
    assert env.sandbox.calls[-1]["body"] == {"agent_id": SANDBOX_AGENT, "idempotency_key": "click:0001"}
    env.sandbox.answers["key.create"] = (200, {"result": "already_done", "key_id": 2})
    resp = await send(env, "POST", BASE + "/keys", {"idempotency_key": "click:0001"})
    assert resp.json() == {"result": "already_done", "sandbox_agent_id": SANDBOX_AGENT, "key_id": 2, "key": None,
                           "prefix": None}


async def test_key_create_without_a_key_from_the_portal_mints_a_fresh_one(env):
    env.links.link()
    await send(env, "POST", BASE + "/keys")
    await send(env, "POST", BASE + "/keys", {})
    keys = [call["body"]["idempotency_key"] for call in env.sandbox.calls]
    assert len(set(keys)) == 2 and all(c.IDEMPOTENCY_KEY_RE.match(k) for k in keys)


@pytest.mark.parametrize("body", [{"idempotency_key": "short"}, {"idempotency_key": "has space1"},
                                  {"idempotency_key": 12345678}, {"idempotency_key": "x" * 65}, [], "x"])
async def test_a_bad_key_create_body_is_invalid_request(env, body):
    env.links.link()
    resp = await send(env, "POST", BASE + "/keys", body)
    assert (resp.status_code, resp.json()) == (422, {"detail": {"error": "invalid_request"}})
    assert not env.sandbox.calls


async def test_an_oversized_body_is_refused_before_the_sandbox(env):
    env.links.link()
    resp = await env.http.request("PUT", BASE + "/issuers", content=b"{" + b" " * c.MAX_BODY_BYTES + b"}")
    assert (resp.status_code, resp.json()) == (413, {"detail": {"error": "too_large"}})


async def test_list_revoke_issuers_and_readiness(env):
    env.links.link()
    resp = await send(env, "GET", BASE + "/keys")
    assert resp.json() == {"keys": [{"key_id": 1, "prefix": PREFIX, "status": "active",
                                     "created_at": "2026-12-11T00:00:00Z", "last_used": None}], "max_active_keys": 2}
    assert (await send(env, "DELETE", BASE + "/keys/1")).json() == {"result": "revoked", "key_id": 1}
    put = await send(env, "PUT", BASE + "/issuers", {"issuer": "https://idp.example",
                                                     "jwks_uri": "https://idp.example/j", "audience": "a",
                                                     "algs": ["ES256"]})
    assert put.json() == {"result": "registered", "issuer_id": 7}
    assert (await send(env, "DELETE", BASE + "/issuers/7")).json() == {"result": "removed"}
    ready = await send(env, "GET", BASE + "/readiness")
    assert ready.json() == {"issuer_registered": True, "test_purchase_completed": False}
    assert [(x["op"], x["body"]) for x in env.sandbox.calls] == [
        ("key.list", {"agent_id": SANDBOX_AGENT}),
        ("key.revoke", {"agent_id": SANDBOX_AGENT, "key_id": 1}),
        ("issuer.put", {"agent_id": SANDBOX_AGENT, "issuer": "https://idp.example", "jwks_uri": "https://idp.example/j",
                        "audience": "a", "algs": ["ES256"]}),
        ("issuer.delete", {"agent_id": SANDBOX_AGENT, "issuer_id": 7}),
        ("readiness.get", {"agent_id": SANDBOX_AGENT}),
    ]
    assert all(x["sub"] == "u:42" for x in env.sandbox.calls)


@pytest.mark.parametrize("path", [BASE + "/keys/0", BASE + "/keys/-1", BASE + "/keys/abc",
                                  BASE + "/issuers/0", BASE + "/keys/" + str(2**63),
                                  BASE + "/keys/" + str(2**31)])
async def test_ids_in_the_path_must_be_positive_integers(env, path):
    env.links.link()
    resp = await send(env, "DELETE", path)
    assert resp.status_code == 422 and not env.sandbox.calls


@pytest.mark.parametrize("status,answer,portal_status,code", [
    (409, {"error": "too_many_keys"}, 409, "too_many_keys"),
    (409, {"error": "idempotency_key_reused"}, 409, "idempotency_key_reused"),
    (429, {"error": "slow_down"}, 429, "slow_down"),
    (422, {"error": "invalid_request"}, 422, "invalid_request"),
    (413, {"error": "too_large"}, 413, "too_large"),
    (403, {"error": "not_owner"}, 403, "not_owner"),
    (404, {"detail": "Not Found"}, 503, "sandbox_unavailable"),
    (500, {}, 503, "sandbox_unavailable"),
    (503, {}, 503, "sandbox_unavailable"),
    (401, {"error": "unauthorized"}, 502, "sandbox_error"),
    (409, {"error": "replayed"}, 502, "sandbox_error"),
    (409, {"error": "issuer_taken"}, 409, "issuer_taken"),
    (404, {"error": "key_not_found"}, 404, "key_not_found"),
    (404, {"error": "issuer_not_found"}, 404, "issuer_not_found"),
    (404, {"error": "agent_not_found"}, 502, "sandbox_error"),
    (422, {"error": "invalid_jwks_uri"}, 422, "invalid_jwks_uri"),
    (422, {"error": "jwks_unreachable"}, 422, "jwks_unreachable"),
    (422, {"error": "invalid_JWKS"}, 422, "invalid_request"),
    (400, {"error": "bad_request"}, 502, "sandbox_error"),
    (200, {"result": "created"}, 502, "sandbox_error"),
])
async def test_sandbox_refusals_map_to_portal_answers(env, status, answer, portal_status, code):
    env.links.link()
    env.sandbox.answers["key.create"] = (status, answer)
    resp = await send(env, "POST", BASE + "/keys", {})
    assert (resp.status_code, resp.json()) == (portal_status, {"detail": {"error": code}})
    assert KEY not in resp.text


async def test_too_many_agents_from_the_sandbox_is_passed_on(env):
    env.sandbox.answers["agent.create"] = (409, {"error": "too_many_agents"})
    resp = await send(env, "POST", BASE + "/setup")
    assert (resp.status_code, resp.json()) == (409, {"detail": {"error": "too_many_agents"}})
    assert not env.links.rows


async def test_production_not_configured_is_sandbox_unavailable(env, monkeypatch):
    monkeypatch.setattr(routes, "_client", lambda: sp.client_from_env({}))
    env.links.link()
    resp = await send(env, "GET", BASE + "/readiness")
    assert (resp.status_code, resp.json()) == (503, {"detail": {"error": "sandbox_unavailable"}})


def test_the_router_is_mounted_and_no_earlier_route_shadows_it():
    import main
    from starlette.routing import Match

    for method, path, _ in ROUTES:
        scope = {"type": "http", "method": method, "path": path, "root_path": "", "query_string": b"",
                 "headers": []}
        first = next(r for r in main.app.router.routes if r.matches(scope)[0] == Match.FULL)
        assert first.endpoint.__module__ == "routes.agent_sandbox", (method, path, first.path)



# --- the per-user rate limit (per instance) -------------------------------------------------------------------

#: The routes that call the sandbox, each with a body that passes production's checks.
SANDBOX_CALLING = [r for r in ROUTES if r[1] != BASE]


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _limit(monkeypatch, limit=3, clock=None):
    limiter = routes.PerUserSlidingWindow(limit=limit, window_seconds=routes.RATE_WINDOW_SECONDS, max_users=100,
                                          clock=clock or Clock())
    monkeypatch.setattr(routes, "_rate", limiter)
    return limiter


def test_the_limit_is_the_sandboxs_thirty_a_minute_per_user():
    assert routes.RATE_LIMIT_PER_MINUTE == c.MAX_REQUESTS_PER_MINUTE == 30
    assert routes.RATE_WINDOW_SECONDS == 60.0
    assert (routes._rate.limit, routes._rate.window) == (30, 60.0)


@pytest.mark.parametrize("method,path,body", SANDBOX_CALLING)
async def test_over_the_limit_neither_kms_nor_the_sandbox_is_called(env, monkeypatch, method, path, body):
    """The limit is charged before the client is built: no signer is made, nothing is signed, nothing is sent."""
    if not path.endswith("/setup"):
        env.links.link()
    _limit(monkeypatch, limit=1)
    signed = []
    real_make = routes._client

    def counting_client():
        cl = real_make()
        real_signer = cl._signer
        cl._signer = lambda data: signed.append(1) or real_signer(data)
        return cl

    monkeypatch.setattr(routes, "_client", counting_client)
    first = await send(env, method, path, body)
    assert first.status_code == 200, first.text
    calls, built, n_signed = len(env.sandbox.calls), len(env.built), len(signed)
    assert calls == 1 and n_signed == 1
    if path.endswith("/setup"):
        env.links.rows.clear()  # set up again: it must reach the limit, not the "already set up" answer
    second = await send(env, method, path, body)
    assert second.status_code == 429
    assert second.json() == {"detail": {"error": "slow_down"}}
    assert second.headers["retry-after"] == "60"
    assert len(env.sandbox.calls) == calls and len(env.built) == built and len(signed) == n_signed


async def test_the_limit_is_per_user(env, monkeypatch):
    env.links.link()
    env.links.link(prod_agent_id=OTHER_APP, user_id=43, sandbox_agent_id="agent_00000000000000b2")
    _limit(monkeypatch, limit=2)
    for _ in range(2):
        assert (await send(env, "GET", BASE + "/keys")).status_code == 200
    assert (await send(env, "GET", BASE + "/keys")).status_code == 429
    env.user["value"] = owner(user_id=43, agent_id=OTHER_APP)
    assert (await send(env, "GET", "/agents/me/sandbox/%s/keys" % OTHER_APP)).status_code == 200


async def test_a_refusal_before_the_limit_is_not_charged(env, monkeypatch):
    """Dark, logged-out, another user's app, not set up: refused before the limit, so they spend nothing."""
    limiter = _limit(monkeypatch, limit=1)
    assert (await send(env, "GET", BASE + "/keys")).status_code == 404  # not set up
    env.links.link()
    env.user["value"] = owner(agent_id=OTHER_APP)
    assert (await send(env, "GET", BASE + "/keys")).status_code == 403
    env.user["value"] = owner()
    assert (await send(env, "GET", BASE + "/keys")).status_code == 200
    assert limiter.hit(42) is not None  # that one request was the user's only counted one


async def test_the_status_route_reads_production_only_and_is_not_limited(env, monkeypatch):
    env.links.link()
    _limit(monkeypatch, limit=1)
    for _ in range(3):
        assert (await send(env, "GET", BASE)).status_code == 200
    assert (await send(env, "GET", BASE + "/keys")).status_code == 200


async def test_the_window_slides(env, monkeypatch):
    env.links.link()
    clock = Clock()
    _limit(monkeypatch, limit=2, clock=clock)
    assert (await send(env, "GET", BASE + "/keys")).status_code == 200
    clock.now += 30
    assert (await send(env, "GET", BASE + "/keys")).status_code == 200
    refused = await send(env, "GET", BASE + "/keys")
    assert refused.status_code == 429 and refused.headers["retry-after"] == "30"
    clock.now += 28.5
    again = await send(env, "GET", BASE + "/keys")
    assert again.status_code == 429 and again.headers["retry-after"] == "2"  # 1.5 s, rounded up
    clock.now = 1059.75
    again = await send(env, "GET", BASE + "/keys")
    assert again.status_code == 429 and again.headers["retry-after"] == "1"  # 0.25 s: never "0"
    clock.now = 1060.0  # the first request (at 1000.0) is now exactly a window old
    assert (await send(env, "GET", BASE + "/keys")).status_code == 200


def test_the_limiter_counts_only_allowed_requests_and_says_how_long_to_wait():
    clock = Clock()
    lim = routes.PerUserSlidingWindow(limit=2, window_seconds=60.0, max_users=10, clock=clock)
    assert lim.hit(1) is None
    clock.now += 10
    assert lim.hit(1) is None
    clock.now += 5
    assert lim.hit(1) == pytest.approx(45.0)
    clock.now += 44
    assert lim.hit(1) == pytest.approx(1.0)  # refused tries were not counted: the wait is the oldest's
    clock.now += 1
    assert lim.hit(1) is None
    assert lim.hit(1) == pytest.approx(10.0)


def test_the_limiter_tracks_a_bounded_number_of_users():
    clock = Clock()
    lim = routes.PerUserSlidingWindow(limit=1, window_seconds=60.0, max_users=3, clock=clock)
    for user in (1, 2, 3):
        assert lim.hit(user) is None
    clock.now += 61  # users 1-3 have nothing left in the window
    assert lim.hit(2) is None  # 2 is active again
    assert lim.hit(4) is None and lim.tracked() == 2  # idle 1 and 3 made room
    assert lim.hit(2) is not None  # an active user keeps their count
    assert lim.hit(5) is None and lim.tracked() == 3
    assert lim.hit(6) is None and lim.tracked() == 3  # full of active users: the least recently seen goes
    assert lim.hit(2) is not None and lim.hit(5) is not None and lim.hit(6) is not None


@pytest.mark.parametrize("kwargs", [{"limit": 0}, {"window_seconds": 0}, {"max_users": 0}])
def test_the_limiter_refuses_a_non_positive_setting(kwargs):
    args = dict(limit=1, window_seconds=1.0, max_users=1)
    args.update(kwargs)
    with pytest.raises(ValueError):
        routes.PerUserSlidingWindow(**args)

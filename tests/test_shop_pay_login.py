"""services/payment_orchestration/shop_pay_login and its two internal routes (ADR-036 D4), on SQLite.

The chain runs against a fake Shop and a fake store (an httpx MockTransport standing in for `_new_client`), so every
request it makes is recorded and checked: what it sends, in what order, and what it never sends. The ledger write it
ends with (db/shop_pay_rail_ledger.record_buyer_token) is driven here and on Postgres in
tests/test_shop_pay_login_postgres.py.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from db.database import IS_POSTGRES, database  # noqa: E402
from db.schema_guard import ensure_required_schema_light  # noqa: E402
import db.agent_purchase_ledger as purchases  # noqa: E402
import db.shop_pay_rail_ledger as ledger  # noqa: E402
from routes import agent_internal_shop_pay_login as routes  # noqa: E402
from services.payment_orchestration import purchase_consent  # noqa: E402
from services.payment_orchestration import shop_pay_login as login  # noqa: E402

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres is the _postgres file")

AGENT = "agent_shoppay_login_test"
OTHER_AGENT = "agent_shoppay_login_other"
OWNER = "a" * 64
STORE = "brand.example"
SECRET = "test-client-secret-not-a-real-one"
STATE_KEY = "s" * 40
ROUTE_KEY = "r" * 40
ISSUER = "https://shopify.com/authentication/1"
STORE_TOKEN_URL = f"{ISSUER}/oauth/token"
SHOP_TOKEN_URL = "https://accounts.shop.app/oauth/token"
BUYER_TOKEN = "buyer-linked-jwt.payload.signature"
#: Every value that must never reach a log line.
_NEVER_LOGGED = ("good-code", "shop-access-token", "grant-jwt", BUYER_TOKEN, SECRET, STATE_KEY)


def _key_ring() -> str:
    return "k1:" + base64.urlsafe_b64encode(b"\x07" * 32).rstrip(b"=").decode()


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv(login.LOGIN_ENABLED_ENV, "on")
    monkeypatch.setenv(login.CLIENT_ID_ENV, "shop-client-test")
    monkeypatch.setenv(login.CLIENT_SECRET_ENV, SECRET)
    monkeypatch.setenv(login.REDIRECT_URI_ENV, "https://agenpas.example/agenpas/oauth/shop/callback")
    monkeypatch.setenv(login.STATE_KEY_ENV, STATE_KEY)
    monkeypatch.setenv(login.TOKEN_KEYS_ENV, _key_ring())
    monkeypatch.delenv(login.SCOPES_ENV, raising=False)
    monkeypatch.delenv(login.STORE_ISSUER_HOSTS_ENV, raising=False)
    monkeypatch.setenv(routes.INTERNAL_KEY_ENV, ROUTE_KEY)
    monkeypatch.setenv(purchases.AGENT_PURCHASE_LEDGER_ENABLED_ENV, "on")
    monkeypatch.setattr(login, "resolves_only_public", lambda host: True)
    login._shop_metadata_cache.clear()
    yield
    login._shop_metadata_cache.clear()


@pytest.fixture(autouse=True)
async def _db():
    if not database.is_connected:
        await database.connect()
    for table in ("shop_pay_purchases", "shop_pay_rail_worker_heartbeat", "shop_pay_rail_stops"):
        await database.execute(f"DROP TABLE IF EXISTS {table}")
    await ensure_required_schema_light()
    await purchases.ensure_agent_purchase_schema()
    await database.execute("DELETE FROM agent_purchases WHERE agent_id IN (:a, :b)", {"a": AGENT, "b": OTHER_AGENT})
    yield


def _resp(status, body=None, headers=None):
    """An UNREAD response, as a real server's is: the bounded reader streams it raw."""
    data = b"" if body is None else (body.encode() if isinstance(body, str) else json.dumps(body).encode())
    return httpx.Response(status, headers=dict(headers or {}, **{"content-type": "application/json"}),
                          stream=httpx.ByteStream(data))


class FakeShop:
    """Shop's accounts server, the store and the store's authorization server, with switches for each failure."""

    def __init__(self):
        self.requests = []
        self.challenge = None
        self.resource = (200, {"resource": f"https://{STORE}", "authorization_servers": [ISSUER]}, {})
        self.issuer_meta = (200, {"issuer": ISSUER, "token_endpoint": STORE_TOKEN_URL})
        self.shop_meta = (200, {"issuer": "https://accounts.shop.app",
                                "authorization_endpoint": "https://accounts.shop.app/oauth/authorize",
                                "token_endpoint": SHOP_TOKEN_URL})
        self.code_answer = (200, {"access_token": "shop-access-token", "token_type": "Bearer", "expires_in": 3600})
        self.exchange_answer = (200, {"access_token": "grant-jwt", "token_type": "N_A", "expires_in": 60,
                                      "issued_token_type": "urn:ietf:params:oauth:token-type:jwt"})
        self.redeem_answer = (200, {"access_token": BUYER_TOKEN, "expires_in": 3600})
        self.raise_on = None

    def posts(self):
        return [r for r in self.requests if r.method == "POST"]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if self.raise_on and self.raise_on in url:
            raise httpx.ConnectError("down")
        if request.method == "GET" and url == login.SHOP_METADATA_URL:
            return _resp(self.shop_meta[0], self.shop_meta[1])
        if request.method == "GET" and url.endswith("/.well-known/oauth-protected-resource"):
            status, body, headers = self.resource
            if host_of(url) != STORE and status == 200 and not url.startswith(f"https://www.{STORE}/"):
                return _resp(404)
            return _resp(status, body, headers)
        if request.method == "GET" and url == "https://shopify.com/.well-known/oauth-authorization-server" \
                "/authentication/1":
            return _resp(self.issuer_meta[0], self.issuer_meta[1])
        if request.method == "POST" and url == SHOP_TOKEN_URL:
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            assert form["client_id"] == "shop-client-test" and form["client_secret"] == SECRET
            if form["grant_type"] == "authorization_code":
                assert form["code"] == "good-code"
                assert form["redirect_uri"] == "https://agenpas.example/agenpas/oauth/shop/callback"
                assert login.pkce_challenge(form["code_verifier"]) == self.challenge
                return _resp(self.code_answer[0], self.code_answer[1])
            assert form["grant_type"] == "urn:ietf:params:oauth:grant-type:token-exchange"
            assert form["subject_token"] == "shop-access-token"
            assert form["subject_token_type"] == "urn:ietf:params:oauth:token-type:access_token"
            assert form["requested_token_type"] == "urn:ietf:params:oauth:token-type:jwt"
            assert form["audience"] == STORE
            return _resp(self.exchange_answer[0], self.exchange_answer[1])
        if request.method == "POST" and url == STORE_TOKEN_URL:
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            assert form["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"
            assert form["assertion"] == "grant-jwt"
            assert form["scope"] == "openid dev.ucp.shopping.checkout:manage"
            assert form["client_secret"] == SECRET
            return _resp(self.redeem_answer[0], self.redeem_answer[1])
        return _resp(404)


def host_of(url: str) -> str:
    return urlsplit(url).hostname or ""


@pytest.fixture
def shop(monkeypatch):
    fake = FakeShop()
    monkeypatch.setattr(login, "_new_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(fake.handler), follow_redirects=False))
    return fake


async def _waiting(**kw):
    """A Shop Pay purchase waiting for the buyer's sign-in, with its parent."""
    args = dict(agent_id=AGENT, agent_user_ref_hash=OWNER, merchant_domain=STORE,
                checkout_url=f"https://{STORE}/cart/123:1", market="US", currency="USD",
                our_price_minor=4650, product_name="Glow Serum", consent_version="v1")
    args.update(kw)
    row = await ledger.create_purchase(**args)
    claimed = [r for r in await ledger.claim_due_purchases("w1", limit=50) if r["id"] == row["id"]]
    assert claimed
    row = await ledger.transition_as_holder(row["id"], "w1", from_states=["opened"], to_state="awaiting_shop_login",
                                            buyer_action_kind="wallet_sign_in")
    await ledger.release_claim(row["id"], "w1")
    # The row AS STORED after the release: release_claim writes updated_at too, so the row transition_as_holder returned
    # is one write stale, and a second boundary between the two writes read as "begin wrote the row" (a 1 s flake).
    row = await ledger.get_purchase_internal(row["id"])
    parent_id = purchases.new_purchase_id()
    await database.execute(
        "INSERT INTO agent_purchases (id, rail, executor, rail_purchase_id, agent_id, agent_user_ref_hash,"
        " routing_plan, created_at) VALUES (:id, 'shop_pay', 'ucp_complete', :rid, :agent, :owner, '{}',"
        " CURRENT_TIMESTAMP)",
        {"id": parent_id, "rid": row["id"], "agent": args["agent_id"], "owner": args["agent_user_ref_hash"]})
    return row, parent_id


async def _owner_for(purchase_id, agent_id):
    parent = await purchases.get_by_rail_id_for_agent("shop_pay", purchase_id, agent_id)
    return (parent or {}).get("agent_user_ref_hash")


async def _begin(shop, row):
    started = await login.begin(row["id"], AGENT, OWNER)
    query = parse_qs(urlsplit(started.authorize_url).query)
    shop.challenge = query["code_challenge"][0]
    return started, query


async def _finish(started, query, **kw):
    args = dict(state=query["state"][0], binding=started.binding, code="good-code", owner_for=_owner_for)
    args.update(kw)
    return await login.finish(**args)


async def _refused(code, coro):
    with pytest.raises(login.LoginRefused) as caught:
        await coro
    assert caught.value.code == code, caught.value.code


# ── configuration ────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("name,value", [
    (login.CLIENT_ID_ENV, ""), (login.CLIENT_SECRET_ENV, ""), (login.STATE_KEY_ENV, "short"),
    (login.REDIRECT_URI_ENV, "http://agenpas.example/cb"), (login.REDIRECT_URI_ENV, "https://agenpas.example/cb?x=1"),
    (login.REDIRECT_URI_ENV, "https://user@agenpas.example/cb"), (login.SCOPES_ENV, "openid bad<scope"),
    (login.STORE_ISSUER_HOSTS_ENV, "not a host"),
])
def test_any_missing_or_malformed_part_means_no_login(monkeypatch, name, value):
    assert login.config() is not None and login.ready()
    monkeypatch.setenv(name, value)
    assert login.config() is None
    assert not login.ready()


def test_no_key_ring_or_the_flag_off_means_no_login(monkeypatch):
    monkeypatch.setenv(login.TOKEN_KEYS_ENV, "")
    assert login.token_cipher() is None and not login.ready()
    monkeypatch.setenv(login.TOKEN_KEYS_ENV, _key_ring())
    monkeypatch.setenv(login.LOGIN_ENABLED_ENV, "off")
    assert not login.ready()


def test_the_config_never_prints_its_key():
    cfg = login.config()
    assert STATE_KEY not in repr(cfg) and SECRET not in repr(cfg)
    assert cfg.scopes == ("openid", "dev.ucp.shopping.checkout:manage")
    assert cfg.issuer_hosts == frozenset({"shopify.com"})


# ── begin ────────────────────────────────────────────────────────────────────────────────────


async def test_begin_builds_the_authorize_url_from_shops_metadata_and_writes_nothing(shop):
    row, _parent = await _waiting()
    started, query = await _begin(shop, row)
    parts = urlsplit(started.authorize_url)
    assert (parts.scheme, parts.hostname, parts.path) == ("https", "accounts.shop.app", "/oauth/authorize")
    assert {k: v[0] for k, v in query.items() if k not in ("state", "code_challenge")} == {
        "response_type": "code", "client_id": "shop-client-test",
        "redirect_uri": "https://agenpas.example/agenpas/oauth/shop/callback",
        "scope": "openid dev.ucp.shopping.checkout:manage", "code_challenge_method": "S256"}
    assert "%20" in started.authorize_url and "+" not in parts.query
    payload = login.read_state(login.config(), query["state"][0], started.binding,
                               now=datetime.now(timezone.utc).timestamp())
    assert (payload["p"], payload["a"]) == (row["id"], AGENT)
    # The PKCE pair: the challenge is S256 of the verifier derived from the state's own nonce.
    assert query["code_challenge"][0] == login.pkce_challenge(login.pkce_verifier(login.config(), payload["n"]))
    assert len(started.binding) == 43 and started.binding not in started.authorize_url
    assert timedelta(minutes=9) < started.expires_at - datetime.now(timezone.utc) <= timedelta(minutes=10)
    assert [r.method for r in shop.requests] == ["GET"]
    after = await ledger.get_purchase_internal(row["id"])
    assert after["buyer_token_ciphertext"] is None and after["updated_at"] == row["updated_at"]


async def test_two_begins_give_two_bindings_and_two_states(shop):
    row, _parent = await _waiting()
    first, q1 = await _begin(shop, row)
    second, q2 = await _begin(shop, row)
    assert first.binding != second.binding and q1["state"] != q2["state"]
    # Shop's metadata was read once: it is cached.
    assert sum(1 for r in shop.requests if str(r.url) == login.SHOP_METADATA_URL) == 1


async def test_begin_refuses_another_owner_a_closed_row_and_a_missing_config(shop, monkeypatch):
    row, _parent = await _waiting()
    await _refused("purchase_not_found", login.begin(row["id"], AGENT, "b" * 64))
    await _refused("purchase_not_found", login.begin(row["id"], OTHER_AGENT, OWNER))
    other, _ = await _waiting()
    claimed = [r for r in await ledger.claim_due_purchases("w2", limit=50) if r["id"] == other["id"]]
    await ledger.transition_as_holder(other["id"], "w2", from_states=["awaiting_shop_login"], to_state="expired")
    assert claimed
    await _refused("login_closed", login.begin(other["id"], AGENT, OWNER))
    monkeypatch.setenv(login.STATE_KEY_ENV, "")
    await _refused("login_unavailable", login.begin(row["id"], AGENT, OWNER))


@pytest.mark.parametrize("meta", [
    {"issuer": "https://accounts.shop.app", "authorization_endpoint": "https://evil.example/oauth/authorize",
     "token_endpoint": SHOP_TOKEN_URL},
    {"issuer": "https://accounts.shop.app", "authorization_endpoint": "https://accounts.shop.app/oauth/authorize",
     "token_endpoint": "http://accounts.shop.app/oauth/token"},
    {"issuer": "https://evil.example", "authorization_endpoint": "https://accounts.shop.app/oauth/authorize",
     "token_endpoint": SHOP_TOKEN_URL},
    {"issuer": "https://accounts.shop.app", "authorization_endpoint": "https://accounts.shop.app/a/../authorize",
     "token_endpoint": SHOP_TOKEN_URL},
])
async def test_shop_metadata_naming_any_other_place_is_not_used(shop, meta):
    row, _parent = await _waiting()
    shop.shop_meta = (200, meta)
    await _refused("login_unavailable", login.begin(row["id"], AGENT, OWNER))
    assert login._shop_metadata_cache == {}


# ── the state ────────────────────────────────────────────────────────────────────────────────


def test_a_state_is_ours_bound_to_its_binding_and_ends():
    cfg = login.config()
    binding = "B" * 43
    state, _nonce, expires = login.mint_state(cfg, purchase_id="sp_" + "0" * 24, agent_id=AGENT, binding=binding,
                                              now=1_000_000)
    assert login.read_state(cfg, state, binding, now=1_000_000)["p"] == "sp_" + "0" * 24
    for bad_state, bad_binding in [
        (state, "C" * 43),                                          # another browser's binding
        (state[:-2] + ("AA" if state[-2:] != "AA" else "BB"), binding),  # a tampered mac
        ("v2" + state[2:], binding),                                # another version
        (state + ".x", binding), ("", binding), (None, binding), (state, None), (state, "short"),
    ]:
        with pytest.raises(login.LoginRefused) as caught:
            login.read_state(cfg, bad_state, bad_binding, now=1_000_000)
        assert caught.value.code == "login_invalid"
    # A body swapped under the same mac does not pass.
    _v, body, mac = state.split(".")
    other, _n, _e = login.mint_state(cfg, purchase_id="sp_" + "1" * 24, agent_id=AGENT, binding=binding, now=1_000_000)
    with pytest.raises(login.LoginRefused):
        login.read_state(cfg, f"v1.{other.split('.')[1]}.{mac}", binding, now=1_000_000)
    with pytest.raises(login.LoginRefused) as caught:
        login.read_state(cfg, state, binding, now=expires)
    assert caught.value.code == "login_expired"


def test_another_state_key_reads_no_state(monkeypatch):
    cfg = login.config()
    state, _n, _e = login.mint_state(cfg, purchase_id="sp_" + "0" * 24, agent_id=AGENT, binding="B" * 43, now=10)
    monkeypatch.setenv(login.STATE_KEY_ENV, "t" * 40)
    with pytest.raises(login.LoginRefused):
        login.read_state(login.config(), state, "B" * 43, now=10)


# ── finish: the chain ────────────────────────────────────────────────────────────────────────


async def test_the_chain_seals_the_buyer_linked_token_once_and_moves_no_state(shop, caplog):
    caplog.set_level(logging.DEBUG)
    row, _parent = await _waiting()
    started, query = await _begin(shop, row)
    done = await _finish(started, query)
    assert (done.purchase_id, done.agent_id) == (row["id"], AGENT)
    # The store's authorization server is found BEFORE Shop is asked anything with the code.
    order = [(r.method, host_of(str(r.url)), urlsplit(str(r.url)).path) for r in shop.requests]
    assert order == [
        ("GET", "accounts.shop.app", "/.well-known/oauth-authorization-server"),
        ("GET", STORE, "/.well-known/oauth-protected-resource"),
        ("GET", "shopify.com", "/.well-known/oauth-authorization-server/authentication/1"),
        ("POST", "accounts.shop.app", "/oauth/token"),
        ("POST", "accounts.shop.app", "/oauth/token"),
        ("POST", "shopify.com", "/authentication/1/oauth/token"),
    ]
    after = await ledger.get_purchase_internal(row["id"])
    assert after["state"] == "awaiting_shop_login"
    assert after["buyer_token_ciphertext"].startswith("tc1.k1.") and BUYER_TOKEN not in after["buyer_token_ciphertext"]
    left = after["buyer_token_expires_at"].replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)
    assert timedelta(minutes=58) < left <= timedelta(minutes=59)
    assert login.open_buyer_token(after) == BUYER_TOKEN
    # The owner read never carries the sealed token.
    assert "buyer_token_ciphertext" not in await ledger.get_purchase_for_owner(row["id"], AGENT, OWNER)
    for value in _NEVER_LOGGED + (started.binding, query["state"][0]):
        assert value not in caplog.text, value


async def test_a_second_callback_for_the_same_purchase_spends_nothing(shop):
    row, _parent = await _waiting()
    started, query = await _begin(shop, row)
    await _finish(started, query)
    sealed = (await ledger.get_purchase_internal(row["id"]))["buyer_token_ciphertext"]
    posts = len(shop.posts())
    await _refused("login_closed", _finish(started, query))
    assert len(shop.posts()) == posts
    assert (await ledger.get_purchase_internal(row["id"]))["buyer_token_ciphertext"] == sealed
    # And a new sign-in cannot even start.
    await _refused("login_closed", login.begin(row["id"], AGENT, OWNER))


async def test_an_error_from_shop_is_a_decline_and_costs_no_request(shop):
    row, _parent = await _waiting()
    started, query = await _begin(shop, row)
    before = len(shop.requests)
    await _refused("login_declined", _finish(started, query, code=None, error="access_denied"))
    await _refused("login_invalid", _finish(started, query, code=None, error="Access Denied <b>"))
    await _refused("login_invalid", _finish(started, query, code="good-code", error="access_denied"))
    assert len(shop.requests) == before


@pytest.mark.parametrize("change", ["binding", "state", "code", "owner"])
async def test_a_callback_that_is_not_this_logins_spends_nothing(shop, change):
    row, _parent = await _waiting()
    started, query = await _begin(shop, row)
    before = len(shop.requests)
    if change == "binding":
        await _refused("login_invalid", _finish(started, query, binding="X" * 43))
    elif change == "state":
        state = query["state"][0]
        await _refused("login_invalid", _finish(started, query, state=state[:-1] + ("Q" if state[-1] != "Q" else "R")))
    elif change == "code":
        await _refused("login_invalid", _finish(started, query, code="bad code with spaces"))
    else:
        async def nobody(_p, _a):
            return None
        await _refused("purchase_not_found", _finish(started, query, owner_for=nobody))
    assert len(shop.requests) == before
    assert (await ledger.get_purchase_internal(row["id"]))["buyer_token_ciphertext"] is None


async def test_an_expired_state_spends_nothing(shop, monkeypatch):
    row, _parent = await _waiting()
    started, query = await _begin(shop, row)
    real = login.time.time
    monkeypatch.setattr(login.time, "time", lambda: real() + login.STATE_TTL_SECONDS + 1)
    before = len(shop.requests)
    await _refused("login_expired", _finish(started, query))
    assert len(shop.requests) == before


@pytest.mark.parametrize("case", [
    "no_resource", "issuer_off_list", "issuer_http", "issuer_meta_mismatch", "token_endpoint_elsewhere",
    "no_servers", "resource_not_json", "redirect_elsewhere", "issuer_suffix_lookalike", "issuer_subdomain",
])
async def test_a_store_with_no_authorization_server_we_accept_costs_no_shop_call(shop, case):
    row, _parent = await _waiting()
    started, query = await _begin(shop, row)
    if case == "no_resource":
        shop.resource = (404, {}, {})
    elif case == "issuer_off_list":
        shop.resource = (200, {"authorization_servers": ["https://evil.example/authentication/1"]}, {})
    elif case == "issuer_http":
        shop.resource = (200, {"authorization_servers": ["http://shopify.com/authentication/1"]}, {})
    elif case == "issuer_meta_mismatch":
        shop.issuer_meta = (200, {"issuer": "https://shopify.com/authentication/999", "token_endpoint": STORE_TOKEN_URL})
    elif case == "token_endpoint_elsewhere":
        shop.issuer_meta = (200, {"issuer": ISSUER, "token_endpoint": "https://evil.example/oauth/token"})
    elif case == "issuer_suffix_lookalike":
        shop.resource = (200, {"authorization_servers": ["https://evilshopify.com/authentication/1"]}, {})
    elif case == "issuer_subdomain":
        shop.resource = (200, {"authorization_servers": ["https://sub.shopify.com/authentication/1"]}, {})
    elif case == "no_servers":
        shop.resource = (200, {"authorization_servers": []}, {})
    elif case == "resource_not_json":
        shop.resource = (200, ["not", "an", "object"], {})
    else:
        shop.resource = (302, {}, {"location": "https://evil.example/.well-known/oauth-protected-resource"})
    await _refused("store_not_supported", _finish(started, query))
    assert shop.posts() == []
    assert all(host_of(str(r.url)) not in ("evil.example", "evilshopify.com", "sub.shopify.com")
               for r in shop.requests)


async def test_the_store_hop_is_only_apex_to_www(shop, monkeypatch):
    row, _parent = await _waiting()
    started, query = await _begin(shop, row)
    shop.resource = (301, {}, {"location": f"https://www.{STORE}/.well-known/oauth-protected-resource"})
    first = shop.handler

    def hop(request):
        if str(request.url) == f"https://www.{STORE}/.well-known/oauth-protected-resource":
            shop.requests.append(request)
            return _resp(200, {"authorization_servers": [ISSUER]})
        return first(request)
    shop.handler = hop
    monkeypatch.setattr(login, "_new_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(hop), follow_redirects=False))
    await _finish(started, query)
    assert any(host_of(str(r.url)) == f"www.{STORE}" for r in shop.requests)


async def test_a_store_on_a_private_address_is_never_fetched(shop, monkeypatch):
    row, _parent = await _waiting()
    started, query = await _begin(shop, row)
    monkeypatch.setattr(login, "resolves_only_public", lambda host: False)
    await _refused("store_not_supported", _finish(started, query))
    assert all(host_of(str(r.url)) != STORE for r in shop.requests)


@pytest.mark.parametrize("step,answer,code", [
    ("code", (400, {"error": "invalid_grant"}), "login_failed"),
    ("code", (200, {"token_type": "Bearer"}), "login_failed"),
    ("code", (401, "not json"), "login_failed"),
    ("exchange", (400, {"error": "invalid_target"}), "store_not_supported"),
    ("exchange", (200, {"access_token": "grant-jwt", "issued_token_type": "urn:other"}), "store_not_supported"),
    ("redeem", (403, {"error": "access_denied"}), "store_refused"),
    ("redeem", (200, {"access_token": "has space"}), "store_refused"),
    ("redeem", (200, {"access_token": BUYER_TOKEN, "expires_in": 30}), "store_refused"),
    ("code", (500, {}), "login_unavailable"),
    ("redeem", (502, {}), "login_unavailable"),
])
async def test_a_refused_or_unreadable_step_writes_nothing(shop, caplog, step, answer, code):
    caplog.set_level(logging.DEBUG)
    row, _parent = await _waiting()
    started, query = await _begin(shop, row)
    status, body = answer
    if step == "code":
        shop.code_answer = (status, body)
    elif step == "exchange":
        shop.exchange_answer = (status, body)
    else:
        shop.redeem_answer = (status, body)
    await _refused(code, _finish(started, query))
    assert (await ledger.get_purchase_internal(row["id"]))["buyer_token_ciphertext"] is None
    for value in _NEVER_LOGGED:
        assert value not in caplog.text, value


async def test_a_store_promising_more_than_an_hour_is_kept_an_hour(shop):
    row, _parent = await _waiting()
    started, query = await _begin(shop, row)
    shop.redeem_answer = (200, {"access_token": BUYER_TOKEN, "expires_in": 7200})
    await _finish(started, query)
    after = await ledger.get_purchase_internal(row["id"])
    left = after["buyer_token_expires_at"].replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)
    assert timedelta(minutes=58) < left <= timedelta(minutes=59)


async def test_a_www_hop_to_a_private_address_is_never_fetched(shop, monkeypatch):
    row, _parent = await _waiting()
    started, query = await _begin(shop, row)
    monkeypatch.setattr(login, "resolves_only_public", lambda host: host != f"www.{STORE}")
    shop.resource = (301, {}, {"location": f"https://www.{STORE}/.well-known/oauth-protected-resource"})
    await _refused("store_not_supported", _finish(started, query))
    assert all(host_of(str(r.url)) != f"www.{STORE}" for r in shop.requests)
    assert shop.posts() == []


async def test_the_real_client_follows_no_redirect_and_takes_no_proxy_from_the_env():
    client = login._new_client()
    try:
        assert client.trust_env is False and client.follow_redirects is False
    finally:
        await client.aclose()


async def test_the_address_check_runs_off_the_event_loop(shop, monkeypatch):
    import threading

    seen = []
    monkeypatch.setattr(login, "resolves_only_public", lambda host: seen.append(threading.current_thread()) or True)
    row, _parent = await _waiting()
    started, query = await _begin(shop, row)
    await _finish(started, query)
    assert seen and all(t is not threading.main_thread() for t in seen)


class _Drip(httpx.AsyncByteStream):
    """A server that sends one byte every 50 ms, for ever: each read is quick, the whole never ends."""

    async def __aiter__(self):
        while True:
            await asyncio.sleep(0.05)
            yield b" "


def _dripping(fake, url_part):
    def handler(request):
        if url_part in str(request.url):
            fake.requests.append(request)
            return httpx.Response(200, headers={"content-type": "application/json"}, stream=_Drip())
        return fake.handler(request)
    return handler


@pytest.mark.parametrize("where", ["oauth-protected-resource", "authentication/1"])
async def test_a_dripping_store_cannot_hold_a_callback_past_its_deadline(shop, monkeypatch, where):
    row, _parent = await _waiting()
    started, query = await _begin(shop, row)
    monkeypatch.setattr(login, "CHAIN_DEADLINE_SECONDS", 0.5)
    monkeypatch.setattr(login, "_new_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(_dripping(shop, where)), follow_redirects=False))
    began = time.monotonic()
    # Our own bound: without the module's deadline this FAILS (TimeoutError, not a refusal) instead of hanging.
    await _refused("login_unavailable", asyncio.wait_for(_finish(started, query), 5))
    assert time.monotonic() - began < 3
    assert shop.posts() == []
    assert (await ledger.get_purchase_internal(row["id"]))["buyer_token_ciphertext"] is None


async def test_a_dripping_shop_cannot_hold_a_start_past_its_deadline(shop, monkeypatch):
    row, _parent = await _waiting()
    monkeypatch.setattr(login, "CHAIN_DEADLINE_SECONDS", 0.5)
    monkeypatch.setattr(login, "_new_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(_dripping(shop, "accounts.shop.app")), follow_redirects=False))
    began = time.monotonic()
    await _refused("login_unavailable", asyncio.wait_for(login.begin(row["id"], AGENT, OWNER), 5))
    assert time.monotonic() - began < 3


def _jwt(claims):
    def part(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()
    return f"{part({'alg': 'none'})}.{part(claims)}.c2ln"


@pytest.mark.parametrize("doc,token,expected", [
    ({"expires_in": 1800}, "opaque", 1800),
    ({"expires_in": 7200}, "opaque", 3600),
    ({"expires_in": "3600"}, "opaque", None),
    ({"expires_in": 0}, "opaque", None),
    ({"expires_in": -5}, "opaque", None),
    ({"expires_in": True}, "opaque", None),
    ({"expires_in": None}, "opaque", None),
    ({"expires_in": 3600.0}, "opaque", None),
    ({}, _jwt({"exp": 1_000_000 + 1200}), 1200),
    ({}, _jwt({"exp": 1_000_000 + 99_999}), 3600),
    ({}, _jwt({"exp": 1_000_000 - 1}), None),
    ({}, _jwt({"exp": "soon"}), None),
    ({}, _jwt({"sub": "x"}), None),
    ({}, _jwt(["exp"]), None),
    ({}, "opaque-token", None),
    ({}, "a.%%%.c", None),
    ({}, "a.b.c.d", None),
])
def test_how_long_a_token_is_kept(doc, token, expected):
    assert login.token_lifetime(doc, token, now=1_000_000) == expected


async def test_an_answer_without_expires_in_is_kept_until_the_tokens_own_exp(shop):
    row, _parent = await _waiting()
    started, query = await _begin(shop, row)
    token = _jwt({"exp": int(time.time()) + 1800})
    shop.redeem_answer = (200, {"access_token": token})
    await _finish(started, query)
    after = await ledger.get_purchase_internal(row["id"])
    left = after["buyer_token_expires_at"].replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)
    assert timedelta(minutes=28) < left <= timedelta(minutes=29)
    assert login.open_buyer_token(after) == token


async def test_an_answer_with_no_readable_lifetime_is_refused(shop):
    row, _parent = await _waiting()
    started, query = await _begin(shop, row)
    shop.redeem_answer = (200, {"access_token": "opaque-buyer-token"})
    await _refused("store_refused", _finish(started, query))
    assert (await ledger.get_purchase_internal(row["id"]))["buyer_token_ciphertext"] is None


@pytest.mark.parametrize("down", ["accounts.shop.app", STORE, "shopify.com"])
async def test_an_unreachable_party_is_try_again_later(shop, down):
    row, _parent = await _waiting()
    started, query = await _begin(shop, row)
    login._shop_metadata_cache.clear()
    shop.raise_on = down
    await _refused("login_unavailable", _finish(started, query))
    assert (await ledger.get_purchase_internal(row["id"]))["buyer_token_ciphertext"] is None


async def test_a_purchase_that_ended_while_the_buyer_signed_in_takes_no_token(shop, monkeypatch):
    row, _parent = await _waiting()
    started, query = await _begin(shop, row)
    real = ledger.get_purchase_for_owner
    calls = []

    async def ends_after_the_read(*args):
        got = await real(*args)
        if not calls:
            calls.append(1)
            claimed = [r for r in await ledger.claim_due_purchases("w9", limit=50) if r["id"] == row["id"]]
            assert claimed
            await ledger.transition_as_holder(row["id"], "w9", from_states=["awaiting_shop_login"], to_state="expired")
        return got
    monkeypatch.setattr(login.ledger, "get_purchase_for_owner", ends_after_the_read)
    await _refused("login_closed", _finish(started, query))
    monkeypatch.undo()
    after = await ledger.get_purchase_internal(row["id"])
    assert after["state"] == "expired" and after["buyer_token_ciphertext"] is None


# ── the sealed token ─────────────────────────────────────────────────────────────────────────


async def test_a_sealed_token_opens_only_on_its_row_for_its_owner_before_its_expiry(shop):
    row, _parent = await _waiting()
    started, query = await _begin(shop, row)
    await _finish(started, query)
    after = await ledger.get_purchase_internal(row["id"])
    assert login.open_buyer_token(after) == BUYER_TOKEN
    assert login.open_buyer_token(dict(after, id="sp_" + "9" * 24)) is None
    assert login.open_buyer_token(dict(after, agent_user_ref_hash="b" * 64)) is None
    assert login.open_buyer_token(dict(after, agent_id=OTHER_AGENT)) is None
    later = after["buyer_token_expires_at"].replace(tzinfo=timezone.utc) + timedelta(seconds=1)
    assert login.open_buyer_token(after, now=later) is None
    assert login.open_buyer_token(dict(after, buyer_token_ciphertext=None)) is None


# ── the ledger write ─────────────────────────────────────────────────────────────────────────


async def test_the_token_is_written_once_by_its_owner_while_the_row_waits():
    row, _parent = await _waiting()
    later = datetime.now(timezone.utc) + timedelta(minutes=30)
    sealed = "tc1.k1." + "A" * 40
    assert not await ledger.record_buyer_token(row["id"], AGENT, "b" * 64, ciphertext=sealed, expires_at=later)
    assert not await ledger.record_buyer_token(row["id"], OTHER_AGENT, OWNER, ciphertext=sealed, expires_at=later)
    assert not await ledger.record_buyer_token(row["id"], AGENT, OWNER, ciphertext=sealed,
                                               expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
    for bad in ("plain-token", "tc1.k1.short", "tc2.k1." + "A" * 40, "tc1.k1." + "A" * 40 + " "):
        with pytest.raises(ValueError):
            await ledger.record_buyer_token(row["id"], AGENT, OWNER, ciphertext=bad, expires_at=later)
    before = await ledger.get_purchase_internal(row["id"])
    assert await ledger.record_buyer_token(row["id"], AGENT, OWNER, ciphertext=sealed, expires_at=later)
    after = await ledger.get_purchase_internal(row["id"])
    assert after["buyer_token_ciphertext"] == sealed and after["state"] == "awaiting_shop_login"
    assert after["next_poll_at"] <= after["updated_at"] and after["state_entered_at"] == before["state_entered_at"]
    assert not await ledger.record_buyer_token(row["id"], AGENT, OWNER, ciphertext="tc1.k1." + "B" * 40,
                                               expires_at=later)
    assert (await ledger.get_purchase_internal(row["id"]))["buyer_token_ciphertext"] == sealed


async def test_no_token_is_written_on_a_row_in_any_other_state():
    later = datetime.now(timezone.utc) + timedelta(minutes=30)
    row = await ledger.create_purchase(
        agent_id=AGENT, agent_user_ref_hash=OWNER, merchant_domain=STORE, checkout_url=f"https://{STORE}/cart/1:1",
        market="US", currency="USD", our_price_minor=4650)
    assert row["state"] == "opened"
    assert not await ledger.record_buyer_token(row["id"], AGENT, OWNER, ciphertext="tc1.k1." + "A" * 40,
                                               expires_at=later)


# ── the routes ───────────────────────────────────────────────────────────────────────────────


def _app():
    app = FastAPI()
    assert routes.mount(app)
    return app


async def _call(app, method, path, *, key=ROUTE_KEY, agent=AGENT, body=None):
    headers = {"X-Internal-Key": key} if key is not None else {}
    if agent is not None:
        headers["X-Agenpas-Agent-Id"] = agent
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://backend") as client:
        return await client.request(method, path, headers=headers,
                                    content=json.dumps(body).encode() if body is not None else None)


@pytest.fixture
def consented(monkeypatch):
    given = set()

    async def snapshot(agent_id, refs):
        return frozenset((r, rid, login.CONSENT_STEP, 0) for r, rid in refs if (agent_id, rid) in given)
    monkeypatch.setattr(purchase_consent, "snapshot", snapshot)
    return given


def test_the_routes_are_not_there_with_the_dial_off(monkeypatch):
    monkeypatch.setenv(login.LOGIN_ENABLED_ENV, "")
    app = FastAPI()
    assert not routes.mount(app)
    assert not [r for r in app.routes if "shop-pay" in getattr(r, "path", "")]


async def test_the_route_key_is_dedicated_and_never_open(shop, monkeypatch):
    app = _app()
    row, parent = await _waiting()
    for key, status in [(None, 401), ("wrong" * 10, 401)]:
        got = await _call(app, "POST", f"/agent/internal/commerce/purchases/{parent}/shop-pay/login", key=key)
        assert got.status_code == status
    monkeypatch.setenv(routes.INTERNAL_KEY_ENV, "short")
    got = await _call(app, "POST", f"/agent/internal/commerce/purchases/{parent}/shop-pay/login", key="short")
    assert got.status_code == 503
    monkeypatch.setenv(routes.INTERNAL_KEY_ENV, ROUTE_KEY)
    monkeypatch.setenv(login.LOGIN_ENABLED_ENV, "off")
    got = await _call(app, "POST", "/agent/internal/commerce/shop-pay/login/callback", body={})
    assert got.status_code == 404


async def test_the_start_route_needs_the_owner_purchase_and_the_consent(shop, consented):
    app = _app()
    row, parent = await _waiting()
    path = f"/agent/internal/commerce/purchases/{parent}/shop-pay/login"
    assert (await _call(app, "POST", path, agent=OTHER_AGENT)).json() == {"error": "purchase_not_found"}
    assert (await _call(app, "POST", path, agent="")).status_code == 400
    got = await _call(app, "POST", path)
    assert (got.status_code, got.json()) == (409, {"error": "consent_required"})
    consented.add((AGENT, row["id"]))
    for target in (parent, row["id"]):
        got = await _call(app, "POST", f"/agent/internal/commerce/purchases/{target}/shop-pay/login")
        assert got.status_code == 200 and got.headers["cache-control"] == "no-store"
        assert set(got.json()) == {"authorize_url", "binding", "expires_at"}
        assert got.json()["authorize_url"].startswith("https://accounts.shop.app/oauth/authorize?")


async def test_the_start_route_refuses_another_rails_purchase(shop, consented):
    app = _app()
    parent_id = purchases.new_purchase_id()
    await database.execute(
        "INSERT INTO agent_purchases (id, rail, executor, rail_purchase_id, agent_id, agent_user_ref_hash,"
        " routing_plan, created_at) VALUES (:id, 'a2a', 'rail_managed', :rid, :agent, :owner, '{}', CURRENT_TIMESTAMP)",
        {"id": parent_id, "rid": "ap_" + "c" * 24, "agent": AGENT, "owner": OWNER})
    got = await _call(app, "POST", f"/agent/internal/commerce/purchases/{parent_id}/shop-pay/login")
    assert (got.status_code, got.json()) == (409, {"error": "login_closed"})


async def test_a_failed_consent_read_is_503(shop, monkeypatch):
    app = _app()
    _row, parent = await _waiting()

    async def failed(_agent, _refs):
        return purchase_consent.FAILED
    monkeypatch.setattr(purchase_consent, "snapshot", failed)
    got = await _call(app, "POST", f"/agent/internal/commerce/purchases/{parent}/shop-pay/login")
    assert (got.status_code, got.json()) == (503, {"error": "login_unavailable"})


async def test_the_callback_route_runs_the_chain_and_answers_the_parent_id(shop, consented):
    app = _app()
    row, parent = await _waiting()
    consented.add((AGENT, row["id"]))
    started = (await _call(app, "POST", f"/agent/internal/commerce/purchases/{parent}/shop-pay/login")).json()
    query = parse_qs(urlsplit(started["authorize_url"]).query)
    shop.challenge = query["code_challenge"][0]
    path = "/agent/internal/commerce/shop-pay/login/callback"
    # The callback carries no agent header: the purchase comes from the signed state.
    got = await _call(app, "POST", path, agent=None,
                      body={"state": query["state"][0], "binding": started["binding"], "code": "good-code"})
    assert (got.status_code, got.json()) == (200, {"purchase_id": parent, "signed_in": True})
    assert got.headers["cache-control"] == "no-store"
    assert login.open_buyer_token(await ledger.get_purchase_internal(row["id"])) == BUYER_TOKEN
    got = await _call(app, "POST", path, agent=None,
                      body={"state": query["state"][0], "binding": started["binding"], "code": "good-code"})
    assert (got.status_code, got.json()) == (409, {"error": "login_closed"})


@pytest.mark.parametrize("body", [
    None, {}, {"state": "x", "binding": "y"}, {"state": "x", "binding": "y", "code": "c", "extra": 1},
    {"state": "x", "binding": "y", "code": 5}, {"state": "x", "binding": "y", "code": "c", "error": "e"},
    ["state"], "x" * 9000,
])
async def test_the_callback_route_reads_exactly_its_shape(shop, body):
    app = _app()
    got = await _call(app, "POST", "/agent/internal/commerce/shop-pay/login/callback", agent=None, body=body)
    assert (got.status_code, got.json()) == (400, {"error": "login_invalid"})
    assert shop.requests == []


def test_every_refusal_code_has_a_status():
    assert set(login.REFUSAL_STATUS) >= {"login_unavailable", "login_invalid", "login_expired", "login_declined",
                                         "login_closed", "login_failed", "store_not_supported", "store_refused",
                                         "purchase_not_found"}

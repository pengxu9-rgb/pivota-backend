"""utils/purchase_gateway_channel.py: purchases are opened through the gateway (AGENT_PURCHASE_GATEWAY_ONLY).

Over the REAL purchase routers (routes/agent_commerce_purchases.py and routes/agent_commerce_reap.py) in the create
suite's minimal app, with its fixtures (tests/test_agent_commerce_purchase_create.py: SQLite, the real ledgers, the
catalog read, Tier B verdict and click stubbed, no network). The gateway's identity is a Google-shaped RS256 token
signed by a key made here and checked by the REAL purchase verifier through the certs module's one seam.

Pinned: the dial (off / shadow / enforce, unknown = off); enforce refuses 403 `gateway_required` as an HTTPException
(never a PurchaseRefused, never a remembered refusal); an unconfigured verifier refuses too, with its own verdict; the
check runs after the agent is authenticated; the creates still REPLAY a same-key retry (and name the caller's own
purchase on a conflict) without the identity; recover and every GET stay open; shadow never refuses and logs one
WARNING line per call with no secret or buyer data in it; warm certs verify with no threadpool hop and no network; the
door_live proof reuses the identity; and EVERY POST on the two routers is gated or explicitly allowlisted. The link
preview (POST /purchases/prepare) is refused at the door, before any catalog or store read; a URL create (the tagged
link lane), indexed or live connected-Shopify, is refused before any key row, click or Storefront read, and both of
its selections meet the one A2A open point (`_commit_a2a_selection`) before the click.
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import re
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, Dict, Optional

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Request
from fastapi.routing import APIRoute

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES  # noqa: E402
import routes.agent_commerce_purchases as unified_routes  # noqa: E402
import routes.agent_commerce_reap as reap_routes  # noqa: E402
import routes.agent_product_selections as selection_routes  # noqa: E402
import services.a2a_door_live_proof as door_live  # noqa: E402
import utils.gateway_oidc_auth as gw  # noqa: E402
import utils.purchase_gateway_channel as channel  # noqa: E402
from services.payment_orchestration import shopify_link_evidence as live_link  # noqa: E402
from routes.agent_auth import get_agent_context  # noqa: E402
from routes.agent_user_auth import AgentUserContext, get_agent_user_context  # noqa: E402
from test_agent_commerce_purchase_create import (  # noqa: E402,F401  (_db, _env, _no_network, stubs are autouse)
    ADDRESS, AGENT, BASE, CALLER, EMAIL, SHOP, USER_REF, VARIANT, _REAL_ASYNC_CLIENT, _count, _db, _env,
    _link_policy_stubs, _no_network, _nothing_written, _policy_body, _written_counts, app, body, reap_door_open, stubs,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm (the create suite's fixtures)")

REAP = "/agent/v2/commerce/reap"
OPS_AUDIENCE = "https://backend.example"
AUDIENCE = "https://purchases.backend.example"
GATEWAY_SA = "sa-gateway@project.example.iam.gserviceaccount.com"
OTHER_SA = "sa-worker@project.example.iam.gserviceaccount.com"
KID = "purchase-channel-kid"
IDH = channel.GATEWAY_IDENTITY_HEADER
FLAG = channel.AGENT_PURCHASE_GATEWAY_ONLY_ENV
PURCHASE_SA_ENV = "AGENT_PURCHASE_GATEWAY_SERVICE_ACCOUNTS"
_KEYS: Dict[str, Any] = {}


def _pem(name: str):
    if name not in _KEYS:
        _KEYS[name] = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key = _KEYS[name]
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
    public = key.public_key().public_bytes(serialization.Encoding.PEM,
                                           serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    return private, public


def mint(*, key: str = "gateway", kid: str = KID, **claims: Any) -> str:
    """A Google-shaped RS256 identity token for the PURCHASE audience; any claim overridden (None drops it)."""
    from google.auth import crypt
    from google.auth import jwt as google_jwt
    now = int(time.time())
    payload = {"iss": "https://accounts.google.com", "aud": AUDIENCE, "sub": "1", "email": GATEWAY_SA,
               "email_verified": True, "iat": now - 30, "exp": now + 3600}
    payload.update(claims)
    payload = {k: v for k, v in payload.items() if v is not None}
    return google_jwt.encode(crypt.RSASigner.from_string(_pem(key)[0], kid), payload).decode()


@pytest.fixture(autouse=True)
def gateway(monkeypatch):
    """The purchase verifier armed (its own audience; the ops one set too, and different), certs served from this
    process and COUNTED, the dial cleared."""
    fetched = []

    def certs(url):
        fetched.append(url)
        return {KID: _pem("gateway")[1]}

    def no_network(*a, **k):  # pragma: no cover - must never run
        raise AssertionError("the outbound certs transport was used")

    monkeypatch.setenv(gw.AUDIENCE_ENV, OPS_AUDIENCE)
    monkeypatch.setenv(gw.SERVICE_ACCOUNTS_ENV, GATEWAY_SA)
    monkeypatch.setenv(channel.PURCHASE_AUDIENCE_ENV, AUDIENCE)
    monkeypatch.setenv(PURCHASE_SA_ENV, GATEWAY_SA)
    monkeypatch.delenv(FLAG, raising=False)
    monkeypatch.setattr(gw, "_http_fetch_certs", certs)
    monkeypatch.setattr(gw, "_certs_request", no_network, raising=False)
    gw._reset_warn_state_for_test()
    gw._reset_certs_cache_for_test()
    channel._reset_for_test()
    yield fetched
    for thread in list(gw._certs_cache._background.values()):
        thread.join(5.0)
    gw._reset_warn_state_for_test()
    gw._reset_certs_cache_for_test()
    channel._reset_for_test()


@pytest.fixture
def client():
    """The create suite's harness, with headers."""
    CALLER.agent_id, CALLER.agent_user_ref = AGENT, USER_REF

    async def _agent():
        return CALLER

    def _user():
        ref = CALLER.agent_user_ref
        return AgentUserContext(agent_user_ref=ref) if ref else None

    app.dependency_overrides[get_agent_context] = _agent
    app.dependency_overrides[get_agent_user_context] = _user

    class _Harness:
        async def request(self, method, url, *, identity: Optional[str] = None, headers=None, **kwargs):
            sent = dict(headers or {})
            if identity is not None:
                sent[IDH] = identity
            transport = httpx.ASGITransport(app=app)
            async with _REAL_ASYNC_CLIENT(transport=transport, base_url="http://test") as http:
                return await http.request(method, url, headers=sent, **kwargs)

        async def post(self, url, payload=None, **kwargs):
            return await self.request("POST", url, json=payload, **kwargs)

        async def get(self, url, **kwargs):
            return await self.request("GET", url, **kwargs)

    try:
        yield _Harness()
    finally:
        app.dependency_overrides.pop(get_agent_context, None)
        app.dependency_overrides.pop(get_agent_user_context, None)


def _gateway_required(resp) -> bool:
    detail = resp.json().get("detail")
    return (resp.status_code == 403 and isinstance(detail, dict)
            and detail.get("error") == "gateway_required"
            and detail.get("message") == "purchases are made through the MCP endpoint")


def _lines(caplog):
    return [r for r in caplog.records
            if r.name == "utils.purchase_gateway_channel" and r.getMessage().startswith("purchase_gateway_channel ")]


#: The loggers this change writes to (library DEBUG lines, e.g. the SQL driver's, are not this change's output).
_OUR_LOGGERS = ("utils.purchase_gateway_channel", "utils.gateway_oidc_auth", "services.a2a_door_live_proof")


def _our_text(caplog) -> str:
    return "\n".join(r.getMessage() for r in caplog.records if r.name in _OUR_LOGGERS)


def _field(record, name: str) -> Optional[str]:
    m = re.search(rf"\b{name}=(\S+)", record.getMessage())
    return m.group(1) if m else None


# ── the dial ─────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    (None, "off"), ("", "off"), ("off", "off"), ("OFF", "off"), ("shadow", "shadow"), (" Shadow ", "shadow"),
    ("enforce", "enforce"), ("ENFORCE", "enforce"),
    ("on", "off"), ("1", "off"), ("true", "off"), ("enforced", "off"), ("shadow,enforce", "off"),
])
def test_the_dial_and_an_unknown_value_is_off(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv(FLAG, raising=False)
    else:
        monkeypatch.setenv(FLAG, raw)
    assert channel.mode() == expected


def test_an_unknown_value_says_so_once_per_interval(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="utils.purchase_gateway_channel")
    monkeypatch.setenv(FLAG, "enforced")
    for _ in range(5):
        assert channel.mode() == "off"
    warned = [r for r in caplog.records if "unknown" in r.getMessage()]
    assert len(warned) == 1 and "enforced" in warned[0].getMessage() and warned[0].levelno == logging.WARNING


async def test_off_reads_nothing_and_logs_nothing(client, stubs, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger="utils.purchase_gateway_channel")

    def _never(*a, **k):  # pragma: no cover
        raise AssertionError("verified while the dial is off")

    monkeypatch.setattr(gw, "verify_purchase_gateway_identity", _never)
    monkeypatch.setattr(gw, "purchase_gateway_identity_enabled", _never)
    resp = await client.post(BASE, body())
    assert resp.status_code == 202, resp.text
    assert _lines(caplog) == [] and channel.verdict_counts() == {}


# ── enforce ──────────────────────────────────────────────────────────────────────────────────────────────────

async def test_enforce_refuses_a_create_without_the_identity_and_writes_nothing(client, stubs, monkeypatch):
    monkeypatch.setenv(FLAG, "enforce")
    resp = await client.post(BASE, body())
    assert _gateway_required(resp), resp.text
    assert stubs.catalog == [] and stubs.reap == [] and stubs.clicks == []
    await _nothing_written()


async def test_enforce_opens_a_create_that_carries_the_identity(client, stubs, monkeypatch, gateway):
    monkeypatch.setenv(FLAG, "enforce")
    resp = await client.post(BASE, body(), identity=mint())
    assert resp.status_code == 202 and resp.json()["purchase_id"].startswith("ap_"), resp.text
    assert len(gateway) == 1, "the first verification fetches the certs once"
    again = await client.post(BASE, body(idempotency_key="key-2"), identity=mint())
    assert again.status_code == 202 and len(gateway) == 1


@pytest.mark.parametrize("token,verdict", [
    (lambda: "", "missing"),
    (lambda: "not-a-token", "invalid"),
    (lambda: mint(key="stranger"), "invalid"),                  # signed by a key Google never published
    (lambda: mint(email=OTHER_SA), "invalid"),                  # a Google account, not the gateway's
    (lambda: mint(email_verified=False), "invalid"),
    (lambda: mint(iss="https://evil.example"), "invalid"),
    (lambda: mint(aud=OPS_AUDIENCE), "wrong_audience"),         # the OPS route's token: never a purchase token
    (lambda: mint(exp=int(time.time()) - 3600, iat=int(time.time()) - 7200), "expired"),
    (lambda: mint(kid="rotated-kid"), "invalid"),
])
async def test_enforce_refuses_every_identity_that_does_not_verify(client, stubs, monkeypatch, caplog, token, verdict):
    caplog.set_level(logging.WARNING, logger="utils.purchase_gateway_channel")
    monkeypatch.setenv(FLAG, "enforce")
    resp = await client.post(BASE, body(), identity=token() or None)
    assert _gateway_required(resp), resp.text
    await _nothing_written()
    [line] = [r for r in _lines(caplog) if _field(r, "outcome") == "deferred"]
    assert _field(line, "verdict") == verdict


@pytest.mark.parametrize("unset", [channel.PURCHASE_AUDIENCE_ENV, PURCHASE_SA_ENV])
async def test_an_unconfigured_verifier_fails_closed_with_its_own_verdict(client, stubs, monkeypatch, caplog, unset):
    caplog.set_level(logging.WARNING, logger="utils.purchase_gateway_channel")
    monkeypatch.setenv(FLAG, "enforce")
    monkeypatch.delenv(unset)
    resp = await client.post(BASE, body(), identity=mint())
    assert _gateway_required(resp), resp.text
    await _nothing_written()
    [line] = [r for r in _lines(caplog) if _field(r, "outcome") == "deferred"]
    assert (_field(line, "verdict"), _field(line, "token")) == ("unconfigured", "present")


async def test_the_purchase_audience_is_never_the_ops_audience(client, stubs, monkeypatch):
    monkeypatch.setenv(FLAG, "enforce")
    monkeypatch.setenv(channel.PURCHASE_AUDIENCE_ENV, OPS_AUDIENCE)
    resp = await client.post(BASE, body(), identity=mint(aud=OPS_AUDIENCE))
    assert _gateway_required(resp), resp.text


async def test_the_refusal_is_not_a_purchase_refusal_and_is_not_remembered(client, stubs, monkeypatch):
    monkeypatch.setenv(FLAG, "enforce")
    assert (await client.post(BASE, body())).status_code == 403
    # Nothing tombstoned the key: the same attempt through the gateway opens.
    resp = await client.post(BASE, body(), identity=mint())
    assert resp.status_code == 202, resp.text
    assert "gateway_required" not in reap_routes._REFUSAL_STATUS
    assert "gateway_required" not in reap_routes._TOMBSTONED_REFUSALS
    assert channel.REFUSAL_CODE not in ("purchase_not_found", "not_available", "not_available_on_this_rail")
    for module in (unified_routes, reap_routes, channel):
        src = inspect.getsource(module)
        assert not re.search(r"PurchaseRefused\(\s*[\"']gateway_required", src), module.__name__


async def test_a_malformed_body_without_the_identity_is_the_403_not_a_400(client, stubs, monkeypatch):
    monkeypatch.setenv(FLAG, "enforce")
    for payload in ({"nonsense": True}, body(buyer={"email": EMAIL}), body(idempotency_key="")):
        resp = await client.post(BASE, payload)
        assert _gateway_required(resp), (payload, resp.text)
    resp = await client.request("POST", BASE, content=b"not json", headers={"content-type": "application/json"})
    assert _gateway_required(resp), resp.text


async def test_an_unauthenticated_caller_is_still_the_401_never_the_403(stubs, monkeypatch):
    monkeypatch.setenv(FLAG, "enforce")
    app.dependency_overrides.pop(get_agent_context, None)
    transport = httpx.ASGITransport(app=app)
    async with _REAL_ASYNC_CLIENT(transport=transport, base_url="http://test") as http:
        for url in (BASE, f"{BASE}/prepare", f"{REAP}/purchases", f"{REAP}/purchases/prepare",
                    f"{REAP}/purchases/rp_0123456789abcdef01234567/resume"):
            resp = await http.post(url, json=body())
            assert resp.status_code == 401, (url, resp.text)


# ── the same-key replay ──────────────────────────────────────────────────────────────────────────────────────

async def test_a_direct_retry_of_an_opened_purchase_still_replays_under_enforce(client, stubs, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="utils.purchase_gateway_channel")
    first = await client.post(BASE, body())  # opened directly while the dial was off
    assert first.status_code == 202
    since = await _written_counts()
    monkeypatch.setenv(FLAG, "enforce")
    again = await client.post(BASE, body())
    assert again.status_code == 202 and again.json()["purchase_id"] == first.json()["purchase_id"], again.text
    await _nothing_written(since)
    outcomes = [_field(r, "outcome") for r in _lines(caplog)]
    assert outcomes == ["deferred", "replayed_without_gateway"], outcomes


async def test_a_changed_body_under_the_callers_key_is_still_the_conflict_naming_it(client, stubs, monkeypatch):
    pid = (await client.post(BASE, body())).json()["purchase_id"]
    monkeypatch.setenv(FLAG, "enforce")
    resp = await client.post(BASE, body(quantity=2))
    assert resp.status_code == 409 and "idempotency_conflict" in resp.text, resp.text
    assert resp.json()["detail"]["purchase_id"] == pid


async def test_a_new_key_from_the_same_caller_is_refused(client, stubs, monkeypatch):
    await client.post(BASE, body())
    since = await _written_counts()
    monkeypatch.setenv(FLAG, "enforce")
    resp = await client.post(BASE, body(idempotency_key="key-new"))
    assert _gateway_required(resp), resp.text
    await _nothing_written(since)


async def test_another_buyers_key_is_refused_not_replayed(client, stubs, monkeypatch):
    await client.post(BASE, body())
    monkeypatch.setenv(FLAG, "enforce")
    CALLER.agent_user_ref = "user-grace"
    resp = await client.post(BASE, body())
    assert _gateway_required(resp), resp.text


async def test_a_dark_door_still_replays_and_refuses_the_rest(client, stubs, monkeypatch):
    from services.payment_orchestration import router as rail_router

    first = (await client.post(BASE, body())).json()
    monkeypatch.setenv(FLAG, "enforce")
    monkeypatch.delenv(rail_router.PAYMENT_ORCHESTRATOR_ENABLED_ENV)
    again = await client.post(BASE, body())
    assert again.status_code == 202 and again.json()["purchase_id"] == first["purchase_id"], again.text
    assert _gateway_required(await client.post(BASE, body(idempotency_key="key-new")))


async def test_the_reap_create_replays_the_callers_purchase_on_another_rail(client, stubs, monkeypatch,
                                                                             reap_door_open):
    pid = (await client.post(BASE, body())).json()["purchase_id"]
    monkeypatch.setenv(FLAG, "enforce")
    resp = await client.post(f"{REAP}/purchases", body())  # the same key and body, straight at the Reap door
    assert resp.status_code == 409 and "opened_on_another_rail" in resp.text and pid in resp.text, resp.text
    new = await client.post(f"{REAP}/purchases", body(idempotency_key="key-new"))
    assert _gateway_required(new), new.text
    assert await _count("reap_agentic_purchases") == 0


async def test_the_reap_create_refuses_a_new_attempt_before_its_dials(client, stubs, monkeypatch):
    # Reap's dials are OFF here: without the gate this is the create-off 404. The gate answers first.
    monkeypatch.setenv(FLAG, "enforce")
    resp = await client.post(f"{REAP}/purchases", body())
    assert _gateway_required(resp), resp.text
    monkeypatch.setenv(FLAG, "off")
    resp = await client.post(f"{REAP}/purchases", body())
    assert resp.status_code == 404 and "not_available_on_this_rail" in resp.text


async def test_the_reap_create_through_the_gateway_reaches_its_own_answers(client, stubs, monkeypatch):
    monkeypatch.setenv(FLAG, "enforce")
    resp = await client.post(f"{REAP}/purchases", body(), identity=mint())
    assert resp.status_code == 404 and "not_available_on_this_rail" in resp.text, resp.text


# ── prepare, resume: refused at the door; recover and the GETs: always open ──────────────────────────────────

@pytest.mark.parametrize("path", ["/purchases/prepare", "/purchases/rp_0123456789abcdef01234567/resume"])
async def test_prepare_and_resume_need_the_identity(client, stubs, monkeypatch, path):
    monkeypatch.setenv(FLAG, "enforce")
    payload = {"item_source": "cart_link", "merchant_domain": "example.myshopify.com", "product_key": "pk_1",
               "variant_id": "49922977038613", "quantity": 1, "market_country": "US"} \
        if path.endswith("prepare") else body()
    refused = await client.post(REAP + path, payload)
    assert _gateway_required(refused), refused.text
    passed = await client.post(REAP + path, payload, identity=mint())
    # Through the gate, the handler's own answer (the Reap rail is dark in this suite).
    assert passed.status_code == 404 and "not_available_on_this_rail" in passed.text, passed.text


async def test_recover_and_every_get_stay_open_under_enforce(client, stubs, monkeypatch, reap_door_open):
    pid = (await client.post(BASE, body())).json()["purchase_id"]
    monkeypatch.setenv(FLAG, "enforce")
    recovered = await client.post(f"{REAP}/purchases/recover", body())
    assert recovered.status_code == 409 and "opened_on_another_rail" in recovered.text, recovered.text
    for url in (f"{BASE}/{pid}", BASE, f"{REAP}/purchases", f"{REAP}/purchases/rp_0123456789abcdef01234567"):
        resp = await client.get(url)
        assert resp.status_code != 403, (url, resp.text)
    assert (await client.get(f"{BASE}/{pid}")).status_code == 200


# ── shadow ───────────────────────────────────────────────────────────────────────────────────────────────────

async def test_shadow_never_refuses_and_logs_one_warning_line_per_call(client, stubs, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv(FLAG, "shadow")
    secret_key = "ak_live_" + "a" * 64
    opened = await client.post(BASE, body(idempotency_key="idem-secret-123"),
                               headers={"X-API-Key": secret_key})
    assert opened.status_code == 202, opened.text
    pid = opened.json()["purchase_id"]
    token = mint()
    ok = await client.post(BASE, body(idempotency_key="idem-secret-456"), identity=token,
                           headers={"X-Checkout-Token": "ct_secret_value"})
    assert ok.status_code == 202, ok.text
    bad = mint(aud=OPS_AUDIENCE)
    assert (await client.post(f"{REAP}/purchases/prepare", {"x": 1}, identity=bad)).status_code != 403

    lines = _lines(caplog)
    assert [(_field(r, "route"), _field(r, "verdict"), _field(r, "outcome"), _field(r, "credential"))
            for r in lines] == [
        ("purchases.create", "missing", "would_refuse", "agent_key"),
        ("purchases.create", "ok", "pass", "checkout_token"),
        ("reap.prepare", "wrong_audience", "would_refuse", "other"),
    ]
    assert all(r.levelno == logging.WARNING and _field(r, "mode") == "shadow" for r in lines)
    assert all(_field(r, "agent_id") == AGENT for r in lines)
    # Nothing a caller sent that is a secret, or the buyer's, or the purchase's.
    everything = _our_text(caplog)
    for leaked in (token, bad, token.split(".")[2], secret_key, "ct_secret_value", "idem-secret-123",
                   "idem-secret-456", pid, EMAIL, ADDRESS["addressLine1"], ADDRESS["lastName"], ADDRESS["phone"]):
        assert leaked not in everything, leaked
    assert channel.verdict_counts() == {
        ("purchases.create", "shadow", "missing", "would_refuse"): 1,
        ("purchases.create", "shadow", "ok", "pass"): 1,
        ("reap.prepare", "shadow", "wrong_audience", "would_refuse"): 1,
    }


async def test_nothing_secret_is_logged_under_enforce_either(client, stubs, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    await client.post(BASE, body(idempotency_key="idem-secret-789"))
    monkeypatch.setenv(FLAG, "enforce")
    bad = mint(email=OTHER_SA)
    await client.post(BASE, body(idempotency_key="idem-secret-789"), identity=bad)   # a replay
    await client.post(BASE, body(idempotency_key="idem-secret-000"), identity=bad)   # a refusal
    everything = _our_text(caplog)
    for leaked in (bad, "idem-secret-789", "idem-secret-000", EMAIL, ADDRESS["addressLine1"]):
        assert leaked not in everything, leaked


# ── cost: warm = no network, no threadpool; cold = bounded ───────────────────────────────────────────────────

async def test_with_warm_certs_the_check_has_no_threadpool_hop_and_no_fetch(client, stubs, monkeypatch, gateway):
    monkeypatch.setenv(FLAG, "enforce")
    gw.prewarm_certs()
    assert len(gateway) == 1

    async def _no_threadpool(*a, **k):  # pragma: no cover
        raise AssertionError("a warm check went to the threadpool")

    monkeypatch.setattr(channel, "run_in_threadpool", _no_threadpool)
    for n in range(3):
        resp = await client.post(BASE, body(idempotency_key=f"warm-{n}"), identity=mint())
        assert resp.status_code == 202, resp.text
    assert len(gateway) == 1


async def test_a_cold_check_that_hangs_is_a_bounded_timeout(client, stubs, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="utils.purchase_gateway_channel")
    monkeypatch.setenv(FLAG, "enforce")

    hang, answered = 30, threading.Event()

    def _hang(token):
        answered.wait(hang)
        raise AssertionError("should have been abandoned")

    monkeypatch.setattr(gw, "verify_purchase_gateway_identity", _hang)
    started = time.monotonic()
    try:
        resp = await client.post(BASE, body(), identity=mint())
        elapsed = time.monotonic() - started
    finally:
        answered.set()
    assert _gateway_required(resp)
    # Answered while the verifier still hung. How much sooner is the machine's speed, not the bound (pinned below).
    assert elapsed < hang, f"the check took {elapsed:.2f}s"
    assert [_field(r, "verdict") for r in _lines(caplog)][0] == "timeout"


def test_the_ceiling_is_well_inside_the_gateways_budget():
    # The gateway's Reap client spends at most 2000 ms on the whole call.
    assert channel.VERIFY_TIMEOUT_SECONDS <= 1.0


@pytest.mark.parametrize("raised,verdict", [
    (MemoryError("anything"), "error"),
    (gw._Refused("certs_unavailable"), "certs_unavailable"),
    (gw._Refused("certs_fetch_rate_limited"), "certs_unavailable"),
    (gw._Refused("something_new"), "invalid"),
])
async def test_every_failure_of_the_verifier_fails_closed(monkeypatch, raised, verdict):
    def _raise(token):
        raise raised

    monkeypatch.setattr(gw, "verify_purchase_gateway_identity", _raise)
    assert (await channel.verify(mint()))[:2] == (verdict, None)


async def test_a_verifier_that_returns_no_mapping_is_an_error(monkeypatch):
    monkeypatch.setattr(gw, "verify_purchase_gateway_identity", lambda token: "yes")
    assert (await channel.verify(mint()))[:2] == ("error", None)


async def test_a_cold_cache_with_no_certs_is_certs_unavailable(monkeypatch):
    def _down(url):
        raise OSError("unreachable")

    monkeypatch.setattr(gw, "_http_fetch_certs", _down)
    assert (await channel.verify(mint()))[:2] == ("certs_unavailable", None)


# ── the door_live proof reuses the identity ──────────────────────────────────────────────────────────────────

def test_the_header_is_the_door_live_proofs_header():
    assert channel.GATEWAY_IDENTITY_HEADER == door_live.GATEWAY_IDENTITY_HEADER


def test_the_identity_header_is_redacted_from_request_logs():
    """The token is a bearer credential until it expires: the request-logging middleware never writes it."""
    from middleware.structured_logging import REDACTED_HEADER_NAMES, redact_headers

    assert channel.GATEWAY_IDENTITY_HEADER.lower() in REDACTED_HEADER_NAMES
    token = mint()
    for spelling in (channel.GATEWAY_IDENTITY_HEADER, channel.GATEWAY_IDENTITY_HEADER.lower(),
                     channel.GATEWAY_IDENTITY_HEADER.upper()):
        out = redact_headers({spelling: token, "Accept": "application/json"})
        assert out == {spelling: "[REDACTED]", "Accept": "application/json"}
        assert token not in repr(out)


async def test_from_gateway_reuses_a_verified_identity_without_verifying_again(monkeypatch):
    class _State:
        pass

    def _never(*a, **k):  # pragma: no cover
        raise AssertionError("verified twice")

    monkeypatch.setattr(gw, "verify_gateway_identity", _never)
    monkeypatch.setattr(gw, "verify_purchase_gateway_identity", _never)
    state = _State()
    setattr(state, channel._STATE_IDENTITY, {"role": gw.GATEWAY_IDENTITY_ROLE, "email": GATEWAY_SA})
    assert await door_live.from_gateway({}, state=state) is True
    # No identity on the state (dial off, or refused): its own path, unchanged.
    assert await door_live.from_gateway({}, state=_State()) is False
    assert await door_live.from_gateway({}) is False


def test_the_create_hands_its_request_state_to_from_gateway():
    # The create's attempt lives in `_create_attempt` (shared with a product selection's approve), handed this request.
    assert "_create_attempt(\n            request=request," in inspect.getsource(unified_routes.create_purchase)
    src = _attempt_body()
    assert "door_live_proof.from_gateway(request.headers, state=request.state)" in src


def _attempt_body():
    """`_create_attempt` only makes the purchase-access snapshot fresh (migration 333's table read once; it writes and
    opens nothing), scopes the store budget to the caller's agent and hands every argument to
    `_create_attempt_scoped`, the attempt's body: pinned here, so the scans below read the whole attempt."""
    wrapper = inspect.getsource(unified_routes._create_attempt)
    assert [line.strip() for line in wrapper.splitlines() if "await " in line] == [
        "await purchase_access.ensure_fresh()", "return await _create_attempt_scoped(**kwargs)"]
    return inspect.getsource(unified_routes._create_attempt_scoped)


async def test_the_dependency_stores_the_identity_only_when_it_verified(client, stubs, monkeypatch):
    seen = []
    original = door_live.from_gateway

    async def _spy(headers, *, state=None):
        seen.append(channel.verified_identity(state))
        return await original(headers, state=state)

    monkeypatch.setattr(door_live, "from_gateway", _spy)
    monkeypatch.setenv(door_live.A2A_DOOR_LIVE_PROOF_ENABLED_ENV, "1")
    monkeypatch.setenv(FLAG, "shadow")
    read = {"source": "ucp_lookup_catalog"}
    await client.post(BASE, body(variant_id="49922977038613", door_read=read), identity=mint())
    await client.post(BASE, body(variant_id="49922977038613", door_read=read, idempotency_key="k2"),
                      identity=mint(email=OTHER_SA))
    assert [s["email"] if s else None for s in seen] == [GATEWAY_SA, None]


# ── every POST is gated or allowlisted ───────────────────────────────────────────────────────────────────────

#: POST routes on the two purchase routers that are deliberately NOT behind the gate. Adding one here is a
#: decision, not a fix: it must open nothing.
_SEL = "/agent/internal/commerce/product-selections/{selection_id}"
_INTERNAL_PAGE = ("the AgenPas page's server-to-server call: the internal key (X-Internal-Key, constant-time) and the "
                  "row's own agent; the buyer is bound by the gateway's selection token, never by a caller here")
UNGATED_POSTS = {
    "/agent/v2/commerce/reap/purchases/recover": "read-only lookup of the caller's own attempt; opens nothing",
    f"{_SEL}/state": _INTERNAL_PAGE + "; a draft or cancel of the row, opens nothing",
    f"{_SEL}/quote": _INTERNAL_PAGE + "; the preview's price check, writes only the row's quote, opens nothing",
    f"{_SEL}/eligibility": _INTERNAL_PAGE + "; read-only, opens nothing",
    # OPENS A PURCHASE, on the INTERNAL key, not the gateway identity: the partner's create (gated below) stored the
    # agent and the buyer's owner hash, and approve opens through `_create_attempt`, every gate of the partner create
    # but the identity, which the page's server-to-server call cannot carry.
    f"{_SEL}/approve": _INTERNAL_PAGE + "; OPENS the A2A purchase through the partner create's own `_create_attempt`",
}
EXPECTED_GATED = {
    "/agent/v2/commerce/purchases": "purchases.create",
    "/agent/v2/commerce/purchases/prepare": "purchases.prepare",
    "/agent/v2/commerce/purchases/{purchase_id}/delivery-details": "purchases.delivery_details",
    "/agent/v2/commerce/reap/purchases": "reap.create",
    "/agent/v2/commerce/reap/purchases/prepare": "reap.prepare",
    "/agent/v2/commerce/reap/purchases/{purchase_id}/resume": "reap.resume",
    "/agent/v2/commerce/product-selections": "product_selections.create",
}


def _channel_dependencies(dependant) -> list:
    found = []
    for sub in dependant.dependencies:
        if channel.channel_route(sub.call):
            found.append(sub)
        found.extend(_channel_dependencies(sub))
    return found


def _routes():
    # The product-selection routers too: the approve opens a purchase (be#3145 review).
    for router in (unified_routes.router, reap_routes.router, selection_routes.partner_router,
                   selection_routes.internal_router):
        for route in router.routes:
            if isinstance(route, APIRoute):
                yield route


def test_every_post_on_the_purchase_routers_is_gated_or_allowlisted():
    seen_gated = {}
    for route in _routes():
        gates = _channel_dependencies(route.dependant)
        if "POST" in route.methods:
            if route.path in UNGATED_POSTS:
                assert not gates, f"{route.path} is allowlisted but gated"
                continue
            assert len(gates) == 1, (
                f"POST {route.path} opens or continues a purchase without the gateway-only dependency: add "
                f"dependencies=[Depends(require_gateway_channel(...))], or allowlist it here with a reason")
            seen_gated[route.path] = channel.channel_route(gates[0].call)
        else:
            assert not gates, f"{sorted(route.methods)} {route.path} must stay open"
    assert seen_gated == EXPECTED_GATED
    assert set(UNGATED_POSTS) <= {r.path for r in _routes() if "POST" in r.methods}, "a stale allowlist entry"


def test_the_gate_runs_after_the_agent_is_authenticated():
    for route in _routes():
        for gate in _channel_dependencies(route.dependant):
            assert get_agent_context in [d.call for d in gate.dependencies], route.path


def test_only_the_two_creates_defer_their_refusal():
    src = {"purchases": inspect.getsource(unified_routes), "reap": inspect.getsource(reap_routes)}
    deferring = re.findall(r"require_gateway_channel\(\s*(\S+), agent_context=Depends\(get_agent_context\), defer_for_replay=True\)",
                           src["purchases"] + src["reap"])
    assert len(re.findall(r"require_gateway_channel\(", src["purchases"] + src["reap"])) == 6
    assert sorted(deferring) == ["_GATEWAY_CREATE_ROUTE", "_GATEWAY_ROUTE"]
    endpoints = {r.path: r.endpoint for r in _routes() if "POST" in r.methods}  # the mounted handlers (the suite's stubs swap module names)
    # The A2A create's body is `_create_attempt` (shared with the product-selection approve, Chance fix plan step 4):
    # the mounted handler must hand over to it, and the lookup-then-settle order is pinned there.
    assert "_create_attempt(\n            request=request," in inspect.getsource(endpoints["/agent/v2/commerce/purchases"])
    create_src = inspect.getsource(endpoints["/agent/v2/commerce/purchases"])
    attempt_src = _attempt_body()
    reap_src = inspect.getsource(endpoints["/agent/v2/commerce/reap/purchases"])
    # (name, where the lookup and its settle sit, the whole create: the handler's refusal branch settles too)
    for name, body_src, whole in (("purchases", attempt_src, create_src + attempt_src), ("reap", reap_src, reap_src)):
        lookup = body_src.index("_replayed_purchase_id(")
        settle = body_src.index("gateway_channel.settle_deferred(")
        assert lookup < settle, f"{name}: the deferred refusal must be settled after the key lookup"
        # ... and before anything else the create decides.
        assert whole.count("gateway_channel.settle_deferred(") == 2, name


# ── review round 1: a newly published key, the open points, warm = cache-only, off = untouched ──────────────

class _Rotating:
    """Google's certs document, served from here and COUNTED, with the thread each fetch ran on."""

    def __init__(self):
        self.certs = {KID: _pem("gateway")[1]}
        self.calls = 0
        self.threads = []

    def __call__(self, url):
        import threading
        self.calls += 1
        self.threads.append(threading.get_ident())
        return dict(self.certs)


@pytest.fixture
def rotating(monkeypatch):
    server = _Rotating()
    monkeypatch.setattr(gw, "_http_fetch_certs", server)
    return server


async def test_a_newly_published_key_verifies_on_its_first_token(rotating, monkeypatch, caplog):
    import threading
    caplog.set_level(logging.WARNING, logger="utils.purchase_gateway_channel")
    gw.prewarm_certs()                                   # warm with the first key only (on this thread: not counted)
    assert rotating.calls == 1
    rotating.threads.clear()
    rotating.certs["kid-2"] = _pem("gateway-2")[1]       # Google publishes a second key
    verdict, identity, path = await channel.verify(mint(key="gateway-2", kid="kid-2"))
    assert (verdict, path) == ("ok", "kid_refresh") and identity["email"] == GATEWAY_SA
    assert rotating.calls == 2, "the new key cost exactly one fetch"
    assert threading.get_ident() not in rotating.threads, "the fetch ran on the event loop's thread"
    # And from then on the warm path answers it, with no fetch.
    assert (await channel.verify(mint(key="gateway-2", kid="kid-2")))[::2] == ("ok", "warm")
    assert rotating.calls == 2


async def test_a_newly_published_key_opens_the_purchase_on_the_first_call(client, stubs, monkeypatch, rotating,
                                                                          caplog):
    caplog.set_level(logging.WARNING, logger="utils.purchase_gateway_channel")
    monkeypatch.setenv(FLAG, "enforce")
    gw.prewarm_certs()
    rotating.certs["kid-2"] = _pem("gateway-2")[1]
    resp = await client.post(BASE, body(), identity=mint(key="gateway-2", kid="kid-2"))
    assert resp.status_code == 202, resp.text
    [line] = _lines(caplog)
    assert (_field(line, "verdict"), _field(line, "path")) == ("ok", "kid_refresh")


async def test_stranger_kids_cost_at_most_one_refresh_per_interval(rotating):
    gw.prewarm_certs()
    for n in range(6):
        verdict, _, path = await channel.verify(mint(key="stranger", kid=f"stranger-{n}"))
        assert (verdict, path) == ("invalid", "kid_refresh")
    assert rotating.calls == 2, f"stranger kids made {rotating.calls - 1} refreshes"


async def test_a_warm_verify_is_cache_only_and_never_fetches(rotating, monkeypatch):
    gw.prewarm_certs()
    seen = []
    real = gw.verify_purchase_gateway_identity

    def _spy(token):
        seen.append(gw._cache_only_active())
        return real(token)

    monkeypatch.setattr(gw, "verify_purchase_gateway_identity", _spy)
    monkeypatch.setattr(gw, "certs_ttl_seconds", lambda: 0.0)  # past the TTL: a non-cache-only verify WOULD fetch

    def _no_fetch_here(url):  # pragma: no cover - the warm path must never fetch
        raise AssertionError("the warm path fetched")

    monkeypatch.setattr(gw, "_http_fetch_certs", _no_fetch_here)
    monkeypatch.setattr(gw._certs_cache, "_refresh_in_background", lambda *a, **k: None)
    assert (await channel.verify(mint()))[::2] == ("ok", "warm")
    assert seen == [True], "the warm verify did not run in cache-only mode"


async def test_off_reads_no_header_and_writes_no_request_state(monkeypatch):
    from fastapi import Depends, FastAPI  # `Request` is module-level: the annotation is resolved from there

    def _never(*a, **k):  # pragma: no cover
        raise AssertionError("read while the dial is off")

    monkeypatch.setattr(channel, "_identity_token", _never)
    monkeypatch.setattr(channel, "credential_class", _never)
    monkeypatch.setattr(channel, "verify", _never)

    async def _agent():
        return CALLER

    mini = FastAPI()

    @mini.post("/p", dependencies=[Depends(channel.require_gateway_channel(
        "test.p", agent_context=Depends(_agent), defer_for_replay=True))])
    async def _p(request: Request):
        return {"state": sorted(k for k in vars(request.state).get("_state", {}) if k.startswith("purchase_gateway"))}

    transport = httpx.ASGITransport(app=mini)
    async with _REAL_ASYNC_CLIENT(transport=transport, base_url="http://test") as http:
        resp = await http.post("/p", headers={IDH: mint()})
    assert resp.status_code == 200 and resp.json() == {"state": []}


@pytest.fixture
def settle_skipped(monkeypatch):
    """A FUTURE BUG simulated: a path that never settles the deferred refusal."""
    monkeypatch.setattr(channel, "settle_deferred", lambda *a, **k: None)


async def test_the_a2a_open_point_refuses_an_unverified_request_that_skipped_the_settle(
        client, stubs, monkeypatch, settle_skipped, caplog):
    caplog.set_level(logging.WARNING, logger="utils.purchase_gateway_channel")
    monkeypatch.setenv(FLAG, "enforce")
    resp = await client.post(BASE, body())
    assert _gateway_required(resp), resp.text
    assert stubs.clicks == [], "the open point must come before the first write"
    await _nothing_written()
    assert [_field(r, "outcome") for r in _lines(caplog)][-1] == "refused_at_open_point"
    # Control: the same request through the gateway opens.
    assert (await client.post(BASE, body(), identity=mint())).status_code == 202


async def test_the_reap_open_point_refuses_an_unverified_request_that_skipped_the_settle(
        client, stubs, monkeypatch, reap_door_open, settle_skipped):
    minted = []

    async def _buyer_id_for(**kw):
        minted.append(kw)
        raise reap_routes.svc.PurchaseRefused("buyer_unlinked")  # stop here: the control only needs to arrive

    monkeypatch.setattr(reap_routes, "_buyer_id_for", _buyer_id_for)
    monkeypatch.setenv(FLAG, "enforce")
    # Control first: through the gateway, this request reaches the buyer mint (the open point is on its path).
    control = await client.post(f"{REAP}/purchases", body(idempotency_key="reap-ctl"), identity=mint())
    assert len(minted) == 1, control.text
    resp = await client.post(f"{REAP}/purchases", body(idempotency_key="reap-new"))
    assert _gateway_required(resp), resp.text
    assert len(minted) == 1, "an unverified request reached the buyer mint"


async def test_the_reap_hand_off_from_the_a2a_door_is_refused_at_the_reap_open_point(
        client, stubs, monkeypatch, reap_door_open, settle_skipped):
    import test_agent_commerce_purchase_create as create_suite

    monkeypatch.setattr(reap_routes, "start_reap_purchase", create_suite._REAL_START_REAP)
    minted = []

    async def _buyer_id_for(**kw):
        minted.append(kw)
        raise reap_routes.svc.PurchaseRefused("buyer_unlinked")

    monkeypatch.setattr(reap_routes, "_buyer_id_for", _buyer_id_for)
    monkeypatch.setenv(FLAG, "enforce")
    ctl = await client.post(BASE, body(idempotency_key="h-ctl", payment_preference={"rail": "reap"}), identity=mint())
    assert len(minted) == 1, ctl.text
    resp = await client.post(BASE, body(idempotency_key="h-new", payment_preference={"rail": "reap"}))
    assert _gateway_required(resp), resp.text
    assert len(minted) == 1


async def test_a_verified_or_shadow_request_is_never_refused_at_an_open_point(client, stubs, monkeypatch,
                                                                             settle_skipped):
    monkeypatch.setenv(FLAG, "shadow")
    assert (await client.post(BASE, body())).status_code == 202
    monkeypatch.setenv(FLAG, "enforce")
    assert (await client.post(BASE, body(idempotency_key="k-2"), identity=mint())).status_code == 202


def test_every_purchase_write_on_these_routes_sits_behind_an_open_point():
    """The open points are where these routes first write for a NEW purchase. Pinned by source, so a new write path
    added above them, or an open point removed, fails here."""
    a2a = inspect.getsource(unified_routes._commit_a2a_selection)
    assert a2a.index("gateway_channel.refuse_at_open_point(") < a2a.index("await issue_click(") \
        < a2a.index("a2a_ledger.create_purchase(") < a2a.index("live_link.save(")
    # The open point is unconditional and its request is required: a caller cannot leave it out.
    assert re.search(r"\n    gateway_channel\.refuse_at_open_point\(request, ", a2a)
    assert inspect.signature(unified_routes._commit_a2a_selection).parameters["request"].default \
        is inspect.Parameter.empty
    assert inspect.signature(unified_routes._open_a2a_purchase).parameters["request"].default \
        is inspect.Parameter.empty
    # Every selection (the known item's live read, the live connected-Shopify one and the indexed loader's) opens
    # only through it, with the request.
    opener = inspect.getsource(unified_routes._open_a2a_purchase)
    for write in ("issue_click(", "a2a_ledger.create_purchase(", "_claim_idempotency_key(", "live_link.save("):
        assert write not in opener, write
    calls = opener.split("_commit_a2a_selection(")[1:]
    assert len(calls) == 3 and all("request=request" in re.split(r"\n {4,8}\)", call)[0] for call in calls)
    # The Shop Pay rail's create (ADR-036) is the unified door's other open point: the same rule, before its writes.
    shop_pay = inspect.getsource(unified_routes._open_shop_pay_purchase)
    point = shop_pay.index("gateway_channel.refuse_at_open_point(")
    assert re.search(r"\n    gateway_channel\.refuse_at_open_point\(request, ", shop_pay)
    for write in ("await issue_click(", "sp_ledger.create_purchase(", "_claim_idempotency_key("):
        assert point < shop_pay.index(write), write
    assert inspect.signature(unified_routes._open_shop_pay_purchase).parameters["request"].default \
        is inspect.Parameter.empty
    endpoints = {r.path: r.endpoint for r in _routes() if "POST" in r.methods}
    reap = inspect.getsource(endpoints["/agent/v2/commerce/reap/purchases"])
    point = reap.index("gateway_channel.refuse_at_open_point(")
    for write in ("await _buyer_id_for(", "await _record_cart_link_click(", "svc.start_purchase(",
                  "_record_purchase_parent("):
        assert point < reap.index(write), write
    # The create's body is `_create_attempt` (Chance fix plan step 4); the handler hands it the request.
    assert "_create_attempt(\n            request=request," in inspect.getsource(endpoints["/agent/v2/commerce/purchases"])
    create = _attempt_body()
    assert "request=request" in create[create.index("_open_a2a_purchase("):]


# ── the link preview and the URL create (the tagged link lane: indexed, and live connected-Shopify) ─────────────

PREPARE = f"{BASE}/prepare"
LINK_URL = f"https://{SHOP}/products/gloss"
LIVE_STORE = {"merchant_domain": SHOP, "shop_domain": SHOP, "store_id": "store_live", "merchant_id": "merch_live"}
#: A missing identity and every kind of one that does not verify (the verdicts are pinned above, per kind).
REFUSED_IDENTITIES = [
    pytest.param(lambda: None, id="missing"),
    pytest.param(lambda: "not-a-token", id="not-a-token"),
    pytest.param(lambda: mint(key="stranger"), id="unpublished-key"),
    pytest.param(lambda: mint(email=OTHER_SA), id="other-account"),
    pytest.param(lambda: mint(aud=OPS_AUDIENCE), id="ops-audience"),
]


def _preview_body() -> Dict[str, Any]:
    return {"item_source": "cart_link", "merchant_domain": SHOP, "product_url": LINK_URL, "variant_id": VARIANT,
            "quantity": 1, "market_country": "US"}


@pytest.fixture
def link_lane(monkeypatch, stubs):
    """The tagged link lane on (the preview's and the tagged create's dials: the create suite's own stubs). `arm_live()`
    connects the store for the live Shopify read, whose Storefront call (`select_unseen`) is a COUNTING stand-in
    returning a fresh selection at the expected price; `save` (the evidence row: migration 318 is not in this suite's
    schema) is counted too. Unarmed, the store is not connected and the indexed loader serves the URL."""
    _link_policy_stubs(monkeypatch)
    lane = SimpleNamespace(reads=[], saved=[], live=False)

    def arm_live():
        monkeypatch.setenv(live_link._SWITCH, "1")
        monkeypatch.setenv(live_link._STORES, json.dumps([LIVE_STORE]))
        lane.live = True

    async def select_unseen(*, store, url, variant, quantity, require_seller):
        lane.reads.append(url)
        require_seller(store.merchant_id)
        return live_link.Selection(
            store=store, product_id="9001", handle="gloss", variant_id=variant, quantity=quantity, unit_minor=2820,
            available=4, brand="Brand A", product_name="Lip Gloss", variant_title="01 Rose",
            observed_at=int(time.time()), started=time.monotonic())

    async def save(purchase_id, selection, click_id):
        selection.require_fresh()
        lane.saved.append(purchase_id)

    monkeypatch.setattr(live_link, "select_unseen", select_unseen)
    monkeypatch.setattr(live_link, "save", save)
    lane.arm_live = arm_live
    return lane


def _forbid_the_preview_handler(monkeypatch):
    """Every read the preview's handler makes first, refused: a 403 must come before any of them."""
    def _never(*a, **k):  # pragma: no cover
        raise AssertionError("the preview handler ran without the gateway")

    async def _never_async(*a, **k):  # pragma: no cover
        raise AssertionError("the preview handler ran without the gateway")

    monkeypatch.setattr(unified_routes, "_link_prepare_enabled", _never)
    monkeypatch.setattr(live_link, "configured_store", _never)
    monkeypatch.setattr(reap_routes, "_resolve_link_for_agent", _never_async)
    monkeypatch.setattr(unified_routes, "_a2a_worker_alive", _never_async)


@pytest.mark.parametrize("token", REFUSED_IDENTITIES)
async def test_enforce_refuses_the_link_preview_before_any_read(client, stubs, monkeypatch, link_lane, caplog, token):
    caplog.set_level(logging.WARNING, logger="utils.purchase_gateway_channel")
    link_lane.arm_live()
    monkeypatch.setenv(FLAG, "enforce")
    with monkeypatch.context() as patches:
        _forbid_the_preview_handler(patches)
        resp = await client.post(PREPARE, _preview_body(), identity=token())
    assert _gateway_required(resp), resp.text
    assert link_lane.reads == [] and stubs.catalog == [] and stubs.clicks == []
    await _nothing_written()
    # Refused at the door, never deferred: the preview has no key and nothing to replay.
    assert [(_field(r, "route"), _field(r, "outcome")) for r in _lines(caplog)] == [("purchases.prepare", "refused")]
    # Control: the same preview through the gateway reaches its handler and answers (the live read, read-only).
    passed = await client.post(PREPARE, _preview_body(), identity=mint())
    assert passed.status_code == 200 and passed.json()["selection"]["variant_id"] == VARIANT, passed.text
    assert link_lane.reads == [LINK_URL] and link_lane.saved == [] and stubs.clicks == []
    await _nothing_written()


@pytest.mark.parametrize("branch", ["indexed", "live"])
@pytest.mark.parametrize("token", REFUSED_IDENTITIES)
async def test_enforce_refuses_a_url_create_before_any_key_row_click_or_storefront_read(
        client, stubs, monkeypatch, link_lane, caplog, branch, token):
    caplog.set_level(logging.WARNING, logger="utils.purchase_gateway_channel")
    if branch == "live":
        link_lane.arm_live()
    monkeypatch.setenv(FLAG, "enforce")
    resp = await client.post(BASE, _policy_body(), identity=token())
    assert _gateway_required(resp), resp.text
    assert link_lane.reads == [] and link_lane.saved == [], "a Storefront read or an evidence row without the gateway"
    assert stubs.catalog == [] and stubs.clicks == [] and stubs.reap == []
    await _nothing_written()
    assert [_field(r, "outcome") for r in _lines(caplog)] == ["deferred", "refused_after_replay_lookup"]
    # Control: the same request through the gateway opens on its branch.
    opened = await client.post(BASE, _policy_body(), identity=mint())
    assert opened.status_code == 202 and opened.json()["purchase_id"].startswith("ap_"), opened.text
    assert len(stubs.clicks) == 1
    if branch == "live":
        assert link_lane.reads == [LINK_URL] and link_lane.saved == [opened.json()["purchase_id"]]
        assert stubs.catalog == [], "the live branch never reads the indexed loader"
    else:
        assert link_lane.reads == [] and link_lane.saved == [] and len(stubs.catalog) == 1


@pytest.mark.parametrize("branch", ["indexed", "live"])
async def test_shadow_logs_the_link_preview_and_the_url_create_and_refuses_neither(
        client, stubs, monkeypatch, link_lane, caplog, branch):
    caplog.set_level(logging.WARNING, logger="utils.purchase_gateway_channel")
    if branch == "live":
        link_lane.arm_live()
        preview = await client.post(PREPARE, _preview_body())
        assert preview.status_code == 200, preview.text
    monkeypatch.setenv(FLAG, "shadow")
    if branch == "live":
        assert (await client.post(PREPARE, _preview_body())).json() == preview.json()
    opened = await client.post(BASE, _policy_body())
    assert opened.status_code == 202, opened.text
    expected = ([("purchases.prepare", "missing", "would_refuse")] if branch == "live" else []) \
        + [("purchases.create", "missing", "would_refuse")]
    assert [(_field(r, "route"), _field(r, "verdict"), _field(r, "outcome")) for r in _lines(caplog)] == expected
    assert len(stubs.clicks) == 1


@pytest.mark.parametrize("branch", ["indexed", "live"])
async def test_off_leaves_the_link_preview_and_the_url_create_untouched(
        client, stubs, monkeypatch, link_lane, caplog, branch):
    caplog.set_level(logging.DEBUG, logger="utils.purchase_gateway_channel")

    def _never(*a, **k):  # pragma: no cover
        raise AssertionError("verified while the dial is off")

    monkeypatch.setattr(gw, "verify_purchase_gateway_identity", _never)
    monkeypatch.setattr(gw, "purchase_gateway_identity_enabled", _never)
    if branch == "live":
        link_lane.arm_live()
        preview = await client.post(PREPARE, _preview_body(), identity="not-a-token")
        assert preview.status_code == 200, preview.text
    opened = await client.post(BASE, _policy_body(), identity="not-a-token")
    assert opened.status_code == 202, opened.text
    assert _lines(caplog) == [] and channel.verdict_counts() == {}


@pytest.mark.parametrize("branch", ["indexed", "live"])
async def test_the_a2a_open_point_refuses_both_url_selections_that_skipped_the_settle(
        client, stubs, monkeypatch, link_lane, settle_skipped, caplog, branch):
    """A FUTURE BUG simulated (`settle_skipped`): the request reaches the selection anyway. Both the live
    connected-Shopify selection and the indexed loader's meet `_commit_a2a_selection`'s open point before the click,
    the purchase, the key and the evidence row."""
    caplog.set_level(logging.WARNING, logger="utils.purchase_gateway_channel")
    if branch == "live":
        link_lane.arm_live()
    monkeypatch.setenv(FLAG, "enforce")
    resp = await client.post(BASE, _policy_body())
    assert _gateway_required(resp), resp.text
    # It did reach its selection (the bug), and stopped at the open point.
    if branch == "live":
        assert link_lane.reads == [LINK_URL] and stubs.catalog == []
    else:
        assert link_lane.reads == [] and len(stubs.catalog) == 1
    assert stubs.clicks == [] and link_lane.saved == []
    await _nothing_written()
    assert [_field(r, "outcome") for r in _lines(caplog)][-1] == "refused_at_open_point"


def test_the_selection_approve_is_reached_only_with_the_internal_key():
    """The allowlisted approve (and its siblings) sit behind the internal router's own key check, at the router."""
    from fastapi.params import Depends as _Depends  # noqa: F401
    calls = [d.dependency for d in selection_routes.internal_router.dependencies]
    assert selection_routes._require_internal_key in calls and selection_routes._enabled in calls
    approve = [r for r in selection_routes.internal_router.routes if r.path.endswith("/approve")]
    assert len(approve) == 1 and "POST" in approve[0].methods

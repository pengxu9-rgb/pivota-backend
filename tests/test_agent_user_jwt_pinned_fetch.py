"""services/agent_user_jwt.py fetches JWKS URLs through services/pinned_fetch.py in its production mode.

A registered issuer's ``jwks_uri`` is fetched again at use time, long after registration checked it; a DNS change
since then (rebinding) must not reach an internal address. The fetch goes through the REAL pinned fetcher here:
test_pinned_fetch.py's ``net`` fixture stubs ``socket.getaddrinfo`` for the test names and carries the
connection to a local TLS server, so the address rules, the pin, the deadline and the cap all run. Nothing leaves
the machine.

Production mode keeps every address rule but leaves out the two sandbox-only rules: a JWKS on a Pivota or AgenPaz
host (a first-party issuer) must keep working in production.
"""

from __future__ import annotations

import asyncio
import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt import algorithms

import services.agent_user_jwt as mod
from services import pinned_fetch as pf
from services.agent_user_jwt import AgentUserJwtError, verify_agent_user_jwt, verify_agent_user_jwt_for_agent

from test_pinned_fetch import NAME, PUBLIC  # noqa: E402
from test_pinned_fetch import net  # noqa: F401,E402

AGENT = "agent_minds"
ISS = "https://id.minds.example"
GLOBAL_ISS = "https://global.example"
JWKS_URI = "https://%s/.well-known/jwks.json" % NAME
FIRST_PARTY_HOST = "jwks.pivota.cc"  # a Pivota host: the sandbox's mode refuses it by name; production must not
FIRST_PARTY_URI = "https://%s/.well-known/jwks.json" % FIRST_PARTY_HOST
_ENV = ("AGENT_USER_JWKS_JSON", "AGENT_USER_JWKS_URL", "AGENT_USER_JWKS_FILE", "AGENT_USER_JWT_ISSUER",
        "AGENT_USER_JWT_ISSUERS", "AGENT_USER_JWT_AUDIENCE", "AGENT_USER_JWT_ALGS", "AGENT_USER_JWKS_HTTP_TIMEOUT_SECONDS",
        "AGENT_USER_JWKS_TTL_SECONDS", "AGENT_IDENTITY_RESERVED_ISSUERS", "MCP_OAUTH_AS_ISSUER",
        pf.REFUSED_LB_IP_DIGESTS_ENV)

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_JWK = json.loads(algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
_JWK.update({"kid": "k1", "use": "sig", "alg": "RS256"})
JWKS_DOC = {"keys": [_JWK]}


def _token(iss=ISS, kid="k1", aud="pivota", alg="RS256", key=KEY):
    now = int(time.time())
    return jwt.encode({"iss": iss, "sub": "u-1", "aud": aud, "iat": now, "exp": now + 60}, key=key, algorithm=alg,
                      headers={"kid": kid})


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)
    mod._JWKS_CACHE.clear()
    mod._JWKS_LAST_REFRESH.clear()
    yield
    mod._JWKS_CACHE.clear()
    mod._JWKS_LAST_REFRESH.clear()


def _bind(monkeypatch, jwks_uri=JWKS_URI):
    import db.agent_identity_issuers as store

    row = {"issuer": ISS, "jwks_uri": jwks_uri, "audience": "pivota", "algs": ["RS256"], "authorized_party": None,
           "required_scopes": None}

    async def get_active_issuer(agent_id, issuer):
        return row if (agent_id, issuer) == (AGENT, ISS) else None

    monkeypatch.setattr(store, "get_active_issuer", get_active_issuer)


@pytest.fixture
def served(net, monkeypatch):
    server, dns, connected = net
    server.body = json.dumps(JWKS_DOC).encode("utf-8")
    dns.answers[FIRST_PARTY_HOST] = [[PUBLIC]]
    return server, dns, connected


# --- the federated (registered issuer) fetch ------------------------------------------------------------------


async def test_a_registered_issuer_verifies_through_the_pinned_fetch(served, monkeypatch):
    server, dns, connected = served
    _bind(monkeypatch)
    ident = await verify_agent_user_jwt_for_agent(_token(), AGENT)
    assert ident.federated_agent_id == AGENT
    assert ident.subject == "u-1" and ident.issuer == ISS
    assert dns.calls == [NAME] and connected == [(PUBLIC, 443)] and server.sni == [NAME]


async def test_a_first_party_jwks_host_keeps_working_in_production(served, monkeypatch):
    """jwks.pivota.cc is a prod-reference name: the sandbox mode refuses it, production's mode fetches it. Even
    with the refused LB digest setting naming its address (that setting binds the sandbox only)."""
    server, dns, connected = served
    monkeypatch.setenv(pf.REFUSED_LB_IP_DIGESTS_ENV, pf.lb_ip_digest(PUBLIC))
    _bind(monkeypatch, FIRST_PARTY_URI)
    assert (await verify_agent_user_jwt_for_agent(_token(), AGENT)).subject == "u-1"
    assert connected == [(PUBLIC, 443)] and server.sni == [FIRST_PARTY_HOST]


@pytest.mark.parametrize("answer", [["10.0.0.5"], ["169.254.169.254"], ["127.0.0.1"], ["100.64.0.9"], ["fd00::1"],
                                    ["::ffff:10.0.0.5"], ["64:ff9b::a9fe:a9fe"], [PUBLIC, "10.0.0.5"]])
async def test_a_registered_name_rebound_to_an_internal_address_is_refused(served, monkeypatch, answer):
    _, dns, connected = served
    dns.answers[NAME] = [answer]
    _bind(monkeypatch)
    with pytest.raises(AgentUserJwtError) as info:
        await verify_agent_user_jwt_for_agent(_token(), AGENT)
    assert str(info.value) == mod.FETCH_FAILED  # one message, whatever the reason
    assert connected == []


async def test_a_jwks_uri_that_redirects_is_refused_opaquely(served, monkeypatch):
    server, _, _ = served
    server.mode = "redirect"
    _bind(monkeypatch)
    with pytest.raises(AgentUserJwtError) as info:
        await verify_agent_user_jwt_for_agent(_token(), AGENT)
    assert str(info.value) == "Failed to fetch JWKS"
    assert len(server.requests) == 1


async def test_the_body_cap_is_jwks_max_bytes(served, monkeypatch):
    server, _, _ = served
    _bind(monkeypatch)
    pad = {"keys": [_JWK], "pad": ""}
    base = len(json.dumps(pad).encode("utf-8"))
    pad["pad"] = "x" * (mod.JWKS_MAX_BYTES - base)
    server.body = json.dumps(pad).encode("utf-8")
    assert len(server.body) == mod.JWKS_MAX_BYTES > pf.MAX_BODY_BYTES  # bigger than the sandbox's cap: still read
    assert (await verify_agent_user_jwt_for_agent(_token(), AGENT)).subject == "u-1"
    mod._JWKS_CACHE.clear()
    server.body += b" "
    with pytest.raises(AgentUserJwtError, match="^Failed to fetch JWKS$"):
        await verify_agent_user_jwt_for_agent(_token(), AGENT)
    assert mod.JWKS_MAX_BYTES == 256 * 1024


@pytest.mark.parametrize("body,message", [(b"not json", "Invalid JWKS JSON"), (b"\xff\xfe", "Invalid JWKS JSON"),
                                          (b'{"keys": {}}', "Invalid JWKS format"), (b"[]", "Invalid JWKS format")])
async def test_a_body_that_is_not_a_key_set_keeps_its_message(served, monkeypatch, body, message):
    server, _, _ = served
    server.body = body
    _bind(monkeypatch)
    with pytest.raises(AgentUserJwtError, match=message):
        await verify_agent_user_jwt_for_agent(_token(), AGENT)


async def test_the_cache_still_serves_within_its_ttl(served, monkeypatch):
    _, dns, connected = served
    _bind(monkeypatch)
    for _ in range(3):
        assert (await verify_agent_user_jwt_for_agent(_token(), AGENT)).subject == "u-1"
    assert dns.calls == [NAME] and len(connected) == 1


# --- the deadline -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("raw,want", [(None, 5.0), ("2.5", 2.5), ("0", 5.0), ("-3", 5.0), ("nan", 5.0), ("inf", 5.0),
                                      ("garbage", 5.0), ("600", pf.MAX_DEADLINE_SECONDS), ("30", 30.0)])
async def test_the_timeout_setting_is_the_whole_fetchs_deadline(monkeypatch, raw, want):
    seen = []

    async def fake_fetch(url, *, refuse_prod_targets, deadline, max_bytes):
        seen.append((url, refuse_prod_targets, deadline, max_bytes))
        return json.dumps(JWKS_DOC).encode("utf-8")

    monkeypatch.setattr(pf, "fetch", fake_fetch)
    if raw is not None:
        monkeypatch.setenv("AGENT_USER_JWKS_HTTP_TIMEOUT_SECONDS", raw)
    _bind(monkeypatch)
    assert (await verify_agent_user_jwt_for_agent(_token(), AGENT)).subject == "u-1"
    assert seen == [(JWKS_URI, False, want, mod.JWKS_MAX_BYTES)]


async def test_a_slow_jwks_is_cut_at_the_deadline(served, monkeypatch):
    server, _, _ = served
    server.mode = "slow"
    monkeypatch.setenv("AGENT_USER_JWKS_HTTP_TIMEOUT_SECONDS", "0.5")
    _bind(monkeypatch)
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(AgentUserJwtError, match="^Failed to fetch JWKS$"):
        await verify_agent_user_jwt_for_agent(_token(), AGENT)
    assert loop.time() - started < 2.0


# --- the global (env) JWKS URL --------------------------------------------------------------------------------


def _global_url(monkeypatch, url=JWKS_URI):
    monkeypatch.setenv("AGENT_USER_JWKS_URL", url)
    monkeypatch.setenv("AGENT_USER_JWT_ISSUER", GLOBAL_ISS)
    monkeypatch.setenv("AGENT_USER_JWT_AUDIENCE", "pivota")


async def test_the_global_jwks_url_is_fetched_pinned_inside_the_loop(served, monkeypatch):
    server, dns, connected = served
    _global_url(monkeypatch)
    ident = await verify_agent_user_jwt_for_agent(_token(iss=GLOBAL_ISS), None)
    assert ident.federated_agent_id is None
    assert ident.issuer == GLOBAL_ISS
    assert dns.calls == [NAME] and connected == [(PUBLIC, 443)]
    await verify_agent_user_jwt_for_agent(_token(iss=GLOBAL_ISS), None)
    assert dns.calls == [NAME]  # cached, as the synchronous loader cached it (same key)
    assert ("url:" + JWKS_URI) in mod._JWKS_CACHE


async def test_a_global_jwks_name_rebound_to_an_internal_address_is_refused(served, monkeypatch):
    _, dns, connected = served
    dns.answers[NAME] = [["169.254.169.254"]]
    _global_url(monkeypatch)
    with pytest.raises(AgentUserJwtError, match="^Failed to fetch JWKS$"):
        await verify_agent_user_jwt_for_agent(_token(iss=GLOBAL_ISS), None)
    assert connected == []


async def test_a_global_token_with_a_refused_alg_or_bad_header_causes_no_fetch(served, monkeypatch):
    _, dns, connected = served
    _global_url(monkeypatch)
    hs = jwt.encode({"iss": GLOBAL_ISS, "sub": "u", "aud": "pivota"}, key="k" * 32, algorithm="HS256")
    with pytest.raises(AgentUserJwtError, match="Unsupported JWT alg"):
        await verify_agent_user_jwt_for_agent(hs, None)
    with pytest.raises(AgentUserJwtError, match="Invalid JWT header"):
        await verify_agent_user_jwt_for_agent("not-a-jwt", None)
    assert dns.calls == [] and connected == []


async def test_an_unknown_global_kid_refreshes_at_most_once_per_window(served, monkeypatch):
    _, dns, connected = served
    _global_url(monkeypatch)
    for i in range(4):
        with pytest.raises(AgentUserJwtError):
            await verify_agent_user_jwt_for_agent(_token(iss=GLOBAL_ISS, kid="random-%d" % i), None)
    assert len(connected) == 2  # the first fetch and one refresh; the rest hit the cap


async def test_a_global_json_jwks_still_needs_no_network(monkeypatch):
    async def never(*a, **k):
        raise AssertionError("no fetch for a JSON JWKS")

    monkeypatch.setattr(pf, "fetch", never)
    monkeypatch.setenv("AGENT_USER_JWKS_JSON", json.dumps(JWKS_DOC))
    monkeypatch.setenv("AGENT_USER_JWT_ISSUER", GLOBAL_ISS)
    monkeypatch.setenv("AGENT_USER_JWT_AUDIENCE", "pivota")
    assert (await verify_agent_user_jwt_for_agent(_token(iss=GLOBAL_ISS), None)).issuer == GLOBAL_ISS


async def test_a_missing_global_configuration_keeps_its_message(monkeypatch):
    with pytest.raises(AgentUserJwtError, match="Missing JWKS configuration"):
        await verify_agent_user_jwt_for_agent(_token(iss=GLOBAL_ISS), None)


def test_the_synchronous_verifier_fetches_a_url_pinned_when_no_loop_runs(monkeypatch):
    seen = []

    async def fake_fetch(url, *, refuse_prod_targets, deadline, max_bytes):
        seen.append((url, refuse_prod_targets, max_bytes))
        return json.dumps(JWKS_DOC).encode("utf-8")

    monkeypatch.setattr(pf, "fetch", fake_fetch)
    _global_url(monkeypatch)
    assert verify_agent_user_jwt(_token(iss=GLOBAL_ISS)).issuer == GLOBAL_ISS
    assert seen == [(JWKS_URI, False, mod.JWKS_MAX_BYTES)]


async def test_the_synchronous_verifier_refuses_a_url_inside_a_running_loop(monkeypatch):
    async def never(*a, **k):
        raise AssertionError("the loop must not be blocked on a fetch")

    monkeypatch.setattr(pf, "fetch", never)
    _global_url(monkeypatch)
    with pytest.raises(AgentUserJwtError, match="^Failed to fetch JWKS$"):
        verify_agent_user_jwt(_token(iss=GLOBAL_ISS))


def test_no_plain_http_client_is_left_in_the_verifier():
    from pathlib import Path

    source = Path(mod.__file__).read_text("utf-8")
    assert "httpx" not in source and "urllib.request" not in source and "aiohttp" not in source
    assert source.count("pinned_fetch.fetch(") == 1 and "refuse_prod_targets=False" in source

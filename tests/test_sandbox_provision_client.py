"""services/sandbox_provision_client.py: production's signed calls to the sandbox's provision service (design rev
2.3, 4.1-4.2). The sandbox is an httpx.MockTransport; signing is a local EC key, or a fake KMS REST answer for
the KMS path. No network."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import Prehashed

from services import sandbox_provision_client as sp
from services import sandbox_provision_contract as c

NOW = 1_800_000_000
PRIV = ec.generate_private_key(ec.SECP256R1())
PEM = PRIV.public_key().public_bytes(serialization.Encoding.PEM,
                                     serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")
PUBLIC_KEYS = c.load_public_keys([PEM])
AGENT = "agent_0123456789abcdef"
KEY = "ak_test_" + "ab" * 32
PREFIX = KEY[:12]
SUB = "u:42"
KMS_VERSION = "projects/example-kms-project/locations/global/keyRings/portal/cryptoKeys/provision/cryptoKeyVersions/3"


def local_signer(data: bytes) -> bytes:
    return PRIV.sign(data, ec.ECDSA(hashes.SHA256()))


class Sandbox:
    """Records each request; answers (status, json-able or bytes) from `answer`, or raises it."""

    def __init__(self, answer=(200, {}), delay=0.0, location=None):
        self.answer = answer
        self.location = location
        self.delay = delay
        self.requests = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.delay:
            await asyncio.sleep(self.delay)
        if isinstance(self.answer, Exception):
            raise self.answer
        status, body = self.answer
        content = body if isinstance(body, bytes) else json.dumps(body).encode()
        headers = {"content-type": "application/json"}
        if self.location:
            headers["location"] = self.location
        return httpx.Response(status, content=content, headers=headers)


def client(sandbox: Sandbox, *, signer=local_signer, kid="7", deadline=sp.REQUEST_DEADLINE_SECONDS):
    return sp.SandboxProvisionClient(base_url="https://sandbox.example.test", signer=signer, kid=kid,
                                     transport=httpx.MockTransport(sandbox), deadline=deadline,
                                     clock=lambda: NOW)


def verify(request: httpx.Request, op: str):
    auth = request.headers["authorization"]
    assert auth.startswith(c.BEARER)
    return c.verify(auth[len(c.BEARER):], body=request.content, op=op, public_keys=PUBLIC_KEYS, now=NOW)


# --- what is sent -----------------------------------------------------------------------------------------


async def test_the_request_is_signed_over_exactly_the_bytes_sent():
    sb = Sandbox((200, {"result": "created", "agent_id": AGENT, "key": KEY, "key_id": 9, "prefix": PREFIX}))
    await client(sb).agent_create(sub=SUB, name="My app", idempotency_key="app:" + "a" * 40)
    (req,) = sb.requests
    assert req.method == "POST"
    assert str(req.url) == "https://sandbox.example.test/_provision/v1/agent.create"
    assert req.content == c.canonical_json({"name": "My app", "idempotency_key": "app:" + "a" * 40})
    verified = verify(req, "agent.create")
    assert verified.sub == SUB and verified.op == "agent.create"
    header = json.loads(c.b64url_decode(req.headers["authorization"].split(" ", 1)[1].split(".")[0]))
    assert header == {"alg": "ES256", "typ": "JWT", "kid": "7"}


@pytest.mark.parametrize("op,call,body", [
    ("key.list", lambda cl: cl.key_list(sub=SUB, agent_id=AGENT), {"agent_id": AGENT}),
    ("key.create", lambda cl: cl.key_create(sub=SUB, agent_id=AGENT, idempotency_key="key:12345678"),
     {"agent_id": AGENT, "idempotency_key": "key:12345678"}),
    ("key.revoke", lambda cl: cl.key_revoke(sub=SUB, agent_id=AGENT, key_id=5), {"agent_id": AGENT, "key_id": 5}),
    ("issuer.put", lambda cl: cl.issuer_put(sub=SUB, agent_id=AGENT, registration={
        "issuer": "https://idp.example", "jwks_uri": "https://idp.example/jwks", "audience": "aud",
        "algs": None, "authorized_party": None, "required_scopes": None}),
     {"agent_id": AGENT, "issuer": "https://idp.example", "jwks_uri": "https://idp.example/jwks", "audience": "aud"}),
    ("issuer.delete", lambda cl: cl.issuer_delete(sub=SUB, agent_id=AGENT, issuer_id=4),
     {"agent_id": AGENT, "issuer_id": 4}),
    ("readiness.get", lambda cl: cl.readiness_get(sub=SUB, agent_id=AGENT), {"agent_id": AGENT}),
])
async def test_each_op_posts_its_own_path_and_canonical_body(op, call, body):
    sb = Sandbox(sp.SandboxProvisionError("x"))  # the answer does not matter here
    with pytest.raises(sp.SandboxProvisionError):
        await call(client(sb))
    (req,) = sb.requests
    assert req.url.path == c.op_path(op)
    assert req.content == c.canonical_json(body)
    assert verify(req, op).op == op


async def test_a_token_for_one_op_does_not_verify_on_another():
    sb = Sandbox((200, {"keys": []}))
    await client(sb).key_list(sub=SUB, agent_id=AGENT)
    with pytest.raises(c.TokenRefused, match="wrong_op"):
        verify(sb.requests[0], "key.revoke")


async def test_no_redirect_is_followed():
    sb = Sandbox((302, {}), location="https://sandbox.example.test/elsewhere")
    with pytest.raises(sp.SandboxProvisionError) as e:
        await client(sb).key_list(sub=SUB, agent_id=AGENT)
    assert e.value.code == sp.BAD_RESPONSE and len(sb.requests) == 1


async def test_an_oversized_body_is_refused_before_signing_or_sending():
    signed = []
    sb = Sandbox((200, {}))
    big = {"issuer": "x" * (c.MAX_BODY_BYTES + 1), "jwks_uri": "https://a", "audience": "a"}
    with pytest.raises(sp.SandboxProvisionError) as e:
        await client(sb, signer=lambda d: signed.append(d) or local_signer(d)).issuer_put(
            sub=SUB, agent_id=AGENT, registration=big)
    assert e.value.code == sp.TOO_LARGE and not signed and not sb.requests


@pytest.mark.parametrize("bad", ["agent_123", "AGENT_0123456789ABCDEF", "", None])
async def test_a_malformed_sandbox_agent_id_is_never_sent(bad):
    sb = Sandbox((200, {"keys": []}))
    with pytest.raises(ValueError):
        await client(sb).key_list(sub=SUB, agent_id=bad)
    assert not sb.requests


# --- answers ----------------------------------------------------------------------------------------------


async def test_agent_create_created_carries_the_key_once():
    sb = Sandbox((200, {"result": "created", "agent_id": AGENT, "key": KEY, "key_id": 9, "prefix": PREFIX}))
    got = await client(sb).agent_create(sub=SUB, name="n", idempotency_key="app:12345678")
    assert (got.result, got.agent_id, got.key_id, got.key, got.prefix) == ("created", AGENT, 9, KEY, PREFIX)
    assert KEY not in repr(got)


async def test_agent_create_already_done_has_no_key():
    sb = Sandbox((200, {"result": "already_done", "agent_id": AGENT, "key_id": 9}))
    got = await client(sb).agent_create(sub=SUB, name="n", idempotency_key="app:12345678")
    assert (got.result, got.agent_id, got.key_id, got.key, got.prefix) == ("already_done", AGENT, 9, None, None)


async def test_key_create_answers():
    sb = Sandbox((200, {"result": "created", "key": KEY, "key_id": 11, "prefix": PREFIX}))
    got = await client(sb).key_create(sub=SUB, agent_id=AGENT, idempotency_key="key:12345678")
    assert (got.result, got.agent_id, got.key, got.key_id) == ("created", AGENT, KEY, 11)
    sb.answer = (200, {"result": "already_done", "agent_id": AGENT, "key_id": 11})
    got = await client(sb).key_create(sub=SUB, agent_id=AGENT, idempotency_key="key:12345678")
    assert (got.result, got.key) == ("already_done", None)


async def test_key_list_and_readiness_and_revoke_and_issuers():
    rows = [{"key_id": 1, "prefix": PREFIX, "status": "active", "created_at": "2026-12-11T00:00:00Z",
             "last_used": None}]
    assert await client(Sandbox((200, {"keys": rows}))).key_list(sub=SUB, agent_id=AGENT) == [
        sp.KeyInfo(key_id=1, prefix=PREFIX, status="active", created_at="2026-12-11T00:00:00Z", last_used=None)]
    ready = await client(Sandbox((200, {"issuer_registered": True, "test_purchase_completed": False}))).readiness_get(
        sub=SUB, agent_id=AGENT)
    assert ready == sp.Readiness(issuer_registered=True, test_purchase_completed=False)
    assert await client(Sandbox((200, {"result": "revoked"}))).key_revoke(sub=SUB, agent_id=AGENT, key_id=1) is None
    put = await client(Sandbox((200, {"result": "registered", "issuer_id": 3, "extra": "dropped"}))).issuer_put(
        sub=SUB, agent_id=AGENT, registration={"issuer": "i", "jwks_uri": "j", "audience": "a"})
    assert put == {"result": "registered", "issuer_id": 3}


@pytest.mark.parametrize("call,answer", [
    # created without a key, with a key that is not a test key, with a prefix that is not the key's
    ("agent", {"result": "created", "agent_id": AGENT, "key_id": 9, "prefix": PREFIX}),
    ("agent", {"result": "created", "agent_id": AGENT, "key": "ak_live_" + "ab" * 32, "key_id": 9, "prefix": "ak_live_ab"}),
    ("agent", {"result": "created", "agent_id": AGENT, "key": KEY, "key_id": 9, "prefix": "ak_test_ff"}),
    ("agent", {"result": "created", "agent_id": AGENT, "key": KEY, "key_id": 9, "prefix": KEY}),
    ("agent", {"result": "created", "agent_id": AGENT, "key": KEY, "key_id": 9, "prefix": KEY[:21]}),
    # a repeat that carries a key, an unknown result, a bad agent id, a bad key id
    ("agent", {"result": "already_done", "agent_id": AGENT, "key_id": 9, "key": KEY}),
    ("agent", {"result": "made", "agent_id": AGENT, "key_id": 9}),
    ("agent", {"result": "already_done", "agent_id": "agent_x", "key_id": 9}),
    ("agent", {"result": "already_done", "agent_id": AGENT, "key_id": True}),
    ("agent", {"result": "already_done", "agent_id": AGENT, "key_id": "9"}),
    ("agent", {"result": "already_done", "agent_id": AGENT, "key_id": 0}),
    # key.create naming another agent
    ("key", {"result": "already_done", "agent_id": "agent_ffffffffffffffff", "key_id": 9}),
    ("list", {"keys": "none"}),
    ("list", {"keys": [{"key_id": 1, "prefix": PREFIX, "status": "active", "created_at": None, "last_used": 5}]}),
    ("list", {"keys": [{"key_id": 1, "prefix": "", "status": "active", "created_at": None, "last_used": None}]}),
    ("ready", {"issuer_registered": "yes", "test_purchase_completed": False}),
    ("ready", {"issuer_registered": True}),
    ("revoke", {"result": "done"}),
    ("revoke", []),
    ("issuer_put", {"result": "removed", "issuer_id": 3}),
    ("issuer_put", {"result": "ok", "issuer_id": 3}),
    ("issuer_delete", {"result": "registered", "issuer_id": 3}),
    ("issuer_delete", {"result": "removed", "issuer_id": 0}),
])
async def test_an_answer_off_its_shape_is_bad_response(call, answer):
    cl = client(Sandbox((200, answer)))
    calls = {
        "agent": lambda: cl.agent_create(sub=SUB, name="n", idempotency_key="app:12345678"),
        "key": lambda: cl.key_create(sub=SUB, agent_id=AGENT, idempotency_key="key:12345678"),
        "list": lambda: cl.key_list(sub=SUB, agent_id=AGENT),
        "ready": lambda: cl.readiness_get(sub=SUB, agent_id=AGENT),
        "revoke": lambda: cl.key_revoke(sub=SUB, agent_id=AGENT, key_id=1),
        "issuer_put": lambda: cl.issuer_put(sub=SUB, agent_id=AGENT, registration={"issuer": "i", "jwks_uri": "j",
                                                                                   "audience": "a"}),
        "issuer_delete": lambda: cl.issuer_delete(sub=SUB, agent_id=AGENT, issuer_id=3),
    }
    with pytest.raises(sp.SandboxProvisionError) as e:
        await calls[call]()
    assert e.value.code == sp.BAD_RESPONSE


async def test_a_non_json_or_oversized_answer_is_bad_response():
    for body in (b"<html>", b"\xff\xfe", b"", b"[]", b"null"):
        with pytest.raises(sp.SandboxProvisionError) as e:
            await client(Sandbox((200, body))).key_list(sub=SUB, agent_id=AGENT)
        assert e.value.code == sp.BAD_RESPONSE
    # A well-formed answer one byte over the cap: refused for its size alone.
    pad = sp.MAX_ANSWER_BYTES - len(json.dumps({"keys": [], "pad": ""}))
    fits = {"keys": [], "pad": "x" * pad}
    assert await client(Sandbox((200, fits))).key_list(sub=SUB, agent_id=AGENT) == []
    with pytest.raises(sp.SandboxProvisionError) as e:
        await client(Sandbox((200, dict(fits, pad="x" * (pad + 1))))).key_list(sub=SUB, agent_id=AGENT)
    assert e.value.code == sp.BAD_RESPONSE


@pytest.mark.parametrize("status,body,code", [
    (401, {"error": "unauthorized"}, "unauthorized"),
    (403, {"error": "not_owner"}, "not_owner"),
    (404, {"detail": "Not Found"}, sp.SANDBOX_OFF),
    (409, {"error": "too_many_agents"}, "too_many_agents"),
    (409, {"error": "too_many_keys"}, "too_many_keys"),
    (409, {"error": "idempotency_key_reused"}, "idempotency_key_reused"),
    (409, {"error": "replayed"}, "replayed"),
    (409, {"error": "replay"}, sp.BAD_RESPONSE),
    (409, {"error": "issuer_taken"}, "issuer_taken"),
    (409, {"error": "something_new"}, sp.BAD_RESPONSE),
    (409, b"not json", sp.BAD_RESPONSE),
    (413, {"error": "too_large"}, sp.TOO_LARGE),
    (422, {"error": "invalid_jwks_uri"}, "invalid_jwks_uri"),
    (422, {"error": "invalid_required_scopes"}, "invalid_required_scopes"),
    (422, {"error": "jwks_unreachable"}, "jwks_unreachable"),
    (422, {"error": "invalid_request"}, "invalid_request"),
    (422, {"error": "invalid_JWKS"}, "invalid_request"),
    (422, {"error": "invalid_" + "x" * 41}, "invalid_request"),
    (422, {"error": "something_else"}, "invalid_request"),
    (422, {"error": 5}, "invalid_request"),
    (422, b"oops", "invalid_request"),
    (404, {"error": "key_not_found"}, "key_not_found"),
    (404, {"error": "issuer_not_found"}, "issuer_not_found"),
    (404, {"error": "agent_not_found"}, sp.BAD_RESPONSE),
    (404, {"error": None, "detail": "Not Found"}, sp.BAD_RESPONSE),
    (404, b"<html>not here</html>", sp.SANDBOX_OFF),
    (400, {"error": "bad_request"}, sp.BAD_RESPONSE),
    (429, {"error": "slow_down"}, "slow_down"),
    (400, {"error": "x"}, sp.BAD_RESPONSE),
    (500, {}, sp.SANDBOX_UNAVAILABLE),
    (502, b"bad gateway", sp.SANDBOX_UNAVAILABLE),
    (503, {}, sp.SANDBOX_UNAVAILABLE),
])
async def test_refusals_map_to_codes(status, body, code):
    with pytest.raises(sp.SandboxProvisionError) as e:
        await client(Sandbox((status, body))).key_list(sub=SUB, agent_id=AGENT)
    assert e.value.code == code and e.value.status == status


@pytest.mark.parametrize("exc", [httpx.ConnectError("refused"), httpx.ReadTimeout("slow"),
                                 httpx.RemoteProtocolError("eof")])
async def test_transport_failures_are_sandbox_unavailable(exc):
    with pytest.raises(sp.SandboxProvisionError) as e:
        await client(Sandbox(exc)).key_list(sub=SUB, agent_id=AGENT)
    assert e.value.code == sp.SANDBOX_UNAVAILABLE


async def test_the_deadline_covers_the_whole_exchange():
    sb = Sandbox((200, {"keys": []}), delay=1.0)
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(sp.SandboxProvisionError) as e:
        await client(sb, deadline=0.2).key_list(sub=SUB, agent_id=AGENT)
    assert e.value.code == sp.SANDBOX_UNAVAILABLE
    assert loop.time() - started < 0.9


def test_the_default_deadline_is_five_seconds():
    assert sp.REQUEST_DEADLINE_SECONDS == 5.0
    assert client(Sandbox())._deadline == 5.0


async def test_a_failing_signer_sends_nothing():
    def broken(_):
        raise RuntimeError("kms down")

    sb = Sandbox((200, {"keys": []}))
    with pytest.raises(sp.SandboxProvisionError) as e:
        await client(sb, signer=broken).key_list(sub=SUB, agent_id=AGENT)
    assert e.value.code == sp.SIGNER_UNAVAILABLE and not sb.requests


async def test_a_slow_signer_is_cut_off_at_its_deadline():
    import time as _time

    sb = Sandbox((200, {"keys": []}))
    cl = sp.SandboxProvisionClient(base_url="https://sandbox.example.test",
                                   signer=lambda d: _time.sleep(1.0) or local_signer(d), kid="7",
                                   transport=httpx.MockTransport(sb), sign_deadline=0.2, clock=lambda: NOW)
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(sp.SandboxProvisionError) as e:
        await cl.key_list(sub=SUB, agent_id=AGENT)
    assert e.value.code == sp.SIGNER_UNAVAILABLE and loop.time() - started < 0.9 and not sb.requests


# --- the KMS signer ---------------------------------------------------------------------------------------


class FakeCreds:
    def __init__(self, valid=True):
        self.valid = valid
        self.token = "ya29.fake-access-token" if valid else None
        self.refreshed = 0

    def refresh(self, _request):
        self.refreshed += 1
        self.valid, self.token = True, "ya29.fake-access-token"


class FakeKms:
    """Cloud KMS asymmetricSign over REST: signs the sha256 digest it is sent with the local key."""

    def __init__(self, **over):
        self.over = over
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content)
        digest = base64.b64decode(body["digest"]["sha256"])
        assert str(sp.crc32c(digest)) == body["digestCrc32c"]
        der = PRIV.sign(digest, ec.ECDSA(Prehashed(hashes.SHA256())))
        answer = {"name": KMS_VERSION, "signature": base64.b64encode(der).decode(),
                  "signatureCrc32c": str(sp.crc32c(der)), "verifiedDigestCrc32c": True,
                  "protectionLevel": "HSM"}
        answer.update(self.over.get("answer", {}))
        return httpx.Response(self.over.get("status", 200), json=answer)


def kms_signer(kms, creds=None):
    return sp.KmsSigner(KMS_VERSION, credentials=creds or FakeCreds(), transport=httpx.MockTransport(kms))


async def test_kms_signature_turns_into_a_token_the_sandbox_verifies():
    kms, creds = FakeKms(), FakeCreds()
    signer = kms_signer(kms, creds)
    assert signer.kid == "3"
    sb = Sandbox((200, {"keys": []}))
    await client(sb, signer=signer, kid=signer.kid).key_list(sub=SUB, agent_id=AGENT)
    (kreq,) = kms.requests
    assert str(kreq.url) == sp.KMS_API + KMS_VERSION + ":asymmetricSign"
    assert kreq.headers["authorization"] == "Bearer ya29.fake-access-token"
    token = sb.requests[0].headers["authorization"][len(c.BEARER):]
    signing_input = token.rsplit(".", 1)[0].encode("ascii")
    sent_digest = base64.b64decode(json.loads(kreq.content)["digest"]["sha256"])
    assert sent_digest == hashlib.sha256(signing_input).digest()
    assert verify(sb.requests[0], "key.list").sub == SUB
    assert json.loads(c.b64url_decode(token.split(".")[0]))["kid"] == "3"


def test_kms_refreshes_invalid_credentials():
    creds = FakeCreds(valid=False)
    der = kms_signer(FakeKms(), creds)(b"abc.def")
    assert creds.refreshed == 1
    PRIV.public_key().verify(der, b"abc.def", ec.ECDSA(hashes.SHA256()))


@pytest.mark.parametrize("over", [
    {"status": 403},
    {"status": 500},
    {"answer": {"verifiedDigestCrc32c": False}},
    {"answer": {"verifiedDigestCrc32c": None}},
    {"answer": {"name": KMS_VERSION.replace("/3", "/4")}},
    {"answer": {"signatureCrc32c": "1"}},
    {"answer": {"signature": "not base64!"}},
    {"answer": {"signature": base64.b64encode(b"\x30\x02\x01\x01").decode(),
                "signatureCrc32c": str(sp.crc32c(b"\x30\x02\x01\x01"))}},
    {"answer": {"signature": None}},
])
def test_any_kms_fault_is_signer_unavailable(over):
    with pytest.raises(sp.SandboxProvisionError) as e:
        kms_signer(FakeKms(**over))(b"abc.def")
    assert e.value.code == sp.SIGNER_UNAVAILABLE


def test_kms_credentials_that_fail_are_signer_unavailable():
    class Broken(FakeCreds):
        def refresh(self, _request):
            raise RuntimeError("metadata server says no")

    with pytest.raises(sp.SandboxProvisionError) as e:
        kms_signer(FakeKms(), Broken(valid=False))(b"abc.def")
    assert e.value.code == sp.SIGNER_UNAVAILABLE


def test_crc32c_matches_the_published_check_value():
    assert sp.crc32c(b"123456789") == 0xE3069283
    assert sp.crc32c(b"") == 0


# --- configuration ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("value,on", [("true", True), ("True", False), ("1", False), ("yes", False),
                                      (" true", False), ("true ", False), ("", False), (None, False)])
def test_only_exactly_true_turns_the_routes_on(value, on):
    env = {} if value is None else {sp.ENABLED_ENV: value}
    assert sp.portal_provision_enabled(env) is on


@pytest.mark.parametrize("name", [
    "", "projects/p/locations/global/keyRings/r/cryptoKeys/k",
    KMS_VERSION.replace("/3", "/0"), KMS_VERSION + "/", KMS_VERSION + "x", "x" + KMS_VERSION,
    KMS_VERSION.replace("cryptoKeyVersions", "cryptoKeyVersion"),
])
def test_a_malformed_kms_key_name_is_not_configured(name):
    with pytest.raises(sp.SandboxProvisionError) as e:
        sp.kid_for_key_version(name)
    assert e.value.code == sp.NOT_CONFIGURED
    with pytest.raises(sp.SandboxProvisionError) as e:
        sp.client_from_env({sp.KMS_KEY_ENV: name})
    assert e.value.code == sp.NOT_CONFIGURED


def test_client_from_env_defaults_to_the_sandbox_origin():
    cl = sp.client_from_env({sp.KMS_KEY_ENV: KMS_VERSION})
    assert cl.base_url == "https://sandbox.mcp.pivota.cc" and cl._kid == "3"
    assert sp.client_from_env({sp.KMS_KEY_ENV: KMS_VERSION, sp.URL_ENV: "https://other.example.test/"}).base_url == \
        "https://other.example.test"


@pytest.mark.parametrize("url", ["http://sandbox.mcp.pivota.cc", "https://u:p@sandbox.mcp.pivota.cc",
                                 "https://sandbox.mcp.pivota.cc:8443", "https://sandbox.mcp.pivota.cc/x",
                                 "https://sandbox.mcp.pivota.cc?a=1", "https://sandbox.mcp.pivota.cc#f",
                                 "https://", "sandbox.mcp.pivota.cc", "https://a\\@sandbox.mcp.pivota.cc"])
def test_the_url_must_be_a_bare_https_origin(url):
    with pytest.raises(sp.SandboxProvisionError) as e:
        sp.normalize_base_url(url)
    assert e.value.code == sp.NOT_CONFIGURED


# --- never logged -----------------------------------------------------------------------------------------


async def test_no_key_token_prefix_or_signature_reaches_a_log(caplog):
    caplog.set_level(logging.DEBUG)
    kms = FakeKms()
    signer = kms_signer(kms)
    sb = Sandbox((200, {"result": "created", "agent_id": AGENT, "key": KEY, "key_id": 9, "prefix": PREFIX}))
    cl = client(sb, signer=signer, kid=signer.kid)
    await cl.agent_create(sub=SUB, name="Secret Name", idempotency_key="app:12345678")
    for status in (409, 500):
        sb.answer = (status, {"error": "too_many_agents", "key": KEY})
        with pytest.raises(sp.SandboxProvisionError):
            await cl.agent_create(sub=SUB, name="Secret Name", idempotency_key="app:12345678")
    token = sb.requests[0].headers["authorization"][len(c.BEARER):]
    secrets_ = [KEY, PREFIX, token, token.split(".")[2], "ya29.fake-access-token", "Secret Name", "app:12345678",
                json.loads(kms.requests[0].content)["digest"]["sha256"]]
    text = "\n".join(r.getMessage() + " " + repr(r.args) for r in caplog.records)
    assert "sandbox_provision op=agent.create outcome=ok status=200" in text
    for s in secrets_:
        assert s not in text

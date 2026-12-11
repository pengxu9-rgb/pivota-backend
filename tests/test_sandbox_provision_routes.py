"""routes/sandbox_provision.py before the database: the dark switch, healthz, the service's own settings, the size
cap and the token (design rev 2.3, 4.1 [C6]). Each refusal here must happen with NO database access, so the
route's database is replaced by an object that fails the test on any use; the ops past step 4 are tested on real
Postgres in tests/test_sandbox_provision_postgres.py.

Requests are driven through the raw ASGI interface where the body matters, so the test controls exactly what
arrives and when (a Content-Length that lies, a body never read).
"""

from __future__ import annotations

import json
import logging
import time

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from services import sandbox_provision_contract as c

PRIV = ec.generate_private_key(ec.SECP256R1())
OTHER = ec.generate_private_key(ec.SECP256R1())


def _pem(priv):
    return priv.public_key().public_bytes(serialization.Encoding.PEM,
                                          serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")


class NoDatabase:
    """Fails the test on any use: these refusals happen before step 4. Every use is also RECORDED, because the
    route answers any exception with an opaque 503, which would hide the AssertionError; the fixture checks the
    record after each test."""

    def __init__(self):
        object.__setattr__(self, "touched", [])

    def __getattr__(self, name):
        self.touched.append(name)
        raise AssertionError("the database was touched (%s)" % name)


@pytest.fixture
def route(monkeypatch):
    from routes import sandbox_provision

    no_db = NoDatabase()
    monkeypatch.setattr(sandbox_provision, "database", no_db)
    monkeypatch.setenv("SANDBOX_PROVISION_ENABLED", "true")
    monkeypatch.setenv("SANDBOX_PROVISION_PUBLIC_KEY_1", _pem(PRIV))
    monkeypatch.delenv("SANDBOX_PROVISION_PUBLIC_KEY_2", raising=False)
    monkeypatch.setenv("SANDBOX_PROVISION_OWNER_SECRET", "s" * 40)
    yield sandbox_provision
    assert no_db.touched == [], "the database was touched before step 4"


def _token(op="key.list", body=b"{}", priv=PRIV, now=None, **over):
    claims = c.build_claims(op=op, sub="u:7", body=body, now=int(now or time.time()), jti="j" * 24)
    claims.update(over)
    return c.sign(claims, lambda data: priv.sign(data, ec.ECDSA(hashes.SHA256())))


async def _asgi(path, *, method="POST", chunks=(b"",), headers=(), receive_forbidden=False):
    """One request through provision_app.app's ASGI callable. Returns (status, headers, json body, chunks read)."""
    import provision_app

    pending = list(chunks)
    read = []

    async def receive():
        if receive_forbidden:
            read.append("FORBIDDEN: the body was read")  # recorded: the route turns any exception into a 503
            raise AssertionError("the body was read")
        if pending:
            chunk = pending.pop(0)
            read.append(chunk)
            return {"type": "http.request", "body": chunk, "more_body": bool(pending)}
        return {"type": "http.disconnect"}

    out = {"status": None, "headers": {}, "body": b""}

    async def send(message):
        if message["type"] == "http.response.start":
            out["status"] = message["status"]
            out["headers"] = {k.decode().lower(): v.decode() for k, v in message["headers"]}
        elif message["type"] == "http.response.body":
            out["body"] += message.get("body", b"")

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
             "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
             "headers": [(k.lower().encode(), v.encode()) for k, v in headers], "client": ("127.0.0.1", 1),
             "server": ("provision.test", 80)}
    await provision_app.app(scope, receive, send)
    return out["status"], out["headers"], json.loads(out["body"] or b"null"), read


async def _post(op, body=b"{}", token=None, extra_headers=()):
    headers = [("content-type", "application/json"), ("content-length", str(len(body)))]
    if token is not None:
        headers.append(("authorization", "Bearer " + token))
    return await _asgi(c.op_path(op), chunks=(body,), headers=headers + list(extra_headers))


# --- dark and healthz -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("value", [None, "", "false", "1", "TRUE", "True", "true ", " true", "yes", "on"])
@pytest.mark.parametrize("op", c.OPS)
async def test_dark_unless_exactly_true_every_op_is_404_before_the_body_or_the_database(route, monkeypatch,
                                                                                      value, op):
    if value is None:
        monkeypatch.delenv("SANDBOX_PROVISION_ENABLED", raising=False)
    else:
        monkeypatch.setenv("SANDBOX_PROVISION_ENABLED", value)
    status, _, body, read = await _asgi(c.op_path(op), headers=[("authorization", "Bearer " + _token(op))],
                                        receive_forbidden=True)
    assert (status, body, read) == (404, {"detail": "Not Found"}, [])


async def test_healthz_answers_with_the_switch_and_no_database(route, monkeypatch):
    for value, want in (("true", True), ("false", False), ("", False)):
        monkeypatch.setenv("SANDBOX_PROVISION_ENABLED", value)
        status, headers, body, _ = await _asgi(c.HEALTHZ_PATH, method="GET")
        assert (status, body) == (200, {"ok": True, "enabled": want})
        assert headers["cache-control"] == "no-store"
    monkeypatch.delenv("SANDBOX_PROVISION_ENABLED")
    assert (await _asgi(c.HEALTHZ_PATH, method="GET"))[2] == {"ok": True, "enabled": False}


async def test_only_post_on_the_op_paths(route):
    assert (await _asgi(c.op_path("key.list"), method="GET"))[0] == 405
    assert (await _asgi("/_provision/v1/key.delete"))[0] == 404
    assert (await _asgi("/_provision/v1/healthz", method="POST"))[0] == 405


# --- the service's own settings -------------------------------------------------------------------------------


@pytest.mark.parametrize("setting,value", [
    ("SANDBOX_PROVISION_PUBLIC_KEY_1", None),
    ("SANDBOX_PROVISION_PUBLIC_KEY_1", ""),
    ("SANDBOX_PROVISION_PUBLIC_KEY_1", "not a pem"),
    ("SANDBOX_PROVISION_PUBLIC_KEY_1", _pem(ec.generate_private_key(ec.SECP384R1()))),
    ("SANDBOX_PROVISION_OWNER_SECRET", None),
    ("SANDBOX_PROVISION_OWNER_SECRET", "s" * 31),
    ("SANDBOX_PROVISION_OWNER_SECRET", " " * 40),
])
async def test_a_missing_or_bad_setting_is_503_before_the_body(route, monkeypatch, setting, value):
    if value is None:
        monkeypatch.delenv(setting)
    else:
        monkeypatch.setenv(setting, value)
    status, headers, body, read = await _asgi(c.op_path("key.list"), receive_forbidden=True,
                                              headers=[("authorization", "Bearer " + _token())])
    assert (status, body, read) == (503, {"error": "unavailable"}, [])


async def test_the_second_slot_verifies_and_a_bad_second_slot_is_loud(route, monkeypatch):
    monkeypatch.setenv("SANDBOX_PROVISION_PUBLIC_KEY_1", "")
    monkeypatch.setenv("SANDBOX_PROVISION_PUBLIC_KEY_2", _pem(PRIV))
    # Verified by slot 2, then step 4 touches the (forbidden) database: proof the token passed.
    with pytest.raises(AssertionError, match="database was touched"):
        await route._serve("key.list", _FakeRequest(b"{}", _token()), {"agent_id": None})
    route.database.touched.clear()
    monkeypatch.setenv("SANDBOX_PROVISION_PUBLIC_KEY_1", _pem(OTHER))
    monkeypatch.setenv("SANDBOX_PROVISION_PUBLIC_KEY_2", "garbage")
    assert (await _post("key.list", token=_token()))[2] == {"error": "unavailable"}


class _FakeRequest:
    def __init__(self, body, token):
        self.headers = {"authorization": "Bearer " + token, "content-length": str(len(body))}
        self._body = body

    async def stream(self):
        yield self._body


# --- size -----------------------------------------------------------------------------------------------------


async def test_a_body_over_16_kib_is_refused_whatever_content_length_says(route):
    chunks = [b"x" * 4096] * 4 + [b"y"]  # 16 KiB + 1, declared as 10 bytes
    status, _, body, read = await _asgi(c.op_path("key.list"), chunks=chunks,
                                        headers=[("content-length", "10"), ("authorization", "Bearer " + _token())])
    assert (status, body) == (413, {"error": "too_large"})
    assert sum(map(len, read)) == c.MAX_BODY_BYTES + 1


async def test_a_body_over_16_kib_with_no_content_length_is_refused(route):
    chunks = [b"x" * 1024] * 17 + [b"never read"]
    status, _, body, read = await _asgi(c.op_path("key.list"), chunks=chunks,
                                        headers=[("authorization", "Bearer " + _token())])
    assert (status, body) == (413, {"error": "too_large"})
    assert len(read) == 17  # stopped at the first chunk past the cap


async def test_a_declared_length_over_16_kib_is_refused_before_reading(route):
    status, _, body, read = await _asgi(c.op_path("key.list"), receive_forbidden=True,
                                        headers=[("content-length", str(c.MAX_BODY_BYTES + 1))])
    assert (status, body, read) == (413, {"error": "too_large"}, [])


async def test_exactly_16_kib_passes_the_size_step(route):
    body = b"x" * c.MAX_BODY_BYTES
    status, _, out, _ = await _post("key.list", body=body, token=_token(body=b"other"))
    assert (status, out) == (401, {"error": "unauthorized"})  # past size, refused at the token


# --- the token: one opaque 401, no database -------------------------------------------------------------------


def _cases():
    body = c.canonical_json({"agent_id": "agent_0123456789abcdef"})
    now = int(time.time())
    return [
        ("no header", body, None),
        ("empty", body, ""),
        ("garbage", body, "a.b.c"),
        ("other key", body, _token(body=body, priv=OTHER)),
        ("wrong op", body, _token(op="key.revoke", body=body)),
        ("tampered body", body + b" ", _token(body=body)),
        ("expired", body, _token(body=body, now=now - 120)),
        ("not yet", body, _token(body=body, now=now + 120)),
        ("wrong aud", body, _token(body=body, aud="someone-else")),
        ("wrong iss", body, _token(body=body, iss="pivota-portal-staging")),
        ("bad sub", body, _token(body=body, sub="42")),
    ]


@pytest.mark.parametrize("name,body,token", _cases(), ids=[case[0] for case in _cases()])
async def test_every_token_failure_is_one_opaque_401_with_no_database(route, caplog, name, body, token):
    caplog.set_level(logging.DEBUG)
    status, headers, out, _ = await _post("key.list", body=body, token=token)
    assert (status, out) == (401, {"error": "unauthorized"})
    assert headers["cache-control"] == "no-store"
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "result=unauthorized" in text
    if token and len(token) > 16:
        assert token not in text and token.split(".")[1] not in text
    assert "u:7" not in text


async def test_a_bearer_needs_the_exact_scheme(route):
    body = c.canonical_json({"agent_id": "agent_0123456789abcdef"})
    for header in ("bearer " + _token(body=body), "Token " + _token(body=body), _token(body=body)):
        status, _, out, _ = await _asgi(c.op_path("key.list"), chunks=(body,), headers=[("authorization", header)])
        assert (status, out) == (401, {"error": "unauthorized"})


async def test_a_good_token_reaches_the_database_only_after_the_checks(route):
    body = c.canonical_json({"agent_id": "agent_0123456789abcdef"})
    with pytest.raises(AssertionError, match="database was touched"):
        await route._serve("key.list", _FakeRequest(body, _token(body=body)), {"agent_id": None})
    route.database.touched.clear()


def test_the_error_table_covers_every_code_the_store_raises():
    import re
    from pathlib import Path

    from db import sandbox_provision_store

    source = Path(sandbox_provision_store.__file__).read_text("utf-8")
    for code in set(re.findall(r'StoreRefused\("([a-z_]+)"\)', source)):
        assert code in route_codes(), code


def route_codes():
    from routes import sandbox_provision

    return set(sandbox_provision._STATUS)


def test_owner_ref_is_hmac_sha256_of_the_sub():
    import hashlib
    import hmac

    from routes import sandbox_provision

    assert sandbox_provision.owner_ref_for(b"k" * 32, "u:1") == hmac.new(b"k" * 32, b"u:1", hashlib.sha256).hexdigest()

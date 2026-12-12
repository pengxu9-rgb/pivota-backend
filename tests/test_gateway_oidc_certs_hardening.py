"""utils/gateway_oidc_auth.py's certs cache, hardened: single-flight, stale-if-error, cache-only, pre-warm.

The same seam as tests/test_ops_gateway_oidc.py: `_http_fetch_certs` is the module's ONE network call, replaced here by
a counting server, and the outbound transport is pinned to something that raises. Every verification below is the
REAL verifier (real RS256 signature, real claims) against a key generated in this process. Fetch counts are MEASURED.

The ops route's own behaviour is tests/test_ops_gateway_oidc.py's; these cases pin what the hardening adds, for every
caller of the cache (the ops route included, which is why most of them go through `verify_gateway_identity`).
"""

from __future__ import annotations

import ast
import logging
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import utils.gateway_oidc_auth as gw  # noqa: E402
import utils.purchase_gateway_channel as channel  # noqa: E402

AUDIENCE = "https://backend.example"
PURCHASE_AUDIENCE = "https://purchases.backend.example"
GATEWAY_SA = "sa-gateway@project.example.iam.gserviceaccount.com"
KID = "hardening-kid"
URL = gw.GOOGLE_OAUTH2_CERTS_URL


@pytest.fixture(scope="module")
def keys():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
    public = key.public_key().public_bytes(serialization.Encoding.PEM,
                                           serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    return private, public


@pytest.fixture
def mint(keys):
    from google.auth import crypt
    from google.auth import jwt as google_jwt

    def _mint(kid: str = KID, **claims: Any) -> str:
        now = int(time.time())
        payload = {"iss": "https://accounts.google.com", "aud": AUDIENCE, "sub": "1", "email": GATEWAY_SA,
                   "email_verified": True, "iat": now - 30, "exp": now + 3600}
        payload.update(claims)
        return google_jwt.encode(crypt.RSASigner.from_string(keys[0], kid), payload).decode()

    return _mint


class _Certs:
    """Google's certs document, served from this process and COUNTED; optionally slow, optionally failing."""

    def __init__(self, public: str):
        self.certs = {KID: public}
        self.calls = 0
        self.failure: Any = None
        self.delay = 0.0
        self.gate: Any = None  # a threading.Event the fetch waits on, when set
        self._lock = threading.Lock()

    def __call__(self, url: str):
        with self._lock:
            self.calls += 1
        if self.gate is not None:
            self.gate.wait(5.0)
        if self.delay:
            time.sleep(self.delay)
        if self.failure is not None:
            raise self.failure
        return dict(self.certs)


@pytest.fixture(autouse=True)
def certs(monkeypatch, keys):
    server = _Certs(keys[1])

    def _never(*a, **k):  # pragma: no cover - must never run
        raise AssertionError("the outbound certs transport was used")

    monkeypatch.setattr(gw, "_http_fetch_certs", server)
    monkeypatch.setattr(gw, "_certs_request", _never, raising=False)
    monkeypatch.setenv(gw.AUDIENCE_ENV, AUDIENCE)
    monkeypatch.setenv(gw.SERVICE_ACCOUNTS_ENV, GATEWAY_SA)
    monkeypatch.delenv(gw.CERTS_TTL_SECONDS_ENV, raising=False)
    gw._reset_warn_state_for_test()
    gw._reset_certs_cache_for_test()
    yield server
    _join_background()
    gw._reset_warn_state_for_test()
    gw._reset_certs_cache_for_test()


@pytest.fixture
def clock(monkeypatch):
    """`time.monotonic` under the test's hand (sync tests only: no event loop runs while it is patched)."""
    now = [time.monotonic()]
    monkeypatch.setattr(gw.time, "monotonic", lambda: now[0])
    return now


def _join_background(timeout: float = 5.0) -> None:
    for thread in list(gw._certs_cache._background.values()):
        thread.join(timeout)


def _refused_code(fn, *args) -> str:
    with pytest.raises(gw._Refused) as caught:
        fn(*args)
    return caught.value.code


# ── single-flight ────────────────────────────────────────────────────────────────────────────────────────────

def test_a_cold_burst_of_verifications_makes_ONE_fetch(certs, mint):
    certs.delay = 0.3  # long enough that every caller arrives while the first fetch is in flight
    token = mint()
    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(gw.verify_gateway_identity, [token] * 12))
    assert all(r["email"] == GATEWAY_SA for r in results)
    assert certs.calls == 1, f"a cold burst of 12 made {certs.calls} fetches"


def test_a_failed_fetch_is_shared_by_everyone_who_waited_on_it(certs, mint):
    certs.delay, certs.failure = 0.3, OSError("unreachable")
    token = mint()

    def _one(_):
        try:
            gw.verify_gateway_identity(token)
        except gw._Refused as refused:
            return refused.code
        return "accepted"

    with ThreadPoolExecutor(max_workers=8) as pool:
        codes = list(pool.map(_one, range(8)))
    assert set(codes) == {"certs_unavailable"}
    assert certs.calls == 1, f"8 waiters on one failing fetch made {certs.calls} fetches"


async def test_the_cold_burst_holds_on_the_ops_route_too(certs, mint):
    import asyncio

    import httpx
    from fastapi import Depends, FastAPI

    app = FastAPI()

    @app.get("/probe")
    async def _probe(principal=Depends(gw.require_admin_or_gateway_identity)):
        return {"ok": True}

    certs.delay = 0.3
    token = mint()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        responses = await asyncio.gather(*[
            client.get("/probe", headers={"Authorization": f"Bearer {token}"}) for _ in range(8)])
    assert [r.status_code for r in responses] == [200] * 8
    assert certs.calls == 1


# ── stale-if-error ───────────────────────────────────────────────────────────────────────────────────────────

def test_past_the_ttl_a_failed_refresh_keeps_verifying_with_the_last_good_document(certs, mint, clock, caplog):
    caplog.set_level(logging.WARNING, logger="utils.gateway_oidc_auth")
    token = mint()
    assert gw.verify_gateway_identity(token)["email"] == GATEWAY_SA
    assert certs.calls == 1

    clock[0] += gw.certs_ttl_seconds() + 1
    certs.failure = OSError("googleapis down")
    assert gw.verify_gateway_identity(token)["email"] == GATEWAY_SA  # stale, not refused
    assert certs.calls == 2, "past the TTL a refresh is attempted"

    # Inside the backoff: the stale copy, and no new attempt.
    for _ in range(5):
        assert gw.verify_gateway_identity(token)["email"] == GATEWAY_SA
    assert certs.calls == 2, f"a failed refresh was retried {certs.calls - 2} times inside its backoff"
    stale_lines = [r for r in caplog.records if "serving_stale_after_failed_refresh" in r.getMessage()]
    assert len(stale_lines) == 1, "the stale warning is rate-limited"
    assert token not in caplog.text

    # After the backoff: one more attempt, which succeeds, and the document is fresh again.
    clock[0] += gw.CERTS_REFRESH_FAILURE_BACKOFF_SECONDS + 1
    certs.failure = None
    assert gw.verify_gateway_identity(token)["email"] == GATEWAY_SA
    assert certs.calls == 3
    assert gw.verify_gateway_identity(token)["email"] == GATEWAY_SA
    assert certs.calls == 3


def test_the_stale_grace_is_bounded(certs, mint, clock):
    token = mint()
    gw.verify_gateway_identity(token)
    certs.failure = OSError("googleapis down")
    clock[0] += gw.certs_ttl_seconds() + gw.CERTS_STALE_GRACE_SECONDS + 1
    assert _refused_code(gw.verify_gateway_identity, token) == "certs_unavailable"
    assert gw.certs_warm() is False


def test_the_stale_copy_never_answers_a_kid_it_does_not_know(certs, mint, clock):
    gw.verify_gateway_identity(mint())
    certs.failure = OSError("googleapis down")
    clock[0] += gw.certs_ttl_seconds() + 1
    assert _refused_code(gw.verify_gateway_identity, mint(kid="rotated-kid")) == "certs_unavailable"


def test_a_cold_cache_with_a_failing_fetch_still_fails_closed(certs, mint):
    certs.failure = OSError("unreachable")
    assert _refused_code(gw.verify_gateway_identity, mint()) == "certs_unavailable"


def test_the_grace_is_a_day_and_the_backoff_is_short():
    assert gw.CERTS_STALE_GRACE_SECONDS == 86400.0
    assert 0 < gw.CERTS_REFRESH_FAILURE_BACKOFF_SECONDS <= 60


# ── cache-only ───────────────────────────────────────────────────────────────────────────────────────────────

def test_cache_only_cold_refuses_at_once_and_fetches_in_the_background(certs, mint):
    certs.gate = threading.Event()  # the background fetch blocks until released
    started = time.monotonic()
    with gw.certs_cache_only():
        assert _refused_code(gw.verify_gateway_identity, mint()) == "certs_not_warm"
    assert time.monotonic() - started < 0.5, "cache-only waited on the network"
    certs.gate.set()
    _join_background()
    assert certs.calls == 1 and gw.certs_warm() is True
    with gw.certs_cache_only():
        assert gw.verify_gateway_identity(mint())["email"] == GATEWAY_SA
    assert certs.calls == 1


def test_cache_only_warm_and_fresh_makes_no_fetch(certs, mint):
    gw.prewarm_certs()
    assert certs.calls == 1
    with gw.certs_cache_only():
        for _ in range(5):
            assert gw.verify_gateway_identity(mint())["email"] == GATEWAY_SA
    _join_background()
    assert certs.calls == 1


def test_cache_only_past_the_ttl_answers_from_the_copy_and_refreshes_behind(certs, mint, clock):
    gw.prewarm_certs()
    clock[0] += gw.certs_ttl_seconds() + 1
    certs.gate = threading.Event()
    with gw.certs_cache_only():
        assert gw.verify_gateway_identity(mint())["email"] == GATEWAY_SA  # answered while the refresh is blocked
    certs.gate.set()
    _join_background()
    assert certs.calls == 2


def test_cache_only_never_fetches_on_the_callers_thread(certs, mint, monkeypatch):
    gw.prewarm_certs()
    caller = threading.get_ident()
    seen = []
    original = gw._http_fetch_certs

    def _record(url):
        seen.append(threading.get_ident())
        return original(url)

    monkeypatch.setattr(gw, "_http_fetch_certs", _record)
    monkeypatch.setattr(gw, "certs_ttl_seconds", lambda: 0.0)  # every document is past its TTL
    with gw.certs_cache_only():
        gw.verify_gateway_identity(mint())
        with pytest.raises(gw._Refused):
            gw.verify_gateway_identity(mint(kid="rotated-kid"))
    _join_background()
    assert caller not in seen


def test_cache_only_unknown_kid_refuses_and_fetches_nothing(certs, mint):
    # The kid-miss refresh belongs to the BLOCKING path (its once-per-interval limiter): a cache-only miss that
    # spent that interval in the background would leave the caller's blocking retry refused.
    gw.prewarm_certs()
    stranger = mint(kid="rotated-kid")
    with gw.certs_cache_only():
        for _ in range(6):
            assert _refused_code(gw.verify_gateway_identity, stranger) == "unknown_kid"
            _join_background()
    assert certs.calls == 1, f"a cache-only unknown kid made {certs.calls - 1} fetches"
    assert gw._certs_cache._last_kid_refresh == {}, "a cache-only miss spent the blocking path's refresh interval"


def test_cache_only_is_scoped_to_the_block_and_the_thread(certs, mint):
    with gw.certs_cache_only():
        assert gw._cache_only_active() is True
        other = []
        thread = threading.Thread(target=lambda: other.append(gw._cache_only_active()))
        thread.start()
        thread.join()
        assert other == [False]
    assert gw._cache_only_active() is False


# ── the pre-warm ─────────────────────────────────────────────────────────────────────────────────────────────

def test_prewarm_fetches_once_and_reports_warm(certs):
    assert gw.certs_warm() is False
    assert gw.prewarm_certs() is True and certs.calls == 1
    assert gw.prewarm_certs() is True and certs.calls == 1, "a fresh document is not fetched again"


def test_a_failed_prewarm_never_raises(certs, caplog):
    caplog.set_level(logging.WARNING, logger="utils.gateway_oidc_auth")
    certs.failure = OSError("unreachable")
    assert gw.prewarm_certs() is False
    assert "prewarm_failed:certs_unavailable" in caplog.text


def test_start_certs_prewarm_runs_on_a_daemon_thread(certs):
    thread = gw.start_certs_prewarm()
    assert thread.daemon is True
    thread.join(5.0)
    assert certs.calls == 1 and gw.certs_warm()


@pytest.mark.parametrize("configured,expected_fetch", [
    ((), 0),
    (("ops",), 1),
    (("purchase",), 1),
])
def test_the_boot_hook_prewarms_only_when_a_gateway_identity_is_configured(certs, monkeypatch, configured,
                                                                           expected_fetch):
    for env in (gw.AUDIENCE_ENV, gw.SERVICE_ACCOUNTS_ENV, channel.PURCHASE_AUDIENCE_ENV,
                "AGENT_PURCHASE_GATEWAY_SERVICE_ACCOUNTS"):
        monkeypatch.delenv(env, raising=False)
    if "ops" in configured:
        monkeypatch.setenv(gw.AUDIENCE_ENV, AUDIENCE)
        monkeypatch.setenv(gw.SERVICE_ACCOUNTS_ENV, GATEWAY_SA)
    if "purchase" in configured:
        monkeypatch.setenv(channel.PURCHASE_AUDIENCE_ENV, PURCHASE_AUDIENCE)
        monkeypatch.setenv("AGENT_PURCHASE_GATEWAY_SERVICE_ACCOUNTS", GATEWAY_SA)
    thread = channel.prewarm_at_start()
    if thread is not None:
        thread.join(5.0)
    assert (thread is not None) == bool(expected_fetch)
    assert certs.calls == expected_fetch


def test_the_app_lifespan_calls_the_boot_hook():
    src = open(os.path.join(os.path.dirname(__file__), "..", "main.py"), encoding="utf-8").read()
    tree = ast.parse(src)
    lifespan = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "app_lifespan")
    body = ast.get_source_segment(src, lifespan)
    assert "prewarm_at_start()" in body.split("yield", 1)[0], "the pre-warm must run at start, before serving"

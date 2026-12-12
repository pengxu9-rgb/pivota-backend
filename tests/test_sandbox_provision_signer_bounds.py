"""services/sandbox_provision_client.py in production web: the signer's own bounded threads, the token refresh's
and the KMS call's timeouts, and no proxy read from the environment by any client the module builds.

Signing is a local EC key or a fake KMS answer (httpx.MockTransport); the token refresh is a fake session. Nothing
leaves the machine.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
import time

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from services import sandbox_provision_client as sp

from test_sandbox_provision_client import (  # noqa: E402
    AGENT, KMS_VERSION, NOW, SUB, FakeCreds, FakeKms, Sandbox, client, local_signer,
)

@pytest.fixture
def pool(monkeypatch):
    """A fresh signer pool and slot semaphore for the test; threads it started are let go and the pool shut."""
    monkeypatch.setattr(sp, "_sign_pool", None)
    monkeypatch.setattr(sp, "_sign_slots", threading.BoundedSemaphore(sp.SIGN_MAX_IN_FLIGHT))
    gates = []

    def gate():
        event = threading.Event()
        gates.append(event)
        return event

    yield gate
    for event in gates:
        event.set()
    if sp._sign_pool is not None:
        sp._sign_pool.shutdown(wait=True)


def _blocking_signer(gate, started, calls):
    def sign(data):
        calls.append(threading.current_thread().name)
        started.release()
        assert gate.wait(10), "the test never opened the gate"
        return local_signer(data)

    return sign


def _client(signer, *, sign_deadline=sp.SIGN_DEADLINE_SECONDS, sandbox=None):
    sb = sandbox or Sandbox((200, {"keys": []}))
    return sp.SandboxProvisionClient(base_url="https://sandbox.example.test", signer=signer, kid="7",
                                     transport=httpx.MockTransport(sb), sign_deadline=sign_deadline,
                                     clock=lambda: NOW), sb


# --- the pool -------------------------------------------------------------------------------------------------


def test_the_pool_is_small_bounded_and_named():
    assert (sp.SIGN_WORKERS, sp.SIGN_MAX_IN_FLIGHT) == (2, 4)
    assert sp.SIGN_THREAD_PREFIX == "sandbox-provision-sign"
    assert sp.SIGN_DEADLINE_SECONDS == 5.0


async def test_signing_runs_on_the_modules_own_named_threads_never_the_default_executor(pool):
    class NoDefault(concurrent.futures.ThreadPoolExecutor):
        def submit(self, *a, **k):
            raise AssertionError("the loop's default executor was used")

    asyncio.get_running_loop().set_default_executor(NoDefault(max_workers=1))
    names = []
    cl, sb = _client(lambda d: names.append(threading.current_thread().name) or local_signer(d))
    assert sp._sign_pool is None  # made on first use
    await cl.key_list(sub=SUB, agent_id=AGENT)
    await cl.key_list(sub=SUB, agent_id=AGENT)
    assert len(sb.requests) == 2
    assert all(name.startswith(sp.SIGN_THREAD_PREFIX + "_") for name in names), names
    made = sp._sign_pool
    assert isinstance(made, concurrent.futures.ThreadPoolExecutor) and made._max_workers == sp.SIGN_WORKERS
    assert sp._sign_executor() is made


async def test_a_saturated_signer_fails_fast_without_calling_the_signer(pool):
    """SIGN_MAX_IN_FLIGHT signings running or waiting: one more is signer_unavailable at once, the signer (KMS)
    is not called for it, and nothing is sent. When the stuck ones finish, signing works again."""
    gate, started, calls = pool(), threading.Semaphore(0), []
    cl, sb = _client(_blocking_signer(gate, started, calls))
    stuck = [asyncio.ensure_future(cl.key_list(sub=SUB, agent_id=AGENT)) for _ in range(sp.SIGN_MAX_IN_FLIGHT)]
    for _ in range(sp.SIGN_WORKERS):  # both threads are inside the signer; the rest wait for a thread
        assert await asyncio.to_thread(started.acquire, True, 5)
    loop = asyncio.get_running_loop()
    began = loop.time()
    with pytest.raises(sp.SandboxProvisionError) as info:
        await cl.key_list(sub=SUB, agent_id=AGENT)
    assert info.value.code == sp.SIGNER_UNAVAILABLE
    assert loop.time() - began < 0.5
    assert len(calls) == sp.SIGN_WORKERS and sb.requests == []
    gate.set()
    await asyncio.gather(*stuck)
    assert len(calls) == sp.SIGN_MAX_IN_FLIGHT and len(sb.requests) == sp.SIGN_MAX_IN_FLIGHT
    await cl.key_list(sub=SUB, agent_id=AGENT)
    assert len(sb.requests) == sp.SIGN_MAX_IN_FLIGHT + 1


async def test_a_signing_past_its_deadline_keeps_its_slot_until_its_thread_returns(pool, monkeypatch):
    monkeypatch.setattr(sp, "_sign_slots", threading.BoundedSemaphore(1))
    gate, started, calls = pool(), threading.Semaphore(0), []
    cl, sb = _client(_blocking_signer(gate, started, calls), sign_deadline=0.2)
    with pytest.raises(sp.SandboxProvisionError) as info:
        await cl.key_list(sub=SUB, agent_id=AGENT)
    assert info.value.code == sp.SIGNER_UNAVAILABLE  # the deadline still holds
    with pytest.raises(sp.SandboxProvisionError) as info:
        await cl.key_list(sub=SUB, agent_id=AGENT)  # the thread is still in the signer: no second one
    assert info.value.code == sp.SIGNER_UNAVAILABLE and len(calls) == 1
    gate.set()
    await asyncio.to_thread(sp._sign_pool.submit(lambda: None).result, 5)  # the stuck thread has returned
    for _ in range(50):
        if sp._sign_slots.acquire(blocking=False):
            sp._sign_slots.release()
            break
        await asyncio.sleep(0.02)
    cl2, sb2 = _client(local_signer)
    await cl2.key_list(sub=SUB, agent_id=AGENT)
    assert len(sb2.requests) == 1 and sb.requests == []


async def test_a_waiting_signing_that_times_out_gives_its_slot_back_and_never_runs(pool, monkeypatch):
    monkeypatch.setattr(sp, "SIGN_WORKERS", 1)
    monkeypatch.setattr(sp, "_sign_slots", threading.BoundedSemaphore(2))
    gate, started, calls = pool(), threading.Semaphore(0), []
    blocked, _ = _client(_blocking_signer(gate, started, calls), sign_deadline=5.0)
    first = asyncio.ensure_future(blocked.key_list(sub=SUB, agent_id=AGENT))
    assert await asyncio.to_thread(started.acquire, True, 5)
    queued_calls = []
    queued, _ = _client(lambda d: queued_calls.append(1) or local_signer(d), sign_deadline=0.2)
    with pytest.raises(sp.SandboxProvisionError):
        await queued.key_list(sub=SUB, agent_id=AGENT)  # waited for the one thread, timed out, cancelled
    # its slot is back: another signing may wait again (with two slots, one held by the stuck thread)
    with pytest.raises(sp.SandboxProvisionError) as info:
        await queued.key_list(sub=SUB, agent_id=AGENT)
    assert info.value.code == sp.SIGNER_UNAVAILABLE
    gate.set()
    await first
    await asyncio.to_thread(sp._sign_pool.submit(lambda: None).result, 5)
    assert queued_calls == []  # a cancelled waiting signing never ran


async def test_run_signing_returns_and_raises_what_the_function_does(pool):
    assert await sp.run_signing(lambda a, b: a + b, 2, 3, deadline=1.0) == 5
    with pytest.raises(sp.SandboxProvisionError) as info:
        await sp.run_signing(lambda: (_ for _ in ()).throw(sp.SandboxProvisionError("x")), deadline=1.0)
    assert info.value.code == "x"
    for _ in range(sp.SIGN_MAX_IN_FLIGHT):  # every slot came back
        assert sp._sign_slots.acquire(blocking=False)
    for _ in range(sp.SIGN_MAX_IN_FLIGHT):
        sp._sign_slots.release()


async def test_a_pool_that_will_not_take_work_gives_the_slot_back(pool, monkeypatch):
    class Shut:
        def submit(self, *a, **k):
            raise RuntimeError("cannot schedule new futures after shutdown")

    monkeypatch.setattr(sp, "_sign_executor", lambda: Shut())
    monkeypatch.setattr(sp, "_sign_slots", threading.BoundedSemaphore(1))
    for _ in range(3):
        with pytest.raises(RuntimeError):
            await sp.run_signing(lambda: None, deadline=1.0)
    assert sp._sign_slots.acquire(blocking=False)


# --- the token refresh and the KMS call: explicit timeouts ----------------------------------------------------


class RecordingSession:
    def __init__(self):
        self.calls = []
        self.closed = False
        self.trust_env = True

    def request(self, method, url, data=None, headers=None, timeout=None, **kwargs):
        self.calls.append({"method": method, "url": url, "timeout": timeout})

        class Resp:
            status_code = 200
            headers = {}
            content = b"{}"

        return Resp()

    def close(self):
        self.closed = True


def _bounded(budget):
    request = sp.bounded_auth_request(budget)
    real = request.session
    assert real.trust_env is False  # no proxy from the environment for the token refresh either
    real.close()
    request.session = RecordingSession()
    return request


def test_the_token_refresh_request_bounds_every_call_to_what_is_left():
    import google.auth.transport.requests

    request = _bounded(2.0)
    assert isinstance(request, google.auth.transport.requests.Request)
    request("http://metadata.example/token")  # google-auth's own default would be 120 s
    request("http://metadata.example/token", timeout=120)
    request("http://metadata.example/token", timeout=0.5)
    first, second, third = (c["timeout"] for c in request.session.calls)
    assert 1.5 < first <= 2.0 and 1.5 < second <= 2.0 and third == 0.5


def test_a_spent_refresh_budget_refuses_before_sending():
    import google.auth.exceptions

    request = _bounded(0.05)
    time.sleep(0.06)
    with pytest.raises(google.auth.exceptions.TransportError):
        request("http://metadata.example/token", timeout=3)
    assert request.session.calls == []


def test_the_kms_signer_refreshes_with_a_bounded_request_and_closes_it(monkeypatch):
    seen = []

    class Creds(FakeCreds):
        def refresh(self, request):
            seen.append((request, request.ends_at - time.monotonic()))
            super().refresh(request)

    real = sp.bounded_auth_request
    made = []

    def tracking(budget):
        req = real(budget)
        req.session.close = lambda: made.append("closed")
        return req

    monkeypatch.setattr(sp, "bounded_auth_request", tracking)
    der = sp.KmsSigner(KMS_VERSION, credentials=Creds(valid=False), transport=httpx.MockTransport(FakeKms()))(b"a.b")
    assert der
    (request, left), = seen
    assert 0 < left <= sp.TOKEN_REFRESH_SECONDS == 5.0
    assert made == ["closed"]


def test_adc_discovery_gets_the_bounded_request_too(monkeypatch):
    import google.auth

    seen = {}

    def fake_default(scopes=None, request=None, **kwargs):
        seen["scopes"], seen["request"] = scopes, request
        return FakeCreds(), "example-project"

    monkeypatch.setattr(google.auth, "default", fake_default)
    signer = sp.KmsSigner(KMS_VERSION, transport=httpx.MockTransport(FakeKms()))
    assert signer(b"a.b")
    assert seen["scopes"] == list(sp.KMS_SCOPES)
    assert isinstance(seen["request"], type(sp.bounded_auth_request(1.0)))
    assert 0 < seen["request"].ends_at - time.monotonic() <= sp.TOKEN_REFRESH_SECONDS


def test_the_kms_call_has_an_explicit_timeout_and_no_redirects(monkeypatch):
    built = []
    real_client = httpx.Client

    class Recording(real_client):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            built.append(self)

    monkeypatch.setattr(httpx, "Client", Recording)
    sp.KmsSigner(KMS_VERSION, credentials=FakeCreds(), transport=httpx.MockTransport(FakeKms()))(b"a.b")
    (http,) = built
    assert http.timeout == httpx.Timeout(sp.KMS_HTTP_TIMEOUT_SECONDS) == httpx.Timeout(5.0)
    assert http.follow_redirects is False


# --- trust_env=False on every httpx client the module builds ---------------------------------------------------


#: httpx ignores env proxies whenever a transport is injected (as every test here does), so a request that
#: succeeds proves nothing about trust_env: the CONSTRUCTED client is what these tests read.


def test_the_kms_client_reads_no_proxy_from_the_env(monkeypatch):
    built = []
    real_client = httpx.Client

    class Recording(real_client):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            built.append(self)

    monkeypatch.setattr(httpx, "Client", Recording)
    kms = FakeKms()
    der = sp.KmsSigner(KMS_VERSION, credentials=FakeCreds(), transport=httpx.MockTransport(kms))(b"a.b")
    assert der and len(kms.requests) == 1
    (http,) = built
    assert http._trust_env is False


async def test_the_sandbox_client_reads_no_proxy_from_the_env(monkeypatch, pool):
    built = []
    real_client = httpx.AsyncClient

    class Recording(real_client):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            built.append(self)

    monkeypatch.setattr(httpx, "AsyncClient", Recording)
    sb = Sandbox((200, {"keys": []}))
    assert await client(sb).key_list(sub=SUB, agent_id=AGENT) == []
    assert len(sb.requests) == 1
    (http,) = built
    assert http._trust_env is False and http.follow_redirects is False


def test_every_httpx_client_in_the_module_says_trust_env_false():
    import ast
    from pathlib import Path

    tree = ast.parse(Path(sp.__file__).read_text("utf-8"))
    made = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
            and getattr(node.func, "attr", None) in ("Client", "AsyncClient")
            and getattr(node.func.value, "id", None) == "httpx"]
    assert len(made) == 2
    for call in made:
        trust = [k for k in call.keywords if k.arg == "trust_env"]
        assert len(trust) == 1 and isinstance(trust[0].value, ast.Constant) and trust[0].value.value is False

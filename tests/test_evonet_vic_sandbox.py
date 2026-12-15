"""Sandbox contract tests. Every HTTP request terminates inside the test."""
from dataclasses import replace
import json
import logging

import httpx
import pytest

from services.payment_orchestration import evonet_vic as adapter, evonet_vic_sandbox as sb
from services.payment_orchestration import vic_lifecycle as vic
from tests.test_evonet_vic import (
    _CLOSED, _FIRST, _NEXT, _PENDING, _reply, _second_review, case, ev, isolated_db, trial, vic_keys, visa,  # noqa: F401
)
from tests.test_vic_provider import CREATE, DRAW, REVOKE

_ORIGIN = "https://agent-testing.agenzo.com"
_PENDING_TEST = replace(_PENDING, payment_url=_ORIGIN + "/challenge?ticket=private")
# Fixed, so parametrize ids (one embeds the key) are identical in every sweep shard.
_KEY = "5a" * 20
_IDS = dict(member_id="pvm_test", method_id="pm_1", provider_id="store_1", root_id=None)


@pytest.fixture
def sandbox(monkeypatch):
    calls, replies = [], []
    for name in ("PIVOTA_PLATFORM", "APP_ENV", "ENVIRONMENT", "NODE_ENV", "SSLKEYLOGFILE", sb.REMEDIATION,
                 sb.review.ENABLED, sb.evidence.ENABLED):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PIVOTA_ENV", "test")
    monkeypatch.setenv("TEST_ALLOW_NETWORK", "1")
    monkeypatch.setenv(sb.evidence.AGENT, "psa")
    for k, v in dict(BASE_URL=_ORIGIN, API_KEY=_KEY, ENABLED="1", MEMBER_ID="pvm_test",
                     MERCHANT="example.test", PROVIDER_ID="store_1", METHOD_ID="pm_1", WRITES_ENABLED="0").items():
        monkeypatch.setenv(sb.PREFIX + k, v)

    def handle(request):
        calls.append(request)
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def fake(**options):
        assert options == dict(verify=True, trust_env=False, retries=0)
        return httpx.MockTransport(handle)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", fake)
    return calls, replies


@pytest.mark.parametrize("name,value", [
    ("PIVOTA_ENV", "production"), ("PIVOTA_ENV", "sandbox"), ("PIVOTA_ENV", "staging"),
    ("APP_ENV", "prod"), ("ENVIRONMENT", "production"), ("K_SERVICE", "worker"),
    ("CLOUD_RUN_JOB", "worker"), ("RAILWAY_SERVICE_NAME", "web"), ("TEST_ALLOW_NETWORK", "0"), ("SSLKEYLOGFILE", "/tmp/test"),
    (sb.PREFIX + "ENABLED", "true"), (sb.PREFIX + "API_KEY", ""), (sb.PREFIX + "API_KEY", _KEY + "\n"),
    (sb.PREFIX + "MEMBER_ID", ""), (sb.PREFIX + "MEMBER_ID", "a&another=1"),
])
async def test_no_fallback_to_other_credentials(sandbox, monkeypatch, name, value):
    monkeypatch.setenv("PIVOTA_PLATFORM", "local")
    monkeypatch.setenv("A2A_RAIL_API_KEY", "unrelated-credential-not-for-vic")
    monkeypatch.setenv(name, value)
    assert not sb.configured()
    assert not await sb.check_member() and not sandbox[0]


@pytest.mark.parametrize("origin", [
    "http://agent-testing.agenzo.com", "https://agent.agenzo.com", "https://agent-dev.agenzo.com",
    _ORIGIN + ".evil.test", _ORIGIN + ":443", _ORIGIN + "/path", _ORIGIN + "/",
    "https://other@" + _ORIGIN[8:], _ORIGIN + "?x", _ORIGIN + "#", _ORIGIN + "\n", "",
])
async def test_exact_test_origin_only(sandbox, monkeypatch, origin):
    monkeypatch.setenv(sb.PREFIX + "BASE_URL", origin)
    assert not await sb.check_member() and not sandbox[0]


@pytest.mark.parametrize("logger", ["httpcore.http11", "httpcore.http2", "httpcore.connection", "httpcore"])
async def test_wire_debug_blocks_before_request_even_with_inherited_logging(sandbox, caplog, logger):
    calls, replies = sandbox
    replies.append(httpx.Response(302, headers={"location": "https://example.test/private-ticket",
                                                "set-cookie": "test=private-cookie"}))
    caplog.set_level(logging.DEBUG, logger=logger)
    assert not sb.configured() and not await sb.check_member()
    assert not calls and "private-ticket" not in caplog.text and "private-cookie" not in caplog.text


async def test_probe_scoped_and_never_prints_private_values(sandbox, caplog):
    calls, replies = sandbox
    replies.append(httpx.Response(200, json={"code": "0000", "data": [{"id": "pm_1", "last4": "private"}]}))
    assert sb.configured() and not calls
    assert await sb.check_member()
    request, = calls
    assert request.method == "GET" and not request.content
    assert str(request.url) == _ORIGIN + "/api/token/v1/payment-methods?member_id=pvm_test"
    assert request.headers["x-api-key"] == _KEY and "Authorization" not in request.headers
    # The token host's edge refuses a request with no User-Agent (403 text/html, measured 12-16).
    assert request.headers["user-agent"] == sb.USER_AGENT == "pivota-backend"
    assert _KEY not in caplog.text and "private" not in caplog.text and "pvm_test" not in caplog.text


@pytest.mark.parametrize("reply", [
    httpx.Response(302, headers={"location": "https://other.example/"}),
    httpx.Response(403, json={"code": "0000", "data": []}),
    httpx.Response(200, json={"code": "0000", "data": [{"id": "pm_other", "member_id": "another"}]}),
    httpx.Response(200, json={"code": "0000", "data": [], "error": "secret-result"}),
    httpx.Response(200, json={"code": "0000", "data": [], "message": "x"*65536}),
    httpx.Response(200, json={"code": "0000", "data": {}}, headers={"content-encoding": "identity"}),
    httpx.Response(200, text='{"code":"0000","data":[]}'),
    TimeoutError("secret-result"),
])
async def test_probe_errors_are_redacted_and_never_retried(sandbox, caplog, reply):
    calls, replies = sandbox
    replies.append(reply)
    assert not await sb.check_member() and len(calls) == 1
    assert _KEY not in caplog.text and "secret-result" not in caplog.text


async def test_readback_is_get_only_and_shutdown_cannot_issue(sandbox, monkeypatch):
    calls, replies = sandbox
    monkeypatch.setenv(sb.REMEDIATION, "1")
    transport = sb.SandboxTransport()
    assert not transport.permitted("create") and not transport.permitted("revoke")
    replies.append(_reply(_FIRST))
    assert await transport._observe(CREATE, action="read", lookup_id=_FIRST.token_id,
                                   deadline=None, **_IDS) == _FIRST
    monkeypatch.setenv(sb.PREFIX + "WRITES_ENABLED", "1")
    assert transport.permitted("revoke") and not transport.permitted("draw")
    for action, ref in (("read", None), ("create", None), ("revoke", None), ("draw", _FIRST.token_id)):
        with pytest.raises(sb.Unavailable):
            await transport._observe(CREATE, action=action, lookup_id=ref, deadline=300, **_IDS)
    replies.append(_reply(_CLOSED))
    assert await transport._observe(REVOKE, action="revoke", lookup_id=None, deadline=None,
                                   **{**_IDS, "root_id": _FIRST.token_id}) == _CLOSED
    assert [c.method for c in calls] == ["GET", "POST"]
    assert calls[1].url.path.endswith("/revoke") and not calls[1].content


@pytest.mark.parametrize("field,bad", [
    ("method_id", "pm_2"), ("provider_id", "store_2"), ("member_id", "another"), ("deadline", 99),
    ("deadline", 201), ("lookup_id", "ptk_unexpected"), ("action", "revoke"),
])
async def test_scope_and_clock_refuse_before_socket(sandbox, monkeypatch, field, bad):
    monkeypatch.setattr(sb, "time", type("Clock", (), {"time": lambda: 100}))
    for name in (sb.PREFIX + "WRITES_ENABLED", sb.review.ENABLED, sb.evidence.ENABLED):
        monkeypatch.setenv(name, "1")
    args = dict(**_IDS, action="draw", deadline=180, lookup_id=None)
    args["root_id"] = _FIRST.token_id
    args[field] = bad
    with pytest.raises(sb.Unavailable):
        await sb.SandboxTransport()._observe(DRAW, **args)
    assert not sandbox[0]


async def test_cannot_swap_offline_transport_without_a_journal(sandbox, case, visa, trial, monkeypatch):
    first, _, broker, signed = trial
    monkeypatch.setenv(sb.PREFIX + "MEMBER_ID", first["member_id"])
    monkeypatch.setenv(sb.PREFIX + "MERCHANT", first["merchant_domain"])
    monkeypatch.setenv(sb.PREFIX + "WRITES_ENABLED", "1")
    client = adapter.EvonetVIC(cookie=case.cookie, authority=broker, transport=httpx.MockTransport(broker.respond))
    client._transport = sb.SandboxTransport()
    result = await vic.Lifecycle(client).submit(**visa, approval=await signed(visa, "create"))
    assert result.status == "unknown" and not sandbox[0] and not broker.routes


async def test_account_flow_through_real_transport_with_mocked_socket(sandbox, case, visa, trial, monkeypatch, caplog):
    first, scope, broker, signed = trial
    calls, replies = sandbox
    monkeypatch.setenv(sb.PREFIX + "MEMBER_ID", first["member_id"])
    monkeypatch.setenv(sb.PREFIX + "WRITES_ENABLED", "1")
    monkeypatch.setenv(sb.PREFIX + "MERCHANT", first["merchant_domain"])
    transport = sb.SandboxTransport()
    with pytest.raises(ValueError):
        adapter.EvonetVIC(cookie=case.cookie, authority=broker, transport=transport)

    async def journal(key, observation):
        broker.ids.setdefault(key, observation.token_id)
        return broker.ids[key] == observation.token_id

    broker.journal = journal
    service = vic.Lifecycle(adapter.EvonetVIC(cookie=case.cookie, authority=broker, transport=transport))
    replies.append(_reply(_PENDING_TEST))
    # The journal alone, including a challenge URL, cannot establish any proof.
    initial = await service.submit(**visa, approval=await signed(visa, "create"))
    assert initial.status == "unknown" and (await service.balance(**scope))["reserved_minor"] == 9600
    route = broker.routes[initial.operation_id]
    assert broker.ids[initial.operation_id] == _FIRST.token_id
    broker.attest(route, _PENDING_TEST)
    replies.append(_reply(_PENDING_TEST))
    recover = dict(cookie=case.cookie, purchase_id=case.pid)
    assert (await service.recover(**recover)).status == "challenge"
    broker.attest(route, _FIRST, verified=True)
    replies.append(_reply(_FIRST))
    assert (await service.recover(**recover)).status == "issued"
    second, _ = await _second_review(case, first)
    replies.append(_reply(_NEXT))
    draw = await service.submit(**second, approval=await signed(second, "draw"))
    assert draw.status == "unknown"
    broker.attest(broker.routes[draw.operation_id], _NEXT)
    replies.append(_reply(_NEXT))
    recovered = await service.recover(cookie=case.cookie, purchase_id=second["purchase_id"])
    assert recovered.status == "issued" and not recovered.payment_authorized
    assert (await service.balance(**scope))["remaining_minor"] == 800
    assert [c.method for c in calls] == ["POST", "GET", "GET", "POST", "GET"]
    assert all(c.headers["x-api-key"] == _KEY and c.url.host == "agent-testing.agenzo.com"
               and c.headers["user-agent"] == sb.USER_AGENT for c in calls)
    assert json.loads(calls[0].content)["payment_method_id"] == "pm_1"
    assert calls[3].url.path.endswith("/ptk_first/visa/draw")
    assert _KEY not in caplog.text and _FIRST.token_id not in caplog.text and _PENDING_TEST.payment_url not in caplog.text

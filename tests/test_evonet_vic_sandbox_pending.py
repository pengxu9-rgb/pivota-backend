"""Exercise the real transport boundary using an in-process HTTP peer."""
from dataclasses import replace
import json

import httpx
import pytest

from services.payment_orchestration import evonet_vic_sandbox as sb
from tests.test_evonet_vic import _FIRST, _NEXT, _PENDING, _reply
from tests.test_evonet_vic_sandbox import _IDS, _PENDING_TEST, sandbox  # noqa: F401
from tests.test_vic_provider import CREATE, DRAW


@pytest.mark.parametrize("different_id", [True, False])
async def test_pending_authorization_read_checks_recorded_id_without_new_link(sandbox, monkeypatch, different_id):
    calls, replies = sandbox
    monkeypatch.setenv(sb.REMEDIATION, "1")
    observed = replace(_PENDING, payment_url=None)
    replies.append(_reply(observed))
    lookup = "ptk_different" if different_id else _FIRST.token_id
    poll = sb.SandboxTransport()._observe(CREATE, action="read", lookup_id=lookup, deadline=None, **_IDS)
    if different_id:
        with pytest.raises(sb.Unavailable):
            await poll
    else:
        assert await poll == observed
    assert len(calls) == 1 and calls[0].method == "GET"
    assert calls[0].url.path.endswith("/" + lookup) and not calls[0].content


@pytest.mark.parametrize("route,configured,enabled,allowed", [
    ("@default", "@default", "1", True), ("@default", "@default", "", False),
    ("@default", "@default", "true", False), ("@default", "store_1", "1", False),
    ("store_1", "@default", "1", False), ("", "", "1", False),
    ("store_1", "store_1", "1", True), ("store_1", "store_1", "", True),
])
async def test_sandbox_store_is_never_implicit(sandbox, monkeypatch, route, configured, enabled, allowed):
    calls, replies = sandbox
    monkeypatch.setattr(sb, "time", type("Clock", (), {"time": lambda: 100}))
    for name in (sb.PREFIX + "WRITES_ENABLED", sb.review.ENABLED, sb.evidence.ENABLED):
        monkeypatch.setenv(name, "1")
    monkeypatch.setenv(sb.PREFIX + "PROVIDER_ID", configured)
    monkeypatch.setenv(sb.PREFIX + "ALLOW_DEFAULT_STORE", enabled)
    replies.append(_reply(_PENDING_TEST))
    ids = {**_IDS, "provider_id": route}
    create = sb.SandboxTransport()._observe(CREATE, action="create", lookup_id=None, deadline=180, **ids)
    if not allowed:
        with pytest.raises(sb.Unavailable):
            await create
        assert not calls
        return
    assert await create == _PENDING_TEST
    request, = calls
    body = json.loads(request.content)
    assert request.method == "POST" and body.pop("notify_cardholder") is False
    if route == "@default":
        assert "provider_id" not in body and b"@default" not in request.content
    else:
        assert body.pop("provider_id") == "store_1"
    assert body["member_id"] == _IDS["member_id"] and body["payment_method_id"] == _IDS["method_id"]


@pytest.mark.parametrize("draw", [True, False])
async def test_default_store_read_of_original_and_child(sandbox, monkeypatch, draw):
    calls, replies = sandbox
    monkeypatch.setenv(sb.REMEDIATION, "1")
    monkeypatch.setenv(sb.PREFIX + "PROVIDER_ID", "@default")
    monkeypatch.setenv(sb.PREFIX + "ALLOW_DEFAULT_STORE", "1")
    req, obs = (DRAW, _NEXT) if draw else (CREATE, _FIRST)
    ids = {**_IDS, "provider_id": "@default", "root_id": _FIRST.token_id if draw else None}
    data = dict(id=obs.token_id, member_id=ids["member_id"], payment_method_id=ids["method_id"],
                provider_id=None, status="ACTIVE", type="network_token", payment_brand="visa",
                usage="single" if draw else "reusable", external_transaction_id=req.purchase_id,
                network_token={"brand": "Visa", "dynamic_data_type": "DAVV", "cryptogram": ""})

    async def read(**changes):
        replies.append(httpx.Response(200, json={"code": "0000", "data": {**data, **changes}}))
        return await sb.SandboxTransport()._observe(req, action="read", lookup_id=obs.token_id, deadline=None, **ids)

    assert await read() == obs
    for changes in ({"provider_id": "store_1"}, {"provider_id": "@default"}, {"provider_id": ""},
                    {"usage": "reusable" if draw else "single"}, {"member_id": "other"},
                    {"visa": {"usage": "single"}}, {"external_transaction_id": "other"}):
        with pytest.raises(sb.Unavailable):
            await read(**changes)
    monkeypatch.setenv(sb.PREFIX + "PROVIDER_ID", "store_1")
    ids["provider_id"] = "store_1"
    with pytest.raises(sb.Unavailable):
        await read()
    assert len(calls) == 9 and all(call.method == "GET" for call in calls)

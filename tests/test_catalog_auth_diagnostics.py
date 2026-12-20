"""Search key lookup failures cannot masquerade as empty results or rejected credentials."""
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from middleware.error_handler import ErrorHandlerMiddleware
from routes import agent_auth as auth


_SEARCHES = (
    ("GET", "/agent/v1/products/search"),
    ("GET", "/agent/v1/beauty/products/search"),
    ("POST", "/agent/v2/products/search"),
    ("POST", "/agent/internal/products/search"),
)
_TEST_KEY = "ak_" + "b" * 64
_UNAVAILABLE = {"code": "CATALOG_AUTH_UNAVAILABLE", "retriable": False}


@pytest.fixture
def guard(monkeypatch):
    warning = Mock()
    monkeypatch.setattr(auth.logger, "warning", warning)
    monkeypatch.setattr(auth, "_INTERNAL_TRUSTED_API_KEYS", ())
    monkeypatch.setattr(auth, "check_rate_limit", AsyncMock(return_value=(True, 0, 100)))
    monkeypatch.setattr(auth, "check_daily_quota", AsyncMock(return_value=(True, 0, 100)))
    monkeypatch.setattr(auth, "update_agent_stats", AsyncMock())
    return warning


def _lookup(monkeypatch, *, source, result=None, cached=False, error=None):
    async def get_key(key, metrics_out):
        metrics_out.update(auth_source=source, auth_cache_hit=cached)
        if error is not None:
            raise error
        return result

    lookup = AsyncMock(side_effect=get_key)
    monkeypatch.setattr(auth, "get_agent_by_key", lookup)
    return lookup


def _request(method="POST", path="/agent/v2/products/search"):
    return Request({"type": "http", "method": method, "path": path, "headers": [], "query_string": b""})


@pytest.mark.parametrize("probe", [RuntimeError("private " + _TEST_KEY), None, {"unexpected": True}])
async def test_failed_schema_probe_never_enables_legacy_or_caches_a_miss(monkeypatch, guard, probe, capsys, caplog):
    from db import agents

    monkeypatch.setattr(agents, "IS_POSTGRES", True)
    monkeypatch.setattr(agents, "_AGENT_AUTH_KEY_TABLE_MODE", "auto")
    monkeypatch.setattr(agents, "_AGENT_AUTH_ENABLE_LEGACY_API_KEY_FALLBACK", True)
    monkeypatch.setattr(agents, "_AGENT_AUTH_KEY_TABLE_CACHE", {})
    monkeypatch.setattr(agents, "_AGENT_AUTH_CACHE", agents.OrderedDict())
    lookup = AsyncMock(side_effect=[probe, {"api_keys_table": "api_keys", "agent_api_keys_table": None},
                                    RuntimeError("private " + _TEST_KEY)])
    monkeypatch.setattr(agents.database, "fetch_one", lookup)
    with pytest.raises(HTTPException) as failure:
        await auth._catalog_key_lookup(_request(), _TEST_KEY, {})
    assert failure.value.status_code == 503
    assert lookup.await_count == 1
    assert not agents._AGENT_AUTH_KEY_TABLE_CACHE and not agents._AGENT_AUTH_CACHE
    monkeypatch.setattr(agents, "_AGENT_AUTH_ENABLE_LEGACY_API_KEY_FALLBACK", False)
    with pytest.raises(HTTPException) as second:
        await auth._catalog_key_lookup(_request(), _TEST_KEY, {})
    assert second.value.status_code == 503
    assert lookup.await_count == 3
    assert _TEST_KEY not in capsys.readouterr().out + caplog.text
    assert not agents._AGENT_AUTH_CACHE


@pytest.mark.parametrize("method,path", _SEARCHES)
def test_lookup_error_returns_one_non_retryable_code_without_dispatch(monkeypatch, guard, method, path):
    lookup = _lookup(monkeypatch, source="error")
    app = FastAPI()
    app.add_middleware(ErrorHandlerMiddleware)

    async def search(context=Depends(auth.get_agent_context)):
        pytest.fail("an unavailable lookup must stop before executing product search")

    app.add_api_route(path, search, methods=[method])
    with TestClient(app) as client:
        response = client.request(method, path, headers={"X-API-Key": _TEST_KEY})
    assert response.status_code == 503
    # The production middleware wraps HTTPException but preserves FastAPI
    # detail. The gateway reads that specific code, never a generic 503.
    assert response.json()["detail"] == _UNAVAILABLE
    assert response.json()["error"]["details"] == _UNAVAILABLE
    assert _TEST_KEY not in response.text
    assert response.headers["Cache-Control"] == "no-store"
    assert "Retry-After" not in response.headers
    lookup.assert_awaited_once()
    auth.check_rate_limit.assert_not_awaited()
    assert _TEST_KEY not in str(guard.call_args_list)
    assert "unavailable" in str(guard.call_args_list)


@pytest.mark.parametrize("transient", [True, False])
async def test_lookup_exception_fails_closed_once_with_safe_diagnostics(monkeypatch, guard, transient):
    exc = auth.AgentAuthLookupTransientError if transient else RuntimeError
    lookup = _lookup(monkeypatch, source="cache_hit", error=exc("sensitive db diagnostic"))
    req = _request()
    with pytest.raises(HTTPException) as caught:
        await auth.get_agent_context(req, api_key=_TEST_KEY, checkout_token=None)
    assert caught.value.status_code == 503
    assert caught.value.detail == _UNAVAILABLE
    assert req.state.agent_auth_source == ("error_transient" if transient else "error")
    assert req.state.agent_auth_lookup_outcome == "unavailable"
    assert req.state.agent_auth_cache_hit is False
    assert req.state.agent_auth_lookup_ms >= 0
    assert not getattr(req.state, "agent_authenticated", False)
    lookup.assert_awaited_once()
    assert "sensitive" not in str(guard.call_args_list)
    assert _TEST_KEY not in str(guard.call_args_list)


@pytest.mark.parametrize("source,cached", [("not_found", False), ("cache_miss_cached", True)])
async def test_genuine_miss_is_401_even_from_negative_cache(monkeypatch, guard, source, cached):
    _lookup(monkeypatch, source=source, cached=cached)
    req = _request()
    with pytest.raises(HTTPException) as caught:
        await auth.get_agent_context(req, api_key=_TEST_KEY, checkout_token=None)
    assert caught.value.status_code == 401
    assert caught.value.detail == "Invalid API Key"
    assert req.state.agent_auth_source == source
    assert req.state.agent_auth_cache_hit is cached
    assert req.state.agent_auth_lookup_outcome == "not_found"
    guard.assert_called_once()
    assert guard.call_args.args[1:] == (source, cached, "not_found")


async def test_inactive_agent_stays_403_and_unknown_diagnostic_is_not_echoed(monkeypatch, guard):
    _lookup(monkeypatch, source="sensitive db diagnostic", result={"is_active": False})
    req = _request()
    with pytest.raises(HTTPException) as caught:
        await auth.get_agent_context(req, api_key=_TEST_KEY, checkout_token=None)
    assert caught.value.status_code == 403
    assert req.state.agent_auth_source == "unknown"
    assert req.state.agent_auth_lookup_outcome == "inactive"
    assert "sensitive" not in str(guard.call_args_list)
    auth.check_rate_limit.assert_not_awaited()


async def test_valid_cached_agent_keeps_its_scope_and_quota_checks(monkeypatch, guard):
    agent = {"is_active": True, "agent_id": "example", "agent_name": "Example", "allowed_merchants": []}
    _lookup(monkeypatch, source="cache_hit", cached=True, result=agent)
    req = _request()
    ctx = await auth.get_agent_context(req, api_key=_TEST_KEY, checkout_token=None)
    assert ctx.can_access_merchant("example-merchant") is False
    assert req.state.agent_auth_lookup_outcome == "active"
    assert req.state.agent_auth_cache_hit is True
    auth.check_rate_limit.assert_awaited_once()
    auth.check_daily_quota.assert_awaited_once()
    guard.assert_not_called()


@pytest.mark.parametrize("path", ["/agent/v2/orders", "/agent/v2/products/search/other"])
async def test_other_routes_keep_original_lookup_semantics(monkeypatch, guard, path):
    _lookup(monkeypatch, source="error")
    req = _request(path=path)
    with pytest.raises(HTTPException) as caught:
        await auth.get_agent_context(req, api_key=_TEST_KEY, checkout_token=None)
    assert caught.value.status_code == 401
    assert not hasattr(req.state, "agent_auth_lookup_outcome")

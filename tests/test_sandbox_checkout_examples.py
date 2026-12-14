"""Sandbox identity, credential boundary, fallback and response handling without a DB."""
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from routes import sandbox_checkout_examples as examples
from routes.agent_auth import get_agent_context
from db.database import database

URL = "/agent/v2/commerce/purchases/sandbox/examples"
KEY = "ak_test_" + "a" * 64


@pytest.fixture
async def api(monkeypatch):
    monkeypatch.setenv("PIVOTA_ENV", "sandbox")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "pivota-sandbox")
    monkeypatch.setenv("REAP_AGENTIC_SIMULATE_CHECKOUT", "COMPLETED")
    app = FastAPI()
    app.include_router(examples.router)
    calls = []

    async def fake_auth():
        calls.append("auth")
        raise HTTPException(401)

    app.dependency_overrides[get_agent_context] = fake_auth
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client, app, calls


@pytest.mark.parametrize("name,value", [
    ("PIVOTA_ENV", "production"), ("PIVOTA_ENV", "staging"), ("PIVOTA_ENV", ""),
    ("GOOGLE_CLOUD_PROJECT", "other"), ("REAP_AGENTIC_SIMULATE_CHECKOUT", ""),
])
async def test_dark_before_auth(api, monkeypatch, name, value):
    client, _, calls = api
    monkeypatch.setenv(name, value)
    assert (await client.get(URL, headers={"X-API-Key": KEY})).status_code == 404
    assert not calls


async def test_test_key_format_alone_never_authenticates(api):
    client, _, calls = api
    for headers in [{}, {"X-API-Key": "ak_live_" + "a" * 64},
                    {"X-API-Key": KEY, "X-Checkout-Token": "test"},
                    {"X-API-Key": KEY, "X-Agent-User-JWT": "test"},
                    {"X-API-Key": KEY, "Authorization": "Bearer other"},
                    [("X-API-Key", KEY), ("X-API-Key", KEY)]]:
        assert (await client.get(URL, headers=headers)).status_code == 401
    assert not calls
    assert (await client.get(URL, headers={"X-API-Key": KEY})).status_code == 401
    assert calls == ["auth"]


async def test_safe_failure(api, monkeypatch):
    client, app, _ = api
    app.dependency_overrides[get_agent_context] = lambda: SimpleNamespace()

    async def broken(context):
        raise RuntimeError("db detail")

    monkeypatch.setattr(examples, "_examples", broken)
    res = await client.get(URL, headers={"X-API-Key": KEY})
    assert res.status_code == 503 and "db detail" not in res.text


async def test_skip_refused_then_return_two_inside_read_only_snapshot(monkeypatch):
    monkeypatch.setattr(examples, "IS_POSTGRES", True)
    monkeypatch.setattr(examples.cart, "_create_off_reason", lambda: None)
    monkeypatch.setenv("AGENT_PURCHASE_LEDGER_ENABLED", "1")
    monkeypatch.setenv("PAYMENT_ORCHESTRATOR_ENABLED", "1")
    monkeypatch.setenv("REAP_AGENTIC_CART_LINK_ENABLED", "1")
    monkeypatch.delenv("PARTNER_AGENT_RUN_CONDITION_RAILS", raising=False)
    monkeypatch.delenv("REAP_AGENTIC_CART_LINK_ENRICHMENT_ENABLED", raising=False)
    log = []

    @asynccontextmanager
    async def transaction():
        log.append("begin")
        yield
        log.append("end")

    async def execute(sql):
        log.append(sql)

    async def fetch_all(sql, params):
        return [0, 1, 2, 3, 4]

    async def example(candidate, context):
        log.append(candidate)
        if candidate == 0:
            raise examples.rail.PurchaseRefused("row_variant_unverified")
        return {"number": candidate} if candidate != 1 else None

    monkeypatch.setattr(database, "transaction", transaction)
    monkeypatch.setattr(database, "execute", execute)
    monkeypatch.setattr(database, "fetch_all", fetch_all)
    monkeypatch.setattr(examples, "_example", example)
    assert await examples._examples(SimpleNamespace(allowed_merchants=[])) == []
    assert not log
    assert await examples._examples(SimpleNamespace(allowed_merchants=None)) == [{"number": 2}, {"number": 3}]
    assert log[0] == "begin" and log[1].endswith("READ ONLY")
    assert log[3:] == [0, 1, 2, 3, "end"]

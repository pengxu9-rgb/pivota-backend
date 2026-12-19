"""Exercise the authenticated batch reader on migration 336 in both dialects."""

import asyncio
import logging
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from db import seller_proof_check as check
from db.database import IS_POSTGRES, database
from routes.internal_seller_proof import router
from services import seller_proof_state as sps
from tests.test_seller_proof_check import (  # noqa: F401
    HOST, P1, _db, _dials, _set_state, _tables,
)
from utils.gateway_oidc_auth import require_admin_or_gateway_identity

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="Postgres collects these from the _postgres file")
PATH = "/internal/seller-proof/verdicts"


@pytest.fixture
async def client():
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_admin_or_gateway_identity] = lambda: {"role": "gateway_identity"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        yield http


def _offer(host=HOST, market="US", total=100, currency="USD"):
    return {"host": host, "market": market, "total_minor": total, "currency": currency}


async def test_mixed_batch_in_one_read_matches_single_verdicts(client, monkeypatch):
    await _set_state("blocked", code="pulled")
    await database.execute("""INSERT INTO seller_proof_state (canonical_domain, market, state, good_orders)
                              VALUES ('merchant.example', 'CA', 'proven', 3)""")
    assert await check.open_trial_order(P1, "busy.example", "US")
    offers = [_offer(), _offer("merchant.example", "ca", 99_999, "CAD"), _offer("busy.example"),
              _offer("new.example", total=50_000), _offer("www.NEW.example", total=50_001),
              _offer("new.example", total=None), _offer("new.example", "AU", 1200, "AUD"), _offer("localhost")]
    expected = []
    for item in offers:
        answer = await check.verdict(**item)
        expected.append({"host": item["host"], "market": item["market"],
                         "allowed": answer.allowed, "reason": answer.reason})
    read = AsyncMock(wraps=database.fetch_all)
    execute = AsyncMock(wraps=database.execute)
    with monkeypatch.context() as ctx:
        ctx.setattr(database, "fetch_all", read)
        ctx.setattr(database, "execute", execute)
        ctx.setattr(check, "_read", Mock(side_effect=AssertionError("per-seller query")))
        response = await client.post(PATH, json=offers)
    assert response.status_code == 200, response.text
    assert response.json() == expected
    read.assert_awaited_once()
    assert len(read.await_args.args[1]) == 10  # five canonical (domain, market) keys
    if IS_POSTGRES:
        execute.assert_awaited_once_with("SET LOCAL statement_timeout = 300")
    else:
        execute.assert_not_awaited()


async def test_off_no_database_access(client, monkeypatch):
    monkeypatch.delenv(sps.MODE_ENV)
    untouched = Mock(side_effect=AssertionError("off opened a transaction"))
    with monkeypatch.context() as ctx:
        ctx.setattr(database, "transaction", untouched)
        ctx.setattr(database, "fetch_all", untouched)
        ctx.setattr(database, "fetch_one", untouched)
        response = await client.post(PATH, json=[_offer(total=100_000), _offer("localhost")])
        assert (await client.post(PATH, content=b"{")).status_code == 404
    untouched.assert_not_called()
    assert response.status_code == 404


async def test_caller_cannot_change_markets_to_bypass_a_block(client, monkeypatch):
    await _set_state("blocked", code="pulled")
    read = AsyncMock(wraps=database.fetch_all)
    monkeypatch.setattr(database, "fetch_all", read)
    offers = [_offer(market="CA"), _offer(currency="usd", market="us"), _offer(currency="CAD", market="CA")]
    assert await check.verdict(**offers[0]) == check.Verdict(False, check.UNSEATED)
    answers = (await client.post(PATH, json=offers)).json()
    assert [(a["allowed"], a["reason"]) for a in answers] == [
        (False, check.UNSEATED), (False, "seller_blocked"), (True, "trial")]
    read.assert_awaited_once()


async def test_one_invalid_host_leaves_other_answers_intact(client):
    malformed = [_offer(host) for host in ("", None, "bad..example", "https://bad.example/", "a" * 255)]
    response = await client.post(PATH, json=[*malformed, _offer("ok.example")])
    assert response.status_code == 200
    assert [(a["allowed"], a["reason"]) for a in response.json()] == [
        *[(False, check.UNSEATED)] * len(malformed), (True, "trial")]


async def test_report_logs_one_summary_without_hosts(client, monkeypatch, caplog):
    monkeypatch.setenv(sps.MODE_ENV, "report")
    caplog.set_level(logging.INFO, logger=check.__name__)
    response = await client.post(PATH, json=[_offer(market="CA")] * 50)
    assert len(response.json()) == 50
    assert all(a["allowed"] and a["reason"] == check.UNSEATED for a in response.json())
    lines = [r.getMessage() for r in caplog.records if r.name == check.__name__]
    assert len(lines) == 1 and "50" in lines[0] and HOST.lower() not in lines[0].lower()


@pytest.mark.parametrize("mode,allowed", [("on", False), ("report", True)])
async def test_slow_read_returns_unavailable_for_every_row(client, monkeypatch, mode, allowed):
    monkeypatch.setenv(sps.MODE_ENV, mode)
    cancelled = asyncio.Event()

    async def slow(*args, **kwargs):
        try:
            await asyncio.sleep(3)
        finally:
            cancelled.set()

    with monkeypatch.context() as ctx:
        ctx.setattr(database, "fetch_all", slow)
        response = await asyncio.wait_for(client.post(PATH, json=[_offer(), _offer("other.example")]), timeout=1.5)
    assert cancelled.is_set()
    assert response.json() == [{"host": host, "market": "US", "allowed": allowed,
                                "reason": "proof_state_unavailable"} for host in (HOST, "other.example")]
    assert await database.fetch_val("SELECT 1") == 1


async def test_report_returns_reason_without_enforcement_or_slot_claim(client, monkeypatch):
    monkeypatch.setenv(sps.MODE_ENV, "report")
    await _set_state("blocked", code="pulled")
    response = await client.post(PATH, json=[_offer(), _offer("new.example")])
    assert [(a["allowed"], a["reason"]) for a in response.json()] == [(True, "seller_blocked"), (True, "trial")]
    assert await database.fetch_val("SELECT count(*) FROM seller_proof_orders") == 0


async def test_batch_size_and_input_types(client):
    batch = [_offer(f"s{i}.example") for i in range(50)]
    assert (await client.post(PATH, json=[])).json() == []
    result = (await client.post(PATH, json=batch)).json()
    assert len(result) == 50 and all(row["allowed"] for row in result)
    assert (await client.post(PATH, json=batch + [_offer()])).status_code == 422
    assert (await client.post(PATH, json=[_offer(total=True)])).status_code == 422
    assert (await client.post(PATH, json=[{**_offer(), "purchase_id": P1}])).status_code == 422


async def test_real_route_hides_when_off_and_requires_identity_when_enabled(monkeypatch):
    monkeypatch.delenv(sps.MODE_ENV)
    app = FastAPI()
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        assert (await http.post(PATH, json=[_offer()])).status_code == 404
        monkeypatch.setenv(sps.MODE_ENV, "on")
        assert (await http.post(PATH, json=[_offer()])).status_code in {401, 403}
        response = await http.post(PATH, json=[_offer()], headers={"Authorization": "Bearer test-token"})
        assert response.status_code == 200

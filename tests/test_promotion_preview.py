"""Only the permitted public product within this request can supply advisory promotion evidence."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from services.payment_orchestration import promotion_preview as preview, store_fetch_budget as budget
from services.payment_orchestration import storefront_links
from services.reap_agentic_purchase import PurchaseRefused

HOST = "store.example.org"
URL = f"https://{HOST}/products/serum"
BANNER = b"<p>Free shipping over $59</p>"


@pytest.fixture
def admitted(monkeypatch):
    monkeypatch.setenv(preview.FLAG, "1")
    read = AsyncMock(return_value=(BANNER, 1))
    monkeypatch.setattr(storefront_links, "_read", read)
    token = budget.enter("agent_a")
    try:
        yield read
    finally:
        budget.leave(token)


async def observe(host=HOST):
    return await preview.enrich(host, "US", "USD", "123")


@pytest.mark.asyncio
async def test_skip_cached_read_reuse_live_and_never_reuse_across_scopes(admitted):
    with preview.preview(URL):
        preview.remember(URL, BANNER)
        expected = await observe()
        assert expected["promotion"]["offers"] == [
            {"kind": "free_shipping", "threshold_minor": 5900, "boundary": "exclusive"}]
        with preview.preview(URL):
            preview.remember(URL, BANNER, cached=True)
            assert await observe() == {}
        assert await observe() == expected
    assert await observe() == {}
    admitted.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["/checkout", "/cart/add", "/account", "/products/serum?code=private",
                                    "/products/serum#campaign", ".elsewhere.org/products/serum"])
async def test_only_approved_literal_product_paths(admitted, suffix):
    with preview.preview("https://" + HOST + suffix):
        assert await observe() == {}
    admitted.assert_not_awaited()


@pytest.mark.asyncio
async def test_denials_and_timeouts_are_distinct_and_budget_is_restored(admitted):
    parent = budget.scope.get()
    with preview.preview(URL):
        for err in (TimeoutError(), ValueError(), budget.DiagnosticCapacity(5)):
            admitted.side_effect = err
            assert await observe() == {}
            assert budget.scope.get() is parent
        for err in (budget.StoreCheckRateLimited(5, "budget_unreadable"), PurchaseRefused("seller_excluded")):
            admitted.side_effect = err
            with pytest.raises(type(err)):
                await observe()
            assert budget.scope.get() is parent
        admitted.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await observe()


@pytest.mark.asyncio
async def test_workers_unscoped_and_expired_requests_never_probe(admitted, monkeypatch):
    with preview.preview(URL):
        for agent, worker in [(None, False), ("agent_a", True)]:
            token = budget.enter(agent, worker=worker)
            try:
                assert await observe() == {}
            finally:
                budget.leave(token)
        preview._observation.get().deadline = 0
        assert await observe() == {}
    monkeypatch.delenv(preview.FLAG)
    with preview.preview(URL):
        assert await observe() == {}
    admitted.assert_not_awaited()


@pytest.mark.asyncio
async def test_two_concurrent_agents_see_only_their_own_product_evidence(admitted):
    async def read(agent, percent):
        token = budget.enter(agent)
        try:
            with preview.preview(URL):
                preview.remember(URL, f"<p>{percent}% off</p>".encode())
                await asyncio.sleep(0)
                return (await observe())["promotion"]["offers"][0]["percent_bps"]
        finally:
            budget.leave(token)
    assert await asyncio.gather(read("agent_a", 10), read("agent_b", 20)) == [1000, 2000]
    admitted.assert_not_awaited()

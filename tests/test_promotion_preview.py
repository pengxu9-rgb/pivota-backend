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
async def test_a_page_offer_is_matched_by_the_sku_the_page_uses(admitted):
    """A read can answer with the store's form ID. The page's own offers name the SKU it lists the item under."""
    offer = ('{"promotions":[{"type":"free_shipping","sku":"A_00-9","threshold":"59.00","currency":"USD"}]}').encode()
    seen = []

    def extract(raw, currency, market, *, product_url, variant_id):
        seen.append(variant_id)
        return []

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(preview.promotion_hints, "extract", extract)
        with preview.preview(URL):
            preview.remember(URL, offer)
            await observe()
            preview.listed_as("A_00-9")
            await observe()
        with preview.preview(URL):  # Never carried into the next request.
            preview.remember(URL, offer)
            await observe()
    assert seen == ["123", "A_00-9", "123"]
    preview.listed_as("other")  # Outside a preview there is nothing to remember.


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["/checkout", "/cart/add", "/account", "/products/serum?code=private",
                                    "/products/serum#campaign", ".elsewhere.example/products/serum"])
async def test_only_approved_literal_product_paths(admitted, suffix):
    with preview.preview("https://" + HOST + suffix):
        assert await observe() == {}
    admitted.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_optional_probe_is_omitted_and_budget_is_restored(admitted):
    parent = budget.scope.get()
    with preview.preview(URL):
        for err in (TimeoutError(), ValueError(), RuntimeError(), budget.DiagnosticCapacity(5),
                    budget.StoreCheckRateLimited(5, "budget_unreadable"), PurchaseRefused("seller_excluded")):
            admitted.side_effect = err
            assert await observe() == {}
            assert budget.scope.get() is parent
        admitted.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await observe()


@pytest.mark.asyncio
async def test_a_refused_or_late_page_says_so_once_where_production_shows_it_and_never_names_the_store(admitted, caplog):
    caplog.set_level("INFO")
    with preview.preview(URL):
        for err, outcome in ((PurchaseRefused("row_variant_unverified"), "unavailable"), (TimeoutError(), "timeout"),
                             (budget.DiagnosticCapacity(5), "budget")):
            caplog.clear()
            admitted.side_effect = err
            assert await observe() == {}
            line, = [r for r in caplog.records if "agent_purchases: promotion" in r.getMessage()]
            assert line.levelname == "WARNING" and f"source=probe outcome={outcome} " in line.getMessage()
            assert not any(private in caplog.text for private in (HOST, "/products/", "serum"))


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


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", [False, True])
async def test_internal_basket_and_picker_pricing_never_open_a_promotion_scope(monkeypatch, selection):
    from types import SimpleNamespace
    from routes import agent_commerce_purchases as route

    monkeypatch.setenv(preview.FLAG, "1")
    monkeypatch.setattr(route.purchase_access, "ensure_fresh", AsyncMock())

    async def price(context, req, **kwargs):
        assert not preview.active()
        assert not preview.wants_rendered(req.product_url)
        return "verified"

    monkeypatch.setattr(route, "_prepare_link_selection_scoped", price)
    assert await route._prepare_link_selection(
        SimpleNamespace(agent_id="agent_a"), SimpleNamespace(product_url=URL), selection=selection) == "verified"

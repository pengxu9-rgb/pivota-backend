"""URL-only rendered discovery. All network, storage and policy calls are simulated."""
import hashlib
import hmac
import json
import time
from unittest.mock import AsyncMock

import httpx
import pytest

from services.payment_orchestration import browser_cart as bridge, storefront_links as links
from services.reap_agentic_purchase import PurchaseRefused


HOST = "www.shop.example.org"
PATH = "/shop/mug"
URL = "https://" + HOST + PATH
SHELL = b'<div id="root"></div><script src="/app.js"></script>'
SKU = "000135"


def proof(**changes):
    value = dict(variant=SKU, quantity=1, currency="USD", unit=250, name="Blue Mug", brand="Acme",
                 observed=int(time.time()), control="b" * 64)
    return {**value, **changes}


@pytest.fixture
def local(monkeypatch):
    monkeypatch.setenv("AGENPAZ_BROWSER_CART_MODE", "portable")
    monkeypatch.setenv("AGENPAZ_STRUCTURED_LINK_ENABLED", "1")
    monkeypatch.setattr(links.live, "any_item", lambda: True)
    monkeypatch.setattr(links.live, "_public_host", lambda *a, **kw: True)
    monkeypatch.setattr(links.live, "_index_exclusion", AsyncMock())
    monkeypatch.setattr(links.policy, "require_seller", AsyncMock())
    monkeypatch.setattr(links, "_require_evidence_storage", AsyncMock())
    monkeypatch.setattr(links, "_get", AsyncMock(return_value=(SHELL, int(time.time()))))
    monkeypatch.setattr(links.store_fetch_budget, "spend", AsyncMock())
    monkeypatch.setattr(bridge, "_call", AsyncMock(side_effect=[{"variant": SKU}, proof()]))
    monkeypatch.setattr(bridge, "open_cart", AsyncMock(side_effect=AssertionError("no cart at preview")))
    return bridge._call


@pytest.mark.parametrize("path", [PATH, "/products/blue-mug"])
async def test_rendered_candidate_is_reproved_under_one_deadline_and_policy(local, path, monkeypatch):
    bounded = AsyncMock(wraps=links._within_budget)
    monkeypatch.setattr(links, "_within_budget", bounded)
    result = await links.select(HOST, "https://" + HOST + path, None, 1, discover=True,
                                api_absent=path.startswith("/products/"))
    assert (result.variant_id, result.unit_minor, result.platform) == (SKU, 250, bridge.PORTABLE)
    assert result.checkout_path == "b" * 64
    body = dict(host=HOST, path=path, strategy=bridge.PORTABLE)
    assert [c.args for c in local.await_args_list] == [("discover", body), ("inspect", dict(body, variant=SKU))]
    assert links.store_fetch_budget.spend.await_count == 3
    calls = bounded.await_args_list
    assert [c.args[1] for c in calls] == [links._read, bridge.discover_product, links._select_page]
    assert len({c.args[0] for c in calls}) == 1
    links._require_evidence_storage.assert_awaited_once_with(SKU)
    links.policy.require_seller.assert_awaited_once()
    assert links.policy.require_seller.await_args.kwargs["brand"] == "Acme"
    links.live._index_exclusion.assert_awaited_once()
    bridge.open_cart.assert_not_awaited()


@pytest.mark.parametrize("candidate", [
    {}, {"variant": 135}, {"variant": None}, {"variant": [SKU]}, {"variant": "0"},
    {"variant": "too long"}, {"variant": SKU, "price": 1}, {"variant": SKU, "choices": []},
    {"variant": SKU, "url": "https://other.example/checkout"},
])
async def test_invalid_candidate_cannot_reach_inspect(local, candidate):
    local.side_effect = [candidate]
    with pytest.raises(PurchaseRefused):
        await links.select(HOST, URL, None, 1, discover=True)
    assert local.await_count == 1
    links._require_evidence_storage.assert_not_awaited()


@pytest.mark.parametrize("updates", [
    {"variant": "135"}, {"variant": "000136"}, {"unit": 0}, {"currency": "JPY"}, {"quantity": 2},
    {"observed": 1}, {"control": ""}, {"url": "https://other.example/checkout"},
])
async def test_id_alone_is_never_evidence(local, updates):
    local.side_effect = [{"variant": SKU}, proof(**updates)]
    with pytest.raises(PurchaseRefused):
        await links.select(HOST, URL, None, 1, discover=True)
    assert local.await_count == 2


@pytest.mark.parametrize("partial", [
    b'<link rel="canonical" href="/other">', b'<meta property="og:url" content="https://other.example">',
    b'<meta property="product:price:amount" content="1.00">', b'<section data-product-sku="other"></section>',
    b'<form method="post"></form>', b'<select name="size"></select>', b'<input type = password>',
    b'<script type="application/ld+json">{"@type":"ItemList"}</script>',
    b'<script type="application/ld+json">{"@type":"Product","offers":{"@type":"Offer"}}</script>',
    b'<script type="application/ld+json">{"@type":"ProductGroup"}</script>',
    b'<div class="captcha"></div>', b'<meta name="generator" content="BigCommerce">',
])
async def test_partial_or_ambiguous_page_is_not_a_shell(local, partial):
    links._get.return_value = (partial + SHELL, int(time.time()))
    with pytest.raises(PurchaseRefused):
        await links.select(HOST, URL, None, 1, discover=True)
    local.assert_not_awaited()


async def test_disabled_and_shared_product_path_gates(local, monkeypatch):
    path = "/products/blue-mug"
    with pytest.raises(PurchaseRefused):
        await links.select(HOST, "https://" + HOST + path, None, 1, discover=True)
    with pytest.raises(ValueError):
        await bridge.discover_product(HOST, path)
    with pytest.raises(ValueError):
        await bridge.inspect_product(HOST, path, SKU)
    monkeypatch.delenv("AGENPAZ_BROWSER_CART_MODE")
    with pytest.raises(PurchaseRefused):
        await links.select(HOST, URL, None, 1, discover=True)
    local.assert_not_awaited()


async def test_seller_block_and_rate_limit_are_not_downgraded(local):
    links.policy.require_seller.side_effect = PurchaseRefused("seller_identity_unverified")
    with pytest.raises(PurchaseRefused) as exc:
        await links.select(HOST, URL, None, 1, discover=True)
    assert exc.value.reason == "seller_identity_unverified"
    assert local.await_count == 2
    limits = links.store_fetch_budget
    limits.spend.side_effect = [None, limits.StoreCheckRateLimited(90)]
    with pytest.raises(limits.StoreCheckRateLimited) as exc:
        await links.select(HOST, URL, None, 1, discover=True)
    assert exc.value.retry_after == 90
    assert local.await_count == 2


@pytest.mark.parametrize("case", ["ok", "nonce", "duplicate"])
async def test_signed_discover_shares_only_the_read_key(monkeypatch, case):
    monkeypatch.setenv("AGENPAZ_BROWSER_CART_MODE", "portable")
    monkeypatch.setenv("AGENPAZ_BROWSER_ORIGIN", "https://render.example.org")
    monkeypatch.setenv("AGENPAZ_BROWSER_INSPECT_KEY", "r" * 48)
    monkeypatch.delenv("AGENPAZ_BROWSER_OPEN_KEY", raising=False)
    monkeypatch.setattr(bridge.pinned_fetch, "resolve_public_addresses", AsyncMock(return_value=["93.184.215.14"]))
    monkeypatch.setattr(bridge.pinned_fetch, "refused_lb_ip_digests", lambda: set())
    monkeypatch.setattr(links.store_fetch_budget, "spend", AsyncMock())

    async def respond(request):
        assert str(request.url) == "https://render.example.org/v1/discover"
        payload = json.loads(request.content)
        assert set(payload) == {"host", "path", "strategy", "at", "nonce", "pins"}
        assert payload["host"] == HOST and payload["path"] == PATH and payload["pins"] == ["93.184.215.14"]
        assert request.headers["X-Cart-Signature"] == hmac.digest(
            b"r" * 48, b"discover\n" + request.content, hashlib.sha256).hex()
        out = json.dumps({"nonce": "other" if case == "nonce" else payload["nonce"], "variant": SKU})
        if case == "duplicate":
            out = out[:-1] + ',"variant":"000135"}'
        return httpx.Response(200, content=out, headers={"Content-Type": "application/json"})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    if case == "ok":
        assert await bridge.discover_product(HOST, PATH) == SKU
    else:
        with pytest.raises(ValueError):
            await bridge.discover_product(HOST, PATH)

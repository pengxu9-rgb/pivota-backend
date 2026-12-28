"""Public catalog fixtures. All I/O is mocked."""
import asyncio
from unittest.mock import AsyncMock
from types import SimpleNamespace

import pytest

from services.payment_orchestration import ucp_catalog_first as u

HOST = "shop.example"
URL = "https://" + HOST + "/product-page/sample-item"
PRODUCT = "11111111-2222-4333-8444-555555555555"
WIX = "https://www.wixapis.com/ecom/ucp/" + PRODUCT + "/mcp"
SHOP = "https://tenant.myshopify.example/api/ucp/mcp"
ROOT = "https://" + HOST + u.ROOT
V = u.VERSION


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(u, "SHOPIFY_SUFFIX", ".myshopify.example")
    monkeypatch.setenv(u.FLAG, "1")
    monkeypatch.setattr(u.agenpaz_eligibility, "page_host_ok", lambda h: h == HOST)
    u._routes.clear()
    yield
    u._routes.clear()


def profile(endpoint=WIX, version=V, actions=("lookup", "search")):
    return {"ucp": {"version": version, "services": {u.SHOP: [
        {"version": version, "transport": "mcp", "endpoint": endpoint}]},
        "capabilities": {u.SHOP + ".catalog." + a: [{"version": version}] for a in actions},
        "supported_versions": {V: ROOT + "/" + V}}}


def rpc(amount=2800, available=True, currency="USD", url=URL):
    variant = {"id": PRODUCT + ":abc", "sku": "soap", "availability": {"available": available},
               "price": {"amount": amount, "currency": currency}}
    return {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {
        "ucp": dict(profile()["ucp"], status="success"),
        "products": [{"id": PRODUCT, "url": url, "variants": [variant]}]}}}


def native(key="soap"):
    return AsyncMock(return_value=SimpleNamespace(variant_id=key, unit_minor=2800, currency="USD"))


@pytest.mark.asyncio
async def test_wix_compat_lookup_then_fresh_search_no_price_cache(monkeypatch):
    read = AsyncMock(side_effect=[profile(version="2026-08-25"), profile(), rpc(), rpc(2999)])
    monkeypatch.setattr(u, "_request", read)
    verify = native(PRODUCT)
    assert await u.checked(HOST, URL, PRODUCT, "US", verify) is verify.return_value
    assert (await u.checked(HOST, URL, "soap", "US", native())).unit_minor == 2800
    calls = [c.args for c in read.await_args_list]
    assert [c[1] for c in calls] == [ROOT, ROOT + "/" + V, WIX, WIX]
    assert calls[2][2]["params"]["name"] == "lookup_catalog"
    assert calls[2][2]["params"]["arguments"]["catalog"] == {"ids": [PRODUCT], "context": {"address_country": "US"}}
    assert calls[3][2]["params"]["name"] == "search_catalog"
    assert calls[3][2]["params"]["arguments"]["catalog"]["query"] == "sample item"


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [rpc(2801), rpc(available=False), rpc(currency="CAD")])
async def test_catalog_is_diagnostic_only(monkeypatch, reply, caplog):
    caplog.set_level("INFO", logger=u.LOG.name)
    read = AsyncMock(side_effect=[profile(), reply])
    monkeypatch.setattr(u, "_request", read)
    verify = native()
    assert await u.checked(HOST, URL, "soap", "US", verify) is verify.return_value
    same_currency = reply["result"]["structuredContent"]["products"][0]["variants"][0]["price"]["currency"] == "USD"
    assert ("comparison=conflict" in caplog.text) == same_currency
    verify.assert_awaited_once()


@pytest.mark.parametrize("status,available", [("in_stock", True), ("low_stock", True), (None, True), ("backorder", False),
                                              ("preorder", False)])
def test_a_catalog_item_sold_for_later_is_not_in_stock(status, available):
    """A catalog may call a backorder available: the store takes the order. Prepare does not."""
    products = rpc()["result"]["structuredContent"]["products"]
    if status:
        products[0]["variants"][0]["availability"]["status"] = status
    assert u._observations(products)["soap"] == (2800, "USD", available)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [None, {}, asyncio.TimeoutError(), profile(actions=()),
                                profile("https://other.example/api/ucp/mcp"),
                                profile(WIX + "?redirect=1"), profile("https://localhost/api/ucp/mcp"),
                                profile("https://store.myshopify.example.attacker.example/api/ucp/mcp"),
                                profile("https://www.wixapis.com/other/mcp")])
async def test_unsupported_profile_has_no_second_request(monkeypatch, bad):
    read = AsyncMock(side_effect=[bad])
    monkeypatch.setattr(u, "_request", read)
    verify = native()
    assert await u.checked(HOST, URL, "soap", "US", verify) is verify.return_value
    read.assert_awaited_once_with(HOST, ROOT)


@pytest.mark.asyncio
async def test_no_cross_tenant_compat_redirect(monkeypatch):
    p = profile(SHOP, "2026-08-25")
    p["ucp"]["supported_versions"][V] = "https://other.myshopify.example" + u.ROOT + "/" + V
    read = AsyncMock(return_value=p)
    monkeypatch.setattr(u, "_request", read)
    await u.checked(HOST, URL, "soap", "US", native())
    read.assert_awaited_once()


@pytest.mark.asyncio
async def test_shopify_gid_and_country_and_url_only_options(monkeypatch):
    data = rpc()
    data["result"]["structuredContent"]["products"][0]["variants"][0]["id"] = "gid://shopify/ProductVariant/42"
    read = AsyncMock(side_effect=[profile(SHOP), data, data])
    monkeypatch.setattr(u, "_request", read)
    monkeypatch.setenv("UCP_AGENT_PROFILE_URL", "https://agent.example/profile")
    await u.checked(HOST, URL, "42", "CA", native("42"))
    sent = read.await_args_list[1].args[2]["params"]["arguments"]
    assert sent["catalog"] == {"ids": ["gid://shopify/ProductVariant/42"], "context": {"address_country": "CA"}}
    assert sent["meta"] == {"ucp-agent": {"profile": "https://agent.example/profile"}}
    verify = AsyncMock(return_value={"variants": [{"variant_id": "42", "unit_price_minor": 2400,
                                                    "currency": "USD", "available": True}]})
    assert await u.checked(HOST, URL, None, "US", verify) is verify.return_value


@pytest.mark.asyncio
async def test_off_budget_and_seller_refusal(monkeypatch):
    read = AsyncMock(side_effect=u.store_fetch_budget.StoreCheckRateLimited(12))
    monkeypatch.setattr(u, "_request", read)
    verify = native()
    with pytest.raises(u.store_fetch_budget.StoreCheckRateLimited):
        await u.checked(HOST, URL, "soap", "US", verify)
    verify.assert_not_called()
    monkeypatch.delenv(u.FLAG)
    await u.checked(HOST, URL, "soap", "US", verify)
    read.assert_awaited_once()
    monkeypatch.setenv(u.FLAG, "1")
    monkeypatch.setattr(u, "_request", AsyncMock(side_effect=[profile(), rpc()]))
    with pytest.raises(u.PurchaseRefused):
        await u.checked(HOST, URL, "soap", "US", AsyncMock(side_effect=u.PurchaseRefused("seller_excluded")))


@pytest.mark.asyncio
async def test_ambiguous_and_noncanonical_results_are_never_bound(monkeypatch):
    duplicate = rpc(2)
    options = duplicate["result"]["structuredContent"]["products"][0]["variants"]
    options.append(dict(options[0], id="other"))
    read = AsyncMock(side_effect=[profile(), duplicate, rpc(2, url=URL.replace("/product-", "//product-")), rpc(True)])
    monkeypatch.setattr(u, "_request", read)
    assert "soap" not in await u._probe(HOST, URL, "soap", "US")
    for _ in range(2):
        assert await u._probe(HOST, URL, "soap", "US") == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("status,raw,headers", [
    (302, b"{}", {"Location": "https://other.example/"}),
    (200, b'{"a":1,"a":2}', {}),
    (200, b"{}", {"Content-Encoding": "gzip"}),
    (200, b"x" * 262145, {}),
    (429, b"{}", {"Retry-After": "23"}),
])
async def test_network_guard_and_meter(monkeypatch, status, raw, headers):
    import httpx
    calls = []

    def transport(pins):
        assert pins == {HOST: ["93.184.216.34"]}

        def handle(req):
            calls.append(req)
            assert req.method == "GET" and str(req.url) == ROOT
            assert "cookie" not in req.headers and "authorization" not in req.headers
            return httpx.Response(status, headers={"Content-Type": "application/json", **headers},
                                  stream=httpx.ByteStream(raw))

        return httpx.MockTransport(handle)

    spend = AsyncMock()
    monkeypatch.setattr(u.store_fetch_budget, "spend", spend)
    monkeypatch.setattr(u.pinned_fetch, "resolve_public_addresses", AsyncMock(return_value=["93.184.216.34"]))
    monkeypatch.setattr(u.pinned_fetch, "refused_lb_ip_digests", lambda: set())
    monkeypatch.setattr(u, "_PinnedTransport", transport)
    if status == 429:
        verify = native()
        for _ in range(2):
            assert await u.checked(HOST, URL, "soap", "US", verify) is verify.return_value
        assert verify.await_count == 2
        assert 58 < u._routes[HOST][0] - u.time.monotonic() <= 60
    else:
        with pytest.raises(ValueError):
            await u._request(HOST, ROOT)
    spend.assert_awaited_once_with(HOST, 1)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_shopify_tenant_cannot_delegate_to_another_tenant(monkeypatch):
    read = AsyncMock(return_value=profile(SHOP))
    monkeypatch.setattr(u, "_request", read)
    assert not await u._route("other.myshopify.example")
    read.assert_awaited_once()


@pytest.mark.asyncio
async def test_shopify_sku_alias_does_not_replace_the_requested_gid(monkeypatch):
    data = rpc()
    data["result"]["structuredContent"]["products"][0]["variants"][0].update(
        id="gid://shopify/ProductVariant/43", sku="42")
    monkeypatch.setattr(u, "_request", AsyncMock(side_effect=[profile(SHOP), data]))
    assert not await u._probe(HOST, URL, "42", "US")


@pytest.mark.asyncio
async def test_no_selected_variant_skips_comparison_entirely(monkeypatch):
    probe = AsyncMock(side_effect=AssertionError("discovery cannot compare an unselected item"))
    monkeypatch.setattr(u, "_probe", probe)
    verify = native()
    assert await u.checked(HOST, URL, None, "US", verify) is verify.return_value
    probe.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError("store"), u.httpx.StreamError("stream"), u.httpx.InvalidURL("url")])
@pytest.mark.parametrize("discovery", [True, False])
async def test_catalog_errors_preserve_native_verification(monkeypatch, error, discovery):
    read = AsyncMock(side_effect=[error] if discovery else [profile(), error])
    monkeypatch.setattr(u, "_request", read)
    verify = native()
    assert await u.checked(HOST, URL, "soap", "US", verify) is verify.return_value
    verify.assert_awaited_once()
    assert read.await_count == (1 if discovery else 2)


@pytest.mark.asyncio
async def test_exhausted_diagnostic_capacity_skips_only_the_probe(monkeypatch):
    monkeypatch.setattr(u, "_request", AsyncMock(side_effect=u.store_fetch_budget.DiagnosticCapacity(1)))
    verify = native()
    assert await u.checked(HOST, URL, "soap", "US", verify) is verify.return_value
    verify.assert_awaited_once()
    assert not u._routes


async def test_the_catalog_check_counts_against_the_time_left_for_the_store_reads(monkeypatch):
    from types import SimpleNamespace

    from routes import agent_commerce_purchases as route
    from services.payment_orchestration import storefront_links as links
    seen = []

    async def native(*args, **kwargs):
        seen.append(links.began.get())

    async def checked(host, url, variant, market, read, *, compatibility=None):
        assert compatibility is None
        started = links.began.get()
        await read()
        assert seen == [started]

    monkeypatch.setattr(route, "_native_link", native)
    monkeypatch.setattr(route.ucp_catalog_first, "checked", checked)
    monkeypatch.setattr(route.live_link, "any_item", lambda: True)
    req = SimpleNamespace(quantity=1, product_url="https://shop.example.org/item/tray", variant_id="7")
    await route._unseen_link(req, None, "shop.example.org", "shop.example.org", "US", dynamic=True)
    assert isinstance(seen[0], float) and links.began.get() is None


def checkout(p, version=V):
    p["ucp"]["capabilities"][u.SHOP + ".checkout"] = [{"version": version}]
    return p


@pytest.mark.parametrize("status", ["unknown", "out_of_stock", "sold_out"])
def test_positive_availability_with_a_contradictory_status_is_not_a_match(status):
    products = rpc()["result"]["structuredContent"]["products"]
    products[0]["variants"][0]["availability"]["status"] = status
    assert not u._observations(products, for_comparison=True)


@pytest.mark.asyncio
async def test_checkout_only_does_not_extend_absent_catalog_ttl(monkeypatch):
    read = AsyncMock(return_value=checkout(profile(actions=())))
    monkeypatch.setattr(u, "_request", read)
    evidence = u.Compatibility()
    await u.checked(HOST, URL, "soap", "US", native(), compatibility=evidence)
    assert evidence.checkout == "advertised" and evidence.catalog == "unverified"
    assert 58 < u._routes[HOST][0] - u.time.monotonic() <= 60
    read.assert_awaited_once_with(HOST, ROOT)


@pytest.mark.asyncio
@pytest.mark.parametrize("answers,declared,catalog", [
    ([checkout(profile(actions=()))], "advertised", "unverified"),
    ([checkout(profile()), asyncio.TimeoutError()], "advertised", "unverified"),
    ([checkout(profile()), rpc(available=False)], "advertised", "conflict"),
    ([checkout(profile()), rpc(currency="JPY")], "advertised", "unverified"),
    ([checkout(profile()), rpc(url=URL + "-other")], "advertised", "unverified"),
    ([profile(), rpc()], "unverified", "match"),
    ([checkout(profile(), "2026-08-25"), rpc()], "unverified", "match"),
    ([checkout(profile("https://foreign.example/api/ucp/mcp"))], "unverified", "unverified"),
    ([profile(version="2026-08-25"), checkout(profile()), rpc()], "advertised", "match"),
    ([profile(version="2026-08-25"), checkout(profile(SHOP))], "unverified", "unverified"),
    ([u.store_fetch_budget.DiagnosticCapacity(1)], "unverified", "unverified"),
    ([{}], "unverified", "unverified"),
])
async def test_advertisement_and_exact_catalog_evidence_are_independent(monkeypatch, answers, declared, catalog):
    read = AsyncMock(side_effect=answers)
    monkeypatch.setattr(u, "_request", read)
    evidence = u.Compatibility()
    verify = native()
    assert await u.checked(HOST, URL, "soap", "US", verify, compatibility=evidence) is verify.return_value
    assert evidence.advisory("structured") == {"checkout_compatibility": {
        "native_evidence": "structured", "ucp_catalog": catalog, "ucp_checkout": declared,
        "guest_checkout": "unverified", "payment": "unverified"}}
    assert read.await_count == len(answers)
    assert all(len(call.args) == 2 or call.args[2]["params"]["name"] == "search_catalog"
               for call in read.await_args_list)


@pytest.mark.parametrize("platform,expected", [
    ("shopify", "shopify"), ("woocommerce", "woocommerce"), ("bigcommerce", "bigcommerce"),
    ("structured", "structured"), ("formget", "form"), ("formpost", "form"),
    ("browserlink", "browser"), ("browsersession", "browser"),
])
def test_only_a_fixed_native_strategy_can_be_exposed(platform, expected):
    result = u.Compatibility()
    assert result.advisory(platform)["checkout_compatibility"]["native_evidence"] == expected
    assert result.advisory("other") == {}


@pytest.mark.parametrize("endpoint,version,expected", [
    ("https://shop.example/api/ucp/mcp", "2026-08-25", "profile_only"),
    ("https://www.shop.example/api/ucp/mcp", "2026-08-25", "profile_only"),
    ("https://attacker.example/api/ucp/mcp", "2026-08-25", "unverified"),
    ("https://shop.example/api/ucp/mcp?next=elsewhere", "2026-08-25", "unverified"),
    ("https://shop.example/api/ucp/mcp", "2026-02-31", "unverified"),
    ("https://shop.example/api/ucp/mcp", V, "unverified"),
    ("https://www.shop.example/api/ucp/mcp", V, "advertised"),
])
async def test_checkout_only_declaration_never_becomes_a_catalog_or_a_route(monkeypatch, endpoint, version, expected):
    host = "www." + HOST
    monkeypatch.setattr(u.agenpaz_eligibility, "page_host_ok", lambda h: h == host)
    read = AsyncMock(return_value=checkout(profile(endpoint, version, actions=()), version))
    monkeypatch.setattr(u, "_request", read)
    for client in ("v1", "v2", "v1"):
        evidence = u.Compatibility(version=client)
        await u.checked(host, "https://" + host + "/item/tray", "soap", "US", native(), compatibility=evidence)
        assert evidence.checkout == ("unverified" if client == "v1" and expected == "profile_only" else expected)
        assert evidence.catalog == "unverified"
    read.assert_awaited_once_with(host, "https://" + host + u.ROOT)
    if expected != "advertised":
        assert await u._route(host) is None
    assert 58 < u._routes[host][0] - u.time.monotonic() <= 60

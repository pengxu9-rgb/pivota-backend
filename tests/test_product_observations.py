"""Read-only observations must never grant a checkout price, alias or store credential."""
import email.utils
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from services.payment_orchestration import product_read as reader, product_page_observation as page
from services.payment_orchestration import ucp_catalog_first as ucp
from services.payment_orchestration.storefront_contract import VerificationError

HOST = "garden.example"
PATH = "/hand-tools/blue-spade"
URL = "https://" + HOST + PATH
PANEL = """
<link rel="canonical" href="https://garden.example/blue-spade">
<div class="product_page-right">
 <div class="general_info product-info">
  <h1 class="product-title">Blue Spade</h1>
  <div class="price-section price"><span class="price-new"></span>
   <span class="price-new">$21.85</span><span class="price-old">$23.00</span>
  </div>
  <ul class="product-section"><li>Brand: <a>Garden</a></li>
   <li>Product Code: <span>A-02</span></li><li>Availability: <span>In Stock</span></li>
  </ul>
 </div>
 <div id="product"><input name="quantity" value="1"/><input type="hidden" name="product_id" value="12"/></div>
</div>
"""


def test_panel_matches_the_display_sku_and_retains_product_id_and_brand():
    for url in (URL, "https://garden.example/blue-spade"):
        result = reader.page_facts(PANEL.encode(), url, "A-02", "USD")
        assert result == reader.Facts("Blue Spade", "A-02", 2185, True, ("Garden",), "12")
    assert not reader.page_facts(PANEL.replace("In Stock", "Out Of Stock").encode(), URL, "A-02", "USD").available


@pytest.mark.parametrize("bad", [
    "<template>" + PANEL + "</template>", PANEL.replace("price-new", "price-new d-none"),
    PANEL * 2, PANEL.replace("garden.example", "foreign.example"), PANEL.replace("blue-spade", "brown-spade"),
    PANEL.replace("A-02", "a-02"), PANEL.replace("$21.85", "$21.859"), PANEL.replace("$21.85", "21.85"),
    PANEL.replace("In Stock", "Preorder"), PANEL.replace("price-new", "price-old"),
    PANEL.replace("price-new\"></span>", "price-new\">$23.00</span>"),
    PANEL.replace("</ul>", "<li>Brand: <a>Other</a></li></ul>"), PANEL.replace('value="1"', 'value="2"'),
    PANEL.replace('name="quantity"', 'name="option[size]"'), PANEL.replace('<h1', '<h1 hidden'),
    PANEL.replace('type="hidden"', 'type="hidden" name="extra"'), PANEL + '<h1>Other item</h1>',
    PANEL + '<script type="application/ld+json">{"@type":"Product"}</script>',
    PANEL + '<meta property="product:price:amount" content="15">', PANEL + '<div itemprop="price">2</div>',
])
def test_ambiguous_panel_does_not_become_an_offer(bad):
    with pytest.raises((ValueError, KeyError)):
        reader.page_facts(bad.encode(), URL, "A-02", "USD")


@pytest.mark.parametrize("wanted,currency", [(None, "USD"), ("12", "USD"), ("A-02", None), ("A-02", "CAD")])
def test_currency_and_item_cannot_be_guessed(wanted, currency):
    with pytest.raises(ValueError):
        reader.page_facts(PANEL.encode(), URL, wanted, currency)


def headers(age=0, dated=0):
    return httpx.Headers({"Date": email.utils.formatdate(1800000000 - dated, usegmt=True), "Age": str(age)})


@pytest.mark.parametrize("age,dated,expected", [(0, 0, None), (951, 0, 951), (570, 570, 570), (0, 3600, 3600)])
def test_age_is_explicit_even_if_date_was_reset(age, dated, expected):
    assert page._metadata(headers(age, dated), 1800000000) == (None, 1800000000 - expected if expected else None)


@pytest.mark.parametrize("bad", [headers(3601), headers(0, 3601), headers(0, -5), headers("-1"), headers("1,2"),
    httpx.Headers(), httpx.Headers(list(headers().items()) + [("set-cookie", "currency=USD"), ("set-cookie", "currency=CAD")]),
    httpx.Headers(dict(headers(), vary="*")), httpx.Headers(dict(headers(), **{"set-cookie": "currency=CAD"}))])
def test_ambiguous_dates_ages_and_currency_are_refused(bad):
    with pytest.raises(ValueError):
        page._metadata(bad, 1800000000)


@pytest.mark.asyncio
async def test_read_only_pinned_fetch_no_replay_or_credentials(monkeypatch):
    client = httpx.AsyncClient
    calls = []

    def answer(req):
        calls.append(req)
        assert req.method == "GET" and str(req.url) == URL
        assert "cookie" not in req.headers and "authorization" not in req.headers
        return httpx.Response(200, headers={"Content-Type": "text/html", "Date": email.utils.formatdate(usegmt=True),
            "Age": "570", "Set-Cookie": "currency=USD; Path=/", "Cache-Control": "no-store"},
            stream=httpx.ByteStream(PANEL.encode()))

    def factory(**kwargs):
        assert not kwargs["follow_redirects"] and not kwargs["trust_env"]
        assert isinstance(kwargs["transport"], page._PinnedTransport)
        return client(transport=httpx.MockTransport(answer))

    monkeypatch.setattr(page.pinned_fetch, "resolve_public_addresses", AsyncMock(return_value=["93.184.215.14"]))
    monkeypatch.setattr(page.pinned_fetch, "refused_lb_ip_digests", lambda: set())
    monkeypatch.setattr(page.store_fetch_budget, "spend", AsyncMock())
    monkeypatch.setattr(httpx, "AsyncClient", factory)
    monkeypatch.setattr(reader, "_catalog", AsyncMock(return_value=None))
    facts, source = await reader._observe(HOST, URL, PATH, "A-02", "US", "USD")
    assert source == "structured_page" and facts.minor == 2185 and 570 <= time.time() - facts.cached_at < 575
    with pytest.raises(VerificationError, match="store_response_stale"):
        await reader.links._read(HOST, PATH, "text/html")
    assert len(calls) == page.store_fetch_budget.spend.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["valid", "wrong_id", "cross_site", "different_path", "query", "different_handle",
                                     "two_products", "untrusted", "purchase", "wrong_tenant"])
async def test_only_read_only_delegated_exact_variant_can_use_a_checkout_subdomain(monkeypatch, change):
    endpoint = "https://garden.myshopify.com/api/ucp/mcp" if change != "wrong_tenant" else f"https://{HOST}/api/ucp/mcp"
    url = "https://garden.example/products/blue-spade"
    alias = url.replace("garden.example", "checkout.garden.example")
    variant = {"id": "gid://shopify/ProductVariant/12", "sku": "12", "price": {"amount": 200, "currency": "USD"},
               "availability": {"available": True}}
    item = {"id": "gid://shopify/Product/20", "url": alias, "title": "Spade", "handle": "blue-spade", "variants": [variant]}
    if change == "wrong_id":
        variant["id"] += "3"
    if change == "cross_site":
        item["url"] = alias.replace("garden.example", "garden.example.other")
    if change == "different_path":
        item["url"] += "-different"
    if change == "query":
        item["url"] += "?id=12"
    if change == "different_handle":
        item["handle"] = "red-spade"
    products = [item, item] if change == "two_products" else [item]
    data = {"ucp": {"version": ucp.VERSION, "status": "success", "capabilities": {
        ucp.SHOP + ".catalog.lookup": [{"version": ucp.VERSION}]}}, "products": products}
    monkeypatch.setattr(ucp, "_route", AsyncMock(return_value=ucp.Catalog(endpoint, True, False)))
    monkeypatch.setattr(ucp, "_request", AsyncMock(return_value={"jsonrpc": "2.0", "id": 1,
                                                               "result": {"structuredContent": data}}))
    monkeypatch.setattr(reader.policy, "page_host_ok", lambda h: h == "checkout." + HOST and change != "untrusted")
    monkeypatch.setattr(reader.policy.admission, "seller_registrable_domain", lambda h: HOST)
    result = await ucp._products(HOST, url, "12", "US", for_read=change != "purchase")
    assert result == (products if change == "valid" else [])
    assert ucp._request.await_count == 1 and ucp._request.await_args.args[1] == endpoint


@pytest.mark.asyncio
async def test_alias_requires_both_seller_checks_and_cached_price_reports_its_age(monkeypatch):
    req = SimpleNamespace(merchant_domain=HOST, product_url=URL, variant_id="A-02", market_country="US",
                          model_fields_set={"variant_id"}, quantity=1)
    monkeypatch.setattr(reader, "enabled", lambda agent: True)
    monkeypatch.setattr(reader.live, "market_currency", lambda m: "USD")
    monkeypatch.setattr(reader.live, "_public_host", lambda *a, **kw: True)
    monkeypatch.setattr(reader.policy, "eligible", AsyncMock(return_value=True))
    monkeypatch.setattr(reader, "_seller", AsyncMock(side_effect=[None, reader.PurchaseRefused("seller_excluded")]))
    facts = reader.Facts("Blue Spade", "A-02", 2185, True, catalog_host="checkout." + HOST)
    monkeypatch.setattr(reader, "_observe", AsyncMock(return_value=(facts, "ucp")))
    with pytest.raises(reader.PurchaseRefused):
        await reader.read(req, "agent_a")
    assert [c.args[0] for c in reader._seller.await_args_list] == [HOST, "checkout." + HOST]
    monkeypatch.setattr(reader, "_seller", AsyncMock())
    reader._observe.return_value = (reader.replace(facts, catalog_host=None, cached_at=int(time.time())-350), "structured_page")
    result = await reader.read(req, "agent_b")
    assert result["product_read"]["observation_age_seconds"] >= 350 and "selection" not in result
    for exc, code in [(TimeoutError(), "store_timeout"), (VerificationError("store_response_stale"), "store_response_stale")]:
        reader._observe.side_effect = exc
        with pytest.raises(reader.PurchaseRefused) as caught:
            await reader.read(req, "agent_b")
        assert caught.value.verification_reason == code

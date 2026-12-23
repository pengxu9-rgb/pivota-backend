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


@pytest.mark.parametrize("wanted,currency", [(None, None), (None, "CAD"), ("12", "USD"), ("A-02", None), ("A-02", "CAD")])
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
        assert req.method == "GET" and str(req.url).split("?nocache=")[0] == URL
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
    # The dated listing is one GET. The purchase check asks for an uncached copy, and refuses a cached one.
    assert len(calls) == page.store_fetch_budget.spend.await_count == 3
    assert [bool(c.url.query) for c in calls] == [False, False, True]


@pytest.mark.asyncio
@pytest.mark.parametrize("second,expected", [({}, "new"), ({"echo": "1"}, "new"), ({"Age": "3601"}, "stale"), ({"Age": "30"}, "dated"),
                                             ({"status": 403}, "stale"), ({"status": 302}, "stale")])
async def test_a_listing_too_old_to_show_gets_one_uncached_attempt(monkeypatch, second, expected):
    client = httpx.AsyncClient
    calls = []

    def answer(req):
        calls.append(req.url)
        extra = {"Age": "18000"} if len(calls) == 1 else {k: v for k, v in second.items() if k != "status"}
        return httpx.Response(second.get("status", 200) if len(calls) > 1 else 200,
                              headers={"Content-Type": "text/html", "Date": email.utils.formatdate(usegmt=True), **extra},
                              stream=httpx.ByteStream(b"old" if len(calls) == 1 else b"?" * ("echo" in second) + (
                                  req.url.query if "echo" in second else b"") + b"new"))

    monkeypatch.setattr(page.pinned_fetch, "resolve_public_addresses", AsyncMock(return_value=["93.184.215.14"]))
    monkeypatch.setattr(page.pinned_fetch, "refused_lb_ip_digests", lambda: set())
    monkeypatch.setattr(page.store_fetch_budget, "spend", AsyncMock())
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(answer)))
    if expected == "stale":
        with pytest.raises(VerificationError, match="store_response_stale"):
            await page.read_html(HOST, PATH)
    else:
        seen = await page.read_html(HOST, PATH)
        assert seen.body == b"new" and (seen.cached_at is not None) == (expected == "dated")
    assert len(calls) == page.store_fetch_budget.spend.await_count == 2
    assert calls[0].path == calls[1].path == PATH and not calls[0].query and calls[1].query.startswith(b"nocache=")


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


@pytest.mark.parametrize("cookie", [
    "currency=USD; Max-Age=0", "currency=USD; Max-Age=-1", "currency=USD; Max-Age=60",
    "currency=USD; Expires=Thu, 01 Jan 1970 00:00:00 GMT", "currency=USD; Expires=bad",
    "currency=USD; Path=/elsewhere", "currency=USD; Path=/hand", "currency=USD; Path=relative",
    "currency=USD; Domain=unrelated.example", "currency=USD; Domain=example",
    "currency=USD; Path=/; Path=/other", "currency=USD; Max-Age=100; Max-Age=200",
])
def test_currency_must_apply_to_this_response(cookie):
    h = headers(60)
    h["set-cookie"] = cookie
    with pytest.raises(VerificationError, match="price_unverified"):
        page._metadata(h, 1800000000, HOST, PATH)


@pytest.mark.parametrize("scope", ["", "; Path=/", "; Path=/hand-tools", "; Path=/hand-tools/",
                                   "; Domain=.garden.example; Path=/; Secure; Max-Age=61"])
def test_scoped_usd_cookie(scope):
    h = headers(60)
    h["set-cookie"] = "currency=USD" + scope
    assert page._metadata(h, 1800000000, HOST, PATH) == ("USD", 1799999940)


@pytest.mark.parametrize("attr", ["hidden", 'class="d-none"', 'style="display: none"',
                                  'style="visibility:hidden"', 'aria-hidden="true"'])
def test_hidden_parent_invalidates_panel(attr):
    with pytest.raises(VerificationError):
        reader.page_facts(f"<div {attr}><div>{PANEL}</div></div>".encode(), URL, "A-02", "USD")


def panel_with_extra_price(extra):
    marker = '<div class="price-section price">'
    return PANEL.replace(marker, marker + extra).encode()


@pytest.mark.parametrize("extra", ["$15.00", "CAD", "<span>EUR</span>", "<div>$12.00</div>",
    '<div class="reward-block">1 or more $12.00</div>',
    '<div class="reward-block">CAD</div>', '<span class="price-old">$23.00</span>'])
def test_conflicting_price_evidence(extra):
    with pytest.raises(ValueError):
        reader.page_facts(panel_with_extra_price(extra), URL, "A-02", "USD")


def test_separate_bulk_discount_does_not_replace_unit_price():
    html = panel_with_extra_price('<div class="reward-block"><span>Everyday Low Price</span>'
                                  '<span>1 or more $21.85</span>'
                                  '<span>3 or more $20.70</span></div>')
    assert reader.page_facts(html, URL, "A-02", "USD").minor == 2185


def test_missing_panel_currency_reports_price_reason():
    with pytest.raises(VerificationError, match="price_unverified"):
        reader.page_facts(PANEL.encode(), URL, "A-02", None)


@pytest.mark.asyncio
async def test_http_failure_is_not_reported_as_product_metadata(monkeypatch):
    from services.reap_agentic_purchase import PurchaseRefused
    monkeypatch.setattr(reader, "enabled", lambda *_: True)
    monkeypatch.setattr(reader.live, "_public_host", lambda *a, **k: True)
    monkeypatch.setattr(reader.policy, "eligible", AsyncMock(return_value=True))
    monkeypatch.setattr(reader, "_observe", AsyncMock(side_effect=httpx.ReadError("offline")))
    req = SimpleNamespace(product_url=URL, market_country="US", variant_id="A-02", quantity=1,
                          merchant_domain=HOST, model_fields_set={"variant_id"})
    with pytest.raises(PurchaseRefused) as err:
        await reader.read(req, "test")
    assert err.value.verification_reason == "store_response_invalid"


@pytest.mark.parametrize("text", ["CAD", "€14.99", "15.00", "$12.00"])
def test_second_offer_beside_price_section(text):
    raw = PANEL.replace("</h1>", f"</h1><span>{text}</span>").encode()
    with pytest.raises(VerificationError):
        reader.page_facts(raw, URL, "A-02", "USD")


@pytest.mark.asyncio
async def test_browser_cannot_replace_disputed_panel(monkeypatch):
    monkeypatch.setenv("AGENPAZ_BROWSER_INSPECT_KEY", "test")
    monkeypatch.setattr(reader, "_catalog", AsyncMock(return_value=None))
    monkeypatch.setattr(page, "read_html", AsyncMock(return_value=page.Observation(PANEL.encode(), None, None)))
    render = AsyncMock()
    monkeypatch.setattr(reader, "_render_shell", render)
    with pytest.raises(VerificationError, match="price_unverified"):
        await reader._observe(HOST, URL, PATH, "A-02", "US", "USD")
    render.assert_not_called()

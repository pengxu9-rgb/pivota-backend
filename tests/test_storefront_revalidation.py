"""Read-only storefront selection. Network, database and seller calls use local fixtures."""
import asyncio
import email.utils
import json
import re
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from services.payment_orchestration import storefront_links as links
from services.payment_orchestration.storefront_contract import VerificationError
from services.reap_agentic_purchase import PurchaseRefused

HOST = "plant.example.org"
URL = "https://" + HOST + "/product/tray/"
TAG = '"v-11"'
DOC = {"id": 123, "name": "Tray", "type": "simple", "permalink": URL, "has_options": False,
       "is_purchasable": True, "is_in_stock": True, "add_to_cart": {"minimum": 1, "maximum": 20},
       "prices": {"currency_code": "USD", "currency_minor_unit": 3, "price": "1350"},
       "brands": [{"name": "Tools", "link": "https://" + HOST + "/brand/garden/tools/"},
                  {"name": "Garden", "link": "https://" + HOST + "/brand/garden/"}]}


def _woo(doc):
    return links._woo(json.dumps(doc).encode(), URL, "123")


def test_brand_evidence_and_exact_usd_scale():
    assert _woo(DOC) == ("Tray", "Garden", 135, None)
    attr = {"name": "Brand", "terms": [{"name": "Garden"}]}
    assert _woo(dict(DOC, brands=[], attributes=[attr]))[1] == "Garden"
    for changes in ({"brands": []}, {"brands": [{"name": "X"}, {"name": "Y"}]},
                    {"attributes": [dict(attr, terms=[{"name": "Other"}])]},
                    {"prices": dict(DOC["prices"], price="1351")},
                    {"prices": dict(DOC["prices"], price_range={"min": "1350"})},
                    {"prices": dict(DOC["prices"], currency_code="CAD")},
                    {"brands": [DOC["brands"][0], {"name": "Other", "link": "https://elsewhere.org/brand/garden/"}]}):
        with pytest.raises(ValueError):
            _woo(dict(DOC, **changes))


@pytest.fixture
def local(monkeypatch):
    monkeypatch.setenv("A2A_WOO_CHECKOUT_LINK_ENABLED", "1")
    monkeypatch.setenv("AGENPAZ_GUEST_CART_ENABLED", "1")
    monkeypatch.delenv("AGENPAZ_BROWSER_CART_MODE", raising=False)
    monkeypatch.setattr(links, "_require_evidence_storage", AsyncMock())
    monkeypatch.setattr(links.live, "_known", AsyncMock(return_value=False))
    monkeypatch.setattr(links.live, "_public_host", lambda *a, **kw: True)
    monkeypatch.setattr(links.live, "_index_exclusion", AsyncMock())
    monkeypatch.setattr(links.policy, "require_seller", AsyncMock())
    monkeypatch.setattr(links.pinned_fetch, "resolve_public_addresses", AsyncMock(return_value=["93.184.215.14"]))
    monkeypatch.setattr(links.pinned_fetch, "refused_lb_ip_digests", lambda: set())
    monkeypatch.setattr(links.store_fetch_budget, "spend", AsyncMock())
    client = httpx.AsyncClient
    replies = []

    def respond(request):
        assert request.url.host == HOST and request.method == "GET"
        assert not any(k in request.headers for k in ("cookie", "authorization"))
        return replies.pop(0)(request)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond)))
    return replies


def _reply(body, status=200, mime="text/html", **headers):
    return lambda req: httpx.Response(status, stream=httpx.ByteStream(body.encode() if isinstance(body, str) else body), headers={
        "Content-Type": mime, "Date": email.utils.formatdate(usegmt=True), **headers})


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("blocked", ["Tools", "Garden"])
async def test_each_taxonomy_brand_is_checked_on_initial_and_worker_reads(local, existing, blocked):
    local.append(_reply(json.dumps(DOC), mime="application/json"))

    async def gate(host, seller, **kw):
        assert kw["worker"] == existing and host == HOST
        if kw["brand"] == blocked:
            raise PurchaseRefused("seller_excluded")

    links.policy.require_seller.side_effect = gate
    with pytest.raises(PurchaseRefused) as exc:
        await links.select(HOST, URL, "123", 1, existing=existing,
                           original_platform="woocommerce" if existing else None)
    assert exc.value.reason == "seller_excluded"


@pytest.mark.parametrize("mode", ["same", "new", "changed", "old", "backdated", "stale", "weak", "absent", "conditional_weak"])
async def test_revalidation_only_uses_fresh_evidence_and_meters_each_request(local, mode):
    now = time.time()
    old = email.utils.formatdate(now - (2 if mode == "backdated" else 3600), usegmt=True)
    local.append(_reply(b"old", Age="3600", Date=old, ETag="W/" + TAG if mode == "weak" else TAG))

    def second(req):
        if mode == "weak":
            assert "If-None-Match" not in req.headers
            return _reply(b"", status=304, ETag="W/" + TAG)(req)
        assert req.headers["If-None-Match"] == TAG and req.url.path == "/item/tray"
        if mode == "new":
            return _reply(b"new", ETag='"new"')(req)
        return _reply(b"", status=304, ETag={"changed": '"x"', "absent": "", "conditional_weak": "W/" + TAG}.get(mode, TAG),
                      Age="1" if mode == "stale" else "0",
                      Date=old if mode == "old" else email.utils.formatdate(now - (6 if mode == "backdated" else 0), usegmt=True))(req)

    local.append(second)
    if mode in ("same", "new"):
        raw, observed = await links._read(HOST, "/item/tray", "text/html")
        assert raw == (b"new" if mode == "new" else b"old") and links.live._fresh(observed)
        assert links.store_fetch_budget.spend.await_count == 2
        return

    def third(req):
        # The validator's answer was no proof. Nothing of the stored page may be used, or asked about again.
        assert "If-None-Match" not in req.headers and re.fullmatch(rb"nocache=[0-9a-f]{16}", req.url.query)
        return _reply(b"", status=304, ETag=TAG)(req)

    local.append(third)
    with pytest.raises(VerificationError, match="store_response_stale"):
        await links._read(HOST, "/item/tray", "text/html")
    assert links.store_fetch_budget.spend.await_count == 3 and not local


@pytest.mark.parametrize("tag", [None, 'W/"old"'])
@pytest.mark.parametrize("mode", ["fresh", "keyed", "stale", "backdated", "304", "no-store", "vary", "budget", "blocked", "future"])
async def test_uncertain_validator_requires_a_new_metered_fresh_body(local, tag, mode):
    headers = {"Age": "120"}
    if tag:
        headers["ETag"] = tag
    if mode == "no-store":
        headers["Cache-Control"] = "no-store"
    if mode == "vary":
        headers["Vary"] = "*"
    if mode == "future":
        headers["Date"] = email.utils.formatdate(time.time() + 60, usegmt=True)
    local.append(_reply(b"stale price", **headers))

    literal = mode not in ("no-store", "vary")  # Asking for the same address again cannot help after these.

    def second(req):
        assert req.url.path == "/item/Brush-Kit" and req.url.query == b""
        assert "If-None-Match" not in req.headers and req.headers["Cache-Control"] == "no-cache, max-age=0"
        return _reply(b"new price", Age="0" if mode == "fresh" else "120")(req)

    def keyed(req):
        # The same page, under a random key no cache can hold. Nothing else is added to it.
        assert req.url.path == "/item/Brush-Kit" and re.fullmatch(rb"nocache=[0-9a-f]{16}", req.url.query)
        assert "If-None-Match" not in req.headers and req.headers["Cache-Control"] == "no-cache, max-age=0"
        return _reply(b"new price", status={"304": 304, "blocked": 403}.get(mode, 200),
                      **{k: v for k, v in headers.items() if k in ("Cache-Control", "Vary")}, Age="1" if mode == "stale" else "0",
                      Date=email.utils.formatdate(time.time() - (6 if mode == "backdated" else 0), usegmt=True))(req)

    local.extend(([second] if literal else []) + [keyed])
    if mode == "budget":
        links.store_fetch_budget.spend.side_effect = [None, links.store_fetch_budget.StoreCheckRateLimited(31)]
    read = links._read(HOST, "/item/Brush-Kit", "text/html")
    if mode in ("fresh", "keyed", "no-store", "vary"):
        # The first answer came from a cache, whatever it says about itself. Only the new one is used.
        assert (await read)[0] == b"new price"
    elif mode == "budget":
        with pytest.raises(links.store_fetch_budget.StoreCheckRateLimited) as exc:
            await read
        assert exc.value.retry_after == 31 and len(local) == 2
    else:
        with pytest.raises(VerificationError, match="store_response_stale"):
            await read
    assert links.store_fetch_budget.spend.await_count == {"future": 1}.get(
        mode, 2 if mode in ("fresh", "budget") or not literal else 3)


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("keyed", ["never asked", "redirects", "blocked", "missing", "echoes"])
async def test_a_store_that_answers_the_same_address_fresh_keeps_working(local, monkeypatch, existing, keyed):
    """The same request sequence as before the extra key, for a new read and for the worker's check of an open purchase.
    A store that would refuse or echo the key is never even asked with it."""
    monkeypatch.setenv("AGENPAZ_STRUCTURED_LINK_ENABLED", "1")
    url = f"https://{HOST}/item/tray"
    page = (f'<link rel="canonical" href="{url}"><script type="application/ld+json">' + json.dumps(
        {"@context": "https://schema.org", "@type": "Product", "sku": "125", "name": "Tray", "brand": "Garden", "url": url,
         "offers": {"@type": "Offer", "sku": "125", "availability": "InStock", "price": "1.25", "priceCurrency": "USD",
                    "checkoutPageURLTemplate": f"https://{HOST}/cart?sku={{id}}"}}) + "</script>")

    def store(first):
        def answer(req):
            if not req.url.query:
                return _reply(page, Age="40" if first or keyed == "echoes" else "0")(req)
            assert keyed == "echoes"
            return _reply(page.replace(url + '"', url + "?" + req.url.query.decode() + '"'))(req)
        return answer

    local.extend([store(True), store(False), store(False)])
    selected = await links.select(HOST, url, "125", 1, existing=existing,
                                  original_platform="structured" if existing else None)
    # When only the keyed answer is new, a page that repeats our own key still names the page we asked for.
    assert selected.unit_minor == 125 and len(local) == (0 if keyed == "echoes" else 1)


PICTURE = "https://cdn.example.com/tray.jpg"


@pytest.fixture
def pictured(local, monkeypatch):
    monkeypatch.setenv("AGENPAZ_STRUCTURED_LINK_ENABLED", "1")
    monkeypatch.setenv(links.live.PRODUCT_IMAGE, "1")
    url = f"https://{HOST}/item/tray"
    local.append(_reply(f'<link rel="canonical" href="{url}"><script type="application/ld+json">' + json.dumps(
        {"@context": "https://schema.org", "@type": "Product", "sku": "125", "name": "Tray", "brand": "Garden", "url": url,
         "image": PICTURE,
         "offers": {"@type": "Offer", "sku": "125", "availability": "InStock", "price": "1.25", "priceCurrency": "USD",
                    "checkoutPageURLTemplate": f"https://{HOST}/cart?sku={{id}}"}}) + "</script>"))
    return url


@pytest.mark.parametrize("age, picture", [(0, PICTURE), (4, PICTURE), (6.1, None), (7, None)])
async def test_a_picture_is_read_only_while_time_is_left(pictured, monkeypatch, age, picture):
    read, calls = links.live_product_picture.page_picture, []
    monkeypatch.setattr(links.live_product_picture, "page_picture", lambda *a: calls.append(a) or read(*a))
    token = links.began.set(time.monotonic() - age)
    try:
        selected = await links.select(HOST, pictured, "125", 1)
    finally:
        links.began.reset(token)
    assert (selected.unit_minor, selected.image_url, len(calls)) == (125, picture, 1 if picture else 0)


async def test_a_slow_picture_is_left_behind_and_the_purchase_goes_on(pictured, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(links.live_product_picture, "page_picture", lambda *a: release.wait(5) and PICTURE)
    monkeypatch.setattr(links, "_PICTURE_SECONDS", 1.0)
    start = time.monotonic()
    try:
        selected = await links.select(HOST, pictured, "125", 1)  # `began` is unset: the check's own start counts.
        took = time.monotonic() - start
    finally:
        release.set()
    assert (selected.unit_minor, selected.image_url) == (125, None) and took < 3


async def test_a_native_miss_before_the_page_counts_against_its_picture(pictured):
    from routes import agent_commerce_purchases as routes

    req = SimpleNamespace(product_url=pictured, variant_id="125", quantity=1)
    assert links.began.get() is None
    selected = await routes._page_proof(req, HOST, HOST, absent_since=time.monotonic() - 6.2)
    assert (selected.unit_minor, selected.image_url) == (125, None) and links.began.get() is None


async def test_a_page_the_store_builds_gets_longer_than_a_repeat_and_the_shared_deadline_still_ends_it(local, monkeypatch):
    waits, clients = [], []
    metered, client = links.store_fetch_budget.metered, links.httpx.AsyncClient

    async def spy(host, read, timeout, units=1):
        waits.append(timeout)
        return await metered(host, read, timeout, units)

    def build(*args, **kwargs):
        clients.append(kwargs["timeout"])
        return client(*args, **kwargs)

    monkeypatch.setattr(links.store_fetch_budget, "metered", spy)
    monkeypatch.setattr(links.httpx, "AsyncClient", build)
    local.extend([_reply(b"old", Age="9"), _reply(b"new")])
    assert (await links._read(HOST, "/item/tray", "text/html"))[0] == b"new"
    local.extend([_reply(b"old", Age="9", ETag='"v1"'), _reply(b"old", Age="10"), _reply(b"new")])
    assert (await links._read(HOST, "/item/tray", "text/html"))[0] == b"new"
    assert waits == [4, 2.25, 4, 2.25, 4] and clients == [4, 2, 4, 2, 4]
    waits.clear(), clients.clear(), local.append(_reply(b"new"))
    token = links.store_fetch_budget.enter("agent", product_read=True)
    try:
        with links.store_fetch_budget.promotion_comparison():
            assert (await links._read(HOST, "/item/tray", "text/html"))[0] == b"new"
    finally:
        links.store_fetch_budget.leave(token)
    assert waits == [2.25] and clients == [2]  # An optional hint never holds up the answer it goes with.

    async def slow(*args):
        await asyncio.sleep(1)

    with pytest.raises(asyncio.TimeoutError):
        await links._within_budget(time.monotonic() - 6.99, slow)
    # What ran before the reads counts too, against the time the gateway waits.
    token = links.began.set(time.monotonic() - 7.99)
    try:
        with pytest.raises(asyncio.TimeoutError):
            await links._within_budget(time.monotonic(), slow)
    finally:
        links.began.reset(token)


async def test_a_shops_link_gets_as_long_as_its_id(local, monkeypatch):
    """A slow shop answers both in the same time. A link that got less timed out, while the ID of the same item worked."""
    metered, waits = links.store_fetch_budget.metered, {}

    async def spy(host, read, timeout, units=1):
        waits[len(waits)] = timeout
        return await metered(host, read, timeout, units)

    monkeypatch.setattr(links.store_fetch_budget, "metered", spy)
    for path in ("?slug=tray", "/123"):
        local.append(_reply(json.dumps(DOC), mime="application/json"))
        await links._read(HOST, "/wp-json/wc/store/v1/products" + path, "application/json")
    # The page of a large shop takes three seconds. The caller's shared deadline still ends the whole check.
    assert waits[0] == waits[1] and 4 <= waits[0] < 7


async def test_every_fresh_copy_has_its_own_key_and_api_answers_never_get_one(local):
    keys = []
    for _ in range(2):
        local.extend([_reply(b"old", Age="9")] * 2)
        local.append(lambda req: keys.append(req.url.query) or _reply(b"new")(req))
        assert (await links._read(HOST, "/item/tray", "text/html"))[0] == b"new"
    assert len(set(keys)) == 2
    local.append(_reply(b"{}", mime="application/json", Age="9"))
    with pytest.raises(VerificationError, match="store_response_stale"):
        await links._read(HOST, "/wp-json/wc/store/v1/products?slug=tray", "application/json")
    assert not local


@pytest.mark.parametrize("mode", ["cartel", "wrong", "missing", "denied", "existing", "unbranded", "only"])
async def test_empty_woo_404_needs_independent_big_cartel_proof(local, mode):
    local.append(_reply(b'{"code":"not_found"}' if mode == "missing" else b"",
                        403 if mode == "denied" else 404, "application/json"))
    product = {"@context": "https://schema.org", "@type": "Product", "sku": "99", "name": "Tray", "brand": "Garden",
               "offers": {"@type": "Offer", "sku": "123", "availability": "InStock", "price": "1.25",
                          "priceCurrency": "USD"}}
    page = (f'<link rel="canonical" href="{URL}"><meta name="generator" content="Big Cartel">'
            f'<script type="application/ld+json">{json.dumps(product)}</script>'
            '<form method="post" action="/cart"><input type="hidden" name="cart[add][id]" value="123"></form>')
    if mode == "wrong":
        page = page.replace('value="123"', 'value="999"')
    if mode == "unbranded":
        page = page.replace("Big Cartel", "Other")
    local.append(_reply(page))
    call = links.select(HOST, URL, "123", 1, existing=mode == "existing",
                        original_platform="woocommerce" if mode == "existing" else None, woo_only=mode == "only")
    if mode == "cartel":
        assert (await call).unit_minor == 125
    else:
        with pytest.raises(PurchaseRefused):
            await call
    assert len(local) == int(mode in ("missing", "denied", "existing", "only"))


def test_og_corroboration_never_overrides_conflict_or_changes_leading_zeroes():
    offer = {"@type": "Offer", "availability": "InStock", "price": 2, "priceCurrency": "USD",
             "checkoutPageURLTemplate": "https://" + HOST + "/cart?sku={id}"}
    product = {"@context": "https://schema.org", "@type": "Product", "sku": 123, "url": URL,
               "name": "Tray", "offers": offer}
    raw = (f'<meta property="og:type" content="product"><meta property="og:url" content="{URL}">'
           '<meta property="product:brand" content="Garden">'
           f'<script type="application/ld+json">{json.dumps(product)}</script>').encode()
    assert links._page_item(raw, URL, "123")[1:4] == ("Tray", "Garden", 200)
    for body, sku in [(raw, "0123"), (raw.replace(b"og:url", b"unused"), "123"),
                      (raw + b'<link rel="canonical" href="/another">', "123"),
                      (raw + b'<meta property="og:brand" content="Other">', "123")]:
        with pytest.raises(VerificationError):
            links._page_item(body, URL, sku)


def test_group_price_is_never_used_for_an_individual_variant():
    url = "https://" + HOST + "/shop/p/item"
    def page(second="4.25", sold=False):
        doc = {"@context": "https://schema.org", "@type": "Product", "name": "Tray", "brand": "Garden",
               "offers": {"@type": "AggregateOffer", "offerCount": 2, "availability": "InStock",
                          "lowPrice": 3.25, "highPrice": 4.25, "priceCurrency": "USD"}}
        item = {"title": "Tray", "id": "main", "fullUrl": "/shop/p/item", "soldOut": False, "onSale": False,
                "variants": [{"id": "a", "sku": "01", "price": {"value": "3.25", "currency": "USD"}},
                             {"id": "b", "sku": "02", "price": {"value": second, "currency": "USD"},
                              "soldOut": sold, "qtyInStock": 4}]}
        return (f'<link rel="canonical" href="{url}"><article data-item-id="main">'
                f'<div class="product-detail" data-context=\'{json.dumps({"product": item})}\'></div></article>'
                f'<script type="application/ld+json">{json.dumps(doc)}</script>').encode()
    assert links._page_item(page(), url, "02", rendered=True)[3] == 425
    for body, sku in ((page(), "2"), (page("4.99"), "02"), (page(sold=True), "02")):
        with pytest.raises(VerificationError):
            links._page_item(body, url, sku, rendered=True)


async def test_exhausted_budget_never_starts_another_read():
    operation = AsyncMock()
    with pytest.raises(TimeoutError):
        await links._within_budget(time.monotonic() - 8, operation)
    operation.assert_not_called()


async def test_slug_and_exact_woo_proof_share_one_deadline(local, monkeypatch):
    monkeypatch.setattr(links.live, "any_item", lambda: True)
    local.extend([_reply(json.dumps([DOC]), mime="application/json"),
                  _reply(json.dumps(DOC), mime="application/json")])
    bounded = AsyncMock(wraps=links._within_budget)
    monkeypatch.setattr(links, "_within_budget", bounded)
    assert (await links.select(HOST, URL, None, 1, discover=True)).unit_minor == 135
    slug, exact = bounded.await_args_list
    assert slug.args[:3] == exact.args[:3] == (slug.args[0], links._read, HOST)
    assert slug.args[3].endswith("?slug=tray")
    assert exact.args[3].endswith("/products/123")
    assert links.store_fetch_budget.spend.await_count == 2


@pytest.mark.parametrize("seconds,answer", [(2.9, 135), (3.4, 135), (3.6, "store_timeout"), (7.1, "store_timeout")])
async def test_a_slow_shops_link_and_id_reads_fit_the_shared_limit_or_say_the_store_was_slow(
        local, monkeypatch, seconds, answer):
    """Prepare with a link alone reads twice: the name, then the ID it found. No catalog check runs before these two
    (`ucp_catalog_first.checked` needs an ID for one). Slow shops were measured at 2.5 to 2.9 seconds a read."""
    monkeypatch.setattr(links.live, "any_item", lambda: True)
    spent, limits, metered = [0.0], [], links.store_fetch_budget.metered
    real, wait_for = time.monotonic, asyncio.wait_for
    monkeypatch.setattr(links, "time", SimpleNamespace(monotonic=lambda: real() + spent[0], time=time.time))

    async def limited(operation, timeout):
        limits.append(timeout)  # What the code itself still allows, on the clock above.
        try:
            return await wait_for(operation, timeout)
        finally:
            limits.pop()

    async def slow(host, read, timeout, units=1):
        if seconds > min([timeout, *limits]):
            raise asyncio.TimeoutError()
        spent[0] += seconds
        return await metered(host, read, timeout, units)

    monkeypatch.setattr(asyncio, "wait_for", limited)
    monkeypatch.setattr(links.store_fetch_budget, "metered", slow)
    local.extend([_reply(json.dumps([DOC]), mime="application/json"),
                  _reply(json.dumps(DOC), mime="application/json")])
    if isinstance(answer, int):
        selected = await links.select(HOST, URL, None, 1, discover=True)
        assert (selected.unit_minor, selected.variant_id) == (answer, "123") and spent[0] < 7
        return
    with pytest.raises(PurchaseRefused) as exc:
        await links.select(HOST, URL, None, 1, discover=True)
    # The agent is told that the store was slow. Never that the product is wrong or sold out.
    assert exc.value.verification_reason == answer and spent[0] < 7

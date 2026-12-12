"""services/woo_checkout_link_preflight.py: `lookup_product_id` and `slug_from_product_url`, the proof job's step 2.

What the Store API answers to `GET /wp-json/wc/store/v1/products?slug=` was read from WooCommerce trunk on
2026-12-10 (Routes/V1/Products.php, Utilities/ProductQuery.php, Schemas/V1/ProductSchema.php): a JSON array; the
slug is an exact match on post_name; published products only; a slug lookup can also return a VARIATION of a
published product (its `parent` is the product's id). No network: httpx.MockTransport only.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, Optional

import httpx
import pytest

import services.woo_checkout_link_preflight as wp
from services.woo_checkout_link_preflight import LookupVerdict
from tests.test_woo_checkout_link_preflight import HOST, MARKER, Store, _json, _raw, _redirect

PATH = "/wp-json/wc/store/v1/products"
SLUG = "linen-tote"


def item(**over: Any) -> Dict[str, Any]:
    doc = {"id": 4711, "slug": SLUG, "parent": 0, "type": "simple", "name": f"Linen Tote {MARKER}",
           "permalink": f"https://{HOST}/product/{SLUG}/", "variations": []}
    doc.update(over)
    return doc


def lookup(routes: Dict[Any, Any], *, slug: str = SLUG, host: str = HOST, private: Optional[set] = None):
    store = Store(routes, private=private)

    async def go() -> wp.WooSlugLookup:
        async with httpx.AsyncClient(transport=httpx.MockTransport(store.handler)) as client:
            return await wp.lookup_product_id(shop_domain=host, slug=slug, client=client, resolver=store.resolver)

    return store, asyncio.run(go())


def test_one_published_product_is_found_with_one_exact_get():
    store, got = lookup({(HOST, PATH): _json([item()])})
    assert (got.verdict, got.product_id, got.product_type, got.retryable, got.requests) == (
        LookupVerdict.FOUND, "4711", "simple", False, 1)
    [request] = store.requests
    assert (request.method, request.url.host, request.url.path) == ("GET", HOST, PATH)
    assert dict(request.url.params) == {"slug": SLUG, "per_page": str(wp.SLUG_LOOKUP_PER_PAGE)}
    assert "cookie" not in request.headers and request.headers["accept"] == "application/json"


def test_nothing_the_store_sent_is_kept():
    _, got = lookup({(HOST, PATH): _json([item()])})
    assert MARKER not in repr(got)


def test_a_variable_product_is_found_with_its_type():
    _, got = lookup({(HOST, PATH): _json([item(type="variable", variations=[{"id": 4800, "attributes": []}])])})
    assert (got.verdict, got.product_id, got.product_type) == (LookupVerdict.FOUND, "4711", "variable")


def test_a_variation_sharing_the_slug_is_never_the_pages_product():
    _, got = lookup({(HOST, PATH): _json([item(id=4800, parent=4711, type="variation"), item()])})
    assert (got.verdict, got.product_id) == (LookupVerdict.FOUND, "4711")
    _, only = lookup({(HOST, PATH): _json([item(id=4800, parent=4711, type="variation")])})
    assert only.verdict is LookupVerdict.NOT_FOUND


def test_another_slug_in_the_answer_is_ignored():
    _, got = lookup({(HOST, PATH): _json([item(slug="linen-tote-2", id=4712)])})
    assert got.verdict is LookupVerdict.NOT_FOUND and got.product_id is None


def test_two_products_with_the_slug_are_ambiguous_and_none_is_picked():
    _, got = lookup({(HOST, PATH): _json([item(), item(id=4712)])})
    assert (got.verdict, got.product_id, got.retryable) == (LookupVerdict.AMBIGUOUS, None, False)


def test_the_same_product_twice_is_one_product():
    _, got = lookup({(HOST, PATH): _json([item(), item()])})
    assert (got.verdict, got.product_id) == (LookupVerdict.FOUND, "4711")


def test_an_empty_list_is_not_found():
    _, got = lookup({(HOST, PATH): _json([])})
    assert (got.verdict, got.retryable) == (LookupVerdict.NOT_FOUND, False)


def test_no_store_api_only_when_wordpress_itself_says_no_route():
    _, got = lookup({(HOST, PATH): _json({"code": "rest_no_route", "data": {"status": 404}}, 404)})
    assert (got.verdict, got.reason, got.retryable) == (LookupVerdict.STORE_API_ABSENT, "products_route_404", False)


@pytest.mark.parametrize("route", [
    _raw(404, b"<html>not found</html>"), _raw(404, b"<html>maintenance</html>", content_type="text/html"),
    _json({"code": "other"}, 404), _raw(410),
], ids=["html-404", "maintenance-404", "other-json-404", "410"])
def test_any_other_404_is_the_store_not_answering(route):
    """Review of the proof job, item 4: a CDN or maintenance page is never "no Store API"."""
    _, got = lookup({(HOST, PATH): route})
    assert got.verdict is LookupVerdict.BLOCKED_UNKNOWN and got.retryable


@pytest.mark.parametrize("route,reason,throttled", [
    (_raw(429, retry_after="3600"), "products_throttled", "429"),
    (_raw(503, retry_after="5"), "products_throttled", "503"),
    (_raw(403, cf_mitigated="challenge"), "products_throttled", "challenge_403"),
    (_raw(500), "products_status_500", None),
    (_raw(403), "products_status_403", None),
    (_raw(200, b"[]", content_type="text/html"), "products_200_not_json", None),
    (_raw(200, b"[]", content_type="application/json", content_encoding="gzip"), "products_200_not_json", None),
    (_json({"code": "x"}), "products_not_a_list", None),
    (_raw(200, b"[{", content_type="application/json"), "products_not_a_list", None),
    (_redirect("https://elsewhere.example/x"), "products_status_302", None),
], ids=["429", "503-retry-after", "challenge", "500", "plain-403", "html", "gzip", "object", "broken", "redirect"])
def test_a_non_answer_is_unknown_and_retryable(route, reason, throttled):
    _, got = lookup({(HOST, PATH): route})
    assert (got.verdict, got.reason, got.throttled, got.retryable) == (
        LookupVerdict.BLOCKED_UNKNOWN, reason, throttled, True)


@pytest.mark.parametrize("over,reason", [
    ({"parent": None}, "products_parent_unreadable"), ({"parent": False}, "products_parent_unreadable"),
    ({"parent": "0"}, "products_parent_unreadable"), ({"id": "4711"}, "products_id_unreadable"),
    ({"id": True}, "products_id_unreadable"), ({"id": 0}, "products_id_unreadable"),
    ({"id": -4}, "products_id_unreadable"), ({"type": None}, "products_type_unreadable"),
    ({"type": "Simple Product"}, "products_type_unreadable"),
])
def test_a_matching_item_of_another_shape_is_unknown(over, reason):
    _, got = lookup({(HOST, PATH): _json([item(**over)])})
    assert (got.verdict, got.reason, got.retryable) == (LookupVerdict.BLOCKED_UNKNOWN, reason, True)


def test_an_oversized_answer_is_not_read(monkeypatch):
    monkeypatch.setattr(wp, "MAX_BODY_BYTES", 64)
    _, got = lookup({(HOST, PATH): _json([item()] * 5)})
    assert (got.verdict, got.reason) == (LookupVerdict.BLOCKED_UNKNOWN, "products_too_large")


def test_the_one_www_hop_is_followed_for_the_same_query():
    sib = "www." + HOST
    store, got = lookup({
        (HOST, PATH): _redirect(f"https://{sib}{PATH}?slug={SLUG}&per_page={wp.SLUG_LOOKUP_PER_PAGE}", 301),
        (sib, PATH): _json([item()]),
    })
    assert got.verdict is LookupVerdict.FOUND and [r.url.host for r in store.requests] == [HOST, sib]
    assert got.requests == 2


@pytest.mark.parametrize("slug", [
    "", "Linen-Tote", "linen tote", "linen_tote", "-linen", "linen-", "%e4%b8%ad", "linen/tote", "a" * 201,
    "linen-tote&per_page=100", None, 4711,
])
def test_a_slug_we_cannot_send_exactly_is_never_sent(slug):
    store, got = lookup({(HOST, PATH): _json([item()])}, slug=slug)
    assert (got.verdict, got.reason, store.requests) == (LookupVerdict.INVALID_INPUT, "slug", [])


@pytest.mark.parametrize("host", ["", "Shop.example", "shop.example:8443", "127.0.0.1", "shop.example.", None])
def test_a_host_that_is_not_a_bare_name_is_never_asked(host):
    store, got = lookup({(HOST, PATH): _json([item()])}, host=host)
    assert (got.verdict, got.reason, store.requests) == (LookupVerdict.INVALID_INPUT, "shop_domain", [])


def test_a_host_that_resolves_privately_is_never_asked():
    store, got = lookup({(HOST, PATH): _json([item()])}, private={HOST})
    assert (got.verdict, got.reason, store.requests) == (LookupVerdict.BLOCKED_UNKNOWN, "host_not_public", [])


@pytest.mark.parametrize("exc,reason", [
    (httpx.ConnectError("x"), "ConnectError"), (httpx.ReadTimeout("x"), "timeout"), (RuntimeError("x"), "lookup_failed"),
])
def test_a_failure_is_a_result_never_a_raise(exc, reason):
    _, got = lookup({(HOST, PATH): exc})
    assert (got.verdict, got.reason, got.retryable) == (LookupVerdict.TRANSPORT_ERROR, reason, True)


def test_a_cookie_the_store_sets_is_never_sent_back():
    store = Store({(HOST, PATH): _raw(200, b"[]", content_type="application/json", set_cookie="s=1; path=/")})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(store.handler)) as client:
            await wp.lookup_product_id(shop_domain=HOST, slug=SLUG, client=client, resolver=store.resolver)
            assert not client.cookies  # cleared for the next caller of a shared client
            await wp.lookup_product_id(shop_domain=HOST, slug=SLUG, client=client, resolver=store.resolver)

    asyncio.run(go())
    assert all("cookie" not in r.headers for r in store.requests)


@pytest.mark.parametrize("url,slug", [
    ("https://shop.example/product/linen-tote/", "linen-tote"),
    ("https://shop.example/product/linen-tote", "linen-tote"),
    ("https://shop.example/shop/bags/linen-tote/?attribute_pa_color=blue#x", "linen-tote"),
    ("https://shop.example/linen-tote-2/", "linen-tote-2"),
    ("https://shop.example/product/%e4%b8%ad%e6%96%87/", None),
    ("https://shop.example/product/Linen-Tote/", None),
    ("https://shop.example/?p=4711", None),
    ("https://shop.example/", None),
    ("not a url [", None),
    (None, None),
    (4711, None),
])
def test_the_slug_is_the_pages_last_plain_segment(url, slug):
    assert wp.slug_from_product_url(url) == slug

"""services/woo_checkout_link_preflight.py: each verdict from what a WooCommerce store answers.

The fake store answers in the shapes read from WooCommerce trunk (2026-12-10): the Store API product
route (ProductsById + ProductSchema), the cart route (CartSchema.payment_methods) and the checkout
link handler (Blocks/Domain/Services/CheckoutLink.php). No network: httpx.MockTransport only.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from services import woo_checkout_link_preflight as wp
from services.outbound_links_service import build_woo_checkout_link
from services.woo_checkout_link_preflight import Verdict

HOST = "shop-a.example"
PID = "123"
CLICK = "clk_abcdef123456"
PRODUCT_PATH = f"/wp-json/wc/store/v1/products/{PID}"
CART_PATH = "/wp-json/wc/store/v1/cart"
LINK_PATH = "/checkout-link/"
MARKER = "LEAKMARKER"


def product_doc(**over: Any) -> Dict[str, Any]:
    doc = {
        "id": 123, "name": f"Thing {MARKER}", "type": "simple", "is_purchasable": True, "is_in_stock": True,
        "sold_individually": False, "add_to_cart": {"minimum": 1, "maximum": 9999, "multiple_of": 1},
        "prices": {"price": "2198", "regular_price": "2198", "sale_price": "2198", "currency_code": "USD",
                   "currency_minor_unit": 2, "currency_symbol": "$"},
    }  # fmt: skip
    doc.update(over)
    return doc


def cart_doc(methods: Any = ("woocommerce_payments", "ppcp-gateway")) -> Dict[str, Any]:
    return {"items": [], "needs_payment": False, "payment_methods": list(methods) if isinstance(methods, tuple) else methods}


def success_location(host: str = HOST, **extra: str) -> str:
    # What CheckoutLink::get_checkout_link returns for a guest: the checkout URL, our query kept
    # (minus products), and a cart-link session token.
    q = f"utm_source=pivota&utm_medium=agent&utm_content={CLICK}&session=tok{MARKER}"
    for key, value in extra.items():
        q += f"&{key}={value}"
    return f"https://{host}/checkout/?{q}"


class _Body(httpx.AsyncByteStream):
    """An unread body, as a real server's is (a Response built from `content=` is read at once)."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    async def __aiter__(self):
        for start in range(0, len(self.data), 8):
            yield self.data[start:start + 8]


def _raw(status: int, body: bytes = b"", **headers: str) -> Callable[[httpx.Request], httpx.Response]:
    fixed = {k.replace("_", "-"): v for k, v in headers.items()}
    return lambda request: httpx.Response(status, stream=_Body(body), headers=fixed)


def _json(doc: Any, status: int = 200, **headers: str) -> Callable[[httpx.Request], httpx.Response]:
    return _raw(status, json.dumps(doc).encode(), content_type="application/json", **headers)


def _redirect(location: str, status: int = 302) -> Callable[[httpx.Request], httpx.Response]:
    return _raw(status, location=location, set_cookie=f"wp_woocommerce_session_x={MARKER}; path=/")


class Store:
    """The fake network: routes keyed by (host, path); a request log; a resolver log."""

    def __init__(self, routes: Dict[Any, Any], private: Optional[set] = None) -> None:
        self.routes = routes
        self.private = private or set()
        self.requests: List[httpx.Request] = []
        self.resolved: List[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.routes.get((request.url.host, request.url.path), _raw(404, b"<html>nope</html>"))
        if isinstance(answer, BaseException):
            raise answer
        return answer(request)

    def resolver(self, host: str) -> bool:
        self.resolved.append(host)
        return host not in self.private

    def paths(self) -> List[str]:
        return [r.url.path for r in self.requests]


def happy_routes(over: Optional[Dict[Any, Any]] = None) -> Dict[Any, Any]:
    routes = {
        (HOST, PRODUCT_PATH): _json(product_doc()),
        (HOST, CART_PATH): _json(cart_doc()),
        (HOST, LINK_PATH): _redirect(success_location()),
    }
    routes.update(over or {})
    return routes


def run(store: Store, **kw: Any) -> wp.WooPreflightResult:
    args = {"shop_domain": HOST, "product_id": PID, "click_id": CLICK, "expected_currency": "USD"}
    args.update(kw)

    async def go() -> wp.WooPreflightResult:
        async with httpx.AsyncClient(transport=httpx.MockTransport(store.handler), follow_redirects=True) as client:
            return await wp.preflight(**args, client=client, resolver=store.resolver)

    return asyncio.run(go())


def check(routes: Dict[Any, Any], **kw: Any):
    store = Store(routes, private=kw.pop("private", None))
    return store, run(store, **kw)


# ── the happy path ───────────────────────────────────────────────────────────────────────────


def test_an_eligible_product_asks_three_things_in_order_and_follows_nothing():
    store, got = check(happy_routes(), expected_price_minor=2198)
    assert got.verdict is Verdict.ELIGIBLE and got.eligible and got.retryable is False
    assert store.paths() == [PRODUCT_PATH, CART_PATH, LINK_PATH]  # the /checkout/ page is never loaded
    link = store.requests[2].url
    assert str(link) == build_woo_checkout_link(shop_domain=HOST, product_id=PID, click_id=CLICK)
    assert (got.product_type, got.price_minor, got.currency, got.price_drift_minor) == ("simple", 2198, "USD", None)
    assert got.payment_method_ids == ("woocommerce_payments", "ppcp-gateway") and got.card_available is True
    assert (got.checkout_link_status, got.click_id_kept, got.reason) == (302, True, "lands_with_click_id")
    assert got.requests == 3
    assert (got.shipping_verified, got.guest_checkout_verified) == (False, False)


def test_nothing_the_store_sent_is_kept_and_no_cookie_is_sent():
    store, got = check(happy_routes())
    assert MARKER not in repr(got)  # not the product name, not the session token, not a cookie
    assert all("cookie" not in r.headers for r in store.requests)
    assert all(r.headers["user-agent"].startswith("Mozilla/5.0 (compatible; PivotaBot") for r in store.requests)


def test_a_variation_is_eligible_too():
    _, got = check(happy_routes({(HOST, PRODUCT_PATH): _json(product_doc(type="variation", parent=99))}))
    assert got.verdict is Verdict.ELIGIBLE and got.product_type == "variation"


def test_the_one_www_hop_is_followed_for_every_step():
    w = f"www.{HOST}"
    routes = {
        (HOST, PRODUCT_PATH): _raw(301, location=f"https://{w}{PRODUCT_PATH}"),
        (w, PRODUCT_PATH): _json(product_doc()),
        (HOST, CART_PATH): _raw(301, location=f"https://{w}{CART_PATH}"),
        (w, CART_PATH): _json(cart_doc()),
        (HOST, LINK_PATH): lambda r: _raw(301, location=f"https://{w}{LINK_PATH}?{r.url.query.decode()}")(r),
        (w, LINK_PATH): _redirect(success_location(w)),
    }
    store, got = check(routes)
    assert got.verdict is Verdict.ELIGIBLE and got.requests == 6
    assert [r.url.host for r in store.requests] == [HOST, w] * 3
    assert store.resolved == [HOST, w] * 3  # the sibling passes the guards too


def test_a_second_redirect_is_not_followed():
    w = f"www.{HOST}"
    routes = happy_routes({(HOST, PRODUCT_PATH): _raw(301, location=f"https://{w}{PRODUCT_PATH}"),
                             (w, PRODUCT_PATH): _raw(301, location=f"https://{HOST}{PRODUCT_PATH}")})
    store, got = check(routes)
    assert got.verdict is Verdict.BLOCKED_UNKNOWN and got.reason == "product_status_301"
    assert len(store.requests) == 2


@pytest.mark.parametrize("location", [
    "https://other.example/wp-json/wc/store/v1/products/123",
    "http://www.shop-a.example/wp-json/wc/store/v1/products/123",
    "https://www.shop-a.example:8443/wp-json/wc/store/v1/products/123",
    "https://www.shop-a.example/wp-json/wc/store/v1/products/124",
    "https://www.shop-a.example/wp-json/wc/store/v1/products/123?x=1",
], ids=["other-host", "http", "port", "other-path", "added-query"])
def test_any_other_redirect_is_not_followed(location):
    store, got = check(happy_routes({(HOST, PRODUCT_PATH): _raw(301, location=location)}))
    assert len(store.requests) == 1 and got.verdict is Verdict.BLOCKED_UNKNOWN


# ── the product ──────────────────────────────────────────────────────────────────────────────


def test_a_product_the_store_api_calls_invalid_is_gone():
    doc = {"code": "woocommerce_rest_product_invalid_id", "message": f"Invalid product ID. {MARKER}", "data": {"status": 404}}
    store, got = check(happy_routes({(HOST, PRODUCT_PATH): _json(doc, 404)}))
    assert (got.verdict, got.reason) == (Verdict.PRODUCT_GONE, "product_invalid_id")
    assert store.paths() == [PRODUCT_PATH]  # no cart was made


@pytest.mark.parametrize("route,reason", [
    (_json({"code": "rest_no_route", "message": "No route", "data": {"status": 404}}, 404), "product_route_404"),
    (_raw(404, b"<html>not found</html>"), "product_route_404"),
    (_raw(410), "product_status_410_not_store_api"),
    (_raw(200, b"<html>a homepage for every path</html>", content_type="text/html"), "product_status_200_not_store_api"),
], ids=["wordpress-without-woo", "html-404", "410", "html-200"])
def test_no_store_api_at_the_root(route, reason):
    store, got = check(happy_routes({(HOST, PRODUCT_PATH): route}))
    assert (got.verdict, got.reason, got.retryable) == (Verdict.STORE_API_ABSENT, reason, False)
    assert len(store.requests) == 1


@pytest.mark.parametrize("kind", ["variable", "grouped", "external", "subscription", "variable-subscription", "bundle"])
def test_only_simple_products_and_variations_are_supported(kind):
    _, got = check(happy_routes({(HOST, PRODUCT_PATH): _json(product_doc(type=kind))}))
    assert (got.verdict, got.product_type) == (Verdict.PRODUCT_TYPE_UNSUPPORTED, kind)


@pytest.mark.parametrize("over,quantity,reason", [
    ({"is_purchasable": False}, 1, "not_purchasable"),
    ({"is_in_stock": False}, 1, "out_of_stock"),
    ({"sold_individually": True}, 2, "quantity_out_of_bounds"),
    ({"add_to_cart": {"minimum": 2, "maximum": 10}}, 1, "quantity_out_of_bounds"),
    ({"add_to_cart": {"minimum": 1, "maximum": 3}}, 4, "quantity_out_of_bounds"),
], ids=["not-purchasable", "out-of-stock", "sold-individually", "below-minimum", "above-maximum"])
def test_unavailable_products(over, quantity, reason):
    store, got = check(happy_routes({(HOST, PRODUCT_PATH): _json(product_doc(**over))}), quantity=quantity)
    assert (got.verdict, got.reason) == (Verdict.PRODUCT_UNAVAILABLE, reason)
    assert store.paths() == [PRODUCT_PATH]


@pytest.mark.parametrize("over,quantity", [
    ({"sold_individually": True}, 1),
    ({"add_to_cart": {"minimum": 1, "maximum": 3}}, 3),
    ({"add_to_cart": {"minimum": 2, "maximum": 0}}, 5),
], ids=["sold-individually-one", "at-the-maximum", "zero-maximum-means-none"])
def test_quantity_limits_that_allow_the_quantity(over, quantity):
    _, got = check(happy_routes({(HOST, PRODUCT_PATH): _json(product_doc(**over))}), quantity=quantity)
    assert got.verdict is Verdict.ELIGIBLE


def test_another_currency_is_a_mismatch():
    doc = product_doc(prices={"price": "3000", "currency_code": "CAD", "currency_minor_unit": 2})
    store, got = check(happy_routes({(HOST, PRODUCT_PATH): _json(doc)}))
    assert (got.verdict, got.currency) == (Verdict.CURRENCY_MISMATCH, "CAD")
    assert store.paths() == [PRODUCT_PATH]


@pytest.mark.parametrize("expected,drift", [(2199, -1), (1000, 1198), (0, 2198)])
def test_any_price_difference_is_drift_exact_in_minor_units(expected, drift):
    _, got = check(happy_routes(), expected_price_minor=expected)
    assert (got.verdict, got.price_drift_minor) == (Verdict.PRICE_DRIFT, drift)


@pytest.mark.parametrize("doc,reason", [
    ([], "product_not_an_object"),
    (product_doc(id=124), "product_id_mismatch"),
    (product_doc(id="123"), "product_id_mismatch"),
    (product_doc(id=True), "product_id_mismatch"),
    (product_doc(type=None), "product_shape_unexpected"),
    (product_doc(is_in_stock="yes"), "product_shape_unexpected"),
    (product_doc(is_purchasable=1), "product_shape_unexpected"),
    (product_doc(prices=None), "product_prices_missing"),
    (product_doc(prices={"price": "21.98", "currency_code": "USD", "currency_minor_unit": 2}), "product_price_unreadable"),
    (product_doc(prices={"price": "", "currency_code": "USD", "currency_minor_unit": 2}), "product_price_unreadable"),
    (product_doc(prices={"price": 2198, "currency_code": "USD", "currency_minor_unit": 2}), "product_price_unreadable"),
    (product_doc(prices={"price": "2198", "currency_code": "usd", "currency_minor_unit": 2}), "product_currency_unreadable"),
    (product_doc(prices={"price": "2198", "currency_code": "USD", "currency_minor_unit": "2"}), "product_minor_unit_unreadable"),
    (product_doc(prices={"price": "2198", "currency_code": "USD", "currency_minor_unit": True}), "product_minor_unit_unreadable"),
], ids=lambda x: x if isinstance(x, str) else None)
def test_a_product_answer_of_another_shape_is_unknown_and_retryable(doc, reason):
    store, got = check(happy_routes({(HOST, PRODUCT_PATH): _json(doc)}))
    assert (got.verdict, got.reason, got.retryable) == (Verdict.BLOCKED_UNKNOWN, reason, True)
    assert store.paths() == [PRODUCT_PATH]


@pytest.mark.parametrize("route,reason,throttled", [
    (_raw(429, retry_after="30"), "product_throttled", "429"),
    (_raw(403, cf_mitigated="challenge"), "product_throttled", "challenge_403"),
    (_raw(200, b"<html>challenge</html>", cf_mitigated="challenge"), "product_throttled", "challenge_200"),
    (_raw(403), "product_status_403", None),
    (_raw(401), "product_status_401", None),
    (_raw(500), "product_status_500", None),
], ids=["429", "challenge-403", "challenge-200", "403", "401", "500"])
def test_non_answers_are_unknown_and_retryable(route, reason, throttled):
    _, got = check(happy_routes({(HOST, PRODUCT_PATH): route}))
    assert (got.verdict, got.reason, got.throttled, got.retryable) == (Verdict.BLOCKED_UNKNOWN, reason, throttled, True)


def test_an_oversized_answer_is_not_read_past_the_cap(monkeypatch):
    monkeypatch.setattr(wp, "MAX_BODY_BYTES", 64)
    _, got = check(happy_routes())
    assert (got.verdict, got.reason) == (Verdict.BLOCKED_UNKNOWN, "product_too_large")


# ── payment methods ──────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("methods", [("stripe",), ("ppcp-gateway", "ppcp-credit-card-gateway"), ("cod", "square_credit_card"),
                                     ("braintree_credit_card",), ("woocommerce_payments",)])
def test_a_known_card_gateway_is_a_card(methods):
    _, got = check(happy_routes({(HOST, CART_PATH): _json(cart_doc(methods))}))
    assert (got.verdict, got.card_available) == (Verdict.ELIGIBLE, True)


@pytest.mark.parametrize("methods", [("cod",), ("bacs", "cheque"), ("cod", "bacs", "cheque")])
def test_only_offline_gateways_is_no_card(methods):
    store, got = check(happy_routes({(HOST, CART_PATH): _json(cart_doc(methods))}))
    assert (got.verdict, got.card_available, got.payment_method_ids) == (Verdict.NO_CARD_PAYMENT, False, methods)
    assert LINK_PATH not in store.paths()  # no cart made


@pytest.mark.parametrize("methods", [(), ("ppcp-gateway",), ("cod", "some_new_gateway"), ("stripe_klarna",)],
                         ids=["empty", "paypal-buttons-only", "offline-plus-unknown", "a-stripe-non-card"])
def test_anything_else_is_unverified_never_no_card(methods):
    store, got = check(happy_routes({(HOST, CART_PATH): _json(cart_doc(methods))}))
    assert (got.verdict, got.card_available, got.retryable) == (Verdict.CARD_PAYMENT_UNVERIFIED, None, False)
    assert LINK_PATH not in store.paths()


@pytest.mark.parametrize("doc,reason", [
    ({"items": []}, "cart_payment_methods_missing"),
    (cart_doc("stripe"), "cart_payment_methods_missing"),
    (cart_doc(["stripe", 7]), "cart_payment_method_unexpected"),
    (cart_doc(["Stripe"]), "cart_payment_method_unexpected"),
    (cart_doc(["stripe gateway"]), "cart_payment_method_unexpected"),
    (cart_doc([f"g{i}" for i in range(33)]), "cart_payment_methods_too_many"),
    ([], "cart_payment_methods_missing"),
], ids=["no-key", "a-string", "a-number", "uppercase", "a-space", "33-ids", "a-list"])
def test_a_cart_answer_of_another_shape_is_unknown(doc, reason):
    _, got = check(happy_routes({(HOST, CART_PATH): _json(doc)}))
    assert (got.verdict, got.reason, got.retryable) == (Verdict.BLOCKED_UNKNOWN, reason, True)
    assert got.product_type == "simple"  # what was read before is kept


def test_a_throttled_cart_is_unknown():
    _, got = check(happy_routes({(HOST, CART_PATH): _raw(429, retry_after="5")}))
    assert (got.verdict, got.reason, got.throttled) == (Verdict.BLOCKED_UNKNOWN, "cart_throttled", "429")


# ── the checkout link ────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_every_redirect_status_lands_the_same_way(status):
    _, got = check(happy_routes({(HOST, LINK_PATH): _redirect(success_location(), status)}))
    assert (got.verdict, got.checkout_link_status) == (Verdict.ELIGIBLE, status)


def test_a_relative_location_on_a_custom_checkout_slug_lands():
    loc = f"/kasse/?utm_source=pivota&utm_medium=agent&utm_content={CLICK}"
    _, got = check(happy_routes({(HOST, LINK_PATH): _redirect(loc)}))
    assert got.verdict is Verdict.ELIGIBLE


def test_the_store_refusing_the_product_is_refused():
    loc = f"https://{HOST}/cart/?wc_error=The%20provided%20checkout%20link%20was%20out%20of%20date%20{MARKER}"
    _, got = check(happy_routes({(HOST, LINK_PATH): _redirect(loc)}))
    assert (got.verdict, got.reason, got.click_id_kept) == (Verdict.CHECKOUT_LINK_REFUSED, "store_refused_product", None)
    assert MARKER not in repr(got)


@pytest.mark.parametrize("loc", ["https://pay.other.example/checkout/?utm_content=" + CLICK,
                                 "http://shop-a.example/checkout/?utm_content=" + CLICK,
                                 "https://shop-a.example:8443/checkout/?utm_content=" + CLICK,
                                 "https://[::1/checkout/"],
                         ids=["off-store", "http", "port", "unparseable"])
def test_a_redirect_off_the_store_is_refused(loc):
    _, got = check(happy_routes({(HOST, LINK_PATH): _redirect(loc)}))
    assert got.verdict is Verdict.CHECKOUT_LINK_REFUSED


@pytest.mark.parametrize("loc", [
    f"https://{HOST}/checkout/",
    f"https://{HOST}/checkout/?utm_source=pivota&utm_content=clk_other123456",
    f"https://{HOST}/checkout/?utm_content={CLICK}",
    f"https://{HOST}/checkout/?utm_source=pivota&utm_content={CLICK}&utm_content=clk_other123456",
], ids=["no-query", "another-click", "no-source", "two-clicks"])
def test_a_landing_without_exactly_our_click_drops_it(loc):
    _, got = check(happy_routes({(HOST, LINK_PATH): _redirect(loc)}))
    assert (got.verdict, got.click_id_kept) == (Verdict.CLICK_ID_DROPPED, False)


@pytest.mark.parametrize("route,reason", [
    (_raw(404, b"<html>not found</html>"), "checkout_link_status_404"),
    (_raw(200, b"<html>a page</html>"), "checkout_link_status_200"),
    (_raw(410), "checkout_link_status_410"),
    (_redirect(f"https://{HOST}/checkout-link/"), "redirect_to_itself"),
], ids=["404", "200", "410", "to-itself"])
def test_no_checkout_link_handler(route, reason):
    _, got = check(happy_routes({(HOST, LINK_PATH): route}))
    assert (got.verdict, got.reason) == (Verdict.CHECKOUT_LINK_ABSENT, reason)


@pytest.mark.parametrize("route,reason", [
    (_raw(403), "checkout_link_status_403"),
    (_raw(503, retry_after="60"), "checkout_link_throttled"),
    (_raw(302, location=success_location(), cf_mitigated="challenge"), "checkout_link_throttled"),
], ids=["403", "503-retry-after", "challenged-redirect"])
def test_a_checkout_link_non_answer_is_unknown(route, reason):
    _, got = check(happy_routes({(HOST, LINK_PATH): route}))
    assert (got.verdict, got.reason, got.retryable) == (Verdict.BLOCKED_UNKNOWN, reason, True)


# ── inputs, guards, failures ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("kw,reason", [
    ({"shop_domain": "https://shop-a.example"}, "shop_domain"),
    ({"shop_domain": "Shop-A.example"}, "shop_domain"),
    ({"shop_domain": "127.0.0.1"}, "shop_domain"),
    ({"shop_domain": "shop.localhost"}, "shop_domain"),
    ({"shop_domain": None}, "shop_domain"),
    ({"product_id": "12a"}, "link_inputs"),
    ({"product_id": 123}, "link_inputs"),
    ({"click_id": "clk_x"}, "link_inputs"),
    ({"quantity": 0}, "link_inputs"),
    ({"quantity": True}, "link_inputs"),
    ({"expected_currency": "usd"}, "expected_currency"),
    ({"expected_currency": None}, "expected_currency"),
    ({"expected_price_minor": -1}, "expected_price_minor"),
    ({"expected_price_minor": 21.98}, "expected_price_minor"),
    ({"expected_price_minor": True}, "expected_price_minor"),
], ids=lambda x: str(x) if not isinstance(x, dict) else "-".join(f"{k}={v}" for k, v in x.items()))
def test_bad_inputs_are_refused_before_any_request(kw, reason):
    store, got = check(happy_routes(), **kw)
    assert (got.verdict, got.reason, got.requests) == (Verdict.INVALID_INPUT, reason, 0)
    assert store.requests == [] and store.resolved == []


def test_a_host_that_resolves_privately_is_never_requested():
    store, got = check(happy_routes(), private={HOST})
    assert (got.verdict, got.reason, got.requests) == (Verdict.BLOCKED_UNKNOWN, "host_not_public", 0)
    assert store.requests == []


def test_the_www_sibling_is_guarded_before_it_is_asked():
    w = f"www.{HOST}"
    routes = happy_routes({(HOST, PRODUCT_PATH): _raw(301, location=f"https://{w}{PRODUCT_PATH}"),
                             (w, PRODUCT_PATH): _json(product_doc())})
    store, got = check(routes, private={w})
    assert (got.verdict, got.reason) == (Verdict.BLOCKED_UNKNOWN, "host_not_public")
    assert [r.url.host for r in store.requests] == [HOST]


@pytest.mark.parametrize("exc,reason", [
    (httpx.ConnectError("refused"), "ConnectError"),
    (httpx.ReadTimeout("slow"), "timeout"),
    (RuntimeError("boom"), "preflight_failed"),
], ids=["connect", "timeout", "anything"])
def test_a_failure_is_a_result_never_a_raise(exc, reason):
    _, got = check(happy_routes({(HOST, CART_PATH): exc}))
    assert (got.verdict, got.reason, got.retryable) == (Verdict.TRANSPORT_ERROR, reason, True)
    assert got.requests == 2


def test_an_unparseable_location_on_the_product_read_is_unknown():
    _, got = check(happy_routes({(HOST, PRODUCT_PATH): _raw(301, location="https://[::1/x")}))
    assert (got.verdict, got.reason, got.requests) == (Verdict.BLOCKED_UNKNOWN, "product_redirect_unreadable", 1)


def test_the_parsers_never_raise():
    for doc in (None, 7, "x", [], {"id": 123}, {"payment_methods": None}, {"prices": []}):
        assert wp.read_product(doc, PID)[0] is None
        assert wp.read_payment_methods(doc)[0] is None
    assert wp.classify_checkout_link_redirect(HOST, "https://[bad", CLICK)[0] is Verdict.CHECKOUT_LINK_REFUSED


def test_the_location_query_is_read_exactly():
    query = parse_qs(urlsplit(success_location()).query)
    assert query["utm_content"] == [CLICK] and query["utm_source"] == ["pivota"]


def test_a_cookie_the_store_sets_is_never_sent_back():
    store, got = check(happy_routes({(HOST, PRODUCT_PATH): _raw(200, json.dumps(product_doc()).encode(),
                                                                content_type="application/json",
                                                                set_cookie=f"wp_woocommerce_session_x={MARKER}; path=/")}))
    assert got.verdict is Verdict.ELIGIBLE
    assert [r.headers.get("cookie") for r in store.requests] == [None, None, None]


@pytest.mark.parametrize("host", ["127.0.0.1", "shop.localhost", "Shop-A.example", "shop-a.example:443", ""])
def test_the_fetcher_itself_refuses_a_host_that_is_not_a_bare_public_name(host):
    store = Store({})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(store.handler)) as client:
            return await wp._Fetcher(client, store.resolver, 5).get(host, PRODUCT_PATH, json_body=True)

    with pytest.raises(wp._Refused):
        asyncio.run(go())
    assert store.requests == [] and store.resolved == []

"""services/woo_store_api_cart_quote.py: the WooCommerce Store API guest-cart quote (live total P0, probe A).

No store is contacted: every answer comes from an httpx.MockTransport shaped like WooCommerce trunk's
CartSchema (StoreApi, read 2026-12-11). Placeholder hosts only."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List, Optional

import httpx
import pytest

from services import woo_store_api_cart_quote as q

HOST = "shop-a.example"
ADDRESS = {"country": "US", "state": "CA", "postcode": "94000", "city": "Testville"}


def _cart(*, shipping: Optional[str] = "625", shipping_tax: Optional[str] = "0", items: str = "1450",
          items_tax: str = "0", fees: str = "0", discount: str = "0", total: Optional[str] = None,
          unit: int = 2, currency: str = "USD", rates: Optional[List[Dict[str, Any]]] = None,
          calculated: bool = True) -> Dict[str, Any]:
    if total is None:
        parts = [items, items_tax, fees, "0", shipping or "0", shipping_tax or "0"]
        total = str(sum(int(p) for p in parts) - int(discount))
    return {
        "items": [{"id": 101, "quantity": 1}],
        "needs_shipping": True,
        "has_calculated_shipping": calculated,
        "fees": [],
        "coupons": [],
        "payment_methods": ["stripe", "cod"],
        "shipping_rates": rates if rates is not None else [{
            "package_id": 0,
            "shipping_rates": [
                {"rate_id": "flat_rate:1", "name": "Flat rate", "price": "625", "taxes": "0", "selected": False},
                {"rate_id": "flat_rate:2", "name": "Express", "price": "1900", "taxes": "0", "selected": True},
            ],
        }],
        "totals": {
            "total_items": items, "total_items_tax": items_tax, "total_fees": fees, "total_fees_tax": "0",
            "total_discount": discount, "total_discount_tax": "0", "total_shipping": shipping,
            "total_shipping_tax": shipping_tax, "total_price": total, "total_tax": "0",
            "currency_code": currency, "currency_minor_unit": unit,
        },
    }


class _Body(httpx.AsyncByteStream):
    """An unread body, as a real server's is (a Response built from `content=` is read at once)."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    async def __aiter__(self):
        for start in range(0, len(self.data), 8):
            yield self.data[start:start + 8]


class Store:
    """A scripted store: answers by (method, path), records every request."""

    def __init__(self, answers: Optional[Dict[Any, Any]] = None, headers: Optional[Dict[str, str]] = None):
        self.calls: List[httpx.Request] = []
        self.answers = answers or {}
        self.headers = headers if headers is not None else {"Nonce": "n-1", "Cart-Token": "ct-1"}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        key = (request.method, request.url.path)
        answer = self.answers.get(key, (200, _cart()))
        if callable(answer):
            answer = answer(request)
        status, body = answer[0], answer[1]
        extra = answer[2] if len(answer) > 2 else {}
        headers = {"content-type": "application/json", **self.headers, **extra}
        if key == ("GET", q.CART_PATH) and len([c for c in self.calls if c.method == "GET"]) == 1:
            headers["set-cookie"] = "wp_woocommerce_session_x=abc; Path=/"
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        return httpx.Response(status, stream=_Body(data), headers=headers)


def _run(store: Store, **kw) -> q.WooCartQuote:
    factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(store))  # noqa: E731
    return asyncio.run(q.quote(kw.pop("host", HOST), kw.pop("product_id", "101"), kw.pop("quantity", 1),
                               kw.pop("address", ADDRESS), client_factory=factory, resolver=lambda h: True, **kw))


def test_reads_a_landed_total_and_selects_the_cheapest_rate():
    store = Store()
    got = _run(store)
    assert got.code is None and got.stage == "read"
    assert [(c.method, c.url.path) for c in store.calls] == [
        ("GET", q.CART_PATH), ("POST", q.ADD_ITEM_PATH), ("POST", q.UPDATE_CUSTOMER_PATH),
        ("POST", q.SELECT_RATE_PATH), ("GET", q.CART_PATH)]
    assert json.loads(store.calls[3].content) == {"rate_id": "flat_rate:1", "package_id": 0}
    assert got.selected == [{"package_id": 0, "rate_id": "flat_rate:1", "name": "Flat rate",
                             "price_minor": 625, "taxes_minor": 0}]
    assert got.currency == "USD" and got.totals_minor["total_price"] == 2075 and got.sum_identity is True
    assert got.cart_created is True and got.requests == 5
    assert got.nonce_given is True and got.cart_token_given is True
    assert got.payment_methods == ["stripe", "cod"]


def test_writes_carry_the_session_tokens_and_cookie():
    store = Store()
    _run(store)
    for call in store.calls[1:4]:
        assert call.headers["Nonce"] == "n-1" and call.headers["Cart-Token"] == "ct-1"
        assert "wp_woocommerce_session_x=abc" in call.headers.get("cookie", "")
    assert "Nonce" not in store.calls[0].headers


def test_the_address_sends_location_only():
    store = Store()
    _run(store, address=dict(ADDRESS, address_1="1 Test St"))
    sent = json.loads(store.calls[2].content)
    assert set(sent) == {"shipping_address"}
    addr = sent["shipping_address"]
    assert addr["country"] == "US" and addr["state"] == "CA" and addr["postcode"] == "94000"
    assert addr["city"] == "Testville" and addr["address_1"] == "1 Test St"
    assert addr["first_name"] == addr["last_name"] == addr["phone"] == addr["company"] == ""
    assert "email" not in addr and "billing_address" not in sent


def test_a_rate_already_selected_is_not_sent_again():
    rates = [{"package_id": 0, "shipping_rates": [
        {"rate_id": "flat_rate:1", "name": "Flat rate", "price": "625", "taxes": "0", "selected": True}]}]
    store = Store({("POST", q.UPDATE_CUSTOMER_PATH): (200, _cart(rates=rates))})
    got = _run(store)
    assert got.code is None and ("POST", q.SELECT_RATE_PATH) not in [(c.method, c.url.path) for c in store.calls]
    assert got.requests == 4


@pytest.mark.parametrize("path", ["/wp-json/wc/store/v1/checkout", "/checkout", "/wp-json/wc/store/v1/cart/apply-coupon",
                                  "/wp-json/wc/store/checkout", q.CART_PATH + "/"])
def test_any_other_path_is_refused_before_io(path):
    calls: List[Any] = []

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: calls.append(r))) as client:
            session = q._Session(client, HOST, lambda h: True, 5.0)
            with pytest.raises(q.StoreApiPathRefused):
                await session.send("POST", path, {})
            with pytest.raises(q.StoreApiPathRefused):
                await session.send("GET", path if path != q.CART_PATH else "/x")
    asyncio.run(go())
    assert calls == []


def test_the_module_names_no_checkout_route():
    import inspect
    source = inspect.getsource(q)
    allowed = {p for _, p in q._ALLOWED}
    assert all("checkout" not in p for p in allowed)
    assert "process_order" not in source.split('"""', 2)[2]


def test_missing_nonce_is_reported_with_the_store_code():
    store = Store({("POST", q.ADD_ITEM_PATH): (401, {"code": "woocommerce_rest_missing_nonce", "message": "x"})},
                  headers={})
    got = _run(store)
    assert got.code == "add_item_http_401" and got.store_errors == ["woocommerce_rest_missing_nonce"]
    assert got.nonce_given is False and got.cart_token_given is False and got.cart_created is True


def test_a_throttle_stops_the_quote():
    store = Store({("POST", q.UPDATE_CUSTOMER_PATH): (429, {}, {"retry-after": "30"})})
    got = _run(store)
    assert got.code == "throttled" and got.stage == "update_customer"


def test_a_session_failure_makes_no_cart():
    store = Store({("GET", q.CART_PATH): (503, {})})
    got = _run(store)
    assert got.code == "session_http_503" and got.cart_created is False and got.requests == 1


def test_not_json_is_named():
    store = Store({("POST", q.ADD_ITEM_PATH): (200, "<html>", {"content-type": "text/html"})})
    got = _run(store)
    assert got.code == "add_item_not_json"


def test_null_shipping_leaves_the_identity_unread():
    store = Store({("GET", q.CART_PATH): (200, _cart(shipping=None, shipping_tax=None, calculated=False, rates=[]))})
    got = _run(store)
    assert got.code is None and got.sum_identity is None and got.totals_store["total_shipping"] is None
    assert got.has_calculated_shipping is False


def test_a_total_that_does_not_add_up_is_recorded_false():
    store = Store({("GET", q.CART_PATH): (200, _cart(total="2200"))})
    assert _run(store).sum_identity is False


def test_store_minor_units_are_rescaled():
    store = Store({("GET", q.CART_PATH): (200, _cart(items="14500", shipping="6250", unit=3))})
    got = _run(store)
    assert got.totals_store["total_price"] == 20750 and got.totals_minor["total_price"] == 2075
    store = Store({("GET", q.CART_PATH): (200, _cart(items="14505", shipping="6250", unit=3))})
    assert _run(store).totals_minor["total_items"] is None  # not a whole cent: never rounded


def test_yen_has_no_minor_unit():
    assert q.to_minor(1500, 0, "JPY") == 1500
    assert q.to_minor(150000, 2, "JPY") == 1500
    assert q.to_minor(150050, 2, "JPY") is None
    assert q.to_minor(100, 2, "XYZ") is None


def test_cheapest_counts_taxes_and_skips_unreadable_rates():
    package = {"rates": [
        {"rate_id": "a", "price_minor": 500, "taxes_minor": 200},
        {"rate_id": "b", "price_minor": 600, "taxes_minor": 0},
        {"rate_id": None, "price_minor": 1},
        {"rate_id": "c", "price_minor": None},
    ]}
    assert q.cheapest(package)["rate_id"] == "b"
    assert q.cheapest({"rates": []}) is None


@pytest.mark.parametrize("host,pid,qty,addr,code", [
    ("http://x", "1", 1, ADDRESS, "input_host"),
    (HOST, "01", 1, ADDRESS, "input_product_id"),
    (HOST, "1", 0, ADDRESS, "input_quantity"),
    (HOST, "1", 11, ADDRESS, "input_quantity"),
    (HOST, "1", True, ADDRESS, "input_quantity"),
    (HOST, "1", 1, dict(ADDRESS, country="usa"), "input_address_country"),
    (HOST, "1", 1, dict(ADDRESS, postcode=" "), "input_address_postcode"),
])
def test_inputs_are_refused_before_any_request(host, pid, qty, addr, code):
    store = Store()
    got = _run(store, host=host, product_id=pid, quantity=qty, address=addr)
    assert got.code == code and store.calls == []


def test_a_rate_name_is_bounded_and_printable():
    assert q._name("x" * 200) == "x" * 80
    assert q._name("a\x00b") is None
    assert q._name(5) is None


def test_a_host_that_is_not_public_is_never_asked():
    store = Store()
    factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(store))  # noqa: E731
    got = asyncio.run(q.quote(HOST, "101", 1, ADDRESS, client_factory=factory, resolver=lambda h: False))
    assert got.code == "refused_host" and store.calls == []


def test_a_store_discount_is_part_of_the_identity():
    store = Store({("GET", q.CART_PATH): (200, _cart(discount="200"))})
    got = _run(store)
    assert got.totals_minor["total_discount"] == 200 and got.totals_minor["total_price"] == 1875
    assert got.sum_identity is True


def test_contact_fields_given_in_the_address_are_never_sent():
    store = Store()
    _run(store, address=dict(ADDRESS, phone="5550100", first_name="A", email="a@b.example", company="C"))
    addr = json.loads(store.calls[2].content)["shipping_address"]
    assert addr["phone"] == addr["first_name"] == addr["company"] == "" and "email" not in addr

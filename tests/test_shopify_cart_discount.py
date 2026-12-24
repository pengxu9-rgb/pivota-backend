"""A store's own discount, read from the store's own cart: the reader, the preview's check, and the approved purchase.
Offline transports only. No live store, partner or buyer."""
import asyncio
import copy
import email.utils
import json
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from starlette.datastructures import Headers

from services.payment_orchestration import cart_check, guest_cart, promotion_preview, shopify_cart, store_fetch_budget
from services.payment_orchestration import shopify_link_evidence as live

HOST = "store.example.org"
URL = f"https://{HOST}/products/serum"
TARGET = f"https://{HOST}/cart/c/abcdefgh1234?key=secret"
AUTOMATIC, CUSTOM, CODE = ("CartAutomaticDiscountAllocation", "CartCustomDiscountAllocation",
                           "CartCodeDiscountAllocation")


def money(minor, currency="USD"):
    return {"amount": f"{minor // 100}.{minor % 100:02d}", "currencyCode": currency}


def allocation(minor, kind=AUTOMATIC, target="LINE_ITEM"):
    return {"__typename": kind, "targetType": target, "discountedAmount": money(minor)}


def answer(*, unit=2000, quantity=1, line=(), cart=(), line_total=None, subtotal=None, total=None, click=None):
    items = unit * quantity
    on_line, on_cart = (sum(int(a["discountedAmount"]["amount"].replace(".", "")) for a in listed
                            if a["targetType"] == "LINE_ITEM") for listed in (line, cart))
    net = items - on_line - on_cart
    return {"data": {"cartCreate": {"userErrors": [], "warnings": [], "cart": {
        "checkoutUrl": TARGET, "totalQuantity": quantity, "buyerIdentity": {"countryCode": "US"},
        "attribute": {"value": click} if click else None, "discountAllocations": list(cart),
        "lines": {"nodes": [{
            "quantity": quantity, "merchandise": {"id": shopify_cart.gid("123")},
            "cost": {"amountPerQuantity": money(unit), "subtotalAmount": money(items),
                     "totalAmount": money(items - on_line if line_total is None else line_total)},
            "discountAllocations": list(line)}]},
        "cost": {"subtotalAmount": money(items - on_line if subtotal is None else subtotal),
                 "totalAmount": money(net if total is None else total)}}}}}


def read(doc, *, quantity=1, unit=2000, **over):
    return shopify_cart.read(json.dumps(doc).encode(), **{
        "variant_id": "123", "quantity": quantity, "unit_minor": unit, "currency": "USD", "country": "US", **over})


@pytest.mark.parametrize("doc,quantity,discount", [
    (answer(), 1, 0),  # one item, only conditional offers advertised: checked, nothing applied
    (answer(quantity=4, line=[allocation(800)]), 4, 800),  # a quantity that earns the store's 10%
    (answer(quantity=6, line=[allocation(1800)]), 6, 1800),
    (answer(line=[allocation(300)]), 1, 300),  # an automatic discount nobody advertised
    (answer(line=[allocation(300, CUSTOM)]), 1, 300),
    (answer(cart=[allocation(500)]), 1, 500),  # on the order, listed on the cart
    (answer(line=[allocation(200)], cart=[allocation(100)]), 1, 300),  # both kinds: fine to report, not to pay on
    (answer(line=[allocation(500)], cart=[allocation(500)], total=1500), 1, 500),  # one discount listed twice
    (answer(cart=[allocation(599, target="SHIPPING_LINE")]), 1, 0),  # not known without an address: no saving claimed
    (answer(line=[allocation(0, CODE)]), 1, 0),
])
def test_the_cart_says_exactly_what_the_store_took_off(doc, quantity, discount):
    cart = read(doc, quantity=quantity)
    assert (cart.items_minor, cart.discount_minor) == (2000 * quantity, discount)
    assert TARGET not in repr(cart) and "secret" not in repr(cart)


def _broken(path, value):
    doc = copy.deepcopy(answer(line=[allocation(300)]))
    at = doc["data"]["cartCreate"]
    for key in path[:-1]:
        at = at[key]
    if value is KeyError:
        del at[path[-1]]
    else:
        at[path[-1]] = value
    return doc


LINE = ("cart", "lines", "nodes", 0)


@pytest.mark.parametrize("doc", [
    _broken(("userErrors",), [{"code": "INVALID"}]), _broken(("warnings",), [{"code": "STOCK"}]),
    _broken(("cart",), None), _broken(("cart", "totalQuantity"), 2), _broken(("cart", "totalQuantity"), True),
    _broken(("cart", "buyerIdentity", "countryCode"), "CA"), _broken(("cart", "checkoutUrl"), None),
    _broken((*LINE, "quantity"), 2), _broken((*LINE, "merchandise", "id"), shopify_cart.gid("1234")),
    _broken((*LINE, "cost", "amountPerQuantity"), money(1700)),  # another price is not a discount
    _broken((*LINE, "cost", "subtotalAmount"), money(1700)), _broken((*LINE, "cost", "totalAmount"), money(1800)),
    _broken((*LINE, "cost", "totalAmount"), money(1700, "CAD")), _broken((*LINE, "discountAllocations"), KeyError),
    _broken((*LINE, "discountAllocations"), []),  # cheaper, and no discount says why
    _broken((*LINE, "discountAllocations"), [allocation(200)]), _broken((*LINE, "discountAllocations"), [allocation(300, CODE)]),
    _broken((*LINE, "discountAllocations"), [allocation(300, target="OTHER")]),
    _broken((*LINE, "discountAllocations"), [{**allocation(300), "discountedAmount": {"amount": "-3.00", "currencyCode": "USD"}}]),
    _broken(("cart", "discountAllocations"), None), _broken(("cart", "cost", "totalAmount"), money(1836)),  # tax in it
    _broken(("cart", "cost", "totalAmount"), {"amount": 17.0, "currencyCode": "USD"}),
    _broken(("cart", "cost", "subtotalAmount"), money(1800)),
    answer(line=[allocation(2000)]),  # free: more likely a misread than a sale
    {**answer(), "errors": [{"message": "partial"}]}, {"data": None}, [], None,
])
def test_a_cart_that_does_not_add_up_is_no_evidence(doc):
    with pytest.raises(ValueError):
        read(doc)
    if isinstance(doc, dict) and doc.get("data"):
        assert read(answer(line=[allocation(300)])).discount_minor == 300


def test_two_lines_or_the_wrong_click_are_refused():
    doc = answer(click="clk_fixture")
    assert read(doc, click_id="clk_fixture").discount_minor == 0
    with pytest.raises(ValueError):
        read(doc, click_id="clk_other")
    doc["data"]["cartCreate"]["cart"]["lines"]["nodes"] *= 2
    with pytest.raises(ValueError):
        read(doc)


@pytest.mark.parametrize("amount,currency,minor", [
    ("12", "USD", 1200), ("12.5", "USD", 1250), ("12.50", "CAD", 1250), ("1200.0", "JPY", 1200), ("0.0", "USD", 0),
    ("12.505", "USD", None), ("1200.5", "JPY", None), ("-1.00", "USD", None), ("1e3", "USD", None),
    ("1,200.00", "USD", None), ("", "USD", None), (12.5, "USD", None), (None, "USD", None), ("1.00", "XXX", None),
])
def test_amounts_are_read_exactly_or_not_at_all(amount, currency, minor):
    value = {"amount": amount, "currencyCode": currency}
    if minor is None:
        with pytest.raises((ValueError, TypeError)):
            shopify_cart._minor(value, currency)
    else:
        assert shopify_cart._minor(value, currency) == minor


# ── the preview ──────────────────────────────────────────────────────────────────────────────────────────────────


def _selection(**over):
    return live.Selection(**{**dict(
        store=live.Store(HOST, HOST, "sf.77", "merch_fixture"), product_id="9", handle="serum", variant_id="123", quantity=1,
        unit_minor=2000, available=1, brand="Brand", product_name="Serum", variant_title=None, observed_at=1,
        started=0.0), **over})


def _asks(value=cart_check.VERSION):
    return SimpleNamespace(headers=Headers({cart_check.HEADER: value} if value else {}))


@pytest.fixture
def shop(monkeypatch):
    monkeypatch.setenv(promotion_preview.FLAG, "1")
    monkeypatch.setenv(cart_check.FLAG, "1")
    seen = SimpleNamespace(requests=[], doc=answer(), lanes=[], delay=0, status=200)

    async def respond(request):
        seen.requests.append(request)
        seen.lanes.append(store_fetch_budget._lane())
        await asyncio.sleep(seen.delay)
        return httpx.Response(seen.status, json=seen.doc, headers={
            "Date": email.utils.formatdate(usegmt=True), "X-Shopify-API-Version": live._VERSION})

    async def metered(host, call, timeout, units=1):
        assert (host, units) == (HOST, 1) and 0 < timeout <= 1.2
        return await call(lambda: None)

    monkeypatch.setattr(cart_check.pinned_fetch, "resolve_public_addresses", AsyncMock(return_value=["93.184.215.14"]))
    monkeypatch.setattr(cart_check, "_PinnedTransport", lambda pins: httpx.MockTransport(respond))
    monkeypatch.setattr(store_fetch_budget, "metered", metered)
    token = store_fetch_budget.enter("agent_a")
    try:
        yield seen
    finally:
        store_fetch_budget.leave(token)


async def test_a_checked_cart_names_its_item_amounts_source_and_time_and_sends_nothing_about_a_buyer(shop, caplog):
    caplog.set_level("INFO")
    shop.doc = answer(line=[allocation(300)])
    with promotion_preview.preview(URL):
        got = (await cart_check.check(_selection(), "US"))["cart_check"]
    # The example the gateway's reader is tested with, field for field; only the moment differs.
    example = json.loads((Path(__file__).parents[1] / "contracts/agenpaz-cart-check-v1.json").read_text())
    assert got == {**example, "checked_at": got["checked_at"]}
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", got["checked_at"])
    [request] = shop.requests
    assert request.url == f"https://{HOST}/api/{live._VERSION}/graphql.json" and shop.lanes == ["ucp_"]
    assert json.loads(request.content)["variables"] == {"country": "US", "input": {
        "buyerIdentity": {"countryCode": "US"}, "lines": [{"merchandiseId": shopify_cart.gid("123"), "quantity": 1}]}}
    assert not any(h in request.headers for h in ("cookie", "authorization", cart_check.HEADER))
    # Production shows a module logger's WARNING and drops its INFO.
    assert ["outcome=discount" in r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == [True]
    assert not any(secret in caplog.text for secret in (HOST, "secret", "300", "2000", "1700"))


async def test_no_discount_is_said_only_of_a_checked_cart(shop):
    with promotion_preview.preview(URL):
        checked = (await cart_check.check(_selection(), "US"))["cart_check"]
    assert (checked["status"], checked["discount_minor"], checked["subtotal_minor"]) == ("checked", 0, 2000)


@pytest.mark.parametrize("case", ["status", "unexplained", "late", "expired", "budget", "dns", "worker", "other_platform",
                                  "nothing"])
async def test_every_failure_is_unknown_and_never_raises(shop, monkeypatch, case):
    selection = _selection()
    if case == "status":
        shop.status = 503
    if case == "unexplained":
        shop.doc = answer(total=1700)
    if case == "late":
        shop.delay = 5
        monkeypatch.setattr(promotion_preview, "seconds_left", lambda: 0.05)
    if case == "budget":
        monkeypatch.setattr(store_fetch_budget, "metered", AsyncMock(side_effect=store_fetch_budget.DiagnosticCapacity(1)))
    if case == "dns":
        cart_check.pinned_fetch.resolve_public_addresses.side_effect = OSError("no")
    if case == "worker":
        store_fetch_budget.scope.get().worker = True
    if case == "other_platform":
        selection = _selection(platform="woocommerce")
    if case == "nothing":
        selection = None
    with promotion_preview.preview(URL):
        if case == "expired":
            promotion_preview._observation.get().deadline = 0
        assert await cart_check.check(selection, "US") == cart_check.NOT_CHECKED
    assert len(shop.requests) == int(case in ("status", "unexplained", "late"))


async def test_a_cancelled_preview_stays_cancelled(shop):
    shop.delay = 5
    with promotion_preview.preview(URL):
        task = asyncio.create_task(cart_check.check(_selection(), "US"))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def test_it_is_wanted_only_with_both_dials_a_preview_and_a_gateway_that_reads_it(monkeypatch):
    monkeypatch.setenv(promotion_preview.FLAG, "1")
    monkeypatch.setenv(cart_check.FLAG, "1")
    assert not cart_check.wanted(_asks())  # a picker or basket read opens no preview
    with promotion_preview.preview(URL):
        assert cart_check.wanted(_asks())
        assert not any(cart_check.wanted(r) for r in (None, _asks(None), _asks("v2"), _asks("")))
        for flag in (cart_check.FLAG, promotion_preview.FLAG):
            with monkeypatch.context() as off:
                off.delenv(flag)
                assert not cart_check.wanted(_asks())
        monkeypatch.setenv(cart_check.FLAG, "true")
        assert not cart_check.wanted(_asks())


# ── the approved purchase ────────────────────────────────────────────────────────────────────────────────────────

ITEM = {"variant_id": "123", "click_id": "clk_fixture", "unit_minor": 2000}


def _session(doc, sent):
    async def respond(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=doc, headers={
            "Date": email.utils.formatdate(usegmt=True), "X-Shopify-API-Version": live._VERSION})
    return guest_cart._Session(httpx.MockTransport(respond), HOST)


async def test_with_the_dial_off_the_purchase_asks_and_refuses_exactly_as_before(monkeypatch):
    monkeypatch.delenv(guest_cart.STORE_DISCOUNT, raising=False)
    sent = []
    session = _session(answer(line=[allocation(300)], click="clk_fixture"), sent)
    with pytest.raises(ValueError):
        await guest_cart._shopify(session, ITEM)
    assert sent[0]["query"] == guest_cart._CREATE and session.store_discount_minor == 0


@pytest.mark.parametrize("doc,discount", [
    (answer(click="clk_fixture"), 0),
    (answer(line=[allocation(300)], click="clk_fixture"), 300),
    (answer(cart=[allocation(300)], click="clk_fixture"), 300),
    # What passes today still passes: an amount this reader cannot explain (tax in the total) claims no discount.
    (answer(total=2165, click="clk_fixture"), 0),
])
async def test_a_store_discount_no_longer_stops_an_approved_purchase(monkeypatch, doc, discount):
    monkeypatch.setenv(guest_cart.STORE_DISCOUNT, "1")
    sent = []
    session = _session(doc, sent)
    assert await guest_cart._shopify(session, ITEM) == TARGET
    assert session.store_discount_minor == discount
    # Only the cart below the full price depends on the discount being kept: it alone is refused with the dial off.
    monkeypatch.delenv(guest_cart.STORE_DISCOUNT)
    refused_today = False
    try:
        await guest_cart._shopify(_session(doc, []), ITEM)
    except ValueError:
        refused_today = True
    assert session.store_discount_required is refused_today
    assert sent == [shopify_cart.request("123", 1, "US", "clk_fixture")]


@pytest.mark.parametrize("doc", [
    answer(line=[allocation(300, CODE)], click="clk_fixture"), answer(line=[allocation(300)], click="clk_other"),
    answer(unit=1700, click="clk_fixture"), answer(unit=2300, click="clk_fixture"),
    answer(line=[allocation(300)], total=1600, click="clk_fixture"),
    answer(line=[allocation(200)], cart=[allocation(100)], click="clk_fixture"),  # which one would the order show?
])
async def test_any_other_price_still_stops_it(monkeypatch, doc):
    monkeypatch.setenv(guest_cart.STORE_DISCOUNT, "1")
    session = _session(doc, [])
    with pytest.raises(ValueError):
        await guest_cart._shopify(session, ITEM)
    assert session.store_discount_minor == 0


async def test_a_currency_without_cents_is_asked_and_refused_as_with_the_dial_off(monkeypatch):
    monkeypatch.setattr(guest_cart.a2a_markets, "market_for_currency", lambda currency: "JP")
    sent, item = [], {**ITEM, "currency": "JPY"}
    doc = json.loads(json.dumps(answer(click="clk_fixture")).replace("20.00", "2000.0").replace("USD", "JPY").replace('"US"', '"JP"'))
    assert shopify_cart.read(json.dumps(doc).encode(), variant_id="123", quantity=1, unit_minor=2000, currency="JPY",
                             country="JP").items_minor == 2000  # the cart itself is a good one
    for dial in ("0", "1"):
        monkeypatch.setenv(guest_cart.STORE_DISCOUNT, dial)
        with pytest.raises(ValueError):
            await guest_cart._shopify(_session(doc, sent), item)
    assert sent[0] == sent[1] and sent[0]["query"] == guest_cart._CREATE_MARKET


async def test_a_checkout_address_elsewhere_is_refused_with_the_dial_on(monkeypatch):
    monkeypatch.setenv(guest_cart.STORE_DISCOUNT, "1")
    doc = answer(line=[allocation(300)], click="clk_fixture")
    doc["data"]["cartCreate"]["cart"]["checkoutUrl"] = TARGET.replace(HOST, HOST + ".other.example")
    with pytest.raises(ValueError):
        await guest_cart._shopify(_session(doc, []), ITEM)

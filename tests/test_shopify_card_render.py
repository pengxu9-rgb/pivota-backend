import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services import shopify_card_render as renderer
from services import shopify_cart_link_preflight as pf

HOST = "judydoll.com"
CHECKOUT = f"https://{HOST}/checkouts/cn/disposable"
PCI = "https://checkout.pci.shopifyinc.com/build/abc/"


@pytest.mark.parametrize("path", ["number-ltr", "expiry-ltr", "verification_value-rtl"])
def test_only_pci_frames(path):
    url = PCI + path + ".html?ignored"
    assert renderer.field_type(url) == path.rsplit("-", 1)[0]
    for bad in [
        url.replace("https:", "http:"),
        url.replace(".com", ".com.test"),
        url.replace("build/", "preview/"),
        url.replace("number-", "name-")
        .replace("expiry-", "name-")
        .replace("verification_value-", "name-"),
    ]:
        assert renderer.field_type(bad) is None


def test_never_submit_or_follow_a_new_checkout():
    for url in [
        CHECKOUT,
        "http://127.0.0.1",
        "https://shopify.com.attacker.test/a",
        "https://user@judydoll.com/checkouts/cn/other",
    ]:
        assert not renderer.permitted(HOST, url, "GET", "document")
        assert not renderer.permitted(HOST, url, "POST", "fetch")
    assert not renderer.permitted(
        HOST, CHECKOUT + "/graphql?operationName=SubmitForCompletion", "POST", "xhr"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields,brand,visible,expected",
    [
        (["number", "expiry", "verification_value"], True, True, True),
        (["number", "expiry"], True, True, False),
        (["number", "number", "number"], True, True, False),
        (["number", "expiry", "verification_value"], False, True, False),
        (["number", "expiry", "verification_value"], True, False, False),
    ],
)
async def test_complete_visible_form_required(fields, brand, visible, expected):
    root = object()

    def frame(k):
        entry = SimpleNamespace(
            count=AsyncMock(return_value=1),
            first=SimpleNamespace(is_editable=AsyncMock(return_value=True)),
        )
        sub = SimpleNamespace(
            parent_frame=root, url=PCI + k + "-ltr.html", locator=lambda _: entry
        )
        return SimpleNamespace(
            is_visible=AsyncMock(return_value=visible),
            content_frame=AsyncMock(return_value=sub),
        )

    owners = SimpleNamespace(
        element_handles=AsyncMock(return_value=[frame(k) for k in fields])
    )
    brands = SimpleNamespace(
        all=AsyncMock(
            return_value=[SimpleNamespace(is_visible=AsyncMock(return_value=brand))]
        )
    )
    section = SimpleNamespace(
        count=AsyncMock(return_value=1),
        is_visible=AsyncMock(return_value=True),
        locator=lambda _: owners,
        get_by_role=lambda *args, **kwargs: brands,
    )
    page = SimpleNamespace(main_frame=root, get_by_role=lambda *args, **kwargs: section)
    assert await renderer.has_card(page) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "active",
        "unknown",
        "error",
        "wrong_variant",
        "wrong_click",
        "wrong_market",
        "price_drift",
        "wallet",
        "malformed",
        "no_request",
        "not_pending",
    ],
)
async def test_check_eligibility(monkeypatch, case):
    state = dict(
        payment={"__typename": "PendingTerms" if case != "not_pending" else "Other"},
        merchandiseLines=[
            dict(
                __typename="MerchandiseLine",
                quantity=1,
                merchandise=dict(
                    __typename="ProductVariantMerchandise",
                    id="gid://shopify/ProductVariantMerchandise/"
                    + ("2" if case == "wrong_variant" else "1"),
                ),
                totalAmount=dict(value=dict(amount="13.99", currencyCode="USD")),
            )
        ],
        customAttributes=[
            dict(key="pivota_click_id", value="other" if case == "wrong_click" else "c")
        ],
        buyerIdentity=dict(countryCode="CA" if case == "wrong_market" else "US"),
    )
    if case == "wallet":
        state["availablePaymentLines"] = [
            dict(
                placements=["PAYMENT_METHOD"],
                paymentMethod=dict(
                    __typename="PaypalWalletConfig", name="PAYPAL_EXPRESS"
                ),
            )
        ]
    if case == "malformed":
        state["availablePaymentLines"] = [{}]

    async def fetch(client, url, **kw):
        if "/products" in url:
            cat = {
                "products": [
                    {
                        "title": "Lip ink",
                        "variants": [
                            {
                                "id": 1,
                                "price": "13.99",
                                "available": True,
                                "title": "Default",
                                "requires_shipping": True,
                            }
                        ],
                    }
                ]
            }
            return pf._Landing(200, json.dumps(cat), [(200, url)])
        return pf._Landing(
            200, json.dumps(state), [(200, CHECKOUT)], render_url=CHECKOUT
        )

    monkeypatch.setattr(pf, "_fetch_following", fetch)
    render = AsyncMock(
        return_value={"unknown": "unknown", "error": "unavailable"}.get(
            case, "verified"
        )
    )
    monkeypatch.setattr(pf, "_render_card", render)
    result = await pf.preflight(
        HOST,
        market="US",
        variant_id="1",
        click_id="c",
        buyer=None,
        check_card=case != "no_request",
        expected_price_minor=1100 if case == "price_drift" else 1399,
        expected_currency="USD",
    )
    assert (result.card_available is True) == (case == "active")
    assert render.await_count == int(case in {"active", "unknown", "error"})
    if case == "wallet":
        assert result.card_available is False
    assert "disposable" not in repr(pf._Landing(200, "", [], render_url=CHECKOUT))


def test_checkout_identity_during_hydration():
    initial = CHECKOUT + "?key=abc&_su_rec=1&_su_rec_id=2&country=US"
    clean = CHECKOUT + "?country=US&key=abc"
    assert renderer.same_checkout(initial, clean)
    assert renderer.same_checkout(clean, initial)
    for changed in [
        clean.replace("US", "CA"),
        clean.replace("abc", "def"),
        clean.replace(HOST, "different.com"),
        clean.replace("https", "http"),
        clean.replace("disposable", "other"),
        clean + "&country=CA",
        clean + "#pay",
        clean + "&_su_rec_id2=1",
        CHECKOUT,
    ]:
        assert not renderer.same_checkout(initial, changed)


# ── WHICH MARKETS MAY BE RENDERED: the A2A rail's token-ready ones (a2a_markets.token_ready_markets) ──
# A reserved (RFC 2606) host: the gate is the market, not the store.
_HOST2 = "maple.example"
_CHECKOUT2 = f"https://{_HOST2}/checkouts/cn/disposable"
_CURRENCY = {"US": "USD", "CA": "CAD", "SG": "SGD", "AU": "AUD", "NZ": "NZD", "JP": "JPY", "TW": "TWD"}


async def _pending_preflight(monkeypatch, market, render_status="verified", buyer=None, body=None):
    currency = _CURRENCY[market]
    amount = "1399" if currency == "JPY" else "13.99"
    state = dict(
        payment={"__typename": "PendingTerms"},
        merchandiseLines=[dict(
            __typename="MerchandiseLine", quantity=1,
            merchandise=dict(__typename="ProductVariantMerchandise",
                             id="gid://shopify/ProductVariantMerchandise/1"),
            totalAmount=dict(value=dict(amount=amount, currencyCode=currency)),
        )],
        customAttributes=[dict(key="pivota_click_id", value="c")],
        buyerIdentity=dict(countryCode=market),
    )

    async def fetch(client, url, **kw):
        if "/products" in url:
            cat = {"products": [{"title": "Lip ink", "variants": [{
                "id": 1, "price": amount, "available": True, "title": "Default", "requires_shipping": True}]}]}
            return pf._Landing(200, json.dumps(cat), [(200, url)])
        page = json.dumps(body if body is not None else state)
        return pf._Landing(200, page, [(200, _CHECKOUT2)], render_url=_CHECKOUT2)

    monkeypatch.setattr(pf, "_fetch_following", fetch)
    render = AsyncMock(return_value=render_status)
    monkeypatch.setattr(pf, "_render_card", render)
    result = await pf.preflight(
        _HOST2, market=market, variant_id="1", click_id="c", buyer=buyer, check_card=True,
        expected_price_minor=1399, expected_currency=currency,
    )
    return result, render


@pytest.mark.asyncio
@pytest.mark.parametrize("market, rendered", [
    ("US", True),    # unchanged
    ("CA", True),    # CAD measured: the sweep can open CA's window before CA is switched on
    ("SG", True),
    ("AU", True),
    ("NZ", False),   # NZD refused by the provider: never rendered
    ("JP", True),    # JPY measured 2026-12-17 (sent x 100)
    ("TW", False),   # TWD unmeasured
])
@pytest.mark.parametrize("setting", [None, "US"])
async def test_a_pending_checkout_is_rendered_in_every_token_ready_market(monkeypatch, market, rendered, setting):
    # `A2A_RAIL_MARKETS` plays no part: CA renders while only the US is switched on.
    if setting is None:
        monkeypatch.delenv("A2A_RAIL_MARKETS", raising=False)
    else:
        monkeypatch.setenv("A2A_RAIL_MARKETS", setting)
    result, render = await _pending_preflight(monkeypatch, market)
    assert result.verdict is pf.Verdict.ELIGIBLE, (market, result.verdict, result.detail)
    assert render.await_count == int(rendered)
    assert result.card_available is (True if rendered else None)
    if rendered:
        assert render.await_args.args[1:] == (_HOST2, market)


@pytest.mark.asyncio
async def test_a_pending_checkout_in_a_market_measured_later_is_rendered(monkeypatch):
    # Read per call: a currency added to the measured set takes its market in with no other change.
    from services.payment_orchestration import a2a_rail

    _, render = await _pending_preflight(monkeypatch, "NZ")
    assert render.await_count == 0
    monkeypatch.setattr(a2a_rail, "TOKEN_CURRENCY_FIELD", a2a_rail.TOKEN_CURRENCY_FIELD | {"NZD"})
    result, render = await _pending_preflight(monkeypatch, "NZ")
    assert render.await_count == 1 and result.card_available is True


# ── _render_card's own guards hold in every market: the flag, the Tier B (domain, market) list ──


class _Proc:
    returncode = 0
    pid = 0

    async def communicate(self, data):
        return b"verified\n", b""

    async def wait(self):
        return 0


def _listed(monkeypatch, *pairs):
    from services import tierb_cart_link_merchants as tierb

    monkeypatch.setattr(tierb, "load_merchants",
                        lambda: [SimpleNamespace(domain=d, market=m) for d, m in pairs])


@pytest.mark.asyncio
@pytest.mark.parametrize("flag, listed, market, expected", [
    ("1", [(_HOST2, "CA")], "CA", "verified"),         # listed for CA: rendered
    ("1", [(_HOST2, "US")], "CA", "out_of_scope"),     # listed, but not for CA
    ("1", [("other.example", "CA")], "CA", "out_of_scope"),  # CA, but not this store
    ("1", [(_HOST2, "US")], "US", "verified"),         # the US: unchanged
    (None, [(_HOST2, "CA")], "CA", "off"),             # flag off: no render, CA
    (None, [(_HOST2, "US")], "US", "off"),             # flag off: no render, US
    ("0", [(_HOST2, "CA")], "CA", "off"),
])
async def test_render_card_keeps_its_flag_and_list_guards_in_every_market(monkeypatch, flag, listed, market, expected):
    import asyncio

    if flag is None:
        monkeypatch.delenv("MERCHANT_RENDER_CARD_CHECK", raising=False)
    else:
        monkeypatch.setenv("MERCHANT_RENDER_CARD_CHECK", flag)
    _listed(monkeypatch, *listed)
    spawn = AsyncMock(return_value=_Proc())
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    landing = pf._Landing(200, "{}", [(200, _CHECKOUT2)], render_url=_CHECKOUT2)
    assert await pf._render_card(landing, _HOST2, market) == expected
    assert spawn.await_count == int(expected == "verified")


@pytest.mark.asyncio
@pytest.mark.parametrize("market", ["US", "CA"])
async def test_a_checkout_carrying_a_buyer_is_never_rendered(monkeypatch, market):
    # The render is for buyer-free probes only, in every market: a prefilled cart is never opened in the child.
    buyer = pf.CartPrefill("a@b.example", "A", "B", "1 Main", "City", market, "", "", "00000", "+10000000000")
    real = pf.classify_landing
    monkeypatch.setattr(pf, "classify_landing", lambda **kw: (pf.Verdict.ELIGIBLE, real(**kw)[1]))
    result, render = await _pending_preflight(monkeypatch, market, buyer=buyer)
    assert result.verdict is pf.Verdict.ELIGIBLE
    assert render.await_count == 0 and result.card_available is None


@pytest.mark.asyncio
@pytest.mark.parametrize("call", [
    dict(check_card=False),                         # the Tier B lane's call
    dict(check_card=True, body={"payment": {"__typename": "Other"}}),  # not PendingTerms
])
async def test_a_landing_that_is_not_rendered_never_asks_for_the_render_markets(monkeypatch, call):
    # The market is the LAST condition: a broken rail import cannot fail any preflight that would not render.
    def boom():
        raise ImportError("rail modules unavailable")

    monkeypatch.setattr(pf, "_render_markets", boom)
    if call["check_card"]:
        result, render = await _pending_preflight(monkeypatch, "CA", body=call["body"])
        assert render.await_count == 0
    else:
        async def fetch(client, url, **kw):
            return pf._Landing(200, json.dumps({"payment": {"__typename": "PendingTerms"}}),
                               [(200, _CHECKOUT2)], render_url=_CHECKOUT2)
        monkeypatch.setattr(pf, "_fetch_following", fetch)
        result = await pf.preflight(_HOST2, market="CA", variant_id="1", click_id="c", buyer=None,
                                    check_card=False, expected_price_minor=1399, expected_currency="CAD")
    assert result is not None


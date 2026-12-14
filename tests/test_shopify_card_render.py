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

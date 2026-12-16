"""Private browser contract and policy tests. All merchant and RPC traffic is intercepted."""
import hashlib
import hmac
import json
import time
from unittest.mock import AsyncMock

import httpx
import pytest

from services.payment_orchestration import browser_cart as bridge, guest_cart, storefront_links as links

HOST = "store.example.org"
PATH = "/shop/serum"
URL = "https://" + HOST + PATH


def test_browser_cart_opt_in_and_binding(monkeypatch):
    monkeypatch.delenv("AGENPAZ_BROWSER_CART_MODE", raising=False)
    assert bridge.strategy() is None
    monkeypatch.setenv("AGENPAZ_BROWSER_CART_MODE", "partner")
    monkeypatch.delenv("AGENPAZ_PARTNER_SESSION_VERIFIED", raising=False)
    assert bridge.strategy() is None
    monkeypatch.setenv("AGENPAZ_PARTNER_SESSION_VERIFIED", "1")
    assert bridge.strategy() == bridge.PARTNER
    # Same UTF-8 digest as the gateway browser worker.
    assert links.binding_id(bridge.PARTNER, HOST, PATH, "123", "123", "Sérum", "A", "f" * 64) == (
        "browsersession.39d44043ccb59a39336a92ee7f8a69977ed92b404dc0d0cb764a59208ed1c187")


@pytest.mark.parametrize("case", ["inspect", "open", "bad_nonce", "redirect", "oversized", "shared_key"])
async def test_browser_cart_signed_rpc(monkeypatch, case):
    monkeypatch.setenv("AGENPAZ_BROWSER_ORIGIN", "https://renderer.example.org")
    monkeypatch.setenv("AGENPAZ_BROWSER_INSPECT_KEY", "r" * 48)
    monkeypatch.setenv("AGENPAZ_BROWSER_OPEN_KEY", ("r" if case == "shared_key" else "w") * 48)
    monkeypatch.setattr(bridge.pinned_fetch, "resolve_public_addresses", AsyncMock(return_value=["93.184.215.14"]))
    monkeypatch.setattr(bridge.pinned_fetch, "refused_lb_ip_digests", lambda: set())
    action = "inspect" if case == "inspect" else "open"
    sent = []

    async def respond(request):
        sent.append(request.url)
        assert str(request.url) == "https://renderer.example.org/v1/" + action
        body = json.loads(request.content)
        assert body["pins"] == ["93.184.215.14"] and body["host"] == HOST
        key = (b"r" if action == "inspect" else b"w") * 48
        assert request.headers["X-Cart-Signature"] == hmac.digest(
            key, action.encode() + b"\n" + request.content, "sha256").hex()
        assert "cookie" not in request.headers and "authorization" not in request.headers
        if case == "redirect":
            return httpx.Response(307, headers={"Location": "https://other.example"})
        return httpx.Response(200, json={"nonce": "bad" if case == "bad_nonce" else body["nonce"],
                                         "value": "x" * (9000 if case == "oversized" else 1)})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    if case == action:
        assert await bridge._call(action, dict(host=HOST)) == {"value": "x"}
    else:
        with pytest.raises(ValueError):
            await bridge._call(action, dict(host=HOST))
    assert len(sent) == int(case != "shared_key")


@pytest.mark.parametrize("problem", ["receipt", "foreign", "login", "cookies", "downgrade", "plain"])
async def test_browser_cart_refuses_unbound_results(monkeypatch, problem):
    monkeypatch.setenv("AGENPAZ_BROWSER_CART_MODE", "partner")
    monkeypatch.setenv("AGENPAZ_PARTNER_SESSION_VERIFIED", "1")
    reply = dict(url="https://" + HOST + "/checkout", receipt="gc" + "-ba1f3a77" * 4)
    if problem == "receipt":
        del reply["receipt"]
    elif problem == "foreign":
        reply["url"] = "https://elsewhere.example/checkout"
    elif problem == "login":
        reply["url"] = "https://" + HOST + "/login"
    elif problem == "cookies":
        reply["cookies"] = []
    else:
        monkeypatch.setenv("AGENPAZ_BROWSER_CART_MODE", "portable")
        del reply["receipt"]
    call = AsyncMock(return_value=reply)
    monkeypatch.setattr(bridge, "_call", call)
    store = (bridge.PORTABLE if problem == "plain" else bridge.PARTNER) + "." + "a" * 64
    req = guest_cart.CartRequest("ap_fixture", "worker", "key", HOST, URL)
    with pytest.raises(ValueError):
        await bridge.open_cart(req, dict(handle=PATH, store_id=store, product_id="123", variant_id="123", unit_minor=1450))
    assert call.await_count == int(problem != "downgrade")


async def test_browser_cart_static_conflict_cannot_be_overridden(monkeypatch):
    monkeypatch.setenv("AGENPAZ_BROWSER_CART_MODE", "portable")
    doc = {"@context": "https://schema.org", "@type": "Product", "name": "Shade", "sku": "123",
           "brand": {"name": "Brand"}, "offers": {"@type": "Offer", "priceCurrency": "USD",
           "price": "14.50", "availability": "https://schema.org/InStock"}}
    call = AsyncMock(return_value=(("browserlink", "Shade", "Brand", 1451, "123", "a" * 64), int(time.time())))
    monkeypatch.setattr(bridge, "inspect_product", call)
    for update in ({"acceptedPaymentMethod": "Cash"}, {}):
        doc["offers"].update(update)
        html = f'<link rel="canonical" href="{URL}"><script type="application/ld+json">{json.dumps(doc)}</script>'
        with pytest.raises(ValueError):
            await links._select_page(html.encode(), URL, HOST, PATH, "123", None)
        doc["offers"].pop("acceptedPaymentMethod", None)
    call.assert_awaited_once()

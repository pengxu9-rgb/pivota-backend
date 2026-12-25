"""Which shop system a store runs on, as the price check's log line names it. Every page here is made up."""
import asyncio
import email.utils

import httpx
import pytest

from services.payment_orchestration import store_system as system, storefront_links as links
from services.payment_orchestration.storefront_contract import HTML_LIMIT, VerificationError

PAGES = {
    "woocommerce": '<script src="/wp-content/plugins/woocommerce/assets/js/cart.js"></script>',
    "ecwid": '<script src="https://app.ecwid.com/script.js?1"></script>',
    "bigcommerce": '<img src="https://cdn11.bigcommerce.com/s-abc123/a.jpg">',
    "magento": '<script type="text/x-magento-init">{}</script>',
    "salesforce": '<link href="/on/demandware.static/Sites/-/default/a.css">',
    "vtex": '<script src="https://sample.vtexassets.com/a.js"></script>',
    "wix": '<script src="https://static.parastorage.com/a.js"></script>',
    "squarespace": '<img src="https://static1.squarespace.com/a.jpg">',
    "shoplazza": '<img src="https://cdn.shoplazza.com/a.jpg">',
    "shopline": '<img src="https://img.myshopline.com/a.jpg">',
    "bigcartel": '<img src="https://assets.bigcartel.com/a.jpg">',
    "volusion": '<img src="/v/vspfiles/photos/a.jpg">',
    "shift4shop": '<script src="https://cdn.3dcart.com/a.js"></script>',
    "nopcommerce": '<meta name="generator" content="nopCommerce">',
    "cafe24": '<img src="https://img.cafe24.com/a.jpg">',
    "prestashop": "<script>var prestashop = {};</script>",
    "opencart": '<link href="catalog/view/theme/default/a.css">',
    "zencart": '<a href="/index.php?main_page=shopping_cart">Cart</a>',
    "sap": '<link href="/_ui/responsive/common/a.css">',
    "shopify": '<img src="https://cdn.shopify.com/s/files/a.jpg">',
}


def test_every_system_has_its_page_here():
    assert set(PAGES) | {system.UNKNOWN} == system.NAMES


@pytest.mark.parametrize("name", sorted(PAGES))
def test_a_page_names_its_system(name):
    with system.watched() as seen:
        system.page(f"<html>{PAGES[name]}</html>".encode())
        assert system.name(seen) == name


def test_a_woocommerce_page_whose_files_were_bundled_is_still_known():
    with system.watched() as seen:
        system.page(b'<body class="single-product woocommerce-page woocommerce-no-js">')
        assert system.name(seen) == "woocommerce"


@pytest.mark.parametrize("raw", [b"", b"<p>We love WooCommerce, Shopify, Magento and Wix.</p>",
                                 b'<a href="https://www.bigcommerce.com/">Powered by BigCommerce</a>'])
def test_a_page_that_only_talks_about_a_system_is_not_on_it(raw):
    with system.watched() as seen:
        system.page(raw)
        assert system.name(seen) == "unknown"


def test_the_shop_wins_over_the_page_around_it_and_the_first_answer_over_the_next():
    with system.watched() as seen:
        system.page((PAGES["wix"] + PAGES["ecwid"]).encode())
        system.interface("shopify")
        system.page(PAGES["magento"].encode())
        assert seen == ["ecwid"]


def test_nothing_is_kept_outside_a_check_or_between_two():
    system.page(PAGES["wix"].encode())
    system.interface("shopify")
    for name in ("wix", "magento"):
        with system.watched() as seen:
            assert system.name(seen) == "unknown"
            system.page(PAGES[name].encode())
            assert system.name(seen) == name
    with system.watched() as seen:
        pass
    system.page(PAGES["wix"].encode())
    assert seen == []


@pytest.mark.parametrize("headers, name", [
    ({"X-Shopify-API-Version": "2026-04"}, "shopify"), ({"x-shopid": "1"}, "shopify"), ({"Server": "nginx"}, "unknown")])
def test_shopify_is_known_by_what_it_signs(headers, name):
    with system.watched() as seen:
        system.shopify_answer(httpx.Headers(headers))
        assert system.name(seen) == name


async def read(monkeypatch, response, mime="text/html", path="/item"):
    """The real store request, inside a task as the price check makes it."""
    async def resolve(host):
        return ["93.184.215.14"]

    async def respond(request):
        return response

    monkeypatch.setattr(links.pinned_fetch, "resolve_public_addresses", resolve)
    monkeypatch.setattr(links.pinned_fetch, "refused_lb_ip_digests", lambda: None)
    monkeypatch.setattr(links, "_PinnedTransport", lambda pins: httpx.MockTransport(respond))
    with system.watched() as seen:
        try:
            found = await asyncio.wait_for(links._get("store.example", path, mime, lambda: None), 5)
        except VerificationError as exc:
            found = exc.code
    return found, system.name(seen)


def answer(body, status=200, mime="text/html", **headers):
    return httpx.Response(status, content=body, headers={
        "Date": email.utils.formatdate(usegmt=True), "Content-Type": mime, **headers})


async def test_a_page_that_was_read_names_its_system_and_comes_back_unchanged(monkeypatch):
    body = PAGES["magento"].encode()
    (raw, _), name = await read(monkeypatch, answer(body))
    assert raw == body and name == "magento"


async def test_a_page_too_large_to_read_still_names_its_system(monkeypatch):
    body = PAGES["salesforce"].encode() + b" " * HTML_LIMIT
    assert await read(monkeypatch, answer(body)) == ("store_response_too_large", "salesforce")


async def test_a_store_that_refuses_us_stays_unknown(monkeypatch):
    body = PAGES["magento"].encode()
    assert await read(monkeypatch, answer(body, status=403)) == ("store_response_invalid", "unknown")


@pytest.mark.parametrize("path, expected", [("/wp-json/wc/store/v1/products?slug=item", "woocommerce"),
                                            ("/products/item.json", "unknown")])
async def test_the_woocommerce_interface_names_itself(monkeypatch, path, expected):
    (raw, _), name = await read(monkeypatch, answer(b"[]", mime="application/json"), "application/json", path)
    assert raw == b"[]" and name == expected

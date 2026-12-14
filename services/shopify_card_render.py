"""Buyer-free checkout fallback for the merchant sweep only.

Run in a disposable child. The parent has already validated the cart, variant,
market and click attribute. Serve that same document once, allow only checkout
resources, and observe visible fields. No navigation to another checkout, form
interaction, saved profile, tracing, payment action or page contents in logs.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from urllib.parse import parse_qs, urlsplit

_PCI = "checkout.pci.shopifyinc.com"
_FIELDS = re.compile(
    r"/build/[a-zA-Z0-9_-]+/(number|expiry|verification_value)-(?:ltr|rtl)\.html"
)
_REQUIRED = {"number", "expiry", "verification_value"}
_ASSETS = {
    "cdn.shopify.com",
    "cdn.shopifycdn.net",
    "shop.app",
    "checkout.shopify.com",
    _PCI,
}
_BRANDS = re.compile(
    r"^(Visa|Mastercard|American Express|Discover|Amex|JCB|Maestro|UnionPay|Diners Club)$",
    re.I,
)


def same_checkout(initial, current):
    """Shopify can strip recommendation parameters via history.replaceState."""
    if current == initial:
        return True
    a, b = urlsplit(initial), urlsplit(current)
    if a[:3] != b[:3] or a.fragment or b.fragment:
        return False

    def stable(query):
        args = parse_qs(query, keep_blank_values=True, max_num_fields=100)
        for name in ("_su_rec_id", "_su_rec"):
            args.pop(name, None)
        return args

    return stable(a.query) == stable(b.query)


def field_type(url):
    u = urlsplit(url)
    if u.scheme != "https" or u.netloc != _PCI:
        return None
    match = _FIELDS.fullmatch(u.path)
    return match[1] if match else None


def permitted(host, url, method, kind):
    u = urlsplit(url)
    if u.scheme != "https" or u.netloc not in _ASSETS | {host}:
        return False
    if kind == "document":
        return method == "GET" and u.netloc == _PCI and u.path.startswith("/build/")
    if method == "GET":
        return kind in {"script", "stylesheet", "font", "fetch", "xhr", "image"}
    # The checkout UI's own request to calculate the payment methods.
    if method == "POST" and kind in {"xhr", "fetch"} and u.netloc == host:
        op = parse_qs(u.query).get("operationName")
        return (
            u.path.startswith("/checkouts/")
            and "graphql" in u.path
            and op in (["Proposal"], ["Negotiation"])
        )
    return False


async def has_card(page):
    payment = page.get_by_role("region", name="Payment", exact=True)
    if await payment.count() != 1 or not await payment.is_visible():
        return False
    brands = payment.get_by_role("img", name=_BRANDS)
    if not any([await item.is_visible() for item in (await brands.all())[:12]]):
        return False
    fields = set()
    for owner in (await payment.locator("iframe").element_handles())[:12]:
        if not await owner.is_visible():
            continue
        frame = await owner.content_frame()
        if frame is None or frame.parent_frame != page.main_frame:
            continue
        kind = field_type(frame.url)
        if not kind:
            continue
        entry = frame.locator(
            "input:visible:enabled:not([readonly]):not([aria-hidden=true])"
        )
        if (
            await entry.count() == 1
            and await entry.first.is_editable()
            and kind == field_type(frame.url)
            and await owner.is_visible()
        ):
            fields.add(kind)
    return fields == _REQUIRED


async def check(url, body):
    from playwright.async_api import Error, async_playwright

    origin = urlsplit(url)
    if (
        origin.scheme != "https"
        or origin.netloc != origin.hostname
        or not re.match(r"^/checkouts/(cn|co|c)/", origin.path)
    ):
        return False
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            executable_path="/usr/bin/chromium-headless-shell",
            args=["--disable-dev-shm-usage", "--disable-background-networking"],
        )
        try:
            ctx = await browser.new_context(
                locale="en-US", service_workers="block", accept_downloads=False
            )
            page = await ctx.new_page()
            page.set_default_timeout(1500)
            served = False

            async def gate(route):
                nonlocal served
                r = route.request
                if (
                    not served
                    and r.is_navigation_request()
                    and r.frame == page.main_frame
                    and r.url == url
                    and r.method == "GET"
                ):
                    served = True
                    return await route.fulfill(
                        status=200, content_type="text/html; charset=utf-8", body=body
                    )
                if served and permitted(
                    origin.hostname, r.url, r.method, r.resource_type
                ):
                    return await route.continue_()
                await route.abort()

            await ctx.route("**/*", gate)
            await ctx.route_web_socket("**/*", lambda ws: ws.close())
            await page.goto(url, wait_until="domcontentloaded", timeout=14000)
            for _ in range(24):
                if not served or not same_checkout(url, page.url):
                    return False
                try:
                    if await has_card(page):
                        return same_checkout(url, page.url)
                except Error:
                    # Field frames can be replaced while payment terms resolve.
                    if page.is_closed():
                        return False
                await asyncio.sleep(0.4)
            return False
        finally:
            await browser.close()


if __name__ == "__main__":
    sys.path.insert(0, "/opt/card-playwright")
    try:
        item = json.load(sys.stdin)
        answer = asyncio.run(check(item["url"], item["body"]))
    except Exception:
        print("error")
    else:
        print("verified" if answer else "unknown")

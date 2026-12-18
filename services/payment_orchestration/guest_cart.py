"""Construct one guest cart under the existing approval relay's durable write.

No buyer data enters the storefront session. Never persist the checkout capability,
cookies or anti-forgery values. Never retry a cart action or follow arbitrary URLs.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import email.utils
from html.parser import HTMLParser
import json
import os
import re
from urllib.parse import urlencode

import httpx

from db.database import database
from services import pinned_fetch
from services.payment_orchestration import a2a_markets, agenpaz_eligibility as policy, browser_cart, cart_forms
from services.payment_orchestration import shopify_link_evidence as live, storefront_links as links
from services.payment_orchestration.pinned_store_transport import _PinnedTransport
from services.payment_orchestration.storefront_contract import HTML_LIMIT, native_id, unique_pairs

FORM_PREFIX = live.OTHER_PREFIX + "form"
BROWSER_PREFIX = live.OTHER_PREFIX + "browser"
SESSION_PREFIX = live.OTHER_PREFIX + browser_cart.PARTNER + "."
SHOP_PREFIX = live.PREFIX + "sf."


@dataclass(frozen=True, repr=False)
class CartRequest:
    purchase: str
    worker: str
    product_key: str
    host: str
    anchor: str


def required(row) -> bool:
    key = str(row.get("product_key") or "")
    return key.startswith((FORM_PREFIX, BROWSER_PREFIX)) or (
        key.startswith(SHOP_PREFIX) and bool(row.get("agenpaz_seller_id"))
        and os.getenv("AGENPAZ_SHOPIFY_CART_API_ENABLED") == "1"
    )


_EVIDENCE = """SELECT e.handle, e.store_id, e.vendor, e.merchant_id, e.variant_id, e.unit_minor,
                  e.click_id, e.product_id, p.buyer_action_expires_at
             FROM a2a_shopify_link_evidence e JOIN a2a_rail_purchases p ON p.id=e.purchase_id
            WHERE p.id=:purchase AND p.claimed_by=:worker AND p.product_key=:key
              AND p.checkout_url=:anchor AND p.merchant_domain=:host AND p.currency='USD'
              AND p.state='awaiting_authorization' AND p.payment_token_id IS NOT NULL
              AND p.pending_write IN ('checkout.relay#paid','checkout.setup#submit')
              AND e.product_key=p.product_key AND e.merchant_domain=p.merchant_domain
              AND e.shop_domain=p.merchant_domain AND e.merchant_id=p.agenpaz_seller_id
              AND e.quantity=1 AND p.quantity=1 AND e.unit_minor=p.our_price_minor"""
#: Under live.ANY_ITEM: the same row in its own currency, checked below (a Shopify cart only outside USD).
_EVIDENCE_ANY_MARKET = (_EVIDENCE.replace("e.product_id, p.buyer_action_expires_at",
                                          "e.product_id, p.currency, p.buyer_action_expires_at")
                        .replace(" AND p.currency='USD'\n", "\n"))
assert _EVIDENCE_ANY_MARKET.count("p.currency") == 1


async def _evidence(req: CartRequest):
    any_market = live.any_item()
    row = await database.fetch_one(
        _EVIDENCE_ANY_MARKET if any_market else _EVIDENCE,
        {"purchase": req.purchase, "worker": req.worker, "key": req.product_key,
         "anchor": req.anchor, "host": req.host},
    )
    market = "US"  # market-default-ok: the dial-off lane (#3164) is US/USD by contract; ANY_ITEM passes the purchase's own
    if row and any_market and row["currency"] != "USD":
        # Outside USD: a Shopify cart only, in the one market the currency names, still served and provider-read.
        market = a2a_markets.market_for_currency(row["currency"])
        if (not req.product_key.startswith(SHOP_PREFIX) or market is None
                or live.market_currency(market) != row["currency"]):
            raise ValueError()
    if not row or not await policy.clear(req.host, **({"market": market} if any_market else {})):
        raise ValueError()
    data = dict(row)
    deadline = data.pop("buyer_action_expires_at")
    if isinstance(deadline, str):
        deadline = datetime.fromisoformat(deadline)
    if deadline and deadline.replace(tzinfo=deadline.tzinfo or timezone.utc) <= datetime.now(timezone.utc):
        raise ValueError()
    exact_id = native_id(data["variant_id"]) or (
        req.product_key.startswith((FORM_PREFIX, BROWSER_PREFIX)) and links.page_id(data["handle"], data["variant_id"])
    )
    if (not re.fullmatch(r"clk_[A-Za-z0-9_-]{6,64}", data["click_id"])
            or not exact_id or data["unit_minor"] <= 0):
        raise ValueError()
    return data


_LOGIN_PATHS = re.compile(r"/(?:account|customer/account|customers?|my-account)/(?:login|sign_?in)(?:[/?#.]|$)"
                          r"|/(?:login|signin|sign-in)(?:[/?#.]|$)", re.I)


def _login_gate(location, origin) -> bool:
    """A redirect to the store's own sign-in page (same origin, or a path)."""
    if not isinstance(location, str):
        return False
    path = location[len(origin):] if location.startswith(origin + "/") else location
    return path.startswith("/") and not path.startswith("//") and bool(_LOGIN_PATHS.match(path))


class _Session:
    """One pinned origin, ephemeral jar and bounded raw responses. No HTTP client URL logging."""
    def __init__(self, transport, host):
        self.transport = transport
        self.origin = "https://" + host
        self.cookies = httpx.Cookies()

    async def read(self, path, *, fields=None, graphql=None, cart_action=False, product_page=False):
        mime = "application/json" if graphql else "text/html"
        headers = {"Accept": mime, "Accept-Encoding": "identity", "Cache-Control": "no-cache",
                   "User-Agent": "PivotaAgent/1.0"}
        if fields is not None:
            headers["Origin"] = self.origin
        request = httpx.Request("POST" if fields is not None or graphql else "GET", self.origin + path,
                                headers=headers, data=fields, json=graphql, cookies=self.cookies,
                                extensions={"timeout": httpx.Timeout(2).as_dict()})
        response = await self.transport.handle_async_request(request)
        try:
            response.request = request
            observed = int(email.utils.parsedate_to_datetime(response.headers["Date"]).timestamp())
            if (not live._fresh(observed) or response.headers.get("Age", "0") != "0"
                    or response.headers.get("Content-Encoding", "identity").lower() != "identity"):
                raise ValueError()
            self.cookies.extract_cookies(response)
            if response.status_code in (301, 302, 303, 307, 308) and _login_gate(response.headers.get("Location"),
                                                                                  self.origin):
                # The store sends a guest to its sign-in page: a real login gate.
                raise links.StoreSide("login_required")
            if cart_action and response.status_code in (302, 303):
                return response.headers["Location"], None
            if cart_action and response.status_code == 401:
                # The store's fresh answer asks for credentials on a guest cart action: its verdict. A 403 (a WAF or
                # a challenge page), a 405 (a method we chose), a 429 or a 5xx is not: nothing is recorded.
                raise links.StoreSide("guest_cart_unavailable")
            if (response.status_code != 200 or response.headers["Content-Type"].split(";")[0].strip().lower() != mime
                    or (graphql and response.headers.get("X-Shopify-API-Version") != live._VERSION)):
                raise ValueError()
            raw = bytearray()
            limit = HTML_LIMIT if product_page else 512 * 1024
            async for part in response.aiter_bytes():
                if len(raw) + len(part) > limit:
                    raise ValueError()
                raw.extend(part)
            return None, bytes(raw)
        finally:
            await response.aclose()


def _money(money, expected, currency="USD"):  # market-default-ok: the dial-off lane (#3164) is US/USD by contract; ANY_ITEM passes the purchase's own
    if (money["currencyCode"] != currency or not re.fullmatch(r"[0-9]{1,8}(?:[.][0-9]{1,2})?", money["amount"])):
        raise ValueError()
    dollars, _, cents = money["amount"].partition(".")
    if int(dollars) * 100 + int(cents.ljust(2, "0")) != expected:
        raise ValueError()


_CREATE = """mutation GuestCart($input: CartInput!) @inContext(country: US) {
  cartCreate(input: $input) {
    userErrors { code } warnings { code }
    cart {
      checkoutUrl totalQuantity buyerIdentity { countryCode }
      attribute(key: "pivota_click_id") { value }
      lines(first: 2) { nodes {
        quantity merchandise { ... on ProductVariant { id } }
        cost { amountPerQuantity { amount currencyCode } }
      } }
      cost { subtotalAmount { amount currencyCode } }
    }
  }
}"""


_CREATE_MARKET = _CREATE.replace("mutation GuestCart($input: CartInput!) @inContext(country: US) {",
                                 "mutation GuestCart($input: CartInput!, $country: CountryCode!)"
                                 " @inContext(country: $country) {")
assert "$country" in _CREATE_MARKET


async def _shopify(session, item):
    gid = "gid://shopify/ProductVariant/" + item["variant_id"]
    # Under live.ANY_ITEM a purchase in another currency is carted in the market that currency names.
    currency = item.get("currency", "USD")  # market-default-ok: the dial-off lane (#3164) is US/USD by contract; ANY_ITEM passes the purchase's own
    country = "US" if currency == "USD" else a2a_markets.market_for_currency(currency)
    variables = {"input": {"buyerIdentity": {"countryCode": country},
                           "attributes": [{"key": "pivota_click_id", "value": item["click_id"]}],
                           "lines": [{"merchandiseId": gid, "quantity": 1}]}}
    query = _CREATE
    if country != "US":
        query, variables = _CREATE_MARKET, {**variables, "country": country}
    _, raw = await session.read(f"/api/{live._VERSION}/graphql.json", graphql={"query": query, "variables": variables})
    result = json.loads(raw)
    create = result["data"]["cartCreate"]
    cart = create["cart"]
    line, = cart["lines"]["nodes"]
    if (result.get("errors") or create["userErrors"] != [] or create["warnings"] != []
            or cart["buyerIdentity"]["countryCode"] != country or cart["attribute"]["value"] != item["click_id"]
            or any(type(v) is not int or v != 1 for v in (cart["totalQuantity"], line["quantity"]))
            or line["merchandise"]["id"] != gid):
        raise ValueError()
    _money(line["cost"]["amountPerQuantity"], item["unit_minor"], currency)
    _money(cart["cost"]["subtotalAmount"], item["unit_minor"], currency)
    url = cart["checkoutUrl"]
    if not re.fullmatch(re.escape(session.origin) + r"/(?:cart/c|checkouts(?:/cn)?)/[A-Za-z0-9_-]{8,256}"
                        r"(?:[?]key=[A-Za-z0-9_-]{1,256})?", url):
        raise ValueError()
    return url


class _CartPage(HTMLParser):
    def __init__(self, raw):
        super().__init__()
        self.links = []
        self.orders = []
        self.carts = []
        self.ld = self.cart = False
        self.feed(raw.decode("utf-8"))
        self.close()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        # A password input proves nothing (a header sign-in box is on most pages): only a redirect to the store's
        # sign-in page is a login gate (`_login_gate`).
        if tag == "base" or (tag == "meta" and a.get("http-equiv", "").lower() == "refresh"):
            raise ValueError()
        if tag == "a" and "checkout" in a.get("href", "").lower():
            self.links.append(a["href"])
        if tag == "script":
            self.ld = a.get("type") == "application/ld+json"
            self.cart = a.get("type") == "application/json" and a.get("id") in {"cart", "cart-data"}

    def handle_endtag(self, tag):
        if tag == "script":
            self.ld = self.cart = False

    def handle_data(self, data):
        if self.cart:
            self.carts.append(json.loads(data, object_pairs_hook=unique_pairs))
        if self.ld:
            doc = json.loads(data, object_pairs_hook=unique_pairs)
            if isinstance(doc, dict) and doc.get("@type") == "Order":
                self.orders.append(doc)


def _matches_id(value, expected: str) -> bool:
    # Never stringify a missing value, boolean or container into a valid opaque SKU.
    return (isinstance(value, str) and value == expected) or (type(value) is int and value > 0 and str(value) == expected)


def _verify_checkout(raw, item):
    page = _CartPage(raw)
    if page.carts:
        cart, = page.carts
        line, = cart["items"]
        selectors = [line[key] for key in ("variant_id", "variantId", "sku") if key in line]
        if (page.orders or cart["currency"] != "USD" or not selectors
                or not all(_matches_id(value, item["variant_id"]) for value in selectors)
                or any(type(v) is not int or v != 1 for v in (cart["item_count"], line["quantity"]))
                or any(type(v) is not int or v != item["unit_minor"]
                       for v in (cart["items_subtotal_price"], line["final_price"]))):
            raise ValueError()
        return
    order, = page.orders
    if order.get("@context") not in ("https://schema.org", "https://schema.org/"):
        raise ValueError()
    line = order["orderedItem"]
    if isinstance(line, list):
        line, = line
    product = line["orderedItem"]
    offer = product["offers"]
    if (line["@type"] != "OrderItem" or str(line["orderQuantity"]) != "1"
            or product["@type"] != "Product" or product["sku"] != item["variant_id"]
            or offer["@type"] != "Offer" or not links._accepts_cards(offer)
            or ("sku" in offer and not _matches_id(offer["sku"], item["variant_id"]))):
        raise ValueError()
    _money({"amount": str(offer["price"]), "currencyCode": offer["priceCurrency"]}, item["unit_minor"])


async def _form(session, item):
    host = session.origin[len("https://"):]
    path, variant = item["handle"], item["variant_id"]
    if not links.product_page(path):
        raise ValueError()
    _, raw = await session.read(path, product_page=True)
    platform, name, brand, minor, sku, binding = links._page_item(raw, session.origin + path, variant)
    if (platform not in ("formget", "formpost") or not links.enabled(platform)
            or links.binding_id(platform, host, path, variant, sku, name, brand, binding) != item["store_id"]
            or item["unit_minor"] != minor or brand != item["vendor"] or item["product_id"] != variant):
        raise ValueError()
    plan = cart_forms.parse(raw, host, variant)
    if plan.method == "POST":
        location, raw = await session.read(plan.path, fields={**plan.fields, **plan.tokens}, cart_action=True)
    else:
        location, raw = await session.read(plan.path + "?" + urlencode(plan.fields), cart_action=True)
    if location and location.removeprefix(session.origin) in ("/cart", "/basket", "/cart/", "/basket/"):
        _, raw = await session.read(location.removeprefix(session.origin))
    if raw is not None:
        location, = _CartPage(raw).links
    target = location.removeprefix(session.origin)
    if target in ("/checkout", "/checkout/"):
        # Some stores mint the portable URL only on entry to checkout. Follow
        # exactly one same-origin entry GET and require a new session URL.
        location, _ = await session.read(target, cart_action=True)
        if not location:
            raise ValueError()
        target = location.removeprefix(session.origin)
    if not re.fullmatch(r"/checkouts?(?:/|[?](?:session|key|token)=)[A-Za-z0-9_-]{12,256}", target):
        raise ValueError()
    clean = _Session(session.transport, host)
    _, checkout = await clean.read(target)
    _verify_checkout(checkout, item)
    return session.origin + target


async def resolve(req: CartRequest) -> str | browser_cart.Session:
    item = await _evidence(req)
    host = req.host
    if not live._public_host(host, existing=True, dynamic=True):
        raise ValueError()
    # The purchase's own market: its currency's under live.ANY_ITEM (checked in _evidence), else the US.
    currency = item.get("currency", "USD")  # market-default-ok: the dial-off lane (#3164) is US/USD by contract; ANY_ITEM passes the purchase's own
    market = "US" if currency == "USD" else a2a_markets.market_for_currency(currency)
    if market is None:
        raise ValueError()
    await policy.require_seller(host, item["merchant_id"], brand=item["vendor"], worker=True, market=market)
    if req.product_key.startswith(BROWSER_PREFIX):
        if req.product_key != live.OTHER_PREFIX + item["store_id"] + ":" + item["product_id"]:
            raise ValueError()
        checkout = await browser_cart.open_cart(req, item)
        if await _evidence(req) != item:
            raise ValueError()
        return checkout
    if req.product_key.startswith(FORM_PREFIX):
        if (not links.enabled("formpost") or req.anchor != "https://" + host + item["handle"]
                or req.product_key != live.OTHER_PREFIX + item["store_id"] + ":" + item["product_id"]):
            raise ValueError()
        build = _form
    elif (req.product_key == live.PREFIX + item["store_id"] + ":" + item["product_id"]
          and req.product_key.startswith(SHOP_PREFIX) and os.getenv("AGENPAZ_SHOPIFY_CART_API_ENABLED") == "1"):
        build = _shopify
    else:
        raise ValueError()
    addresses = await pinned_fetch.resolve_public_addresses(host)
    refused = pinned_fetch.refused_lb_ip_digests()
    if refused:
        await asyncio.to_thread(pinned_fetch._check_digests, addresses, refused)
    async with _PinnedTransport({host: addresses}) as transport:
        url = await build(_Session(transport, host), item)
    if await _evidence(req) != item:
        raise ValueError()
    return url

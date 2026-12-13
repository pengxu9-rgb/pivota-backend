"""Does our WooCommerce checkout link put this product on the store's checkout, with a card to pay by?
An HTTP-only preflight, the WooCommerce counterpart of `services/shopify_cart_link_preflight.py`.

WHY THIS EXISTS. The A2A rail hands the buyer's VIC enabler a merchant checkout URL; its browser agent
fills that checkout with a network token. For a WooCommerce store that URL is the store's own
checkout link (WooCommerce >= 10.0, `services.outbound_links_service.build_woo_checkout_link`):

    https://{host}/checkout-link/?products={id}:{qty}&utm_source=pivota&utm_medium=agent&utm_content=clk_...

Before a store is offered on that rail we need to know, per product, that (a) the store answers the
WooCommerce Store API, (b) the product is a buyable simple product or variation, in stock, in the
buyer's currency, at the price our index holds, (c) the store has a card form to pay with, and
(d) the checkout link really lands on checkout and carries our click id there (the click id is what
`services/woocommerce_conversion_poller.py` matches the order by). This module asks exactly that and
names each failure instead of reporting a bare "no" (see `Verdict`).

THE REQUESTS, in this order, each only if the one before passed (at most 6, counting one apex<->www
hop each):

    1. GET /wp-json/wc/store/v1/products/{id}   public product read; no side effect
    2. GET /wp-json/wc/store/v1/cart            the empty guest cart: its `payment_methods` list
    3. GET /checkout-link/?products=...          NOT followed: its redirect is the answer

Read from WooCommerce trunk (2026-12-10): `StoreApi/Routes/V1/ProductsById.php` answers 404
`woocommerce_rest_product_invalid_id` for an id that is missing or not publicly viewable, and
`ProductSchema` gives `type`, `is_purchasable`, `is_in_stock`, `sold_individually`, `add_to_cart`
{minimum, maximum} and `prices` {price as a minor-unit digit string, currency_code,
currency_minor_unit}. `CartSchema` gives `payment_methods` = the ids of the gateways
`get_available_payment_gateways()` returns. `Blocks/Domain/Services/CheckoutLink.php` empties the
cart, adds the products and redirects: on success to the checkout URL with the request's query
string kept (minus products/coupon/checkout-link/session) plus, for a guest, a `session` cart-link
token; when nothing could be added, to the cart page (or the product page, when the product needs
options) with a `wc_error` query argument.

WHAT COUNTS AS LANDING (review of 2026-12-10). The redirect must name the store (https, the host or
its www sibling, port 443) in one of two plain shapes: `https://<authority>/...` with no `@` in the
authority, or `/...` not followed by `/` or `\\`. A backslash, space, control or non-ASCII character
anywhere refuses it: a browser reads `\\` as `/`, so `/\\evil.test/x` is another host to the buyer
even where urlsplit sees this store. It must also carry proof that WooCommerce's handler built it:
`products` removed and a single non-empty guest `session` token added (both since WooCommerce 10.0),
and exactly our utm_source + utm_content. A home-page or cart redirect that echoes our query is not
a landing.

PRICES ARE OUR MINOR UNITS. The Store API gives a price in the STORE's minor unit
(`currency_minor_unit`, its decimals setting); it is rescaled to the exponent in
utils.money.AGREED_MINOR_EXPONENTS (where every converter here and ISO 4217 agree) before any
comparison. A currency outside that table is refused as an input and is a CURRENCY_MISMATCH from
the store; a price that does not land on a whole minor unit is unreadable; a price of 0 is
PRODUCT_UNAVAILABLE (nothing for a card to pay).

THE ONE SIDE EFFECT is request 3: following WooCommerce's own handler it starts a guest session and
a cart holding the product on the merchant's store (no order: the redirect is not followed, so the
checkout page, which may create a draft order, is never loaded). Nothing is paid and no payment step
is touched. It is asked only after 1 and 2 passed, so a store that fails earlier gets no cart. Every
result whose checkout-link request was sent says `guest_cart_maybe_created=True`, and is retryable
only when the answer was a throttle or challenge: a 5xx, 403, timeout or reset there may already have
made a cart, and a retry would make another. A caller that CANCELS the preflight task after the cart
request (step 2 done) gets no result at all, and a cart may exist: count it as such.

Known limit: ELIGIBLE reads only the checkout link's first redirect, never where the checkout page
itself goes next; and the `session` token rule rests on reading WooCommerce's CheckoutLink.php
(10.0.0, 10.4.0, 11.3.1). If a version drops it, the result is CHECKOUT_LINK_ABSENT (fails safe).

A 200 that is not JSON labelled as JSON (a WAF or cache page, a gzip body despite
`Accept-Encoding: identity`) is BLOCKED_UNKNOWN and retryable, never "no Store API".

NEVER EXPOSE THIS TO A USER-SUPPLIED OR ANONYMOUS DOMAIN. It is for Pivota's own store list, run
from the cloud (never a laptop). A caller that could name the host could make us create carts under
our IP and click ids on any store. Every host, the apex/www sibling included, passes
`validate_merchant_domain` and `resolves_only_public` before each request.

WHAT IT CANNOT SEE, and says so: shipping (`shipping_verified` is always False: rates need an
address, and the quote/checkout proves them), and whether the checkout allows a guest
(`guest_checkout_verified` is always False: that setting is on the checkout page, which this never
loads). The first staging order proves both.

CARD PAYMENT is three-valued, as on the Shopify side. True: the list names a gateway id known to be
a card form. False: the list is non-empty and every id is one of WooCommerce core's offline gateways
(POSITIVE evidence of no card). None: anything else (an empty list, an id this module does not
know): `CARD_PAYMENT_UNVERIFIED`, never NO_CARD_PAYMENT. The ids are printed so a person can add a
newly met card gateway to `CARD_GATEWAY_IDS`. KNOWN LIMIT: read on an EMPTY cart; a plugin that
hides a gateway by cart contents or amount is not seen.

PRICE PARITY. With `expected_price_minor`, any difference from the store's unit price is
`PRICE_DRIFT`, exact in minor units, no tolerance (the same rule as the Shopify preflight). The
Store API price follows the store's "display prices" tax setting.

NOTHING THE STORE SENDS IS KEPT VERBATIM: not a body, a header, a Location (it carries the guest's
cart-link token) or an error message. A result holds codes, our own inputs, numbers, and gateway ids
that matched a strict token pattern.
"""

from __future__ import annotations

import asyncio
import enum
import json
import os
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx

from services import crawl_identity
from services.agent_card_issuance import resolves_only_public, validate_merchant_domain
from services.outbound_links_service import (
    WOO_CHECKOUT_LINK_PATH,
    WOO_CHECKOUT_LINK_UTM_SOURCE,
    build_woo_checkout_link,
)
from services.shopify_cart_link_preflight import throttle_signal
from utils.money import AGREED_MINOR_EXPONENTS, agreed_minor_exponent

STORE_API_PRODUCT_PATH = "/wp-json/wc/store/v1/products/{product_id}"
STORE_API_CART_PATH = "/wp-json/wc/store/v1/cart"
STORE_API_PRODUCTS_PATH = "/wp-json/wc/store/v1/products"
#: WordPress's REST error code for a route it does not have: the one 404 that means "no Store API here".
REST_NO_ROUTE = "rest_no_route"
#: How many products one slug lookup asks for. Only exact slug matches with no parent are kept, so this bounds
#: what a store may answer, not what we accept.
SLUG_LOOKUP_PER_PAGE = 10
REQUEST_TIMEOUT_S = 20.0
MAX_BODY_BYTES = 1024 * 1024  # a product answer carries descriptions and image lists; this bounds a hostile one
MAX_PAYMENT_METHODS = 32
SUPPORTED_PRODUCT_TYPES = frozenset({"simple", "variation"})

# Gateway ids whose checkout form takes a card number, from each plugin's own source. Not yet all
# measured live: the first staging run confirms them.
CARD_GATEWAY_IDS = frozenset({
    "woocommerce_payments",       # WooPayments (card)
    "stripe",                     # WooCommerce Stripe Gateway (card)
    "ppcp-credit-card-gateway",   # WooCommerce PayPal Payments, advanced card processing
    "square_credit_card",         # WooCommerce Square
    "braintree_credit_card",      # Braintree for WooCommerce (card)
})  # fmt: skip
# WooCommerce core's offline gateways: the only ids whose presence ALONE can prove "no card".
OFFLINE_GATEWAY_IDS = frozenset({"cod", "bacs", "cheque"})

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_TOKEN = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")  # a gateway id or a product type
_PRICE_DIGITS = re.compile(r"(?:0|[1-9][0-9]{0,14})")
_CURRENCY = re.compile(r"[A-Z]{3}")
# A product slug as WooCommerce stores ASCII ones (post_name): lower-case letters, digits and inner hyphens. A
# percent-encoded (non-ASCII) slug is not looked up: what the store stored for it cannot be told from our URL.
_SLUG = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,198}[a-z0-9])?")
_WOO_ID = re.compile(r"[1-9][0-9]{0,19}")
_READ_CHUNK_BYTES = 16 * 1024
# A Location is read only if it is plain printable ASCII with no backslash and no space: a browser
# (WHATWG URL) reads `\` as `/`, so `/\evil.test/x` or `https://evil.test\@shop/x` would be one host
# to urlsplit and another to the buyer's browser.
_LOCATION_SAFE = re.compile(r"[!-~]+")
# httpx parses a redirect's Location even when not following it, and raises this on one it cannot
# parse (the Shopify preflight's `_INVALID_LOCATION_PREFIX`).
_INVALID_LOCATION_PREFIX = "Invalid URL in location header"


class Verdict(str, enum.Enum):
    ELIGIBLE = "ELIGIBLE"
    # The inputs were refused before any request.
    INVALID_INPUT = "INVALID_INPUT"
    # No WooCommerce Store API at the root (not WooCommerce, Store API off, or plain permalinks).
    STORE_API_ABSENT = "STORE_API_ABSENT"
    # The Store API answered `woocommerce_rest_product_invalid_id`: gone, private or draft.
    PRODUCT_GONE = "PRODUCT_GONE"
    # A variable parent, grouped, external, subscription ... product: our link takes a simple
    # product or a variation id.
    PRODUCT_TYPE_UNSUPPORTED = "PRODUCT_TYPE_UNSUPPORTED"
    # Not purchasable, out of stock, or the quantity is outside what the store sells at once.
    PRODUCT_UNAVAILABLE = "PRODUCT_UNAVAILABLE"
    CURRENCY_MISMATCH = "CURRENCY_MISMATCH"
    PRICE_DRIFT = "PRICE_DRIFT"
    # Positive evidence: only offline gateways (cash on delivery, bank transfer, cheque).
    NO_CARD_PAYMENT = "NO_CARD_PAYMENT"
    # No list, an empty one, or no id known to be a card form.
    CARD_PAYMENT_UNVERIFIED = "CARD_PAYMENT_UNVERIFIED"
    # /checkout-link/ is not a WooCommerce checkout link here (WooCommerce < 10.0, or not handled).
    CHECKOUT_LINK_ABSENT = "CHECKOUT_LINK_ABSENT"
    # The store's handler could not add the product (`wc_error`), or redirected off the store.
    CHECKOUT_LINK_REFUSED = "CHECKOUT_LINK_REFUSED"
    # It redirected onward but without our click id: the order could not be matched to the click.
    CLICK_ID_DROPPED = "CLICK_ID_DROPPED"
    # A throttle, a challenge, a 401/403/5xx or an answer of an unexpected shape: cannot tell.
    BLOCKED_UNKNOWN = "BLOCKED_UNKNOWN"
    TRANSPORT_ERROR = "TRANSPORT_ERROR"


_RETRYABLE = frozenset({Verdict.BLOCKED_UNKNOWN, Verdict.TRANSPORT_ERROR})
_FIXED_STORE_REASONS = frozenset({"product_price_not_whole_minor_units"})


@dataclass(frozen=True)
class WooPreflightResult:
    shop_domain: str
    product_id: str
    verdict: Verdict
    reason: Optional[str] = None  # a short code of this module, never the store's text
    retryable: bool = False
    throttled: Optional[str] = None
    product_type: Optional[str] = None
    price_minor: Optional[int] = None
    currency: Optional[str] = None
    price_drift_minor: Optional[int] = None
    payment_method_ids: Tuple[str, ...] = ()
    card_available: Optional[bool] = None
    checkout_link_status: Optional[int] = None
    click_id_kept: Optional[bool] = None
    # True once the checkout-link request may have reached the store: a guest cart may exist there.
    # A caller that retries such a result makes another cart.
    guest_cart_maybe_created: bool = False
    requests: int = 0
    shipping_verified: bool = False
    guest_checkout_verified: bool = False

    @property
    def eligible(self) -> bool:
        return self.verdict is Verdict.ELIGIBLE


# ── parsing (pure, never raises) ─────────────────────────────────────────────────────────────


def _load(body: Any) -> Any:
    if not isinstance(body, (bytes, bytearray)):
        return None
    try:
        return json.loads(bytes(body))
    except (ValueError, RecursionError):
        return None


def read_product(doc: Any, product_id: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """The facts of a Store API product answer, or (None, reason) when it is not that shape."""
    try:
        if not isinstance(doc, dict):
            return None, "product_not_an_object"
        if doc.get("id") != int(product_id) or isinstance(doc.get("id"), bool):
            return None, "product_id_mismatch"
        kind = doc.get("type")
        purchasable, in_stock = doc.get("is_purchasable"), doc.get("is_in_stock")
        prices = doc.get("prices")
        if not isinstance(kind, str) or not isinstance(purchasable, bool) or not isinstance(in_stock, bool):
            return None, "product_shape_unexpected"
        if not isinstance(prices, dict):
            return None, "product_prices_missing"
        price, currency, unit = prices.get("price"), prices.get("currency_code"), prices.get("currency_minor_unit")
        if not isinstance(price, str) or not _PRICE_DIGITS.fullmatch(price):
            return None, "product_price_unreadable"
        if not isinstance(currency, str) or not _CURRENCY.fullmatch(currency):
            return None, "product_currency_unreadable"
        if isinstance(unit, bool) or not isinstance(unit, int) or not 0 <= unit <= 4:
            return None, "product_minor_unit_unreadable"
        price_minor: Optional[int] = None
        if agreed_minor_exponent(currency) is not None:  # any other currency fails the currency check
            price_minor = to_iso_minor(int(price), unit, currency)
            if price_minor is None:
                return None, "product_price_not_whole_minor_units"
        limits = doc.get("add_to_cart") if isinstance(doc.get("add_to_cart"), dict) else {}
        minimum, maximum = limits.get("minimum"), limits.get("maximum")
        return {
            "type": kind if _TOKEN.fullmatch(kind) else "other",
            "purchasable": purchasable,
            "in_stock": in_stock,
            "sold_individually": doc.get("sold_individually") is True,
            "minimum": minimum if isinstance(minimum, int) and not isinstance(minimum, bool) else None,
            "maximum": maximum if isinstance(maximum, int) and not isinstance(maximum, bool) else None,
            "price_minor": price_minor,
            "currency": currency,
        }, None
    except Exception:  # noqa: BLE001 - a parser here never raises
        return None, "product_unparseable"


def to_iso_minor(store_price: int, store_unit: int, currency: str) -> Optional[int]:
    """A Store API price, given in the STORE's minor unit (its decimals setting), in our minor units
    (utils.money.AGREED_MINOR_EXPONENTS, which match ISO 4217). A USD store set to 0 decimals answers
    "22" for $22.00 = 2200; one set to 3 answers "20750" for $20.75 = 2075. A price that does not
    land on a whole minor unit, or a currency outside the table, is None, never rounded or guessed."""
    exponent = agreed_minor_exponent(currency)
    if exponent is None:
        return None
    if store_unit <= exponent:
        return store_price * 10 ** (exponent - store_unit)
    step = 10 ** (store_unit - exponent)
    return store_price // step if store_price % step == 0 else None


def read_payment_methods(doc: Any) -> Tuple[Optional[Tuple[str, ...]], Optional[str]]:
    """The gateway ids of a Store API cart answer, or (None, reason)."""
    try:
        methods = doc.get("payment_methods") if isinstance(doc, dict) else None
        if not isinstance(methods, list):
            return None, "cart_payment_methods_missing"
        if len(methods) > MAX_PAYMENT_METHODS:
            return None, "cart_payment_methods_too_many"
        if not all(isinstance(m, str) and _TOKEN.fullmatch(m) for m in methods):
            return None, "cart_payment_method_unexpected"
        return tuple(methods), None
    except Exception:  # noqa: BLE001
        return None, "cart_unparseable"


def card_available(method_ids: Tuple[str, ...]) -> Optional[bool]:
    """True: a known card gateway is offered. False: ONLY core offline gateways (positive evidence).
    None: anything else, an empty list included."""
    if any(m in CARD_GATEWAY_IDS for m in method_ids):
        return True
    if method_ids and all(m in OFFLINE_GATEWAY_IDS for m in method_ids):
        return False
    return None


def location_target(base_url: str, location: Any) -> Tuple[Optional[Any], Optional[str]]:
    """The URL a redirect's Location names, as (split URL, None), or (None, reason) when it is not one
    this module will read. Only two shapes are read: `https://<authority>/...` with no `@` in the
    authority, and a path `/...` whose second character is not `/` or `\\`. Anything else (a scheme-
    relative `//host`, `https:host/x`, another scheme, a backslash, a space, a control or non-ASCII
    character, an unparseable port) is refused, because a browser may read it as another host."""
    if not isinstance(location, str) or not _LOCATION_SAFE.fullmatch(location) or "\\" in location:
        return None, "redirect_unreadable"
    if location.startswith("https://"):
        authority = re.split(r"[/?#]", location[len("https://"):], maxsplit=1)[0]
        if not authority or "@" in authority:
            return None, "redirect_unreadable"
    elif not (location.startswith("/") and location[1:2] not in ("/", "\\")):
        return None, "redirect_unreadable"
    try:
        target = urlsplit(urljoin(base_url, location))
        target.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        return None, "redirect_unreadable"
    return target, None


def classify_checkout_link_redirect(
    host: str, location: str, click_id: str
) -> Tuple[Verdict, str, Optional[bool]]:
    """What a checkout link's redirect says: (verdict, reason, click id kept). Never raises; the
    Location itself is never returned.

    ELIGIBLE needs proof that WooCommerce's own handler built this Location (CheckoutLink.php, 10.0
    through trunk): the request's `products` argument REMOVED, and the guest `session` cart token
    ADDED. A redirect to the home page, the cart, or another path that merely echoes our query
    carries neither."""
    try:
        target, why = location_target(f"https://{host}{WOO_CHECKOUT_LINK_PATH}", location)
        if target is None:
            return Verdict.CHECKOUT_LINK_REFUSED, why or "redirect_unreadable", None
        target_host = (target.hostname or "").lower()
        target_host = target_host[:-1] if target_host.endswith(".") else target_host  # one root dot only
        if target.scheme != "https" or target_host not in _family(host) or target.port not in (None, 443):
            return Verdict.CHECKOUT_LINK_REFUSED, "redirect_off_store", None
        query = parse_qs(target.query, keep_blank_values=True)
        if "wc_error" in query:
            return Verdict.CHECKOUT_LINK_REFUSED, "store_refused_product", None
        if target.path.rstrip("/").endswith(WOO_CHECKOUT_LINK_PATH.rstrip("/")) or "products" in query:
            return Verdict.CHECKOUT_LINK_ABSENT, "redirect_not_from_handler", None
        session = query.get("session")
        if not (isinstance(session, list) and len(session) == 1 and session[0]):
            return Verdict.CHECKOUT_LINK_ABSENT, "redirect_without_session_token", None
        kept = query.get("utm_content") == [click_id] and query.get("utm_source") == [WOO_CHECKOUT_LINK_UTM_SOURCE]
        if not kept:
            return Verdict.CLICK_ID_DROPPED, "redirect_without_click_id", False
        return Verdict.ELIGIBLE, "lands_with_click_id", True
    except Exception:  # noqa: BLE001 - never raises
        return Verdict.CHECKOUT_LINK_REFUSED, "redirect_unreadable", None


def _family(host: str) -> Tuple[str, str]:
    """The host and its apex/www sibling: one registrable domain, no suffix list needed."""
    return (host, host[4:]) if host.startswith("www.") else (host, f"www.{host}")


# ── fetching ─────────────────────────────────────────────────────────────────────────────────


class _Answer:
    __slots__ = ("status", "location", "body", "throttled", "too_large", "bad_location", "not_json")

    def __init__(self, status: int, location: Optional[str], body: Optional[bytes], throttled: Optional[str],
                 too_large: bool = False, bad_location: bool = False, not_json: bool = False):
        self.status, self.location, self.body, self.throttled = status, location, body, throttled
        self.too_large, self.bad_location, self.not_json = too_large, bad_location, not_json


class _Refused(Exception):
    """A host failed a guard: never requested."""


def _default_resolver(host: str) -> bool:
    return resolves_only_public(host) is True


def _own_client_transport() -> dict:
    """Signed (Web Bot Auth, declared PivotaAgent UA) when this process signs; else `{}`. The process
    HTTPS proxy is honoured explicitly, because passing a transport switches off httpx's own
    environment-proxy lookup (the Shopify preflight's rule)."""
    if crawl_identity.status() != "signed":
        return {}
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or None
    return crawl_identity.transport_kwargs(httpx.AsyncHTTPTransport(proxy=proxy))


class _Fetcher:
    def __init__(self, client: httpx.AsyncClient, resolver: Callable[[str], Any], timeout: float) -> None:
        self.client, self.resolver, self.timeout = client, resolver, timeout
        self.requests = 0
        self.cart_step = False  # set just before the checkout-link request is sent

    async def _guarded_get(self, host: str, path_and_query: str, *, json_body: bool) -> _Answer:
        if validate_merchant_domain(host) != host:
            raise _Refused("invalid_host")
        if await asyncio.wait_for(asyncio.to_thread(self.resolver, host), self.timeout) is not True:
            raise _Refused("host_not_public")
        self.client.cookies.clear()  # no cookie is ever sent: every request is a fresh guest
        if path_and_query.startswith(WOO_CHECKOUT_LINK_PATH):
            self.cart_step = True  # from here on a guest cart may exist on the store
        headers = {"User-Agent": crawl_identity.DECLARED_USER_AGENT, "Accept-Encoding": "identity",
                   "Accept": "application/json" if json_body else "text/html,*/*;q=0.8"}
        self.requests += 1
        url = f"https://{host}{path_and_query}"
        try:
            return await self._read(url, headers, json_body)
        except httpx.RemoteProtocolError as exc:
            if not str(exc).startswith(_INVALID_LOCATION_PREFIX):
                raise
            return _Answer(302, None, None, None, bad_location=True)
        except httpx.InvalidURL:
            # Our own URL is built from a validated host and a constant path, so this is the
            # redirect's Location (e.g. `https:evil.test/x`), which httpx parses even unfollowed.
            return _Answer(302, None, None, None, bad_location=True)

    async def _read(self, url: str, headers: Dict[str, str], json_body: bool) -> _Answer:
        async with self.client.stream("GET", url, headers=headers, follow_redirects=False) as response:
            status = response.status_code
            throttled = throttle_signal(status, response.headers)
            if status in _REDIRECT_STATUSES:
                return _Answer(status, response.headers.get("location") or "", None, throttled)
            # A JSON body is read on a 200 and on a 404 (where the Store API names a missing product).
            if status not in (200, 404) or not json_body:
                return _Answer(status, None, None, throttled)
            # Accept-Encoding is identity; an encoded body, or JSON that is not labelled as JSON (a WAF
            # or cache page served with 200), is never read as the store's answer.
            encoding = (response.headers.get("content-encoding") or "").strip().lower()
            labelled = "json" in (response.headers.get("content-type") or "").lower()
            if encoding not in ("", "identity") or (status == 200 and not labelled):
                return _Answer(status, None, None, throttled, not_json=True)
            body = bytearray()
            async for chunk in response.aiter_raw(_READ_CHUNK_BYTES):
                body += chunk
                if len(body) > MAX_BODY_BYTES:
                    return _Answer(status, None, None, throttled, too_large=True)
            if bytes(body[:2]) == b"\x1f\x8b":  # gzip despite identity
                return _Answer(status, None, None, throttled, not_json=True)
            return _Answer(status, None, bytes(body), throttled)

    async def get(self, host: str, path_and_query: str, *, json_body: bool) -> Tuple[_Answer, str]:
        """One GET, plus at most ONE hop to the apex/www sibling for the SAME path and query.
        Returns the answer and the host that gave it."""
        answer = await asyncio.wait_for(self._guarded_get(host, path_and_query, json_body=json_body), self.timeout)
        if answer.status in _REDIRECT_STATUSES and answer.throttled is None and not answer.bad_location:
            target, _ = location_target(f"https://{host}{path_and_query}", answer.location)
            if target is None:
                return answer, host
            sibling = _family(host)[1]
            same_request = (target.path + (f"?{target.query}" if target.query else "")) == path_and_query
            if target.scheme == "https" and (target.hostname or "").lower() == sibling and target.port in (None, 443) and same_request:
                hop = await asyncio.wait_for(self._guarded_get(sibling, path_and_query, json_body=json_body), self.timeout)
                return hop, sibling
        return answer, host


# ── the preflight ────────────────────────────────────────────────────────────────────────────


def _input_refusal(shop_domain: Any, product_id: Any, click_id: Any, quantity: Any,
                   expected_currency: Any, expected_price_minor: Any) -> Optional[str]:
    if not isinstance(shop_domain, str) or validate_merchant_domain(shop_domain) != shop_domain:
        return "shop_domain"
    for value in (product_id, click_id):
        if isinstance(value, str) and value != value.strip():
            return "link_inputs"
    if build_woo_checkout_link(shop_domain=shop_domain, product_id=product_id, click_id=click_id, quantity=quantity) is None:
        return "link_inputs"
    if not isinstance(expected_currency, str) or not _CURRENCY.fullmatch(expected_currency):
        return "expected_currency"
    if expected_currency not in AGREED_MINOR_EXPONENTS:
        return "expected_currency_unsupported"
    if expected_price_minor is not None and (
        isinstance(expected_price_minor, bool) or not isinstance(expected_price_minor, int) or expected_price_minor < 0
    ):
        return "expected_price_minor"
    return None


async def preflight(
    *,
    shop_domain: str,
    product_id: str,
    click_id: str,
    expected_currency: str,
    expected_price_minor: Optional[int] = None,
    quantity: int = 1,
    client: Optional[httpx.AsyncClient] = None,
    resolver: Optional[Callable[[str], Any]] = None,
    timeout: float = REQUEST_TIMEOUT_S,
) -> WooPreflightResult:
    """Run the three checks on one product of one store. Never raises. `shop_domain` must already be
    a bare lowercase hostname from our own list; `client` and `resolver` are test seams."""
    pid = product_id if isinstance(product_id, str) else ""
    base = {"shop_domain": shop_domain if isinstance(shop_domain, str) else "", "product_id": pid}
    refusal = _input_refusal(shop_domain, product_id, click_id, quantity, expected_currency, expected_price_minor)
    if refusal:
        return WooPreflightResult(verdict=Verdict.INVALID_INPUT, reason=refusal, **base)
    own = client is None
    http = client or httpx.AsyncClient(timeout=timeout, follow_redirects=False, **_own_client_transport())
    fetch = _Fetcher(http, resolver or _default_resolver, timeout)
    try:
        facts = await _run(fetch, shop_domain, pid, click_id, quantity, expected_currency, expected_price_minor)
    except _Refused as exc:
        facts = {"verdict": Verdict.BLOCKED_UNKNOWN, "reason": str(exc)}
    except (asyncio.TimeoutError, httpx.TimeoutException):
        facts = {"verdict": Verdict.TRANSPORT_ERROR, "reason": "timeout"}
    except httpx.HTTPError as exc:
        facts = {"verdict": Verdict.TRANSPORT_ERROR, "reason": type(exc).__name__}
    except Exception:  # noqa: BLE001 - one store's failure is a result, never a raise
        facts = {"verdict": Verdict.TRANSPORT_ERROR, "reason": "preflight_failed"}
    finally:
        if own:
            await http.aclose()
        else:
            http.cookies.clear()  # a caller's client leaves with no cookie a store set
    verdict = facts.pop("verdict")
    # A store setting, not a passing state: a price below a whole minor unit stays so until the store changes.
    retryable = verdict in _RETRYABLE and facts.get("reason") not in _FIXED_STORE_REASONS
    if fetch.cart_step:
        facts["guest_cart_maybe_created"] = True
        # Once the checkout-link request was sent a cart may exist; a retry would make another. Only
        # a throttle or challenge answer (the store refused before its handler ran) stays retryable.
        retryable = retryable and bool(facts.get("throttled"))
        if verdict is Verdict.TRANSPORT_ERROR:
            facts["reason"] = f"checkout_link_{facts.get('reason')}"
    return WooPreflightResult(verdict=verdict, retryable=retryable, requests=fetch.requests, **base, **facts)


def _unreadable(answer: _Answer, stage: str) -> Dict[str, Any]:
    """A non-answer: throttled, challenged, refused or broken. Retryable, never a fact about the store."""
    if answer.throttled:
        return {"verdict": Verdict.BLOCKED_UNKNOWN, "reason": f"{stage}_throttled", "throttled": answer.throttled}
    if answer.bad_location:
        return {"verdict": Verdict.BLOCKED_UNKNOWN, "reason": f"{stage}_redirect_unreadable"}
    if answer.too_large:
        return {"verdict": Verdict.BLOCKED_UNKNOWN, "reason": f"{stage}_too_large"}
    if answer.not_json:
        return {"verdict": Verdict.BLOCKED_UNKNOWN, "reason": f"{stage}_not_json"}
    return {"verdict": Verdict.BLOCKED_UNKNOWN, "reason": f"{stage}_status_{answer.status}"}


async def _run(fetch: _Fetcher, host: str, pid: str, click_id: str, quantity: int,
               currency: str, expected_price_minor: Optional[int]) -> Dict[str, Any]:
    # 1. The product.
    answer, _ = await fetch.get(host, STORE_API_PRODUCT_PATH.format(product_id=pid), json_body=True)
    if answer.throttled:
        return _unreadable(answer, "product")
    if answer.too_large:
        return {"verdict": Verdict.BLOCKED_UNKNOWN, "reason": "product_too_large"}
    if answer.not_json:  # an encoded 404 is unreadable too, never "no Store API"
        return {"verdict": Verdict.BLOCKED_UNKNOWN, "reason": f"product_{answer.status}_not_json"}
    doc = _load(answer.body)
    if answer.status == 404:
        if isinstance(doc, dict) and doc.get("code") == "woocommerce_rest_product_invalid_id":
            return {"verdict": Verdict.PRODUCT_GONE, "reason": "product_invalid_id"}
        # ONLY WordPress's own JSON 404 for an unknown route says the Store API is not there (review of the proof
        # job, item 4): a CDN or maintenance page's 404 is the store not answering, never a fact about it.
        if isinstance(doc, dict) and doc.get("code") == REST_NO_ROUTE:
            return {"verdict": Verdict.STORE_API_ABSENT, "reason": "product_route_404"}
        return {"verdict": Verdict.BLOCKED_UNKNOWN, "reason": "product_404_unrecognised"}
    if answer.status == 200 and doc is None:
        return {"verdict": Verdict.BLOCKED_UNKNOWN, "reason": "product_200_unparseable"}
    if answer.status != 200:
        return _unreadable(answer, "product")
    product, why = read_product(doc, pid)
    if product is None:
        return {"verdict": Verdict.BLOCKED_UNKNOWN, "reason": why}
    out: Dict[str, Any] = {"product_type": product["type"], "price_minor": product["price_minor"], "currency": product["currency"]}
    if product["type"] not in SUPPORTED_PRODUCT_TYPES:
        return {**out, "verdict": Verdict.PRODUCT_TYPE_UNSUPPORTED, "reason": "product_type"}
    if not product["purchasable"]:
        return {**out, "verdict": Verdict.PRODUCT_UNAVAILABLE, "reason": "not_purchasable"}
    if not product["in_stock"]:
        return {**out, "verdict": Verdict.PRODUCT_UNAVAILABLE, "reason": "out_of_stock"}
    too_many = (product["sold_individually"] and quantity > 1) or (product["maximum"] is not None and 0 < product["maximum"] < quantity)
    if too_many or (product["minimum"] is not None and quantity < product["minimum"]):
        return {**out, "verdict": Verdict.PRODUCT_UNAVAILABLE, "reason": "quantity_out_of_bounds"}
    if product["currency"] != currency:
        return {**out, "verdict": Verdict.CURRENCY_MISMATCH, "reason": "currency"}
    if product["price_minor"] == 0:  # nothing for a card to pay: free or a price-on-request listing
        return {**out, "verdict": Verdict.PRODUCT_UNAVAILABLE, "reason": "price_zero"}
    if expected_price_minor is not None and product["price_minor"] != expected_price_minor:
        return {**out, "verdict": Verdict.PRICE_DRIFT, "reason": "price",
                "price_drift_minor": product["price_minor"] - expected_price_minor}

    # 2. The payment methods, on the empty guest cart.
    answer, _ = await fetch.get(host, STORE_API_CART_PATH, json_body=True)
    if answer.status != 200 or answer.throttled or answer.too_large or answer.not_json:
        return {**out, **_unreadable(answer, "cart")}
    methods, why = read_payment_methods(_load(answer.body))
    if methods is None:
        return {**out, "verdict": Verdict.BLOCKED_UNKNOWN, "reason": why}
    out.update(payment_method_ids=methods, card_available=card_available(methods))
    if out["card_available"] is False:
        return {**out, "verdict": Verdict.NO_CARD_PAYMENT, "reason": "offline_gateways_only"}
    if out["card_available"] is None:
        return {**out, "verdict": Verdict.CARD_PAYMENT_UNVERIFIED, "reason": "no_known_card_gateway"}

    # 3. The checkout link (its one side effect: a guest cart). Never followed past the redirect.
    link = build_woo_checkout_link(shop_domain=host, product_id=pid, click_id=click_id, quantity=quantity)
    parts = urlsplit(link or "")
    answer, answered_by = await fetch.get(host, f"{parts.path}?{parts.query}", json_body=False)
    out["checkout_link_status"] = answer.status
    if answer.throttled:
        return {**out, **_unreadable(answer, "checkout_link")}
    if answer.status in (404, 410, 200):
        return {**out, "verdict": Verdict.CHECKOUT_LINK_ABSENT, "reason": f"checkout_link_status_{answer.status}"}
    if answer.status not in _REDIRECT_STATUSES:
        return {**out, **_unreadable(answer, "checkout_link")}
    if answer.bad_location:
        return {**out, "verdict": Verdict.CHECKOUT_LINK_REFUSED, "reason": "redirect_unreadable"}
    verdict, reason, kept = classify_checkout_link_redirect(answered_by, answer.location or "", click_id)
    return {**out, "verdict": verdict, "reason": reason, "click_id_kept": kept}


# ── the product id, from the page's slug ─────────────────────────────────────────────────────


class LookupVerdict(str, enum.Enum):
    FOUND = "FOUND"
    INVALID_INPUT = "INVALID_INPUT"
    # No published product (and no variation of a published one) has this slug.
    NOT_FOUND = "NOT_FOUND"
    # More than one parent product answers to it (a store should not allow it; we never pick one).
    AMBIGUOUS = "AMBIGUOUS"
    STORE_API_ABSENT = "STORE_API_ABSENT"
    BLOCKED_UNKNOWN = "BLOCKED_UNKNOWN"
    TRANSPORT_ERROR = "TRANSPORT_ERROR"


_LOOKUP_RETRYABLE = frozenset({LookupVerdict.BLOCKED_UNKNOWN, LookupVerdict.TRANSPORT_ERROR})


@dataclass(frozen=True)
class WooSlugLookup:
    shop_domain: str
    slug: str
    verdict: LookupVerdict
    product_id: Optional[str] = None  # a parent product's id (never a variation's), only when FOUND
    product_type: Optional[str] = None
    reason: Optional[str] = None
    retryable: bool = False
    throttled: Optional[str] = None
    requests: int = 0


def slug_from_product_url(url: Any) -> Optional[str]:
    """The last non-empty path segment of a product page URL (WooCommerce's product permalink ends in the
    product's slug, whatever its base: /product/x/, /shop/x/, /x/), when it is a plain ASCII slug. None
    otherwise: a query or fragment is ignored, and nothing is lower-cased or decoded for the caller."""
    if not isinstance(url, str):
        return None
    try:
        path = urlsplit(url).path
    except ValueError:
        return None
    segments = [part for part in path.split("/") if part]
    if not segments or not _SLUG.fullmatch(segments[-1]):
        return None
    return segments[-1]


def _lookup_answer(answer: _Answer, slug: str) -> Dict[str, Any]:
    if answer.throttled:
        return {"verdict": LookupVerdict.BLOCKED_UNKNOWN, "reason": "products_throttled", "throttled": answer.throttled}
    if answer.too_large:
        return {"verdict": LookupVerdict.BLOCKED_UNKNOWN, "reason": "products_too_large"}
    if answer.not_json:
        return {"verdict": LookupVerdict.BLOCKED_UNKNOWN, "reason": f"products_{answer.status}_not_json"}
    if answer.status == 404:
        doc = _load(answer.body)
        if isinstance(doc, dict) and doc.get("code") == REST_NO_ROUTE:
            return {"verdict": LookupVerdict.STORE_API_ABSENT, "reason": "products_route_404"}
        return {"verdict": LookupVerdict.BLOCKED_UNKNOWN, "reason": "products_404_unrecognised"}
    if answer.status != 200:
        return {"verdict": LookupVerdict.BLOCKED_UNKNOWN, "reason": f"products_status_{answer.status}"}
    doc = _load(answer.body)
    if not isinstance(doc, list):
        return {"verdict": LookupVerdict.BLOCKED_UNKNOWN, "reason": "products_not_a_list"}
    found = []
    for item in doc:
        if not isinstance(item, dict) or item.get("slug") != slug:
            continue
        parent = item.get("parent")
        if isinstance(parent, bool) or not isinstance(parent, int):
            return {"verdict": LookupVerdict.BLOCKED_UNKNOWN, "reason": "products_parent_unreadable"}
        if parent != 0:
            continue  # a variation sharing the slug: never the product page's own id
        pid, ptype = item.get("id"), item.get("type")
        if isinstance(pid, bool) or not isinstance(pid, int) or not _WOO_ID.fullmatch(str(pid)):
            return {"verdict": LookupVerdict.BLOCKED_UNKNOWN, "reason": "products_id_unreadable"}
        if not isinstance(ptype, str) or not _TOKEN.fullmatch(ptype):
            return {"verdict": LookupVerdict.BLOCKED_UNKNOWN, "reason": "products_type_unreadable"}
        found.append((str(pid), ptype))
    if not found:
        return {"verdict": LookupVerdict.NOT_FOUND, "reason": "no_product_with_this_slug"}
    if len(set(found)) > 1:
        return {"verdict": LookupVerdict.AMBIGUOUS, "reason": "several_products_with_this_slug"}
    return {"verdict": LookupVerdict.FOUND, "product_id": found[0][0], "product_type": found[0][1]}


async def lookup_product_id(
    *,
    shop_domain: str,
    slug: str,
    client: Optional[httpx.AsyncClient] = None,
    resolver: Optional[Callable[[str], Any]] = None,
    timeout: float = REQUEST_TIMEOUT_S,
) -> WooSlugLookup:
    """The id and type of the ONE published parent product whose slug is `slug`, read from the Store API's
    product list (`?slug=` is an exact match on post_name; trunk's ProductQuery, read 2026-12-10). One GET (plus
    at most one apex/www hop), the same guarded fetcher as the preflight: our own host list only, no cookie,
    a capped JSON body. NO side effect. Never raises."""
    base = {"shop_domain": shop_domain if isinstance(shop_domain, str) else "", "slug": slug if isinstance(slug, str) else ""}
    if not isinstance(shop_domain, str) or validate_merchant_domain(shop_domain) != shop_domain:
        return WooSlugLookup(verdict=LookupVerdict.INVALID_INPUT, reason="shop_domain", **base)
    if not isinstance(slug, str) or not _SLUG.fullmatch(slug):
        return WooSlugLookup(verdict=LookupVerdict.INVALID_INPUT, reason="slug", **base)
    own = client is None
    http = client or httpx.AsyncClient(timeout=timeout, follow_redirects=False, **_own_client_transport())
    fetch = _Fetcher(http, resolver or _default_resolver, timeout)
    try:
        answer, _ = await fetch.get(
            shop_domain, f"{STORE_API_PRODUCTS_PATH}?slug={slug}&per_page={SLUG_LOOKUP_PER_PAGE}", json_body=True)
        facts = _lookup_answer(answer, slug)
    except _Refused as exc:
        facts = {"verdict": LookupVerdict.BLOCKED_UNKNOWN, "reason": str(exc)}
    except (asyncio.TimeoutError, httpx.TimeoutException):
        facts = {"verdict": LookupVerdict.TRANSPORT_ERROR, "reason": "timeout"}
    except httpx.HTTPError as exc:
        facts = {"verdict": LookupVerdict.TRANSPORT_ERROR, "reason": type(exc).__name__}
    except Exception:  # noqa: BLE001 - one store's failure is a result, never a raise
        facts = {"verdict": LookupVerdict.TRANSPORT_ERROR, "reason": "lookup_failed"}
    finally:
        if own:
            await http.aclose()
        else:
            http.cookies.clear()
    verdict = facts.pop("verdict")
    return WooSlugLookup(verdict=verdict, retryable=verdict in _LOOKUP_RETRYABLE, requests=fetch.requests, **base, **facts)

"""A WooCommerce store's own landed total for one product, one quantity and one shipping address, read
from its Store API guest cart. A MEASUREMENT (the live total check's P0, probe A): it places no order,
sends no payment data and never loads the checkout page.

WHY. The A2A rail today asks the buyer to approve a guess (our price + a tax and a shipping allowance,
`a2a_rail_worker.checkout_ceiling`). The live total check replaces the guess with the store's own
total. Before anything is built on that, P0 measures on real stores whether the total can be read,
whether its parts add up, and in which fields. This module is the WooCommerce reader for that run
(jobs/live_total_p0_measure.py). It records what the store answered; judging it is the scorer's job.

THE REQUESTS, one guest session per quote, each only if the one before answered 200/201:

    1. GET  /wp-json/wc/store/v1/cart                       the session: `Nonce`, `Cart-Token` headers
    2. POST /wp-json/wc/store/v1/cart/add-item              {"id": <product>, "quantity": <n>}
    3. POST /wp-json/wc/store/v1/cart/update-customer       {"shipping_address": {...}} (no name/email/phone)
    4. POST /wp-json/wc/store/v1/cart/select-shipping-rate  the cheapest rate of each package (if any)
    5. GET  /wp-json/wc/store/v1/cart                       the reading

Read from WooCommerce trunk (StoreApi, 2026-12-11): every cart response carries `Nonce` (and, where
the session allows updates, `Cart-Token`); a write with a valid `Cart-Token` skips the nonce check, a
missing nonce is 401 `woocommerce_rest_missing_nonce`, a bad one 403. Both are sent back when given.
The guest session's cookie is kept for this quote only (a fresh client per quote): without a
`Cart-Token` the nonce is tied to it. `totals` (CartSchema) are strings in the store's minor unit;
`total_shipping` is null until shipping is calculated. Cart routes do not create draft orders ("Cart
routes no longer synchronize draft orders"); only POST /checkout runs `process_order`.

NEVER AN ORDER. The only paths this module can send are the four above (`_ALLOWED`); any other path,
`/checkout` above all, is refused before any I/O (`StoreApiPathRefused`). There is no code path that
builds a checkout request.

THE SIDE EFFECT: a guest cart holding the product, with a shipping address, on the store. It expires
on the store's own schedule. `cart_created` says whether step 2 was sent.

WHAT IS SENT. The address is the run's test address (never a buyer's): country, state, postcode, city,
and `address_1` only when given. Name, company, phone and email are sent as empty strings (WooCommerce
requires the keys, not values, on a cart update) and never filled.

WHAT IS RETURNED. Numbers, codes, field names, and the rates' display names and ids (the operator reads
them to compare with the page). Never a header value, a cookie, the address, or the store's free text
beyond a rate name (bounded).

NEVER EXPOSE THIS TO A USER-SUPPLIED OR ANONYMOUS DOMAIN: it makes carts under our egress IP. It runs
from the cloud on Pivota's own store list. Every host passes `validate_merchant_domain` and
`resolves_only_public` before each request.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import httpx

from services import crawl_identity
from services.agent_card_issuance import resolves_only_public, validate_merchant_domain
from services.shopify_cart_link_preflight import throttle_signal
from utils.money import agreed_minor_exponent

CART_PATH = "/wp-json/wc/store/v1/cart"
ADD_ITEM_PATH = "/wp-json/wc/store/v1/cart/add-item"
UPDATE_CUSTOMER_PATH = "/wp-json/wc/store/v1/cart/update-customer"
SELECT_RATE_PATH = "/wp-json/wc/store/v1/cart/select-shipping-rate"
#: (method, path) pairs this module may send. Nothing else, ever: no checkout, no order.
_ALLOWED = frozenset({
    ("GET", CART_PATH),
    ("POST", ADD_ITEM_PATH),
    ("POST", UPDATE_CUSTOMER_PATH),
    ("POST", SELECT_RATE_PATH),
})  # fmt: skip

REQUEST_TIMEOUT_S = 20.0
MAX_BODY_BYTES = 1024 * 1024
MAX_QUANTITY = 10
MAX_PACKAGES = 4
MAX_RATES = 32
_READ_CHUNK_BYTES = 16 * 1024
_OK = frozenset({200, 201})
_DIGITS = re.compile(r"-?(?:0|[1-9][0-9]{0,14})")
_CURRENCY = re.compile(r"[A-Z]{3}")
_PRODUCT_ID = re.compile(r"[1-9][0-9]{0,18}")
_CODE = re.compile(r"[a-z0-9][a-z0-9_]{0,79}")
_COUNTRY = re.compile(r"[A-Z]{2}")
_ADDRESS_KEYS = ("first_name", "last_name", "company", "address_1", "address_2", "city", "state",
                 "postcode", "country", "phone")
#: The totals keys CartSchema documents; each is read as the store's minor-unit digit string.
TOTAL_KEYS = ("total_items", "total_items_tax", "total_fees", "total_fees_tax", "total_discount",
              "total_discount_tax", "total_shipping", "total_shipping_tax", "total_price", "total_tax")
_MAX_NAME = 80


class StoreApiPathRefused(RuntimeError):
    """A request this module is not allowed to send. Raised before any I/O."""


@dataclass
class WooCartQuote:
    """What the store answered. `code` is None when every step answered and the reading parsed."""

    host: str
    product_id: str
    quantity: int
    code: Optional[str] = None  # why the quote stopped, e.g. "add_item_http_400", "throttled"
    stage: str = "start"  # the last step sent: session, add_item, update_customer, select_rate, read
    requests: int = 0
    cart_created: bool = False
    nonce_given: Optional[bool] = None
    cart_token_given: Optional[bool] = None
    store_errors: List[str] = field(default_factory=list)  # Store API error codes met (pattern-checked)
    currency: Optional[str] = None
    store_minor_unit: Optional[int] = None
    totals_store: Dict[str, Optional[int]] = field(default_factory=dict)  # store minor units, as answered
    totals_minor: Dict[str, Optional[int]] = field(default_factory=dict)  # our minor units (AGREED table)
    sum_identity: Optional[bool] = None
    needs_shipping: Optional[bool] = None
    has_calculated_shipping: Optional[bool] = None
    packages: List[Dict[str, Any]] = field(default_factory=list)
    selected: List[Dict[str, Any]] = field(default_factory=list)
    item_lines: List[Dict[str, Any]] = field(default_factory=list)
    fees: int = 0
    coupons: int = 0
    payment_methods: List[str] = field(default_factory=list)

    def as_line(self) -> Dict[str, Any]:
        return {k: v for k, v in self.__dict__.items()}


# ── pure readers ─────────────────────────────────────────────────────────────────────────────


def to_minor(store_amount: int, store_unit: int, currency: str) -> Optional[int]:
    """A store minor-unit amount in OUR minor units (utils.money.AGREED_MINOR_EXPONENTS). None when it
    does not land on a whole minor unit or the currency is not in the agreed table: never rounded."""
    exponent = agreed_minor_exponent(currency)
    if exponent is None:
        return None
    if store_unit <= exponent:
        return store_amount * 10 ** (exponent - store_unit)
    step = 10 ** (store_unit - exponent)
    return store_amount // step if store_amount % step == 0 else None


def _amount(value: Any) -> Optional[int]:
    """A minor-unit digit string as an int; null and anything else is None."""
    if isinstance(value, str) and _DIGITS.fullmatch(value):
        return int(value)
    return None


def sum_identity(totals: Mapping[str, Optional[int]]) -> Optional[bool]:
    """Whether total_price == items + items tax + fees + fees tax + shipping + shipping tax - discount -
    discount tax, in the store's units. None when any part is missing (null shipping included)."""
    parts = [totals.get(k) for k in TOTAL_KEYS]
    if any(p is None for p in parts):
        return None
    t = dict(zip(TOTAL_KEYS, parts))
    built = (t["total_items"] + t["total_items_tax"] + t["total_fees"] + t["total_fees_tax"]
             + t["total_shipping"] + t["total_shipping_tax"] - t["total_discount"] - t["total_discount_tax"])
    return built == t["total_price"]


def _name(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())[:_MAX_NAME]
    return text if text.isprintable() else None


def read_cart(doc: Any, quote: WooCartQuote) -> Optional[str]:
    """Fill `quote` from a CartSchema answer. Returns a code when the answer is not that shape."""
    if not isinstance(doc, dict):
        return "cart_not_an_object"
    totals = doc.get("totals")
    if not isinstance(totals, dict):
        return "cart_totals_missing"
    currency, unit = totals.get("currency_code"), totals.get("currency_minor_unit")
    if not isinstance(currency, str) or not _CURRENCY.fullmatch(currency):
        return "cart_currency_unreadable"
    if isinstance(unit, bool) or not isinstance(unit, int) or not 0 <= unit <= 4:
        return "cart_minor_unit_unreadable"
    quote.currency, quote.store_minor_unit = currency, unit
    quote.totals_store = {k: _amount(totals.get(k)) for k in TOTAL_KEYS}
    quote.totals_minor = {k: (None if v is None else to_minor(v, unit, currency)) for k, v in quote.totals_store.items()}
    quote.sum_identity = sum_identity(quote.totals_store)
    ns, hcs = doc.get("needs_shipping"), doc.get("has_calculated_shipping")
    quote.needs_shipping = ns if isinstance(ns, bool) else None
    quote.has_calculated_shipping = hcs if isinstance(hcs, bool) else None
    quote.fees = len(doc["fees"]) if isinstance(doc.get("fees"), list) else 0
    quote.coupons = len(doc["coupons"]) if isinstance(doc.get("coupons"), list) else 0
    methods = doc.get("payment_methods")
    quote.payment_methods = [m for m in methods if isinstance(m, str) and _CODE.fullmatch(m)][:32] if isinstance(methods, list) else []
    lines: List[Dict[str, Any]] = []
    for item in (doc.get("items") if isinstance(doc.get("items"), list) else [])[:16]:
        if isinstance(item, dict):
            q = item.get("quantity")
            lines.append({"id": item.get("id") if isinstance(item.get("id"), int) and not isinstance(item.get("id"), bool) else None,
                          "quantity": q if isinstance(q, int) and not isinstance(q, bool) else None})
    quote.item_lines = lines
    quote.packages = read_packages(doc.get("shipping_rates"), unit, currency)
    return None


def read_packages(raw: Any, unit: int, currency: str) -> List[Dict[str, Any]]:
    """The shipping packages and their rates: ids, names, prices in our minor units, `selected`."""
    out: List[Dict[str, Any]] = []
    if not isinstance(raw, list):
        return out
    for package in raw[:MAX_PACKAGES]:
        if not isinstance(package, dict):
            continue
        pid = package.get("package_id")
        rates = []
        for rate in (package.get("shipping_rates") if isinstance(package.get("shipping_rates"), list) else [])[:MAX_RATES]:
            if not isinstance(rate, dict):
                continue
            price, taxes = _amount(rate.get("price")), _amount(rate.get("taxes"))
            rid = rate.get("rate_id")
            rates.append({
                "rate_id": rid if isinstance(rid, str) and 0 < len(rid) <= 120 and rid.isprintable() else None,
                "name": _name(rate.get("name")),
                "price_minor": None if price is None else to_minor(price, unit, currency),
                "taxes_minor": None if taxes is None else to_minor(taxes, unit, currency),
                "selected": rate.get("selected") is True,
            })
        out.append({
            "package_id": pid if (isinstance(pid, (int, str)) and not isinstance(pid, bool)) else None,
            "rates": rates,
        })
    if len(raw) > MAX_PACKAGES:
        out.append({"package_id": None, "rates": [], "truncated": True})
    return out


def cheapest(package: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The package's cheapest readable rate (price + taxes), ties to the first listed. None if none."""
    best: Optional[Dict[str, Any]] = None
    for rate in package.get("rates") or []:
        if rate.get("rate_id") is None or rate.get("price_minor") is None:
            continue
        cost = rate["price_minor"] + (rate.get("taxes_minor") or 0)
        if best is None or cost < best["_cost"]:
            best = dict(rate, _cost=cost)
    if best is not None:
        best.pop("_cost")
    return best


def error_code(doc: Any) -> Optional[str]:
    """A Store API error answer's code, when it is a plain token."""
    code = doc.get("code") if isinstance(doc, dict) else None
    return code if isinstance(code, str) and _CODE.fullmatch(code) else None


def shipping_address(address: Mapping[str, Any]) -> Dict[str, str]:
    """The cart-update `shipping_address`: every key present (WooCommerce wants the keys), only the
    location filled. Name, company and phone stay empty."""
    keep = {"country": "country", "state": "state", "postcode": "postcode", "city": "city", "address_1": "address_1"}
    out = {k: "" for k in _ADDRESS_KEYS}
    for src, dst in keep.items():
        value = address.get(src)
        if isinstance(value, str) and value.strip():
            out[dst] = value.strip()
    return out


def input_refusal(host: Any, product_id: Any, quantity: Any, address: Any) -> Optional[str]:
    if not isinstance(host, str) or validate_merchant_domain(host) != host:
        return "host"
    if not isinstance(product_id, str) or not _PRODUCT_ID.fullmatch(product_id):
        return "product_id"
    if isinstance(quantity, bool) or not isinstance(quantity, int) or not 1 <= quantity <= MAX_QUANTITY:
        return "quantity"
    if not isinstance(address, Mapping):
        return "address"
    country = address.get("country")
    if not isinstance(country, str) or not _COUNTRY.fullmatch(country):
        return "address_country"
    for key in ("state", "postcode", "city"):
        if not isinstance(address.get(key), str) or not address[key].strip():
            return f"address_{key}"
    return None


# ── the session ──────────────────────────────────────────────────────────────────────────────


def _own_client_transport() -> dict:
    """Signed (Web Bot Auth, declared UA) when this process signs; the process HTTPS proxy is honoured
    explicitly (passing a transport switches off httpx's own proxy lookup). The preflights' rule."""
    if crawl_identity.status() != "signed":
        return {}
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or None
    return crawl_identity.transport_kwargs(httpx.AsyncHTTPTransport(proxy=proxy))


class _Session:
    """One guest session on one host. Keeps the store's cookie and tokens for THIS quote only."""

    def __init__(self, client: httpx.AsyncClient, host: str, resolver: Callable[[str], Any], timeout: float) -> None:
        self.client, self.host, self.resolver, self.timeout = client, host, resolver, timeout
        self.nonce: Optional[str] = None
        self.cart_token: Optional[str] = None
        self.requests = 0

    async def send(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Tuple[int, Any, Optional[str]]:
        """(status, parsed JSON or None, throttle signal). Refuses any request outside `_ALLOWED`."""
        if (method, path) not in _ALLOWED:
            raise StoreApiPathRefused(f"{method} {path}")
        if validate_merchant_domain(self.host) != self.host:
            raise StoreApiPathRefused("invalid_host")
        if await asyncio.wait_for(asyncio.to_thread(self.resolver, self.host), self.timeout) is not True:
            raise StoreApiPathRefused("host_not_public")
        headers = {"User-Agent": crawl_identity.DECLARED_USER_AGENT, "Accept": "application/json",
                   "Accept-Encoding": "identity"}
        if method == "POST":
            headers["Content-Type"] = "application/json"
            if self.nonce:
                headers["Nonce"] = self.nonce
            if self.cart_token:
                headers["Cart-Token"] = self.cart_token
        content = json.dumps(body, separators=(",", ":")).encode() if body is not None else None
        self.requests += 1
        return await asyncio.wait_for(self._read(method, f"https://{self.host}{path}", headers, content), self.timeout)

    async def _read(self, method: str, url: str, headers: Dict[str, str], content: Optional[bytes]) -> Tuple[int, Any, Optional[str]]:
        async with self.client.stream(method, url, headers=headers, content=content, follow_redirects=False) as response:
            status = response.status_code
            throttled = throttle_signal(status, response.headers)
            nonce, token = response.headers.get("nonce"), response.headers.get("cart-token")
            if nonce:
                self.nonce = nonce
            if token:
                self.cart_token = token
            encoding = (response.headers.get("content-encoding") or "").strip().lower()
            if encoding not in ("", "identity") or "json" not in (response.headers.get("content-type") or "").lower():
                return status, None, throttled
            body = bytearray()
            async for chunk in response.aiter_raw(_READ_CHUNK_BYTES):
                body += chunk
                if len(body) > MAX_BODY_BYTES:
                    return status, None, throttled
            try:
                return status, json.loads(bytes(body)), throttled
            except (ValueError, RecursionError):
                return status, None, throttled


def _default_resolver(host: str) -> bool:
    return resolves_only_public(host) is True


async def quote(host: str, product_id: str, quantity: int, address: Mapping[str, Any], *,
                client_factory: Optional[Callable[[], httpx.AsyncClient]] = None,
                resolver: Callable[[str], Any] = _default_resolver,
                timeout: float = REQUEST_TIMEOUT_S) -> WooCartQuote:
    """One guest cart: add the product, set the address, pick the cheapest rate, read the cart."""
    result = WooCartQuote(host=str(host), product_id=str(product_id), quantity=quantity if isinstance(quantity, int) else 0)
    refused = input_refusal(host, product_id, quantity, address)
    if refused:
        result.code = f"input_{refused}"
        return result
    factory = client_factory or (lambda: httpx.AsyncClient(**_own_client_transport()))
    async with factory() as client:
        session = _Session(client, host, resolver, timeout)
        try:
            await _run(session, result, int(product_id), quantity, address)
        except StoreApiPathRefused as exc:
            result.code = "refused_" + ("host" if "host" in str(exc) else "path")
        except (asyncio.TimeoutError, httpx.HTTPError):
            result.code = f"{result.stage}_transport_error"
        finally:
            result.requests = session.requests
    return result


async def _step(session: _Session, result: WooCartQuote, stage: str, method: str, path: str,
                body: Optional[Dict[str, Any]] = None) -> Optional[Any]:
    result.stage = stage
    status, doc, throttled = await session.send(method, path, body)
    if throttled:
        result.code = "throttled"
        return None
    if status not in _OK:
        code = error_code(doc)
        if code:
            result.store_errors.append(code)
        result.code = f"{stage}_http_{status}"
        return None
    if doc is None:
        result.code = f"{stage}_not_json"
        return None
    return doc


async def _run(session: _Session, result: WooCartQuote, product_id: int, quantity: int, address: Mapping[str, Any]) -> None:
    doc = await _step(session, result, "session", "GET", CART_PATH)
    result.nonce_given, result.cart_token_given = session.nonce is not None, session.cart_token is not None
    if doc is None:
        return
    result.cart_created = True  # from the add-item request on, a cart holding the product may exist
    if await _step(session, result, "add_item", "POST", ADD_ITEM_PATH, {"id": product_id, "quantity": quantity}) is None:
        return
    doc = await _step(session, result, "update_customer", "POST", UPDATE_CUSTOMER_PATH,
                      {"shipping_address": shipping_address(address)})
    if doc is None:
        return
    code = read_cart(doc, result)
    if code:
        result.code = code
        return
    for package in result.packages:
        pick = cheapest(package)
        if pick is None:
            continue
        result.selected.append({"package_id": package["package_id"], "rate_id": pick["rate_id"], "name": pick["name"],
                                "price_minor": pick["price_minor"], "taxes_minor": pick["taxes_minor"]})
        if pick.get("selected"):
            continue  # already the store's choice: no request needed
        body = {"rate_id": pick["rate_id"]}
        if package["package_id"] is not None:
            body["package_id"] = package["package_id"]
        if await _step(session, result, "select_rate", "POST", SELECT_RATE_PATH, body) is None:
            return
    doc = await _step(session, result, "read", "GET", CART_PATH)
    if doc is None:
        return
    result.code = read_cart(doc, result)

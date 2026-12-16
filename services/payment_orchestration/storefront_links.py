"""Cold product proofs for non-Shopify platforms with native links or deferred carts."""
from __future__ import annotations

import asyncio
import email.utils
import hashlib
from html.parser import HTMLParser
import json
import os
import re
import time
from urllib.parse import urlsplit

import httpx

from db.database import database
from services import pinned_fetch
from services.outbound_links_service import build_woo_checkout_link
from services.payment_orchestration import agenpaz_eligibility as policy, browser_cart, cart_forms, shopify_link_evidence as live
from services.payment_orchestration import store_fetch_budget
from db import agenpaz_store_verdicts as verdicts
from services.payment_orchestration.pinned_store_transport import _PinnedTransport
from services.reap_agentic_purchase import PurchaseRefused
from services.seller_identity import resolve_seed_seller_identity
from services.woo_checkout_link_preflight import read_product


def woo_path(url: str) -> bool:
    return bool(re.fullmatch(r"/product/[a-z0-9]+(?:-[a-z0-9]+)*/?", urlsplit(url).path))


def single_product_path(path: str) -> bool:
    return bool(re.fullmatch(r"/[a-z0-9]+(?:-[a-z0-9]+)+/?", path)
                and not re.match(r"/(?:wp|cart|basket|checkout|login|logout|account|admin|pay|payment|order|api)-", path))


def product_page(path: str) -> bool:
    """Read only product-shaped paths. Never read a cart or a supplied checkout URL."""
    # Preserve the indexed route for locale/collection Shopify selectors.
    if "/products/" in path and not path.startswith("/products/"):
        return False
    if (len(path) > 200 or not re.fullmatch(r"/(?:[a-zA-Z0-9_-]+/){0,4}[a-zA-Z0-9_-]+(?:[.]html)?/?", path)
            or re.search(r"/(?:cart|basket|checkouts?|orders?|admin|api|account|login|logout|wp|payment|pay|internal|add-to-cart)(?:[-_./]|$)", path, re.I)):
        return False
    return (single_product_path(path) or path.rstrip("/").endswith(".html")
            or (path.count("/") >= 2 and path.rstrip("/") != "/p" and path.rstrip("/").endswith("/p"))
            or bool(re.search(r"/(?:p|item|shop|store|products?)/[a-zA-Z0-9_-]+", path)))


def page_enabled() -> bool:
    return enabled("structured") or enabled("formpost") or browser_cart.strategy() is not None


def enabled(platform: str) -> bool:
    if platform in browser_cart.STRATEGIES:
        return browser_cart.strategy() == platform
    if platform in ("formget", "formpost"):
        return os.getenv("AGENPAZ_GUEST_CART_ENABLED") == "1"
    if platform == "structured":
        return os.getenv("AGENPAZ_STRUCTURED_LINK_ENABLED") == "1"
    if platform == "woocommerce":
        from routes.agent_commerce_woo_cart import is_enabled
        return is_enabled()
    return platform == "bigcommerce" and os.getenv("AGENPAZ_BIGCOMMERCE_LINK_ENABLED") == "1"


class _NoStoreApi(ValueError):
    """An absent native route may still have a structured product page."""


class StoreSide(ValueError):
    """The STORE's own answer refuses us (db/agenpaz_store_verdicts.STORE_REASONS), not a check of ours, a
    timeout or a parse we could not do. Recorded as a store negative where it ends a check."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def _read(host: str, path: str, mime: str) -> tuple[bytes, int]:
    """One credential-free, bounded HTTPS GET, charged to the shared store budget BEFORE its 2.25 s read timeout (a
    slow budget is a 429 retry, never this read's failure). Ignore all links in the response."""
    return await store_fetch_budget.metered(host, lambda answered: _get(host, path, mime, answered), 2.25)


async def _get(host: str, path: str, mime: str, answered) -> tuple[bytes, int]:
    addresses = await pinned_fetch.resolve_public_addresses(host)
    refused = pinned_fetch.refused_lb_ip_digests()
    if refused:
        await asyncio.to_thread(pinned_fetch._check_digests, addresses, refused)
    headers = {"Accept": mime, "Accept-Encoding": "identity", "Cache-Control": "no-cache",
               "User-Agent": "PivotaAgent/1.0"}
    transport = _PinnedTransport({host: addresses})
    async with httpx.AsyncClient(transport=transport, timeout=2, follow_redirects=False,
                                 trust_env=False) as client:
        async with client.stream("GET", f"https://{host}{path}", headers=headers) as response:
            answered()
            if (mime == "application/json" and response.status_code == 404
                    and response.headers.get("Content-Type", "").startswith("text/html")):
                raise _NoStoreApi()
            if (response.status_code != 200 or response.headers.get("Age", "0") != "0"
                    or response.headers.get("Content-Encoding", "identity").lower() != "identity"
                    or response.headers.get("Content-Type", "").split(";")[0].strip().lower() != mime):
                raise ValueError()
            observed = int(email.utils.parsedate_to_datetime(response.headers["Date"]).timestamp())
            if not live._fresh(observed):
                raise ValueError()
            raw = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=8192):
                if len(raw) + len(chunk) > 512 * 1024:
                    raise ValueError()
                raw.extend(chunk)
            return bytes(raw), observed


def _woo(raw: bytes, url: str, variant: str):
    doc = json.loads(raw)
    item, problem = read_product(doc, variant)
    if (problem or not item or type(doc["id"]) is not int or item["type"] != "simple" or not item["purchasable"] or not item["in_stock"]
            or doc.get("is_on_backorder", False) is not False or doc.get("is_password_protected", False) is not False
            or doc.get("has_options") is not False or doc.get("variations")
            or item["currency"] != "USD" or not item["price_minor"] or doc["prices"]["currency_minor_unit"] != 2
            or item["minimum"] != 1 or not item["maximum"] or item["maximum"] < 1
            or doc["permalink"].rstrip("/") != url.rstrip("/") or len(doc["brands"]) != 1):
        raise ValueError()
    return doc["name"], doc["brands"][0]["name"], item["price_minor"], None


class _Page(HTMLParser):
    """Extract canonical and Product metadata, plus native BigCommerce form bindings."""

    def __init__(self, url: str):
        super().__init__()
        self.cart = "https://" + urlsplit(url).netloc + "/cart.php"
        self.canonical = []
        self.native = self.in_form = self.ld = False
        self.forms = 0
        self.ids = []
        self.products = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "link" and a.get("rel") == "canonical":
            self.canonical.append(a["href"])
        if tag == "script":
            self.ld = a.get("type") == "application/ld+json"
            if re.match(r"^https://cdn[0-9]*[.]bigcommerce[.]com/", a.get("src", "")):
                self.native = True
        if tag == "meta" and a.get("name") == "generator" and a.get("content") == "BigCommerce":
            self.native = True
        if tag == "form" and a.get("method", "").lower() == "post" and a.get("action") in ("/cart.php", self.cart):
            self.in_form = True
            self.forms += 1
        if self.in_form:
            if a.get("name") == "qty[]" and a.get("value") != "1":
                raise ValueError()
            if a.get("name") == "product_id" and tag == "input":
                self.ids.append(a["value"])
            if tag == "select" or a.get("name", "").startswith("attribute[") or "data-product-attribute" in a:
                raise ValueError()

    def handle_endtag(self, tag):
        if tag == "form":
            self.in_form = False
        if tag == "script":
            self.ld = False

    def handle_data(self, data):
        if self.ld:
            doc = json.loads(data)
            if isinstance(doc, dict) and doc.get("@type") == "Product":
                self.products.append(doc)


def _checkout_path(host: str, template: str, variant: str) -> str:
    """Only a single item in a fixed same-origin cart or checkout. No opaque or redirect parameters."""
    origin = f"https://{host}"
    if (not isinstance(template, str) or not template.startswith(origin + "/") or len(template) > 512
            or not re.fullmatch(r"[1-9][0-9]{0,19}", variant)):
        raise ValueError()
    path = template[len(origin):]
    for token in ("{VARIANT_ID_1}", "{id}"):
        path = path.replace(token, variant)
    path = path.replace("{Quantity_1}", "1")
    if not re.fullmatch(
        r"/(?:cart|checkout)(?:/?[?](?:(?:product_id|variant_id|id|sku)=" + variant
        + r"(?:&quantity=1)?|items=" + variant + r":1)|/" + variant + r"(?::1)?/?)", path
    ):
        raise ValueError()
    return path


_CARD_BRANDS = frozenset({"visa", "mastercard", "americanexpress", "amex", "discover", "jcb", "dinersclub",
                          "unionpay", "maestro"})
#: Methods that are certainly not a card. Only a list made of these alone is the store saying "no card".
_NOT_CARDS = frozenset({"cash", "cod", "cashondelivery", "byinvoice", "invoice", "banktransfer",
                        "bybanktransferinadvance", "checkinadvance", "cheque", "check", "directdebit"})


def _card_answer(offer: dict) -> bool | None:
    """True: the Offer takes a card (or names no methods: the partner decides). False: every method it names is
    certainly not a card. None: unsure (a method we cannot place, a malformed list): not a store verdict.
    Names match case-insensitively, spaces and punctuation ignored; any card or credit/debit name counts."""
    if "acceptedPaymentMethod" not in offer:
        return True
    entries = offer["acceptedPaymentMethod"]
    unsure = False
    for entry in entries if isinstance(entries, list) else [entries]:
        if isinstance(entry, dict):
            entry = entry.get("@id") or entry.get("name") or entry.get("@type")
        if not isinstance(entry, str):
            unsure = True
            continue
        name = re.sub(r"[^a-z0-9]", "", re.split(r"[/#:]", entry.strip())[-1].lower())
        if ("card" in name or "credit" in name or ("debit" in name and name != "directdebit")
                or name in _CARD_BRANDS):
            return True
        if name not in _NOT_CARDS:
            unsure = True
    return None if unsure or not entries else False


def _accepts_cards(offer: dict) -> bool:
    return _card_answer(offer) is True


def _page_item(raw: bytes, url: str, variant: str, *, rendered=False):
    page = _Page(url)
    page.feed(raw.decode("utf-8"))
    page.close()
    if page.canonical != [url] or len(page.products) != 1:
        raise ValueError()
    product = page.products[0]
    offer = product["offers"]
    if isinstance(offer, list):
        offer, = offer
    sku = product["sku"]
    if (product.get("url", url) != url or offer.get("url", url) != url or offer["@type"] != "Offer"
            or offer.get("sku", sku) != sku):
        raise ValueError()
    if (offer["availability"] != "https://schema.org/InStock"
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", sku)):
        raise ValueError()
    checkout_path = None
    if page.native:
        if page.forms != 1 or page.ids != [variant]:
            raise ValueError()
        platform = "bigcommerce"
    else:
        # A platform-independent Offer binds this checkout link to the exact SKU.
        # Refuse conflicting form data, options, aggregates and other products.
        if (product.get("@context") not in ("https://schema.org", "https://schema.org/")
                or sku != variant or product.get("hasVariant") or product.get("isVariantOf")
                or page.forms or page.ids or "eligibleQuantity" in offer):
            raise ValueError()
        host = urlsplit(url).netloc
        if "checkoutPageURLTemplate" in offer:
            checkout_path = _checkout_path(host, offer["checkoutPageURLTemplate"], variant)
            platform = "structured"
        elif rendered:
            platform = "render"
        else:
            plan = cart_forms.parse(raw, host, variant)
            checkout_path = plan.binding
            platform = "form" + plan.method.lower()
    # Only once the variant and its stock match: a card list on another or an unavailable item says nothing.
    cards = _card_answer(offer)
    if cards is False:
        # The store's own Offer for this very item lists its payment methods, and every one is not a card.
        raise StoreSide("card_not_accepted")
    if cards is None:
        raise ValueError()
    money = offer.get("priceSpecification", offer)
    if money is not offer and ("price" in offer or money.get("@type") != "PriceSpecification"):
        raise ValueError()
    price = str(money["price"])
    if money["priceCurrency"] != "USD" or not re.fullmatch(r"[0-9]{1,8}(?:[.][0-9]{1,2})?", price):
        raise ValueError()
    whole, _, cents = price.partition(".")
    minor = int(whole) * 100 + int(cents.ljust(2, "0"))
    return platform, product["name"], product["brand"]["name"], minor, sku, checkout_path


def binding_id(platform, host, path, variant, sku, name, brand, checkout_path):
    binding = [platform, host, path, variant, sku, name, brand]
    if checkout_path:
        binding.append(checkout_path)
    if platform in browser_cart.STRATEGIES:
        return platform + "." + hashlib.sha256(json.dumps(
            binding, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    return platform + "." + hashlib.sha256(json.dumps(binding).encode()).hexdigest()


async def _select_page(raw, url, host, path, variant, original):
    # A shell may lack product data. Any product data it DOES expose still binds.
    mode = browser_cart.strategy()
    if not mode or (original and original not in browser_cart.STRATEGIES):
        return _page_item(raw, url, variant), None
    if original and original != mode:
        raise ValueError()
    page = _Page(url)
    page.feed(raw.decode("utf-8"))
    page.close()
    if page.native:
        return _page_item(raw, url, variant), None
    static = None
    if page.products:
        static = _page_item(raw, url, variant, rendered=True)
        if static[0] != "render":
            return static, None
        if mode == browser_cart.PORTABLE and enabled("formpost") and b"<form" in raw.lower() and not original:
            try:
                return _page_item(raw, url, variant), None
            except (ValueError, KeyError):
                pass  # JS-managed form, verified again before its one permitted request
    elif ((page.canonical and page.canonical != [url]) or page.forms or b"<script" not in raw.lower()
          or re.search(rb"captcha|challenge-platform|cf-chl-|type=[\"']password", raw, re.I)):
        raise ValueError()
    result, observed = await browser_cart.inspect_product(host, path, variant, timeout=3)
    if static and static[1:5] != result[1:5]:
        raise ValueError()
    return result, observed


async def select(host: str, url: str, variant: str, quantity: int, *, existing: bool = False,
                 original_platform: str | None = None, woo_only: bool = False) -> live.Selection:
    try:
        path = urlsplit(url).path
        if (url != f"https://{host}{path}" or len(path) > 200 or type(quantity) is not int or quantity != 1
                or not re.fullmatch(r"[1-9][0-9]{0,19}", variant)
                or not live._public_host(host, existing=True, dynamic=True)):
            raise ValueError()
        woo = woo_path(url) and (enabled("woocommerce") if not existing else original_platform == "woocommerce")
        if woo:
            fetch_path, mime = "/wp-json/wc/store/v1/products/" + variant, "application/json"
        elif product_page(path) and (existing or page_enabled() or
                                     (single_product_path(path) and enabled("bigcommerce"))):
            fetch_path, mime = path, "text/html"
        else:
            raise ValueError()
        await database.fetch_one("SELECT purchase_id, shop_domain, click_id FROM a2a_shopify_link_evidence WHERE 1=0")
        # Under live.ANY_ITEM an indexed item takes this read too (the index is read below for exclusions only).
        if not live.any_item() and await live._known(live.PublicHost(host, True), path, variant, variant,
                                                     path=path.rstrip("/")):
            raise ValueError()
        started = time.monotonic()
        try:
            raw, observed = await _read(host, fetch_path, mime)
        except _NoStoreApi:
            if existing or woo_only or not woo or not page_enabled() or not product_page(path):
                raise
            woo = False
            raw, observed = await _read(host, path, "text/html")
        if woo:
            platform, checkout_path = "woocommerce", None
            name, brand, minor, sku = _woo(raw, url, variant)
        else:
            item, rendered_at = await _select_page(raw, url, host, path, variant, original_platform)
            platform, name, brand, minor, sku, checkout_path = item
            if rendered_at is not None:
                observed = min(observed, rendered_at)
                if not live._fresh(rendered_at):
                    raise ValueError()
            if platform == "bigcommerce" and not single_product_path(path):
                raise ValueError()
        if (existing and platform != original_platform) or (not existing and not enabled(platform)):
            raise ValueError()
        if (not 0 < minor < 10**10 or any(not isinstance(v, str) or not v.strip() or len(v) > 255
                                         or not v.isprintable() for v in (name, brand))):
            raise ValueError()
        seller = resolve_seed_seller_identity(brand=brand, domain=host)["merchant_id"]
        await policy.require_seller(host, seller, brand=brand, worker=existing, market="US")  # non-Shopify store pages stay US (#3164)
        store_id = binding_id(platform, host, path, variant, sku, name, brand, checkout_path)
        store = live.Store(host, host, store_id, seller)
        if live.any_item():
            await live._index_exclusion(store, path, variant, variant, path=path.rstrip("/"), market="US",
                                        worker=existing)
            if not live._public_host(host, existing=True, dynamic=True):
                raise ValueError()
        elif (not live._public_host(host, existing=True, dynamic=True)
                or await live._known(store, path, variant, variant, path=path.rstrip("/"))):
            raise ValueError()
        result = live.Selection(store, variant, path, variant, 1, minor, 1, brand, name, None,
                                observed, started, platform, sku, checkout_path)
        result.require_fresh()
        return result
    except PurchaseRefused:
        raise
    except StoreSide as exc:
        await verdicts.record_negative(host, "US", exc.reason, source="checkout" if existing else "first_sight",
                                       product=verdicts.item_ref(host, path, variant))
        raise PurchaseRefused("row_variant_unverified") from None
    except Exception:
        raise PurchaseRefused("row_variant_unverified") from None


def checkout_url(selection: live.Selection, click_id: str) -> str | None:
    host = selection.store.merchant_domain
    if selection.quantity != 1 or not re.fullmatch(r"clk_[A-Za-z0-9_-]{6,64}", click_id):
        return None
    if selection.platform in ("formget", "formpost", *browser_cart.STRATEGIES) and product_page(selection.handle):
        # Non-secret ledger anchor only. The worker must replace this before relay.
        if not enabled(selection.platform) or not selection.checkout_path:
            return None
        return f"https://{host}{selection.handle}"
    if selection.platform == "structured" and selection.checkout_path:
        url = f"https://{host}{selection.checkout_path}"
        if _checkout_path(host, url, selection.variant_id) != selection.checkout_path:
            return None
        separator = "&" if "?" in url else "?"
        return f"{url}{separator}pvt_click_id={click_id}"
    if selection.platform == "woocommerce":
        return build_woo_checkout_link(shop_domain=host, product_id=selection.variant_id, click_id=click_id, quantity=1)
    if selection.platform == "bigcommerce" and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", selection.checkout_sku or ""):
        return f"https://{host}/cart.php?action=buy&sku={selection.checkout_sku}&source={click_id}"
    return None

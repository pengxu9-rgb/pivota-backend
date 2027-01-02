"""Cold product proofs for non-Shopify platforms with native links or deferred carts."""
from __future__ import annotations

import asyncio
import contextvars
from dataclasses import dataclass
import email.utils
import hashlib
import html
from html.parser import HTMLParser
import json
import os
import re
import time
from urllib.parse import urlsplit

import httpx

from db.database import IS_POSTGRES, database
from services import pinned_fetch
from services.outbound_links_service import build_woo_checkout_link
from services.payment_orchestration import agenpaz_eligibility as policy, browser_cart, cart_forms, shopify_link_evidence as live
from services.payment_orchestration import (
    live_product_picture, merchant_actions, merchant_controls, promotion_preview, read_form_options, shoplazza_identity,
    store_fetch_budget, store_system, woo_options,
)
from services.payment_orchestration.storefront_contract import (
    HTML_LIMIT, VerificationError, lacks, native_id, noted, uncached, unique_pairs, unverified, valid_item_id, without_key,
)
from services.payment_orchestration.storefront_metadata import Products, BigCommerceMicrodata, corroborate_brand, exact_sku
from services.payment_orchestration.storefront_grouped import GroupedRows
from db import agenpaz_store_verdicts as verdicts
from services.payment_orchestration.pinned_store_transport import _PinnedTransport
from services.reap_agentic_purchase import PurchaseRefused
from services.seller_identity import resolve_seed_seller_identity
from services.woo_checkout_link_preflight import read_product


def woo_path(url: str) -> bool:
    return bool(re.fullmatch(r"/product/[a-z0-9]+(?:-[a-z0-9]+)*/?", urlsplit(url).path))


def product_page(path: str) -> bool:
    """Read only product-shaped paths. Never read a cart or a supplied checkout URL."""
    # Preserve the indexed route for locale/collection Shopify selectors.
    if "/products/" in path.lower() and not re.fullmatch(r"/products/[A-Za-z0-9_-]+/?", path):
        return False
    if (len(path) > 200 or not re.fullmatch(r"/(?:[a-zA-Z0-9_-]+/){0,7}[a-zA-Z0-9_-]+(?:[.](?:html?|phtml))?/?", path)
            or re.search(r"/(?:carts?|basket|checkouts?|orders?|admin|api|account|login|logout|wp|payments?|pay"
                         r"|internal|add[-_]?to[-_]?cart|remove-from-cart|auth|oauth|signin|signup|signout"
                         r"|register|session|wishlist|password|users?|profile|graphql)(?:[-_./]|$)", path, re.I)):
        return False
    # A case-sensitive product slug may also sit under a single hyphenated
    # category. Preserve the literal path for the fetch and canonical proof.
    # This route alone conveys no native cart capability.
    slug = r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+"
    if re.fullmatch(rf"/(?:{slug}/)?{slug}/?", path):
        return not re.search(r"/(?:delete|update|remove|reset|unsubscribe|confirm|cancel|activate"
                             r"|sign-in|sign-out)(?:-|/|$)", path, re.I)
    return (path.rstrip("/").endswith((".html", ".htm", ".phtml"))
            or (path.count("/") >= 2 and path.rstrip("/") != "/p" and path.rstrip("/").endswith("/p"))
            or bool(re.search(r"/(?:p|item|shop|store|products?|product-page|pd|dp|listing|buy|sku|product-detail"
                              r"|goods|catalog)/[a-zA-Z0-9_-]+", path, re.I)))


# Words that make a shop's own actions and pages. A name built only from these is never read as a product.
_ACTION_WORDS = frozenset(
    "account add addto addtocart admin api auth basket cancel cart carts change checkout checkouts clear complete confirm create delete edit"
    " from graphql history in internal json login logout my new now oauth order orders out password pay payment payments"
    " profile register remove reset session show sign signin signout signup start status submit success to tocart up update user"
    " users view wishlist wp your".split())


def product_handle(path: str) -> bool:
    """A bare /products/<handle> whose name has a word of its own: `basket-tote` is a product, `cart-add` and
    `order-1234` are not. Only for a store that answers as Shopify: `product_page` stays the rule for every page."""
    match = re.fullmatch(r"/products/([a-z0-9_-]{1,190})/?", path)
    return bool(match) and any(w and not w.isdigit() and w not in _ACTION_WORDS for w in re.split(r"[-_]+", match[1]))


def shared_product_path(path: str) -> bool:
    """Only a bare handle can be probed for Shopify API absence. The gateway's isSharedProductPage is the same rule
    (what a store on another platform may name an item by), narrower than the names a Shopify read takes."""
    return (path.startswith("/products/") and product_page(path)
            and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,198}[a-z0-9])?", path[len("/products/"):]) is not None)


def page_id(url: str, value: object) -> bool:
    """Syntax only. The shared namespace additionally requires server-side proof in select()."""
    path = urlsplit(url).path
    return valid_item_id(value) and (shared_product_path(path) if "/products/" in path.lower() else product_page(path))


def page_enabled() -> bool:
    return enabled("structured") or enabled("formpost") or browser_cart.strategy() is not None


def enabled(platform: str) -> bool:
    if platform in browser_cart.STRATEGIES:
        return browser_cart.strategy() == platform
    if platform in ("formget", "formpost"):
        return os.getenv("AGENPAZ_GUEST_CART_ENABLED") == "1"
    if platform in ("structured", "shopline", "shoplinedomain"):
        return os.getenv("AGENPAZ_STRUCTURED_LINK_ENABLED") == "1"
    if platform == "woocommerce":
        from routes.agent_commerce_woo_cart import is_enabled
        return is_enabled()
    return platform == "bigcommerce" and os.getenv("AGENPAZ_BIGCOMMERCE_LINK_ENABLED") == "1"


class _NoStoreApi(ValueError):
    """An absent native route may still have a structured product page."""


class _Cached(Exception):
    def __init__(self, body, tag, dated, repeat=True):
        self.body, self.tag, self.dated = body, tag, dated
        #: Whether asking for the same address again can help. Not after `no-store` or `Vary: *`.
        self.repeat = repeat


class StoreSide(ValueError):
    """The STORE's own answer refuses us (db/agenpaz_store_verdicts.STORE_REASONS), not a check of ours, a
    timeout or a parse we could not do. Recorded as a store negative where it ends a check."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# When the whole check began, if anything ran before the reads that share the limit below.
began: contextvars.ContextVar[float | None] = contextvars.ContextVar("storefront_check_began", default=None)


# The age of the check past which no picture is looked for or waited for.
_PICTURE_SECONDS = 6.0


async def _within_budget(started, operation, *args, **kwargs):
    # Share one deadline across route discovery, revalidation and any renderer. The gateway stops waiting after 8.5
    # seconds, so a catalog check that ran first leaves less for the rest.
    now = time.monotonic()
    remaining = min(7.0 - (now - started), 8.0 - (now - (began.get() or started)))
    if remaining <= 0:
        raise asyncio.TimeoutError()
    return await asyncio.wait_for(operation(*args, **kwargs), timeout=remaining)


async def _picture(started, read, *args) -> str | None:
    """The picture in the answer already read, while time is left. It parses the page again, which is slow for one near
    2 MB, and the purchase has still to be written: past `_PICTURE_SECONDS` it goes without one, never late."""
    left = _PICTURE_SECONDS - (time.monotonic() - (began.get() or started))
    if left <= 0:
        return None
    try:
        return await asyncio.wait_for(asyncio.to_thread(read, *args), timeout=left)
    except asyncio.TimeoutError:  # The parse ends on its own thread, and nobody waits for it.
        return None


async def _read(host: str, path: str, mime: str) -> tuple[bytes, int]:
    # Reserve time for policy checks inside the gateway's 8.5 second deadline.
    scope = store_fetch_budget.scope.get()
    optional = bool(scope and scope.promotion)  # A hint may never hold up the answer it goes with.
    # A large page takes a slow store three seconds and more. The caller's shared deadline still ends the whole check.
    # A shop answers a link's name as slowly as an ID: both get the same time.
    timeout = 5.75 if mime == "application/json" else 2.25 if optional else 4
    try:
        return await store_fetch_budget.metered(
            host, lambda answered: _get(host, path, mime, answered, seconds=2 if optional else 4), timeout)
    except _Cached as cached:
        if optional:
            # Optional hints get one request, never a validator round trip.
            raise VerificationError("store_response_stale") from None
        if cached.repeat:
            # One separately budgeted GET of the identical pinned URL. A missing
            # or weak validator requires a completely new response body.
            try:
                return await store_fetch_budget.metered(
                    host, lambda answered, proof=cached: _get(host, path, mime, answered, proof), 2.25)
            except VerificationError as exc:
                if exc.code != "store_response_stale":
                    raise
        # Still a cached page. One last budgeted GET, for a completely new body, under a random key no cache has
        # stored. Refused as stale when a cache answers anyway, or when the store does not take the key. A store
        # needs longer to build a page than to repeat one. The caller's shared deadline still ends the check.
        key, proof = uncached(), _Cached(None, None, cached.dated)
        if "?" in path:
            key = "&" + key[1:]
        try:
            raw, observed = await store_fetch_budget.metered(
                host, lambda answered: _get(host, path + key, mime, answered, proof, 4), 4)
        except VerificationError as exc:
            if exc.code != "store_response_invalid":
                raise
            raise VerificationError("store_response_stale") from None
        return without_key(raw, key), observed


async def _get(host: str, path: str, mime: str, answered, cached=None, seconds=2) -> tuple[bytes, int]:
    addresses = await pinned_fetch.resolve_public_addresses(host)
    refused = pinned_fetch.refused_lb_ip_digests()
    if refused:
        await asyncio.to_thread(pinned_fetch._check_digests, addresses, refused)
    headers = {"Accept": mime, "Accept-Encoding": "identity", "Cache-Control": "no-cache",
               "User-Agent": "PivotaAgent/1.0"}
    if cached:
        headers["Cache-Control"] = "no-cache, max-age=0"
        if cached.tag:
            headers["If-None-Match"] = cached.tag
    transport = _PinnedTransport({host: addresses})
    async with httpx.AsyncClient(transport=transport, timeout=5.5 if mime == "application/json" else seconds, follow_redirects=False,
                                 trust_env=False) as client:
        async with (client.stream("GET", f"https://{host}{path}", headers=headers) as response,
                    noted("page" if mime == "text/html" else "woocommerce", response)):
            if cached and response.status_code == 304:
                answered()
                observed = int(email.utils.parsedate_to_datetime(response.headers["Date"]).timestamp())
                if (not cached.tag or observed < cached.dated or response.headers.get("ETag") != cached.tag
                        or response.headers.get("Age", "0") != "0"
                        or not live._fresh(observed) or "*" in response.headers.get("Vary", "")
                        or "no-store" in response.headers.get("Cache-Control", "").lower()):
                    raise VerificationError("store_response_stale")
                return cached.body, observed
            answered()
            if mime == "application/json" and response.status_code == 404:
                # Some non-Woo stores serve every unknown API route as an empty JSON
                # 404. A Woo error document is a real answer and must never fall back.
                content_type = response.headers.get("Content-Type", "").split(";")[0].lower()
                if content_type == "text/html":
                    raise _NoStoreApi()
                if content_type == "application/json":
                    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                        raise VerificationError("store_response_invalid")
                    async for chunk in response.aiter_raw():
                        if chunk:
                            raise VerificationError("store_response_invalid")
                    raise _NoStoreApi()
            if (response.status_code != 200
                    or response.headers.get("Content-Encoding", "identity").lower() != "identity"
                    or response.headers.get("Content-Type", "").split(";")[0].strip().lower() != mime):
                raise VerificationError("store_response_invalid")
            if path.startswith("/wp-json/wc/"):
                store_system.interface("woocommerce")
            observed = int(email.utils.parsedate_to_datetime(response.headers["Date"]).timestamp())
            stale = response.headers.get("Age", "0") != "0" or not live._fresh(observed)
            tag = response.headers.get("ETag", "")
            if cached and observed < cached.dated:
                raise VerificationError("store_response_stale")
            if stale and (cached or mime != "text/html" or observed > time.time() + 2):
                raise VerificationError("store_response_stale")
            if stale and ("*" in response.headers.get("Vary", "")
                          or "no-store" in response.headers.get("Cache-Control", "").lower()):
                raise _Cached(None, None, observed, repeat=False)
            if stale and not re.fullmatch(r'"[a-zA-Z0-9_.:-]{1,160}"', tag):
                # No bytes from this response may be used, even on a 304.
                raise _Cached(None, None, observed)
            limit = HTML_LIMIT if mime == "text/html" else 512 * 1024
            raw = bytearray()
            try:
                async for chunk in response.aiter_bytes(chunk_size=8192):
                    if len(raw) + len(chunk) > limit:
                        raise VerificationError("store_response_too_large")
                    raw.extend(chunk)
            finally:
                if mime == "text/html":
                    store_system.page(raw)
            if stale:
                raise _Cached(bytes(raw), tag, observed)
            return bytes(raw), observed


def _woo_brands(doc, url):
    """Keep all brand identities for policy. Only an explicit taxonomy path can disambiguate tags."""
    entries = doc.get("brands", [])
    if not isinstance(entries, list) or len(entries) > 8:
        raise VerificationError("product_metadata_invalid")
    attrs = [a for a in doc.get("attributes", []) if str(a.get("name")).strip().casefold() == "brand"]
    explicit = None
    if attrs:
        attr, = attrs
        term, = attr["terms"]
        explicit = term["name"]
        if attr.get("has_variations") or not isinstance(explicit, str) or not explicit.strip():
            raise VerificationError("product_metadata_invalid")
    if not entries and explicit:
        entries = [{"name": explicit}]
    names = [e["name"] for e in entries]
    if (not names or any(not isinstance(n, str) or not n.strip() or len(n) > 255 or not n.isprintable()
                         for n in names) or len(set(names)) != len(names)):
        raise VerificationError("product_metadata_invalid")
    if len(entries) > 1:
        prefix = "https://" + urlsplit(url).netloc + "/brand/"
        paths = [e.get("link", "").removeprefix(prefix) for e in entries]
        if len(set(paths)) != len(paths) or any(not e.get("link", "").startswith(prefix)
               or not re.fullmatch(r"(?:[a-z0-9-]+/)+", path)
               for e, path in zip(entries, paths)):
            raise VerificationError("product_ambiguous")
        parents = [i for i, path in enumerate(paths)
                   if path.count("/") == 1 and all(x.startswith(path) for x in paths)]
        if len(parents) != 1:
            raise VerificationError("product_ambiguous")
        names.insert(0, names.pop(parents[0]))
    if explicit and explicit != names[0]:
        raise VerificationError("product_ambiguous")
    return names


def _woo(raw: bytes, url: str, variant: str, *, related=None):
    doc = json.loads(raw, object_pairs_hook=unique_pairs)
    if not native_id(variant) or type(doc.get("id")) is not int or str(doc["id"]) != variant:
        raise VerificationError("variant_mismatch")
    if doc.get("permalink", "").rstrip("/") != url.rstrip("/"):
        raise VerificationError("product_url_mismatch")
    if doc.get("is_in_stock") is False or doc.get("is_on_backorder") is True:
        raise VerificationError("out_of_stock")
    item, problem = read_product(doc, variant)
    if (problem or not item or item["type"] != "simple" or not item["purchasable"] or not item["in_stock"]
            or doc.get("is_on_backorder", False) is not False or doc.get("is_password_protected", False) is not False
            or doc.get("has_options") is not False or doc.get("variations")
            or not woo_options.permits_one_unit(doc)):
        raise VerificationError("product_metadata_invalid")
    # read_product already converts to ISO cents and rejects non-integral amounts.
    if (item["currency"] != "USD" or not item["price_minor"] or doc["prices"].get("price_range") is not None
            or doc["prices"]["currency_minor_unit"] not in (2, 3, 4)):
        raise VerificationError("price_unverified")
    brands = _woo_brands(doc, url)
    if related is not None:
        related.extend(brands[1:])
    return doc["name"], brands[0], item["price_minor"], None


@dataclass(frozen=True)
class Options:
    """A product's options, for the buyer to pick from. No selection: nothing here can open a purchase."""

    platform: str
    currency: str
    product_name: str
    variants: tuple
    observed_at: int
    started: float

    require_fresh = live.Selection.require_fresh


def _printed_name(value, woo=True):
    display = html.unescape(value) if woo else value
    if not display.strip() or not display.isprintable() or len(display) > 255:
        raise VerificationError("product_metadata_invalid")
    return display


async def _woo_read(started, host, suffix):
    """A second read about a product that this store's API already answered for."""
    try:
        return await _within_budget(started, _read, host, suffix, "application/json")
    except (_NoStoreApi, httpx.NetworkError):
        raise VerificationError("store_response_invalid") from None


async def _woo_option(started, host, url, raw, variant):
    """One option of a product, from its own record and its product's. Two reads: the brand and the names of the
    choices are only on the product."""
    doc = json.loads(raw, object_pairs_hook=unique_pairs)
    parent_id = woo_options.parent_id(doc, variant, url)
    if doc.get("is_in_stock") is False or doc.get("is_on_backorder") is True:
        raise VerificationError("out_of_stock")
    whole, observed = await _woo_read(started, host, f"{woo_options.API}/{parent_id}")
    product = json.loads(whole, object_pairs_hook=unique_pairs)
    parent = woo_options.parent(product, url)
    option = woo_options.option(doc, parent, url)
    if not option.available:
        raise VerificationError("out_of_stock" if option.sold_out else "product_metadata_invalid")
    return product, parent, option, whole, observed


def _one_bigcommerce_unit(attrs):
    return (attrs.get("min", "1") in ("0", "1") and attrs.get("step", "1") in ("1", "any")
            and re.fullmatch(r"[1-9][0-9]{0,9}", attrs.get("max", "1") or "") is not None)


class _Page(HTMLParser):
    """Canonical and inline product evidence. Only the native product's own form binds a BigCommerce ID."""

    def __init__(self, url: str, variant=None):
        super().__init__()
        self.url = url
        self.cart = "https://" + urlsplit(url).netloc + "/cart.php"
        self.canonical = []
        self.variant = variant
        self.contexts = []
        self.articles = []
        self.big_cartel = False
        self.native = self.in_form = self.ld = False
        self.forms = 0
        self.ids = []
        self.products = []
        self.graph = Products(url)
        self.grouped = None
        self.micro = BigCommerceMicrodata()
        self.scoped_forms = 0
        self.form_fields = {}
        self.first_form = None
        self.cart_form_ids = set()
        self.form_targets = set()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "table" and ("id", "super-product-table") in attrs:
            if self.grouped is not None or len(a) != len(attrs):
                raise VerificationError("product_ambiguous")
            self.grouped = GroupedRows()
        elif self.grouped and not self.grouped.closed:
            self.grouped.start(tag, a, len(a) != len(attrs))
        if ((tag == "base" and (a.get("href") != "" or "target" in a))
                or (tag in ("base", "link", "script") and len(a) != len(attrs))):
            raise VerificationError("product_metadata_invalid")
        if tag == "article" and a.get("data-item-id"):
            self.articles.append(a["data-item-id"])
        if tag == "div" and "product-detail" in (a.get("class") or "").split() and "data-context" in a:
            if len(a) != len(attrs) or self.contexts:
                raise VerificationError("product_ambiguous")
            self.contexts.append(a["data-context"])
        if tag == "link" and "canonical" in (a.get("rel") or "").lower().split():
            href = a.get("href")
            self.canonical.append(self.url if href == urlsplit(self.url).path else href)
        if tag == "script":
            self.ld = (a.get("type") or "").split(";")[0].strip().lower() == "application/ld+json"
            if re.match(r"^https://cdn[0-9]*[.]bigcommerce[.]com/", a.get("src") or ""):
                self.native = True
        if tag == "meta" and a.get("name") == "generator" and a.get("content") == "Big Cartel":
            self.big_cartel = True
        if tag == "meta" and a.get("name") == "generator" and a.get("content") == "BigCommerce":
            self.native = True
        if self.native or tag == "meta":
            if tag == "meta" and a.get("name") == "product:availability":
                if len(a) != len(attrs) or "property" in a:
                    raise VerificationError("product_metadata_invalid")
                a["property"] = a["name"]
            if tag == "meta" and len(a) != len(attrs) and (a.get("itemprop") or a.get("property")):
                raise VerificationError("product_metadata_invalid")
            self.micro.start(tag, a)
        if tag == "form" and any(sum(k == key for k, _ in attrs) > 1 for key in ("action", "method")):
            raise VerificationError("product_ambiguous")
        if tag in ("input", "button", "select", "textarea", "object") and "form" in a:
            # Controls may precede their owner. A detached control cannot be
            # proved by the cart form's own fields, even if those look complete.
            self.form_targets.update(value for key, value in attrs if key == "form")
        if tag == "form" and self.in_form:
            raise VerificationError("product_ambiguous")
        if tag == "form" and (a.get("method") or "").lower() == "post" and a.get("action") in ("/cart.php", self.cart):
            # A category may contain just one card. Its button never proves the page's product.
            if "data-cart-item-add-from-card" in a:
                if "Product" not in self.micro.seen or self.micro.inside or "data-cart-item-add" in a:
                    raise VerificationError("product_ambiguous")
                return
            self.in_form = True
            if a.get("id"):
                self.cart_form_ids.add(a["id"])
            self.forms += 1
            self.scoped_forms += int(self.micro.inside)
            self.form_fields = {}
        if self.in_form:
            name = a.get("name")
            controls = ("action", "product_id", "qty[]", "form-action-addToCart")
            if (tag in ("select", "textarea", "object") or "data-product-attribute" in a
                    or a.keys() & {"form", "formaction", "formmethod", "disabled"}
                    or not cart_forms.data_permits_one_unit(a, stencil=True)
                    or len(a) != len(attrs) or (name and name not in controls)):
                raise VerificationError("product_ambiguous")
            if name in ("action", "product_id", "qty[]") and (
                    tag != "input" or (a.get("type", "text") or "").lower() not in ("hidden", "text", "tel", "number")):
                raise VerificationError("product_ambiguous")
            if name and tag == "input":
                if (name in self.form_fields or (name == "qty[]" and (
                        a.get("value") != "1" or not _one_bigcommerce_unit(a)))
                        or (name == "action" and a.get("value") != "add")):
                    raise VerificationError("product_ambiguous")
                self.form_fields[name] = a.get("value")

    def handle_endtag(self, tag):
        if self.grouped and not self.grouped.closed:
            self.grouped.end(tag)
        if tag == "form" and self.in_form:
            # Themes can repeat the exact same native controls for mobile and desktop.
            if self.first_form is not None and self.form_fields != self.first_form:
                raise VerificationError("product_ambiguous")
            self.first_form = self.form_fields
            self.ids.append(self.form_fields.get("product_id"))
            self.in_form = False
        if self.native:
            self.micro.end(tag)
        if tag == "script":
            self.ld = False

    def handle_data(self, data):
        if self.ld:
            self.graph.add(data)
        if self.native:
            self.micro.data(data)

    def _selected_offer(self, product, aggregate):
        # A range never prices a selection. Require a complete one-to-one match against
        # the product detail data, never a recommendation card or first available option.
        if (self.canonical != [self.url] or self.graph.is_listing() or "/shop/p/" not in urlsplit(self.url).path
                or not isinstance(self.contexts[0], str) or len(self.contexts[0]) > 256 * 1024
                or aggregate.keys() - {"@type", "@context", "priceCurrency", "lowPrice", "highPrice",
                                       "availability", "offerCount"}
                or aggregate.get("priceCurrency") != "USD" or aggregate.get("availability") != "InStock"):
            raise VerificationError("product_ambiguous")
        item = json.loads(self.contexts[0], object_pairs_hook=unique_pairs, parse_float=str)["product"]
        variants = item["variants"]
        title = item["title"]
        if (self.articles != [item["id"]] or not item["id"] or item["fullUrl"] != urlsplit(self.url).path
                or not isinstance(title, str) or not title.strip() or product["name"].split(" — ")[0] != title
                or item["soldOut"] is not False or item["onSale"] is not False
                or not isinstance(variants, list) or not 1 < len(variants) <= 100
                or type(aggregate.get("offerCount")) is not int or aggregate["offerCount"] != len(variants)):
            raise VerificationError("product_ambiguous")
        prices, ids = {}, set()
        for row in variants:
            sku, uid, price = row["sku"], row["id"], row["price"]
            if (not valid_item_id(sku) or not valid_item_id(uid) or uid == sku
                    or uid in ids or sku in ids
                    or row.keys() - {"id", "sku", "price", "qtyInStock", "soldOut", "unlimited",
                                     "scarce", "mainImage", "attributes"}
                    or set(price) != {"currency", "value"} or price["currency"] != "USD"):
                raise VerificationError("product_ambiguous")
            ids.update((uid, sku))
            prices[sku] = _unit_price({"priceCurrency": "USD", "price": price["value"]})
            if sku == self.variant and (row["soldOut"] is not False or not (row.get("unlimited") is True or
                    (type(row["qtyInStock"]) is int and row["qtyInStock"] > 0))):
                raise VerificationError("out_of_stock")
        if self.variant not in prices:
            raise VerificationError("variant_mismatch")
        for key, expected in (("lowPrice", min(prices.values())), ("highPrice", max(prices.values()))):
            if _unit_price({"priceCurrency": "USD", "price": aggregate[key]}) != expected:
                raise VerificationError("price_unverified")
        minor = prices[self.variant]
        return {"@type": "Offer", "sku": self.variant, "price": f"{minor // 100}.{minor % 100:02}",
                "priceCurrency": "USD", "availability": "InStock"}

    def close(self):
        super().close()
        if self.cart_form_ids & self.form_targets:
            raise VerificationError("product_ambiguous")
        if self.in_form or self.ld:
            raise VerificationError("product_metadata_invalid")
        self.products = self.graph.read(selected_offer=self._selected_offer if self.variant and self.contexts else None)
        if not self.grouped and any(isinstance(child, dict) and "inProductGroupWithID" in child
                                    for node in self.graph.nodes if isinstance(node.get("children"), list)
                                    for child in node["children"]):
            # A partial grouped proof must not be treated as an empty JavaScript shell.
            raise VerificationError("product_metadata_invalid")
        if self.grouped:
            if (self.native or self.products or self.forms or self.graph.is_listing()
                    or self.contexts or self.canonical != [self.url]):
                raise VerificationError("product_ambiguous")
            self.products = [self.grouped.read(self.graph, self.micro.og, self.variant, _unit_price)]
        if self.native and self.micro.seen:
            if self.products or self.forms != self.scoped_forms:
                raise VerificationError("product_ambiguous")
            self.products = [self.micro.read(self.url)]


def _checkout_path(host: str, template: str, variant: str) -> str:
    """Only a single item in a fixed same-origin cart or checkout. No opaque or redirect parameters."""
    origin = f"https://{host}"
    if (not isinstance(template, str) or not template.startswith(origin + "/") or len(template) > 512
            or not valid_item_id(variant)):
        raise VerificationError("checkout_unverified")
    path = template[len(origin):]
    for token in ("{VARIANT_ID_1}", "{id}"):
        path = path.replace(token, variant)
    path = path.replace("{Quantity_1}", "1")
    # Plain path segments can be actions. A reserved word is safe only in an explicit item parameter.
    if re.match(r"/(?:cart|checkout)/(?:add|apply|buy|cancel|change|charge|checkout|clear|complete|confirm|create|"
                r"delete|empty|login|logout|order|pay|payment|place|process|purchase|redeem|remove|reset|return|"
                r"save|submit|update)(?:[-_/:]|$)", path, re.I):
        raise VerificationError("checkout_unverified")
    item = re.escape(variant)
    if not re.fullmatch(
        r"/(?:cart|checkout)(?:/?[?](?:(?:product_id|variant_id|id|sku)=" + item
        + r"(?:&quantity=1)?|items=" + item + r":1)|/" + item + r"(?::1)?/?)", path
    ):
        raise VerificationError("checkout_unverified")
    return path


_CARD_BRANDS = frozenset({"visa", "mastercard", "americanexpress", "amex", "discover", "jcb", "dinersclub",
                          "unionpay", "maestro"})
#: Methods that are certainly not a card. Only a list made of these alone is the store saying "no card".
_NOT_CARDS = frozenset({"cash", "cod", "cashondelivery", "byinvoice", "invoice", "banktransfer",
                        "bybanktransferinadvance", "checkinadvance", "cheque", "check", "directdebit"})


def _card_answer(offer: dict) -> bool | None:
    """True: the Offer takes a card (or names no methods: the partner decides). False: every method it names is
    certainly not a card. None: unsure (a method we cannot place, a malformed list): not a store verdict.
    Names match case-insensitively, spaces and punctuation ignored. 'GiftCard' isn't a bank card."""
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
        if name in _CARD_BRANDS or name in {"card", "credit", "debit", "bankcard", "creditcard", "debitcard",
                                             "paymentcard", "paymentmethodcreditcard", "paymentmethoddebitcard"}:
            return True
        if name not in _NOT_CARDS:
            unsure = True
    return None if unsure or not entries else False


def _accepts_cards(offer: dict) -> bool:
    return _card_answer(offer) is True


def _unit_price(offer):
    money = offer.get("priceSpecification", offer)
    if (money is not offer and ("price" in offer or not isinstance(money, dict)
                                or ("priceCurrency" in offer and offer["priceCurrency"] != money.get("priceCurrency"))
                                or money.keys() - {"@type", "price", "priceCurrency", "valueAddedTaxIncluded"}
                                or money.get("@type") not in ("PriceSpecification", "UnitPriceSpecification"))):
        raise VerificationError("price_unverified")
    price = str(money.get("price"))
    if (money.get("priceCurrency") != "USD"
            or offer.keys() & {"eligibleQuantity", "referenceQuantity", "priceType", "billingDuration",
                               "billingIncrement", "unitCode", "minPrice", "maxPrice"}
            or not re.fullmatch(r"[0-9]{1,8}(?:[.][0-9]{1,2}0{0,4})?", price)):
        raise VerificationError("price_unverified")
    whole, _, cents = price.partition(".")
    minor = int(whole) * 100 + int(cents[:2].ljust(2, "0"))
    if not minor:
        raise VerificationError("price_unverified")
    return minor


class _Discovery(_Page):
    """The same evidence, and in the same pass whether the page asks the buyer to choose."""

    def __init__(self, url, variant=None):
        super().__init__(url, variant)
        self.options, self.inline = read_form_options.Controls(), False
        self.option_links = []

    def handle_starttag(self, tag, attrs):
        self.inline = tag == "script"
        self.options.start(tag, attrs)
        if self.variant is None:
            self.option_links.extend(value for key, value in attrs if key in ("href", "data-url", "data-href")
                                     and value and "?" in value)
        super().handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        self.inline = False
        self.options.end(tag)
        super().handle_endtag(tag)

    def handle_data(self, data):
        (self.options.script if self.inline else self.options.text)(data)
        super().handle_data(data)


def _offer_price(offer):
    """The offer's one price. What the strict check above refuses gets the read's own checks: a second amount that
    repeats the price or is a crossed-out one, and a price that has an end date. They never take the price from it."""
    try:
        return _unit_price(offer)
    except VerificationError:
        from services.payment_orchestration import read_money  # It imports this module.
        return read_money.unit_price(offer)


def _cart_plan(raw, host, variant):
    try:
        return cart_forms.parse(raw, host, variant)
    except (KeyError, ValueError):
        raise VerificationError("checkout_unverified") from None


def _cartel_option(raw, page, product, offer, host, variant, *, rendered):
    """Keep ordinary forms strict. A scripted option needs a matching private renderer proof."""
    try:
        plan = _cart_plan(raw, host, variant)
    except VerificationError:
        parent = product["sku"]
        if (not rendered or not browser_cart.strategy() or not page.big_cartel or page.graph.is_listing()
                or page.canonical != [page.url] or not native_id(parent) or not native_id(variant)
                or product.get("url") != page.url or offer.get("url") != page.url
                or offer.get("additionalProperty") != [
                    {"@type": "PropertyValue", "propertyID": "item_group_id", "value": parent}]):
            raise
        try:
            script, submit, quantity, price = cart_forms.cartel_witness(raw, host, variant)
        except (KeyError, ValueError):
            raise VerificationError("checkout_unverified") from None
        if not script:
            raise
        if price is not None and _unit_price({"price": price, "priceCurrency": "USD"}) != _unit_price(offer):
            raise VerificationError("price_unverified")
        # Same control digest as guestBrowser. A hydrated page cannot swap the parent,
        # the selected option or the submit control between read, inspect and open.
        descriptor = ["bigcartel", parent, variant, script, submit, quantity]
        return None, hashlib.sha256(json.dumps(descriptor, separators=(",", ":")).encode()).hexdigest()
    if plan.path != "/cart" or plan.method != "POST" or plan.fields.get("cart[add][id]") != variant:
        raise VerificationError("variant_mismatch")
    return plan, None


def product_read_path(host, path, variant):
    return product_read_target(host, path, variant)[0]


def product_read_target(host, path, variant):
    """Snapshot the pin that authorized the exact GET. Never copy a caller's query."""
    if (isinstance(variant, str) and merchant_controls.SHOPLAZZA_ID.fullmatch(variant)
            and shared_product_path(path) and live.any_item() and enabled("formpost")
            and merchant_controls.allowed(host) and merchant_actions.enabled(host)):
        pin = shoplazza_identity.store_pin(host)
        if pin:
            return path + "?variant=" + variant, pin
    return path, None


def _page_item(raw: bytes, url: str, variant: str, *, rendered=False, replay=False, worker_action=False,
               store_variant=False):
    page = _Discovery(url, variant)
    page.feed(raw.decode("utf-8"))
    page.close()
    path = urlsplit(url).path
    host = urlsplit(url).netloc
    if page.canonical and page.canonical != [url]:
        raise VerificationError("product_url_mismatch")
    if page.options.asks(variant):
        raise VerificationError("product_ambiguous")
    parser = merchant_controls.candidate(raw, url, variant)
    if parser and (replay or merchant_controls.allowed(host) and live.any_item()):
        result = parser(raw, page, variant)
        action = result[-1]
        if store_variant:
            # A pinned host can also sell branded items. Keep each seller
            # proof distinct and never accept a generic form for this GET.
            if not isinstance(action, merchant_actions.Action) or merchant_actions.evidence(action.binding) not in (
                    merchant_actions.STORE_AJAX, merchant_actions.AJAX):
                raise VerificationError("variant_mismatch")
        if isinstance(action, merchant_actions.Action):
            if not replay and not merchant_actions.enabled(host):
                raise VerificationError("checkout_disabled")
            if not worker_action:
                return (*result[:-1], action.binding)
        return result
    if store_variant:
        raise VerificationError("variant_mismatch")
    if not page.products:
        lacks("product")
        raise VerificationError("product_metadata_invalid")
    product, = page.products
    product = product.copy()
    offer = product["offers"].copy()
    product["brand"] = corroborate_brand(page.micro.og, product.get("brand"))
    for node in (product, offer):
        if "sku" in node:
            node["sku"] = exact_sku(node["sku"])
    urls = {url, path}
    if not page.canonical:
        # Never fetch an alias. Accept a www twin as a second witness only for an ID path.
        if (page.native or page.graph.is_listing() or page.micro.og.get("og:url") != [url]
                or page.micro.og.get("og:type") != ["product"]):
            raise VerificationError("product_url_mismatch")
        if host.startswith("www.") and product.get("sku") == variant and path.rstrip("/").endswith("/" + variant):
            urls.add("https://" + host[4:] + path)
        if not any(node.get("url") in urls for node in (product, offer)):
            raise VerificationError("product_url_mismatch")
    if any(node.get("url", url) not in urls for node in (product, offer)):
        raise VerificationError("product_url_mismatch")
    if (product.get("hasVariant") or product.get("isVariantOf") or "eligibleQuantity" in offer
            or "offers" in offer or "lowPrice" in offer or "highPrice" in offer):
        raise VerificationError("product_ambiguous")
    missing = [k for k in ("name", "brand") if not isinstance(product.get(k), str) or not product[k].strip()]
    if missing:
        lacks(*missing)
        raise VerificationError("product_metadata_invalid")
    sku = offer.get("sku", product.get("sku"))
    if not valid_item_id(variant) or not valid_item_id(sku):
        raise VerificationError("variant_mismatch")
    if page.native:
        # A single visible product, even with a matching SKU, does not turn a listing into a product page.
        if page.graph.is_listing() or page.micro.og.get("og:type", ["product"]) != ["product"]:
            raise VerificationError("product_ambiguous")
        if not native_id(variant) or not page.forms or set(page.ids) != {variant} or product.get("sku", sku) != sku:
            raise VerificationError("variant_mismatch")
    else:
        if "@context" not in product:  # Products validates every explicit or inherited schema context.
            raise VerificationError("product_metadata_invalid")
        if sku != variant or page.forms:
            raise VerificationError("variant_mismatch")
    stock = ("InStock", "https://schema.org/InStock", "http://schema.org/InStock")
    if ("availability" in product and product["availability"] not in stock) or offer.get("availability") not in stock:
        if not offer.get("availability"):
            lacks("availability")
        raise VerificationError("out_of_stock" if offer.get("availability") else "product_metadata_invalid")
    minor = _offer_price(offer)
    checkout_path = plan = None
    if page.grouped and not rendered:
        # An exact grouped row proves its price only. Never submit a multi-item form
        # or use a different cart control found elsewhere on the same page.
        raise VerificationError("checkout_unverified")
    if page.native:
        og = page.micro.og
        if og.get("og:url", [url]) != [url] or og.get("og:availability", ["instock"]) != ["instock"]:
            raise VerificationError("product_metadata_invalid")
        if og.get("product:availability", ["in stock"]) not in (["in stock"], ["instock"]):
            raise VerificationError("product_metadata_invalid")
        if "product:price:amount" in og or "product:price:currency" in og:
            amounts, currencies = og.get("product:price:amount", []), og.get("product:price:currency", [])
            if (len(amounts) != 1 or currencies != ["USD"]
                    or _unit_price({"price": amounts[0], "priceCurrency": currencies[0]}) != minor):
                raise VerificationError("price_unverified")
        platform = "bigcommerce"
    else:
        if product.get("sku", sku) != sku:
            # A Big Cartel parent and its one option have distinct IDs. Demand the matching
            # add control as a second witness. No such inference for templates or arbitrary forms.
            if "checkoutPageURLTemplate" in offer or not valid_item_id(product["sku"]):
                raise VerificationError("variant_mismatch")
            plan, checkout_path = _cartel_option(raw, page, product, offer, host, variant, rendered=rendered)
        if "checkoutPageURLTemplate" in offer:
            checkout_path = _checkout_path(host, offer["checkoutPageURLTemplate"], variant)
            platform = "structured"
        elif rendered:
            platform = "render"
        else:
            plan = plan or _cart_plan(raw, host, variant)
            checkout_path = plan.binding
            platform = "form" + plan.method.lower()
    # Only the matched, in-stock item's own unambiguous payment statement is a seller verdict.
    if _card_answer(product) is not True or _card_answer(offer.get("priceSpecification", {})) is not True:
        raise VerificationError("payment_method_unsupported")
    cards = _card_answer(offer)
    if cards is False:
        raise StoreSide("card_not_accepted")
    if cards is None:
        raise VerificationError("payment_method_unsupported")
    return platform, product["name"], product["brand"], minor, sku, checkout_path


def _require_fallback(raw, url, host, variant):
    """An absent Woo API alone proves nothing about the HTML platform or item."""
    page = _Page(url, variant)
    page.feed(raw.decode("utf-8"))
    page.close()
    if page.graph.is_listing() or len(page.products) != 1:
        raise VerificationError("store_response_invalid")
    product, = page.products
    offer = product["offers"]
    if page.native or (exact_sku(product.get("sku", variant)) == variant
                       and exact_sku(offer.get("sku", product.get("sku"))) == variant):
        return  # The normal selector still checks every price, payment and URL constraint.
    if (page.canonical != [url] or not page.big_cartel or exact_sku(offer.get("sku")) != variant
            or not valid_item_id(product.get("sku")) or product["sku"] == variant):
        raise VerificationError("store_response_invalid")
    _cartel_option(raw, page, product, offer, host, variant, rendered=True)


def binding_id(platform, host, path, variant, sku, name, brand, checkout_path, choices=()):
    binding = [platform, host, path, variant, sku, name, brand]
    if checkout_path:
        binding.append(checkout_path)
    if choices:
        # The shop can turn an option into another one under the same ID. That is not what the buyer approved.
        binding.append([[c["name"], c["value"]] for c in choices])
    if platform in browser_cart.STRATEGIES:
        return platform + "." + hashlib.sha256(json.dumps(
            binding, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    return platform + "." + hashlib.sha256(json.dumps(binding).encode()).hexdigest()


def _renderable_shell(page, raw):
    # Discovery and exact inspection may render an empty app, never a failed
    # product proof, a listing, an account page or an anti-bot challenge.
    return (not page.native and not page.forms and not page.products and not page.graph.is_listing()
            and not page.articles and not page.contexts and not page.grouped
            and (not page.canonical or page.canonical == [page.url])
            and page.micro.og.get("og:url", [page.url]) == [page.url]
            and b"<script" in raw.lower()
            and not re.search(rb"""captcha|challenge-platform|cf-chl-|type\s*=\s*["']?password\b""", raw, re.I))


async def _select_page(raw, url, host, path, variant, original, *, api_absent=False, store_variant=False):
    if store_variant:
        # An ignored selector, different seller or shell cannot fall back to the default page.
        return _page_item(raw, url, variant, store_variant=True), None
    # A shell may lack product data. Any product data it DOES expose still binds.
    mode = browser_cart.strategy()
    if (not mode or (original and original not in browser_cart.STRATEGIES)
            or (live.any_item() and merchant_controls.allowed(host) and merchant_controls.candidate(raw, url, variant))):
        return _page_item(raw, url, variant), None
    if original and original != mode:
        raise ValueError()
    page = _Discovery(url, variant)
    page.feed(raw.decode("utf-8"))
    page.close()
    if page.options.asks(variant):
        raise VerificationError("product_ambiguous")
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
    elif not _renderable_shell(page, raw):
        raise ValueError()
    try:
        result, observed = await browser_cart.inspect_product(
            host, path, variant, timeout=3, **({"api_absent": True} if api_absent is True else {}))
    except (ValueError, KeyError, TypeError):
        raise VerificationError("checkout_unverified") from None
    if static and static[1:5] != result[1:5]:
        raise ValueError()
    if static and static[5] is not None and static[5] != result[5]:
        raise VerificationError("checkout_unverified")
    return result, observed


async def _require_evidence_storage(variant: str) -> None:
    # Both 318 evidence and 332 outcome writeback must preserve the ID. An unwritable
    # outcome is permanently skipped. PostgreSQL needs 334; SQLite ignores VARCHAR widths.
    if IS_POSTGRES and len(variant) > 20:
        ready = await database.fetch_val(
            """SELECT count(*) FROM information_schema.columns
                WHERE table_schema='public'
                  AND ((table_name='a2a_shopify_link_evidence' AND is_nullable='NO')
                    OR (table_name='agenpaz_order_outcomes' AND is_nullable='YES'))
                  AND column_name IN ('product_id', 'variant_id')
                  AND data_type='character varying' AND character_maximum_length = 64"""
        )
        if ready != 4:
            raise VerificationError("checkout_disabled")
    await database.fetch_one("SELECT purchase_id, shop_domain, click_id FROM a2a_shopify_link_evidence WHERE 1=0")


async def _woo_choices(started, host, url, path, product, observed) -> Options:
    """The options of the product that this link names. Two reads: the product, then all its options at once."""
    parent = woo_options.parent(product, url)
    name, brands = _printed_name(parent.name), _woo_brands(product, url)
    raw, listed = await _woo_read(started, host, woo_options.listing_path(parent))
    variants = woo_options.listing(raw, parent, url)
    ids = tuple(v["variant_id"] for v in variants)
    await _require_evidence_storage(max(ids, key=len))
    sellers = [resolve_seed_seller_identity(brand=brand, domain=host)["merchant_id"] for brand in brands]
    for brand, seller in zip(brands, sellers):
        await policy.require_seller(host, seller, brand=brand, market="US")
    # Refused for the same rows as naming any one of these options is.
    await live._index_exclusion(live.Store(host, host, "", sellers[0]), path, ids, (parent.item, *ids),
                                path=path.rstrip("/"), market="US")
    if not live._public_host(host, existing=True, dynamic=True):
        raise PurchaseRefused("row_variant_unverified")
    options = Options("woocommerce", "USD", name, variants, min(observed, listed), started)
    options.require_fresh()
    return options


def require_current_preview(host, item, pin):
    """Recheck the original proof after asynchronous policy work and just before publication."""
    item.require_fresh()
    store = item.platform == "formpost" and (
        isinstance(item, Options) or merchant_actions.evidence(item.checkout_path) == merchant_actions.STORE_AJAX)
    if not store and item.platform != "shopline":
        return
    if (not live.any_item() or not enabled(item.platform) or not merchant_controls.allowed(host)
            or not live._public_host(host, existing=True, dynamic=True)
            or (store and (not merchant_actions.enabled(host) or not pin or pin != shoplazza_identity.store_pin(host)))):
        raise unverified("checkout_disabled")


async def _store_choices(started, observed, host, path, pin, choices):
    seller = resolve_seed_seller_identity(brand=choices.seller, domain=host)["merchant_id"]
    await _require_evidence_storage(max(choices.ids, key=len))
    await policy.require_seller(host, seller, brand=choices.seller, market="US", unknown_brand=True)
    # Check every parent, UUID and SKU as for the subsequent exact read.
    await live._index_exclusion(live.Store(host, host, "", seller), path, choices.ids, choices.ids,
                                path=path.rstrip("/"), market="US")
    options = Options("formpost", "USD", choices.title, choices.variants, observed, started)
    require_current_preview(host, options, pin)
    return options


def _discovered_id(raw: bytes, url: str, woo: bool, *, allow_shell=False) -> str | merchant_controls.StoreChoices | None:
    """Extract one candidate for exact verification or a list that cannot open a purchase."""
    if woo:
        product = woo_options.named(raw)
        if type(product.get("id")) is not int:
            raise VerificationError("product_metadata_invalid")
        candidate = str(product["id"])
        if not native_id(candidate) or product.get("permalink", "").rstrip("/") != url.rstrip("/"):
            raise VerificationError("product_url_mismatch")
        return candidate
    page = _Discovery(url)
    page.feed(raw.decode("utf-8"))
    page.close()
    if allow_shell and _renderable_shell(page, raw):
        # Leave the ID unresolved only for a genuinely empty shell. Partial
        # item evidence or choices cannot be replaced with a rendered default.
        if (any(k.startswith("product:") or k in ("og:brand", "og:availability") for k in page.micro.og)
                or re.search(rb"<(?:form|input|select|textarea)\b|\b(?:itemprop|data-product-(?:sku|id)|"
                             rb"data-variant-id|data-sku)\s*=", raw, re.I)
                or any(n.get("@type") not in ("WebPage", "WebSite", "Organization", "BreadcrumbList")
                       for n in page.graph.nodes)):
            raise VerificationError("product_ambiguous")
        return None
    if not page.canonical and not page.native and not page.forms and len(page.products) == 1:
        # Some independent item pages publish the same exact address in OG and Offer.URL
        # instead of a canonical link. This is a discovery hint only. The normal selector
        # still has to prove the full form, seller and price before returning a choice.
        target = urlsplit(url)
        sku = exact_sku(page.products[0].get("sku"))
        offer = page.products[0].get("offers")
        if (native_id(sku) and target.path == "/product/" + sku and page.micro.og.get("og:url") == [url]
                and isinstance(offer, dict) and offer.get("URL") == url and not page.graph.is_listing()
                and not page.options.asks(None) and live.any_item() and merchant_controls.allowed(target.netloc)
                and merchant_controls.candidate(raw, url, sku) is merchant_controls.selected_form):
            return sku
    if page.canonical != [url]:
        raise VerificationError("product_url_mismatch")
    host = urlsplit(url).netloc
    ids = page.micro.og.get("product:retailer_item_id", [])
    if (not page.products and len(ids) == 1 and live.any_item() and merchant_controls.allowed(host)
            and merchant_actions.enabled(host) and b"<spz-product-form" in raw
            and merchant_controls.candidate(raw, url, ids[0]) is merchant_controls.selected_form):
        if page.options.open == "list" and enabled("formpost"):
            return merchant_controls.shoplazza_choices(raw, page, ids[0])
        if not page.options.asks(None):
            # A retailer ID can also be a parent. Require the sole variant and the pinned action.
            merchant_controls.selected_form(raw, page, ids[0], discover_store=True)
            return ids[0]
    if page.options.asks(None):
        # The page's data names the store's default. The buyer has not chosen it.
        raise VerificationError("product_ambiguous")
    if not page.products:
        raise VerificationError("product_metadata_invalid")
    if len(page.products) != 1 or page.graph.is_listing():
        raise VerificationError("product_ambiguous")
    if page.native:
        if not page.ids or len(set(page.ids)) != 1 or not native_id(page.ids[0]):
            raise VerificationError("product_ambiguous")
        return page.ids[0]
    product = page.products[0]
    offer = product["offers"]
    if not isinstance(offer, dict):
        raise VerificationError("product_ambiguous")
    if (live.any_item() and enabled("shopline") and merchant_controls.allowed(host)
            and merchant_controls.SHOPLINE.fullmatch(host) and shared_product_path(urlsplit(url).path)
            and (b"<theme-product-detail" in raw or b"__PRELOAD_STATE__.product=" in raw)):
        return merchant_controls.shopline_hint(raw, page, offer)
    sku = offer.get("sku", product.get("sku"))
    if not valid_item_id(sku):
        raise VerificationError("variant_mismatch")
    return sku


async def select(host: str, url: str, variant: str | None, quantity: int, *, existing: bool = False,
                 discover: bool = False, api_absent: bool = False,
                 original_platform: str | None = None, woo_only: bool = False) -> live.Selection | Options:
    try:
        path = urlsplit(url).path
        if (url != f"https://{host}{path}" or len(path) > 200 or type(quantity) is not int or quantity != 1
                or (discover and (existing or original_platform or variant is not None or not live.any_item()
                                  or not product_page(path)))
                or ("/products/" in path.lower() and (discover or not native_id(variant))
                    and (not api_absent or not shared_product_path(path)))
                or (not discover and not (native_id(variant) or page_id(url, variant)))
                or not live._public_host(host, existing=True, dynamic=True)):
            raise ValueError()
        woo = (discover or native_id(variant)) and woo_path(url) and (
            enabled("woocommerce") if not existing else original_platform == "woocommerce")
        read_pin = None
        if woo_only and not woo:
            raise VerificationError("variant_mismatch")
        if woo:
            # woo_path restricts the slug to lowercase letters, digits and hyphens.
            suffix = "?slug=" + path.strip("/").split("/")[-1] if discover else "/" + variant
            fetch_path, mime = "/wp-json/wc/store/v1/products" + suffix, "application/json"
        elif product_page(path) and (existing or page_enabled() or enabled("bigcommerce")):
            fetch_path, read_pin = product_read_target(host, path, variant)
            mime = "text/html"
        else:
            raise VerificationError("checkout_disabled")
        if not discover:
            await _require_evidence_storage(variant)
        # Under live.ANY_ITEM an indexed item takes this read too (the index is read below for exclusions only).
        if not live.any_item() and await live._known(live.PublicHost(host, True), path, variant, variant,
                                                     path=path.rstrip("/")):
            raise ValueError()
        discovery_pin = shoplazza_identity.store_pin(host) if discover and api_absent else None
        started = time.monotonic()
        related = []
        fallback = False
        try:
            try:
                raw, observed = await _within_budget(started, _read, host, fetch_path, mime)
            except _NoStoreApi:
                fallback = True
                if existing or woo_only or not woo or not page_enabled() or not product_page(path):
                    raise
                woo = False
                raw, observed = await _within_budget(started, _read, host, path, "text/html")
        except (VerificationError, PurchaseRefused):
            raise
        except (ValueError, KeyError, TypeError, httpx.NetworkError):
            raise VerificationError("store_response_invalid") from None
        parent = chosen = None
        try:
            if discover:
                if woo:
                    product = woo_options.named(raw)
                    if product.get("type") == "variable":
                        return await _woo_choices(started, host, url, path, product, observed)
                variant = _discovered_id(raw, url, woo, allow_shell=not fallback and bool(browser_cart.strategy()))
                if isinstance(variant, merchant_controls.StoreChoices):
                    if (not discovery_pin or discovery_pin != shoplazza_identity.store_pin(host)
                            or not shared_product_path(path)):
                        raise VerificationError("checkout_disabled")
                    return await _store_choices(started, observed, host, path, discovery_pin, variant)
                if variant is None:
                    # Discovery supplies no price and cannot authorize a cart. The exact-ID
                    # inspect below must succeed under the same deadline and seller policy.
                    variant = await _within_budget(
                        started, browser_cart.discover_product, host, path,
                        **({"api_absent": True} if api_absent is True else {}))
                await _require_evidence_storage(variant)
                if woo:
                    # A slug result is a hint. Require the same exact-ID proof as create.
                    raw, observed = await _woo_read(started, host, "/wp-json/wc/store/v1/products/" + variant)
            kind = json.loads(raw, object_pairs_hook=unique_pairs).get("type") if woo and not discover else None
            if kind == "variable" and live.any_item():
                raise VerificationError("variant_mismatch")  # The product itself. The buyer has not picked an option.
            if kind == "variation" and (existing or live.any_item()):
                platform, checkout_path, sku = "woocommerce", None, None
                product, parent, chosen, whole, read_at = await _woo_option(started, host, url, raw, variant)
                observed = min(observed, read_at)
                name, minor = parent.name, chosen.minor
                brand, *others = _woo_brands(product, url)
                related.extend(others)
            elif woo:
                platform, checkout_path = "woocommerce", None
                name, brand, minor, sku = _woo(raw, url, variant, related=related)
            else:
                if fallback:
                    _require_fallback(raw, url, host, variant)
                item, rendered_at = await _within_budget(
                    started, _select_page, raw, url, host, path, variant, original_platform,
                    store_variant=read_pin is not None,
                    **({"api_absent": True} if api_absent is True else {}))
                if not discover and not fallback and (fetch_path, read_pin) != product_read_target(host, path, variant):
                    raise VerificationError("variant_mismatch")
                platform, name, brand, minor, sku, checkout_path = item
                if rendered_at is not None:
                    observed = min(observed, rendered_at)
                    if not live._fresh(rendered_at):
                        raise VerificationError("store_response_stale")
        except (StoreSide, VerificationError):
            raise
        except (ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError):
            raise VerificationError("product_metadata_invalid") from None
        if (existing and platform != original_platform) or (not existing and not enabled(platform)):
            raise VerificationError("checkout_disabled")
        if (not 0 < minor < 10**10 or any(not isinstance(v, str) or not v.strip() or len(v) > 255
                                         or not v.isprintable() for v in (name, brand))):
            raise ValueError()
        for alternate in related:
            other = resolve_seed_seller_identity(brand=alternate, domain=host)["merchant_id"]
            await policy.require_seller(host, other, brand=alternate, worker=existing, market="US")
        seller = resolve_seed_seller_identity(brand=brand, domain=host)["merchant_id"]
        if merchant_actions.evidence(checkout_path) == merchant_actions.STORE_AJAX:
            await policy.require_seller(host, seller, brand=brand, worker=existing, market="US", unknown_brand=True)
        else:
            await policy.require_seller(host, seller, brand=brand, worker=existing, market="US")
        store_id = binding_id(platform, host, path, variant, sku, name, brand, checkout_path,
                              chosen.choices if chosen else ())
        store = live.Store(host, host, store_id, seller)
        if live.any_item():
            # One item can have two IDs: the form's, which the cart takes, and the SKU that the page prints. The index
            # may know it by either one. A Woo SKU is the shop's own text, and never an ID here.
            both = (variant, sku) if not woo and sku != variant and valid_item_id(sku) else variant
            if isinstance(sku, tuple):
                # Every parent, merchant SKU and selected ID must clear exclusions.
                both = tuple(dict.fromkeys((variant, *sku)))
            await live._index_exclusion(store, path, both, (parent.item, variant) if parent else both,
                                        path=path.rstrip("/"), market="US", worker=existing)
            if not live._public_host(host, existing=True, dynamic=True):
                raise ValueError()
        elif (not live._public_host(host, existing=True, dynamic=True)
                or await live._known(store, path, variant, parent.item if parent else variant, path=path.rstrip("/"))):
            raise ValueError()
        # Keep the original binding stable for worker rechecks of previously opened Woo purchases.
        display = _printed_name(name, woo)
        picture = None
        if live.product_image() and not existing:
            picture = await _picture(started, *(
                (live_product_picture.woo_option_picture, raw, whole, parent) if parent
                else (live_product_picture.woo_picture, raw) if woo
                else (live_product_picture.page_picture, raw, url, variant)))
        result = live.Selection(store, variant, path, variant, 1, minor, 1, brand, display,
                                chosen.title if chosen else None,
                                observed, started, platform, sku[-1] if isinstance(sku, tuple) else sku,
                                checkout_path, image_url=picture)
        if discover:
            require_current_preview(host, result, discovery_pin)
        else:
            result.require_fresh()
        if not woo and not existing:
            promotion_preview.remember(url, raw)
        return result
    except PurchaseRefused:
        raise
    except VerificationError as exc:
        raise unverified(exc.code) from None
    except (asyncio.TimeoutError, httpx.TimeoutException):
        raise unverified("store_timeout") from None
    except StoreSide as exc:
        await verdicts.record_negative(host, "US", exc.reason, source="checkout" if existing else "first_sight",
                                       product=verdicts.item_ref(host, path, variant))
        if exc.reason == "card_not_accepted":
            raise unverified("payment_method_unsupported") from None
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
    if selection.platform == "shoplinedomain":
        pin = merchant_controls.domain_pin(host)
        if (not pin or not enabled(selection.platform) or not live.any_item() or not merchant_controls.allowed(host)
                or not merchant_controls.NUMBER.fullmatch(selection.variant_id) or pin != selection.checkout_path):
            return None
        return f"https://{host}/cart/{selection.variant_id}:1?pvt_click_id={click_id}"
    if selection.platform == "shopline":
        if (not enabled("shopline") or not live.any_item() or not merchant_controls.allowed(host)
                or not merchant_controls.SHOPLINE.fullmatch(host)
                or not merchant_controls.NUMBER.fullmatch(selection.variant_id)
                or selection.checkout_path != f"/cart/{selection.variant_id}:1"):
            return None
        return f"https://{host}{selection.checkout_path}?pvt_click_id={click_id}"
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

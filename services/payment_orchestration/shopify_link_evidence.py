"""Unindexed Shopify selections. A read-only Storefront proof followed by purchase-scoped evidence.

Installed shops use a private binding. Public reads require US store admission and pinned DNS.
Neither branch fetches the product page. Only an installed shop receives its own credential.
Only a truly unseen item may take this path. A failed proof is a refusal, never a catalog fallback.

With AGENPAZ_LIVE_ANY_ITEM_ANY_MARKET on (default off), a dynamic (AgenPaz) public read takes ANY item, indexed or
not, and any market the A2A rail serves in a currency the provider's token step reads: the live read is the only
price, variant, stock and currency source, and the index is read for exclusion signals only (`_index_exclusion`).
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import email.utils
import json
import os
import re
import time
from typing import Any, Callable, Mapping, Optional

import httpx

from db.database import IS_POSTGRES, database
from db.reap_agentic_ledger import amount_minor_or_none
from services import pinned_fetch, reap_cart_link, tierb_cart_link_merchants
from services.merchant_store_service import parse_api_credentials
from services.payment_orchestration import a2a_markets, a2a_shipping_address, agenpaz_eligibility, shopify_us_preview, store_system
from services.payment_orchestration.pinned_store_transport import _PinnedTransport
from services.payment_orchestration.storefront_contract import noted, unverified
from services.reap_agentic_purchase import PurchaseRefused
from services.seller_admission import exclusion_check as sx
from services.shopify_domain import normalize_myshopify_domain
from services.shopify_variant_identity import clean_variant_title
from services.text_normalization.display_text import clean_product_name


PREFIX = "shopify_live:v1:"
OTHER_PREFIX = "storefront_live:v1:"
LIVE_PREFIXES = (PREFIX, OTHER_PREFIX)
_SWITCH = "AGENT_PURCHASE_LINK_LIVE_SHOPIFY_ENABLED"
_STORES = "AGENT_PURCHASE_LINK_LIVE_SHOPIFY_STORES"
_PUBLIC_SWITCH = "AGENT_PURCHASE_LINK_PUBLIC_SHOPIFY_ENABLED"
# A dot cannot appear in a configured installation ID. The worker can unambiguously
# tell which proof to repeat, even after new starts are turned off.
_PUBLIC_ID = "sf."
_VERSION = "2026-04"
_FRESH_SECONDS = 15
_ID = re.compile(r"[A-Za-z0-9_-]{1,96}")
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
# A product page's name, as the item page takes it (db/agent_product_selections `_PRODUCT_URL`): a store may use "_",
# and a "-" at either end. Never longer than the evidence row's `handle` column.
_HANDLE = re.compile(r"[a-z0-9_-]{1,200}")
_VARIANT = re.compile(r"[1-9][0-9]{0,19}")
_QUERY_TEMPLATE = """
query LinkSelection($id: ID!) @inContext(country: US) {
  shop { $shopIdentity primaryDomain { host } }
  localization { country { isoCode currency { isoCode } } }
  node(id: $id) {
    __typename
    ... on ProductVariant {
      id title availableForSale currentlyNotInStock requiresShipping requiresComponents
      $inventory quantityRule { minimum increment maximum }
      quantityPriceBreaks(first: 1) { nodes { minimumQuantity } }
      price { amount currencyCode }
      product { id handle title vendor onlineStoreUrl availableForSale requiresSellingPlan }
    }
  }
}
"""


# The installed-shop query additionally requires the inventory scope.
_QUERY = _QUERY_TEMPLATE.replace("$shopIdentity", "").replace("$inventory", "quantityAvailable")
_PUBLIC_QUERY = _QUERY_TEMPLATE.replace("$shopIdentity", "id name").replace("$inventory", "")

#: Default off. On: a dynamic public read takes any item (indexed or not) and any served market (`market_currency`).
ANY_ITEM = "AGENPAZ_LIVE_ANY_ITEM_ANY_MARKET"
# Default off. Both modes require the selected-link evidence column (migration 345).
SELECTED_US_URL = "AGENPAZ_SHOPIFY_SELECTED_US_URL_ENABLED"
_US_PROOF = "explicit_variant_v1"
#: The public read in the buyer's market: the store's own country context, its presentment currency, and every
#: variant of the product (the buyer picks one; the order re-proves the pick alone): one page of at most
#: `_VARIANTS_PAGE`, with whether another follows (`_buyable_ids` reads a list only when it is whole).
_VARIANTS_PAGE = 50
_MARKET_QUERY = (_PUBLIC_QUERY
                 .replace("query LinkSelection($id: ID!) @inContext(country: US) {",
                          "query LinkSelection($id: ID!, $country: CountryCode!) @inContext(country: $country) {")
                 .replace("product { id handle title vendor onlineStoreUrl availableForSale requiresSellingPlan }",
                          "product { id handle title vendor onlineStoreUrl availableForSale requiresSellingPlan\n"
                          f"        variants(first: {_VARIANTS_PAGE}) {{ pageInfo {{ hasNextPage }}"
                          " nodes { id title availableForSale currentlyNotInStock price { amount currencyCode }"
                          " selectedOptions { name value } } } }"))
assert "$country" in _MARKET_QUERY and f"variants(first: {_VARIANTS_PAGE}) {{ pageInfo {{ hasNextPage }} nodes" in _MARKET_QUERY
_OPTIONS_QUERY = """
query LinkOptions($handle: String!, $country: CountryCode!) @inContext(country: $country) {
  shop { id name primaryDomain { host } }
  localization { country { isoCode currency { isoCode } } }
  product(handle: $handle) {
    id handle title vendor onlineStoreUrl availableForSale requiresSellingPlan
    variants(first: 50) { pageInfo { hasNextPage }
      nodes { id title availableForSale currentlyNotInStock price { amount currencyCode }
        selectedOptions { name value } }
    }
  }
}
"""
#: Which picture each variant of a product answers, by the picture's id alone (`variant_pictures`). Never part of a read
#: that sells anything.
_PICTURES_QUERY = """
query LinkPictures($handle: String!, $country: CountryCode!) @inContext(country: $country) {
  product(handle: $handle) {
    id handle featuredImage { id }
    variants(first: 250) { pageInfo { hasNextPage }
      nodes { id image { id } selectedOptions { name value } }
    }
  }
}
"""
#: Default off. On: the read also asks for the picture of the variant and of its product, for the AgenPaz page
#: (`_picture`). Decoration only: it never refuses a selection and nothing about price, stock or seller reads it.
PRODUCT_IMAGE = "AGENPAZ_LIVE_PRODUCT_IMAGE_ENABLED"
#: Resized by the store's own CDN: a store's original can be larger than the page's gateway takes (2 MiB).
_PICTURE = "{ url(transform: {maxWidth: 640, maxHeight: 640}) }"
_MAX_BODY = 32768
_MARKET_MAX_BODY = 65536


def _canonical(host: str) -> str:
    """The host every policy check runs on (agenpaz_eligibility.policy_host): one `www.` folded."""
    return agenpaz_eligibility.policy_host(host) or host


def any_item() -> bool:
    return os.getenv(ANY_ITEM) == "1"


def _us_url_enabled(preview: Optional[shopify_us_preview.Grant] = None) -> bool:
    if not any_item():
        return False
    if preview is not None:
        return os.getenv(SELECTED_US_URL) == "preview" and preview.active()
    # Never fall back to the broad create/worker mode with any trial configuration,
    # even an empty or malformed one. Outstanding localized proofs need review before switching.
    return (os.getenv(SELECTED_US_URL) == "1"
            and shopify_us_preview.GRANT not in os.environ and shopify_us_preview.SCOPE not in os.environ)


#: Known items enter the live path too (default off; needs ANY_ITEM): a create naming our catalog's product_key, and a
#: product selection's pick, are read live like a product link. The catalog row is a pointer only (host, page, variant
#: hint); price, currency, variant and stock come from the live read; no answer is a refusal, never a stored price.
KNOWN_ITEM = "AGENPAZ_KNOWN_ITEM_LIVE_ENTRY"


def known_item_live() -> bool:
    return any_item() and os.getenv(KNOWN_ITEM) == "1"


def product_image() -> bool:
    return os.getenv(PRODUCT_IMAGE) == "1"


def _with_pictures(query: str) -> str:
    """A variant read (`_QUERY`, `_PUBLIC_QUERY`, `_MARKET_QUERY`) that also asks for the two pictures."""
    asked = query.replace("product { id handle ", f"image {_PICTURE}\n      product {{ featuredImage {_PICTURE} id handle ")
    assert asked.count(_PICTURE) == 2
    return asked


def _only_picture_errors(errors: Any) -> bool:
    """Whether every error of an answer is about a picture `_with_pictures` asked for. An error without a path, of
    another shape or about any other field is the read's own: False."""
    return isinstance(errors, list) and bool(errors) and all(
        isinstance(e, dict) and isinstance(e.get("path"), list)
        and (e["path"][:2] == ["node", "image"] or e["path"][:3] == ["node", "product", "featuredImage"])
        for e in errors)


def market_currency(market: Any) -> Optional[str]:
    """The currency a live purchase in `market` is priced in, or None when the market is not served
    (a2a_markets.served_markets: on, and in a currency the provider's token step reads)."""
    code = str(market or "").strip().upper()
    return a2a_markets.currency_for(code) if code in a2a_markets.served_markets() else None


@dataclass(frozen=True)
class PublicHost:
    merchant_domain: str
    dynamic: bool = False


@dataclass(frozen=True)
class Store:
    merchant_domain: str
    shop_domain: str
    store_id: str
    merchant_id: str


@dataclass(frozen=True)
class Selection:
    store: Store
    product_id: str
    handle: str
    variant_id: str
    quantity: int
    unit_minor: int
    available: int
    brand: str
    product_name: str
    variant_title: Optional[str]
    observed_at: int
    started: float = field(repr=False)
    platform: str = "shopify"
    checkout_sku: Optional[str] = None
    checkout_path: Optional[str] = None
    #: The live read's presentment currency (USD unless read in another market under `ANY_ITEM`).
    currency: str = "USD"  # market-default-ok: the dial-off lane (#3164) is US/USD by contract; ANY_ITEM passes the purchase's own
    #: Under `ANY_ITEM`: every live variant of the product (id, title, options, price, availability), for the buyer.
    variants: tuple = field(default=(), compare=False, repr=False)
    #: Under `ANY_ITEM`: the raw id of every variant node the read does not mark unavailable, whatever its price,
    #: currency or id spelling (`variants` leaves some out); None when the list may not be whole (`_buyable_ids`).
    buyable_ids: Optional[frozenset] = field(default=None, compare=False, repr=False)
    #: Under `PRODUCT_IMAGE`: the picture that is surely of this variant (`_picture`), else None.
    image_url: Optional[str] = field(default=None, compare=False, repr=False)
    #: Set only when `image_url` is None because the store answered its MAIN picture for the variant, which it also does
    #: for a variant without one: `live_product_picture.for_purchase` asks the store which it is.
    main_image_url: Optional[str] = field(default=None, compare=False, repr=False)
    localized_us: bool = False
    # A trial observation stays nonbinding even if settings change before it is consumed.
    preview_only: bool = False

    @property
    def product_key(self) -> str:
        prefix = PREFIX if self.platform == "shopify" else OTHER_PREFIX
        return f"{prefix}{self.store.store_id}:{self.product_id}"

    @property
    def variant_key(self) -> str:
        return f"{self.product_key}:{self.variant_id}"

    @property
    def facts(self) -> dict:
        return {"currency": self.currency, "our_price_minor": self.unit_minor,
                "product_name": self.product_name, "variant_title": self.variant_title}

    def require_fresh(self, margin: int = 0) -> None:
        if (not 0 <= time.monotonic() - self.started <= _FRESH_SECONDS - margin
                or not _fresh(self.observed_at, margin)):
            raise PurchaseRefused("row_price_stale")


def _fresh(timestamp: int, margin: int = 0) -> bool:
    return -2 <= time.time() - timestamp <= _FRESH_SECONDS - margin


def _installations() -> Optional[list[Store]]:
    """An empty list has no installed bindings. Invalid operator config blocks both paths."""
    try:
        raw = json.loads(os.getenv(_STORES, "[]"))
        if not isinstance(raw, list) or len(raw) > 50:
            return None
        stores = [Store(**value) for value in raw]
        for store in stores:
            if (not _ID.fullmatch(store.store_id) or not _ID.fullmatch(store.merchant_id)
                    or len(store.merchant_id) > 50  # the attribution ledger's merchant_id bound
                    or not _HOST.fullmatch(store.merchant_domain) or len(store.merchant_domain) > 253
                    or store.merchant_domain.startswith("www.")
                    or normalize_myshopify_domain(store.shop_domain) != store.shop_domain
                    or not store.shop_domain):
                return None
        if any(len({getattr(s, key) for s in stores}) != len(stores)
               for key in ("merchant_domain", "shop_domain", "store_id")):
            return None
        return stores
    except (ValueError, TypeError, AttributeError):
        return None


def configured_store(host: str, *, existing: bool = False) -> Optional[Store]:
    if not existing and os.getenv(_SWITCH) != "1":
        return None
    return next((s for s in _installations() or [] if s.merchant_domain == host), None)


def _public_host(host: str, *, existing: bool = False, dynamic: bool = False) -> bool:
    if not existing and os.getenv(_PUBLIC_SWITCH) != "1":
        return False
    # A dynamic grant requires separate checkout evidence before the first store read.
    # Never downgrade a configured installation to a credential-free read.
    try:
        bindings = _installations()
        # A dynamic page host is also checked folded: an installed store's `www.` twin is still that store.
        spellings = {host, agenpaz_eligibility.policy_host(host)} if dynamic else {host}
        if bindings is None or any(h in (b.merchant_domain, b.shop_domain) for b in bindings for h in spellings):
            return False
        if dynamic:
            return agenpaz_eligibility.page_host_ok(host)
        return any(m.domain == host and m.market == "US" for m in tierb_cart_link_merchants.load_merchants())
    except (ValueError, OSError):
        return False


def link_source(host: str, *, dynamic: bool = False) -> Optional[Store | PublicHost]:
    installed = configured_store(host)
    if installed is not None:
        return installed
    return PublicHost(host, dynamic) if _public_host(host, dynamic=dynamic) else None


async def _store_token(store: Store) -> str:
    # Exact, unique active installation. No primary-store fallback, admin token, token rotation,
    # global Storefront credential or request-supplied endpoint.
    rows = await database.fetch_all(
        """SELECT store_id, merchant_id, platform, domain, status, api_key
             FROM merchant_stores
            WHERE store_id = :id OR (status = 'active' AND lower(trim(domain)) IN (:shop, :host, :www))
            LIMIT 2""",
        {"id": store.store_id, "shop": store.shop_domain, "host": store.merchant_domain,
         "www": "www." + store.merchant_domain},
    )
    if len(rows) != 1:
        raise PurchaseRefused("not_available_on_this_rail")
    row = rows[0]
    if (row["store_id"], row["merchant_id"], row["platform"], row["domain"], row["status"]) != (
            store.store_id, store.merchant_id, "shopify", store.shop_domain, "active"):
        raise PurchaseRefused("not_available_on_this_rail")
    creds = parse_api_credentials(row["api_key"])
    token = creds.get("storefront_access_token")
    if (not isinstance(token, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{16,256}", token)
            or token.startswith(("shpat_", "shpca_", "shpss_", "shpsa_"))
            or token == creds.get("access_token")):
        raise PurchaseRefused("not_available_on_this_rail")
    return token


async def _known(store: Store | PublicHost, handle: str, variant: str, product_id: Optional[str] = None,
                 *, path: Optional[str] = None, dynamic: bool = False) -> bool:
    """Tombstones, incomplete seeds, foreign catalog owners and conflicting IDs all count as known.

    This check only disqualifies the new path. Existing listings still have to pass every original
    resolver, availability, seller and offer check. Recheck after the remote read with both native IDs.
    A `www.` page host is matched as its canonical host, so its index rows under either spelling are found.
    """
    canonical = agenpaz_eligibility.policy_host(store.merchant_domain) or store.merchant_domain
    # Scope the boundary match to dynamic Shopify. Installed, legacy public and non-Shopify
    # checks retain their existing matching rules. After resolution we have a Store instead
    # of a PublicHost, so the caller carries the dynamic bit through the second check.
    exact = path is None and (store.dynamic if isinstance(store, PublicHost) else dynamic)
    params = {"host": canonical, "www": "www." + canonical, "vid": variant}
    if exact:
        params.update(_page_patterns(_index_page(None, handle)))
    else:
        params["path"] = "%" + _like((path or "/products/" + handle).lower()) + "%"

    def matches(column: str) -> str:
        return _page_predicate(column) if exact else f"lower({column}) LIKE :path ESCAPE '\\'"

    if await database.fetch_one(
        f"""SELECT 1 FROM external_product_seeds
            WHERE lower(trim(domain)) IN (:host, :www) AND
                  ({matches('canonical_url')} OR {matches('destination_url')}
                   OR attached_variant_id = :vid)
            LIMIT 1""", params,
    ):
        return True
    return bool(await database.fetch_one(
        f"""SELECT 1 FROM catalog_products p
            WHERE (lower(trim(p.source_domain)) IN (:host, :www, :shop) OR p.merchant_id = :merchant)
              AND ({matches('p.canonical_url')} OR p.source_product_id IN (:pid, :pgid)
                   OR EXISTS (SELECT 1 FROM catalog_skus s WHERE s.product_key = p.product_key
                                AND (s.source_variant_id IN (:vid, :vgid) OR s.source_variant_id LIKE :suffix ESCAPE '\\')))
            LIMIT 1""",
        {**params, "shop": store.shop_domain if isinstance(store, Store) else store.merchant_domain,
         "merchant": store.merchant_id if isinstance(store, Store) else None, "pid": product_id,
         "pgid": "gid://shopify/Product/" + (product_id or ""), "vgid": "gid://shopify/ProductVariant/" + variant,
         "suffix": "%:" + _like(variant)},
    ))


_INDEX_EXCLUSION_ROWS = 200


def _like(text: str) -> str:
    """`text` for a LIKE pattern (ESCAPE '\\'): its own %, _ and \\ match only themselves."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _index_page(path: Optional[str], handle: str) -> str:
    """The item's page path as stored URLs end with it: lower case, no trailing slash. A Shopify item is its
    /products/<handle> (any locale or collection prefix before it is matched by the caller's leading %)."""
    page = (path or "/products/" + handle).strip().lower().rstrip("/")
    match = re.search(r"/products/[^/?#]+$", page)
    return match.group(0) if match else page


def _page_patterns(page: str) -> dict[str, str]:
    """Match a whole product handle, with a possible locale/collection prefix or URL suffix."""
    pattern = "%" + _like(page)
    return {"end": pattern, "slash": pattern + "/%", "query": pattern + "?%", "fragment": pattern + "#%"}


def _page_predicate(column: str) -> str:
    # Only static SQL column names. All page values remain bound parameters.
    return "(" + " OR ".join(
        f"lower(trim({column})) LIKE :{key} ESCAPE '\\'" for key in ("end", "slash", "query", "fragment")
    ) + ")"


async def _index_exclusion(store: Store | PublicHost, handle: str, variant: Optional[str] | tuple,
                           product_id: Optional[str] | tuple = None,
                           *, path: Optional[str] = None, market: str, worker: bool = False) -> None:
    """Under `ANY_ITEM`, the legacy index is read for ONE thing: exclusion signals. The sellers and brands of the
    indexed products matching this item go through the seller-exclusion check (ADR-033 S6), as the live seller and
    brand do. Never a price, variant, stock or currency source, and an indexed match alone refuses nothing. Raises
    `PurchaseRefused` with the exclusion's code; an unreadable check refuses. `variant` and `product_id` can each be
    several IDs, of one item or of an option list: it is refused for the same rows as a read of any one of them."""
    canonical = agenpaz_eligibility.policy_host(store.merchant_domain) or store.merchant_domain
    # A shop's own address can be a subdomain (`checkout.`) of the site that its listings name: their exclusions count too.
    site = agenpaz_eligibility.admission.seller_registrable_domain(canonical) or canonical
    variants = variant if isinstance(variant, tuple) else (variant,)
    products = product_id if isinstance(product_id, tuple) else (product_id,)
    # Stored URLs are not normalized (any scheme, www or not, a locale or collection prefix, a trailing slash, a
    # query or a fragment): match the item's page path at the END of the stored path, whatever comes before it,
    # ended by nothing, "/", "?" or "#". Never a longer handle ("lip-ink-shade" is not "lip-ink").
    params = {"host": canonical, "www": "www." + canonical, "site": site, "wwwsite": "www." + site,
              **_page_patterns(_index_page(path, handle)),
              "shop": store.shop_domain if isinstance(store, Store) else store.merchant_domain,
              "merchant": store.merchant_id if isinstance(store, Store) else None}
    for i, pid in enumerate(products):
        params.update({f"pid{i}": pid, f"pgid{i}": "gid://shopify/Product/" + (pid or "")})
    for i, vid in enumerate(variants):
        params.update({f"vid{i}": vid, f"vgid{i}": "gid://shopify/ProductVariant/" + vid if vid else None,
                       f"suffix{i}": "%:" + _like(vid) if vid else None})
    parents = ", ".join(f":pid{i}, :pgid{i}" for i in range(len(products)))
    exact = ", ".join(f":vid{i}, :vgid{i}" for i in range(len(variants)))
    suffix = " OR ".join(f"s.source_variant_id LIKE :suffix{i} ESCAPE '\\'" for i in range(len(variants)))
    # The item's own page in any stored spelling, never a page whose handle merely starts with it; every match is
    # read (more than _INDEX_EXCLUSION_ROWS refuses as unreadable): none can hide the item's own brand.
    rows = await database.fetch_all(
        f"""SELECT DISTINCT p.merchant_id, p.brand FROM catalog_products p
            WHERE (lower(trim(p.source_domain)) IN (:host, :www, :site, :wwwsite, :shop) OR p.merchant_id = :merchant)
              AND ({_page_predicate('p.canonical_url')}
                   OR p.source_product_id IN ({parents})
                   OR EXISTS (SELECT 1 FROM catalog_skus s WHERE s.product_key = p.product_key
                                AND (s.source_variant_id IN ({exact}) OR {suffix})))
            ORDER BY p.merchant_id, p.brand
            LIMIT """ + str(_INDEX_EXCLUSION_ROWS + 1), params)
    if len(rows) > _INDEX_EXCLUSION_ROWS:
        raise PurchaseRefused(sx.SELLER_CHECK_UNAVAILABLE)
    try:
        for row in rows:
            await sx.require_seller_not_excluded(
                domain=canonical, merchant_id=row["merchant_id"] or None, brand=row["brand"] or None,
                market=market, surface="a2a_rail" if worker else "reap_checkout", worker=worker, require_live=True)
    except sx.SellerRefused as exc:
        raise PurchaseRefused(exc.code) from None


class StorefrontApiAbsent(PurchaseRefused):
    """The host has a /products/ page but no Shopify API. Never raised on a variant refusal."""


class StorefrontNotShopify(PurchaseRefused):
    """The host answered our question, and nothing in the answer is Shopify's. That alone proves nothing: a denial or a
    block page has the same look. It lets a read look at the page, which has to show no sign of Shopify either. For a
    purchase, and for every caller that does not ask, it is the bad answer that it always was."""
    noted = "not_shopify"

    def __init__(self):
        super().__init__("row_variant_unverified")
        self.verification_reason = "store_response_invalid"


def shopify_page(raw: bytes) -> bool:
    """Whether a page or an answer shows any sign of Shopify. The word alone is one: a store on another platform that
    happens to use it is refused as before."""
    low = raw.lower()
    return any(sign in low for sign in (b"shopify", b"/cdn/shop/", b"//shop.app"))


async def _elsewhere(reply) -> bool:
    """A definite answer without a sign of Shopify. An outage, a limit or a challenge says nothing about the platform."""
    if (reply.status_code >= 500 or reply.status_code in (202, 404, 408, 425, 429, 430)
            or reply.headers.get("Content-Encoding", "identity").lower() != "identity"
            or {"x-shopid", "x-shardid", "cf-mitigated", "x-amzn-waf-action"} & set(reply.headers)
            or any("shopify" in part.lower() for header in reply.headers.items() for part in header)):
        return False
    start = b""
    try:
        async for chunk in reply.aiter_bytes(chunk_size=8192):
            start += chunk
            if len(start) > 64 * 1024:
                break
    except httpx.HTTPError:
        return False
    return not shopify_page(start)


async def _fetch(store: Store | PublicHost, token: Optional[str], gid: str,
                 market: Optional[str] = None, *, listing: str = _OPTIONS_QUERY,
                 seconds: float = 2.25) -> tuple[dict, int]:
    """One bounded read (`seconds`). A public host never receives a credential, cookie or buyer details. `market`
    (under `ANY_ITEM`, a dynamic public host only) reads in that country's context, with every variant. A cold store
    read is one request from the shared outbound budget (an installed store's API is not), charged BEFORE the read's
    timeout: a slow budget is a 429 retry, never this read's failure. `listing` is what a read by handle asks."""
    if market is not None and not (isinstance(store, PublicHost) and store.dynamic):
        raise PurchaseRefused("row_variant_unverified")
    if isinstance(store, PublicHost):
        host = store.merchant_domain
        if token is not None or not _public_host(host, existing=True, dynamic=store.dynamic):
            raise PurchaseRefused("row_variant_unverified")
        from services.payment_orchestration import store_fetch_budget

        try:
            return await store_fetch_budget.metered(
                host, lambda answered: _post(store, None, gid, answered, market, listing=listing), seconds)
        except (asyncio.TimeoutError, httpx.TimeoutException):
            raise unverified("store_timeout") from None
    if not token:
        raise PurchaseRefused("row_variant_unverified")
    return await asyncio.wait_for(_post(store, token, gid, lambda: None, market), timeout=2.25)


async def _post(store: Store | PublicHost, token: Optional[str], gid: str, answered,
                market: Optional[str], *, listing: str = _OPTIONS_QUERY) -> tuple[dict, int]:
    headers = {"Cache-Control": "no-cache"}
    if isinstance(store, PublicHost):
        host = store.merchant_domain
        addresses = await pinned_fetch.resolve_public_addresses(host)
        if store.dynamic:
            refused = pinned_fetch.refused_lb_ip_digests()
            if refused:
                await asyncio.to_thread(pinned_fetch._check_digests, addresses, refused)
        transport = _PinnedTransport({host: addresses})
        headers.update({"User-Agent": "PivotaAgent/1.0", "Accept-Encoding": "identity"})
        query = _PUBLIC_QUERY if market is None else _MARKET_QUERY
    else:
        host = store.shop_domain
        transport = None
        headers["X-Shopify-Storefront-Access-Token"] = token
        query = _QUERY
    url = f"https://{host}/api/{_VERSION}/graphql.json"
    variables = {"id": gid} if market is None else {"id": gid, "country": market}
    if market and isinstance(store, PublicHost) and store.dynamic and _HANDLE.fullmatch(gid):
        query = listing
        variables = {"handle": gid, "country": market}
        pictures = False
    else:
        pictures = product_image()
    if pictures:
        query = _with_pictures(query)
    limit = _MAX_BODY if market is None else _MARKET_MAX_BODY
    async with httpx.AsyncClient(timeout=2.0, trust_env=False, follow_redirects=False, transport=transport) as client:
        async with client.stream(
            "POST", url, headers=headers, json={"query": query, "variables": variables},
        ) as reply, noted("shopify", reply):
            answered()
            store_system.shopify_answer(reply.headers)
            if (isinstance(store, PublicHost) and store.dynamic and reply.status_code == 404
                    and "X-Shopify-API-Version" not in reply.headers):
                raise StorefrontApiAbsent("row_variant_unverified")
            versioned = reply.status_code == 200 and "X-Shopify-API-Version" in reply.headers
            if isinstance(store, PublicHost) and store.dynamic and not versioned and await _elsewhere(reply):
                raise StorefrontNotShopify()
            # Only distinguish a terminal public listing refusal for browsing. Purchase proofs keep their existing codes.
            if (reply.status_code == 403 and isinstance(store, PublicHost) and store.dynamic and query == _OPTIONS_QUERY):
                from services.payment_orchestration import store_fetch_budget

                scope = store_fetch_budget.scope.get()
                if scope and scope.product_read and not scope.worker:
                    raise unverified("store_access_denied")
            if (reply.status_code != 200 or reply.headers.get("X-Shopify-API-Version") != _VERSION
                    or reply.headers.get("Age", "0") != "0"
                    or (isinstance(store, PublicHost) and
                        reply.headers.get("Content-Encoding", "identity").lower() != "identity")):
                raise unverified("store_response_invalid")
            observed = int(email.utils.parsedate_to_datetime(reply.headers["Date"]).timestamp())
            if not _fresh(observed):
                raise PurchaseRefused("row_price_stale")
            raw = bytearray()
            async for chunk in reply.aiter_bytes(chunk_size=8192):
                if len(raw) + len(chunk) > limit:
                    raise unverified("store_response_too_large")
                raw.extend(chunk)
            body = json.loads(raw)
            # A store that answers all but a picture still sells the item: the picture is null there.
            if (("errors" in body and not (pictures and _only_picture_errors(body["errors"])))
                    or not isinstance(body.get("data"), dict)):
                raise unverified("store_response_invalid")
            return body["data"], observed


def _variants(product: dict, currency: str) -> tuple:
    """Every live variant the read returned, in the read's currency (others are left out): what the buyer picks from.
    The order re-proves the picked one alone; nothing here prices a purchase. A backorder is not available: Shopify
    still sells it, and `_parse` refuses it."""
    out = []
    for node in product["variants"]["nodes"]:
        vid = re.fullmatch(r"gid://shopify/ProductVariant/([1-9][0-9]{0,19})", str(node.get("id")))
        price = node.get("price") or {}
        amount = price.get("amount")
        if (not vid or price.get("currencyCode") != currency or not isinstance(amount, str)
                or not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", amount)):
            continue
        unit = amount_minor_or_none(amount, currency)
        if not unit or unit <= 0:
            continue
        options = [{"name": o["name"], "value": o["value"]} for o in node.get("selectedOptions") or []
                   if all(isinstance(o.get(k), str) and 0 < len(o[k]) <= 255 and o[k].isprintable()
                          for k in ("name", "value"))]
        out.append({"variant_id": vid[1], "variant_title": clean_variant_title(node.get("title")),
                    "options": options, "unit_price_minor": unit, "currency": currency,
                    "available": node.get("availableForSale") is True and node.get("currentlyNotInStock") is not True})
    return tuple(out)


def _buyable_ids(product: dict) -> Optional[frozenset]:
    """What the store sells, for the one-variant rule (live_link.KNOWN_ITEM, the buyer picks the variant): the raw id
    of every node not marked unavailable (`availableForSale` other than false counts), unfiltered by price, currency
    or id shape. None (judged as more than one) when the list may not be whole: another page follows, the page is
    full, or the list is not the shape asked for."""
    variants = product.get("variants")
    if not isinstance(variants, dict):
        return None
    nodes, page = variants.get("nodes"), variants.get("pageInfo")
    if (not isinstance(nodes, list) or not isinstance(page, dict) or page.get("hasNextPage") is not False
            or len(nodes) >= _VARIANTS_PAGE or not all(isinstance(n, dict) for n in nodes)):
        return None
    return frozenset(str(n.get("id")) for n in nodes if n.get("availableForSale") is not False)


def _picture(node: Mapping[str, Any], product: Mapping[str, Any]) -> Optional[str]:
    """The picture surely of the variant read, or None: THE RULE of purchase_product_image, on the live read.

    The Storefront API answers the product's main picture for a variant that has none of its own, so a variant's
    picture counts only when it is another file than the product's; the main picture only for a product read whole
    with ONE variant: the store sells no other it could show. Never raises: a read without a picture is still a read."""
    from services.payment_orchestration.purchase_product_image import clean_product_image_url

    def url(image: Any) -> Optional[str]:
        return clean_product_image_url(image.get("url")) if isinstance(image, dict) else None

    own, main = url(node.get("image")), url(product.get("featuredImage"))
    if own is not None and main is not None and own.split("?")[0] != main.split("?")[0]:
        return own
    listed = product.get("variants")
    if not isinstance(listed, dict) or not isinstance(listed.get("nodes"), list) or len(listed["nodes"]) != 1:
        return None
    page = listed.get("pageInfo")
    if not isinstance(page, dict) or page.get("hasNextPage") is not False:
        return None
    return main


def _main_picture(node: Mapping[str, Any]) -> Optional[str]:
    """The picture the read answered for the variant when `_picture` could not say it is the variant's: the main one."""
    from services.payment_orchestration.purchase_product_image import clean_product_image_url

    image = node.get("image")
    return clean_product_image_url(image.get("url")) if isinstance(image, dict) else None


def _parse(data: dict, observed: int, started: float, store: Store, handle: str,
           variant: str, quantity: int, *, market: str = "US", currency: str = "USD",  # market-default-ok: the dial-off lane (#3164) is US/USD by contract; ANY_ITEM passes the purchase's own
           variants: bool = False, allow_us_url: bool = False) -> Selection:
    country = data["localization"]["country"]
    node = data["node"]
    if node is None:
        raise unverified("variant_mismatch")
    product = node["product"]
    pid = re.fullmatch(r"gid://shopify/Product/([1-9][0-9]{0,19})", product["id"])
    # Only the dynamic public variant query sets variants=True. Shopify may
    # publish the same product at its US market address. Compare literally,
    # never follow that URL or replace the requested handle or variant.
    localized = (allow_us_url and variants and store.store_id.startswith(_PUBLIC_ID)
                 and store.shop_domain == store.merchant_domain
                 and market == "US" and currency == "USD" and type(quantity) is int and quantity == 1
                 and product.get("onlineStoreUrl") == f"https://{store.merchant_domain}/en-us/products/{handle}")
    if (data["shop"]["primaryDomain"]["host"] != store.merchant_domain
            or node["__typename"] != "ProductVariant" or node["id"] != "gid://shopify/ProductVariant/" + variant
            or not pid or product["handle"] != handle
            or (product["onlineStoreUrl"] != f"https://{store.merchant_domain}/products/{handle}" and not localized)
            or country["isoCode"] != market or country["currency"]["isoCode"] != currency):
        raise unverified("variant_mismatch")
    rule = node["quantityRule"]
    minimum, increment, maximum = rule["minimum"], rule["increment"], rule["maximum"]
    # Tokenless Shopify does not expose inventory counts. For an available,
    # non-backordered unit with minimum and increment 1, record the saleable
    # lower bound only. Never extrapolate that to a multi-unit order.
    if store.store_id.startswith(_PUBLIC_ID):
        if quantity != 1 or "quantityAvailable" in node:
            raise PurchaseRefused("row_variant_unverified")
        stock = 1
    else:
        stock = node["quantityAvailable"]
    if (product["availableForSale"] is not True or node["availableForSale"] is not True
            or node["currentlyNotInStock"] is not False or node["requiresShipping"] is not True
            or node["requiresComponents"] is not False or product["requiresSellingPlan"] is not False
            or type(stock) is not int or stock < quantity or type(minimum) is not int or not 1 <= minimum <= quantity
            or type(increment) is not int or increment < 1 or quantity % increment
            or (maximum is not None and (type(maximum) is not int or maximum < quantity))
            or node["quantityPriceBreaks"]["nodes"] != []):
        if (product["availableForSale"] is False or node["availableForSale"] is False
                or node["currentlyNotInStock"] is True or (type(stock) is int and stock < quantity)):
            raise unverified("out_of_stock")
        raise unverified("product_metadata_invalid")
    price = node["price"]
    if price["currencyCode"] != currency:
        raise PurchaseRefused("row_currency_mismatch")
    if not isinstance(price["amount"], str) or not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", price["amount"]):
        raise PurchaseRefused("row_unpriced")
    unit = amount_minor_or_none(price["amount"], currency)
    if not unit or unit <= 0:
        raise PurchaseRefused("row_unpriced")
    vendor = product["vendor"]
    title = clean_product_name(product["title"])
    if (not title or not isinstance(vendor, str) or not vendor.strip() or len(vendor) > 255
            or not vendor.isprintable()):
        raise PurchaseRefused("seller_identity_unverified")
    image_url = _picture(node, product) if product_image() else None
    main_image_url = _main_picture(node) if product_image() and image_url is None else None
    if currency == "USD" and not variants:
        return Selection(store, pid.group(1), handle, variant, quantity, unit, stock, vendor.strip(),
                         title, clean_variant_title(node["title"]), observed, started, image_url=image_url,
                         main_image_url=main_image_url)
    return Selection(store, pid.group(1), handle, variant, quantity, unit, stock, vendor.strip(),
                     title, clean_variant_title(node["title"]), observed, started, currency=currency,
                     variants=_variants(product, currency) if variants else (),
                     buyable_ids=_buyable_ids(product) if variants else None, image_url=image_url,
                     main_image_url=main_image_url, localized_us=localized)


async def _admit_seller(store: Store, brand: Optional[str] = None, market: str = "US",  # market-default-ok: the dial-off lane (#3164) is US/USD by contract
                        *, dynamic: bool = False) -> None:
    try:
        await sx.require_seller_not_excluded(domain=_canonical(store.merchant_domain), merchant_id=store.merchant_id,
                                             market=market, brand=brand, surface="reap_checkout", require_live=dynamic)
    except sx.SellerRefused as exc:
        raise PurchaseRefused(exc.code) from None


async def _fresh_proof(store: Store, handle: str, variant: str, quantity: int, *, existing: bool) -> Selection:
    """One bounded read using the exact installed credential. Check binding on both sides of the read."""
    if not _HANDLE.fullmatch(handle) or not _VARIANT.fullmatch(variant) or not 1 <= quantity <= 10:
        raise PurchaseRefused("row_variant_unverified")
    if configured_store(store.merchant_domain, existing=existing) != store:
        raise PurchaseRefused("not_available_on_this_rail")
    token = await _store_token(store)
    started = time.monotonic()
    data, observed = await _fetch(store, token, "gid://shopify/ProductVariant/" + variant)
    selection = _parse(data, observed, started, store, handle, variant, quantity)
    if (await _known(store, handle, variant, selection.product_id)
            or configured_store(store.merchant_domain, existing=existing) != store
            or await _store_token(store) != token):
        raise PurchaseRefused("row_variant_unverified")
    selection.require_fresh()
    return selection


class AtAnotherAddress(PurchaseRefused):
    """The shop answered here and names another main address of the same site (`agenpaz_eligibility.same_site`). It is
    refused like any other name, because a shop confirms itself at its main address only. `main_host` says where to ask.
    A shop that names somebody else's domain never gets here: a copy of a store can pass the real one's answers on."""

    def __init__(self, main_host: str) -> None:
        super().__init__("seller_identity_unverified")
        self.main_host = main_host


async def public_store(data: dict, host: str) -> Store:
    """The shop behind a live answer of `host`. One that has to be asked at another address of its own was not looked at
    here, so the first look is given back for that question (store_fetch_budget: one per store in a set time)."""
    try:
        return _public_store(data, host)
    except AtAnotherAddress:
        from services.payment_orchestration import store_fetch_budget

        await store_fetch_budget.refund_first_sight(host)
        raise


def _public_store(data: dict, host: str) -> Store:
    from services.seller_identity import resolve_seed_seller_identity

    shop = data["shop"]
    shop_id = re.fullmatch(r"gid://shopify/Shop/([1-9][0-9]{0,19})", shop["id"])
    name = shop["name"]
    if (not shop_id or not isinstance(name, str) or not name.strip() or len(name) > 255
            or not name.isprintable()):
        raise PurchaseRefused("seller_identity_unverified")
    main_host = shop["primaryDomain"]["host"]
    if main_host != host:
        if agenpaz_eligibility.same_site(main_host, host):
            raise AtAnotherAddress(main_host)
        raise PurchaseRefused("seller_identity_unverified")
    # The shop is the seller. The product vendor may be a different brand.
    # This is the pure ADR-009 identity function. It creates no merchant or product.
    seller = resolve_seed_seller_identity(brand=name, domain=host)["merchant_id"]
    store = Store(host, host, _PUBLIC_ID + shop_id[1], seller)
    return store


async def variant_pictures(selection: Selection, seconds: float) -> dict:
    """The live product with the id of the picture each variant answers, for `live_product_picture` alone. One bounded
    read of a dynamic public store in the purchase's own market; it proves nothing about what is sold. Raises."""
    data, _ = await _fetch(PublicHost(selection.store.merchant_domain, True), None, selection.handle,
                           a2a_markets.market_for_currency(selection.currency), listing=_PICTURES_QUERY, seconds=seconds)
    return data["product"]


async def discover_options(host: str, url: str, market: str) -> dict:
    """One bounded live read. No purchase witness, consent or implicit selection."""
    source = link_source(host, dynamic=True)
    currency = market_currency(market)
    prefix = f"https://{host}/products/"
    handle = url.removeprefix(prefix)
    if (not any_item() or not currency or not isinstance(source, PublicHost) or not source.dynamic
            or not url.startswith(prefix) or not _HANDLE.fullmatch(handle)):
        raise PurchaseRefused("not_available_on_this_rail")
    try:
        data, _ = await _fetch(source, None, handle, market)
        store = await public_store(data, host)
        country = data["localization"]["country"]
        product = data["product"]
        pid = re.fullmatch(r"gid://shopify/Product/([1-9][0-9]{0,19})", product["id"])
        name = clean_product_name(product["title"])
        brand = product["vendor"]
        variants = _variants(product, currency)
        if (not pid or not name or not isinstance(brand, str) or not brand.strip()
                or len(brand) > 255 or not brand.isprintable() or product["handle"] != handle
                or product["onlineStoreUrl"] != url or product["requiresSellingPlan"] is not False
                or country["isoCode"] != market or country["currency"]["isoCode"] != currency
                or product["variants"]["pageInfo"]["hasNextPage"] is not False
                or not 0 < len(variants) <= _VARIANTS_PAGE or len(variants) != len(product["variants"]["nodes"])
                or len({v["variant_id"] for v in variants}) != len(variants)):
            raise PurchaseRefused("row_variant_unverified")
        await agenpaz_eligibility.require_seller(host, store.merchant_id, brand=brand.strip(), worker=False,
                                                market=market)
        await sx.require_seller_not_excluded(
            domain=_canonical(host), merchant_id=store.merchant_id, brand=data["shop"]["name"],
            market=market, surface="reap_checkout", worker=False, require_live=True)
        await _index_exclusion(store, handle, None, pid[1], market=market, worker=False)
        return {"merchant_domain": host, "market": market, "currency": currency, "product_name": name,
                "variants": variants, "quantity": 1}
    except PurchaseRefused:
        raise
    except Exception:
        raise PurchaseRefused("row_variant_unverified") from None


async def _public_proof(source: PublicHost, handle: str, variant: str, quantity: int, *,
                        existing: bool, market: Optional[str] = None, allow_us_url: bool = False,
                        us_preview: Optional[shopify_us_preview.Grant] = None) -> Selection:
    """`market` (under `ANY_ITEM`, a dynamic host only): read in that market, its currency the provider's, every
    variant listed, and the index read for exclusions only. None: the US read of an unseen item, as before."""
    host = source.merchant_domain
    currency = "USD" if market is None else market_currency(market)  # market-default-ok: the dial-off lane (#3164) is US/USD by contract; ANY_ITEM passes the purchase's own
    if (not _public_host(host, existing=existing, dynamic=source.dynamic) or not _HANDLE.fullmatch(handle)
            or not _VARIANT.fullmatch(variant) or type(quantity) is not int or quantity != 1
            or currency is None or (market is not None and not source.dynamic)):
        raise PurchaseRefused("row_variant_unverified")
    # An in-flight read cannot acquire access that was absent at the start of the proof.
    allow_us_url = (allow_us_url is True and (not existing or us_preview is None)
                    and _us_url_enabled(us_preview))
    started = time.monotonic()
    data, observed = await _fetch(source, None, "gid://shopify/ProductVariant/" + variant,
                                  *(() if market is None else (market,)))
    store = await public_store(data, host)
    seller = store.merchant_id
    if market is None:
        selection = _parse(data, observed, started, store, handle, variant, quantity)
    else:
        selection = _parse(data, observed, started, store, handle, variant, quantity,
                           market=market, currency=currency, variants=True,
                           allow_us_url=allow_us_url and _us_url_enabled(us_preview))
        if selection.localized_us and us_preview is not None:
            selection = replace(selection, preview_only=True)
    if source.dynamic:
        await agenpaz_eligibility.require_seller(host, seller, brand=selection.brand, worker=existing,
                                                 market="US" if market is None else market)  # market-default-ok: the dial-off lane (#3164) is US/USD by contract; ANY_ITEM passes the purchase's own
    if market is None:
        if (await _known(store, handle, variant, selection.product_id, dynamic=source.dynamic)
                or not _public_host(host, existing=existing, dynamic=source.dynamic)):
            raise PurchaseRefused("row_variant_unverified")
    else:
        await _index_exclusion(store, handle, variant, selection.product_id, market=market, worker=existing)
        if not _public_host(host, existing=existing, dynamic=source.dynamic):
            raise PurchaseRefused("row_variant_unverified")
    await sx.require_seller_not_excluded(
        domain=_canonical(host), merchant_id=seller, brand=data["shop"]["name"], market=market or "US",  # market-default-ok: the dial-off lane (#3164) is US/USD by contract; ANY_ITEM passes the purchase's own
        surface="a2a_rail" if existing else "reap_checkout", worker=existing, require_live=source.dynamic,
    )
    selection.require_fresh()
    return selection


async def select_unseen(*, store: Store | PublicHost, url: str, variant: str, quantity: int,
                        require_seller: Callable[[str], None], market: Optional[str] = None,
                        allow_us_url: bool = False,
                        us_preview: Optional[shopify_us_preview.Grant] = None) -> Optional[Selection]:
    """Call only after store eligibility. Known items retain their existing seller binding.

    `market` (under `ANY_ITEM`, a dynamic public host only): every item takes the live proof in that market,
    indexed or not; the index is read for exclusion signals only."""
    prefix = f"https://{store.merchant_domain}/products/"
    handle = url.removeprefix(prefix)
    if (not url.startswith(prefix) or not _HANDLE.fullmatch(handle)
            or not isinstance(variant, str) or not _VARIANT.fullmatch(variant)
            or type(quantity) is not int or not 1 <= quantity <= 10):
        return None
    try:
        if market is not None and not (isinstance(store, PublicHost) and store.dynamic):
            raise PurchaseRefused("not_available_on_this_rail")
        if market is None and await _known(store, handle, variant):
            return None
        if isinstance(store, Store):
            require_seller(store.merchant_id)
        # The migration is operator-applied. A partial deployment must not open a purchase.
        await database.fetch_one("SELECT purchase_id, shop_domain, click_id FROM a2a_shopify_link_evidence WHERE 1 = 0")
        if isinstance(store, PublicHost):
            await sx.require_seller_not_excluded(domain=_canonical(store.merchant_domain), market=market or "US",  # market-default-ok: the dial-off lane (#3164) is US/USD by contract; ANY_ITEM passes the purchase's own
                                                 surface="reap_checkout", require_live=store.dynamic)
            if market is None:
                selection = await _public_proof(store, handle, variant, quantity, existing=False)
            else:
                selection = await _public_proof(store, handle, variant, quantity, existing=False, market=market,
                                                allow_us_url=allow_us_url, us_preview=us_preview)
                if selection.localized_us:
                    # Check evidence storage before a preview succeeds or a purchase opens.
                    await database.fetch_one("SELECT us_url_proof FROM a2a_shopify_link_evidence WHERE 1 = 0")
            require_seller(selection.store.merchant_id)
        else:
            await _admit_seller(store)
            selection = await _fresh_proof(store, handle, variant, quantity, existing=False)
        await _admit_seller(selection.store, selection.brand, market or "US",  # market-default-ok: the dial-off lane (#3164) is US/USD by contract
                            dynamic=isinstance(store, PublicHost) and store.dynamic)
        if selection.localized_us and not _us_url_enabled(us_preview):
            raise PurchaseRefused("row_variant_unverified")
        selection.require_fresh()
        return selection
    except sx.SellerRefused as exc:
        raise PurchaseRefused(exc.code) from None
    except PurchaseRefused:
        raise
    except Exception:
        # Never include transport/SQL errors, upstream data or credentials in the answer.
        raise PurchaseRefused("row_variant_unverified") from None


async def save(purchase_id: str, selection: Selection, click_id: str) -> None:
    """Bound to the same durable transaction as purchase and idempotency claim. Never a catalog write."""
    selection.require_fresh()
    if selection.preview_only or (selection.localized_us and not _us_url_enabled()):
        raise PurchaseRefused("row_variant_unverified")
    await database.execute(
        """INSERT INTO a2a_shopify_link_evidence
              (purchase_id, product_key, store_id, merchant_id, merchant_domain, shop_domain, click_id, product_id, handle,
               variant_id, quantity, unit_minor, available, vendor, observed_at)
           VALUES (:purchase, :key, :store, :seller, :host, :shop, :click, :product, :handle,
                   :variant, :quantity, :unit, :available, :vendor, :observed)""",
        {"purchase": purchase_id, "key": selection.product_key, "store": selection.store.store_id,
         "seller": selection.store.merchant_id, "host": selection.store.merchant_domain,
         "shop": selection.store.shop_domain, "click": click_id,
         "product": selection.product_id, "handle": selection.handle, "variant": selection.variant_id,
         "quantity": selection.quantity, "unit": selection.unit_minor, "available": selection.available,
         "vendor": selection.brand, "observed": selection.observed_at},
    )
    if selection.localized_us:
        if not _us_url_enabled() or await database.fetch_val(
            """UPDATE a2a_shopify_link_evidence SET us_url_proof = :proof
                 WHERE purchase_id = :purchase AND us_url_proof IS NULL RETURNING us_url_proof""",
            {"proof": _US_PROOF, "purchase": purchase_id},
        ) != _US_PROOF:
            raise PurchaseRefused("row_variant_unverified")


#: purchase -> the proof its last relay check passed with (`worker_seller_cause`, `kept`). This process's own.
_KEPT_PROOFS: "OrderedDict[str, Selection]" = OrderedDict()
#: A kept read is used again only while it has this long left of `_FRESH_SECONDS`: the relay's own requests follow it.
_KEPT_MARGIN_SECONDS = 3


def _kept_proof(purchase_id: str) -> Optional[Selection]:
    proof = _KEPT_PROOFS.pop(purchase_id, None)
    try:
        if proof is not None:
            proof.require_fresh(_KEPT_MARGIN_SECONDS)
            _KEPT_PROOFS[purchase_id] = proof
        return proof
    except PurchaseRefused:
        return None


def _keep_proof(purchase_id: str, proof: Selection) -> None:
    _KEPT_PROOFS[purchase_id] = proof
    while len(_KEPT_PROOFS) > 500:
        _KEPT_PROOFS.popitem(last=False)


async def worker_seller_cause(row: Mapping[str, Any], *, kept: bool = False) -> Optional[str]:
    """Fresh pre-send proof. Never called by polling, recovery, or a pending-write reconciliation.

    `kept`: for a relay asked every few seconds while the buyer is on the approval page (a2a_rail_pace). The proof of
    this purchase's last such check (the store's own answer, and the index read beside it) stands for this one while it
    is still fresh (`_kept_proof`). The evidence, the seller's exclusions, the cart link and the comparison with what
    was approved are checked every time. Never passed right before a confirm, the one send that submits an order.

    The store's turn (store_fetch_budget.turn) is taken around each read of a store: the read's own time starts then, so a
    wait for another purchase at that store never makes this one's check fail."""
    from services.payment_orchestration import store_fetch_budget

    fresh = _kept_proof(str(row["id"])) if kept else None
    try:
        # Read the optional field without naming a missing column or changing
        # the PostgreSQL result shape during migration. SQLite fixtures may
        # have either schema and do not cache a PostgreSQL statement plan.
        columns = ("merchant_id, store_id, shop_domain, vendor, variant_id, product_id, handle, click_id, observed_at, "
                   "to_jsonb(e)->>'us_url_proof' AS us_url_proof" if IS_POSTGRES else "*")
        evidence = await database.fetch_one(
            f"""SELECT {columns}
                 FROM a2a_shopify_link_evidence AS e
                WHERE purchase_id = :purchase AND product_key = :key AND merchant_domain = :host
                  AND quantity = :quantity AND unit_minor = :unit""",
            {"purchase": row["id"], "key": row["product_key"], "host": row["merchant_domain"],
             "quantity": row["quantity"], "unit": row["our_price_minor"]},
        )
        # Under `ANY_ITEM` (read now, as at create: turned off, such a purchase is held, never re-proved the old
        # way), a dynamic public Shopify purchase is re-proved in its own market: the one its currency names.
        live_market = None
        if (any_item() and row.get("agenpaz_seller_id") is not None
                and str(row["product_key"]).startswith(PREFIX + _PUBLIC_ID)):
            live_market = a2a_markets.market_for_currency(row["currency"])
            if live_market is None or market_currency(live_market) != row["currency"]:
                return "seller_check_unavailable"
        market, currency = (live_market, row["currency"]) if live_market else ("US", "USD")
        if not evidence or not evidence["merchant_id"] or not evidence["vendor"] or row["currency"] != currency:
            return "seller_check_unavailable"
        proof = dict(evidence).get("us_url_proof")
        if proof is not None and (proof != _US_PROOF or not _us_url_enabled() or live_market != "US"
                                  or currency != "USD" or row["quantity"] != 1
                                  or not evidence["store_id"].startswith(_PUBLIC_ID)):
            return "seller_check_unavailable"
        await sx.require_seller_not_excluded(
            domain=_canonical(row["merchant_domain"]), merchant_id=evidence["merchant_id"], brand=evidence["vendor"],
            market=market, surface="a2a_rail", worker=True, require_live=row.get("agenpaz_seller_id") is not None,
        )
        # Validate the original observation against its purchase time. Buyer approval can take
        # minutes, so only the new proof below must be fresh relative to the current clock.
        created = row["created_at"]
        if isinstance(created, str):
            created = datetime.fromisoformat(created)
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if not -3 <= created.timestamp() - evidence["observed_at"] <= _FRESH_SECONDS + 1:
            return "seller_check_unavailable"
        host = row["merchant_domain"]
        if row["product_key"].startswith(OTHER_PREFIX):
            from services.payment_orchestration import storefront_links
            if (row.get("agenpaz_seller_id") != evidence["merchant_id"] or evidence["shop_domain"] != host
                    or not a2a_markets.address_matches_currency(
                        a2a_shipping_address._address(row["shipping_address"]), "USD")):
                return "seller_check_unavailable"
            # This is a stored non-Shopify binding. Never reinterpret its SKU as a native variant.
            if fresh is None:
                async with store_fetch_budget.turn(host):
                    fresh = await storefront_links.select(
                        host, "https://" + host + evidence["handle"], evidence["variant_id"], row["quantity"],
                        existing=True, api_absent=storefront_links.shared_product_path(evidence["handle"]),
                        original_platform=evidence["store_id"].split(".", 1)[0])
            if (fresh.product_key != row["product_key"] or fresh.store.store_id != evidence["store_id"]
                    or fresh.store.merchant_id != evidence["merchant_id"] or fresh.brand != evidence["vendor"]
                    or fresh.product_id != evidence["product_id"] or fresh.unit_minor != row["our_price_minor"]
                    or not row["checkout_url"]
                    or storefront_links.checkout_url(fresh, evidence["click_id"]) != row["checkout_url"]):
                return "seller_check_unavailable"
            if kept:
                _keep_proof(str(row["id"]), fresh)
            return None
        cart = row["checkout_url"]
        if (not cart or reap_cart_link.validate_cart_link(
                cart, click_id=evidence["click_id"], shop_domain=host, market=market) != cart
                or reap_cart_link.cart_link_host(cart) != host
                or reap_cart_link.cart_link_line(cart) != (evidence["variant_id"], row["quantity"])
                or not a2a_markets.address_matches_currency(
                    a2a_shipping_address._address(row["shipping_address"]), currency)):
            return "seller_check_unavailable"
        store = Store(host, evidence["shop_domain"], evidence["store_id"], evidence["merchant_id"])
        if store.store_id.startswith(_PUBLIC_ID):
            dynamic = row.get("agenpaz_seller_id") is not None
            if dynamic and row["agenpaz_seller_id"] != store.merchant_id:
                return "seller_check_unavailable"
            if fresh is None:
                async with store_fetch_budget.turn(host):
                    fresh = await _public_proof(PublicHost(host, dynamic), evidence["handle"],
                                                evidence["variant_id"], row["quantity"], existing=True,
                                                **({"allow_us_url": True} if proof else {}),
                                                **({"market": live_market} if live_market else {}))
            # Recheck the proof source on every relay, even on a cached observation.
            if (fresh.preview_only or fresh.store != store or fresh.localized_us != (proof == _US_PROOF)
                    or (fresh.localized_us and not _us_url_enabled())
                    or fresh.handle != evidence["handle"] or fresh.variant_id != evidence["variant_id"]):
                return "seller_check_unavailable"
        elif fresh is None:
            fresh = await _fresh_proof(store, evidence["handle"], evidence["variant_id"], row["quantity"], existing=True)
        if (fresh.product_id != evidence["product_id"] or fresh.product_key != row["product_key"]
                or fresh.brand != evidence["vendor"] or fresh.unit_minor != row["our_price_minor"]):
            return "seller_check_unavailable"
        if kept:
            _keep_proof(str(row["id"]), fresh)
    except sx.SellerRefused as exc:
        return exc.code
    except PurchaseRefused as exc:
        return sx.SELLER_EXCLUDED if exc.reason == sx.SELLER_EXCLUDED else sx.SELLER_CHECK_UNAVAILABLE
    except Exception:
        return "seller_check_unavailable"
    return None

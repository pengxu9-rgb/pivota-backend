"""Optional public UCP catalog check for admitted dynamic product links.

Diagnostic only. The native reader must still prove the item, seller,
price, inventory, market and checkout. No cart, checkout, buyer data or keys.
"""
from __future__ import annotations

import asyncio
import email.utils
import json
import logging
import os
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date
from urllib.parse import urlsplit

import httpx
from starlette.responses import Response

from services.merchant_ucp_checkout import agent_profile_url

from services import pinned_fetch
from services.payment_orchestration import agenpaz_eligibility, store_fetch_budget
from services.payment_orchestration.pinned_store_transport import _PinnedTransport
from services.payment_orchestration.storefront_contract import native_id, unique_pairs, unverified
from services.reap_agentic_purchase import PurchaseRefused

FLAG = "AGENPAZ_UCP_CATALOG_FIRST"
SHOPIFY_SUFFIX = ".myshopify.com"
VERSION = "2026-04-08"
SHOP = "dev.ucp.shopping"
ROOT = "/.well-known/ucp"
UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
LOG = logging.getLogger(__name__)
CATALOG_ERRORS = (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError, OverflowError,
                  OSError, RuntimeError, httpx.HTTPError, httpx.StreamError, httpx.InvalidURL,
                  pinned_fetch.PinnedFetchRefused)


@dataclass(frozen=True)
class Catalog:
    endpoint: str
    lookup: bool
    search: bool
    checkout: bool = False


COMPATIBILITY_HEADER = "X-Pivota-Checkout-Compatibility"
_EVIDENCE = {"shoplinedomain": "shopline_domain", "shopline": "shopline", "shopify": "shopify", "woocommerce": "woocommerce", "bigcommerce": "bigcommerce",
             "structured": "structured", "formget": "form", "formpost": "form",
             "browserlink": "browser", "browsersession": "browser"}


@dataclass
class Compatibility:
    """One selected preview only. Never cache, persist or pass into purchase execution."""
    catalog: str = "not_checked"
    checkout: str = "not_checked"
    version: str = "v1"

    def advisory(self, platform, binding=None):
        if platform in ("shopline", "shoplinedomain") and self.version != "v2":
            return {}
        native = _EVIDENCE.get(platform)
        if platform == "formpost" and self.version == "v2":
            from services.payment_orchestration import merchant_actions
            native = merchant_actions.evidence(binding)
        if not native:
            return {}
        return {"checkout_compatibility": {
            "native_evidence": native, "ucp_catalog": self.catalog, "ucp_checkout": self.checkout,
            "guest_checkout": "unverified", "payment": "unverified",
        }}


# Routing only. Never cache a price, stock answer or seller decision.
_routes: OrderedDict[str, tuple[float, Catalog | None, bool]] = OrderedDict()


async def _request(store, target, payload=None):
    host = urlsplit(target).hostname
    if not host or not agenpaz_eligibility.page_host_ok(host):
        raise ValueError("invalid host")

    async def read(answered):
        addresses = await pinned_fetch.resolve_public_addresses(host)
        refused = pinned_fetch.refused_lb_ip_digests()
        if refused:
            await asyncio.to_thread(pinned_fetch._check_digests, addresses, refused)
        headers = {"Accept": "application/json", "Accept-Encoding": "identity", "User-Agent": "PivotaAgent/1.0"}
        if payload:
            headers.update({"Accept": "application/json, text/event-stream", "Cache-Control": "no-cache",
                            "UCP-Agent": f'profile="{agent_profile_url()}"'})
        async with httpx.AsyncClient(transport=_PinnedTransport({host: addresses}), trust_env=False,
                                     follow_redirects=False, timeout=1.0) as client:
            async with client.stream("POST" if payload else "GET", target, json=payload, headers=headers) as r:
                answered()
                if r.status_code == 429:
                    # A remote throttle is no catalog evidence. Only our
                    # own store budget may stop the independent native read.
                    raise ValueError("catalog throttled")
                if r.status_code == 404 and not payload:
                    return {}
                if (r.status_code != 200 or r.headers.get("Content-Encoding", "identity").lower() != "identity"
                        or r.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json"):
                    raise ValueError("unusable response")
                if payload:
                    observed = email.utils.parsedate_to_datetime(r.headers["Date"]).timestamp()
                    if r.headers.get("Age", "0") != "0" or not -2 <= time.time() - observed <= 15:
                        raise ValueError("stale catalog")
                raw = bytearray()
                async for chunk in r.aiter_raw():
                    raw.extend(chunk)
                    if len(raw) > (1048576 if payload else 262144):
                        raise ValueError("oversize")
                return json.loads(raw, object_pairs_hook=unique_pairs)

    return await store_fetch_budget.metered(store, read, 1.0)


def _supports(profile, action):
    return _declares(profile, f"catalog.{action}")


def _declares(profile, capability):
    entries = profile.get("capabilities", {}).get(f"{SHOP}.{capability}", [])
    return isinstance(entries, list) and any(isinstance(e, dict) and e.get("version") == profile.get("version")
                                             for e in entries)


def _endpoint(profile, host):
    # No free-form delegation. The public store may name its own standard
    # shopping MCP path or an exact, provider-specific tenant route.
    entries = [e.get("endpoint") for e in profile["services"][SHOP]
               if e.get("transport") == "mcp" and e.get("version") == profile["version"]]
    if len(entries) != 1:
        raise ValueError("no unique transport")
    target = entries[0]
    if not (target == f"https://{host}/api/ucp/mcp"
            or re.fullmatch(r"https://[a-z0-9-]{1,63}" + re.escape(SHOPIFY_SUFFIX) + "/api/ucp/mcp", target)
            or re.fullmatch(rf"https://www\.wixapis\.com/ecom/ucp/{UUID}/mcp", target)):
        raise ValueError("unsupported endpoint")
    return target


def _discovery_plan(host, profile):
    # A checkout-only profile can advertise checkout in the pinned version.
    # Do not add any fetch for an otherwise unusable catalog.
    if not profile or not (any(_supports(profile, a) for a in ("lookup", "search"))
                           or (profile.get("version") == VERSION and _declares(profile, "checkout"))):
        return None
    target = _endpoint(profile, host)
    tenant = urlsplit(target).hostname
    if host.endswith(SHOPIFY_SUFFIX) and tenant != host:
        return None
    compat = None
    if profile["version"] != VERSION:
        compat = profile.get("supported_versions", {}).get(VERSION)
        allowed = {f"https://{host}{ROOT}/{VERSION}"}
        if tenant.endswith(SHOPIFY_SUFFIX):
            allowed.add(f"https://{tenant}{ROOT}/{VERSION}")
        if compat not in allowed:
            return None
    return target, compat


def _negotiated(host, target, profile):
    if profile["version"] != VERSION or _endpoint(profile, host) != target:
        return None
    return Catalog(target, _supports(profile, "lookup"), _supports(profile, "search"),
                   _declares(profile, "checkout"))


def _checkout_only(host, profile):
    """An unsupported root declaration is never a route, even for a www/apex pair."""
    if not profile or any(_supports(profile, a) for a in ("lookup", "search")):
        return False
    version = profile["version"]
    if (version == VERSION or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", version)
            or not _declares(profile, "checkout")):
        return False
    date.fromisoformat(version)
    # No provider or cross-tenant delegation here. Keep only the fact, never the URL.
    endpoints = [e["endpoint"] for e in profile["services"][SHOP]
                 if e["transport"] == "mcp" and e["version"] == version]
    origins = {host}
    if host.startswith("www.") and not host.endswith((SHOPIFY_SUFFIX, ".myshopline.com")):
        origins.add(host[4:])
    return len(endpoints) == 1 and endpoints[0] in {f"https://{h}/api/ucp/mcp" for h in origins}


async def _discover(host):
    profile = (await _request(host, f"https://{host}{ROOT}")).get("ucp")
    plan = _discovery_plan(host, profile)
    if not plan:
        return None, _checkout_only(host, profile)
    target, compat = plan
    if compat:
        profile = (await _request(host, compat))["ucp"]
    return _negotiated(host, target, profile), False


async def _route(host, compatibility=None):
    if host in _routes and _routes[host][0] > time.monotonic():
        _, catalog, declaration = _routes[host]
    else:
        try:
            async with asyncio.timeout(1.2):
                catalog, declaration = await _discover(host)
        except PurchaseRefused:
            raise
        except CATALOG_ERRORS:
            catalog, declaration = None, False
        has_catalog = catalog and (catalog.lookup or catalog.search)
        _routes[host] = (time.monotonic() + (300 if has_catalog else 60), catalog, declaration)
        _routes.move_to_end(host)
        if len(_routes) > 512:
            _routes.popitem(last=False)
    if declaration and compatibility is not None and compatibility.version == "v2":
        compatibility.checkout = "profile_only"
    return catalog


def _exact_shopify_item(product, host, url, handle, variant):
    """Only an exact catalog observation. No alias, SKU substitution or unrequested option."""
    variants = product["variants"]
    if (product.get("url") != url or product.get("handle", handle) not in (url.rsplit("/", 1)[1], handle)
            or not re.fullmatch(r"gid://shopify/Product/[1-9][0-9]{0,19}", product.get("id", ""))
            or not isinstance(variants, list) or len(variants) != 1):
        return False
    option = variants[0]
    if (option["id"] != f"gid://shopify/ProductVariant/{variant}"
            or option.get("seller_product_id", product["id"]) != product["id"]
            or option.get("url", url) not in (url, f"{url}?variant={variant}")):
        return False
    for item in (product, option):
        seller = item.get("seller", {})
        origin = f"https://{host}"
        if seller.get("domain", host) != host or seller.get("url", origin) not in (origin, origin + "/"):
            return False
    return _consistent_stock(product, option)


def _consistent_stock(product, option):
    stock = option["availability"]
    # _observations checks price and boolean stock and marks backorders and
    # preorders unavailable. An inconsistent positive answer is no evidence.
    if stock["available"] is True:
        # Inspect explicit stock records only. The parent and the selected option
        # must agree, including stock nested under inventory or commerce facts.
        pending = [product, option]
        while pending:
            state = pending.pop()
            if not isinstance(state, dict):
                return False
            pending.extend(state[k] for k in ("availability", "inventory", "commerce_facts_v1", "commerceFactsV1")
                           if k in state)
            if any(state.get(k, True) is not True for k in ("available", "available_for_sale", "availableForSale",
                                                           "in_stock", "inStock", "catalog_available")):
                return False
            # Shopify can accept backorders while availableForSale is true.
            # A supplied negative flag needs an explicit boolean all-clear.
            if any(state.get(k, False) is not False for k in ("currentlyNotInStock", "currently_not_in_stock")):
                return False
            for k in ("status", "stock_status", "stockStatus", "availability_status", "availabilityStatus"):
                if k not in state:
                    continue
                # Only this exact field drives _observations' delayed-stock downgrade.
                if state is stock and k == "status":
                    if state[k] not in ("in_stock", "low_stock", "backorder", "preorder"):
                        return False
                elif state[k] not in ("in_stock", "low_stock", "available", "active"):
                    return False
            for k in ("available_quantity", "availableQuantity", "quantity_available", "quantityAvailable",
                      "inventory_quantity", "inventoryQuantity",
                      "stock_quantity", "stockQuantity", "quantity"):
                if k in state and (type(state[k]) is not int or state[k] < 1):
                    return False
    return True


async def _products(host, url, variant, market, *, for_read=False, exact_handle=None, compatibility=None):
    catalog = await _route(host, compatibility)
    if not catalog:
        return []
    if compatibility is not None and catalog.checkout:
        compatibility.checkout = "advertised"
    shopify = urlsplit(catalog.endpoint).hostname.endswith(SHOPIFY_SUFFIX)
    wix = urlsplit(catalog.endpoint).hostname == "www.wixapis.com"
    query = urlsplit(url).path.rstrip("/").split("/")[-1]
    if exact_handle is not None and not (for_read and shopify and catalog.lookup and native_id(variant)
                                         and market == "US" and url == f"https://{host}/products/{query}"):
        return []
    if catalog.lookup and variant and ((shopify and native_id(variant))
                                        or (wix and re.fullmatch(UUID, variant)) or (not shopify and not wix)):
        action = "lookup"
        args = {"ids": [f"gid://shopify/ProductVariant/{variant}" if shopify else variant]}
    elif catalog.search and re.fullmatch("[a-zA-Z0-9_-]{1,160}", query):
        action = "search"
        args = {"query": query.replace("-", " ").replace("_", " ")}
    else:
        return []
    args["context"] = {"address_country": market}
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": action + "_catalog",
                      "arguments": {"meta": {"ucp-agent": {"profile": agent_profile_url()}}, "catalog": args}}}
    response = await _request(host, catalog.endpoint, rpc)
    return _catalog_products(response, host, url, variant, action, shopify, args,
                             for_read=for_read, exact_handle=exact_handle)


def _catalog_products(response, host, url, variant, action, shopify, args, *, for_read=False, exact_handle=None):
    query = urlsplit(url).path.rstrip("/").split("/")[-1]
    result = response["result"]
    data = result["structuredContent"]
    if (response.get("jsonrpc") != "2.0" or type(response.get("id")) is not int or response["id"] != 1
            or "error" in response or result.get("isError", False) is not False
            or data["ucp"]["version"] != VERSION or data["ucp"]["status"] != "success"
            or not _supports(data["ucp"], action) or not isinstance(data["products"], list)
            or any(m.get("type") == "error" for m in data.get("messages", []))):
        return []
    if exact_handle is not None:
        # The encoded path was only compared, never sent as a request target.
        products = data["products"]
        if len(products) != 1 or not _exact_shopify_item(products[0], host, url, exact_handle, variant):
            return []
        return products
    # The purchase comparison always requires the literal URL. A headless
    # Shopify store may publish its own checkout subdomain in its delegated
    # catalog. This is data only. Never request the alias or use it for checkout.
    matched = [p for p in data["products"] if p.get("url") == url]
    if (not matched and for_read and shopify and action == "lookup" and len(data["products"]) == 1
            and not host.endswith(SHOPIFY_SUFFIX) and re.fullmatch(r"[a-z0-9-]{1,160}", query)
            and url == f"https://{host}/products/{query}"):
        product = data["products"][0]
        alias = "checkout." + host
        if (product.get("url") == f"https://{alias}/products/{query}" and product.get("handle") == query
                and re.fullmatch(r"gid://shopify/Product/[1-9][0-9]{0,19}", product.get("id", ""))
                and len(product["variants"]) == 1 and product["variants"][0].get("id") == args["ids"][0]
                and agenpaz_eligibility.page_host_ok(alias)
                and agenpaz_eligibility.admission.seller_registrable_domain(host) == host):
            matched = [product]
    if shopify and action == "lookup" and not any(
            v.get("id") == args["ids"][0] for p in matched for v in p["variants"]):
        return []
    return matched


def _observations(products, *, for_comparison=False):
    if len(products) != 1:
        return {}
    product = products[0]
    variants = product["variants"]
    if not isinstance(variants, list) or not 1 <= len(variants) <= 100:
        return {}
    seen = {}
    for v in variants:
        # A SKU or a product ID must identify exactly one variant. Never
        # collapse an option set or pick the first search result.
        aliases = {v["id"], v.get("sku")}
        if v["id"].startswith("gid://shopify/ProductVariant/"):
            aliases.add(v["id"].removeprefix("gid://shopify/ProductVariant/"))
        if len(variants) == 1 and not v.get("options"):
            aliases.add(product.get("id"))
        price, available = v["price"], v["availability"]["available"]
        if (type(available) is not bool or type(price["amount"]) is not int or price["amount"] <= 0
                or not re.fullmatch("[A-Z]{3}", price["currency"])):
            return {}
        if for_comparison and not _consistent_stock(product, v):
            return {}
        if v["availability"].get("status") in ("backorder", "preorder"):
            available = False  # The store takes the order and sends it later. Prepare never buys that.
        for key in aliases:
            if isinstance(key, str) and key:
                seen[key] = None if key in seen else (price["amount"], price["currency"], available)
    return {k: v for k, v in seen.items() if v is not None}


def comparison(observations, variant, currency, unit_minor):
    """Only a single exact observation in the same currency can match or disagree."""
    check = observations.get(variant)
    if not check or check[1] != currency:
        return "unverified"
    return "conflict" if check[0] != unit_minor or not check[2] else "match"


async def _probe(host, url, variant, market, *, compatibility=None):
    try:
        async with asyncio.timeout(1.8):
            products = await _products(host, url, variant, market, compatibility=compatibility)
            facts = _observations(products, for_comparison=True)
            LOG.info("agenpaz_ucp_catalog outcome=%s", "observed" if facts else "no_evidence")
            return facts
    except PurchaseRefused:
        # A store budget refusal applies to every reader.
        raise
    except CATALOG_ERRORS:
        LOG.info("agenpaz_ucp_catalog outcome=unavailable")
        return {}


async def checked(host, url, variant, market, native, *, compatibility=None):
    """Bound the diagnostic alone. Never cancel policy, writeback or the native proof."""
    if os.getenv(FLAG) != "1" or not url or variant is None:
        return await native()
    if not agenpaz_eligibility.page_host_ok(host) or not url.startswith(f"https://{host}/"):
        raise unverified("product_url_mismatch")
    if compatibility is not None:
        compatibility.catalog = compatibility.checkout = "unverified"
    try:
        with store_fetch_budget.catalog_comparison():
            observations = await _probe(host, url, variant, market, compatibility=compatibility)
    except store_fetch_budget.DiagnosticCapacity:
        LOG.info("agenpaz_ucp_catalog outcome=capacity")
        observations = {}
    answer = await native()
    if not variant or answer is None or isinstance(answer, (Response, dict)):
        return answer
    if observations and answer.variant_id == variant:
        status = comparison(observations, variant, answer.currency, answer.unit_minor)
        if compatibility is not None:
            compatibility.catalog = status
        if status != "unverified":
            LOG.info("agenpaz_ucp_catalog comparison=%s", status)
    return answer

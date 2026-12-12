"""Read boundaries for merchant-granted Magento store views (PaaS / Open Source)."""
from __future__ import annotations

import hashlib
import math
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

import httpx

from adapters.magento_adapter import normalize_magento_store_url
from services.commerce_index_source_service import resolve_active_catalog_source
from services.market_registry import market_or_none
from services.public_https_transport import PublicHTTPSTransport


class MagentoGrantError(ValueError):
    pass


class MagentoReadError(ValueError):
    pass


@dataclass(frozen=True)
class MagentoScope:
    store_id: str
    store_url: str
    view: str
    market: str
    currency: str
    storage: str
    matching: bool
    live: bool
    discovery: bool = False

    @property
    def identity_prefix(self) -> str:
        return hashlib.sha256(f"{self.store_id}\0{self.view}\0{self.market}".encode()).hexdigest()[:24]


def catalog_enabled() -> bool:
    return os.getenv("MAGENTO_MERCHANT_CATALOG_ENABLED", "").strip().lower() == "true"


async def resolve_magento_scope(store: Mapping[str, Any], store_view_code: str) -> MagentoScope:
    if not catalog_enabled():
        raise MagentoGrantError("Magento merchant catalog is disabled")
    source = await resolve_active_catalog_source(merchant_id=store["merchant_id"], provider="magento")
    cfg = (source or {}).get("source_config_json") or {}
    try:
        grant = cfg.get("magento_views", {}).get(store["store_id"], {}).get(store_view_code, {})
        if not isinstance(grant, dict):
            raise TypeError
    except (TypeError, AttributeError):
        raise MagentoGrantError("Invalid Magento source contract") from None
    supported = {"store_url", "market", "currency", "catalog_storage", "allow_matching", "allow_discovery",
                 "allow_live_quote", "expires_at", "retained_use"}
    if set(grant) - supported:
        raise MagentoGrantError("Unrecognized Magento source terms require review")
    url = normalize_magento_store_url(store.get("domain"))
    market = grant.get("market")
    currency = grant.get("currency")
    mode = grant.get("catalog_storage")
    if (
        not url or grant.get("store_url") != url or not market_or_none(market)
        or market != str(market).upper() or not isinstance(currency, str)
        or not re.fullmatch(r"[A-Z]{3}", currency)
        or mode not in {"durable", "request_only"}
        or not re.fullmatch(r"[A-Za-z0-9_]{1,64}", store_view_code)
    ):
        raise MagentoGrantError("Active source grant for this store and view required")
    if "expires_at" in grant:
        try:
            end = datetime.fromisoformat(str(grant["expires_at"]).replace("Z", "+00:00"))
            if end.tzinfo is None or end <= datetime.now(timezone.utc):
                raise ValueError
        except ValueError:
            raise MagentoGrantError("Magento source term has ended or lacks a timezone") from None
    if mode == "durable" and grant.get("retained_use") != "ongoing_publication_and_derivatives":
        # Existing serving/index systems retain derived data. A time-limited or
        # revocable-content agreement cannot safely use this durable sink.
        raise MagentoGrantError("Durable intake requires ongoing rights to publish and retain derived catalog data")
    return MagentoScope(store["store_id"], url, store_view_code, market, currency,
                        mode, grant.get("allow_matching") is True, grant.get("allow_live_quote") is True,
                        grant.get("allow_discovery") is True)


_CONFIG = "query { storeConfig { store_code website_id base_currency_code secure_base_link_url product_url_suffix } }"
_SCHEMA = """query {
  storeConfig { store_code }
  __schema { queryType { fields { name } } mutationType { fields { name } } }
}"""
_OFFER = """query MagentoOffer($sku: String!) {
  storeConfig { store_code }
  products(filter: {sku: {eq: $sku}}, pageSize: 2) { items {
    __typename sku stock_status price_range { minimum_price { final_price { value currency } } }
    ... on ConfigurableProduct { variants { product {
      sku stock_status price_range { minimum_price { final_price { value currency } } }
    } } }
  } }
}"""


async def graphql(scope: MagentoScope, query: str, variables: dict | None = None) -> dict:
    try:
        async with httpx.AsyncClient(transport=PublicHTTPSTransport(), timeout=10,
                                     trust_env=False, follow_redirects=False) as client:
            response = await client.post(
                f"{scope.store_url}/graphql", headers={"Store": scope.view, "Content-Currency": scope.currency},
                json={"query": query, "variables": variables or {}},
            )
            response.raise_for_status()
            result = response.json()
            if not isinstance(result, dict) or result.get("errors"):
                raise MagentoReadError("Magento rejected the storefront query")
            data = result.get("data") or {}
            if data.get("storeConfig", {}).get("store_code") != scope.view:
                raise MagentoReadError("Storefront did not confirm the authorized store view")
            return data
    except (httpx.HTTPError, TypeError, AttributeError, ValueError) as exc:
        raise MagentoReadError("Storefront did not confirm the requested facts") from exc


async def catalog_store_config(scope: MagentoScope) -> dict:
    # REST product repository prices are denominated in website base currency.
    config = (await graphql(scope, _CONFIG))["storeConfig"]
    if config.get("base_currency_code") != scope.currency:
        raise MagentoReadError("Catalog grant currency must match the Magento base currency")
    if type(config.get("website_id")) is not int or config["website_id"] <= 0:
        raise MagentoReadError("Storefront did not confirm the store view website")
    return config


async def storefront_capabilities(scope: MagentoScope) -> dict:
    """Introspection may be disabled independently of the storefront."""
    try:
        data = await graphql(scope, _SCHEMA)
        schema = data["__schema"]
        queries = {f["name"] for f in schema["queryType"]["fields"]}
        mutations = {f["name"] for f in (schema.get("mutationType") or {}).get("fields", [])}
        return {"storefront_graphql": True, "products": "products" in queries,
                "guest_cart": bool(mutations & {"createGuestCart", "createEmptyCart"}),
                "add_to_cart": "addProductsToCart" in mutations}
    except (MagentoReadError, AttributeError, KeyError, TypeError):
        return {"storefront_graphql": None, "products": None, "guest_cart": None, "add_to_cart": None}


_SALABLE = """query MagentoSalable($skus: [String!]) {
  storeConfig { store_code }
  products(filter: {sku: {in: $skus}}, pageSize: 100) { total_count items {
    sku stock_status
    ... on ConfigurableProduct { variants { product { sku stock_status } } }
  } }
}"""


async def storefront_salable(scope: MagentoScope, skus: list[str]) -> dict[str, bool]:
    """What this store view can sell now, for one catalog page of parent SKUs.

    Magento's storefront applies its own salability (MSI reservations included). A SKU it
    does not return (out of stock and hidden, not visible in this view, disabled) reads as
    not salable; a child is salable only with its parent. Quantities are not exposed."""
    wanted = list(dict.fromkeys(sku for sku in skus if isinstance(sku, str) and sku))
    if not wanted:
        return {}
    if len(wanted) > 100:
        raise MagentoReadError("Too many SKUs for one storefront stock read")
    data = await graphql(scope, _SALABLE, {"skus": wanted})
    page = data.get("products") or {}
    items = page.get("items")
    if not isinstance(items, list) or not isinstance(page.get("total_count"), int) or page["total_count"] > 100:
        raise MagentoReadError("Storefront stock read incomplete")
    requested = set(wanted)
    salable: dict[str, bool] = {}
    for item in items:
        if not isinstance(item, dict) or item.get("sku") not in requested:
            continue  # Never let a returned row speak for a SKU we did not ask about.
        parent_ok = item.get("stock_status") == "IN_STOCK"
        salable[item["sku"]] = parent_ok
        for row in item.get("variants") or []:
            child = (row or {}).get("product") or {}
            if isinstance(child.get("sku"), str):
                salable[child["sku"]] = parent_ok and child.get("stock_status") == "IN_STOCK"
    return salable


async def verify_live_offer(scope: MagentoScope, *, parent_sku: str, variant_sku: str) -> dict:
    if not scope.live:
        raise MagentoGrantError("Live quote use requires a store-view grant")
    data = await graphql(scope, _OFFER, {"sku": parent_sku})
    items = (data.get("products") or {}).get("items") or []
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict) or items[0].get("sku") != parent_sku:
        raise MagentoReadError("Exact parent SKU unavailable")
    parent = items[0]
    if parent.get("__typename") == "ConfigurableProduct":
        candidates = [row.get("product") or {} for row in parent.get("variants") or []]
    elif parent.get("__typename") in {"SimpleProduct", "VirtualProduct"}:
        candidates = [parent]
    else:
        raise MagentoReadError("Unsupported product type")
    matches = [item for item in candidates if item.get("sku") == variant_sku]
    if len(matches) != 1:
        raise MagentoReadError("Exact variant unavailable")
    item = matches[0]
    stock = item.get("stock_status")
    statuses = {"IN_STOCK", "OUT_OF_STOCK"}
    price = ((item.get("price_range") or {}).get("minimum_price") or {}).get("final_price") or {}
    amount = price.get("value")
    if (stock not in statuses or parent.get("stock_status") not in statuses or price.get("currency") != scope.currency
            or isinstance(amount, bool) or not isinstance(amount, (int, float)) or not math.isfinite(amount) or amount <= 0):
        raise MagentoReadError("Exact market price and availability unavailable")
    return {"parent_sku": parent_sku, "variant_sku": variant_sku, "market": scope.market,
            "store_view_code": scope.view, "amount": amount, "currency": scope.currency,
            "available": parent["stock_status"] == stock == "IN_STOCK",
            "checked_at": datetime.now(timezone.utc).isoformat(), "source": "magento_storefront_graphql"}

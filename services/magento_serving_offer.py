"""Bind an offers.resolve cache row to the merchant's current Magento grant."""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

from db.database import IS_POSTGRES
from services import magento_catalog


_SCOPED_STORE = """SELECT store_id, merchant_id, domain FROM merchant_stores
    WHERE merchant_id = :merchant AND store_id = :store AND platform = 'magento'
      AND status IN ('active', 'connected')"""
_SCOPED_STORE_POSTGRES = _SCOPED_STORE + " AND CAST(api_key AS jsonb)->>'catalog_policy' = 'source_contract'"
_SCOPED_STORE_SQLITE = _SCOPED_STORE + """
    AND CASE WHEN json_valid(api_key) THEN json_extract(api_key, '$.catalog_policy') END = 'source_contract'"""


@dataclass(frozen=True)
class MagentoOfferTarget:
    scope: magento_catalog.MagentoScope
    parent_sku: str
    variant_sku: str
    merchant_id: str
    product_id: str
    variant_id: str


async def serving_scope(db, merchant_id, product, buyer_market, scope_cache):
    """Read the active binding once per merchant/store/view in the request."""
    meta = product.get("platform_metadata") or {}
    if not isinstance(meta, dict):
        return None
    store_id, view = meta.get("magento_store_id"), meta.get("store_view_code")
    if (not magento_catalog.catalog_enabled() or not buyer_market or buyer_market != meta.get("market")
            or not isinstance(store_id, str) or not isinstance(view, str)):
        return None
    key = (merchant_id, store_id, view)
    if key not in scope_cache:
        scope_cache[key] = None
        # Do not load the merchant's catalog credential into the serving process.
        row = await db.fetch_one(
            _SCOPED_STORE_POSTGRES if IS_POSTGRES else _SCOPED_STORE_SQLITE,
            {"merchant": merchant_id, "store": store_id},
        )
        if row:
            try:
                scope_cache[key] = await magento_catalog.resolve_magento_scope(dict(row), view)
            except magento_catalog.MagentoGrantError:
                pass
    scope = scope_cache[key]
    entity_id = meta.get("magento_entity_id")
    if (not scope or scope.storage != "durable" or not scope.matching or not scope.discovery
            or (buyer_market, product.get("currency")) != (scope.market, scope.currency)
            or meta.get("store_url") != scope.store_url
            or not entity_id or product.get("id") != f"{scope.identity_prefix}-{entity_id}"):
        return None
    return scope


def referral_destination(scope, product):
    url = product.get("online_store_url")
    if not isinstance(url, str) or url != (product.get("platform_metadata") or {}).get("canonical_url"):
        return None
    try:
        parsed = urlsplit(url)
        origin = urlsplit(scope.store_url)
        if (parsed.scheme == "https" and parsed.netloc == origin.netloc and parsed.path
                and not parsed.query and not parsed.fragment and not parsed.username and not parsed.password):
            return url
    except ValueError:
        pass
    return None


def live_target(scope, product: dict, chosen: dict, source: dict) -> MagentoOfferTarget | None:
    """Exact child SKU of the selected catalog variant, never a PDP or checkout URL."""
    parent_sku, variant_sku = product.get("sku"), chosen.get("sku")
    variant_id = source.get("variant_id")
    if (not scope.live or not parent_sku or not variant_sku or not variant_id
            or source.get("product_id") != product.get("id")):
        return None
    matches = [v for v in product.get("variants") or [] if isinstance(v, dict)
               and str(v.get("variant_id") or v.get("id")) == variant_id]
    if len(matches) != 1 or matches[0].get("sku") != variant_sku:
        return None
    return MagentoOfferTarget(scope, parent_sku, variant_sku, source["merchant_id"], source["product_id"], variant_id)

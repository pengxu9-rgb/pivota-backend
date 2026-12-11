from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field, field_validator, model_validator

from adapters.magento_adapter import MagentoAdapter, MagentoProductAdapter, normalize_magento_store_url
from db.products import upsert_product_cache
from services import magento_catalog
from services.retailer_ingest.single_writer_lock import SingleWriterLockError, retailer_ingest_lock
from services.catalog_sync_service import ingest_standard_products, make_catalog_product_key, prune_missing_catalog_products_for_source
from db.database import database
from services.store_lifecycle_service import sync_catalog_merchant_status
from utils.auth import get_current_user


router = APIRouter(prefix="/integrations/magento", tags=["Magento Integration"])


class MagentoConnectRequest(BaseModel):
    merchant_id: str = Field(min_length=1, max_length=128)
    store_url: str = Field(min_length=1, max_length=512)
    access_token: str = Field(min_length=1, max_length=2048)
    store_view_code: str = Field(default="default", min_length=1, max_length=64)
    currency: str = Field(default="USD", min_length=3, max_length=3)
    use_catalog_grant: bool = False
    store_name: Optional[str] = Field(default=None, max_length=255)
    adobe_io_client_id: Optional[str] = Field(default=None, min_length=1, max_length=128)
    adobe_io_provider_id: Optional[str] = Field(default=None, min_length=1, max_length=128)

    @field_validator("adobe_io_client_id", "adobe_io_provider_id", mode="before")
    @classmethod
    def strip_adobe_io_identifiers(cls, value: Any) -> Optional[str]:
        if value is None:
            return None
        normalized = str(value).strip()
        if not normalized:
            raise ValueError("Adobe I/O identifiers cannot be blank")
        return normalized

    @field_validator("adobe_io_provider_id")
    @classmethod
    def validate_adobe_io_provider_id(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        raw = value[9:] if value.lower().startswith("urn:uuid:") else value
        try:
            return str(uuid.UUID(raw))
        except ValueError as exc:
            raise ValueError("adobe_io_provider_id must be a UUID or urn:uuid UUID") from exc

    @model_validator(mode="after")
    def require_complete_adobe_io_binding(self) -> "MagentoConnectRequest":
        if bool(self.adobe_io_client_id) != bool(self.adobe_io_provider_id):
            raise ValueError(
                "adobe_io_client_id and adobe_io_provider_id must be provided together"
            )
        return self


def _authorize_merchant(current_user: dict, merchant_id: str) -> None:
    if current_user.get("role") not in {"merchant", "employee", "admin", "super_admin"}:
        raise HTTPException(status_code=403, detail="Not authorized")
    if current_user.get("role") == "merchant" and current_user.get("merchant_id") != merchant_id:
        raise HTTPException(status_code=403, detail="Can only connect your own store")


def _parse_credentials(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    try:
        parsed = json.loads(str(raw or "{}"))
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}


def _credential_blob(
    body: MagentoConnectRequest,
    test_result: dict,
    *,
    existing_credentials: Optional[Dict[str, Any]] = None,
) -> str:
    adobe_io_client_id = body.adobe_io_client_id
    if adobe_io_client_id is None:
        adobe_io_client_id = str(
            (existing_credentials or {}).get("adobe_io_client_id") or ""
        ).strip() or None
    provider_source = (
        f"urn:uuid:{body.adobe_io_provider_id}" if body.adobe_io_provider_id else None
    )
    if provider_source is None:
        provider_source = str(
            (existing_credentials or {}).get("adobe_io_provider_source") or ""
        ).strip().lower() or None
    return json.dumps(
        {
            "access_token": body.access_token,
            "store_view_code": body.store_view_code,
            "currency": str(test_result.get("currency") or body.currency).upper(),
            "product_url_suffix": test_result.get("product_url_suffix"),
            "deployment_type": "paas_or_open_source",
            **({"catalog_policy": "source_contract"} if body.use_catalog_grant or
               (existing_credentials or {}).get("catalog_policy") == "source_contract" else {}),
            **({"adobe_io_client_id": adobe_io_client_id.strip()} if adobe_io_client_id else {}),
            **({"adobe_io_provider_source": provider_source} if provider_source else {}),
        },
        separators=(",", ":"),
    )


@router.post("/connect")
async def connect_magento(
    body: MagentoConnectRequest,
    current_user: dict = Depends(get_current_user),
):
    """Connect Adobe Commerce PaaS/on-prem or Magento Open Source.

    Adobe Commerce as a Cloud Service uses IMS server-to-server credentials and
    is intentionally not accepted by this Integration Token flow.
    """
    _authorize_merchant(current_user, body.merchant_id)
    if body.use_catalog_grant and not magento_catalog.catalog_enabled():
        raise HTTPException(403, "Magento merchant catalog is disabled")
    adapter = MagentoAdapter(
        {
            "store_url": body.store_url,
            "access_token": body.access_token,
            "store_view_code": body.store_view_code,
        }
    )
    valid, error = adapter.validate_config()
    if not valid:
        raise HTTPException(status_code=400, detail=error)
    test_result = await adapter.test_connection()
    if not test_result.get("success"):
        raise HTTPException(
            status_code=400,
            detail=f"Magento connection failed: {test_result.get('error')}",
        )

    existing = await database.fetch_one(
        """
        SELECT store_id, api_key, last_sync
        FROM merchant_stores
        WHERE merchant_id = :merchant_id
          AND platform = 'magento'
          AND domain = :domain
        LIMIT 1
        """,
        {"merchant_id": body.merchant_id, "domain": adapter.store_url},
    )
    existing_credentials = _parse_credentials(dict(existing).get("api_key")) if existing else {}
    if (existing and dict(existing).get("last_sync") and body.use_catalog_grant
            and existing_credentials.get("catalog_policy") != "source_contract"):
        raise HTTPException(409, "Reconcile existing unscoped catalog IDs before switching source policy")
    credential_blob = _credential_blob(
        body,
        test_result,
        existing_credentials=existing_credentials,
    )
    if existing:
        store_id = str(existing["store_id"])
        await database.execute(
            """
            UPDATE merchant_stores
            SET api_key = :api_key,
                name = :name,
                status = 'active',
                connected_at = CURRENT_TIMESTAMP
            WHERE store_id = :store_id
            """,
            {
                "store_id": store_id,
                "api_key": credential_blob,
                "name": body.store_name or test_result.get("store_name") or adapter.store_url,
            },
        )
    else:
        store_id = f"store_magento_{uuid.uuid4().hex}"
        await database.execute(
            """
            INSERT INTO merchant_stores
                (store_id, merchant_id, platform, domain, name, api_key, status, connected_at)
            VALUES
                (:store_id, :merchant_id, 'magento', :domain, :name, :api_key, 'active', CURRENT_TIMESTAMP)
            """,
            {
                "store_id": store_id,
                "merchant_id": body.merchant_id,
                "domain": adapter.store_url,
                "name": body.store_name or test_result.get("store_name") or adapter.store_url,
                "api_key": credential_blob,
            },
        )
    persisted_credentials = _parse_credentials(credential_blob)
    adobe_io_configured = bool(
        persisted_credentials.get("adobe_io_client_id")
        and persisted_credentials.get("adobe_io_provider_source")
    )
    await sync_catalog_merchant_status(body.merchant_id, reason="magento_connect")
    return {
        "status": "success",
        "platform": "magento",
        "store_id": store_id,
        "product_count": int(test_result.get("product_count") or 0),
        "catalog_sync_path": (f"/integrations/magento/{store_id}/catalog/sync-page"
                              if persisted_credentials.get("catalog_policy") == "source_contract"
                              else "/products/sync-universal/"),
        "telemetry_mode": (
            "adobe_io_events_plus_universal_collectors"
            if adobe_io_configured
            else "universal_web_server_collectors"
        ),
        "native_eventing": (
            "adobe_io_events_configured"
            if adobe_io_configured
            else "not_configured"
        ),
        "adobe_io_webhook_path": f"/webhooks/adobe-commerce/{store_id}",
    }


@router.get("/{store_id}/status")
async def magento_status(
    store_id: str,
    current_user: dict = Depends(get_current_user),
):
    store = await database.fetch_one(
        """
        SELECT store_id, merchant_id, domain, status, api_key
        FROM merchant_stores
        WHERE store_id = :store_id AND platform = 'magento'
        """,
        {"store_id": store_id},
    )
    if not store:
        raise HTTPException(status_code=404, detail="Magento store not found")
    store = dict(store)
    _authorize_merchant(current_user, str(store["merchant_id"]))
    try:
        credentials = json.loads(store.get("api_key") or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        credentials = {}
    adobe_io_configured = bool(
        str(credentials.get("adobe_io_client_id") or "").strip()
        and str(credentials.get("adobe_io_provider_source") or "").strip()
    )
    return {
        "status": store.get("status"),
        "platform": "magento",
        "store_id": store_id,
        "store_url": normalize_magento_store_url(store.get("domain")),
        "store_view_code": credentials.get("store_view_code") or "default",
        "currency": credentials.get("currency") or "USD",
        "product_url_suffix": credentials.get("product_url_suffix"),
        "deployment_type": credentials.get("deployment_type") or "paas_or_open_source",
        "catalog_adapter": "native_rest",
        "telemetry_mode": (
            "adobe_io_events_plus_universal_collectors"
            if adobe_io_configured
            else "universal_web_server_collectors"
        ),
        "canonical_event_path": "/merchant-events/v1/batch",
        "native_eventing": (
            "adobe_io_events_configured" if adobe_io_configured else "not_configured"
        ),
        "adobe_io_webhook_path": f"/webhooks/adobe-commerce/{store_id}",
        "adobe_io_client_id_configured": adobe_io_configured,
        "adobe_io_provider_configured": adobe_io_configured,
    }


class MagentoViewRequest(BaseModel):
    store_view_code: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_]+$")


class MagentoCatalogPageRequest(MagentoViewRequest):
    limit: int = Field(default=50, ge=1, le=100)
    after_entity_id: int = Field(default=0, ge=0)
    updated_since: Optional[datetime] = None

    @field_validator("updated_since")
    @classmethod
    def require_timezone(cls, value):
        if value and value.tzinfo is None:
            raise ValueError("updated_since must include a UTC offset")
        return value


class MagentoLiveOfferRequest(MagentoViewRequest):
    parent_sku: str = Field(min_length=1, max_length=64)
    variant_sku: str = Field(min_length=1, max_length=64)
    market: str = Field(pattern=r"^[A-Z]{2}$")
    currency: str = Field(pattern=r"^[A-Z]{3}$")


async def _scoped_store(store_id, body, current_user):
    row = await database.fetch_one(
        """SELECT store_id, merchant_id, domain, api_key FROM merchant_stores
           WHERE store_id = :store_id AND platform = 'magento' AND status IN ('active', 'connected')""",
        {"store_id": store_id},
    )
    if not row:
        raise HTTPException(404, "Active Magento store not found")
    store = dict(row)
    _authorize_merchant(current_user, store["merchant_id"])
    credentials = _parse_credentials(store.get("api_key"))
    if credentials.get("catalog_policy") != "source_contract":
        raise HTTPException(403, "Store requires a scoped catalog connection")
    try:
        scope = await magento_catalog.resolve_magento_scope(store, body.store_view_code)
    except magento_catalog.MagentoGrantError as exc:
        raise HTTPException(403, str(exc)) from exc
    return store, credentials, scope


@router.post("/{store_id}/capabilities")
async def magento_capabilities(store_id: str, body: MagentoViewRequest, current_user: dict = Depends(get_current_user)):
    _, credentials, scope = await _scoped_store(store_id, body, current_user)
    # Do not read product content solely to probe a request-only or restricted source.
    catalog_read = None
    if scope.storage == "durable" and scope.matching:
        probe = await MagentoAdapter({**credentials, "store_url": scope.store_url,
                                      "store_view_code": scope.view}).test_connection(strict=True)
        catalog_read = probe["success"]
    return {"catalog_read": catalog_read, **await magento_catalog.storefront_capabilities(scope)}


@router.post("/{store_id}/live-offer")
async def magento_live_offer(store_id: str, body: MagentoLiveOfferRequest, current_user: dict = Depends(get_current_user)):
    _, _, scope = await _scoped_store(store_id, body, current_user)
    if (body.market, body.currency) != (scope.market, scope.currency):
        raise HTTPException(409, "Market or currency does not match the authorized store view")
    try:
        return await magento_catalog.verify_live_offer(scope, parent_sku=body.parent_sku, variant_sku=body.variant_sku)
    except magento_catalog.MagentoGrantError as exc:
        raise HTTPException(403, str(exc)) from exc
    except magento_catalog.MagentoReadError as exc:
        raise HTTPException(409, str(exc)) from exc


async def _catalog_page(store, credentials, scope, body):
    try:
        config = await magento_catalog.catalog_store_config(scope)
    except magento_catalog.MagentoReadError as exc:
        raise HTTPException(409, str(exc)) from exc
    withdrawn = []
    products, next_id, error = await MagentoProductAdapter.fetch_products(
        store_url=scope.store_url, access_token=credentials.get("access_token"),
        merchant_id=store["merchant_id"], store_view_code=scope.view, currency=scope.currency,
        limit=body.limit, updated_since=body.updated_since, after_entity_id=body.after_entity_id,
        withdrawn_entity_ids=withdrawn, website_id=config["website_id"],
        product_url_suffix=config.get("product_url_suffix"),
        salable_lookup=lambda skus: magento_catalog.storefront_salable(scope, skus),
    )
    if error:
        raise HTTPException(502, error)

    payloads = []
    base_link = normalize_magento_store_url(config.get("secure_base_link_url"))
    for product in products:
        native_id = product.id
        product.id = product.product_id = f"{scope.identity_prefix}-{native_id}"
        # Carry the observed PDP into the existing attributed /r referral path.
        # Only a base link on the merchant's connected host is trusted.
        if product.online_store_url and base_link and urlsplit(base_link).netloc == urlsplit(scope.store_url).netloc:
            product.online_store_url = base_link + product.online_store_url[len(scope.store_url):]
        else:
            product.online_store_url = None
        product.platform_metadata.update({
            "canonical_url": product.online_store_url, "magento_entity_id": native_id,
            "magento_store_id": scope.store_id, "store_view_code": scope.view, "market": scope.market,
        })
        payloads.append(product.model_dump(mode="json"))

    return payloads, next_id, withdrawn


@router.post("/{store_id}/catalog/read-page")
async def magento_read_page(store_id: str, body: MagentoCatalogPageRequest, response: Response,
                            current_user: dict = Depends(get_current_user)):
    store, credentials, scope = await _scoped_store(store_id, body, current_user)
    if not scope.discovery:
        raise HTTPException(403, "Catalog discovery requires explicit store-view permission")
    payloads, next_id, _ = await _catalog_page(store, credentials, scope, body)
    response.headers["Cache-Control"] = "private, no-store"
    return {"store_id": store_id, "store_view_code": scope.view, "market": scope.market,
            "next_after_entity_id": int(next_id) if next_id else None, "products": payloads}


@router.post("/{store_id}/catalog/sync-page")
async def magento_sync_page(store_id: str, body: MagentoCatalogPageRequest, current_user: dict = Depends(get_current_user)):
    store, credentials, scope = await _scoped_store(store_id, body, current_user)
    if scope.storage != "durable" or not scope.matching or not scope.discovery:
        raise HTTPException(403, "Durable discovery and matching rights required for canonical intake")
    try:
        async with retailer_ingest_lock(database, lock_name="magento-catalog:" + scope.identity_prefix):
            return await _apply_catalog_page(store, credentials, scope, body)
    except SingleWriterLockError as exc:
        raise HTTPException(409, "Another catalog sync is running for this store view") from exc


async def _apply_catalog_page(store, credentials, scope, body):
    store_id = scope.store_id
    payloads, next_id, withdrawn = await _catalog_page(store, credentials, scope, body)
    result = await ingest_standard_products(
        merchant_id=store["merchant_id"], platform="magento", product_payloads=payloads,
        source_system="universal_product_sync", source_ref=f"magento:{store_id}:{scope.view}", source_domain=scope.store_url,
    ) if payloads else {"products_ingested": 0}
    if result.get("products_ingested") != len(payloads) or result.get("commerce_index_v2_withheld"):
        raise HTTPException(409, "Incomplete canonical intake; retry this page")
    for product in payloads:
        await upsert_product_cache(store["merchant_id"], "magento", product["id"], product, ttl_seconds=604800)
    parents = {p["id"]: make_catalog_product_key(store["merchant_id"], "magento", p["id"]) for p in payloads}
    prune = await prune_missing_catalog_products_for_source(
        merchant_id=store["merchant_id"], platform="magento", source_system="universal_product_sync",
        source_domain=scope.store_url, valid_source_product_ids=list(parents),
        magento_page={
            "prefix": scope.identity_prefix, "after_id": body.after_entity_id,
            "upper_id": int(next_id) if next_id else 2**63 - 1, "is_full": body.updated_since is None,
            "withdrawn": [f"{scope.identity_prefix}-{i}" for i in withdrawn],
            "seen_parents": list(parents.values()),
            "seen_children": [f"{parents[p['id']]}/{v['id']}" for p in payloads for v in p["variants"]],
        },
    )
    if prune.get("tombstone_suppressed") and prune.get("stale_detected"):
        raise HTTPException(409, "Stale catalog rows found; reconcile with the existing prune controls and retry")
    if not next_id and (payloads or body.after_entity_id):
        from db.product_quality_backfill_jobs import enqueue_quality_backfill_if_needed
        await enqueue_quality_backfill_if_needed(merchant_id=store["merchant_id"], platform="magento",
                                                requested_by="universal_product_sync", force_refresh=True,
                                                missing_only=True)
    return {"store_id": store_id, "store_view_code": scope.view, "market": scope.market,
            "next_after_entity_id": int(next_id) if next_id else None, "reconciliation": prune, **result}

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse, urlunparse

import httpx

from services.catalog_identity import validated_source_gtin
from models.standard_product import (
    ProductStatus,
    StandardProduct,
    StandardProductVariant,
    validate_orderable,
)


logger = logging.getLogger(__name__)


def normalize_magento_store_url(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"https://{raw}"
    try:
        parsed = urlparse(raw)
    except ValueError:
        return ""
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        return ""
    host = parsed.hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith((".localhost", ".local")):
        return ""
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None and not literal.is_global:
        return ""
    return f"https://{parsed.netloc.lower()}{parsed.path.rstrip('/')}"


async def _validate_public_https_target(store_url: str) -> Tuple[str, str]:
    parsed = urlparse(store_url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("Magento Store URL must use HTTPS")
    loop = asyncio.get_running_loop()
    try:
        addresses = await loop.getaddrinfo(
            parsed.hostname,
            parsed.port or 443,
            type=socket.SOCK_STREAM,
        )
    except OSError as exc:
        raise ValueError("Magento Store hostname could not be resolved") from exc
    resolved = {entry[4][0] for entry in addresses if entry and entry[4]}
    if not resolved:
        raise ValueError("Magento Store hostname could not be resolved")
    for address in resolved:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError as exc:
            raise ValueError("Magento Store resolved to an invalid address") from exc
        if not ip.is_global:
            raise ValueError("Magento Store must resolve only to public IP addresses")
    return parsed.hostname, sorted(resolved)[0]


def _pinned_https_url(url: str, address: str) -> str:
    """Connect to a validated IP while the caller supplies the original TLS SNI/Host."""
    parsed = urlparse(url)
    address_host = f"[{address}]" if ipaddress.ip_address(address).version == 6 else address
    netloc = address_host if parsed.port in (None, 443) else f"{address_host}:{parsed.port}"
    return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, parsed.query, parsed.fragment))


def normalize_magento_store_view(value: Any) -> str:
    return str(value or "default").strip() or "default"


def build_magento_rest_base(store_url: Any, store_view_code: Any = "default") -> str:
    normalized_url = normalize_magento_store_url(store_url)
    if not normalized_url:
        return ""
    store_view = quote(normalize_magento_store_view(store_view_code), safe="")
    return f"{normalized_url}/rest/{store_view}/V1"


def build_magento_headers(access_token: Any) -> Dict[str, str]:
    return {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {str(access_token or '').strip()}",
    }


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value)) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default


def _parse_datetime(value: Any) -> Optional[datetime]:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _custom_attributes(raw: Dict[str, Any]) -> Dict[str, Any]:
    attributes: Dict[str, Any] = {}
    for item in raw.get("custom_attributes") or []:
        if not isinstance(item, dict):
            continue
        code = str(item.get("attribute_code") or "").strip()
        if code:
            attributes[code] = item.get("value")
    return attributes


def _barcode(attributes: Dict[str, Any]) -> Optional[str]:
    # Merchant SKU / Magento entity ID are local, never cross-seller identifiers.
    values = {valid for name in ("gtin", "ean", "upc", "barcode")
              if (valid := validated_source_gtin(attributes.get(name)))}
    return values.pop() if len(values) == 1 else None


def _extension_attributes(raw: Dict[str, Any]) -> Dict[str, Any]:
    value = raw.get("extension_attributes")
    return dict(value) if isinstance(value, dict) else {}


def _stock_state(raw: Dict[str, Any], *, scoped: bool = False) -> Tuple[int, bool, bool]:
    stock = _extension_attributes(raw).get("stock_item")
    if not isinstance(stock, dict):
        return 0, False, False
    quantity = max(0, _as_int(stock.get("qty")))
    if not scoped:
        # Connections made before scoped catalog grants keep their deployed behavior.
        in_stock = bool(stock.get("is_in_stock"))
        manage_stock = bool(stock.get("manage_stock", True))
        orderable = in_stock and (quantity > 0 or not manage_stock)
        return quantity if manage_stock else (1 if in_stock else 0), in_stock, orderable
    in_stock = stock.get("is_in_stock") in (True, 1, "1", "true")
    manage_stock = stock.get("manage_stock") not in (False, 0, "0", "false")
    orderable = in_stock and (quantity > 0 or not manage_stock)
    return (quantity if manage_stock else 1) if orderable else 0, in_stock, orderable


def _media_url(store_url: str, file_path: Any) -> Optional[str]:
    path = str(file_path or "").strip()
    if not path or path == "no_selection":
        return None
    if path.startswith(("http://", "https://")):
        return path
    return f"{store_url}/media/catalog/product/{path.lstrip('/')}"


def _product_images(raw: Dict[str, Any], store_url: str) -> List[str]:
    images: List[str] = []
    for entry in raw.get("media_gallery_entries") or []:
        if not isinstance(entry, dict) or bool(entry.get("disabled")):
            continue
        image = _media_url(store_url, entry.get("file"))
        if image and image not in images:
            images.append(image)
    attributes = _custom_attributes(raw)
    for code in ("image", "small_image", "thumbnail"):
        image = _media_url(store_url, attributes.get(code))
        if image and image not in images:
            images.append(image)
    return images


def _option_labels(parent: Dict[str, Any]) -> Dict[Tuple[str, str], str]:
    labels: Dict[Tuple[str, str], str] = {}
    options = _extension_attributes(parent).get("configurable_product_options")
    for option in options or []:
        if not isinstance(option, dict):
            continue
        code = str(option.get("attribute_code") or option.get("label") or "").strip()
        for value in option.get("values") or []:
            if not isinstance(value, dict):
                continue
            index = str(value.get("value_index") or "").strip()
            label = str(value.get("label") or index).strip()
            if code and index:
                labels[(code, index)] = label
    return labels


class MagentoAdapter:
    """Adobe Commerce PaaS/on-prem and Magento Open Source REST validation."""

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        config = config or {}
        self.store_url = normalize_magento_store_url(config.get("store_url"))
        self.access_token = str(config.get("access_token") or "").strip()
        self.store_view_code = normalize_magento_store_view(config.get("store_view_code"))

    def validate_config(self) -> Tuple[bool, Optional[str]]:
        parsed = urlparse(self.store_url)
        if parsed.scheme != "https" or not parsed.netloc:
            return False, "Magento Store URL must be a public HTTPS URL without credentials"
        if not self.access_token:
            return False, "Magento Integration Access Token is required"
        return True, None

    async def test_connection(self, *, strict: bool = False) -> Dict[str, Any]:
        valid, error = self.validate_config()
        if not valid:
            return {"success": False, "error": error}
        try:
            tls_hostname, pinned_address = await _validate_public_https_target(self.store_url)
        except ValueError as exc:
            return {"success": False, "error": str(exc)}
        base = build_magento_rest_base(self.store_url, self.store_view_code)
        pinned_base = _pinned_https_url(base, pinned_address)
        headers = {
            **build_magento_headers(self.access_token),
            "Host": urlparse(self.store_url).netloc,
        }
        params = {
            "searchCriteria[pageSize]": 1,
            "searchCriteria[currentPage]": 1,
        }
        try:
            async with httpx.AsyncClient(
                timeout=15.0,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                response = await client.get(
                    f"{pinned_base}/products",
                    headers=headers,
                    params=params,
                    extensions={"sni_hostname": tls_hostname},
                )
                config_response = await client.get(
                    f"{pinned_base}/store/storeConfigs",
                    headers=headers,
                    extensions={"sni_hostname": tls_hostname},
                )
            if response.status_code != 200:
                return {
                    "success": False,
                    "error": f"Magento API returned HTTP {response.status_code}",
                }
            payload = response.json() or {}
            if strict and (not isinstance(payload, dict) or not isinstance(payload.get("items"), list)):
                return {"success": False, "error": "Magento did not return a REST products collection"}
            store_config: Dict[str, Any] = {}
            if config_response.status_code == 200:
                config_payload = config_response.json() or []
                if isinstance(config_payload, list):
                    candidates = [item for item in config_payload if isinstance(item, dict)]
                    store_config = next(
                        (
                            item
                            for item in candidates
                            if str(item.get("code") or "") == self.store_view_code
                        ),
                        {} if strict else (candidates[0] if candidates else {}),
                    )
            return {
                "success": True,
                "store_name": str(store_config.get("name") or "").strip()
                or urlparse(self.store_url).netloc,
                "product_count": _as_int(payload.get("total_count")),
                "currency": str(
                    store_config.get("base_currency_code")
                    or store_config.get("default_display_currency_code")
                    or ""
                ).upper()
                or None,
                "product_url_suffix": store_config.get("product_url_suffix"),
            }
        except Exception:
            logger.exception(
                "Magento connection test failed host=%s",
                urlparse(self.store_url).hostname,
            )
            return {"success": False, "error": "Magento connection request failed"}


_MAGENTO_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")
_CHANGED_ID_PAGES = 10


class MagentoProductAdapter:
    """Magento/Adobe Commerce REST catalog -> StandardProduct."""

    @staticmethod
    def _variant(
        raw: Dict[str, Any],
        *,
        store_url: str,
        label_map: Dict[Tuple[str, str], str],
        scoped: bool = False,
        salable: Optional[Dict[str, bool]] = None,
    ) -> StandardProductVariant:
        attributes = _custom_attributes(raw)
        options: Dict[str, str] = {}
        codes = dict.fromkeys(["color", "size", *(key[0] for key in label_map)]) if scoped else ("color", "size")
        for code in codes:
            value = str(attributes.get(code) or "").strip()
            if value:
                options[code.title()] = label_map.get((code, value), value)
        quantity, _, available = _stock_state(raw, scoped=scoped)
        scoped_fields: Dict[str, Any] = {}
        if scoped:
            if salable is not None:
                # The storefront's salable verdict; quantity stays what REST reported (unknown = 0).
                available = salable.get(str(raw.get("sku") or "")) is True
            if _as_int(raw.get("status")) != 1:
                quantity, available = 0, False
            scoped_fields = {"available": available, "barcode": _barcode(attributes)}
        images = _product_images(raw, store_url)
        sku = str(raw.get("sku") or raw.get("id") or "").strip()
        return StandardProductVariant(
            id=str(raw.get("id") or sku),
            title=" / ".join(options.values()) or sku or "Default",
            sku=sku or None,
            **scoped_fields,
            price=_as_float(raw.get("price")),
            inventory_quantity=quantity,
            weight=_as_float(raw.get("weight")) or None,
            options=options or None,
            image_url=images[0] if images else None,
            platform_metadata={"type_id": raw.get("type_id")},
        )

    @staticmethod
    def convert_product(
        raw: Dict[str, Any],
        *,
        merchant_id: str,
        store_url: str,
        currency: str = "USD",
        children: Optional[List[Dict[str, Any]]] = None,
        product_url_suffix: Optional[str] = None,
        scoped: bool = False,
        salable: Optional[Dict[str, bool]] = None,
    ) -> StandardProduct:
        product_id = str(raw.get("id") or raw.get("sku") or "").strip()
        if not product_id:
            raise ValueError("Magento product is missing id/sku")
        attributes = _custom_attributes(raw)
        label_map = _option_labels(raw)
        variants = [
            MagentoProductAdapter._variant(
                child,
                store_url=store_url,
                label_map=label_map,
                scoped=scoped,
                salable=salable,
            )
            for child in (children or [])
            if isinstance(child, dict)
        ]
        if not variants:
            variants = [
                MagentoProductAdapter._variant(
                    raw,
                    store_url=store_url,
                    label_map=label_map,
                    scoped=scoped,
                    salable=salable,
                )
            ]
        own_quantity, own_in_stock, own_orderable = _stock_state(raw, scoped=scoped)
        inventory_quantity = (
            sum(max(0, variant.inventory_quantity) for variant in variants)
            if children
            else own_quantity
        )
        price_candidates = [variant.price for variant in variants if variant.price > 0]
        price = min(price_candidates) if price_candidates else _as_float(raw.get("price"))
        enabled = _as_int(raw.get("status"), 1) == 1
        visibility = _as_int(raw.get("visibility"))
        orderable = bool(
            enabled
            and price > 0
            and (visibility in (2, 3, 4) if scoped else visibility != 1)
            and (not scoped or raw.get("type_id") != "configurable" or bool(children))
            and (
                (any(variant.available for variant in variants) if children
                 else salable.get(str(raw.get("sku") or "")) is True)
                if scoped and salable is not None
                else (
                    any(variant.inventory_quantity > 0 for variant in variants)
                    if children
                    else own_orderable
                )
            )
        )
        images = _product_images(raw, store_url)
        url_key = str(attributes.get("url_key") or "").strip() or None
        raw_url_suffix = attributes.get("url_suffix")
        if raw_url_suffix is None:
            raw_url_suffix = product_url_suffix
        url_suffix = str(raw_url_suffix or "").strip()
        online_store_url = (
            f"{store_url}/{url_key}{url_suffix}"
            if url_key and raw_url_suffix is not None
            and not (scoped and any(c in url_key + url_suffix for c in ("?", "#", "\\", "..", "://")))
            else None
        )
        product = StandardProduct(
            id=product_id,
            platform="magento",
            merchant_id=merchant_id,
            title=str(raw.get("name") or raw.get("sku") or product_id).strip(),
            description=str(attributes.get("description") or attributes.get("short_description") or ""),
            vendor=str(attributes.get("manufacturer") or "").strip() or None,
            product_type=str(raw.get("type_id") or "").strip() or None,
            price=price,
            currency=str(currency or "USD").upper(),
            inventory_quantity=inventory_quantity,
            sku=str(raw.get("sku") or "").strip() or None,
            barcode=_barcode(attributes) if scoped and raw.get("type_id") != "configurable" else None,
            image_url=images[0] if images else None,
            images=images,
            variants=variants,
            status=ProductStatus.ACTIVE if enabled else ProductStatus.DRAFT,
            created_at=_parse_datetime(raw.get("created_at")),
            updated_at=_parse_datetime(raw.get("updated_at")),
            handle=url_key,
            online_store_url=online_store_url,
            in_stock=bool(own_in_stock or inventory_quantity > 0),
            orderable=orderable,
            platform_metadata={
                "attribute_set_id": raw.get("attribute_set_id"),
                "type_id": raw.get("type_id"),
                "visibility": visibility,
                "store_url": store_url,
                **({"canonical_url": online_store_url} if scoped else {}),
            },
        )
        validated, validation = validate_orderable(product)
        product.orderable = bool(product.orderable and validated)
        product.orderable_validation = validation
        product.in_stock = bool(product.inventory_quantity and product.orderable)
        if scoped and salable is not None:
            product.in_stock = bool(product.orderable)
        return product

    @staticmethod
    async def fetch_products(
        *,
        store_url: str,
        access_token: str,
        merchant_id: str,
        limit: int = 50,
        page_token: Optional[str] = None,
        store_view_code: str = "default",
        currency: str = "USD",
        product_url_suffix: Optional[str] = None,
        after_entity_id: Optional[int] = None,
        updated_since: Optional[datetime] = None,
        withdrawn_entity_ids: Optional[List[str]] = None,
        website_id: Optional[int] = None,
        salable_lookup: Optional[Callable[[List[str]], Awaitable[Dict[str, bool]]]] = None,
    ) -> Tuple[List[StandardProduct], Optional[str], Optional[str]]:
        normalized_url = normalize_magento_store_url(store_url)
        if not normalized_url or not str(access_token or "").strip():
            return [], None, "Magento credentials incomplete"
        page = max(1, _as_int(page_token, 1))
        page_size = max(1, min(_as_int(limit, 50), 100))
        base = build_magento_rest_base(normalized_url, store_view_code)
        # Grant-scoped keyset reads are strict. Page-number reads keep the deployed legacy behavior.
        scoped = after_entity_id is not None
        params = {"searchCriteria[pageSize]": page_size, "searchCriteria[currentPage]": page}
        if after_entity_id is not None:
            params.update({
                "searchCriteria[currentPage]": 1,
                "searchCriteria[sortOrders][0][field]": "entity_id",
                "searchCriteria[sortOrders][0][direction]": "ASC",
                "searchCriteria[filter_groups][0][filters][0][field]": "entity_id",
                "searchCriteria[filter_groups][0][filters][0][condition_type]": "gt",
                "searchCriteria[filter_groups][0][filters][0][value]": int(after_entity_id),
            })
            if type(website_id) is not int or website_id <= 0:
                return [], None, "Scoped read requires a confirmed website"
            website_group = 2 if updated_since is not None else 1
            website_filter = f"searchCriteria[filter_groups][{website_group}][filters][0]"
            params.update({
                f"{website_filter}[field]": "website_id",
                f"{website_filter}[value]": website_id,
                f"{website_filter}[condition_type]": "eq",
            })
            if updated_since is not None:
                # A child's update need not change the configurable parent's updated_at.
                # Re-expand configurable parents on every delta.
                group = "searchCriteria[filter_groups][1][filters]"
                params.update({
                    f"{group}[0][field]": "updated_at",
                    f"{group}[0][condition_type]": "gteq",
                    f"{group}[0][value]": updated_since.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                    f"{group}[1][field]": "type_id",
                    f"{group}[1][condition_type]": "eq",
                    f"{group}[1][value]": "configurable",
                })
        try:
            tls_hostname, pinned_address = await _validate_public_https_target(normalized_url)
            pinned_base = _pinned_https_url(base, pinned_address)
            headers = {
                **build_magento_headers(access_token),
                "Host": urlparse(normalized_url).netloc,
            }
            async with httpx.AsyncClient(
                timeout=30.0,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                response = await client.get(
                    f"{pinned_base}/products",
                    headers=headers,
                    params=params,
                    extensions={"sni_hostname": tls_hostname},
                )
                if response.status_code != 200:
                    return [], None, f"Magento API returned HTTP {response.status_code}"
                payload = response.json() or {}
                raw_products = payload.get("items") if isinstance(payload, dict) else None
                if not isinstance(raw_products, list):
                    return [], None, "Invalid Magento response: missing products list"

                if after_entity_id is not None:
                    ids = [_as_int(raw.get("id")) for raw in raw_products]
                    if ids != sorted(set(ids)) or (ids and ids[0] <= after_entity_id):
                        return [], None, "Magento did not honor ordered entity cursor"
                # A child's edit bumps the child's updated_at, not its configurable parent's.
                # The parent's own list row carries its child IDs, so one query for the IDs
                # changed since the cursor tells which parents need their children re-read.
                # Sales do not move updated_at at all (Magento keeps them as reservations);
                # serving-time live checks own sale-driven stock.
                since_text = (updated_since.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                              if scoped and updated_since is not None else None)
                changed_cache: Dict[str, Optional[set]] = {}

                async def changed_since() -> Optional[set]:
                    if "ids" in changed_cache:
                        return changed_cache["ids"]
                    found: Optional[set] = set()
                    for current in range(1, _CHANGED_ID_PAGES + 1):
                        read = await client.get(
                            f"{pinned_base}/products",
                            headers=headers,
                            params={
                                "searchCriteria[pageSize]": 100,
                                "searchCriteria[currentPage]": current,
                                "searchCriteria[sortOrders][0][field]": "entity_id",
                                "searchCriteria[sortOrders][0][direction]": "ASC",
                                "searchCriteria[filter_groups][0][filters][0][field]": "updated_at",
                                "searchCriteria[filter_groups][0][filters][0][condition_type]": "gteq",
                                "searchCriteria[filter_groups][0][filters][0][value]": since_text,
                                "searchCriteria[filter_groups][1][filters][0][field]": "website_id",
                                "searchCriteria[filter_groups][1][filters][0][condition_type]": "eq",
                                "searchCriteria[filter_groups][1][filters][0][value]": website_id,
                                "fields": "items[id],total_count",
                            },
                            extensions={"sni_hostname": tls_hostname},
                        )
                        body = read.json() if read.status_code == 200 else None
                        rows = body.get("items") if isinstance(body, dict) else None
                        total = body.get("total_count") if isinstance(body, dict) else None
                        if rows is None and total == 0:
                            rows = []  # Magento answers an empty filtered search with "items": null.
                        if (not isinstance(rows, list) or not isinstance(total, int)
                                or total > _CHANGED_ID_PAGES * 100):
                            found = None  # Unknown or too many: re-read every parent on this page.
                            break
                        found.update(_as_int(row.get("id")) for row in rows if isinstance(row, dict))
                        if current * 100 >= total:
                            break
                    changed_cache["ids"] = found
                    return found

                async def children_may_have_changed(parent: Dict[str, Any]) -> bool:
                    updated = parent.get("updated_at")
                    if not isinstance(updated, str) or not _MAGENTO_TIMESTAMP.fullmatch(updated) or updated >= since_text:
                        return True
                    links = _extension_attributes(parent).get("configurable_product_links")
                    if not isinstance(links, list) or not links:
                        return True
                    changed = await changed_since()
                    return changed is None or bool({_as_int(link) for link in links} & changed)

                products: List[StandardProduct] = []
                pending: List[Tuple[Dict[str, Any], List[Dict[str, Any]]]] = []
                for raw in raw_products:
                    if not isinstance(raw, dict):
                        continue
                    assigned_sites = _extension_attributes(raw).get("website_ids")
                    if website_id and isinstance(assigned_sites, list) and website_id not in assigned_sites:
                        return [], None, "Product repository did not honor the website filter"
                    if after_entity_id is not None and (
                        raw.get("status") not in (1, 2) or raw.get("visibility") not in (1, 2, 3, 4)
                        or not raw.get("sku") or not raw.get("type_id")
                    ):
                        return [], None, "Incomplete scoped product identity or visibility"
                    if after_entity_id is not None and (
                        _as_int(raw.get("status")) != 1 or _as_int(raw.get("visibility")) not in (2, 3, 4)
                    ):
                        if withdrawn_entity_ids is not None:
                            withdrawn_entity_ids.append(str(raw["id"]))
                        continue  # Admin catalog includes private standalone listings.
                    children: List[Dict[str, Any]] = []
                    if str(raw.get("type_id") or "").lower() == "configurable":
                        if since_text and not await children_may_have_changed(raw):
                            continue  # Unchanged parent and children: nothing to re-read.
                        raw_sku = str(raw.get("sku") or "")
                        if scoped and (not raw_sku or raw_sku in (".", "..")):
                            return [], None, "Invalid configurable SKU"
                        sku = quote(raw_sku, safe="")
                        child_response = await client.get(
                            f"{pinned_base}/configurable-products/{sku}/children",
                            headers=headers,
                            extensions={"sni_hostname": tls_hostname},
                        )
                        if child_response.status_code == 200 and not scoped:
                            child_payload = child_response.json() or []
                            if isinstance(child_payload, list):
                                children = [item for item in child_payload if isinstance(item, dict)]
                        elif not scoped:
                            logger.warning(
                                "Magento configurable children fetch failed sku=%s status=%s",
                                raw.get("sku"),
                                child_response.status_code,
                            )
                        elif child_response.status_code == 200:
                            child_payload = child_response.json()
                            if isinstance(child_payload, list) and all(isinstance(item, dict) for item in child_payload):
                                if after_entity_id is not None and any(
                                    not child.get("id") or not child.get("sku") or child.get("status") not in (1, 2)
                                    for child in child_payload
                                ):
                                    return [], None, "Invalid configurable child identity or status"
                                children = [
                                    item for item in child_payload if isinstance(item, dict) and (
                                        after_entity_id is None or (
                                            _as_int(item.get("status")) == 1
                                            and website_id in _extension_attributes(item).get("website_ids", [website_id])
                                        )
                                    )
                                ]
                            else:
                                return [], None, "Invalid configurable children response"
                        else:
                            return [], None, f"Magento child read returned HTTP {child_response.status_code}"
                    if after_entity_id is not None and raw.get("type_id") == "configurable" and not children:
                        if withdrawn_entity_ids is not None:
                            withdrawn_entity_ids.append(str(raw["id"]))
                        continue
                    if scoped:
                        pending.append((raw, children))
                        continue
                    try:
                        products.append(
                            MagentoProductAdapter.convert_product(
                                raw,
                                merchant_id=merchant_id,
                                store_url=normalized_url,
                                currency=currency,
                                children=children,
                                product_url_suffix=product_url_suffix,
                                scoped=scoped,
                            )
                        )
                    except Exception as exc:
                        if scoped:
                            return [], None, "Magento returned an invalid product"
                        logger.warning("Skipping invalid Magento product id=%s: %s", raw.get("id"), exc)

            if scoped and pending:
                # REST product reads carry no stock_item (Magento 2.4.8: neither /products nor
                # /children). The store view's storefront says what is salable, one read per page.
                salable: Optional[Dict[str, bool]] = None
                if salable_lookup is not None:
                    try:
                        salable = await salable_lookup([str(raw.get("sku")) for raw, _ in pending])
                    except Exception:
                        return [], None, "Storefront stock unavailable"
                for raw, children in pending:
                    try:
                        products.append(
                            MagentoProductAdapter.convert_product(
                                raw,
                                merchant_id=merchant_id,
                                store_url=normalized_url,
                                currency=currency,
                                children=children,
                                product_url_suffix=product_url_suffix,
                                scoped=True,
                                salable=salable,
                            )
                        )
                    except Exception:
                        return [], None, "Magento returned an invalid product"

            if after_entity_id is not None:
                count = payload.get("total_count")
                if not isinstance(count, int) or count < len(ids) or (count and not ids):
                    return [], None, "Invalid scoped catalog page count"
                next_id = str(ids[-1]) if len(ids) < count else None
                return products, next_id, None
            total_count = _as_int(payload.get("total_count"))
            next_page = str(page + 1) if page * page_size < total_count else None
            return products, next_page, None
        except Exception:
            logger.exception(
                "Magento product fetch failed host=%s",
                urlparse(normalized_url).hostname,
            )
            return [], None, "Failed to fetch Magento products"

"""Replay the native one-unit US selection parsers against a saved public response body.

This measures parser evidence only. It does not establish response provenance, freshness,
seller admission, API precedence on shared paths, guest checkout or payment acceptance.
No browser is opened, form submitted or checkout link followed.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from urllib.parse import urlsplit

from services.payment_orchestration import agenpaz_eligibility, merchant_actions, shopify_link_evidence as shopify, storefront_links, woo_options
from services.payment_orchestration.storefront_contract import (
    HTML_LIMIT, VerificationError, native_id, unique_pairs, valid_item_id,
)
from services.reap_agentic_purchase import PurchaseRefused


@dataclass(frozen=True)
class Native:
    evidence: str = "unverified"
    minor: int | None = None
    reason: str | None = None


def _shopify(raw: bytes, host: str, path: str, variant: str) -> Native:
    # Only the US-context Storefront GraphQL query carries the store, market and quantity
    # evidence we need. An Ajax product body alone cannot establish presentment currency.
    if (len(raw) > shopify._MARKET_MAX_BODY or not native_id(variant)
            or not storefront_links.product_handle(path) or path.endswith("/")):
        return Native()
    body = json.loads(raw, object_pairs_hook=unique_pairs)
    if "errors" in body:
        return Native()
    data = body["data"]
    store = shopify._public_store(data, host)
    item = shopify._parse(data, 0, 0, store, path.removeprefix("/products/"), variant, 1,
                          market="US", currency="USD", variants=True)
    # The exact node must agree with the same option in the public variant list.
    option, = [v for v in item.variants if v["variant_id"] == variant]
    if not option["available"] or option["unit_price_minor"] != item.unit_minor:
        return Native()
    return Native("shopify", item.unit_minor)


def inspect_native(kind: str, url: str, variant: str, raw: bytes, *, parent: bytes | None = None) -> Native:
    """Return the parser that recognized the exact item, or unverified on any missing proof."""
    if not isinstance(raw, bytes) or not isinstance(url, str) or not valid_item_id(variant):
        return Native()
    try:
        parsed = urlsplit(url)
        host, path = parsed.hostname, parsed.path
        if not host or url != f"https://{host}{path}" or not agenpaz_eligibility.page_host_ok(host):
            return Native()
        if kind == "shopify_graphql":
            return _shopify(raw, host, path, variant)
        if not storefront_links.page_id(url, variant):
            return Native()
        if kind == "woo_json" and len(raw) <= 512 * 1024 and native_id(variant) and storefront_links.woo_path(url):
            name, brand, minor, _ = storefront_links._woo(raw, url, variant)
            evidence = "woocommerce"
        elif (kind == "woo_variation" and native_id(variant) and storefront_links.woo_path(url)
              and isinstance(parent, bytes) and max(len(raw), len(parent)) <= 512 * 1024):
            doc = json.loads(raw, object_pairs_hook=unique_pairs)
            product = json.loads(parent, object_pairs_hook=unique_pairs)
            whole = woo_options.parent(product, url)
            woo_options.parent_id(doc, variant, url)
            option = woo_options.option(doc, whole, url)
            if not option.available:
                return Native(reason="out_of_stock" if option.sold_out else "product_metadata_invalid")
            name, brand = whole.name, storefront_links._woo_brands(product, url)[0]
            minor, evidence = option.minor, "woocommerce"
        elif kind == "html" and len(raw) <= HTML_LIMIT:
            mode, name, brand, minor, _, binding = storefront_links._page_item(raw, url, variant, replay=True)
            evidence = {"formget": "form", "formpost": "form", "structured": "structured",
                        "bigcommerce": "bigcommerce", "shopline": "shopline",
                        "shoplinedomain": "shopline_domain"}.get(mode, "unverified")
            if mode == "formpost":
                evidence = merchant_actions.evidence(binding)
        else:
            return Native()
        if not 0 < minor < 10**10 or any(not isinstance(v, str) or not v.strip() or len(v) > 255
                                         or not v.isprintable() for v in (name, brand)):
            return Native()
        return Native(evidence, minor) if evidence != "unverified" else Native()
    except merchant_actions.MissingVendor:
        return Native(reason="shoplazza_control_missing_vendor")
    except VerificationError as exc:
        return Native(reason=exc.code)
    except (PurchaseRefused, ValueError, KeyError, TypeError, AttributeError,
            IndexError, OverflowError, RecursionError):
        return Native()

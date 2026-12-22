"""Which store item a purchase buys, read from the purchase's own checkout link.

Two purchases are for the same item when this is equal. It is NOT the whole `product_key`: the same item opened from our
catalog and from a live link carries two different keys, and a duplicate that hides behind a key is a second charge.
Ignored on purpose: the quantity, the click id, the pinned country, and `www.`. Pure."""

from __future__ import annotations

import re
from typing import Any, Mapping, Tuple
from urllib.parse import parse_qsl, urlsplit

_SHOPIFY_CART_RE = re.compile(r"^/cart/([0-9]+):[0-9]+/?\Z")
_WOO_PRODUCT_RE = re.compile(r"^([0-9]+)(?::[0-9]+)?\Z")
#: What our link builders add to a store's own link (services/outbound_links_service, storefront_links).
_OUR_CLICK_RE = re.compile(r"^clk_[A-Za-z0-9_-]+\Z")
#: `shopify_link_evidence.OTHER_PREFIX`: a live non-Shopify purchase's key is this, `<store id>:<variant id>`.
_LIVE_PAGE_KEY = "storefront_live:v1:"


def store_host(value: Any) -> str:
    host = str(value or "").strip().lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def item_of(row: Mapping[str, Any]) -> Tuple[Any, ...]:
    """The item of a purchase row (or of one about to be written): `merchant_domain`, `checkout_url`, `product_key`,
    `variant_title`."""
    host = store_host(row.get("merchant_domain"))
    parts = urlsplit(str(row.get("checkout_url") or ""))
    key = str(row.get("product_key") or "")
    cart = _SHOPIFY_CART_RE.match(parts.path)
    if cart and not key.startswith(_LIVE_PAGE_KEY):  # another platform's store may use the same path for its own numbers
        # Shopify numbers variants across all its stores: one store behind two hosts is still one item.
        return ("shopify", cart.group(1))
    query = parse_qsl(parts.query, keep_blank_values=True)
    if parts.path.rstrip("/") == "/checkout-link":
        products = [_WOO_PRODUCT_RE.match(value) for key, value in query if key == "products"]
        if len(products) == 1 and products[0]:
            return ("woocommerce", host, products[0].group(1))
    kept = tuple(sorted((k, v) for k, v in query if not _OUR_CLICK_RE.match(v)))
    # A guest cart's link is only the product page, the same for every option: the key names the option the buyer chose.
    variant = key[len(_LIVE_PAGE_KEY):].partition(":")[2] if key.startswith(_LIVE_PAGE_KEY) else ""
    title = "" if variant else " ".join(str(row.get("variant_title") or "").split()).casefold()
    return ("page", host, parts.path.rstrip("/"), kept, variant, title)

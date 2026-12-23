"""The picture of the exact thing a LIVE purchase buys, read from the store at purchase time. Never from our catalog.

Most products a buyer gets are found by live search and have no row, and so no picture, in our database. The rule is
purchase_product_image's (a picture of another shade claims more than we know), judged on what the store itself says:

  * SHOPIFY. The Storefront API answers the product's main picture for a variant that has none, so an answer equal to the
    main picture may only be that fallback. `shopify_link_evidence._picture` settles the rest from the purchase's own
    read: a picture other than the main one is the variant's; a store that sells ONE variant shows it in the main one
    (the owner, 2026-12-22). For the rest `for_purchase` asks which picture EVERY variant answers (`_shopify_picture`):
      - other variants answer other pictures, and only variants that look like the one bought (every option the same
        but size or pack) answer the main one: it is this one's;
      - every variant answers the main one, and they differ only in size or pack (`_size_only`): it shows this one;
      - anything else (a shade among shades that share the main picture, a list that is not whole): none.
    On 1,293 products of 22 stores (2026-12-22) this never named a picture the store had not assigned to the variant,
    size-only products aside; the one case it cannot see, a single shade without a picture among shades that all have
    one, did not occur. The store's `/products/<handle>.js` says it outright, but stores throttle our reads of it.
  * WOOCOMMERCE. Only a simple product (no options) is ever sold here: its first picture.
  * A STORE'S PRODUCT PAGE. The page's one proven product: the picture its own data names. Where the page lists several
    variants: the bought variant's own, else the product's under the same size-or-pack rule, else none.

DECORATION ONLY. Nothing about price, stock, seller or what is bought reads it, and nothing here raises: no answer, a slow
store, a spent budget or a page of another shape is a purchase without a picture. The one extra read (Shopify's) is made
at purchase only, never for a preview or by the worker; it is charged to the optional-read share of the store's request
budget, never to a purchase's.
"""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, List, Mapping, Optional
from urllib.parse import urljoin

from services.payment_orchestration import store_fetch_budget
from services.payment_orchestration.purchase_product_image import clean_product_image_url

logger = logging.getLogger(__name__)

#: The extra Shopify read's own limit, and the age of the live read past which it is not made: the gateway waits 8.5 s
#: for a create, and the live read is good for 15 s. The charge to the store's budget comes first, under that module's
#: own limit (2 s, milliseconds in practice) and never this one: a time limit must not cut a database write short.
_READ_SECONDS = 2.0
_LATEST_START_SECONDS = 3.0

#: Option names that change how much is bought, not how it looks. EVERY word of the name must be one of these, with at
#: least one of `_SIZE`: "Pack size" is; "Size / Color", "Style" and a name we cannot read are not.
_SIZE = frozenset("size sizes pack packs quantity qty count volume weight length width inseam waist capacity".split())
_FILLER = frozenset("one of the select choose us uk eu in ml oz fl g kg lb lbs cm mm mens men womens women kids shoe shoes "
                    "ring band bottle bed product number per".split())


def _url(raw: Any, base: str = "") -> Optional[str]:
    """A picture's address as stores write it ("//cdn...", "/img/x.jpg", "http://..."), read over https only."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        url = urljoin(base, raw.strip())
    except ValueError:
        return None
    if url.startswith("//"):
        url = "https:" + url
    elif url.startswith("http://"):
        url = "https://" + url[len("http://"):]
    return clean_product_image_url(url)


def _names_size(name: Any) -> bool:
    if not isinstance(name, str) or not name.isascii():
        return False
    words = re.findall(r"[a-z]+", name.lower().replace("'", ""))
    return bool(_SIZE.intersection(words)) and all(w in _SIZE or w in _FILLER for w in words)


def _size_only(options: List[tuple], variants: int) -> bool:
    """Whether the product's variants differ only in size or pack. `options` is (name, the values its variants carry).
    With several variants, an option all of them share says nothing about which one is bought."""
    return bool(options) and all(
        _names_size(name) or (variants > 1 and len(set(values)) == 1) for name, values in options)


def _shopify_picture(product: Mapping[str, Any], product_id: str, handle: str, variant_id: str) -> bool:
    """Whether the main picture shows this variant (module docstring), from the picture id every variant answers."""
    main, listed = product["featuredImage"]["id"], product["variants"]
    nodes = listed["nodes"]
    if (product["id"] != "gid://shopify/Product/" + product_id or product["handle"] != handle or not main
            or listed["pageInfo"]["hasNextPage"] is not False):
        return False
    bought, = [n for n in nodes if n["id"] == "gid://shopify/ProductVariant/" + variant_id]
    chosen = [{o["name"]: o["value"] for o in n["selectedOptions"]} for n in nodes]
    if bought["image"]["id"] != main or any(c.keys() != chosen[0].keys() for c in chosen):
        return False
    shown_by_main = [c for n, c in zip(nodes, chosen) if n["image"]["id"] == main]
    if len(shown_by_main) == len(nodes):
        return _size_only([(name, [c[name] for c in chosen]) for name in chosen[0]], len(nodes))
    # A shade the store gave no picture answers the main one too: then two looks share it, and it is neither's for sure.
    looks = {tuple(value for name, value in c.items() if not _names_size(name)) for c in shown_by_main}
    return len(looks) == 1


async def for_purchase(live: Any) -> Optional[str]:
    """The picture to keep on this purchase: the one the live read is sure of, else the main one if it shows this variant."""
    if live.image_url or not live.main_image_url or live.platform != "shopify":
        return live.image_url
    started = time.monotonic()
    if started - live.started > _LATEST_START_SECONDS:
        return None
    outcome = "unavailable"
    try:
        from services.payment_orchestration import shopify_link_evidence

        # The optional share of the store's budget: it is spent before a purchase's own reads can be refused.
        with store_fetch_budget.catalog_comparison():
            product = await shopify_link_evidence.variant_pictures(live, _READ_SECONDS)
        shown = _shopify_picture(product, live.product_id, live.handle, live.variant_id)
        outcome = "shown" if shown else "not_this_variant"
        return live.main_image_url if shown else None
    except store_fetch_budget.StoreCheckRateLimited:
        outcome = "budget"
    except Exception as exc:  # noqa: BLE001 - a purchase without a picture is still the purchase
        outcome = getattr(exc, "verification_reason", None) or type(exc).__name__
    finally:
        logger.info("agent_purchases: live picture outcome=%s elapsed_ms=%d", outcome,
                    (time.monotonic() - started) * 1000)
    return None


def _named(image: Any, base: str) -> Optional[str]:
    """The first picture of a schema.org `image`: an address, an ImageObject, or a list of them."""
    if isinstance(image, list):
        image = image[0] if image else None
    if isinstance(image, Mapping):
        image = image.get("contentUrl") or image.get("url")
    return _url(image, base)


def woo_picture(raw: bytes) -> Optional[str]:
    """The first picture of the simple product `storefront_links._woo` proved."""
    try:
        images = json.loads(raw)["images"]
        return _url(images[0]["src"]) if images else None
    except Exception:  # noqa: BLE001
        return None


def woo_option_picture(raw: bytes, product: bytes, parent: Any) -> Optional[str]:
    """The picture of the option `storefront_links._woo_option` proved. WooCommerce answers the product's main picture
    for an option that has none of its own: then it is this option's for sure only when the options differ in size."""
    try:
        own, main = (json.loads(doc)["images"] for doc in (raw, product))
        if not own:
            return None
        if main and own[0]["src"] == main[0]["src"] and not _size_only(
                [(name, list(values)) for name, values in parent.choices.values()], len(parent.offered)):
            return None
        return _url(own[0]["src"])
    except Exception:  # noqa: BLE001
        return None


def page_picture(raw: bytes, url: str, variant: str) -> Optional[str]:
    """The picture of the item `storefront_links._page_item` proved on this page."""
    from services.payment_orchestration import storefront_links

    try:
        page = storefront_links._Page(url, variant)
        page.feed(raw.decode("utf-8"))
        page.close()
        product, = page.products
        if page.grouped:
            return None
        own = _named(product.get("image"), url)
        if page.native:
            pictures = page.micro.og.get("og:image", [])
            return own or (_url(pictures[0], url) if pictures else None)
        if page.contexts:
            rows = json.loads(page.contexts[0])["product"]["variants"]
            bought, = [r for r in rows if r["sku"] == variant]
            if bought.get("mainImage"):
                return _url(bought["mainImage"].get("assetUrl"), url)
            if any(r.get("mainImage") for r in rows):
                return None
            names = list(rows[0]["attributes"])
            listed = [(name, [r["attributes"][name] for r in rows]) for name in names]
            return own if _size_only(listed, len(rows)) else None
        if product.get("sku", variant) != variant:
            return None  # one option of a parent product: the page's picture is the parent's
        return own
    except Exception:  # noqa: BLE001
        return None

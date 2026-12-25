"""Which shop system a store runs on, for one log line. No answer, no price and no route is decided by it.

A price check asks a store for its Shopify interface, its WooCommerce interface or its page. What came back is looked
at here on its way through, so nothing more is asked of the store. `unknown` is an honest answer: the store refused
us, was too slow, or shows no mark. A mark is a guess from a page's own text, good enough to count with. The checkout
has its own proof of the platform (storefront_links) and must never use this.
"""
from __future__ import annotations

import contextlib
import contextvars
from typing import Iterator, List, Mapping, Optional

UNKNOWN = "unknown"

#: What only a page of that system carries: the address of its files, or a name in its own code. The first one found
#: wins, so a shop inside another system's page (Ecwid in Wix, say) stands before the system around it.
_MARKS = (
    ("woocommerce", (b"/plugins/woocommerce/", b"woocommerce-no-js", b"woocommerce-product-gallery")),
    ("ecwid", (b"app.ecwid.com",)),
    ("bigcommerce", (b".bigcommerce.com/s-",)),
    ("magento", (b"text/x-magento-init", b"data-mage-init")),
    ("salesforce", (b"demandware.static", b"demandware.store")),
    ("vtex", (b"vtexassets.com", b"vteximg.com")),
    ("wix", (b"static.parastorage.com",)),
    ("squarespace", (b"static1.squarespace.com",)),
    ("shoplazza", (b"shoplazza.com",)),
    ("shopline", (b"shoplineapp.com", b"myshopline.com")),
    ("bigcartel", (b"bigcartel.com",)),
    ("volusion", (b"/v/vspfiles/",)),
    ("shift4shop", (b"3dcart.com", b"shift4shop.com")),
    ("nopcommerce", (b"nopCommerce",)),
    ("cafe24", (b"cafe24.com", b"cafe24img.com")),
    ("prestashop", (b"prestashop",)),
    ("opencart", (b"catalog/view/theme/", b"catalog/view/javascript/")),
    ("zencart", (b"index.php?main_page=",)),
    ("sap", (b"/_ui/responsive/", b"/_ui/desktop/", b"ACC.config")),
    ("shopify", (b"cdn.shopify.com", b"/cdn/shop/")),
)
#: Every word the log line can carry for the system.
NAMES = frozenset({name for name, _ in _MARKS} | {UNKNOWN})

_seen: contextvars.ContextVar[Optional[List[str]]] = contextvars.ContextVar("store_system_seen", default=None)


@contextlib.contextmanager
def watched() -> Iterator[List[str]]:
    """For one price check. The list is shared with the tasks started inside it."""
    seen: List[str] = []
    token = _seen.set(seen)
    try:
        yield seen
    finally:
        _seen.reset(token)


def name(seen: List[str]) -> str:
    """The first system the store showed."""
    return seen[0] if seen else UNKNOWN


def interface(system: str) -> None:
    """The store answered on this system's own interface."""
    seen = _seen.get()
    if seen is not None and not seen:
        seen.append(system)


def shopify_answer(headers: Mapping[str, str]) -> None:
    """Shopify signs what it answers for a shop, a refusal too."""
    if "X-Shopify-API-Version" in headers or "X-ShopId" in headers:
        interface("shopify")


def page(raw: bytes) -> None:
    """The store's page, or as much of it as was read."""
    seen = _seen.get()
    if seen is None or seen:
        return
    for system, marks in _MARKS:
        if any(mark in raw for mark in marks):
            seen.append(system)
            return

"""What a purchase is for, in one plain line: the `order_description` of a token request (services/payment_orchestration/
a2a_rail_worker). The provider requires it for a Visa card since its documentation v35 (2026-12-22): 1 to 255 characters,
sent to Visa as the authorization's description and shown to the cardholder on the approval page. Without it the
provider asks for it in a text and creates no token.

It is built from the purchase's own item, option, quantity and store. Never the buyer's name, contact, address or card,
a price, a link or an id. Pure: no I/O, no logging."""

from __future__ import annotations

from typing import Any, Mapping
import unicodedata

#: The provider's limit. The parts below stay inside it even when every character counts as two (UTF-16).
MAX_CHARS = 255
_NAME_CHARS, _OPTION_CHARS, _STORE_CHARS = 60, 30, 50
#: Shopify's title for a product's only variant: it names no option.
_NO_OPTION = "default title"


def _plain(value: Any, limit: int) -> str:
    """`value` on one line, without control, invisible or direction characters, cut to `limit` with an ellipsis."""
    if not isinstance(value, str):
        return ""
    kept = []
    for char in value:
        category = unicodedata.category(char)
        if category == "Cc" or category[0] == "Z":
            kept.append(" ")
        elif category[0] != "C":
            kept.append(char)
    text = " ".join("".join(kept).split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def order_description(purchase: Mapping[str, Any]) -> str:
    """"1 x Rose Balm, 30 ml, from store.example"; without an item name "1 item from store.example". Never empty."""
    quantity = purchase.get("quantity")
    if type(quantity) is not int or quantity < 1:
        quantity = 1
    store = _plain(purchase.get("merchant_domain"), _STORE_CHARS) or "the store"
    name = _plain(purchase.get("product_name"), _NAME_CHARS)
    if not name:
        return f"{quantity} {'item' if quantity == 1 else 'items'} from {store}"
    option = _plain(purchase.get("variant_title"), _OPTION_CHARS)
    parts = [name] if not option or option.lower() in (_NO_OPTION, name.lower()) else [name, option]
    return f"{quantity} x {', '.join(parts)}, from {store}"

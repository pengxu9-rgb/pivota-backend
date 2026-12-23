"""What a store's own Shopify cart says one item costs, with the discounts the store applied by itself.

Pure: a query and a strict reading of its answer. The preview (cart_check) and the approved purchase (guest_cart) read
the same cart by the same rules. No code is ever sent, so only automatic discounts count. Every amount must agree with
every other one: a cart that does not add up is no evidence, and its reader says "unknown", never a guess.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any, Optional

from utils.money import agreed_minor_exponent

CREATE = """mutation GuestCart($input: CartInput!, $country: CountryCode!) @inContext(country: $country) {
  cartCreate(input: $input) {
    userErrors { code } warnings { code }
    cart {
      checkoutUrl totalQuantity buyerIdentity { countryCode }
      attribute(key: "pivota_click_id") { value }
      discountAllocations { __typename targetType discountedAmount { amount currencyCode } }
      lines(first: 2) { nodes {
        quantity merchandise { ... on ProductVariant { id } }
        cost { amountPerQuantity { amount currencyCode } subtotalAmount { amount currencyCode }
               totalAmount { amount currencyCode } }
        discountAllocations { __typename targetType discountedAmount { amount currencyCode } }
      } }
      cost { subtotalAmount { amount currencyCode } totalAmount { amount currencyCode } }
    }
  }
}"""

#: Discounts a store applies without being asked: its automatic ones, and its own cart scripts. Never a code's.
_OWN = frozenset({"CartAutomaticDiscountAllocation", "CartCustomDiscountAllocation"})


@dataclass(frozen=True, repr=False)
class Cart:
    checkout_url: str
    items_minor: int
    discount_minor: int
    #: The cart's own subtotal: the full price when the store takes its discount off the order, not off the item.
    subtotal_minor: int
    #: One discount on the item AND one on the order: which of them a finished order's item price leaves out is unknown.
    mixed: bool


def gid(variant_id: str) -> str:
    return "gid://shopify/ProductVariant/" + variant_id


def request(variant_id: str, quantity: int, country: str, click_id: Optional[str] = None) -> dict:
    cart: dict[str, Any] = {"buyerIdentity": {"countryCode": country},
                            "lines": [{"merchandiseId": gid(variant_id), "quantity": quantity}]}
    if click_id is not None:
        cart["attributes"] = [{"key": "pivota_click_id", "value": click_id}]
    return {"query": CREATE, "variables": {"input": cart, "country": country}}


def _minor(money: Any, currency: str) -> int:
    """A plain amount, read digit by digit: a fraction the currency does not have is refused, never rounded."""
    exponent = agreed_minor_exponent(currency)
    match = re.fullmatch(r"([0-9]{1,8})(?:[.]([0-9]{1,2}))?", money["amount"])
    if money["currencyCode"] != currency or exponent not in (0, 2) or match is None:
        raise ValueError()
    fraction = (match[2] or "").ljust(2, "0")
    if exponent == 0:
        if fraction != "00":
            raise ValueError()
        return int(match[1])
    return int(match[1]) * 100 + int(fraction)


def _allocated(allocations: Any, currency: str) -> int:
    """The discounts on the items. One on shipping is no part of a cart that has no address."""
    if type(allocations) is not list:
        raise ValueError()
    total = 0
    for entry in allocations:
        amount = _minor(entry["discountedAmount"], currency)
        if entry["targetType"] == "SHIPPING_LINE":
            continue
        if entry["targetType"] != "LINE_ITEM" or (amount and entry["__typename"] not in _OWN):
            raise ValueError()
        total += amount
    return total


def read(raw: bytes, *, variant_id: str, quantity: int, unit_minor: int, currency: str, country: str,
         click_id: Optional[str] = None) -> Cart:
    """The cart holds exactly this item at exactly this unit price, and its discount is explained to the last cent by
    the discounts it lists. Anything else raises ValueError."""
    try:
        result = json.loads(raw)
        create = result["data"]["cartCreate"]
        cart = create["cart"]
        line, = cart["lines"]["nodes"]
        if (result.get("errors") or create["userErrors"] != [] or create["warnings"] != []
                or cart["buyerIdentity"]["countryCode"] != country
                or (click_id is not None and cart["attribute"]["value"] != click_id)
                or any(type(v) is not int or v != quantity for v in (cart["totalQuantity"], line["quantity"]))
                or line["merchandise"]["id"] != gid(variant_id)
                or _minor(line["cost"]["amountPerQuantity"], currency) != unit_minor):
            raise ValueError()
        items = unit_minor * quantity
        on_line = _allocated(line["discountAllocations"], currency)
        on_cart = _allocated(cart["discountAllocations"], currency)
        payable = _minor(cart["cost"]["totalAmount"], currency)
        discount = items - payable
        subtotal = _minor(cart["cost"]["subtotalAmount"], currency)
        # An order discount is listed on the cart, on its line, or (the cart's list is deprecated) on both.
        if (not 0 < payable <= items or _minor(line["cost"]["subtotalAmount"], currency) != items
                or not (discount == on_line + on_cart or discount == on_line == on_cart)
                or _minor(line["cost"]["totalAmount"], currency) not in (items, items - on_line)
                or subtotal not in (items, items - on_line, payable)):
            raise ValueError()
        url = cart["checkoutUrl"]
        if type(url) is not str:
            raise ValueError()
        return Cart(url, items, discount, subtotal, bool(on_line and on_cart and discount == on_line + on_cart))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ValueError("cart_unverified") from None

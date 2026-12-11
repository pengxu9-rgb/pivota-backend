"""What a shopper paid with at the store, as a store reports it: names from a fixed list, never buyer data.

On the UCP rail the store takes the payment and reports the sale. This module turns what the store's
order says about the payment into names from `METHODS`, so the employee portal can say how shoppers
paid. It reads ONE field per platform and nothing else:

  * Shopify: `payment_gateway_names` (a list of gateway names, e.g. "shopify_payments", "paypal").
  * WooCommerce: `payment_method` (the gateway's id, e.g. "stripe", "ppcp-gateway"). Never
    `payment_method_title`: that is free text the merchant edits.

The same order bodies also carry card data (Shopify `payment_details`: card number, cardholder name,
BIN; Woo `billing`; transaction receipts with payer email and last4). Nothing here reads those, and
the callers hand over only the field above.

Shopify reports Shop Pay, Apple Pay, Google Pay and a typed card all as "shopify_payments": the
order's gateway name does not say which. That stays `shopify_payments` here; splitting it needs the
order's transactions, a separate call.

Output, per order:
  * methods  — names from `METHODS`, deduped, in the order the store listed them, at most 4. A
               gateway this module does not know is "other", so a new gateway shows up as a count.
  * gateways — the store's own gateway ids, at most 4, so an "other" can be looked up and added to
               the map. Kept only when the store's raw value is already a machine id: no whitespace
               at all, the whole value matching `_TOKEN_RE`, and no run of 6 or more digits. A
               merchant-set display name ("Cash on Delivery (COD)", "Bank Transfer to <a person>",
               "Zelle <a phone number>") can carry a person's name or number, so it is never kept,
               though its method is still counted.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, List, Mapping, Optional, Sequence, Tuple

METHODS = frozenset(
    {
        "shopify_payments",  # card, Shop Pay, Apple Pay or Google Pay on Shopify Payments: not split
        "shop_pay_installments",
        "card",
        "paypal",
        "apple_pay",
        "google_pay",
        "link",
        "klarna",
        "afterpay",
        "affirm",
        "sezzle",
        "gift_card",
        "manual",  # cash on delivery, bank transfer, cheque, a merchant's own manual method
        "test_gateway",  # Shopify's "bogus" gateway: a test order
        "other",
    }
)

MAX_METHODS = 4
MAX_GATEWAYS = 4
# Matched whole (fullmatch): `$` would also pass a value ending in a newline.
_TOKEN_RE = re.compile(r"[a-z0-9_.-]{1,64}")
# A gateway id is a name, never a number: a run this long can be a phone or account number.
_DIGIT_RUN_RE = re.compile(r"[0-9]{6,}")
# A raw value longer than this is not read at all (no lower-casing of a megabyte).
_RAW_MAX = 256

_SHOPIFY = {
    "shopify_payments": "shopify_payments",
    "shop_pay_installments": "shop_pay_installments",
    "shopify_installments": "shop_pay_installments",
    "paypal": "paypal",
    "paypal_express_checkout": "paypal",
    "gift_card": "gift_card",
    "manual": "manual",
    "cash_on_delivery": "manual",
    "cash_on_delivery_(cod)": "manual",
    "bank_deposit": "manual",
    "money_order": "manual",
    "bogus": "test_gateway",
    "stripe": "card",
    "authorize_net": "card",
    "braintree": "card",
    "adyen": "card",
    "checkout_com": "card",
}

_WOO = {
    "stripe": "card",
    "stripe_cc": "card",
    "woocommerce_payments": "card",
    "square_credit_card": "card",
    "braintree_credit_card": "card",
    "authorize_net_cim_credit_card": "card",
    "stripe_applepay": "apple_pay",
    "stripe_googlepay": "google_pay",
    "stripe_link": "link",
    "ppcp-gateway": "paypal",
    "ppec_paypal": "paypal",
    "paypal": "paypal",
    "braintree_paypal": "paypal",
    "bacs": "manual",
    "cheque": "manual",
    "cod": "manual",
    "stripe_klarna": "klarna",
    "klarna_payments": "klarna",
    "kco": "klarna",
    "stripe_afterpay_clearpay": "afterpay",
    "afterpay": "afterpay",
    "clearpay": "afterpay",
    "affirm": "affirm",
    "stripe_affirm": "affirm",
    "sezzle": "sezzle",
    "sezzlepay": "sezzle",
    "gift_card": "gift_card",
    "pw_gift_card": "gift_card",
}

# A gateway that is in neither map but names a method plainly (an app's own gateway id, e.g.
# "klarna_us_checkout"). First match wins. Only the method name is kept, never the text.
_CONTAINS = (
    ("klarna", "klarna"),
    ("afterpay", "afterpay"),
    ("clearpay", "afterpay"),
    ("affirm", "affirm"),
    ("sezzle", "sezzle"),
    ("paypal", "paypal"),
    ("apple_pay", "apple_pay"),
    ("applepay", "apple_pay"),
    ("google_pay", "google_pay"),
    ("googlepay", "google_pay"),
    ("gift_card", "gift_card"),
)


def _norm(raw: Any) -> Optional[str]:
    if not isinstance(raw, str) or not raw or len(raw) > _RAW_MAX:
        return None
    text = raw.strip().lower()
    if not text:
        return None
    return re.sub(r"\s+", "_", text)


def _method(token: str, table: Mapping[str, str]) -> str:
    if token in table:
        return table[token]
    for needle, name in _CONTAINS:
        if needle in token:
            return name
    return "other"


def is_gateway_id(value: Any) -> bool:
    """A value that may be stored as a gateway id: a whole `_TOKEN_RE` match with no long digit run."""
    return isinstance(value, str) and bool(_TOKEN_RE.fullmatch(value)) and not _DIGIT_RUN_RE.search(value)


def _gateway_id(raw: str) -> Optional[str]:
    """The raw value as a gateway id, or None. Judged on the RAW value: `_norm` turns spaces into `_`,
    which would make "Zelle 5551234567" or a person's name look like an id."""
    text = raw.strip()
    if not text or any(ch.isspace() for ch in text):
        return None
    token = text.lower()
    return token if is_gateway_id(token) else None


def _collect(raws: Iterable[Any], table: Mapping[str, str]) -> Tuple[List[str], List[str]]:
    methods: List[str] = []
    gateways: List[str] = []
    for i, raw in enumerate(raws):
        if i >= 16:  # a store listing more gateways than this on one order is not read further
            break
        token = _norm(raw)
        if token is None:
            continue
        name = _method(token, table)
        if name not in methods and len(methods) < MAX_METHODS:
            methods.append(name)
        gateway = _gateway_id(raw)
        if gateway is not None and gateway not in gateways and len(gateways) < MAX_GATEWAYS:
            gateways.append(gateway)
    return methods, gateways


def from_shopify_order(order: Any) -> Tuple[List[str], List[str]]:
    """(methods, gateways) from a Shopify order's `payment_gateway_names`; ([], []) when absent."""
    if not isinstance(order, Mapping):
        return [], []
    names = order.get("payment_gateway_names")
    if not isinstance(names, list):
        return [], []
    return _collect(names, _SHOPIFY)


def from_woo_order(order: Any) -> Tuple[List[str], List[str]]:
    """(methods, gateways) from a WooCommerce order's `payment_method` id; ([], []) when absent."""
    if not isinstance(order, Mapping):
        return [], []
    return _collect([order.get("payment_method")], _WOO)


def clean(methods: Optional[Sequence[Any]], gateways: Optional[Sequence[Any]]) -> Tuple[List[str], List[str]]:
    """The writer's own check: only names in `METHODS` and only gateway ids (`is_gateway_id`), bounded
    and deduped, whatever a caller passed. Anything but a list or tuple is nothing (a string is not split
    into its letters)."""
    out_m: List[str] = []
    for m in list(methods)[:16] if isinstance(methods, (list, tuple)) else ():
        if isinstance(m, str) and m in METHODS and m not in out_m and len(out_m) < MAX_METHODS:
            out_m.append(m)
    out_g: List[str] = []
    for g in list(gateways)[:16] if isinstance(gateways, (list, tuple)) else ():
        if is_gateway_id(g) and g not in out_g and len(out_g) < MAX_GATEWAYS:
            out_g.append(g)
    return out_m, out_g

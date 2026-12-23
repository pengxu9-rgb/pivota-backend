"""What a Shopify webhook payload may keep when it is stored.

`pcs_shopify_webhook_events.payload_json` is an audit copy. The readers of that column
need a handful of fields, all listed here:

  * readiness/sync_audit.py        top-level id / order_id / shopify_order_id
  * services/pcs_fact_ingest.py    top-level id / order_id / shopify_order_id, then copies
                                   the stored payload into pcs_order_facts
  * services/pcs_reducer.py        (through those facts) the status, *_at, currency and
                                   totals keys read by `_extract_shopify_totals` and
                                   `reduce_order_facts`

  * routes/webhook_routes.py       the two GDPR scrubs: they search the stored text for the
                                   customer's email and write the reduced copy back

Attribution, fulfilment convergence, the dispute, return and refund services and the rest
of GDPR handling read the LIVE request body, never this copy.

So each topic has an ALLOWLIST: a tree of the fields that may be stored. Everything else
is dropped, at any depth. A key list to REMOVE cannot be complete: it lets through every
field Shopify adds, every topic nobody listed, and every personal value nested below the
keys it names. Here an unknown field, an object where a plain value belongs, and a text
longer than MAX_TEXT are dropped. Free text (notes, messages, titles, line-item
properties, cart attributes other than ours), contact and address fields, device and
network data, tokens, order-status and tracking links, payment details and staff ids are
therefore never listed.

The topic is a header, and Shopify's signature covers the body alone: a signed body can
arrive under any topic. So no topic stores a body whole, catalog topics included, and
every id slot of every rule takes only digits or a gid://shopify/<known type>/<digits>: a
cart's id is its token. Dates and statuses are held to a shape in the catalog rules only.

catalog_sync_events.payload_json (routes/webhook_routes.py) is a second copy of a product
or inventory body. No code reads it; the sync job re-pulls from Shopify. Same rule. The
merchant's own endpoint (routes/catalog_routes.py) writes the same rows with a topic its
caller types, so only the two catalog rules apply there: see `minimize_catalog_payload`.

What free-text-like values remain, and why. They are labels that the store, Shopify, a
payment provider or a carrier sets, kept so that a person working on an order can read
the stored row. Only the status fields are needed by a reader.
  * order `name`, fulfillment and return `name`   the order number in the store's format
  * payment_gateway_names, transaction gateway, payment_method   the payment provider
  * tracking_company, service, fulfillment_service, carrier_identifier   the carrier
  * error_code, source_name, cancel_reason, return_reason, dispute reason, status fields
  * sku, plan_name, discount types, myshopify_domain, domain and shop_domain (the shop's own)

KNOWN LIMITS
  * A body sent under a wrong topic stores whatever that topic's fields allow. A plain text
    slot (the labels above, and outside the catalog rules also dates, amounts and
    currencies) is not checked against known values, so it can hold any text up to
    MAX_TEXT characters. Numbers are not bounded.
  * A note attribute under one of our names can hold a bare word or a run of digits (a
    first name, a phone number): that is also the shape of the values we write.
  * Rows already stored are untouched. They are the ones without `pii_rule` at
    RULE_VERSION, in the events table, in pcs_order_facts (inside the text of `raw`) and in
    catalog_sync_events.

`payload_sha256` and the hash chain are computed on the RAW bytes and are unaffected.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Mapping, Optional

# Stamped into each stored copy so rows written under an older rule can be counted.
RULE_VERSION = 2

# Longest text a stored value may have. Longer is dropped, not cut.
MAX_TEXT = 256


class _Leaf:
    """A plain value: string, number, boolean or null."""


class _LeafList:
    """A list of plain values. Objects inside it are dropped."""


class _Shape:
    """A text of one fixed shape, or null."""

    def __init__(self, pattern: str) -> None:
        self.pattern = re.compile(pattern)


class _Number:
    """A whole number, its digits as text, or null."""


class _Id:
    """A Shopify id: a whole number, its digits as text, a gid://shopify/..., or null."""


class _NumberList:
    """A list of whole numbers or their digits. Anything else inside it is dropped."""


class _PivotaNoteAttributes:
    """note_attributes, reduced to the names Pivota writes, each with a value of the shape
    Pivota writes. The rest is the merchant's own cart form (gift messages, delivery
    instructions, birth dates), and a buyer can put any text under any name."""


_LEAF = _Leaf()
_LEAF_LIST = _LeafList()
_NUMBER = _Number()
_NUMBER_LIST = _NumberList()
_ID = _Id()
_GID = _Shape(
    r"gid://shopify/(Duty|ExchangeLineItem|Fulfillment|InventoryLevel|LineItem|Order|OrderTransaction|Product"
    r"|Refund|RestockingFee|Return|ReturnLineItem|ReturnShippingFee|ShippingLine|ShopifyPaymentsDispute"
    r"|TenderTransaction)/[0-9]{1,32}(\?inventory_item_id=[0-9]{1,32})?"
)
_WORD = _Shape(r"[a-z_]{1,32}")
_DATE = _Shape(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]{5,16}(Z|[+-][0-9]{2}:?[0-9]{2})")
_NOTE_ATTRIBUTES = _PivotaNoteAttributes()

# The closed set of attribute names Pivota writes: the cart permalink
# (services/outbound_links_service.py) and the order writeback (routes/order_routes.py,
# services/shopify_transactions_service.py). pivota_orphan_reason is an error text and is
# left out on purpose.
NOTE_ATTRIBUTE_NAMES = frozenset(
    {
        "pivota_click_id",
        "pivota_recovery_key",
        "pivota_order_id",
        "pivota_quote_id",
        "pivota_psp",
        "pivota_psp_payment_ref",
        "pivota_psp_refund_ref",
        "pivota_refund_amount",
        "pivota_refund_currency",
        "pivota_discount_evidence_hash",
        "pivota_discount_pricing_confidence",
        "pivota_payment_offer_evidence_hash",
        "pivota_recovery_required",
    }
)
# Same shape as outbound_links_service._REDACTION_KEEP_VALUES; a test holds them equal.
NOTE_ATTRIBUTE_VALUE = re.compile(r"[A-Za-z0-9_.\-]{1,128}")
_DIGITS = re.compile(r"[0-9]{1,32}")


# Held to the shape of an id wherever a rule lists them.
_ID_NAMES = frozenset(
    "id order_id shopify_order_id app_id variant_id product_id line_item_id parent_id refund_id duty_id "
    "shipping_line_id selling_plan_id sales_line_item_group_id fulfillment_line_item_id "
    "requested_fulfillment_service_id merchant_of_record_app_id".split()
)


def _spec_for(name: str) -> Any:
    if name == "admin_graphql_api_id":
        return _GID
    return _ID if name in _ID_NAMES else _LEAF


def _fields(names: str, **nested: Any) -> Dict[str, Any]:
    tree: Dict[str, Any] = {name: _spec_for(name) for name in names.split()}
    tree.update(nested)
    return tree


_MONEY = _fields("amount currency_code currency")
_MONEY_SET = _fields("", shop_money=_MONEY, presentment_money=_MONEY)


def _money_sets(names: str) -> Dict[str, Any]:
    return {name: _MONEY_SET for name in names.split()}


_TAX_LINE = _fields("price rate channel_liable", price_set=_MONEY_SET)
_DISCOUNT_ALLOCATION = _fields("amount discount_application_index", amount_set=_MONEY_SET)
_DUTY = _fields(
    "id harmonized_system_code country_code_of_origin admin_graphql_api_id",
    shop_money=_MONEY,
    presentment_money=_MONEY,
    tax_lines=_TAX_LINE,
)

# No `properties` (text the buyer types), no title, name, variant_title or vendor (a custom
# listing can be named after its buyer), no origin or destination location. The sku and the
# ids say what was sold.
_LINE_ITEM = _fields(
    "id admin_graphql_api_id variant_id product_id sku quantity "
    "current_quantity fulfillable_quantity fulfillment_service fulfillment_status gift_card grams "
    "price product_exists requires_shipping sales_line_item_group_id selling_plan_id taxable "
    "total_discount variant_inventory_management fulfillment_line_item_id",
    price_set=_MONEY_SET,
    total_discount_set=_MONEY_SET,
    tax_lines=_TAX_LINE,
    discount_allocations=_DISCOUNT_ALLOCATION,
    duties=_DUTY,
)

# No email, destination, origin_address, receipt, or tracking number/link: a tracking
# number or link resolves to the buyer's delivery.
_FULFILLMENT = _fields(
    "id order_id status shipment_status created_at updated_at service name tracking_company "
    "admin_graphql_api_id",
    line_items=_LINE_ITEM,
)

# No receipt, authorization, payment_id, message (gateway free text), payment_details,
# user_id, device_id or location_id.
_TRANSACTION = _fields(
    "id order_id parent_id kind gateway status created_at processed_at test error_code source_name "
    "amount currency manual_payment_gateway amount_rounding admin_graphql_api_id",
    total_unsettled_set=_MONEY_SET,
)

# No title, code or source: a pickup or delivery option can name a place.
_SHIPPING_LINE = _fields(
    "id carrier_identifier price discounted_price is_removed "
    "requested_fulfillment_service_id",
    tax_lines=_TAX_LINE,
    discount_allocations=_DISCOUNT_ALLOCATION,
    **_money_sets("price_set discounted_price_set current_discounted_price_set"),
)

_REFUND = _fields(
    "id order_id created_at processed_at restock admin_graphql_api_id",
    total_duties_set=_MONEY_SET,
    duties=_fields("duty_id", amount_set=_MONEY_SET),
    refund_duties=_fields("duty_id refund_type"),
    order_adjustments=_fields(
        "id order_id refund_id amount tax_amount kind", amount_set=_MONEY_SET, tax_amount_set=_MONEY_SET
    ),
    refund_line_items=_fields(
        "id quantity line_item_id restock_type subtotal total_tax",
        subtotal_set=_MONEY_SET,
        total_tax_set=_MONEY_SET,
        line_item=_LINE_ITEM,
    ),
    refund_shipping_lines=_fields(
        "id shipping_line_id", subtotal_amount_set=_MONEY_SET, shipping_line=_SHIPPING_LINE
    ),
    transactions=_TRANSACTION,
)
_REFUND["return"] = _fields("id admin_graphql_api_id")

_ORDER = _fields(
    "id shopify_order_id order_id admin_graphql_api_id app_id name number order_number status order_status "
    "cancel_reason cancelled_at closed_at confirmed created_at processed_at updated_at currency "
    "presentment_currency financial_status fulfillment_status duties_included estimated_taxes "
    "merchant_of_record_app_id source_name taxes_included test "
    "subtotal_price total_price total_tax total_discounts total_line_items_price total_outstanding "
    "total_tip_received total_weight current_subtotal_price current_total_price current_total_tax "
    "current_total_discounts",
    payment_gateway_names=_LEAF_LIST,
    note_attributes=_NOTE_ATTRIBUTES,
    # No code, title or description: a code can be issued to one person.
    discount_codes=_fields("amount type"),
    discount_applications=_fields("type value value_type allocation_method target_selection target_type"),
    tax_lines=_TAX_LINE,
    line_items=_LINE_ITEM,
    shipping_lines=_SHIPPING_LINE,
    fulfillments=_FULFILLMENT,
    refunds=_REFUND,
    **_money_sets(
        "subtotal_price_set total_price_set total_tax_set total_discounts_set total_line_items_price_set "
        "total_shipping_price_set current_shipping_price_set current_subtotal_price_set "
        "current_total_additional_fees_set current_total_discounts_set current_total_duties_set "
        "current_total_price_set current_total_tax_set original_total_additional_fees_set "
        "original_total_duties_set total_cash_rounding_payment_adjustment_set "
        "total_cash_rounding_refund_adjustment_set"
    ),
)

# No customer_note, return_reason_note or decline.note.
_RETURN_LINE = _fields("id admin_graphql_api_id quantity return_reason")
_RETURN_FEE = _fields("id admin_graphql_api_id", price=_MONEY_SET)
_RETURN = _fields(
    "id admin_graphql_api_id status order_id shopify_order_id name requested_at "
    "total_return_line_items total_exchange_line_items",
    order=_fields("id admin_graphql_api_id"),
    # A list in returns/request and returns/approve, an object of changes in returns/update.
    return_line_items=dict(_RETURN_LINE, removals=_fields("admin_graphql_api_id delta")),
    return_shipping_fees=dict(_RETURN_FEE, updates=_fields("id"), removals=_fields("id")),
    restocking_fees=_fields("", updates=_fields("id"), removals=_fields("id")),
    exchange_line_items=_fields("id admin_graphql_api_id"),
    decline=_fields("reason"),
)

_DISPUTE = _fields(
    "id order_id shopify_order_id type amount currency reason network_reason_code status state "
    "evidence_due_by evidence_sent_on finalized_on initiated_at"
)
# No payment_details, remote_reference or user_id.
_TENDER = _fields("id order_id amount currency test processed_at payment_method")
# The body is the shop's profile: owner name, email, phone, address, coordinates.
_UNINSTALLED = _fields("id domain myshopify_domain created_at updated_at currency country_code plan_name")
# The customer object is the point of the request; it lives in the request's own audit row.
_COMPLIANCE = _fields(
    "shop_domain",
    shop_id=_NUMBER,
    orders_requested=_NUMBER_LIST,
    orders_to_redact=_NUMBER_LIST,
    data_request=_fields("", id=_NUMBER),
)
# Titles, descriptions, tags, vendor, option values and image texts are the merchant's own
# words: they can name the buyer of a custom listing, or a sole trader.
_PRODUCT = _fields(
    "",
    id=_NUMBER,
    admin_graphql_api_id=_GID,
    status=_WORD,
    created_at=_DATE,
    updated_at=_DATE,
    published_at=_DATE,
)
_INVENTORY = _fields(
    "",
    inventory_item_id=_NUMBER,
    location_id=_NUMBER,
    available=_NUMBER,
    updated_at=_DATE,
    admin_graphql_api_id=_GID,
)
# A topic nobody listed keeps only what rows are looked up by.
_UNKNOWN = _fields("", id=_NUMBER, order_id=_NUMBER, shopify_order_id=_NUMBER)
# A cart's or checkout's id IS its token, and a customer's id names the person.
_NOTHING: Dict[str, Any] = {}

_RULES_BY_PREFIX = (
    ("orders/", _ORDER),
    ("fulfillments/", _FULFILLMENT),
    ("refunds/", _REFUND),
    ("returns/", _RETURN),
    ("disputes/", _DISPUTE),
    ("tender_transactions/", _TENDER),
    ("products/", _PRODUCT),
    ("inventory_levels/", _INVENTORY),
    ("carts/", _NOTHING),
    ("checkouts/", _NOTHING),
    ("customers/", _NOTHING),
)
# Exact topics win over prefixes.
_RULES_BY_TOPIC = {
    "app/uninstalled": _UNINSTALLED,
    "customers/data_request": _COMPLIANCE,
    "customers/redact": _COMPLIANCE,
    "shop/redact": _COMPLIANCE,
}


def _normalize(topic: Optional[str]) -> str:
    return (topic or "").strip().lower()


def rule_for_topic(topic: Optional[str]) -> Mapping[str, Any]:
    t = _normalize(topic)
    if t in _RULES_BY_TOPIC:
        return _RULES_BY_TOPIC[t]
    for prefix, rule in _RULES_BY_PREFIX:
        if t.startswith(prefix):
            return rule
    return _UNKNOWN


_DROP = object()


def _is_plain(value: Any) -> bool:
    if isinstance(value, str):
        return len(value) <= MAX_TEXT
    return value is None or isinstance(value, (int, float, bool))


def _is_number(value: Any) -> bool:
    if isinstance(value, str):
        return bool(_DIGITS.fullmatch(value))
    return isinstance(value, int) and not isinstance(value, bool) and abs(value) < 10**32


def _is_gid(value: Any) -> bool:
    return isinstance(value, str) and bool(_GID.pattern.fullmatch(value))


def _note_attribute(entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("name"), str)
        and entry["name"].strip() in NOTE_ATTRIBUTE_NAMES
        and isinstance(entry.get("value"), str)
        and bool(NOTE_ATTRIBUTE_VALUE.fullmatch(entry["value"]))
    )


def _project(value: Any, spec: Any) -> Any:
    if spec is _LEAF:
        return value if _is_plain(value) else _DROP
    if spec is _LEAF_LIST:
        return [v for v in value if _is_plain(v)] if isinstance(value, list) else _DROP
    if spec is _NUMBER:
        return value if value is None or _is_number(value) else _DROP
    if spec is _NUMBER_LIST:
        return [v for v in value if _is_number(v)] if isinstance(value, list) else _DROP
    if spec is _ID:
        return value if value is None or _is_number(value) or _is_gid(value) else _DROP
    if isinstance(spec, _Shape):
        keep = value is None or (isinstance(value, str) and spec.pattern.fullmatch(value))
        return value if keep else _DROP
    if spec is _NOTE_ATTRIBUTES:
        # Shopify sends a list of {name, value}; some connectors flatten it to an object.
        if isinstance(value, dict):
            value = [{"name": k, "value": v} for k, v in value.items()]
        if not isinstance(value, list):
            return _DROP
        return [{"name": e["name"].strip(), "value": e["value"]} for e in value if _note_attribute(e)]
    if value is None:
        return None
    if isinstance(value, list):
        return [item for item in (_project(v, spec) for v in value if isinstance(v, dict)) if item is not _DROP]
    if isinstance(value, dict):
        out: Dict[str, Any] = {}
        for key, sub in value.items():
            if key in spec:
                kept = _project(sub, spec[key])
                if kept is not _DROP:
                    out[key] = kept
        return out
    return _DROP


def _stored_copy(rule: Mapping[str, Any], payload: Any) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        kept: Dict[str, Any] = {"body_dropped": "not_a_json_object"}
    else:
        kept = _project(payload, rule)
    kept["pii_stripped"] = True
    kept["pii_rule"] = RULE_VERSION
    return kept


def minimize_webhook_payload(topic: Optional[str], payload: Any) -> Dict[str, Any]:
    """The copy of `payload` that may be stored for `topic`. Never mutates `payload`.

    A body that is not a JSON object has no field to vouch for, so none of it is kept.
    """
    return _stored_copy(rule_for_topic(topic), payload)


def minimize_catalog_payload(topic: Optional[str], payload: Any) -> Dict[str, Any]:
    """The copy of a catalog body that may be stored when the CALLER chose the topic.

    Product and inventory topics keep what a webhook keeps. Any other topic, or none, keeps
    no field: the order, dispute and app rules have label fields that hold any text, and
    even the ids of an unknown topic can name a person or be a cart's token.
    """
    rule = rule_for_topic(topic)
    return _stored_copy(rule if rule is _PRODUCT or rule is _INVENTORY else _NOTHING, payload)

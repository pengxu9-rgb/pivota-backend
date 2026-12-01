"""What a Shopify webhook payload may keep when it is stored.

`pcs_shopify_webhook_events.payload_json` is an audit copy. The readers of that column
need a handful of fields, all listed here:

  * readiness/sync_audit.py        top-level id / order_id / shopify_order_id
  * services/pcs_fact_ingest.py    top-level id / order_id / shopify_order_id, then copies
                                   the stored payload into pcs_order_facts
  * services/pcs_reducer.py        (through those facts) the status, *_at, currency and
                                   totals keys read by `_extract_shopify_totals` and
                                   `reduce_order_facts`

Attribution, GDPR handling, fulfilment convergence and the dispute, return and refund
services read the LIVE request body, never this copy.

So each topic has an ALLOWLIST: a tree of the fields that may be stored. Everything else
is dropped, at any depth. A key list to REMOVE cannot be complete: it lets through every
field Shopify adds, every topic nobody listed, and every personal value nested below the
keys it names. Here an unknown field, an unknown topic, or an object where a plain value
belongs is dropped. Free text (notes, messages, line-item properties), contact and
address fields, device and network data, tokens, order-status and tracking links, payment
details and staff ids are therefore never listed.

`payload_sha256` and the hash chain are computed on the RAW bytes and are unaffected.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

# Stamped into each stored copy so rows written under an older rule can be counted.
RULE_VERSION = 2


class _Leaf:
    """A plain value: string, number, boolean or null."""


class _LeafList:
    """A list of plain values. Objects inside it are dropped."""


class _PivotaNoteAttributes:
    """note_attributes, reduced to the entries Pivota itself writes. The rest is the
    merchant's own cart form: gift messages, delivery instructions, birth dates."""


_LEAF = _Leaf()
_LEAF_LIST = _LeafList()
_NOTE_ATTRIBUTES = _PivotaNoteAttributes()

# Every attribute Pivota writes is spelled with this prefix.
_PIVOTA_NOTE_PREFIX = "pivota_"


def _fields(names: str, **nested: Any) -> Dict[str, Any]:
    tree: Dict[str, Any] = {name: _LEAF for name in names.split()}
    tree.update(nested)
    return tree


_MONEY = _fields("amount currency_code currency")
_MONEY_SET = _fields("", shop_money=_MONEY, presentment_money=_MONEY)


def _money_sets(names: str) -> Dict[str, Any]:
    return {name: _MONEY_SET for name in names.split()}


_TAX_LINE = _fields("price rate title channel_liable", price_set=_MONEY_SET)
_DISCOUNT_ALLOCATION = _fields("amount discount_application_index", amount_set=_MONEY_SET)
_DUTY = _fields(
    "id harmonized_system_code country_code_of_origin admin_graphql_api_id",
    shop_money=_MONEY,
    presentment_money=_MONEY,
    tax_lines=_TAX_LINE,
)

# No `properties` (free text the buyer types), no origin or destination location.
_LINE_ITEM = _fields(
    "id admin_graphql_api_id variant_id product_id sku title name variant_title vendor quantity "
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

_SHIPPING_LINE = _fields(
    "id carrier_identifier code price discounted_price source title is_removed "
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
    "merchant_business_entity_id merchant_of_record_app_id source_name taxes_included test "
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
    return_shipping_fees=dict(_RETURN_FEE, removals=_fields("id")),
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
    "shop_id shop_domain",
    orders_requested=_LEAF_LIST,
    orders_to_redact=_LEAF_LIST,
    data_request=_fields("id"),
)
# A topic nobody listed keeps only what the readers look rows up by.
_UNKNOWN = _fields("id order_id shopify_order_id status")

_RULES_BY_PREFIX = (
    ("orders/", _ORDER),
    ("fulfillments/", _FULFILLMENT),
    ("refunds/", _REFUND),
    ("returns/", _RETURN),
    ("disputes/", _DISPUTE),
    ("tender_transactions/", _TENDER),
)
_RULES_BY_TOPIC = {
    "app/uninstalled": _UNINSTALLED,
    "customers/data_request": _COMPLIANCE,
    "customers/redact": _COMPLIANCE,
    "shop/redact": _COMPLIANCE,
}
# Catalog and stock data. No documented field describes a buyer; stored as sent.
CATALOG_TOPICS = frozenset({"products/create", "products/update", "products/delete", "inventory_levels/update"})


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
    return value is None or isinstance(value, (str, int, float, bool))


def _project(value: Any, spec: Any) -> Any:
    if spec is _LEAF:
        return value if _is_plain(value) else _DROP
    if spec is _LEAF_LIST:
        return [v for v in value if _is_plain(v)] if isinstance(value, list) else _DROP
    if spec is _NOTE_ATTRIBUTES:
        # Shopify sends a list of {name, value}; some connectors flatten it to an object.
        if isinstance(value, dict):
            value = [{"name": k, "value": v} for k, v in value.items()]
        if not isinstance(value, list):
            return _DROP
        return [
            {"name": entry["name"].strip(), "value": entry.get("value")}
            for entry in value
            if isinstance(entry, dict)
            and isinstance(entry.get("name"), str)
            and entry["name"].strip().startswith(_PIVOTA_NOTE_PREFIX)
            and _is_plain(entry.get("value"))
        ]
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


def minimize_webhook_payload(topic: Optional[str], payload: Any) -> Dict[str, Any]:
    """The copy of `payload` that may be stored for `topic`. Never mutates `payload`.

    A body that is not a JSON object has no field to vouch for, so none of it is kept.
    """
    if not isinstance(payload, dict):
        kept: Dict[str, Any] = {"body_dropped": "not_a_json_object"}
    elif _normalize(topic) in CATALOG_TOPICS:
        return payload
    else:
        kept = _project(payload, rule_for_topic(topic))
    kept["pii_stripped"] = True
    kept["pii_rule"] = RULE_VERSION
    return kept

"""Shopify's documented webhook payload shapes, as field paths.

Transcribed 2026-12-01 from the sample payloads on shopify.dev/docs/api/webhooks (the
"latest" page, API 2026-10; the 2025-10 page no longer loads). Every documented field is
listed, whether or not it may be stored. A field the samples leave empty or null is
filled in with the shape of its REST resource (line-item properties, receipt,
payment_details, client_details, the nested fulfillments and refunds of an order).

`returns/create` is in our registration lists but is not a topic Shopify documents.

Notation: `a.b` object, `a[].b` list of objects, `a[]` list of values, `a$` a money set.
`build(paths)` fills every value with a string naming its own path, so a stored value can
be traced to the field it came from.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List

ADDRESS = (
    "first_name last_name name company address1 address2 city province province_code country country_code zip "
    "phone latitude longitude"
).split()


def _under(prefix: str, names: Iterable[str]) -> List[str]:
    return [f"{prefix}.{n}" for n in names]


LINE_ITEM = (
    "id admin_graphql_api_id variant_id product_id title name quantity sku variant_title vendor "
    "fulfillment_service requires_shipping taxable gift_card variant_inventory_management product_exists "
    "fulfillable_quantity grams price total_discount fulfillment_status price_set$ total_discount_set$ "
    "properties[].name properties[].value "
    "discount_allocations[].amount discount_allocations[].discount_application_index "
    "discount_allocations[].amount_set$ "
    "tax_lines[].title tax_lines[].price tax_lines[].rate tax_lines[].price_set$ "
    "tax_lines[].channel_liable fulfillment_line_item_id "
    "duties[].id duties[].harmonized_system_code duties[].country_code_of_origin duties[].admin_graphql_api_id "
    "duties[].shop_money.amount duties[].presentment_money.amount duties[].tax_lines[].price"
).split()

FULFILLMENT = (
    "id order_id status created_at service updated_at tracking_company shipment_status location_id "
    "email tracking_number tracking_numbers[] tracking_url tracking_urls[] name admin_graphql_api_id "
    "receipt.testcase receipt.authorization".split()
    + _under("destination", ADDRESS)
    + _under("origin_address", ADDRESS)
    + _under("line_items[]", LINE_ITEM)
)

TRANSACTION = (
    "id order_id kind gateway status message created_at test authorization location_id user_id parent_id "
    "processed_at device_id error_code source_name receipt.payer_email receipt.card_last4 amount currency "
    "payment_id total_unsettled_set.shop_money.amount total_unsettled_set.shop_money.currency "
    "total_unsettled_set.presentment_money.amount total_unsettled_set.presentment_money.currency manual_payment_gateway amount_rounding admin_graphql_api_id "
    "payment_details.credit_card_number payment_details.credit_card_name payment_details.credit_card_bin"
).split()

SHIPPING_LINE = (
    "id carrier_identifier code price discounted_price source title is_removed phone "
    "tax_lines[].price discount_allocations[].amount requested_fulfillment_service_id price_set$ discounted_price_set$ current_discounted_price_set$"
).split()

REFUND = (
    "id order_id created_at note user_id processed_at restock admin_graphql_api_id total_duties_set$ "
    "return.id return.admin_graphql_api_id "
    "duties[].duty_id duties[].amount_set$ refund_duties[].duty_id refund_duties[].refund_type "
    "order_adjustments[].id order_adjustments[].order_id order_adjustments[].refund_id "
    "order_adjustments[].amount order_adjustments[].tax_amount order_adjustments[].kind "
    "order_adjustments[].reason order_adjustments[].amount_set$ order_adjustments[].tax_amount_set$ "
    "refund_shipping_lines[].id refund_shipping_lines[].shipping_line_id "
    "refund_shipping_lines[].subtotal_amount_set$ "
    "refund_line_items[].id refund_line_items[].quantity refund_line_items[].line_item_id "
    "refund_line_items[].location_id refund_line_items[].restock_type refund_line_items[].subtotal "
    "refund_line_items[].total_tax refund_line_items[].subtotal_set$ refund_line_items[].total_tax_set$".split()
    + _under("refund_line_items[].line_item", LINE_ITEM)
    + _under("refund_shipping_lines[].shipping_line", SHIPPING_LINE)
    + _under("transactions[]", TRANSACTION)
)

ORDER = (
    "id admin_graphql_api_id app_id browser_ip buyer_accepts_marketing cancel_reason cancelled_at cart_token "
    "checkout_token checkout_id closed_at confirmation_number confirmed contact_email created_at currency "
    "current_shipping_price_set$ current_subtotal_price current_subtotal_price_set$ "
    "current_total_additional_fees_set$ current_total_discounts current_total_discounts_set$ "
    "current_total_duties_set$ current_total_price current_total_price_set$ current_total_tax "
    "current_total_tax_set$ customer_locale customer_url device_id duties_included email estimated_taxes "
    "financial_status fulfillment_status landing_site landing_site_ref location_id "
    "merchant_business_entity_id merchant_of_record_app_id name note note_attributes[].name "
    "note_attributes[].value number order_number order_status_url original_total_additional_fees_set$ "
    "original_total_duties_set$ payment_gateway_names[] phone po_number presentment_currency processed_at "
    "reference referring_site source_identifier source_name source_url subtotal_price subtotal_price_set$ tags "
    "tax_exempt taxes_included test token total_cash_rounding_payment_adjustment_set$ "
    "total_cash_rounding_refund_adjustment_set$ total_discounts total_discounts_set$ total_line_items_price "
    "total_line_items_price_set$ total_outstanding total_price total_price_set$ total_shipping_price_set$ "
    "total_tax total_tax_set$ total_tip_received total_weight updated_at user_id "
    "client_details.accept_language client_details.browser_height client_details.browser_ip "
    "client_details.browser_width client_details.session_hash client_details.user_agent "
    "payment_details.credit_card_number payment_details.credit_card_name payment_details.credit_card_bin "
    "company.id company.location_id payment_terms.payment_terms_name payment_terms.amount "
    "customer.id customer.email customer.first_name customer.last_name customer.phone customer.note "
    "customer.tags customer.default_address.address1 customer.default_address.zip "
    "discount_codes[].code discount_codes[].amount discount_codes[].type "
    "discount_applications[].code discount_applications[].title discount_applications[].description "
    "discount_applications[].type discount_applications[].value discount_applications[].value_type "
    "discount_applications[].allocation_method discount_applications[].target_selection "
    "discount_applications[].target_type "
    "tax_lines[].title tax_lines[].price tax_lines[].rate "
    "returns[].id returns[].note line_item_groups[].id line_item_groups[].title "
    "line_items[].attributed_staffs[].id line_items[].attributed_staffs[].quantity "
    "line_items[].current_quantity line_items[].sales_line_item_group_id line_items[].selling_plan_id".split()
    + _under("billing_address", ADDRESS)
    + _under("shipping_address", ADDRESS)
    + _under("line_items[]", LINE_ITEM)
    + _under("line_items[].origin_location", ADDRESS)
    + _under("line_items[].destination_location", ADDRESS)
    + _under("shipping_lines[]", SHIPPING_LINE)
    + _under("fulfillments[]", FULFILLMENT)
    + _under("refunds[]", REFUND)
)

RETURN_REQUESTED = (
    "id admin_graphql_api_id status order.id order.admin_graphql_api_id total_return_line_items name "
    "total_exchange_line_items requested_at "
    "return_shipping_fees[].id return_shipping_fees[].admin_graphql_api_id return_shipping_fees[].price$ "
    "exchange_line_items[].id exchange_line_items[].admin_graphql_api_id "
    # The samples show an empty list here; these are the fields of the ReturnLineItem object.
    "return_line_items[].id return_line_items[].admin_graphql_api_id return_line_items[].quantity "
    "return_line_items[].customer_note return_line_items[].return_reason "
    "return_line_items[].return_reason_note"
).split()

UNINSTALLED = (
    "id name email domain province country address1 zip city source phone latitude longitude primary_locale "
    "address2 created_at updated_at country_code country_name currency customer_email timezone iana_timezone "
    "shop_owner money_format weight_unit province_code plan_display_name plan_name myshopify_domain "
    "google_apps_domain finances primary_location_id"
).split()

PRODUCT = (
    "admin_graphql_api_id body_html created_at handle id product_type published_at template_suffix title "
    "updated_at vendor status published_scope tags variants[].id variants[].sku variants[].price "
    "variants[].title variants[].inventory_quantity options[].name images[].src"
).split()

_RETURN_STATE = "id admin_graphql_api_id order_id status".split()
_DISPUTE = (
    "id order_id type amount currency reason network_reason_code status evidence_due_by evidence_sent_on "
    "finalized_on initiated_at"
).split()

DOCUMENTED: Dict[str, List[str]] = {
    **{f"orders/{n}": ORDER for n in ("create", "updated", "paid", "cancelled", "fulfilled")},
    "fulfillments/create": FULFILLMENT,
    "fulfillments/update": FULFILLMENT,
    "refunds/create": REFUND,
    "returns/request": RETURN_REQUESTED,
    "returns/approve": RETURN_REQUESTED,
    "returns/decline": (
        "id admin_graphql_api_id status order.id order.admin_graphql_api_id decline.reason decline.note".split()
    ),
    "returns/update": (
        "admin_graphql_api_id return_line_items.removals[].admin_graphql_api_id "
        "return_line_items.removals[].delta restocking_fees.updates[].id restocking_fees.removals[].id "
        "return_shipping_fees.removals[].id".split()
    ),
    "returns/cancel": _RETURN_STATE,
    "returns/close": _RETURN_STATE,
    "returns/reopen": _RETURN_STATE,
    "disputes/create": _DISPUTE,
    "disputes/update": _DISPUTE,
    "tender_transactions/create": (
        "id order_id amount currency user_id test processed_at remote_reference payment_method "
        "payment_details.credit_card_number payment_details.credit_card_company".split()
    ),
    "app/uninstalled": UNINSTALLED,
    "products/create": PRODUCT,
    "products/update": PRODUCT,
    "products/delete": ["id"],
    "inventory_levels/update": "inventory_item_id location_id available updated_at admin_graphql_api_id".split(),
    "customers/data_request": (
        "shop_id shop_domain customer.id customer.email customer.phone orders_requested[] data_request.id".split()
    ),
    "customers/redact": (
        "shop_id shop_domain customer.id customer.email customer.phone orders_to_redact[]".split()
    ),
    "shop/redact": ["shop_id", "shop_domain"],
}


def expand(paths: Iterable[str]) -> List[str]:
    out: List[str] = []
    for path in paths:
        if path.endswith("$"):
            for side in ("shop_money", "presentment_money"):
                out += [f"{path[:-1]}.{side}.amount", f"{path[:-1]}.{side}.currency_code"]
        else:
            out.append(path)
    return out


def marker(path: str) -> str:
    return f"<{path}>"


def put(payload: Dict[str, Any], path: str, value: Any) -> None:
    node: Any = payload
    parts = path.split(".")
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        key, is_list = (part[:-2], True) if part.endswith("[]") else (part, False)
        if last:
            node[key] = [value] if is_list else value
        elif is_list:
            node = node.setdefault(key, [{}])[0]
        else:
            node = node.setdefault(key, {})


def build(paths: Iterable[str]) -> Dict[str, Any]:
    payload: Dict[str, Any] = {}
    for path in expand(paths):
        put(payload, path, marker(path))
    return payload


def leaf_paths(node: Any, prefix: str = "") -> List[str]:
    if isinstance(node, dict):
        return [p for k, v in node.items() for p in leaf_paths(v, f"{prefix}.{k}" if prefix else k)]
    if isinstance(node, list):
        return [p for v in node for p in leaf_paths(v, f"{prefix}[]")]
    return [prefix]

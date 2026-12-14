"""A narrow projection of a Shopify paid receipt, never an input to payment or billing."""
import os
import re
from typing import Optional

from services import test_traffic


def enabled_for(merchant_id: str, shop: Optional[str]) -> bool:
    """Scope both collection and the poller's expanded field list to nominated stores."""
    if os.getenv("PURCHASE_ITEM_EVIDENCE_ENABLED") != "1" or not isinstance(merchant_id, str) or not isinstance(shop, str):
        return False
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", merchant_id):
        return False
    host = shop.lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}\.myshopify\.com", host):
        return False
    pairs = os.getenv("PURCHASE_ITEM_EVIDENCE_STORES", "").split(",")
    stores = {p.strip() for p in pairs if p.strip().startswith(merchant_id + "=")}
    return stores == {f"{merchant_id}={host}"}


def _amount(value):
    # Shopify USD money strings only. Avoid float, rounding, signs, exponent and unbounded input.
    if isinstance(value, str) and re.fullmatch(r"(?:0|[1-9][0-9]{0,10})\.[0-9]{2}", value):
        return int(value.replace(".", ""))
    return None


def _positive(value):
    return type(value) is int and 0 < value < 10**19


def project(*, source, merchant_id, shop, click, order, external_id, gross, currency):
    """Only the signed webhook and authenticated read_orders poller pass source.

    Omit the projection on any gap. Preserve the legacy conversion and its replay rules.
    """
    if (source not in ("webhook", "poller") or not enabled_for(merchant_id, shop)
            or not isinstance(order, dict) or not isinstance(click, dict)
            or click.get("surface") != "a2a_cart_link" or not click.get("issued_at")
            or click.get("merchant_id") != merchant_id or not click.get("agent_id")
            or not click.get("click_id") or currency != "USD" or order.get("currency") != "USD"
            or order.get("test") is not False or order.get("financial_status") != "paid"
            or "cancelled_at" not in order or order["cancelled_at"] is not None
            or not _positive(order.get("id")) or str(order["id"]) != external_id
            or not _positive(order.get("order_number")) or not _positive(gross)
            or _amount(order.get("total_price")) != gross
            or _amount(order.get("current_total_price")) != gross
            or test_traffic.is_stamped_test(click.get("context"))
            or test_traffic.is_test_traffic(merchant_ids=[merchant_id], shopify_order=order)):
        return None
    attrs, lines = order.get("note_attributes"), order.get("line_items")
    if not isinstance(attrs, list) or not isinstance(lines, list) or len(lines) != 1:
        return None
    ids = [a.get("value") for a in attrs if isinstance(a, dict)
           and str(a.get("name")).strip() == "pivota_click_id"]
    if ids != [click["click_id"]] or not isinstance(lines[0], dict):
        return None
    line = lines[0]
    price = _amount(line.get("price"))
    if (not _positive(line.get("variant_id")) or not _positive(line.get("product_id"))
            or not _positive(line.get("quantity")) or not price
            or not _positive(line.get("current_quantity"))
            or line["current_quantity"] != line["quantity"]):
        return None
    return {
        "source": source,
        "order_number": str(order["order_number"]),
        "product_id": str(line["product_id"]),
        "variant_id": str(line["variant_id"]),
        "quantity": line["quantity"],
        "unit_minor": price,
        "total_minor": gross,
    }

"""Discounted merchant checkouts read by the signed-in, one-line Shop Pay rail.

Only the review read and the final independent read before the existing journal use this.
No price or code originates in an agent request. Only reconciled amounts leave the service.
Unrecognised discounts must not fall back to a total-only authorization.
Supported shapes follow https://ucp.dev/specification/shopping/extensions/discount/
and https://ucp.dev/specification/shopping/extensions/fulfillment/. Treat
allocation paths as literal data, never executable JSONPath.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
import re
import time

from services.payment_orchestration import promotion_quotes

FLAG = "AGENPAZ_PROMOTION_CHECKOUT_ENABLED"
_FIELDS = ("items_minor", "item_discount_minor", "shipping_discount_minor", "shipping_minor",
           "tax_minor", "fees_minor", "total_minor")
_DELIVERY_PATHS = {
    f'$.totals[?@.type{op}{mark}{name}{mark}]': name
    for name in ("fulfillment", "shipping") for op in (" == ", "==") for mark in ('"', "'")
}
_FINAL_FLAGS = {"estimated", "estimate", "provisional", "is_estimated", "is_estimate", "is_provisional",
                "tax_included", "tax_inclusive", "requires_verification"}
_WINDOW = {"starts_at", "expires_at"}


@dataclass(frozen=True)
class Review:
    evidence: str
    breakdown: dict | None = None
    expires: int | None = None
    refused: bool = False


def _ref(value):
    # Only a commitment to the selected service, terms and benefits enters the existing pay fingerprint.
    encoded = json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _require(test):
    if not test:
        raise ValueError


def _when(value):
    _require(type(value) is str and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:[.][0-9]{1,6})?"
        r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", value))
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _bound(value, currency, now, expiries):
    _require(type(value) is dict and all(value.get(k, False) is False for k in _FINAL_FLAGS))
    _require(all(value.get(k, currency) == currency for k in ("currency", "currency_code")))
    _require(all(value.get(k, []) == [] for k in ("messages", "warnings", "errors")))
    if "starts_at" in value:
        _require(_when(value["starts_at"]) <= now)
    if "expires_at" in value:
        expiry = int(_when(value["expires_at"]))
        _require(expiry > now)
        expiries.append(expiry)


def _name(value):
    _require(type(value) is str and 0 < len(value) <= 256 and value.strip() == value and value.isprintable())
    return value


def _amounts(rows, allowed, check):
    _require(type(rows) is list and 0 < len(rows) <= len(allowed))
    amounts = {}
    for row in rows:
        check(row)
        name = row["type"]
        _require(name in allowed and name not in amounts and type(row["amount"]) is int)
        _require(row["amount"] <= 0 if name in ("items_discount", "discount") else row["amount"] >= 0)
        amounts[name] = row["amount"]
    return amounts


def _service(doc, market, line, check):
    check(doc["fulfillment"])
    [method] = doc["fulfillment"]["methods"]
    [group] = method["groups"]
    check(method)
    check(group)
    _require(method["type"] == "shipping")
    _require(group.get("method_id", method["id"]) == method["id"])
    line_id = _name(line["id"])
    _require(method["line_item_ids"] == group["line_item_ids"] == [line_id])
    destinations = method["destinations"]
    _require(type(destinations) is list and 0 < len(destinations) <= 50)
    _require(len({_name(d["id"]) for d in destinations}) == len(destinations))
    chosen = method.get("selected_destination_id")
    [destination] = [d for d in destinations if chosen is None or d["id"] == chosen]
    check(destination)
    _require(destination.get("type", "shipping_address") == "shipping_address"
             and destination["address_country"] == market)
    _name(destination["street_address"])
    service = _name(group["selected_option_id"])
    _require(method.get("selected_option_id", service) == service)
    options = group["options"]
    _require(type(options) is list and 1 <= len(options) <= 100)
    _require(len({_name(o["id"]) for o in options}) == len(options))
    _require(all("selected" not in o or o["selected"] is (o["id"] == service) for o in options))
    [selected] = [opt for opt in options if opt["id"] == service]
    check(selected)
    _require(not {"price", "amount", "discounts"}.intersection(selected))
    _require(selected.get("group_id", group["id"]) == group["id"])
    _require(selected.get("destination_id", destination["id"]) == destination["id"])
    _require(selected.get("method_id", method["id"]) == method["id"])
    return _ref([_name(method["id"]), _name(group["id"]), line_id, selected]), destination, selected


def _allocations(block, totals, variant, check):
    applied = block["applied"]
    _require(type(applied) is list and 1 <= len(applied) <= 32)
    codes = block.get("codes", [])
    _require(type(codes) is list and len(codes) <= 32 and
             all(len(_name(c)) <= 128 for c in codes))
    expected = {code.casefold() for code in codes}
    _require(len(expected) == len(codes))
    parts = []
    item = delivery = 0
    seen = set()
    for entry in applied:
        check(entry)
        # No buyer eligibility claims or independent membership/payment proof on
        # this rail. Even a non-provisional eligibility-backed benefit is unsupported.
        _require(entry.keys() <= ({"title", "code", "amount", "automatic", "allocations", "priority", "method"}
                                  | _WINDOW | _FINAL_FLAGS))
        if "method" in entry:
            _require(entry["method"] in ("each", "across"))
        if "priority" in entry:
            _require(type(entry["priority"]) is int and entry["priority"] > 0)
        code = entry.get("code")
        automatic = entry.get("automatic", False)
        _require(type(automatic) is bool)
        _name(entry["title"])
        if automatic:
            _require("code" not in entry)
        else:
            _require(type(code) is str and code.casefold() in expected)
            expected.remove(code.casefold())
        identity = _ref([code, entry["title"], automatic])
        _require(identity not in seen)
        seen.add(identity)
        amounts = entry["allocations"]
        _require(type(amounts) is list and 1 <= len(amounts) <= 2)
        total = 0
        for allocation in amounts:
            _require(type(allocation) is dict and allocation.keys() == {"path", "amount"})
            amount = allocation["amount"]
            _require(type(amount) is int and amount > 0)
            path = allocation["path"]
            if path == "$.line_items[0]":
                target = "item:" + variant
                item += amount
            else:
                _require(_DELIVERY_PATHS.get(path) in totals)
                target = "shipping:selected"
                delivery += amount
            total += amount
            parts.append(dict(promotion_id=identity, target=target, amount_minor=amount,
                              kind="automatic" if automatic else "coupon"))
        _require(type(entry["amount"]) is int and entry["amount"] == total)
    # In this supported shape both receipt rows are signed. Never count an allocation twice.
    _require(not expected and totals.get("items_discount", 0) == -item and totals.get("discount", 0) == -delivery)
    return parts, item, delivery


def _verified(doc, row, discounts, discounted, cap, now):
    expiries = []

    def check(value):
        _bound(value, row["currency"], now, expiries)

    check(doc)
    # A merchant may refresh the checkout session on every read. Check that clock each time,
    # separately from any deadlines the merchant attached to the benefits or delivery.
    _require("expires_at" in doc)
    session_expiry = expiries.pop()
    check(discounts)
    # Only after a tap can an incomplete response be inspected for changes. It still cannot
    # be shown as payable or submitted: payable_refusal requires ready_for_complete.
    _require(doc["status"] == "ready_for_complete" or
             (doc["status"] == "incomplete" and row.get("pay_confirmed_at") is not None))
    _require(not {"duty", "duties", "duty_minor", "tax_estimated"}.intersection(doc))
    _require(doc["currency"] == row["currency"] and doc["id"] == row["store_checkout_id"])
    totals = _amounts(doc["totals"], {"subtotal", "items_discount", "discount", "shipping",
                                      "fulfillment", "tax", "fee", "total"}, check)
    [line] = doc["line_items"]
    check(line)
    check(line["item"])
    _require(not {"quantity_unit", "discounts", "gift", "is_gift"}.intersection(line["item"]))
    _require(not {"quantity_unit", "discounts", "gift", "is_gift"}.intersection(line))
    _require(type(line["quantity"]) is int and line["quantity"] == row["quantity"])
    unit = row["our_price_minor"]
    _require(type(unit) is int and totals["subtotal"] == unit * line["quantity"])
    if "price" in line["item"]:
        _require(type(line["item"]["price"]) is int and line["item"]["price"] == unit)
    variant = _ref(_name(line["item"]["id"]))
    service, destination, selected = _service(doc, row["market"], line, check)
    _require(("fulfillment" in totals) != ("shipping" in totals))
    delivery = totals.get("fulfillment", totals.get("shipping"))
    parts, discount, shipping_discount = _allocations(discounts, totals, variant, check) if discounted else ([], 0, 0)
    if "totals" in line:
        actual = _amounts(line["totals"], {"subtotal", "items_discount", "discount", "total"}, check)
        _require(actual["subtotal"] == totals["subtotal"] and actual["total"] == totals["subtotal"] - discount
                 and actual.get("items_discount", 0) + actual.get("discount", 0) == -discount)
    rates = _amounts(selected["totals"], {"subtotal", "discount", "total"}, check)
    _require(rates["total"] == delivery - shipping_discount)
    if "subtotal" in rates:
        _require(rates["subtotal"] == delivery)
    if "discount" in rates:
        _require(rates["discount"] == -shipping_discount)
    until = min([session_expiry, *expiries])
    quote = dict(
        market=row["market"], currency=doc["currency"], merchant_domain=row["merchant_domain"],
        agent_id=row["agent_id"], buyer_ref=row["agent_user_ref_hash"], cart_ref=_ref(doc["id"]),
        destination_ref=_ref(destination),
        terms_ref=_ref([row.get("consent_version"), doc.get("terms"), doc.get("links"), discounts]),
        observed_at=now, expires_at=until, lines=[dict(variant_id=variant, quantity=line["quantity"],
            unit_minor=unit, package_id="selected", gift=False)],
        packages=[dict(package_id="selected", service_id=service, shipping_minor=delivery)],
        allocations=parts, subtotal_minor=totals["subtotal"] - discount, tax_minor=totals["tax"],
        tax_included=False, duty_minor=0, fees_minor=totals.get("fee", 0), total_minor=totals["total"])
    summary = promotion_quotes.verify(quote, now=now, ceiling_minor=cap)
    _require(summary is not None)
    # Bind every nested deadline even when a shorter session currently masks one of them.
    # Neither the observation time nor the rolling session time is an offer term.
    quote.pop("observed_at")
    quote.pop("expires_at")
    quote["term_expiries"] = expiries
    return Review(_ref(quote), {key: summary[key] for key in _FIELDS}, until)


def review(doc, row, cap) -> Review | None:
    """Called for already bound checkout reads, never for completed or uncertain payment responses."""
    if row is None or os.getenv(FLAG) != "1":
        return None
    try:
        discount = doc.get("discounts", {})
        _require(type(discount) is dict and discount.keys() <= ({"codes", "applied"} | _WINDOW | _FINAL_FLAGS))
        _require(all(type(discount.get(k, [])) is list for k in ("codes", "applied")))
        receipts = doc.get("totals", [])
        discounted = bool(discount.get("codes") or discount.get("applied")
                          or any("discount" in t["type"] for t in receipts)
                          or any("discounts" in line or any("discount" in t["type"] for t in line.get("totals", []))
                                 for line in doc.get("line_items", [])))
        if (discounted or discount.keys() - {"codes", "applied"}
                or any("groups" in m for m in doc.get("fulfillment", {}).get("methods", []))):
            return _verified(doc, row, discount, discounted, cap, int(time.time()))
        return None
    except (AttributeError, TypeError, KeyError, ValueError, RecursionError, OverflowError, IndexError, OSError):
        return Review("", refused=True)


def decode_review(raw: bytes) -> dict:
    """Reject ambiguous JSON before the generic MCP unwrapping step can discard duplicate keys."""
    from services.payment_orchestration.storefront_contract import unique_pairs

    def invalid(_):
        raise ValueError

    envelope = json.loads(raw, object_pairs_hook=unique_pairs, parse_constant=invalid)
    _require(type(envelope) is dict and "error" not in envelope)
    result = envelope.get("result")
    _require(type(result) is dict and result.get("isError", False) is False)
    structured = result.get("structuredContent")
    if "structuredContent" in result:
        _require(type(structured) is dict)
    else:
        [chunk] = result["content"]
        _require(chunk["type"] == "text")
        structured = json.loads(chunk["text"], object_pairs_hook=unique_pairs, parse_constant=invalid)
        _require(type(structured) is dict)
    _require(structured["ucp"]["status"] == "success")
    # Only the structured representation can supply a checkout when both forms are present.
    return {"result": {"structuredContent": structured}}

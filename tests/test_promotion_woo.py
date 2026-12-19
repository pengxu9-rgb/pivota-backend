"""Woo v1 cart observations supplied in memory. Never make a cart or call a store."""

from copy import deepcopy

import pytest

from services.payment_orchestration import promotion_quotes as quotes
from services.payment_orchestration import promotion_woo as woo


NOW = 1780000000
LIMIT = {"now": NOW, "ceiling_minor": 8000}
MONEY = {"currency_code": "USD", "currency_minor_unit": 2}
ADDRESS = {"country": "US", "state": "CA", "postcode": "90000", "city": "Example",
           "address_1": "1 Sample", "address_2": ""}


def _bindings():
    return {"observed_at": NOW - 5, "expires_at": NOW + 30, **LIMIT, "context": {
        "market": "US", "currency": "USD", "merchant_domain": "shop.example",
        "agent_id": "test.agent", "buyer_ref": "buyer", "destination_ref": "destination",
        "cart_ref": "basket", "terms_ref": "terms", "destination": dict(ADDRESS),
        "lines": [{"variant_id": "101", "unit_minor": 6200, "quantity": 1}],
        "services": {"0": "flat_rate:1"}, "tax_confirmed": True, "duty_minor": 0}}


def _cart(code=None, paid=False):
    discount, tax_off = (620, 62) if code else (0, 0)
    rate, freight_tax = (699, 70) if paid else (0, 0)
    tax = 620 - tax_off + freight_tax
    return {
        "items_count": 1, "items": [{
            "id": 101, "quantity": 1, "key": "line-a", "type": "simple", "item_data": [],
            "prices": {**MONEY, "price": "6200", "regular_price": "8000"},
            "totals": {**MONEY, "line_subtotal": "6200", "line_subtotal_tax": "620",
                       "line_total": str(6200 - discount), "line_total_tax": str(620 - tax_off)}}],
        "shipping_address": dict(ADDRESS), "needs_shipping": True, "has_calculated_shipping": True,
        "needs_payment": True, "errors": [], "fees": [], "extensions": {},
        "shipping_rates": [{
            "package_id": 0, "destination": dict(ADDRESS), "items": [{"key": "line-a", "quantity": 1}],
            "shipping_rates": [
                {**MONEY, "method_id": "flat_rate", "rate_id": "flat_rate:1", "name": "Standard",
                 "description": "", "delivery_time": "5 days", "price": str(rate), "taxes": str(freight_tax),
                 "selected": True},
                {**MONEY, "rate_id": "free_shipping:4", "price": "0", "taxes": "0", "selected": False}]}],
        "coupons": [{"code": code, "discount_type": "percent", "totals": {
            **MONEY, "total_discount": "620", "total_discount_tax": "62"}}] if code else [],
        "totals": {
            **MONEY, "total_items": "6200", "total_items_tax": "620", "total_discount": str(discount),
            "total_discount_tax": str(tax_off), "total_shipping": str(rate), "total_shipping_tax": str(freight_tax),
            "total_fees": "0", "total_fees_tax": "0", "total_tax": str(tax),
            "tax_lines": [{"name": "Tax", "price": str(tax)}], "total_price": str(6200 - discount + rate + tax)}}


def test_use_only_the_actual_selected_rate_and_net_tax_never_compare_at_price():
    docs = [_cart(), _cart("private-code", paid=True), _cart("private-code")]
    before = deepcopy(docs)
    assert woo.compare(docs[0], docs[1:2], **_bindings()) == {
        "baseline_total_minor": 6820, "best_total_minor": 6820, "savings_minor": 0, "best_index": 0}
    assert woo.compare(docs[0], docs[1:], **_bindings()) == {
        "baseline_total_minor": 6820, "best_total_minor": 6138, "savings_minor": 682, "best_index": 2}
    evidence = woo.normalize(docs[1], **_bindings())
    assert all(value not in str(evidence) for value in ("private-code", ADDRESS["address_1"], "Standard", "line-a"))
    totals = quotes.verify(evidence, **LIMIT)
    assert totals["items_minor"] == 6200 and totals["shipping_minor"] == 699
    assert totals["tax_minor"] == 628 and totals["total_minor"] == 6907
    assert docs == before


def test_pre_discount_cap_includes_reinstated_tax_and_fee_breakdown():
    cart = _cart("discount")
    cart["fees"] = [{"totals": {**MONEY, "total": "100", "total_tax": "10"}}]
    cart["totals"].update(total_fees="100", total_fees_tax="10", total_tax="568",
                          tax_lines=[{"price": "568"}], total_price="6248")
    assert woo.normalize(cart, **{**_bindings(), "ceiling_minor": 6929}) is None
    assert woo.normalize(cart, **{**_bindings(), "ceiling_minor": 6930})["fees_minor"] == 100
    cart["fees"][0]["totals"]["total"] = "101"
    assert woo.normalize(cart, **_bindings()) is None


def test_merchant_stacking_on_one_line_and_code_replacement():
    cart = _cart("first")
    first = cart["coupons"][0]
    first["totals"].update(total_discount="320", total_discount_tax="32")
    cart["coupons"].append({"code": "second", "discount_type": "fixed_product", "totals": {
        **MONEY, "total_discount": "300", "total_discount_tax": "30"}})
    approved = woo.normalize(cart, **_bindings())
    assert len(approved["allocations"]) == 2
    fresh = {**_bindings(), "observed_at": NOW}
    assert quotes.recheck(approved, woo.normalize(cart, **fresh), **LIMIT)
    first["code"] = "replacement"
    assert not quotes.recheck(approved, woo.normalize(cart, **fresh), **LIMIT)
    first["code"] = "SECOND"
    assert woo.normalize(cart, **fresh) is None


def test_multiple_packages_and_lines_reconcile_only_when_the_mapping_is_proven():
    bindings = _bindings()
    cart = _cart("one")
    cart["items_count"] = 2
    item = cart["items"][0]
    item["prices"]["price"] = "3100"
    item["totals"].update(line_subtotal="3100", line_total="2790", line_subtotal_tax="310", line_total_tax="279")
    cart["items"].append(dict(deepcopy(item), id=102, key="line-b"))
    extra = deepcopy(cart["shipping_rates"][0])
    extra.update(package_id=1, items=[{"key": "line-b", "quantity": 1}])
    cart["shipping_rates"].append(extra)
    bindings["context"]["services"]["1"] = "flat_rate:1"
    bindings["context"]["lines"] = [{"variant_id": v, "quantity": 1, "unit_minor": 3100} for v in ("101", "102")]
    evidence = woo.normalize(cart, **bindings)
    assert len(evidence["packages"]) == 2
    assert [a["amount_minor"] for a in evidence["allocations"]] == [310, 310]
    cart["coupons"][0]["totals"].update(total_discount="310", total_discount_tax="31")
    cart["coupons"].append(dict(deepcopy(cart["coupons"][0]), code="extra"))
    assert woo.normalize(cart, **bindings) is None  # allocation to each line cannot be known


def test_rate_identity_includes_delivery_promise_and_freshness():
    cart = _cart("same")
    approved = woo.normalize(cart, **_bindings())
    cart["shipping_rates"][0]["shipping_rates"][0]["delivery_time"] = "30 days"
    current = woo.normalize(cart, **{**_bindings(), "observed_at": NOW})
    assert current and not quotes.recheck(approved, current, **LIMIT)
    assert woo.compare(_cart(), [cart], **_bindings())["best_index"] == 0
    assert woo.normalize(cart, **{**_bindings(), "expires_at": NOW}) is None


def test_changed_destination_with_the_same_server_reference_requires_new_approval():
    cart = _cart("code")
    bindings = _bindings()
    approved = woo.normalize(cart, **bindings)
    for address in (bindings["context"]["destination"], cart["shipping_address"], cart["shipping_rates"][0]["destination"]):
        address["postcode"] = "90001"
    current = woo.normalize(cart, **{**bindings, "observed_at": NOW})
    assert current and not quotes.recheck(approved, current, **LIMIT)


@pytest.mark.parametrize("path,bad", [
    (("totals", "total_price"), "6139"), (("totals", "total_tax"), "559"),
    (("totals", "total_shipping"), None), (("totals", "currency_minor_unit"), False),
    (("totals", "tax_lines"), []), (("totals", "total_duty"), "500"), (("errors",), [{"code": "invalid"}]),
    (("estimated",), True), (("warnings",), ["coupon rejected"]),
    (("items_count",), True), (("items", 0, "id"), 102), (("items", 0, "quantity"), True),
    (("items", 0, "gift"), True), (("items", 0, "parent_item_key"), "combo"),
    (("items", 0, "prices", "price"), "6199"), (("items", 0, "totals", "line_total"), "5579"),
    (("items", 0, "totals", "currency_code"), "CAD"), (("items", 0, "totals", "line_total_tax"), "557"),
    (("coupons",), []), (("coupons", 0, "code"), ""), (("coupons", 0, "discount_type"), "credit"),
    (("coupons", 0, "totals", "total_discount_tax"), "61"), (("coupons", 0, "totals", "total_discount"), "619"),
    (("needs_shipping",), False), (("has_calculated_shipping",), False), (("shipping_rates",), []),
    (("shipping_address", "country"), "CA"), (("shipping_rates", 0, "destination", "state"), "HI"),
    (("shipping_rates", 0, "items", 0, "key"), "other"), (("shipping_rates", 0, "items", 0, "quantity"), 2),
    (("shipping_rates", 0, "shipping_rates", 0, "selected"), False),
    (("shipping_rates", 0, "shipping_rates", 1, "selected"), True),
    (("shipping_rates", 0, "shipping_rates", 0, "taxes"), "2"),
    (("shipping_rates", 0, "shipping_rates", 0, "rate_id"), "flat_rate:2"),
    (("shipping_rates", 0, "shipping_rates", 0, "price"), "1"),
])
def test_reject_incomplete_wrong_or_disqualified_carts(path, bad):
    cart = _cart("code")
    at = cart
    for key in path[:-1]:
        at = at[key]
    at[path[-1]] = bad
    assert woo.normalize(cart, **_bindings()) is None
    assert woo.compare(_cart(), [cart], **_bindings())["best_index"] == 0


@pytest.mark.parametrize("field,value", [
    ("duty_minor", None), ("duty_minor", False), ("tax_confirmed", False), ("tax_confirmed", 1),
    ("market", "CA"), ("currency", "CAD"), ("services", {}), ("lines", []),
])
def test_require_independent_bindings(field, value):
    bindings = _bindings()
    bindings["context"][field] = value
    assert woo.normalize(_cart(), **bindings) is None

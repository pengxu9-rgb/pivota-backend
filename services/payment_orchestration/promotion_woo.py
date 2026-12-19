"""Pure adapter for complete WooCommerce Store API v1 cart responses.

Use only on authoritative final cart observations from the buyer's bound session.
The caller rejects duplicate JSON keys, enforces response size, verifies the
seller, cart ownership, taxes and duties, and supplies the original limit.
Never pass a tool argument, cached preview or WooCartQuote measurement here.

    approved = normalize(doc, context=bindings, observed_at=observed, expires_at=expiry,
                         now=now, ceiling_minor=limit)
    totals = promotion_quotes.verify(approved, now=now, ceiling_minor=limit)

Only the safe totals may leave the server. Save the exact internal quote under
the buyer's consent. Before submitting, normalize a new read and require
promotion_quotes.recheck(approved, fresh, now=now, ceiling_minor=limit).
compare(baseline, alternatives, **same_kwargs) is for observations taken in a
single batch with a shared conservative lifetime and unchanged selection.

Trusted context carries the identity bindings below, destination address
fields, selected services keyed by package ID strings, and the expected list of
{variant_id: decimal string, quantity: int, unit_minor: int}. The API does not
establish duty or tax finality, so the caller must independently confirm
duty_minor=0 and tax_confirmed=True. Refuse tax-inclusive unit discrepancies,
unrecognised extensions, ancillary items, gifts, unresolved coupon allocations
and rounding mismatches. A zero selected rate proves the price only, never a
discount from some other service. No cart creation, update or code application.

Schema: https://developer.woocommerce.com/docs/apis/store-api/resources-endpoints/cart/
"""

from __future__ import annotations

import hashlib
import re

from services import woo_store_api_cart_quote as woo
from services.payment_orchestration import promotion_quotes

_BINDINGS = ("market", "currency", "merchant_domain", "agent_id", "buyer_ref", "destination_ref",
             "cart_ref", "terms_ref")
_ADDRESS = ("country", "state", "city", "postcode", "address_1", "address_2")
_LINE = {"variant_id", "quantity", "unit_minor"}


def _require(ok):
    if not ok:
        raise ValueError


def _list(rows, maximum, minimum=0):
    _require(type(rows) is list and minimum <= len(rows) <= maximum and all(type(r) is dict for r in rows))
    return rows


def _opaque(*values):
    # No raw codes, addresses, cart keys or merchant copy in the normalized quote.
    _require(all(type(v) is str and len(v) <= 256 and "\0" not in v for v in values))
    return hashlib.sha256("\0".join(values).encode()).hexdigest()


def _packages(doc, context, amounts, totals):
    destination = context["destination"]
    _require(type(destination) is dict and destination.keys() == set(_ADDRESS))
    _require(all(type(v) is str for v in destination.values()) and destination["country"] == context["market"])
    _require(destination["address_1"].strip() and destination["city"].strip())
    _require(all(doc["shipping_address"][k] == v for k, v in destination.items()))
    packages, contents, services = [], {}, context["services"]
    _require(type(services) is dict)
    charges = taxes = 0
    for package in _list(doc["shipping_rates"], woo.MAX_PACKAGES, 1):
        pid = package["package_id"]
        _require(type(pid) is int and 0 <= pid < 2**31 and package["destination"] == destination)
        for item in _list(package["items"], 100, 1):
            key = item["key"]
            _require(type(key) is str and key not in contents and type(item["quantity"]) is int)
            contents[key] = (str(pid), item["quantity"])
        rates = _list(package["shipping_rates"], woo.MAX_RATES, 1)
        _require(all(type(r["selected"]) is bool for r in rates))
        _require(len({r["rate_id"] for r in rates}) == len(rates))
        selected, = [r for r in rates if r["selected"]]
        rid = selected["rate_id"]
        _require(rid == services[str(pid)] and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,120}", rid))
        _require(rid.split(":")[0] == selected["method_id"])
        price, tax = amounts(selected, "price", "taxes")
        _require(selected["method_id"] != "free_shipping" or price == tax == 0)
        charges += price
        taxes += tax
        service = _opaque(rid, selected["name"], selected["delivery_time"], selected["description"])
        packages.append({"package_id": str(pid), "service_id": service, "shipping_minor": price})
    _require(len(packages) == len(services))
    _require((charges, taxes) == (totals["total_shipping"], totals["total_shipping_tax"]))
    return packages, contents


def _lines(doc, context, amounts, totals, contents):
    expected = {}
    for want in _list(context["lines"], 100, 1):
        _require(want.keys() == _LINE and type(want["quantity"]) is int and type(want["unit_minor"]) is int)
        _require(type(want["variant_id"]) is str and want["variant_id"] not in expected)
        expected[want["variant_id"]] = want
    lines, discounts = [], {}
    units = gross = gross_tax = discount_tax = 0
    for item in _list(doc["items"], 100, 1):
        _require(type(item["id"]) is int and 0 < item["id"] < 10**19 and type(item["quantity"]) is int)
        _require(item["type"] in ("simple", "variation") and item["item_data"] == []
                 and item.get("extensions", {}) == {} and not item.get("parent_item_key")
                 and not any(k in item for k in ("gift", "is_gift", "free_gift", "is_free_gift")))
        variant = str(item["id"])
        line = expected.pop(variant)
        package, quantity = contents.pop(item["key"])
        _require(1 <= quantity == line["quantity"] == item["quantity"] <= 10000)
        unit, = amounts(item["prices"], "price")
        original, tax, net, net_tax = amounts(item["totals"], "line_subtotal", "line_subtotal_tax",
                                               "line_total", "line_total_tax")
        _require(unit == line["unit_minor"] and 0 < net <= original == unit * quantity and net_tax <= tax)
        if original != net:
            discounts[variant] = original - net
        else:
            _require(net_tax == tax)
        units += quantity
        gross += original
        gross_tax += tax
        discount_tax += tax - net_tax
        lines.append({**line, "gift": False, "package_id": package})
    _require(not expected and not contents and type(doc["items_count"]) is int and units == doc["items_count"])
    _require((gross, gross_tax, sum(discounts.values()), discount_tax) ==
             (totals["total_items"], totals["total_items_tax"], totals["total_discount"],
              totals["total_discount_tax"]))
    return lines, discounts


def _allocations(doc, amounts, totals, discounts):
    coupons = {}
    tax = 0
    for row in _list(doc["coupons"], 16):
        code, kind = row["code"], row["discount_type"]
        _require(re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", code) and code.lower() not in coupons)
        _require(kind in ("fixed_product", "fixed_cart", "percent"))
        amount, adjustment = amounts(row["totals"], "total_discount", "total_discount_tax")
        _require(amount > 0)
        coupons[code.lower()] = (_opaque(kind, code), amount)
        tax += adjustment
    _require(sum(a for _, a in coupons.values()) == totals["total_discount"] and tax == totals["total_discount_tax"])
    # Woo provides row and column totals. With several codes and several affected
    # lines there is no unique allocation to bind. Never prorate or infer stacking.
    _require(len(coupons) <= 1 or len(discounts) <= 1)
    return [{"promotion_id": ref, "kind": "coupon", "target": "item:" + variant,
             "amount_minor": value if len(coupons) == 1 else amount}
            for ref, amount in coupons.values() for variant, value in discounts.items()]


def _normalize(doc, context, observed_at, expires_at, now, ceiling_minor):
    _require(type(doc) is dict and type(context) is dict and doc["errors"] == []
             and doc.get("warnings", []) == [] and doc.get("estimated", False) is False)
    _require(doc["needs_shipping"] is True and doc["has_calculated_shipping"] is True
             and doc["needs_payment"] is True and doc.get("extensions", {}) == {})
    _require(context["tax_confirmed"] is True and type(context["duty_minor"]) is int and context["duty_minor"] == 0)
    source = doc["totals"]
    unit, currency = source["currency_minor_unit"], context["currency"]
    _require(type(unit) is int and 0 <= unit <= 4 and type(currency) is str)

    def amount(raw):
        value = woo._amount(raw)
        _require(value is not None and not raw.startswith("-"))
        minor = woo.to_minor(value, unit, currency)
        _require(minor is not None)
        return minor

    def amounts(row, *fields):
        _require(type(row) is dict and row["currency_code"] == currency
                 and type(row["currency_minor_unit"]) is int and row["currency_minor_unit"] == unit)
        return [amount(row[key]) for key in fields]

    _require(all(k in woo.TOTAL_KEYS or k.startswith("currency_") or k == "tax_lines" for k in source))
    totals = dict(zip(woo.TOTAL_KEYS, amounts(source, *woo.TOTAL_KEYS)))
    _require(woo.sum_identity(totals) is True)
    tax = totals["total_items_tax"] + totals["total_fees_tax"] + totals["total_shipping_tax"]
    _require(tax - totals["total_discount_tax"] == totals["total_tax"])
    _require(sum(amount(r["price"]) for r in _list(source["tax_lines"], 100)) == totals["total_tax"])
    fees = [amounts(fee["totals"], "total", "total_tax") for fee in _list(doc["fees"], 100)]
    _require(sum(f[0] for f in fees) == totals["total_fees"] and sum(f[1] for f in fees) == totals["total_fees_tax"])
    # Reinstating the original coupon amount may reinstate discounted tax, too.
    _require(totals["total_price"] + totals["total_discount"] + totals["total_discount_tax"] <= ceiling_minor)
    packages, contents = _packages(doc, context, amounts, totals)
    lines, discounts = _lines(doc, context, amounts, totals, contents)
    _require(context["destination_ref"])
    destination = _opaque(context["destination_ref"], *(context["destination"][k] for k in _ADDRESS))
    quote = {**{k: context[k] for k in _BINDINGS}, "destination_ref": destination,
             "lines": lines, "packages": packages,
             "observed_at": observed_at, "expires_at": expires_at,
             "allocations": _allocations(doc, amounts, totals, discounts),
             "subtotal_minor": totals["total_items"] - totals["total_discount"],
             "total_minor": totals["total_price"], "tax_minor": totals["total_tax"],
             "fees_minor": totals["total_fees"], "tax_included": False, "duty_minor": 0}
    return quote if promotion_quotes.verify(quote, now=now, ceiling_minor=ceiling_minor) else None


def normalize(doc, *, context, observed_at, expires_at, now, ceiling_minor):
    """Return an internal quote for verified cart evidence, or None on any gap."""
    try:
        return _normalize(doc, context, observed_at, expires_at, now, ceiling_minor)
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def compare(baseline, alternatives, **kwargs):
    """Rank the same selection and service from one observation batch without modifying any cart."""
    if type(alternatives) is not list or len(alternatives) > 16:
        return None
    return promotion_quotes.compare(normalize(baseline, **kwargs),
                                    [normalize(doc, **kwargs) for doc in alternatives],
                                    now=kwargs["now"], ceiling_minor=kwargs["ceiling_minor"])

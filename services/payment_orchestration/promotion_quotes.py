"""Exact comparisons of complete, merchant-returned cart quotes before submission.

Internal trusted-adapter input only. The adapter must obtain a fresh quote for the
actual cart, verify ownership, eligibility and the selected rates, and reject
estimates, duplicate keys and conflicting evidence before normalising. Never
accept this object or a proposed discount from a buyer, agent or product page.
The caller supplies the original approved ceiling and UTC time in whole seconds.
All prices are nonnegative integer ISO minor units in the same currency.

* verify(quote, *, now, ceiling_minor) returns safe totals or None.
* compare(baseline, alternatives, *, now, ceiling_minor) ranks observed totals.
  Index 0 is the unchanged baseline, 1..n are alternatives. Never applies one.
* recheck(approved, current, *, now, ceiling_minor) compares a saved buyer
  approval with a new, independently obtained pre-submit observation. False
  requires a stop and fresh review. True cannot replace the rail's other checks.

The fields below form an exact internal schema. Identity references are opaque
server bindings, including the full destination, buyer, cart and all material
terms (membership, channel, funding restrictions, delivery promises and consent
version). The promotion ID also distinguishes codes and their conditions.
Variant IDs must be unique. Group identical paid units on one line. Each package
represents its selected service only. Never infer zero shipping from a missing rate.

The original unit and shipping prices precede the allocations in this quote.
For tax-inclusive pricing the reported tax is already part of the amounts.
Duty and fees are separate, additive amounts. The merchant allocates each
discount exactly once across item:<variant_id> or shipping:<package_id>.
Group multiple allocations from the same promotion to the same target before
normalising. A gift line is free or fully offset by a gift allocation. Its
original price counts against the ceiling but is never advertised as savings. No
compare-at price, cashback, credit or future reward reduces payable money.
"""

from __future__ import annotations

import re
from typing import Any

from services import market_registry
from utils.money import agreed_minor_exponent

_REFS = ("agent_id", "buyer_ref", "destination_ref", "cart_ref", "terms_ref")
_QUOTE = frozenset({
    *_REFS, "merchant_domain", "market", "currency", "observed_at", "expires_at",
    "lines", "packages", "allocations", "tax_minor", "tax_included", "fees_minor",
    "duty_minor", "subtotal_minor", "total_minor",
})
_LINE = {"variant_id", "quantity", "unit_minor", "package_id", "gift"}
_RATE = {"package_id", "service_id", "shipping_minor"}
_ALLOCATION = {"promotion_id", "kind", "target", "amount_minor"}
_ITEM = {"percentage", "fixed", "quantity", "tier", "spend", "bundle", "bogo", "buy_x_get_y"}
_SHIPPING = {"free_shipping", "shipping_discount"}
_EITHER = {"automatic", "coupon"}
_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?[.])+[a-z]{2,63}")
_MAX = 2**53 - 1
_MAX_AGE = 300


def _valid(value: Any) -> None:
    if not value:
        raise ValueError


def _integer(value: Any, minimum: int = 0, maximum: int = _MAX) -> int:
    _valid(type(value) is int and minimum <= value <= maximum)
    return value


def _id(value: Any) -> str:
    _valid(type(value) is str and _ID.fullmatch(value))
    return value


def _rows(values, fields, minimum, maximum):
    _valid(type(values) is list and minimum <= len(values) <= maximum)
    for row in values:
        _valid(type(row) is dict and row.keys() == fields)
        yield row


def _amounts(quote, now, ceiling_minor):
    _valid(type(quote) is dict and quote.keys() == _QUOTE)
    for key in _REFS:
        _id(quote[key])
    domain = quote["merchant_domain"]
    _valid(type(domain) is str and len(domain) <= 253 and _DOMAIN.fullmatch(domain))
    market, currency = quote["market"], quote["currency"]
    _valid(type(market) is str and market in market_registry.MARKETS)
    _valid(type(currency) is str and currency == market_registry.currency_for(market)
           and agreed_minor_exponent(currency) is not None)
    _valid(_integer(quote["observed_at"], 1) <= _integer(now, 1) < _integer(quote["expires_at"], 1))
    _valid(now - quote["observed_at"] <= _MAX_AGE)

    prices, rates, gifts, packages = {}, {}, set(), set()
    paid_units = 0
    for line in _rows(quote["lines"], _LINE, 1, 100):
        target = "item:" + _id(line["variant_id"])
        _valid(target not in prices and type(line["gift"]) is bool)
        quantity = _integer(line["quantity"], 1, 10000)
        if line["gift"]:
            gifts.add(target)
        else:
            paid_units += quantity
        prices[target] = quantity * _integer(line["unit_minor"], 0 if line["gift"] else 1)
        packages.add(_id(line["package_id"]))
    _valid(paid_units > 0)
    for rate in _rows(quote["packages"], _RATE, 1, 20):
        package_id = _id(rate["package_id"])
        _id(rate["service_id"])
        _valid(package_id in packages)
        packages.remove(package_id)
        rates["shipping:" + package_id] = _integer(rate["shipping_minor"])
    _valid(not packages)

    gross = {**prices, **rates}
    net = gross.copy()
    applied, kinds = set(), {}
    for row in _rows(quote["allocations"], _ALLOCATION, 0, 256):
        promo, kind, target = _id(row["promotion_id"]), _id(row["kind"]), row["target"]
        _valid(type(target) is str and target in gross and (promo, target) not in applied)
        _valid(kinds.setdefault(promo, kind) == kind)
        applied.add((promo, target))
        amount = _integer(row["amount_minor"], 1, net[target])
        if target in gifts:
            _valid(kind == "gift" and amount == gross[target])
        elif target in prices:
            _valid(kind in _ITEM or kind in _EITHER)
            if kind in {"bogo", "buy_x_get_y", "bundle", "quantity"}:
                _valid(paid_units >= 2)
        else:
            _valid(kind in _SHIPPING or kind in _EITHER)
            if kind == "free_shipping":
                _valid(amount == gross[target])
        net[target] -= amount
    _valid(all(net[target] == 0 for target in gifts))

    items, delivery = sum(prices.values()), sum(rates.values())
    subtotal = sum(net[target] for target in prices)
    shipping = sum(net[target] for target in rates)
    _valid(_integer(quote["subtotal_minor"]) == subtotal)
    tax = _integer(quote["tax_minor"])
    included = quote["tax_included"]
    _valid(type(included) is bool)
    fees, duty = _integer(quote["fees_minor"]), _integer(quote["duty_minor"])
    extra = fees + duty + (0 if included else tax)
    total = _integer(quote["total_minor"], 1)
    _valid(total == subtotal + shipping + extra and tax <= total)
    # An expired benefit at submit may expose the original undiscounted parts.
    _valid(items + delivery + extra <= _integer(ceiling_minor, 1))
    purchased = items - sum(prices[target] for target in gifts)
    return {
        "currency": currency, "items_minor": purchased, "item_discount_minor": purchased - subtotal,
        "subtotal_minor": subtotal, "shipping_discount_minor": delivery - shipping,
        "shipping_minor": shipping, "tax_minor": tax, "tax_included": included,
        "duty_minor": duty, "fees_minor": fees, "total_minor": total,
    }


def verify(quote, *, now: int, ceiling_minor: int) -> dict | None:
    """Reconcile one complete quote. No opaque references or merchant text leave here."""
    try:
        return _amounts(quote, now, ceiling_minor)
    except ValueError:
        return None


def _selection(quote):
    # Service identity survives a change in rate. A different package or gift does not.
    return (tuple(quote[key] for key in (*_REFS, "merchant_domain", "market", "currency", "tax_included")),
            {line["variant_id"]: line for line in quote["lines"]},
            {rate["package_id"]: rate["service_id"] for rate in quote["packages"]})


def compare(baseline, alternatives, *, now: int, ceiling_minor: int) -> dict | None:
    """Keep the baseline on ties. Ignore any invalid or incomparable alternative."""
    if type(alternatives) is not list or len(alternatives) > 16:
        return None
    if verify(baseline, now=now, ceiling_minor=ceiling_minor) is None:
        return None
    choice = _selection(baseline)
    best, index = baseline["total_minor"], 0
    for i, candidate in enumerate(alternatives, 1):
        result = verify(candidate, now=now, ceiling_minor=ceiling_minor)
        if result and result["total_minor"] < best and _selection(candidate) == choice:
            best, index = result["total_minor"], i
    return {"baseline_total_minor": baseline["total_minor"], "best_total_minor": best,
            "savings_minor": baseline["total_minor"] - best, "best_index": index}


def recheck(approved, current, *, now: int, ceiling_minor: int) -> bool:
    """Require fresh proof of every approved component, even if a change would cost less."""
    before = verify(approved, now=now, ceiling_minor=ceiling_minor)
    after = verify(current, now=now, ceiling_minor=ceiling_minor)
    if before is None or before != after or current["observed_at"] <= approved["observed_at"]:
        return False
    return (_selection(current) == _selection(approved)
            and sorted(current["packages"], key=lambda p: p["package_id"])
            == sorted(approved["packages"], key=lambda p: p["package_id"])
            and sorted(current["allocations"], key=lambda a: (a["promotion_id"], a["target"]))
            == sorted(approved["allocations"], key=lambda a: (a["promotion_id"], a["target"])))

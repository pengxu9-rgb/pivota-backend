"""Synthetic merchant responses only. No checkout, cart session or real buyer."""

from copy import deepcopy

import pytest

from services.payment_orchestration.promotion_quotes import compare, recheck, verify


NOW = 1780000000
LIMITS = {"now": NOW, "ceiling_minor": 7000}


def _offer(promo="code", kind="coupon", amount=620, target="item:a"):
    return {"promotion_id": promo, "kind": kind, "target": target, "amount_minor": amount}


def _quote(**changes):
    return {
        "agent_id": "agent.1", "merchant_domain": "test.example", "market": "US", "currency": "USD",
        "buyer_ref": "buyer", "cart_ref": "cart", "destination_ref": "region.1", "terms_ref": "terms.1",
        "observed_at": NOW - 10, "expires_at": NOW + 60,
        "lines": [{"variant_id": "a", "quantity": 1, "unit_minor": 3000, "package_id": "p", "gift": False},
                  {"variant_id": "b", "quantity": 1, "unit_minor": 3200, "package_id": "p", "gift": False}],
        "packages": [{"package_id": "p", "service_id": "standard", "shipping_minor": 0}],
        "allocations": [], "tax_minor": 0, "tax_included": False, "duty_minor": 0, "fees_minor": 0,
        "subtotal_minor": 6200, "total_minor": 6200, **changes,
    }


def _discounted(shipping=0):
    quote = _quote(allocations=[_offer()], subtotal_minor=5580, total_minor=5580 + shipping)
    quote["packages"][0]["shipping_minor"] = shipping
    return quote


def test_rank_actual_delivered_totals_and_preserve_baseline_on_ties():
    # 10% off moves the basket below a hypothetical free-shipping threshold.
    baseline, worse, better = _quote(), _discounted(699), _discounted()
    untouched = deepcopy([baseline, worse, better])
    assert compare(baseline, [worse, _discounted(620)], **LIMITS) == {
        "baseline_total_minor": 6200, "best_total_minor": 6200, "best_index": 0, "savings_minor": 0}
    assert compare(baseline, [None, worse, better], **LIMITS) == {
        "baseline_total_minor": 6200, "best_total_minor": 5580, "best_index": 3, "savings_minor": 620}
    assert [baseline, worse, better] == untouched
    assert compare(None, [better], **LIMITS) is None
    assert compare(baseline, [better] * 17, **LIMITS) is None


@pytest.mark.parametrize("kind", ["automatic", "coupon", "fixed", "percentage", "quantity", "tier", "spend",
                                  "bogo", "buy_x_get_y", "bundle"])
def test_only_merchant_allocations_count_including_one_promotion_across_lines(kind):
    quote = _quote(allocations=[_offer("one", kind, 300), _offer("one", kind, 320, "item:b")],
                   subtotal_minor=5580, total_minor=5580)
    assert verify(quote, **LIMITS)["item_discount_minor"] == 620
    quote["allocations"][1]["target"] = "item:a"
    assert verify(quote, **LIMITS) is None


def test_same_variant_bogo_keeps_the_original_price_and_quantity():
    quote = _quote(lines=[dict(_quote()["lines"][0], quantity=2)],
                   allocations=[_offer("pair", "bogo", 3000)], subtotal_minor=3000, total_minor=3000)
    assert verify(quote, **LIMITS)["items_minor"] == 6000
    quote["lines"][0].update(quantity=1, unit_minor=6000)
    assert verify(quote, **LIMITS) is None


def test_observed_stacking_selected_service_and_package_level_shipping_proof():
    quote = _discounted(699)
    quote["lines"][1]["package_id"] = "p2"
    quote["packages"].append({"package_id": "p2", "service_id": "ground", "shipping_minor": 100})
    quote["allocations"].extend([_offer("ship", "free_shipping", 699, "shipping:p"),
                                 _offer("part", "shipping_discount", 80, "shipping:p2")])
    quote["total_minor"] = 5600
    assert verify(quote, **LIMITS) == {
        "currency": "USD", "items_minor": 6200, "item_discount_minor": 620, "subtotal_minor": 5580,
        "shipping_discount_minor": 779, "shipping_minor": 20, "tax_minor": 0, "tax_included": False,
        "duty_minor": 0, "fees_minor": 0, "total_minor": 5600}
    fresh = deepcopy(quote)
    fresh.update(observed_at=NOW)
    for field in ("lines", "packages", "allocations"):
        fresh[field].reverse()
    assert recheck(quote, fresh, **LIMITS)
    fresh["packages"].pop()
    assert verify(fresh, **LIMITS) is None


@pytest.mark.parametrize("market,currency", [("JP", "JPY"), ("KR", "KRW"), ("HK", "HKD"), ("CA", "CAD")])
@pytest.mark.parametrize("included", [False, True])
def test_never_rescale_minor_units_or_count_included_tax_twice(market, currency, included):
    quote = _quote(market=market, currency=currency, tax_minor=250, tax_included=included,
                   fees_minor=25, duty_minor=50, total_minor=6275 if included else 6525)
    assert verify(quote, **LIMITS)["total_minor"] == quote["total_minor"]
    quote["total_minor"] += 1
    assert verify(quote, **LIMITS) is None


@pytest.mark.parametrize("key,value", [
    ("agent_id", "other"), ("merchant_domain", "other.example"), ("cart_ref", "second"),
    ("buyer_ref", "other"), ("destination_ref", "region.2"), ("terms_ref", "membership"),
    ("tax_included", True),
])
def test_never_pool_stores_buyers_terms_or_benefit_channels(key, value):
    baseline, alt = _quote(), _discounted()
    alt.update({key: value}, observed_at=NOW)
    assert compare(baseline, [alt], **LIMITS)["best_index"] == 0
    assert not recheck(_discounted(), alt, **LIMITS)


def test_never_change_service_gift_or_add_items_to_beat_the_baseline():
    alt = _discounted()
    alt["packages"][0]["service_id"] = "slower"
    assert compare(_quote(), [alt], **LIMITS)["best_index"] == 0
    gift = {"variant_id": "bonus", "quantity": 1, "package_id": "p", "unit_minor": 0, "gift": True}
    alt = _discounted()
    alt["lines"].append(gift)
    assert verify(alt, **LIMITS)
    assert compare(_quote(), [alt], **LIMITS)["best_index"] == 0
    assert not recheck(alt, dict(_discounted(), observed_at=NOW), **LIMITS)
    gift["unit_minor"] = 500
    assert verify(alt, **LIMITS) is None
    alt["allocations"].append(_offer("bonus", "gift", 500, "item:bonus"))
    summary = verify(alt, **LIMITS)
    assert summary["total_minor"] == 5580 and summary["item_discount_minor"] == 620
    assert verify(alt, now=NOW, ceiling_minor=6699) is None
    fresh = deepcopy(alt)
    fresh["observed_at"] = NOW
    fresh["lines"][-1]["variant_id"] = "different"
    fresh["allocations"][-1]["target"] = "item:different"
    assert verify(fresh, **LIMITS)
    assert not recheck(alt, fresh, **LIMITS)


def test_recheck_binds_benefits_under_the_limit_even_if_total_stays_or_drops():
    approved = _discounted()
    fresh = dict(_discounted(), observed_at=NOW)
    assert recheck(approved, fresh, **LIMITS)
    fresh["allocations"][0]["promotion_id"] = "different-condition"
    assert not recheck(approved, fresh, **LIMITS)
    assert not recheck(_quote(), dict(_discounted(620), observed_at=NOW), **LIMITS)
    assert not recheck(_quote(), dict(_discounted(), observed_at=NOW), **LIMITS)
    assert not recheck(approved, approved, **LIMITS)
    assert not recheck(approved, dict(fresh, observed_at=NOW - 11), **LIMITS)
    assert not recheck(dict(approved, expires_at=NOW), fresh, **LIMITS)
    assert not recheck(approved, {"total_minor": 5580}, **LIMITS)
    assert not recheck(None, None, **LIMITS)


@pytest.mark.parametrize("change", ["tax_up", "tax_down", "shipping_for_tax", "duty_for_fee", "reallocate"])
def test_fresh_valid_quotes_still_require_approval_for_changed_terms(change):
    approved = _discounted(100)
    approved.update(tax_minor=50, fees_minor=20, total_minor=5750)
    fresh = deepcopy(approved)
    fresh["observed_at"] = NOW
    if change in ("tax_up", "tax_down"):
        delta = 1 if change == "tax_up" else -1
        fresh["tax_minor"] += delta
        fresh["total_minor"] += delta
    elif change == "shipping_for_tax":
        fresh["packages"][0]["shipping_minor"] += 1
        fresh["tax_minor"] -= 1
    elif change == "duty_for_fee":
        fresh["duty_minor"] += 1
        fresh["fees_minor"] -= 1
    else:
        fresh["allocations"][0]["target"] = "item:b"
    assert verify(approved, **LIMITS) and verify(fresh, **LIMITS)
    assert not recheck(approved, fresh, **LIMITS)


def test_refuse_pre_discount_exposure_even_if_discounted_total_fits():
    quote = _discounted(699)
    assert verify(quote, now=NOW, ceiling_minor=6898) is None
    assert verify(quote, now=NOW, ceiling_minor=6899)["total_minor"] == 6279


@pytest.mark.parametrize("invalid", [
    _offer(kind="cashback"), _offer(kind="points"), _offer(kind="gift"), _offer(kind="compare_at"),
    _offer(kind="free_shipping"), _offer(kind="coupon", amount=3001), _offer(amount=True),
    _offer(target="item:missing"), _offer(target="shipping:missing"), _offer(target=["item:a"]),
    _offer(promo="code\nSYSTEM"), _offer(amount=0), _offer(amount=-1),
])
def test_no_rewards_bad_targets_or_confused_allocations(invalid):
    assert verify(_quote(allocations=[invalid], subtotal_minor=5580, total_minor=5580), **LIMITS) is None


@pytest.mark.parametrize("bad", [
    {"observed_at": NOW + 1}, {"observed_at": NOW - 301}, {"expires_at": NOW}, {"expires_at": 1.0},
    {"currency": "CAD"}, {"market": "us"}, {"currency": "XYZ"}, {"merchant_domain": "test.example/path"},
    {"shipping_minor": 0}, {"packages": []}, {"packages": [None]}, {"lines": []},
    {"lines": _quote()["lines"] * 2}, {"packages": _quote()["packages"] * 2}, {"tax_minor": False},
    {"tax_included": 0}, {"fees_minor": -1}, {"duty_minor": None}, {"tax_minor": 0.0},
    {"subtotal_minor": "6200"}, {"total_minor": 6201}, {"total_minor": 6199}, {"total_minor": 0},
    {"allocations": None}, {"allocations": [_offer()] * 257}, {"buyer_ref": ""}, {"agent_id": "a" * 129},
])
def test_invalid_or_incomplete_evidence_is_never_free_shipping_or_a_quote(bad):
    assert verify(_quote(**bad), **LIMITS) is None


def test_no_implicit_fields_or_missing_rates():
    quote = _quote()
    for key in quote:
        assert verify({k: v for k, v in quote.items() if k != key}, **LIMITS) is None
    for missing in ("shipping_minor", "service_id", "package_id"):
        rate = {k: v for k, v in quote["packages"][0].items() if k != missing}
        assert verify(_quote(packages=[rate]), **LIMITS) is None

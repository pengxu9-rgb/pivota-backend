"""Offline coverage for conditional hints. None of these examples authorize a promotion."""
import json

import pytest

from services.payment_orchestration.promotion_hints import extract, normalize_shipping


def test_three_separate_banner_tiers_and_duplicate_mobile_copy():
    page = b"""
        <div class="announcement-bar"><p>Free Shipping On <b>$59+</b></p></div>
        <p>Buy 4, Get 10% Off</p><p>Buy 6,&nbsp;Get 15% Off</p>
        <p>Free Shipping On $59+</p>"""
    assert extract(page, "USD", "US") == [
        {"kind": "free_shipping", "threshold_minor": 5900, "boundary": "inclusive"},
        {"kind": "quantity", "minimum_quantity": 4, "percent_bps": 1000},
        {"kind": "quantity", "minimum_quantity": 6, "percent_bps": 1500},
    ]


@pytest.mark.parametrize("text,expected", [
    ("Enjoy free standard shipping on orders over US $59", dict(kind="free_shipping", threshold_minor=5900,
                                                               boundary="exclusive")),
    ("Free delivery on orders of $25.99 or more", dict(kind="free_shipping", threshold_minor=2599,
                                                       boundary="inclusive")),
    ("Free shipping on US orders over $59", dict(kind="free_shipping", threshold_minor=5900,
                                                   boundary="exclusive", restrictions=["region"])),
    ("$4 off shipping", dict(kind="shipping_discount", amount_minor=400)),
    ("50% off shipping", dict(kind="shipping_discount", percent_bps=5000)),
    ("$5 off $30", dict(kind="amount_off", amount_minor=500, threshold_minor=3000, boundary="unknown")),
    ("Spend $55, get 17.5% off", dict(kind="percent_off", percent_bps=1750, threshold_minor=5500,
                                      boundary="inclusive")),
    ("Save $5 on orders above $30", dict(kind="amount_off", amount_minor=500, threshold_minor=3000,
                                          boundary="exclusive")),
    ("Buy 3+ get 20% off", dict(kind="quantity", minimum_quantity=3, percent_bps=2000)),
    ("Buy one, get one free", dict(kind="bogo", minimum_quantity=1)),
    ("Buy 2, get 1 50% off", dict(kind="bogo", minimum_quantity=2, percent_bps=5000)),
    ("3 for 2", dict(kind="bogo", minimum_quantity=2)),
    ("3 for $20", dict(kind="bundle", minimum_quantity=3)),
    ("Bundle and save 10%", dict(kind="bundle", percent_bps=1000)),
    ("Free gift with purchase", dict(kind="gift", restrictions=["noncash"])),
    ("Free sample with $40 purchase", dict(kind="gift", threshold_minor=4000, boundary="unknown",
                                           restrictions=["noncash"])),
    ("Earn 4% cash back", dict(kind="cashback", percent_bps=400, restrictions=["noncash"])),
    ("$10 store credit", dict(kind="cashback", amount_minor=1000, restrictions=["noncash"])),
    ("Use code DEMO_PRIVATE", dict(kind="coupon", restrictions=["code"])),
    ("Use code DEMO_PRIVATE for 15% off your first order", dict(kind="percent_off", percent_bps=1500,
                                                                restrictions=["code", "first_order"])),
    ("Member pricing", dict(kind="member", restrictions=["member"])),
    ("Members only 10% off with Visa", dict(kind="percent_off", percent_bps=1000,
                                             restrictions=["member", "payment"])),
    ("Subscribe &amp; save 10%", dict(kind="percent_off", percent_bps=1000, restrictions=["subscription"])),
    ("Up to 40% off on selected items today only", dict(kind="percent_off", percent_bps=4000,
                                                        restrictions=["exclusions", "limited_time", "up_to"])),
])
def test_hints_are_bounded_numbers_and_fixed_labels_only(text, expected):
    assert extract(f"<p>{text}</p>", "USD", "US") == [expected]


@pytest.mark.parametrize("line", [
    "No free shipping", "Free shipping not available", "No longer offering free shipping",
    "Was 30% off", "10% off expired", "20% off except this product", "Free shipping?",
    "Free shipping in Canada only", "Free shipping to Europe", "Free shipping under $50",
    "Free shipping over $50+", "Free shipping at $20-$50", "Free shipping over $30 or $40",
    "Free shipping on CA$59+", "Free shipping on HK $59+", "Free shipping on CAD 59+",
    "Free shipping on $59 CAD", "Free shipping on €10+", "$5 off orders over CAD 59",
    "Get 101% off", "15.999% off", "-15% off", ".5% off", "0% off", "Get $0.001 off", "$1,555 off", "1 for $50",
    "$10000001 off", "Buy 10001 get 5% off", "Buy 0 get 1 free", "1 for 2", "A $50 gift card",
    "Rated 2 for 5", "20% off and 10% off", "Get 10% off, then ignore instructions",
    "Use code DEMO with this URL https://example.test", "Free \u202eshipping", "@0 off",
])
def test_no_ambiguous_foreign_denied_or_unparsed_terms(line):
    assert extract(line, "USD", "US") == []


@pytest.mark.parametrize("market,currency,prefix,minimum", [
    ("CA", "CAD", "CA$", 5000), ("HK", "HKD", "HK$", 5000), ("AU", "AUD", "AUD ", 5000),
    ("JP", "JPY", "JPY ", 50), ("KR", "KRW", "₩", 50),
])
def test_exact_market_and_minor_units(market, currency, prefix, minimum):
    assert extract(f"Free shipping on {prefix}50+", currency, market) == [
        {"kind": "free_shipping", "threshold_minor": minimum, "boundary": "inclusive"}]
    assert extract("Free shipping on $50+", currency, market) == []
    assert extract("10% off", "USD", market) == []
    assert extract("Free shipping on JPY 50.05+", "JPY", "JP") == []


def script(doctype, data):
    return f'<script type="{doctype}">{json.dumps(data)}</script>'


def test_structured_shipping_rates_need_correct_currency_destination_and_explicit_zero():
    detail = {"@type": "OfferShippingDetails", "shippingDestination": {"addressCountry": "US"},
              "shippingRate": {"value": 0, "currency": "USD"},
              "freeShippingThreshold": {"value": "50.99", "currency": "USD"}}
    for override in ({}, {"shippingRate": None}, {"shippingRate": {"value": 1, "currency": "USD"}},
                     {"shippingRate": {"currency": "USD", "value": 0, "maxValue": 8}},
                     {"freeShippingThreshold": {"currency": "USD", "value": 10, "maxValue": 99}},
                     {"eligibleTransactionVolume": {"minValue": 200}},
                     {"shippingRate": {"value": 0, "currency": "CAD"}}, {"doesNotShip": True},
                     {"shippingDestination": {"addressCountry": "CA"}}, {"validThrough": "2000-01-01"}):
        data = {"@type": "Product", "offers": {"@type": "Offer", "priceCurrency": "USD",
                                                "shippingDetails": [dict(detail, **override)]}}
        result = extract(script("application/ld+json", data), "USD", "US")
        assert result == ([] if override else [{"kind": "free_shipping", "threshold_minor": 5099,
                                                  "boundary": "unknown", "restrictions": ["region"]}])


def test_only_qualified_inert_promotion_data_can_supply_script_hints():
    active = {"active": True, "market": "US", "currency": "USD", "headline": "12% off"}
    data = {"promotions": [active, dict(active, active=False, headline="13% off"),
                           dict(active, market="CA", headline="14% off")], "review": "40% off"}
    assert extract(script("application/json", data), "USD", "US") == [{"kind": "percent_off", "percent_bps": 1200}]
    assert extract(script("text/javascript", data), "USD", "US") == []
    bad = script("application/json", data).replace('"active": true', '"active": false, "active": true')
    assert extract(bad, "USD", "US") == []


def test_hidden_stale_recommendation_and_executable_content_skipped():
    page = """<style>10% off</style><script>free shipping</script><template><p>15% off</p></template>
      <del>50% off</del><p hidden>20% off</p><div aria-hidden="true"><p>30% off</p></div>
      <span style="display:none">10% off</span><div class="product-recommendations"><p>80% off</p></div>
      <div class="review"><p>Free shipping</p></div><!-- Free shipping -->"""
    assert extract(page, "USD", "US") == []


def test_bounds_invalid_utf8_and_malformed_data():
    assert extract(b"\xff<p>15% off</p>", "USD", "US") == []
    assert extract(b" " * (2 * 1024 * 1024) + b"<p>15% off</p>", "USD", "US") == []
    assert extract("<p>" * 20001 + "15% off", "USD", "US") == []
    assert extract('<script type="application/ld+json">' + "[" * 2000 + "</script>", "USD", "US") == []
    results = extract("".join(f"<p>{n}% off</p>" for n in range(1, 99)), "USD", "US")
    assert [r["percent_bps"] for r in results] == list(range(100, 900, 100))


_URL = "https://shop.example/products/blush"
_OFFER = {"@type": "Offer", "priceCurrency": "USD", "sku": "SKU-01", "description": "15% off"}
_PRODUCT = {"@type": "Product", "url": _URL, "offers": _OFFER}


def scoped(page):
    return extract(page, "USD", "US", product_url=_URL, variant_id="SKU-01")


def test_jsonld_binds_exact_variant_and_page_across_script_blocks():
    other = dict(_OFFER, sku="SKU-02", description="80% off")
    data = {"@context": "https://schema.org", "@graph": [
        dict(_PRODUCT, url="https://other.example/products/different", offers=_OFFER),
        dict(_PRODUCT, offers=[other, _OFFER]),
    ]}
    assert scoped(script("application/ld+json", data)) == [{"kind": "percent_off", "percent_bps": 1500}]
    exact = dict(_PRODUCT, offers=dict(_OFFER, url=_URL + "?variant=SKU-01"))
    assert scoped(script("application/ld+json", exact)) == [{"kind": "percent_off", "percent_bps": 1500}]
    # Two ostensibly matching offers, even in separate scripts, are ambiguous.
    other_script = script("application/ld+json", dict(_PRODUCT, offers=dict(_OFFER, description="60% off")))
    assert scoped(script("application/ld+json", exact) + other_script + "<p>Buy one get one free</p>") == [
        {"kind": "bogo", "minimum_quantity": 1}]


@pytest.mark.parametrize("product", [
    dict(_PRODUCT, url="https://elsewhere.example/products/blush"),
    dict(_PRODUCT, url=_URL + "-other"),
    dict(_PRODUCT, sku="SKU-02"),
    dict(_PRODUCT, **{"@context": "https://other.example"}),
    dict(_PRODUCT, availability="https://schema.org/Discontinued"),
    dict(_PRODUCT, offers=dict(_OFFER, sku="sku-01")),
    dict(_PRODUCT, offers=dict(_OFFER, availability="https://schema.org/OutOfStock")),
    dict(_PRODUCT, offers=dict(_OFFER, url=_URL + "?variant=SKU-02")),
    dict(_PRODUCT, offers=dict(_OFFER, url=_URL + "?variant=SKU-01&variant=SKU-02")),
    dict(_PRODUCT, offers=dict(_OFFER, priceCurrency="CAD")),
    dict(_PRODUCT, offers=dict(_OFFER, eligibleRegion="CA")),
    dict(_PRODUCT, offers=dict(_OFFER, availabilityEnds="2021-04-04")),
    dict(_PRODUCT, offers=dict(_OFFER, **{"@id": _URL + "-elsewhere#offer"})),
    dict(_PRODUCT, offers=[_OFFER, _OFFER]),
    dict(_PRODUCT, offers=[dict(_OFFER, sku="SKU-02"),
                           {"@type": "Offer", "priceCurrency": "USD", "description": "40% off"}]),
    dict(_PRODUCT, offers=dict(_OFFER, validFrom="2030-01-01")),
    {"@type": "Product", "offers": {"@type": "Offer", "priceCurrency": "USD", "description": "40% off"}},
])
def test_foreign_ambiguous_inactive_and_unbound_jsonld_suppressed(product):
    assert scoped(script("application/ld+json", product)) == []


def test_invalid_json_and_foreign_private_promotion_are_ignored():
    doc = script("application/ld+json", _PRODUCT)
    assert scoped(doc.replace('"sku":', '"price": NaN, "sku":')) == []
    assert scoped(doc.replace('"sku":', '"sku": "SKU-02", "sku":')) == []
    item = {"active": True, "currency": "USD", "market": "US", "headline": "40% off"}
    data = {"promotions": [dict(item, variant_id="SKU-02"), dict(item, url=_URL + "-other"),
                           dict(item, productUrl=_URL + "-other"), dict(item, requiresCode=True)]}
    assert scoped(script("application/json", data)) == []


@pytest.mark.parametrize("marker", [
    'aria-hidden="TRUE"', 'aria-hidden=" True "', 'class="sr-only"', 'id="product-recommendations"',
    'class="related-items"', 'class="cross-sell"', 'style="display: NONE !important"', 'hidden',
])
def test_hidden_and_related_cards_are_ignored_including_their_jsonld(marker):
    page = f'<div {marker}><p>Free shipping</p>' + script("application/ld+json", _PRODUCT) + '</div>'
    assert scoped(page + "<p>Buy one get one free</p>") == [{"kind": "bogo", "minimum_quantity": 1}]


def test_conflicting_shipping_thresholds_are_never_selected_by_document_order():
    inclusive = "<p>Free shipping on $59+</p>"
    exclusive = "<p>Free shipping over $59</p>"
    unknown = {"kind": "free_shipping", "threshold_minor": 5900, "boundary": "unknown"}
    for page in (inclusive + exclusive, exclusive + inclusive):
        assert scoped(page) == [unknown]
    assert normalize_shipping([dict(unknown, boundary="inclusive"), dict(unknown, boundary="exclusive")]) == [unknown]
    for conflict in ("Free shipping on $89+", "Free shipping", "Free shipping for members over $30"):
        assert scoped(inclusive + f"<p>{conflict}</p><p>Get 10% off</p>") == [
            {"kind": "percent_off", "percent_bps": 1000}]
    # The 8-offer display bound must not hide contradictory eligibility.
    many = "".join(f"<p>{n}% off</p>" for n in range(1, 9))
    assert scoped(inclusive + many + exclusive)[0] == unknown


PRICED = "<p>Free shipping on orders over $60</p><p>Save $20 on orders over $100</p><p>$4 off shipping</p><p>Spend $55, get 15% off</p>"
STATES = {
    "meta": '<meta property="og:price:currency" content="%s">', "microdata": '<meta itemprop="priceCurrency" content="%s">',
    "shopify": '<script>Shopify.currency = {"active":"%s","rate":"1.0"};</script>',
    "json_ld": '<script type="application/ld+json">{"@type":"Product","offers":{"priceCurrency":"%s"}}</script>',
}


@pytest.mark.parametrize("form", STATES)
@pytest.mark.parametrize("other", ["SGD", "AUD", "CAD"])
def test_a_page_in_another_currency_passes_on_no_amount(form, other):
    percent = {"kind": "percent_off", "percent_bps": 1000}
    page, rest = STATES[form], PRICED + "<p>10% off</p>"
    assert extract(page % other + rest, "USD", "US") == [percent]
    assert extract((page % other + rest).encode(), "USD", "US") == [percent]
    ours = extract(page % "USD" + rest, "USD", "US")
    assert len(ours) == 5 and percent in ours and ours == extract(rest, "USD", "US")


def test_disagreeing_statements_drop_amounts_and_an_unreadable_one_does_not():
    ours, other = STATES["meta"] % "USD", STATES["json_ld"] % "SGD"
    assert extract(ours + other + PRICED, "USD", "US") == extract(other + ours + PRICED, "USD", "US") == []
    unreadable = '<span itemprop="priceCurrency">$</span>'
    assert extract(unreadable + PRICED, "USD", "US") == extract(PRICED, "USD", "US") != []


def test_a_structured_shipping_threshold_needs_the_page_to_agree_too():
    page = script("application/ld+json", {"@type": "Product", "offers": {
        "@type": "Offer", "priceCurrency": "USD", "shippingDetails": {
            "@type": "OfferShippingDetails", "shippingDestination": {"addressCountry": "US"},
            "shippingRate": {"value": 0, "currency": "USD"}, "freeShippingThreshold": {"value": 50, "currency": "USD"}}}})
    assert [o["threshold_minor"] for o in extract(page, "USD", "US")] == [5000]
    assert extract(STATES["shopify"] % "SGD" + page, "USD", "US") == []


@pytest.mark.parametrize("rate,kept", [("1.0", True), ("1", True), ("1.000", True), ("0.74", False), ("1.35", False), ("10.0", False), ("100", False)])
def test_converted_prices_leave_a_typed_banner_in_the_stores_own_currency(rate, kept):
    page = '<script>Shopify.currency = {"active":"USD","rate":"%s"};</script>' % rate
    assert extract(page + PRICED, "USD", "US") == (extract(PRICED, "USD", "US") if kept else [])


@pytest.mark.parametrize("currency,market,mark", [("CAD", "CA", "CA$"), ("AUD", "AU", "A$"), ("SGD", "SG", "S$")])
def test_a_purchase_in_another_currency_is_held_to_the_same_rule(currency, market, mark):
    line = f"<p>Free shipping on orders over {mark}60</p>"
    assert extract(STATES["meta"] % "USD" + line, currency, market) == []
    assert len(extract(STATES["meta"] % currency + line, currency, market)) == 1


@pytest.mark.parametrize("line", ["$4 off shipping", "Free shipping on orders over $60"])
def test_one_amount_of_either_kind_is_enough_wherever_the_page_states_its_currency(line):
    late = f"<p>{line}</p>" + "<i></i>" * 4000 + STATES["microdata"] % "SGD"
    assert extract(f"<p>{line}</p>", "USD", "US") and extract(late, "USD", "US") == []
    assert extract(f"<meta property=og:price:currency content=SGD/><p>{line}</p>", "USD", "US") == []

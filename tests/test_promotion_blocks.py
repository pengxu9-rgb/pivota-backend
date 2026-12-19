"""Small, offline regressions for product pages serving several kinds of copy at once."""
import json

import pytest

from services.payment_orchestration.promotion_hints import extract

URL = "https://shop.example/products/brush"


def scoped(html):
    return extract(html, "USD", "US", product_url=URL, variant_id="SKU-01")


@pytest.mark.parametrize("attribute", [
    'class="signup__success hide"', 'class="visual visually-hidden"', 'class="d-none"',
    'class="tw-hidden md:tw-block"', 'class="related-products"', 'class="product-card"',
    'class="newsletter"', 'class="coupon-menu"', 'role="menuitem"', 'role="navigation"',
    'class="mini-cart"', 'class="recommendation"', 'data-sku="other"', 'data-product-id="other"',
    'data-variant-id="OTHER"', 'data-product-url="https://shop.example/products/other"',
    'data-active="false"', 'class="price"',
    'style="opacity: 0;"', 'data-locale="en-ca"', 'data-requires-code="true"',
    'data-message-ends-at="2001-01-01T00:00:00-07:00"', 'data-starts-at="2999-01-01T00:00:00+00:00"',
    'data-ends-at="invalid"', 'data-start-date="2022-12-01"', 'hidden', 'inert',
])
def test_irrelevant_or_inactive_ancestors_cannot_announce_promotions(attribute):
    assert scoped(f'<div {attribute}><div><p>20% off</p></div></div>') == []


def test_no_hint_from_a_signup_confirmation_or_existing_price_adjustments():
    page = """
        <form action="/register"><p>Save 15% on your first order with code EXAMPLE</p></form>
        <div class="price"><span class="price--non-sale">$15.99</span>
          <div><span class="percent_saving">Save 21%</span></div>
          <div class="price-section price-section--saving"><span>$3.50</span> <span>Off</span></div>
        </div>
        <div><p>Save 19%</p></div>
        <div><p>25% off</p><p>$5 off</p></div>
        <div><p>Regular price $10</p><p>20% off</p></div>
    """
    assert scoped(page) == []


def test_keep_independent_promotions_and_each_distinct_tier():
    page = """
        <div class="overflow-hidden"><p>Free Shipping On <b>$59+</b></p></div>
        <div><p>Buy 4, Get 10% Off</p><p>Buy 6, Get 15% Off</p></div>
        <div class="tw-block md:tw-hidden"><p>Free Shipping On $59+</p></div>
        <div><p>$5 off $30</p></div>
    """
    assert scoped(page) == [
        {"kind": "free_shipping", "threshold_minor": 5900, "boundary": "inclusive"},
        {"kind": "quantity", "minimum_quantity": 4, "percent_bps": 1000},
        {"kind": "quantity", "minimum_quantity": 6, "percent_bps": 1500},
        {"kind": "amount_off", "amount_minor": 500, "threshold_minor": 3000, "boundary": "unknown"},
    ]


@pytest.mark.parametrize("fragment", [
    "<p>20% off</p><p>with code DEMO</p>",
    "<p>Members only</p><p>20% off</p>",
    "<p>20% off<br/>Excludes full-price items</p>",
    "<p>20% off</p><p>With Visa only</p>",
    "<p>20% off</p><p>Sign up for SMS</p>",
    "<p>20% off</p><p>Through Dec 15 only</p>",
    "<p>20% off</p><p>See terms and exclusions</p>",
    "<p>20% off</p><p>Cannot be combined with other offers</p>",
    "<div><p>20% off</p><div><p>Code required</p></div></div>",
    "<p>Free shipping over $59</p><p>Continental US only</p>",
    "<p>10% off</p><div>on pickup orders</div>",
    '<a href="/products/other"><p>10% off</p></a>',
    "<form><p>Use code DEMO for 10% off</p></form>",
    "<p>Members get 10% off with store pick up! Code: DEMO</p>",
    "<p>Buy one case, get one free</p><p>Only for one-time orders</p>",
    "<p>Buy 2 get 2 free</p>", "<p>4 for 2</p>", "<p>Buy 1 get 2 50% off</p>",
    "<p>15% off 25 units or more*<br>*Only applicable to the same item.</p>",
    "<p>10% off*</p>", "<p>Free shipping</p>", "<p>Delivery is free</p>",
    "<p>Free shipping over $49+</p><p>Free shipping on orders over $49</p>",
    "<p>Take $15 off $75 with code DEMO</p><p>Take $15 off $75 any purchase with code DEMO through Dec 1</p>",
    "<p>Save 5% on your first subscription order, then 3% on every recurring order.</p>",
])
def test_partial_benefits_or_unrepresentable_terms_are_not_relaxed(fragment):
    assert scoped(fragment) == []


def test_incomplete_markup_in_navigation_and_svg_does_not_hide_a_real_qualified_offer():
    page = """
       <aside class="secondary-nav"><ul><li>Free Shipping<li>Gift with Purchase</ul></aside>
       <svg><use href="#shipping"></svg>
       <div><span>Eligible for <strong>Free Shipping</strong> on Orders <strong>$59+</strong><br>
       <button>Details</button></span></div>
       <p>Members get 10% Off with Store Pick Up! Code: DEMO</p>
    """
    assert scoped(page) == [{"kind": "free_shipping", "threshold_minor": 5900, "boundary": "inclusive"}]


def test_qualified_shipping_uses_only_live_complete_terms():
    page = """
      <h3 data-message-ends-at="2000-12-01T20:55:00-07:00">20% off</h3>
      <h3 data-message-starts-at="2001-01-01T00:00:00Z">Free Standard Shipping w/ $50 order.<a>Shop Now</a></h3>
    """
    assert scoped(page) == [{"kind": "free_shipping", "threshold_minor": 5000, "boundary": "unknown"}]
    assert scoped("<p>Free delivery on orders over $75.00</p>"
                  "<div>Shipping cost $10.00 Spend $75.00 and over for Free Standard Shipping</div>") == [
        {"kind": "free_shipping", "threshold_minor": 7500, "boundary": "unknown"}]


@pytest.mark.parametrize("line,amount,boundary,restrictions", [
    ("Free US Shipping on this product when you order $50 or more of qualifying items. Terms apply. Learn More",
     5000, "inclusive", ["region", "exclusions"]),
    ("Free Shipping on Orders $250+ in the Contiguous U.S.", 25000, "inclusive", ["region"]),
    ("Free Shipping on Orders Over $150 — 48 Contiguous States. Exclusions Apply.",
     15000, "exclusive", ["region", "exclusions"]),
    ("Free Shipping on $99+ Orders Use Code SAMPLE <a>See Details</a>", 9900, "inclusive", ["code"]),
    ("Free Shipping On Domestic (USA) Orders Over $75! Learn More ≫", 7500, "exclusive", ["region"]),
    ("Free ground shipping on orders over $100", 10000, "exclusive", ["exclusions"]),
])
def test_display_markup_preserves_qualifications(line, amount, boundary, restrictions):
    assert scoped(f"<p>{line}</p>") == [
        {"kind": "free_shipping", "threshold_minor": amount, "boundary": boundary, "restrictions": restrictions}]


def test_market_copy_and_additional_shipping_evidence_can_only_narrow_scope():
    shipping = "<p>Free shipping on orders $50+</p>"
    domestic = "<p>Free U.S. shipping on orders $50+</p>"
    for page in (shipping + domestic, domestic + shipping):
        assert scoped(page + '<div data-locale="en-CA"><p>Free shipping on orders $40+</p></div>') == [
            {"kind": "free_shipping", "threshold_minor": 5000, "boundary": "inclusive", "restrictions": ["region"]}]
        assert scoped(page + "<p>Free shipping for members on orders $50+</p>") == []


def test_subscription_rate_and_category_savings_do_not_become_price_changes():
    assert scoped("<p>Save 5% on your first subscription order, then 5% on every recurring order. "
                  "Enjoy free shipping and cancel anytime!</p>") == [
        {"kind": "percent_off", "percent_bps": 500, "restrictions": ["subscription"]}]
    assert scoped("<p>Holiday Sale Up to 60% off select styles. Shop Men Shop Women</p>") == [
        {"kind": "percent_off", "percent_bps": 6000, "restrictions": ["exclusions", "limited_time", "up_to"]}]


def test_restricted_category_requires_corroborating_product_noun_and_never_leaks_a_code():
    line = "<p>Buy 2 get 1 free all stickers with code DEMO at checkout</p>"
    assert scoped("<h1>Blue Sticker</h1>" + line) == [
        {"kind": "bogo", "minimum_quantity": 2, "restrictions": ["code", "exclusions"]}]
    assert scoped("<h1>Blue Sticker Album</h1>" + line) == []
    assert scoped('<meta property="og:title" content="Blue Sticker"><h1>Red Gift Card</h1>' + line) == []
    assert scoped(line) == []
    assert scoped("<h1>Blue Magnet</h1><p>Free shipping worldwide for stickers and magnets!</p>") == [
        {"kind": "free_shipping", "restrictions": ["exclusions"]}]


def test_price_breaks_must_form_a_complete_monotone_table_and_never_be_savings():
    page = """
       <table class="pricing">
         <tr><th>Price break</th><th>Unit price (US$)</th></tr>
         <tr><td>1</td><td>4.95</td></tr><tr><td>5</td><td>4.55</td></tr><tr><td>25</td><td>4.19</td></tr>
       </table>"""
    assert scoped(page) == [{"kind": "quantity", "minimum_quantity": n} for n in (5, 25)]
    for bad in (page.replace("4.19", "5.25"), page.replace(">25<", ">3<"), page.replace("US$", "CA$"),
                page.replace("pricing", "other"), page.replace("4.19", "4.19 for members")):
        assert scoped(bad) == []
    assert scoped('<ul class="prices-tier items"><li>$4.99 | 25+ units</li><li>$4.73 | 100+ units</li></ul>') == [
        {"kind": "quantity", "minimum_quantity": n} for n in (25, 100)]


def test_private_promotion_records_require_positive_binding_and_fully_supported_terms():
    def script(**fields):
        record = {"active": True, "market": "US", "currency": "USD", "headline": "15% off", **fields}
        return '<script type="application/json">' + json.dumps({"promotions": [record]}) + "</script>"

    assert scoped(script(sku="SKU-01")) == [{"kind": "percent_off", "percent_bps": 1500}]
    assert scoped(script()) == []
    assert scoped(script(sku="SKU-01", product_id="OTHER")) == []
    assert scoped(script(sku="SKU-01", terms="members only")) == []


def test_read_limit_cannot_hide_contradictions_or_qualifications():
    assert scoped("<p>Free shipping over $50</p>" + "<p>content</p>" * 1500 + "<p>Free shipping over $60</p>") == []
    assert scoped("<p>20% off</p><p>Terms and conditions " + "x" * 401 + "</p>") == []

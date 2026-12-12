"""Saved-card review binding, offline. No buyer or provider credentials."""

from dataclasses import FrozenInstanceError, fields, replace

import pytest

from services.payment_orchestration.saved_card_review import ReviewFacts, check_review, review_digest


KEY = b"k" * 32
QUOTE = ReviewFacts(
    agent_id="shopping",
    buyer_ref="usr_example",
    purchase_id="pur_example",
    merchant="store.example",
    offer_id="offer_01",
    sku="SKU-42",
    card_handle="card_A",
    shipping_ref="destination_v1",
    quote_id="quote_1",
    currency="USD",
    product_name="Café mug",
    variant_title="Blue / 12 oz",
    network="Visa",
    last4="0024",
    ship_to="San Francisco, CA",
    price_source="merchant_quote",
    provider="evonet",
    quantity=2,
    unit_minor=2015,
    shipping_minor=500,
    tax_minor=300,
    total_minor=4830,
    expires_at=1_800_000_000,
)
NOW = QUOTE.expires_at - 1


def check(facts, **kwargs):
    kwargs.setdefault("expected_digest", review_digest(QUOTE, secret=KEY))
    kwargs.setdefault("secret", KEY)
    kwargs.setdefault("now", NOW)
    return check_review(facts, **kwargs)


def test_unchanged_and_before_deadline_only():
    assert check(replace(QUOTE)) == "match"
    assert check(QUOTE, now=QUOTE.expires_at) == "expired"
    assert check(QUOTE, now=QUOTE.expires_at + 1) == "expired"
    assert check(QUOTE, secret=b"z" * 32) == "changed"
    assert QUOTE.ship_to not in repr(QUOTE)
    with pytest.raises(FrozenInstanceError):
        QUOTE.card_handle = "card_B"


@pytest.mark.parametrize("field", fields(ReviewFacts), ids=lambda field: field.name)
def test_no_field_can_be_replaced(field):
    value = getattr(QUOTE, field.name)
    other = {
        "merchant": "other.example",
        "network": "Mastercard",
        "last4": "4321",
        "currency": "CAD",
        "price_source": "allowance_v1",
    }.get(field.name, value + (1 if type(value) is int else "x"))
    assert check(replace(QUOTE, **{field.name: other})) == "changed"
    assert check(replace(QUOTE, **{field.name: None})) == "changed"


@pytest.mark.parametrize("changes", [
    {"quantity": 1, "unit_minor": 4030},
    {"shipping_minor": 0, "tax_minor": 800},
    {"unit_minor": 2016, "total_minor": 4832},
    {"card_handle": "card_B"},  # A different saved card with identical display digits.
    {"card_handle": "012345678901234567890123"},  # A 24-digit hex ledger handle.
    {"merchant": "store.example.org"},
    {"shipping_ref": "destination_v2"},
    {"expires_at": QUOTE.expires_at + 1},
])
def test_valid_substitutions_remain_distinguishable(changes):
    other = replace(QUOTE, **changes)
    assert check(other, expected_digest=review_digest(other, secret=KEY)) == "match"
    assert check(other) == "changed"


@pytest.mark.parametrize("changes", [
    {"price_source": "ceiling"}, {"price_source": "estimate"}, {"price_source": "allowance_v1"},
    {"currency": "usd"}, {"currency": "EUR"}, {"provider": "other"}, {"network": "Other"},
    {"last4": "００２４"}, {"last4": "123"}, {"last4": "12345"}, {"last4": 1234},
    {"card_handle": "0024"}, {"card_handle": "1234-5678-9012-3456"},
    {"merchant": "https://shop.example"}, {"merchant": "127.0.0.1"}, {"merchant": "user@store.example"},
    {"merchant": "store..example"}, {"merchant": "store.example/checkout"}, {"merchant": "A.example"},
    {"merchant": "a" * 64 + ".example"}, {"offer_id": ""}, {"buyer_ref": "ref\n"},
    {"quote_id": "x" * 193}, {"agent_id": ["a"]}, {"purchase_id": " pur_1"},
    {"ship_to": " "}, {"product_name": "x" * 257}, {"variant_title": "\u202eABC"}, {"sku": "\ud800"},
    {"quantity": True, "unit_minor": 4030}, {"quantity": 2.0},
    {"quantity": 0, "total_minor": 800}, {"unit_minor": 0, "total_minor": 800},
    {"tax_minor": -1, "total_minor": 4529}, {"shipping_minor": -1, "total_minor": 4329},
    {"unit_minor": "2015"}, {"total_minor": 4829}, {"total_minor": float("nan")},
    {"unit_minor": 2**52, "total_minor": 2**53 + 800}, {"expires_at": 0}, {"expires_at": 2**53},
])
def test_reject_invalid_snapshots_even_at_issuance(changes):
    bad = replace(QUOTE, **changes)
    with pytest.raises(ValueError, match="^invalid review facts$"):
        review_digest(bad, secret=KEY)
    assert check(bad) == "changed"


@pytest.mark.parametrize("secret", [None, b"", KEY[:31], "k" * 32, bytearray(KEY)])
def test_reject_misconfigured_secret(secret):
    with pytest.raises(ValueError, match="^invalid review secret$"):
        review_digest(QUOTE, secret=secret)
    assert check(QUOTE, secret=secret) == "changed"


@pytest.mark.parametrize("digest", [None, {}, b"x" * 64, "", "a" * 64, "f" * 65, "ß" * 64])
def test_reject_malformed_or_wrong_digest(digest):
    assert check(QUOTE, expected_digest=digest) == "changed"


@pytest.mark.parametrize("now", [None, True, -1, "1", float("nan"), 2**53])
def test_reject_invalid_clock(now):
    assert check(QUOTE, now=now) == "changed"

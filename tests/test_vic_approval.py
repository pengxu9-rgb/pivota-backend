"""Synthetic internal attestations only, using independent ephemeral keys."""

from dataclasses import replace
import hashlib

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from services.payment_orchestration import vic_approval as evidence
from services.payment_orchestration.vic_approval import Approval, approval_message, quote_message, verify_approval
from services.payment_orchestration.vic_review_binding import ReviewBinding


BINDING = ReviewBinding(
    agent_id="psa", owner_hash="1" * 64, purchase_id="pp_" + "a" * 24, rail_purchase_id="ap_" + "b" * 24,
    review_id="scr_" + "c" * 32, card_fingerprint="2" * 64, merchant="brand.example", offer_digest="3" * 64,
    facts_digest="4" * 64, currency="USD", total_minor=4500, expires_at=130, quote_id="q_1", decided_at=95,
)
APPROVAL = Approval("create", "vau_" + "1" * 32, 5000, 900, 99, 110, b"", b"")


def _public(key):
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()


@pytest.fixture
def vic_keys(monkeypatch):
    keys = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    for var, key in zip((evidence.BUYER_KEY_ENV, evidence.QUOTE_KEY_ENV), keys):
        monkeypatch.setenv(var, _public(key))
    return keys


def sign(binding, approval, buyer, quote):
    return replace(approval, buyer_signature=buyer.sign(approval_message(binding, approval)),
                   quote_signature=quote.sign(quote_message(binding, approval)))


def _refused(binding, approval, now=100):
    with pytest.raises(ValueError, match="^invalid VIC approval$"):
        verify_approval(binding, approval, now=now)


@pytest.mark.parametrize("operation", ["create", "draw"])
def test_exact_dual_signed_approval(vic_keys, operation):
    a = sign(BINDING, replace(APPROVAL, operation=operation), *vic_keys)
    digest = verify_approval(BINDING, a, now=100)
    assert digest == hashlib.sha256(approval_message(BINDING, a)).hexdigest()
    assert digest == verify_approval(BINDING, a, now=109)
    assert "vau_" not in repr(a)
    assert "buyer_signature" not in repr(a)
    assert approval_message(BINDING, a) != quote_message(BINDING, a)


@pytest.mark.parametrize("field,value", [
    ("agent_id", "second"), ("owner_hash", "e" * 64), ("purchase_id", "pp_" + "d" * 24),
    ("rail_purchase_id", "ap_" + "c" * 24), ("review_id", "scr_" + "d" * 32),
    ("card_fingerprint", "e" * 64), ("merchant", "other.example"), ("offer_digest", "e" * 64),
    ("facts_digest", "f" * 64), ("total_minor", 4499), ("expires_at", 131), ("quote_id", "q_2"),
    ("decided_at", 96),
])
def test_both_signatures_bind_the_review_independently(vic_keys, field, value):
    a = sign(BINDING, APPROVAL, *vic_keys)
    other = replace(BINDING, **{field: value})
    fresh = sign(other, APPROVAL, *vic_keys)
    _refused(other, replace(fresh, buyer_signature=a.buyer_signature))
    _refused(other, replace(fresh, quote_signature=a.quote_signature))


@pytest.mark.parametrize("field,value", [
    ("operation", "draw"), ("authorization_id", "vau_" + "3" * 32), ("limit_minor", 5001),
    ("expires_at", 901), ("approved_at", 100), ("quote_expires_at", 111),
])
def test_buyer_scope_cannot_be_widened_or_repurposed(vic_keys, field, value):
    a = sign(BINDING, APPROVAL, *vic_keys)
    _refused(BINDING, replace(a, **{field: value}))


@pytest.mark.parametrize("review,grant", [
    ({"currency": "CAD"}, {}), ({"merchant": "*.example"}, {}), ({"merchant": "store:443"}, {}),
    ({"purchase_id": "unscoped"}, {}), ({"quote_id": ""}, {}), ({"total_minor": True}, {}),
    ({"total_minor": 4500.0}, {}), ({"total_minor": 0}, {}), ({"total_minor": 5001}, {}),
    ({"expires_at": 100}, {}), ({"decided_at": 100}, {}), ({"card_fingerprint": "4242"}, {}),
    ({}, {"operation": "revoke"}), ({}, {"limit_minor": 2**53}), ({}, {"limit_minor": 5000.0}),
    ({}, {"expires_at": 100}), ({}, {"quote_expires_at": 100}), ({}, {"approved_at": 101}),
    ({}, {"approved_at": 94}), ({}, {"quote_expires_at": True}), ({}, {"authorization_id": ""}),
])
def test_signatures_do_not_override_ineligible_scope_or_expiry(vic_keys, review, grant):
    binding = replace(BINDING, **review)
    _refused(binding, sign(binding, replace(APPROVAL, **grant), *vic_keys))


def test_both_distinct_trusted_keys_are_required(vic_keys, monkeypatch):
    buyer, quote = vic_keys
    a = sign(BINDING, APPROVAL, buyer, quote)
    _refused(BINDING, a, now=110)
    _refused(BINDING, a, now=True)
    _refused(BINDING, a, now=100.0)
    _refused(BINDING, sign(BINDING, APPROVAL, quote, buyer))
    _refused(BINDING, replace(a, buyer_signature=b""))
    _refused(BINDING, replace(a, quote_signature=bytearray(a.quote_signature)))
    _refused(BINDING, replace(a, quote_signature=a.buyer_signature))
    monkeypatch.delenv(evidence.QUOTE_KEY_ENV)
    _refused(BINDING, a)
    monkeypatch.setenv(evidence.QUOTE_KEY_ENV, _public(buyer))
    _refused(BINDING, sign(BINDING, APPROVAL, buyer, buyer))


@pytest.mark.parametrize("y", [0, 1, evidence._Y8, evidence._P - evidence._Y8, evidence._P - 1, evidence._P])
@pytest.mark.parametrize("sign_bit", [0, 1])
def test_noncanonical_and_small_order_keys_are_refused(y, sign_bit):
    with pytest.raises(ValueError, match="^invalid VIC approval$"):
        evidence._key((y | (sign_bit << 255)).to_bytes(32, "little").hex())

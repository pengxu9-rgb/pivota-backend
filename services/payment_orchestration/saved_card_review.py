"""Detect changes to a saved-card review using trusted, server-side facts.

The caller must separately authenticate the buyer, source a fresh merchant
quote and consume the review once. A matching digest establishes only that
the reviewed facts are unchanged. It grants no authority to charge or mint.
"""

from __future__ import annotations

import hmac
import json
import re
from dataclasses import dataclass, fields
from typing import Literal


@dataclass(frozen=True, slots=True, repr=False)
class ReviewFacts:
    """One merchant quote for one item. All amounts are integer USD cents.

    shipping_ref must identify a version of the destination. card_handle is
    an opaque, purchase-scoped reference. The last four are display only.
    """

    agent_id: str
    buyer_ref: str
    purchase_id: str
    merchant: str
    offer_id: str
    sku: str
    card_handle: str
    shipping_ref: str
    quote_id: str
    currency: str
    product_name: str
    variant_title: str
    network: str
    last4: str
    ship_to: str
    price_source: str
    provider: str
    quantity: int
    unit_minor: int
    shipping_minor: int
    tax_minor: int
    total_minor: int
    expires_at: int


_DOMAIN = b"pivota.saved-card-review.v1\0"
_MAX_SAFE_INTEGER = (1 << 53) - 1  # Integer precision across a JSON browser handoff.
_REFERENCE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,191}")
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def _merchant(host: str) -> bool:
    labels = host.split(".")
    return (
        len(host) <= 253
        and len(labels) >= 2
        and labels[-1].isalpha()
        and all(_LABEL.fullmatch(label) for label in labels)
    )


def _card_reference(handle: str) -> bool:
    # The ledger's 24-character hex HMAC may happen to contain only digits.
    # A numeric string of display digits or a card number is never a handle.
    return bool(re.fullmatch(r"[0-9a-f]{24}", handle) or re.search(r"[a-zA-Z]", handle))


def _valid(f: ReviewFacts) -> bool:
    refs = (f.agent_id, f.buyer_ref, f.purchase_id, f.offer_id, f.card_handle, f.shipping_ref, f.quote_id)
    if any(type(ref) is not str or not _REFERENCE.fullmatch(ref) for ref in refs):
        return False
    text = (f.merchant, f.sku, f.product_name, f.variant_title, f.ship_to,
            f.currency, f.network, f.last4, f.price_source, f.provider)
    if any(type(s) is not str or not 1 <= len(s) <= 256 or s != s.strip() or not s.isprintable() for s in text):
        return False
    numbers = (f.quantity, f.unit_minor, f.shipping_minor, f.tax_minor, f.total_minor, f.expires_at)
    if any(type(n) is not int or not 0 <= n <= _MAX_SAFE_INTEGER for n in numbers):
        return False
    return (
        f.provider == "evonet"
        and f.price_source == "merchant_quote"
        and f.currency == "USD"
        and f.network in ("Visa", "Mastercard")
        and _merchant(f.merchant)
        and re.fullmatch(r"[0-9]{4}", f.last4) is not None
        and _card_reference(f.card_handle)
        and f.quantity > 0
        and f.unit_minor > 0
        and f.expires_at > 0
        and f.total_minor == f.quantity * f.unit_minor + f.shipping_minor + f.tax_minor
    )


def review_digest(facts: ReviewFacts, *, secret: bytes) -> str:
    """Return the server-only HMAC. Never put this value in a client response."""
    if type(secret) is not bytes or len(secret) < 32:
        raise ValueError("invalid review secret")
    if type(facts) is not ReviewFacts or not _valid(facts):
        raise ValueError("invalid review facts")
    record = {field.name: getattr(facts, field.name) for field in fields(ReviewFacts)}
    payload = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    return hmac.digest(secret, _DOMAIN + payload, "sha256").hex()


def check_review(
    facts: ReviewFacts, *, secret: bytes, expected_digest: str, now: int
) -> Literal["match", "expired", "changed"]:
    """Compare fresh facts with a stored digest at Unix time in seconds."""
    if type(now) is not int or not 0 <= now <= _MAX_SAFE_INTEGER:
        return "changed"
    if type(expected_digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", expected_digest):
        return "changed"
    try:
        current = review_digest(facts, secret=secret)
    except ValueError:
        return "changed"
    if not hmac.compare_digest(current, expected_digest):
        return "changed"
    return "expired" if now >= facts.expires_at else "match"

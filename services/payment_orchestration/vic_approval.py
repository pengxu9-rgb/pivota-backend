"""Verify two independent internal attestations for reusable Visa reviews.

The first-party signer attests an explicit buyer choice for this allowance
and order. The quote signer attests a current exact merchant total that can
be enforced at checkout. These are Pivota's internal requirements only.
Neither signature is a network mandate, a passkey, a provider response or
an Evonet wire format. This module has no signing keys or production issuer.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass
from typing import Literal

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from services.payment_orchestration.vic_provider import _match, _merchant, _positive
from services.payment_orchestration.vic_review_binding import ReviewBinding

BUYER_KEY_ENV = "AGENPAS_VIC_APPROVAL_PUBLIC_KEY"
QUOTE_KEY_ENV = "AGENPAS_VIC_QUOTE_PUBLIC_KEY"
_REFUSED = "invalid VIC approval"


@dataclass(frozen=True, slots=True, repr=False)
class Approval:
    """An explicit cumulative limit in minor units, inclusive of the first order.

    Times are UTC Unix seconds. On a draw, the limit and expiry must also
    match the stored grant. The caller must reserve and enforce them atomically.
    """

    operation: Literal["create", "draw"]
    authorization_id: str
    limit_minor: int
    expires_at: int
    approved_at: int
    quote_expires_at: int
    buyer_signature: bytes
    quote_signature: bytes


def _encoded(fields: dict) -> bytes:
    return json.dumps(fields, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def quote_message(binding: ReviewBinding, approval: Approval) -> bytes:
    """The trusted quote service must attest actual commit-time enforcement."""
    return b"pivota.vic.enforced-merchant-total.v1\0" + _encoded({
        "review": asdict(binding), "quote_expires_at": approval.quote_expires_at,
        "exact_total_enforced_at_checkout": True,
    })


def approval_message(binding: ReviewBinding, approval: Approval) -> bytes:
    """Bind the exact merchant quote and selected card to the buyer's decision."""
    return b"pivota.vic.reusable-approval.v1\0" + _encoded({
        "quote_digest": hashlib.sha256(quote_message(binding, approval)).hexdigest(),
        "operation": approval.operation, "authorization_id": approval.authorization_id,
        "cumulative_limit_including_first_order_minor": approval.limit_minor,
        "grant_expires_at": approval.expires_at, "approved_at": approval.approved_at,
    })


# Ed25519 encodes the y coordinate little-endian with the x sign in bit 255.
# Reject noncanonical and small-order configured keys before library verification.
# The two order-8 y coordinates are negatives modulo p. See libsodium 1.0.18,
# crypto_core/ed25519/ref10/ed25519_ref10.c, ge25519_has_small_order.
_P = (1 << 255) - 19
_Y8 = 2707385501144840649318225287225658788936804267575313519463743609750303402022


def _key(raw: str) -> Ed25519PublicKey:
    if not _match(r"[0-9a-f]{64}", raw):
        raise ValueError(_REFUSED)
    encoded = bytes.fromhex(raw)
    y = int.from_bytes(encoded, "little") & ((1 << 255) - 1)
    if not 1 < y < _P - 1 or y in (_Y8, _P - _Y8):
        raise ValueError(_REFUSED)
    return Ed25519PublicKey.from_public_bytes(encoded)


def verify_approval(binding: ReviewBinding, approval: Approval, *, now: int) -> str:
    """Return the buyer decision digest. Fail closed before any reservation."""
    if (type(binding) is not ReviewBinding or type(approval) is not Approval
            or type(approval.operation) is not str or approval.operation not in ("create", "draw")
            or not _match(r"vau_[a-f0-9]{32}", approval.authorization_id)
            or not _match(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}", binding.agent_id)
            or not _match(r"pp_[a-f0-9]{24}", binding.purchase_id)
            or not _match(r"ap_[a-f0-9]{24}", binding.rail_purchase_id)
            or not _match(r"scr_[a-f0-9]{32}", binding.review_id)
            or not _match(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,191}", binding.quote_id)
            or not all(_match(r"[a-f0-9]{64}", ref) for ref in (
                binding.owner_hash, binding.card_fingerprint, binding.offer_digest, binding.facts_digest))
            or not _merchant(binding.merchant) or type(binding.currency) is not str or binding.currency != "USD"
            or not all(_positive(n) for n in (
                now, binding.total_minor, binding.decided_at, binding.expires_at, approval.limit_minor,
                approval.approved_at, approval.expires_at, approval.quote_expires_at))
            or binding.total_minor > approval.limit_minor
            or not binding.decided_at <= approval.approved_at <= now < min(
                binding.expires_at, approval.expires_at, approval.quote_expires_at)
            or not all(type(s) is bytes and len(s) == 64 for s in (
                approval.buyer_signature, approval.quote_signature))):
        raise ValueError(_REFUSED)
    buyer, quote = os.getenv(BUYER_KEY_ENV, ""), os.getenv(QUOTE_KEY_ENV, "")
    if buyer == quote:
        raise ValueError(_REFUSED)
    message = approval_message(binding, approval)
    try:
        _key(buyer).verify(approval.buyer_signature, message)
        _key(quote).verify(approval.quote_signature, quote_message(binding, approval))
    except (ValueError, InvalidSignature, UnsupportedAlgorithm):
        raise ValueError(_REFUSED) from None
    return hashlib.sha256(message).hexdigest()

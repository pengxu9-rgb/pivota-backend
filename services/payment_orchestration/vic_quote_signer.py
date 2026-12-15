"""The QUOTE attestation for a reusable Visa approval: Pivota's own statement that the exact merchant total will be
enforced at checkout (vic_approval.quote_message, verified by vic_approval.verify_approval with
AGENPAS_VIC_QUOTE_PUBLIC_KEY). Ed25519, the seed in AGENPAS_VIC_QUOTE_SIGNING_KEY (64 lower-case hex).

It signs only what it has just checked on the rail row itself, never what a caller says:

  HOW CHECKOUT ENFORCES THE TOTAL TODAY (services/payment_orchestration/a2a_rail_worker.py, the checkout step) and
  what a limit purchase adds:
    1. the credential is minted for exactly the amount: a limit draw is for the review's `total_minor`
       (evonet_vic_wire.build: `order_amount_cents`), the scheme holds the token to it;
    2. the relay carries the row's `quoted_total_minor` as the ceiling: the setup's answer (every card and its prose)
       is refused, and the checkout cancelled, when it shows an amount above it or one that cannot be read
       (setup_answer_refused, confirm_card_refused); the result completes only on a verified total within it;
    3. only in USD (no other currency's amounts are measured on the checkout).
  So it signs only when, re-read now: the row is THIS binding's (rail id, parent, agent, owner, merchant), is paid from
  a limit (payment_mode 'limit': the worker relays it through that checkout, never a one-time token or the VIC order
  API), waits in `quoting` with no token, no confirmed card and nothing pending but the worker's own draw, carries the
  MERCHANT's quote (quote_id and the shipping and tax breakdown, never the token path's allowance ceiling or an order
  lock) for exactly `binding.total_minor` in USD, the checkout setup can be built from it with that ceiling, and both
  switches (the checkout relay's and AGENPAS_VIC_CHECKOUT_ENABLED) are on. Anything else: QuoteRefused, nothing signed.

The key must differ from the buyer approval key and every other VIC and rail secret (the same list as
vic_review_binding's card key; that list names this key too). Never logs a key, a signature or a row field.
"""
from __future__ import annotations

import dataclasses
import os
import re
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from db import a2a_rail_ledger as ledger
from db import agent_purchase_ledger as purchases
from services.payment_orchestration import a2a_rail
from services.payment_orchestration import vic_approval
from services.payment_orchestration.vic_approval import Approval, quote_message
from services.payment_orchestration.vic_review_binding import ReviewBinding

SIGNING_KEY_ENV = "AGENPAS_VIC_QUOTE_SIGNING_KEY"
#: A quote is attested for at most this long (the card choice's own wait), and never past the review or the row's wait.
QUOTE_MAX_SECONDS = 1800
#: Secrets this seed must never equal (hex or raw), besides the two VIC public keys.
_OTHER_SECRETS = (
    "AGENPAS_VIC_APPROVAL_SIGNING_KEY", "AGENPAS_VIC_CARD_BINDING_SECRET", "AGENPAS_VIC_JOURNAL_KEY",
    "AGENPAS_VIC_TOKEN_API_KEY", "AGENPAS_INTERNAL_VIC_KEY", "A2A_RAIL_API_KEY", "A2A_RAIL_CONTEXT_SECRET",
    "AGENT_AUTH_INTROSPECT_INTERNAL_KEY", "BUYER_ACTION_TOKEN_SECRET", "AGENT_CHECKOUT_TOKEN_SECRET",
    "CHECKOUT_TOKEN_SECRET", "BUYER_IDENTITY_LINK_LEGACY_SECRET", "JWT_SECRET_KEY",
)


class QuoteRefused(Exception):
    """Nothing was signed. Carries no key, amount or identifier."""


def _require(ok: bool) -> None:
    if not ok:
        raise QuoteRefused


def _signing_key() -> Ed25519PrivateKey:
    seed = os.getenv(SIGNING_KEY_ENV, "")
    _require(re.fullmatch(r"[0-9a-f]{64}", seed) is not None)
    raw = bytes.fromhex(seed)
    others = [os.getenv(name, "").strip() for name in _OTHER_SECRETS]
    _require(not any(o and (o.lower() == seed or o.encode() == raw) for o in others))
    key = Ed25519PrivateKey.from_private_bytes(raw)
    public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    buyer = os.getenv(vic_approval.BUYER_KEY_ENV, "")
    # The verifier's key, exactly as it reads it, must be this seed's (else every approval signed here is refused
    # later), and never the buyer approval key or the seed itself.
    _require(os.getenv(vic_approval.QUOTE_KEY_ENV, "") == public)
    _require(buyer.strip().lower() not in ("", public, seed))
    return key


async def enforced(binding: ReviewBinding, quote_expires_at: int, *, now: int) -> bool:
    """Whether the exact total of `binding` will be enforced at checkout, read from the rail row now (see above)."""
    from services.payment_orchestration import a2a_rail_worker as worker  # the checkout setup is the worker's

    try:
        _require(type(binding) is ReviewBinding and type(quote_expires_at) is int and type(now) is int)
        _require(ledger.vic_checkout_enabled() and a2a_rail.checkout_step_enabled())
        _require(now < quote_expires_at <= min(binding.expires_at, now + QUOTE_MAX_SECONDS))
        parent = await purchases.get_for_owner(binding.purchase_id, binding.agent_id, binding.owner_hash)
        _require(bool(parent) and parent.get("rail") == "a2a" and parent.get("executor") == "rail_managed"
                 and parent.get("rail_purchase_id") == binding.rail_purchase_id)
        row = await ledger.get_purchase_for_owner(binding.rail_purchase_id, binding.agent_id, binding.owner_hash)
        _require(row is not None and ledger.limit_mode(row) and row.get("state") == "quoting")
        _require(row.get("payment_token_id") is None and row.get("card_confirmed_at") is None
                 and row.get("card_new_requested_at") is None and row.get("contact_purged_at") is None)
        _require(row.get("pending_write") in (None, worker.LIMIT_DRAW_ACTION))
        # The merchant's quote, never the token path's allowance ceiling or an order already locked or sent.
        _require(row.get("order_id") is None and row.get("ceiling_source") is None)
        _require(isinstance(row.get("quote_id"), str) and row["quote_id"] == binding.quote_id)
        _require(row.get("shipping_minor") is not None and row.get("tax_minor") is not None)
        total = row.get("quoted_total_minor")
        _require(type(total) is int and total == binding.total_minor > 0)
        _require(str(row.get("currency") or "") == binding.currency == "USD")
        _require(row.get("merchant_domain") == binding.merchant)
        deadline = row.get("buyer_action_expires_at")
        _require(deadline is None or quote_expires_at <= int(deadline.timestamp()))
        setup = worker._checkout_setup(row)
        _require(setup is not None and setup.ceiling_minor == total and setup.currency == "USD")
        return True
    except Exception:  # noqa: BLE001 - any read fault or mismatch is "not enforced"
        return False


async def sign(binding: ReviewBinding, approval: Approval, quote_expires_at: int) -> bytes:
    """The quote signature `vic_approval.verify_approval` checks for `approval` with `quote_expires_at`: 64 bytes.
    Raises QuoteRefused (nothing signed) unless the key is sound and `enforced` holds now."""
    _require(type(binding) is ReviewBinding and type(approval) is Approval and type(quote_expires_at) is int)
    key = _signing_key()
    _require(await enforced(binding, quote_expires_at, now=int(time.time())))
    attested = dataclasses.replace(approval, quote_expires_at=quote_expires_at)
    return key.sign(quote_message(binding, attested))

"""The QUOTE attestation for a reusable Visa approval: Pivota's own statement that the exact merchant total will be
enforced at checkout (vic_approval.quote_message, verified by vic_approval.verify_approval with
AGENPAS_VIC_QUOTE_PUBLIC_KEY).

WHO SIGNS. Pivota's internal signer service, one separate service that holds the private keys in Cloud KMS (the owner's
decision, 2026-12-16). That service is NOT BUILT YET. The backend holds ONLY the public key: no private key, no seed,
no signing code and no signing env name live here. `attestation` checks the rail row (below), asks the service for its
signature over the exact quote message (`_signer_service`, the service's client: until it exists it answers None), and
VERIFIES what comes back with AGENPAS_VIC_QUOTE_PUBLIC_KEY before handing it on. No service, no answer, or an answer
that does not verify: QuoteRefused, nothing attested (dark).

The check runs before the service is asked, on the rail row itself, never on what a caller says:

  HOW CHECKOUT ENFORCES THE TOTAL TODAY (services/payment_orchestration/a2a_rail_worker.py, the checkout step) and
  what a limit purchase adds:
    1. the credential is minted for exactly the amount: a limit draw is for the review's `total_minor`
       (evonet_vic_wire.build: `order_amount_cents`), the scheme holds the token to it;
    2. the relay carries the row's `quoted_total_minor` as the ceiling: the setup's answer (every card and its prose)
       is refused, and the checkout cancelled, when it shows an amount above it or one that cannot be read
       (setup_answer_refused, confirm_card_refused); the result completes only on a verified total within it;
    3. only in USD (no other currency's amounts are measured on the checkout).
  So a signature is asked for only when, re-read now: the row is THIS binding's (rail id, parent, agent, owner,
  merchant), is paid from a limit (payment_mode 'limit': the worker relays it through that checkout, never a one-time
  token or the VIC order API), waits in `quoting` with no token, no confirmed card and nothing pending but the
  worker's own draw, carries the MERCHANT's quote (quote_id and the shipping and tax breakdown, never the token path's
  allowance ceiling or an order lock) for exactly `binding.total_minor` in USD, the checkout setup can be built from
  it with that ceiling, and both switches (the checkout relay's and AGENPAS_VIC_CHECKOUT_ENABLED) are on. Anything
  else: QuoteRefused, nothing asked.

The quote public key must differ from the buyer approval key. Never logs a key, a signature or a row field.
"""
from __future__ import annotations

import dataclasses
import os
import time
from typing import Optional

from db import a2a_rail_ledger as ledger
from db import agent_purchase_ledger as purchases
from services.payment_orchestration import a2a_rail
from services.payment_orchestration import vic_approval
from services.payment_orchestration.vic_approval import Approval, quote_message
from services.payment_orchestration.vic_review_binding import ReviewBinding

#: A quote is attested for at most this long (the card choice's own wait), and never past the review or the row's wait.
QUOTE_MAX_SECONDS = 1800
_SIGNATURE_BYTES = 64


class QuoteRefused(Exception):
    """Nothing was attested. Carries no key, amount or identifier."""


def _require(ok: bool) -> None:
    if not ok:
        raise QuoteRefused


async def _signer_service(message: bytes) -> Optional[bytes]:
    """The internal signer service's client: its Ed25519 signature over `message`, or None. The service (keys in Cloud
    KMS) is not built yet, so there is no signature: every attestation is refused until it is."""
    del message
    return None


def _verified(message: bytes, signature: object) -> bytes:
    """`signature` when it is the quote key's over `message` (AGENPAS_VIC_QUOTE_PUBLIC_KEY, never the buyer key's)."""
    _require(type(signature) is bytes and len(signature) == _SIGNATURE_BYTES)
    public = os.getenv(vic_approval.QUOTE_KEY_ENV, "")
    buyer = os.getenv(vic_approval.BUYER_KEY_ENV, "")
    _require(buyer.strip().lower() not in ("", public.strip().lower()))
    try:
        vic_approval._key(public).verify(signature, message)
    except Exception:  # noqa: BLE001 - a bad key or a bad signature is "not attested"
        raise QuoteRefused from None
    return signature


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


async def attestation(binding: ReviewBinding, approval: Approval, quote_expires_at: int) -> bytes:
    """The quote signature `vic_approval.verify_approval` checks for `approval` with `quote_expires_at`: 64 bytes,
    from the internal signer service and verified here with the quote public key. Raises QuoteRefused (nothing
    attested) unless `enforced` holds now and the service's answer verifies. Signs nothing itself."""
    _require(type(binding) is ReviewBinding and type(approval) is Approval and type(quote_expires_at) is int)
    _require(await enforced(binding, quote_expires_at, now=int(time.time())))
    attested = dataclasses.replace(approval, quote_expires_at=quote_expires_at)
    message = quote_message(binding, attested)
    try:
        signature = await _signer_service(message)
    except Exception:  # noqa: BLE001 - an unreachable service is "not attested"
        raise QuoteRefused from None
    return _verified(message, signature)

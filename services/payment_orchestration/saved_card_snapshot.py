"""Build review evidence from the owner's locked purchase and A2A card wait.

Only the VIC quote path records a quote id and the merchant breakdown today.
The live token path's allowance is never a merchant quote. The deadline is
for reviewing the stored facts only. No provider quote lifetime is available
here, so any future execution must independently verify price and validity.

Never serialize these facts to a client or a log. The buyer-facing projection
must allowlist only the display fields. This module never advances the rail.
"""

from __future__ import annotations

import hmac
import json
import re
from datetime import datetime
from urllib.parse import urlsplit

from db import a2a_rail_ledger as ledger
from services.payment_orchestration import a2a_ship_to
from services.payment_orchestration.saved_card_review import ReviewFacts, review_digest


# Use the full ledger row. Missing columns after a deferred schema heal
# are not proof that a wait is unclaimed and no write or token exists.
_EMPTY = (
    "ceiling_source", "claimed_by", "claimed_at", "pending_write", "pending_write_at",
    "terminal_at", "contact_purged_at", "refusal_reason", "payment_token_id",
    "buyer_action_kind", "buyer_action_url", "order_id", "merchant_order_id",
    "merchant_order_status_url", "final_total_minor", "checkout_task_id", "checkout_lookups",
    "card_confirmed_at", "card_new_requested_at", "card_method_id", "card_network", "card_last4",
)
_UNAVAILABLE = "saved card review unavailable"


def _card(rail: dict, handle: str, key: str) -> dict:
    options = ledger.decode_card_options(rail["card_options"])
    if (
        not options or ledger.card_options_text(options) != rail["card_options"]
        or rail["payment_method_id"] not in {card["id"] for card in options}
        or not ledger.is_card_handle(handle) or type(key) is not str or not key
    ):
        raise ValueError(_UNAVAILABLE)
    matches = [
        option for option in options
        if hmac.compare_digest(ledger.card_handle(rail["id"], option["id"], key), handle)
    ]
    if len(matches) != 1:
        raise ValueError(_UNAVAILABLE)
    chosen = matches[0]
    # The HMAC identifies a card to the server. Buyers see only its brand
    # and digits. Do not ask them to choose between identical labels.
    if any(other["id"] != chosen["id"] and other["last4"] == chosen["last4"]
           and (other["network"] or "").lower() == (chosen["network"] or "").lower()
           for other in options):
        raise ValueError(_UNAVAILABLE)
    return chosen


def _ship_to(rail: dict) -> str:
    # Same name and address fields as AgenPaz, never the phone or email.
    view = a2a_ship_to.for_row(rail)
    address = view.get("ship_to")
    if not address or view["token_requested"] or address["country"] != "US":
        raise ValueError(_UNAVAILABLE)
    lines = [address["first_name"] + " " + address["last_name"], address["line1"]]
    if "line2" in address:
        lines.append(address["line2"])
    lines.extend([address["city"], address["region"] + " " + address["postal_code"], address["country"]])
    return ", ".join(lines)


def _reference(secret: bytes, purpose: str, *values: object) -> str:
    raw = json.dumps([purpose, *values], sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hmac.digest(secret, b"pivota.saved-card-snapshot.v1\0" + raw.encode("ascii"), "sha256").hex()


def build_snapshot(
    *, parent: dict, rail: dict, owner_hash: str, card_handle: str,
    handle_key: str, secret: bytes, expires_at: int,
) -> ReviewFacts:
    """Use only get_for_owner and get_purchase_for_owner with the same verified scope.

    The parent projection omits agent_id and agent_user_ref_hash after the
    scoped read. Verify them too if the caller supplies the full row.
    The caller verifies identity, consent and current time.
    """
    try:
        deadline = rail["buyer_action_expires_at"]
        url = rail["checkout_url"]
        target = urlsplit(url)
        if (
            parent["rail"] != "a2a" or parent["executor"] != "rail_managed"
            or parent.get("agent_id", rail["agent_id"]) != rail["agent_id"]
            or parent["rail_purchase_id"] != rail["id"]
            or not re.fullmatch(r"pp_[0-9a-f]{24}", parent["id"])
            or not re.fullmatch(r"ap_[0-9a-f]{24}", rail["id"])
            or not re.fullmatch(r"pvm_[0-9a-f]{24}", rail["member_id"])
            or not re.fullmatch(r"[0-9a-f]{64}", owner_hash)
            or parent.get("agent_user_ref_hash", owner_hash) != owner_hash
            or rail["agent_user_ref_hash"] != owner_hash
            or rail["state"] != "quoting" or rail["last_error_code"] != "card_choice_required"
            or any(rail[field] is not None for field in _EMPTY)
            or not isinstance(deadline, datetime) or deadline.utcoffset() is None
            or type(expires_at) is not int or expires_at > deadline.timestamp()
            or type(secret) is not bytes or len(secret) < 32
            or target.scheme != "https" or target.netloc.lower() != rail["merchant_domain"]
            or not url.isprintable() or any(c.isspace() for c in url) or "\\" in url
            or not a2a_ship_to.reads_as_something(rail["product_name"])
            or not a2a_ship_to.reads_as_something(rail["variant_title"])
        ):
            raise ValueError(_UNAVAILABLE)
        card = _card(rail, card_handle, handle_key)
        network = {"visa": "Visa", "mastercard": "Mastercard"}[card["network"].lower()]
        facts = ReviewFacts(
            agent_id=rail["agent_id"], purchase_id=parent["id"],
            buyer_ref=_reference(secret, "buyer-card-wait", owner_hash, rail["member_id"],
                                 rail["payment_method_id"], rail["card_options"], deadline.isoformat()),
            merchant=rail["merchant_domain"],
            # The exact server-minted URL binds the variant and attribution click.
            offer_id=_reference(secret, "offer", rail["id"], rail["merchant_domain"], rail["product_key"], url),
            sku=rail["product_key"], product_name=rail["product_name"], variant_title=rail["variant_title"],
            card_handle=card_handle, network=network, last4=card["last4"],
            shipping_ref=_reference(secret, "contact", rail["buyer_email"], rail["shipping_address"]),
            ship_to=_ship_to(rail), quote_id=rail["quote_id"], currency=rail["currency"],
            price_source="merchant_quote", provider="evonet",
            quantity=rail["quantity"], unit_minor=rail["our_price_minor"], shipping_minor=rail["shipping_minor"],
            tax_minor=rail["tax_minor"], total_minor=rail["quoted_total_minor"], expires_at=expires_at,
        )
        review_digest(facts, secret=secret)  # Shared validation, including exact cent arithmetic.
        return facts
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError, RecursionError):
        raise ValueError(_UNAVAILABLE) from None

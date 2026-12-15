"""Revalidate a first-party Visa review inside the caller's reservation transaction.

No payment authority is conveyed by a review. The caller must independently
verify the mandate, merchant quote lifetime and amount enforcement, and
reserve exactly once before leaving this context. Never perform provider I/O
while the purchase lock is held. Missing review infrastructure fails closed.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import time
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import AsyncIterator

ENABLED = "AGENPAS_VIC_REUSE_ENABLED"
CARD_SECRET = "AGENPAS_VIC_CARD_BINDING_SECRET"


class ReviewUnavailable(Exception):
    """The review cannot support a reservation. Do not retry a payment."""


@dataclass(frozen=True, slots=True, repr=False)
class ReviewBinding:
    """Service-internal only. Never return the hashes or quote reference to an agent."""

    agent_id: str
    owner_hash: str
    purchase_id: str
    rail_purchase_id: str
    review_id: str
    card_fingerprint: str
    merchant: str
    offer_digest: str
    facts_digest: str
    currency: str
    total_minor: int
    expires_at: int
    quote_id: str
    decided_at: int


def _card_key(ev, buyer) -> bytes:
    encoded = os.getenv(CARD_SECRET, "")
    if not re.fullmatch("[a-f0-9]{64}", encoded):
        raise ReviewUnavailable
    key = bytes.fromhex(encoded)
    # Compare both hex and raw key material. Never repurpose a signing key
    # or a credential shared with the browser gateway.
    other = (buyer.handle_key, ev.require_jwt_secret(), ev.buyer_vault._dedicated_hash_secret(),
             *(os.getenv(name, "").strip() for name in (
                 ev.consent.CONSENT_KEY_ENV, ev.consent.OFFER_SECRET_ENV, ev.consent.OFFER_SECRET_PREVIOUS_ENV,
                 "A2A_RAIL_API_KEY", "A2A_RAIL_CONTEXT_SECRET", "AGENT_AUTH_INTROSPECT_INTERNAL_KEY",
                 "BUYER_ACTION_TOKEN_SECRET", "AGENT_CHECKOUT_TOKEN_SECRET", "CHECKOUT_TOKEN_SECRET",
                 "BUYER_IDENTITY_LINK_LEGACY_SECRET", "AGENPAS_VIC_QUOTE_SIGNING_KEY")))
    if key == buyer.secret or any(s.lower() == encoded or s.encode() == key for s in other):
        raise ReviewUnavailable
    return key


def _fingerprint(key: bytes, *, agent: str, owner: str, member: str, method: str) -> str:
    # A card handle rotates on every purchase. Only the server can recover
    # the reviewed option and compute this stable, buyer-scoped reference.
    fields = json.dumps(["evonet", "visa", agent, owner, member, method], separators=(",", ":"))
    return hmac.digest(key, b"pivota.vic-card.v1\0" + fields.encode("ascii"), "sha256").hex()


def _enabled(ev) -> bool:
    return (os.getenv(ENABLED) == "1" and os.getenv(ev.ENABLED) == "1" and ev.purchases.is_enabled()
            and ev.rail.card_picker_active() and ev.a2a_ship_to.enabled())


async def _verify(ev, snapshot, stack: AsyncExitStack, purchase_id: str, review_id: str, cookie: str) -> ReviewBinding:
    if not _enabled(ev):
        raise ReviewUnavailable
    buyer = await ev._buyer(cookie)
    key = _card_key(ev, buyer)
    agent, owner = buyer.agent_id, buyer.owner_hash
    parent = await ev.purchases.get_for_owner(purchase_id, agent, owner)
    if not parent or parent["rail"] != "a2a" or parent["executor"] != "rail_managed":
        raise ReviewUnavailable
    rid = parent["rail_purchase_id"]
    await stack.enter_async_context(ev.database.transaction())
    await ev.rail.bound_lock_waits(2000)
    guard = await ev.purchase_action_guard.action_guard("a2a", rid, agent, lock=True)
    if (not guard or ev.needs_reconciliation("a2a", guard)
            or parent != await ev.purchases.get_for_owner(purchase_id, agent, owner)):
        raise ReviewUnavailable
    current = await ev.rail.get_purchase_for_owner(rid, agent, owner)
    row = await ev.reviews.lookup(purchase_id=purchase_id, agent_id=agent, owner_hash=owner,
                                  session_hash=buyer.session_hash)
    policy = ev.consent.config()
    if (not row or not current or not policy or row["rail_purchase_id"] != rid
            or not hmac.compare_digest(row["review_id"], review_id) or row["status"] != "confirmed"
            or row["terms_version"] != policy.terms_version or row["privacy_version"] != policy.privacy_version):
        raise ReviewUnavailable
    accepted = await ev.database.fetch_one(ev._CURRENT_CONSENT, {
        "rail_id": rid, "agent_id": agent, "purchase_id": purchase_id,
        "epoch": ev.consent.approval_epoch("a2a", "approval"), "terms": policy.terms_version,
        "privacy": policy.privacy_version, "terms_url": policy.terms_url, "privacy_url": policy.privacy_url,
    })
    now = int(time.time())
    if (not accepted or not row["issued_at"] <= row["decided_at"] <= now < row["expires_at"] <= buyer.valid_until
            or row["expires_at"] - row["issued_at"] > ev.REVIEW_SECONDS):
        raise ReviewUnavailable
    facts = snapshot.build_snapshot(parent=parent, rail=current, owner_hash=owner, handle_key=buyer.handle_key,
                                    card_handle=row["card_handle"], secret=buyer.secret, expires_at=row["expires_at"])
    if (facts.network != "Visa" or facts.currency != "USD" or facts.agent_id != agent
            or facts.purchase_id != purchase_id or facts.total_minor != row["total_minor"]
            or facts.currency != row["currency"] or not hmac.compare_digest(facts.offer_id, row["offer_digest"])
            or ev.check_review(facts, secret=buyer.secret, expected_digest=row["facts_digest"], now=now) != "match"):
        raise ReviewUnavailable
    # The purchase's default is not necessarily the buyer's selected card.
    selected = snapshot._card(current, facts.card_handle, buyer.handle_key)
    fingerprint = _fingerprint(key, agent=agent, owner=owner, member=current["member_id"], method=selected["id"])
    return ReviewBinding(agent_id=agent, owner_hash=owner, purchase_id=purchase_id, rail_purchase_id=rid,
                         review_id=review_id, card_fingerprint=fingerprint, merchant=facts.merchant,
                         offer_digest=facts.offer_id, facts_digest=row["facts_digest"], currency=facts.currency,
                         total_minor=facts.total_minor, expires_at=facts.expires_at, quote_id=facts.quote_id,
                         decided_at=row["decided_at"])


@asynccontextmanager
async def locked_review(*, purchase_id: str, review_id: str, cookie: str) -> AsyncIterator[ReviewBinding]:
    """Hold the same rail lock as the existing buyer actions until reservation completes."""
    async with AsyncExitStack() as stack:
        try:
            if (os.getenv(ENABLED) != "1" or not re.fullmatch(r"pp_[0-9a-f]{24}", purchase_id)
                    or not re.fullmatch(r"scr_[0-9a-f]{32}", review_id) or type(cookie) is not str or not cookie):
                raise ReviewUnavailable
            # Optional, separately reviewed integration. No synthetic fallback.
            from services.payment_orchestration import saved_card_evidence as ev, saved_card_snapshot as snapshot

            binding = await _verify(ev, snapshot, stack, purchase_id, review_id, cookie)
        except Exception:
            # Collapse missing modules, malformed rows, private claims and read
            # errors. Never echo provider identifiers, PII or token material.
            raise ReviewUnavailable from None
        yield binding
        # If capacity was contended, roll back reservations which became stale
        # while waiting. Preserve caller exceptions and transaction failures.
        if int(time.time()) >= binding.expires_at or not _enabled(ev):
            raise ReviewUnavailable

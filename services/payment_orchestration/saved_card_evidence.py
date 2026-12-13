"""Buyer-scoped evidence of a saved-card review. Never a payment mandate.

The only writes are to saved_card_reviews. The existing link-holder consent
and card picker stay separate. No rail transition, task, or payment event.
"""

from __future__ import annotations

import hmac
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime

from fastapi import HTTPException

from config.settings import require_jwt_secret
from db import a2a_rail_ledger as rail
from db import agent_purchase_ledger as purchases
from db import buyer_vault, purchase_action_guard, saved_card_reviews as reviews
from db.database import database
from services import mcp_oauth_as
from services.payment_orchestration import a2a_ship_to, purchase_consent as consent
from services.payment_orchestration.purchase_reconciliation import needs_reconciliation
from services.payment_orchestration.saved_card_review import ReviewFacts, check_review, review_digest
from services.payment_orchestration.saved_card_snapshot import build_snapshot
from utils.auth import decode_token

REVIEW_SECONDS = 300
AUTH_SECONDS = 900
ENABLED = "AGENPAS_PSA_REVIEW_ENABLED"
AGENT = "AGENPAS_PSA_REVIEW_AGENT_ID"
SECRET = "AGENPAS_PSA_REVIEW_SECRET"

# Require the current acceptance including the exact policy versions and
# locations. The existing record proves link-holder consent only.
_CURRENT_CONSENT = """
    SELECT id FROM agent_purchase_consents
     WHERE rail = 'a2a' AND rail_purchase_id = :rail_id AND agent_id = :agent_id
       AND (purchase_id IS NULL OR purchase_id = :purchase_id)
       AND step = 'approval' AND approval_epoch = :epoch
       AND terms_url = :terms_url AND terms_version = :terms
       AND privacy_url = :privacy_url AND privacy_version = :privacy
"""


class Refused(Exception):
    """Safe, fixed public error. Never include input values or exception text."""

    def __init__(self, status: int, code: str):
        self.status, self.code = status, code
        super().__init__(code)


@dataclass(frozen=True, repr=False)
class _Buyer:
    agent_id: str
    owner_hash: str
    session_hash: str
    valid_until: int
    handle_key: str
    secret: bytes


def _now() -> int:
    return int(time.time())


async def _buyer(cookie: str) -> _Buyer:
    # Pin the agent in server configuration. Never accept a user ref, account
    # id, JWT from an agent, or the signed checkout link as an account session.
    agent = os.getenv(AGENT, "")
    key = os.getenv(SECRET, "")
    read_key = os.getenv(consent.READ_KEY_ENV, "").strip()
    signing_key = require_jwt_secret()
    identity_key = buyer_vault._dedicated_hash_secret()
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", agent)
            or not re.fullmatch(r"[0-9a-f]{64}", key)
            or min(len(read_key), len(identity_key), len(signing_key)) < 32
            or key in (read_key, identity_key, signing_key, os.getenv(consent.CONSENT_KEY_ENV, "").strip(),
                       os.getenv(consent.OFFER_SECRET_ENV, "").strip())):
        raise Refused(503, "review_unavailable")
    issuer = mcp_oauth_as.issuer()
    if not re.fullmatch(r"https://(?:[a-z0-9-]+\.)*pivota\.cc(?:/[A-Za-z0-9_/-]+)?", issuer):
        raise Refused(503, "review_unavailable")
    denied = Refused(401, "account_required")
    if not cookie or not cookie.isascii() or len(cookie) > 8192:
        raise denied
    try:
        claims = decode_token(cookie)
    except HTTPException:
        raise denied from None
    uid = claims.get("customer_user_id")
    auth, issued, exp = (claims.get(k) for k in ("auth_time", "iat", "exp"))
    now = _now()
    if (claims.get("scope") != "accounts" or claims.get("aud") != "accounts"
            or claims.get("membership_type") != "customer" or claims.get("role") != "customer"
            or claims.get("amr") not in ("otp", "password")
            or not isinstance(uid, str) or not re.fullmatch(r"u_[0-9a-f]{16}", uid)
            or claims.get("user_id") != uid or claims.get("sub") != (claims.get("identity_id") or uid)
            or not all(type(t) is int for t in (auth, issued, exp))
            or not now - AUTH_SECONDS < auth <= issued <= now < exp):
        raise denied
    # Same normalized issuer:subject as Pivota's OAuth AS + agent_user_jwt.
    # No fuzzy joining to a different identity by email, card or buyer name.
    owner = await buyer_vault.resolve_agent_user_ref_hash(agent, f"{issuer}:{uid}")
    if not owner:
        raise denied
    secret = bytes.fromhex(key)
    session = hmac.digest(secret, b"psa-review-session-v1\0" + cookie.encode("ascii"), "sha256").hex()
    return _Buyer(agent, owner, session, min(exp, auth + AUTH_SECONDS), read_key, secret)


def _receipt(row: dict) -> dict:
    return {"review_id": row["review_id"], "review_status": row["status"],
            "expires_at": row["expires_at"], "decided_at": row["decided_at"],
            "payment_authorized": False}


def _display(row: dict, facts: ReviewFacts, policy: consent.ConsentConfig) -> dict:
    # Explicit allowlist. No checkout URL, identifiers, card handle, contact
    # data beyond the ship-to view, session or digest in the response.
    names = ("merchant", "product_name", "variant_title", "quantity", "currency", "unit_minor",
             "shipping_minor", "tax_minor", "total_minor", "network", "last4", "ship_to")
    return {**_receipt(row), **{k: getattr(facts, k) for k in names},
            "terms_version": policy.terms_version, "privacy_version": policy.privacy_version,
            "terms_url": policy.terms_url, "privacy_url": policy.privacy_url}


async def _decide(scope: dict, row: dict, action: str, now: int) -> dict:
    changed = await reviews.decide(**scope, review_id=row["review_id"], expected_digest=row["facts_digest"],
                                   action=action, now=now)
    if not changed:
        raise Refused(409, "review_closed")
    return _receipt(changed)


async def review(*, purchase_id: str, cookie: str, action: str, reference: str) -> dict:
    """Prepare with an opaque handle. Decide or recover with the random review id."""
    if (os.getenv(ENABLED) != "1" or not purchases.is_enabled() or not rail.card_picker_active()
            or not a2a_ship_to.enabled()):
        raise Refused(404, "not_available")
    if not re.fullmatch(r"pp_[0-9a-f]{24}", purchase_id) or not (
        (action == "prepare" and rail.is_card_handle(reference))
        or (action in ("confirm", "cancel", "status") and re.fullmatch(r"scr_[0-9a-f]{32}", reference))
    ):
        raise Refused(400, "invalid_review")
    buyer = await _buyer(cookie)
    scope = dict(agent_id=buyer.agent_id, purchase_id=purchase_id, owner_hash=buyer.owner_hash,
                 session_hash=buyer.session_hash)
    parent = await purchases.get_for_owner(purchase_id, buyer.agent_id, buyer.owner_hash)
    missing = Refused(404, "review_not_found")
    if not parent or parent["rail"] != "a2a" or parent["executor"] != "rail_managed":
        raise missing
    rail_id = parent["rail_purchase_id"]
    async with database.transaction():
        # Same lock order as outstanding buyer actions. No remote I/O here.
        await rail.bound_lock_waits(2000)
        guard = await purchase_action_guard.action_guard("a2a", rail_id, buyer.agent_id, lock=True)
        current = await rail.get_purchase_for_owner(rail_id, buyer.agent_id, buyer.owner_hash)
        if not guard or not current or parent != await purchases.get_for_owner(purchase_id, buyer.agent_id, buyer.owner_hash):
            raise missing
        row = await reviews.lookup(**scope)
        if row and row["rail_purchase_id"] != rail_id:
            raise missing
        if action != "prepare" and (not row or not hmac.compare_digest(row["review_id"], reference)):
            raise missing
        if _now() >= buyer.valid_until:
            raise Refused(401, "account_required")
        if row and row["status"] != "pending":
            if action == "status" or (action, row["status"]) in (("confirm", "confirmed"), ("cancel", "cancelled")):
                return _receipt(row)
            raise Refused(409, "review_closed")
        if row and action == "prepare" and not hmac.compare_digest(row["card_handle"], reference):
            raise Refused(409, "review_closed")
        policy = consent.config()
        if not policy:
            raise Refused(503, "review_unavailable")
        accepted = await database.fetch_one(_CURRENT_CONSENT, {
            "rail_id": rail_id, "agent_id": buyer.agent_id, "purchase_id": purchase_id,
            "epoch": consent.approval_epoch("a2a", "approval"), "terms": policy.terms_version,
            "privacy": policy.privacy_version, "terms_url": policy.terms_url, "privacy_url": policy.privacy_url,
        })
        now = _now()
        if now >= buyer.valid_until:
            raise Refused(401, "account_required")
        if row and now >= row["expires_at"]:
            return await _decide(scope, row, "expire", now)
        if action == "cancel":
            return await _decide(scope, row, "cancel", now)
        deadline = current.get("buyer_action_expires_at")
        end = int(deadline.timestamp()) if isinstance(deadline, datetime) and deadline.tzinfo else 0
        expiry = row["expires_at"] if row else min(now + REVIEW_SECONDS, buyer.valid_until, end)
        try:
            if not accepted or needs_reconciliation("a2a", guard) or expiry <= now:
                raise ValueError
            facts = build_snapshot(
                parent=parent, rail=current, owner_hash=buyer.owner_hash, handle_key=buyer.handle_key,
                card_handle=row["card_handle"] if row else reference, secret=buyer.secret, expires_at=expiry)
            if row:
                if (row["terms_version"] != policy.terms_version or row["privacy_version"] != policy.privacy_version
                        or row["total_minor"] != facts.total_minor or row["currency"] != facts.currency
                        or not hmac.compare_digest(row["offer_digest"], facts.offer_id)
                        or check_review(facts, secret=buyer.secret, expected_digest=row["facts_digest"], now=now) != "match"):
                    raise ValueError
            else:
                digest = review_digest(facts, secret=buyer.secret)
        except ValueError:
            if row:
                return await _decide(scope, row, "invalidate", now)
            raise Refused(409, "review_unavailable") from None
        if not row:
            row = await reviews.issue(**scope, rail_purchase_id=rail_id, card_handle=reference, facts_digest=digest,
                                      offer_digest=facts.offer_id, currency=facts.currency, total_minor=facts.total_minor,
                                      terms_version=policy.terms_version, privacy_version=policy.privacy_version,
                                      expires_at=expiry, now=now)
            if not row:
                raise Refused(409, "review_closed")
        if action == "confirm":
            now = _now()
            if now >= buyer.valid_until:
                raise Refused(401, "account_required")
            return await _decide(scope, row, "expire" if now >= expiry else "confirm", now)
        return _display(row, facts, policy)

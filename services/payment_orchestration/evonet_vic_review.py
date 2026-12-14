"""Final preflight for a reserved VIC create or draw. No provider I/O.

The reservation owner alone may send. A successful check neither claims
another send nor replaces provider-side idempotency or amount enforcement.
"""

from __future__ import annotations

import hmac
import time

from db import vic_authorizations as ledger
from services.payment_orchestration import router, saved_card_evidence as ev, vic_provider, vic_review_binding as reviews


async def _reservation(req: vic_provider.Request, review: reviews.ReviewBinding) -> int:
    # Same lock order as Lifecycle.submit. Read the underlying operation
    # because the public Entry deliberately omits both private review IDs.
    scope = ledger.Scope(req.agent_id, req.owner_hash, req.authorization_id)
    grant = await ledger._authorization(scope, lock=True)
    row = await ledger.database.fetch_one(ledger._OPERATION, {
        "authorization_id": req.authorization_id, "operation_id": req.operation_id,
    })
    if not row:
        raise reviews.ReviewUnavailable
    stored = ledger._request(grant, dict(row))
    now = int(time.time())
    vic_provider.validate_request(stored, now=now)
    creating = req.operation == "create"
    deadline = row["review_expires_at"]  # earlier of exact quote and review expiry
    # Lifecycle has consumed the sending state before entering the
    # adapter. This check cannot itself authorize a retry of an unknown.
    if (stored != req or row["status"] != "unknown" or row["review_id"] != review.review_id
            or row["rail_purchase_id"] != review.rail_purchase_id
            or type(deadline) is not int or not review.decided_at <= row["created_at"] <= now < deadline <= review.expires_at
            or grant["state"] != ("pending" if creating else "active")
            or grant["authorization_ref"] != req.authorization_ref
            or grant["reserved_minor"] != req.amount_minor
            or not 0 <= grant["issued_minor"] <= req.limit_minor - req.amount_minor
            or (grant["issued_minor"] == 0) != creating):
        raise reviews.ReviewUnavailable
    return min(deadline, req.expires_at)


async def check_dispatch(req: vic_provider.Request, *, cookie: str, review_id: str,
                         member_id: str, method_id: str) -> int:
    """Recheck the resolved card and live hold. Return an exclusive Unix deadline after unlocking."""
    try:
        vic_provider.validate_request(req, now=int(time.time()))
        if (req.operation not in ("create", "draw") or ledger.database is not ev.database
                or ledger.database.connection()._transaction_stack
                or any(type(value) is not str or not value for value in (member_id, method_id, review_id))):
            raise reviews.ReviewUnavailable
        async with reviews.locked_review(purchase_id=req.purchase_id, review_id=review_id, cookie=cookie) as review:
            if not ledger.database.connection()._transaction_stack:
                raise reviews.ReviewUnavailable
            buyer = await ev._buyer(cookie)
            fingerprint = reviews._fingerprint(reviews._card_key(ev, buyer), agent=buyer.agent_id,
                                               owner=buyer.owner_hash, member=member_id, method=method_id)
            if (req.agent_id != review.agent_id or req.owner_hash != review.owner_hash
                    or req.purchase_id != review.purchase_id or req.merchant != review.merchant
                    or req.currency != review.currency or req.amount_minor != review.total_minor
                    or not hmac.compare_digest(req.facts_digest, review.facts_digest)
                    or not hmac.compare_digest(req.card_ref, review.card_fingerprint)
                    or not hmac.compare_digest(fingerprint, review.card_fingerprint)):
                raise reviews.ReviewUnavailable
            deadline = await _reservation(req, review)
        if (int(time.time()) >= deadline or not reviews._enabled(ev)
                or not router.amount_ok(req.amount_minor, req.currency)):
            raise reviews.ReviewUnavailable
        return deadline
    except Exception:
        # Do not forward sensitive lookup, database or session errors.
        raise reviews.ReviewUnavailable from None

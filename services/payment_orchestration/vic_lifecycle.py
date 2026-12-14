"""Unwired, default-off, first-party VIC authorization coordinator.

The only provider boundary is a mandatory injected adapter. There is no
HTTP implementation, agent tool, card-choice write or path to charge.
"""
from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass

from db import vic_authorizations as ledger
from services.payment_orchestration import router, vic_review_binding as reviews
from services.payment_orchestration.vic_approval import Approval, verify_approval
from services.payment_orchestration.vic_provider import Request, Response, VICProvider, validate_request


class Unavailable(Exception):
    """Do not create another purchase. Recover by the original order ID."""


@dataclass(frozen=True, slots=True)
class Outcome:
    authorization_id: str
    operation_id: str | None
    status: str
    payment_authorized: bool = False


def _now() -> int:
    return int(time.time())


def _gate() -> None:
    # Never call a provider inside a caller transaction that could roll
    # back our idempotency key after an external side effect.
    if os.getenv(reviews.ENABLED) != "1" or ledger.database.connection()._transaction_stack:
        raise Unavailable


async def _owner(cookie: str) -> tuple[str, str]:
    _gate()
    try:
        from services.payment_orchestration import saved_card_evidence as ev

        buyer = await ev._buyer(cookie)
        if _now() >= buyer.valid_until:
            raise Unavailable
        return buyer.agent_id, buyer.owner_hash
    except Exception:
        raise Unavailable from None


def _safe(entry: ledger.Entry) -> Outcome:
    req = entry.request
    status = "unknown" if entry.status == "sending" else entry.status
    return Outcome(req.authorization_id, req.operation_id, status)


class Lifecycle:
    """Service-only calls. The same signed-in buyer must own every operation."""

    def __init__(self, provider: VICProvider):
        if provider is None:
            raise Unavailable
        self._provider = provider

    async def submit(self, *, purchase_id: str, review_id: str, cookie: str, approval: Approval) -> Outcome:
        """One confirmed review and a separately authorized create or draw."""
        _gate()
        try:
            async with reviews.locked_review(purchase_id=purchase_id, review_id=review_id, cookie=cookie) as b:
                if not ledger.database.connection()._transaction_stack:
                    raise Unavailable  # The review and reserve must share a transaction.
                digest = verify_approval(b, approval, now=_now())
                if not router.amount_ok(b.total_minor, b.currency):
                    raise Unavailable
                scope = ledger.Scope(b.agent_id, b.owner_hash, approval.authorization_id)
                existing = await ledger.find_purchase(agent_id=b.agent_id, owner_hash=b.owner_hash,
                                                      purchase_id=b.purchase_id)
                if existing is not None:
                    old = existing.request
                    if (old.authorization_id != scope.authorization_id or old.operation != approval.operation
                            or old.facts_digest != b.facts_digest or old.card_ref != b.card_fingerprint
                            or old.limit_minor != approval.limit_minor or old.expires_at != approval.expires_at):
                        raise Unavailable
                    return _safe(existing)
                deadline = min(b.expires_at, approval.quote_expires_at)
                terms = (dict(limit_minor=approval.limit_minor, expires_at=approval.expires_at,
                              consent_digest=digest) if approval.operation == "create" else {})
                request = await ledger.start(
                    scope, ledger.Review(b.rail_purchase_id, b.review_id, deadline),
                    purchase_id=b.purchase_id, facts_digest=b.facts_digest, merchant=b.merchant,
                    card_ref=b.card_fingerprint, currency=b.currency, amount_minor=b.total_minor, **terms)
                if (request.limit_minor != approval.limit_minor or request.expires_at != approval.expires_at
                        or _now() >= min(deadline, request.expires_at)):
                    raise Unavailable
        except Exception:
            # Includes lost commits. No provider I/O has been attempted here.
            raise Unavailable from None
        return await self._observe(request, send=True, deadline=deadline)

    async def _observe(self, request: Request, *, send: bool, deadline: int | None = None) -> Outcome:
        """Exactly one write opportunity per reservation. All other attempts are reads."""
        status = "unknown"
        if send:
            try:
                _gate()
                eligible = await ledger.claim_write(request)
            except Exception:
                # A duplicate, uncertain commit or failed claim cannot
                # overwrite a concurrent issuer's observation.
                return Outcome(request.authorization_id, request.operation_id, status)
        try:
            if send and request.operation != "revoke":
                if (not eligible or deadline is None or _now() >= min(deadline, request.expires_at)
                        or not router.amount_ok(request.amount_minor, request.currency)):
                    # Only the committed claim owner can prove no send.
                    status = await ledger.record(request, Response(request, "declined"))
                    return Outcome(request.authorization_id, request.operation_id, status)
            _gate()
            validate_request(request, now=_now(), reconciliation=not send)
            if send:
                method = {"create": self._provider.create_reusable, "draw": self._provider.draw,
                          "revoke": self._provider.revoke}[request.operation]
            else:
                method = self._provider.reconcile
            async with asyncio.timeout(10):
                answer = await method(request)
            status = await ledger.record(request, answer)
        except Exception:
            # A timeout, transport error, invalid proof or failed DB commit
            # cannot release a reservation. Never log the exception or retry.
            try:
                status = await ledger.record(request, Response(request, "unknown"))
            except Exception:
                pass  # The claim itself is already a durable hold.
        return Outcome(request.authorization_id, request.operation_id, status)

    async def recover(self, *, cookie: str, purchase_id: str) -> Outcome:
        """Status after a lost response. Read through outstanding challenges by the original key."""
        agent, owner = await _owner(cookie)
        try:
            entry = await ledger.find_purchase(agent_id=agent, owner_hash=owner, purchase_id=purchase_id)
            if not entry:
                raise Unavailable
            # A pre-claim read has no provider outcome to reconcile yet.
            # Recording unknown here could consume the owner's only send.
            if entry.status in ("sending", "issued", "declined"):
                return _safe(entry)
            return await self._observe(entry.request, send=False)
        except Exception:
            raise Unavailable from None

    async def balance(self, *, cookie: str, authorization_id: str) -> dict:
        """Return accounting amounts without card, review, credential or buyer identifiers."""
        try:
            return await ledger.balance(ledger.Scope(*await _owner(cookie), authorization_id))
        except Exception:
            raise Unavailable from None

    async def revoke(self, *, cookie: str, authorization_id: str) -> Outcome:
        """Freeze locally before remote revocation. Repeat to resume after a held draw."""
        try:
            scope = ledger.Scope(*await _owner(cookie), authorization_id)
            request = await ledger.stop(scope)
            if request:
                return await self._observe(request, send=True)
            previous = await ledger.find_revoke(scope)
            if previous and previous.status not in ("sending", "revoked"):
                return await self._observe(previous.request, send=False)
            return _safe(previous) if previous else Outcome(
                authorization_id, None, (await ledger.balance(scope))["state"])
        except Exception:
            raise Unavailable from None

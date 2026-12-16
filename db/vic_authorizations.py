"""Internal VIC issuance accounting. No payment, shipment, or dispatch loop.

Reserve once, commit before contacting a provider and only reconcile after
an uncertain result. The one outstanding reservation per authorization
keeps revocation and limit accounting serialized. Issued never means paid.
"""
from __future__ import annotations

import logging
import re
import secrets
import time
from dataclasses import dataclass

from db.database import IS_POSTGRES, database
from services.payment_orchestration.vic_provider import Request, Response, checked_response, validate_request


class Conflict(Exception):
    """A closed, out-of-scope, or duplicate request cannot acquire a send."""


def _now() -> int:
    return int(time.time())


def _require(ok: bool) -> None:
    if not ok:
        raise Conflict("VIC operation unavailable")


@dataclass(frozen=True, slots=True, repr=False)
class Scope:
    agent_id: str
    owner_hash: str
    authorization_id: str

    def params(self) -> dict:
        _require(all(type(s) is str for s in (self.agent_id, self.owner_hash, self.authorization_id))
                 and bool(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}", self.agent_id))
                 and bool(re.fullmatch(r"[0-9a-f]{64}", self.owner_hash))
                 and bool(re.fullmatch(r"vau_[0-9a-f]{32}", self.authorization_id)))
        return dict(agent_id=self.agent_id, owner_hash=self.owner_hash, authorization_id=self.authorization_id)


@dataclass(frozen=True, slots=True, repr=False)
class Review:
    rail_purchase_id: str
    review_id: str
    expires_at: int


@dataclass(frozen=True, slots=True, repr=False)
class Entry:
    request: Request
    status: str
    review_expires_at: int | None


_SCOPE = """
    SELECT * FROM vic_authorizations
     WHERE authorization_id = :authorization_id AND agent_id = :agent_id AND owner_hash = :owner_hash
"""
_LOCK = """
    SELECT * FROM vic_authorizations
     WHERE authorization_id = :authorization_id AND agent_id = :agent_id AND owner_hash = :owner_hash FOR UPDATE
"""
_OPERATION = """
    SELECT * FROM vic_operations WHERE authorization_id = :authorization_id AND operation_id = :operation_id
"""
_REVOKE = """
    SELECT * FROM vic_operations WHERE authorization_id = :authorization_id AND kind = 'revoke'
"""
_CREATE = """
    INSERT INTO vic_authorizations (authorization_id, agent_id, owner_hash, card_ref, consent_digest, merchant,
       currency, limit_minor, reserved_minor, expires_at, state, created_at, updated_at)
    VALUES (:authorization_id, :agent_id, :owner_hash, :card, :consent, :merchant, :currency,
            :ceiling, :amount, :expiry, 'pending', :now, :now)
    ON CONFLICT DO NOTHING RETURNING authorization_id
"""
_RESERVE = """
    UPDATE vic_authorizations SET reserved_minor = :amount, updated_at = :now
     WHERE authorization_id = :authorization_id AND state = 'active' AND reserved_minor = 0
       AND expires_at > :now AND :amount <= limit_minor - issued_minor RETURNING authorization_id
"""
_START = """
    INSERT INTO vic_operations (operation_id, authorization_id, kind, purchase_id, rail_purchase_id,
        review_id, facts_digest, amount_minor, review_expires_at, status, created_at, updated_at)
    VALUES (:operation_id, :authorization_id, :kind, :purchase, :rail, :review, :digest,
            :amount, :deadline, 'sending', :now, :now)
    ON CONFLICT DO NOTHING RETURNING operation_id
"""
_STOP = """
    UPDATE vic_authorizations SET state = 'revoking', updated_at = :now
     WHERE authorization_id = :authorization_id AND state IN ('active','pending','revoking')
"""
_CLOSED = """
    UPDATE vic_authorizations SET state = CASE WHEN reserved_minor = 0 THEN 'revoked' ELSE 'revoking' END,
                                  updated_at = :now
     WHERE authorization_id = :authorization_id AND state = 'revoking' AND authorization_ref IS NOT NULL
     RETURNING authorization_id
"""
_CLAIM = """
    UPDATE vic_operations SET status = 'unknown', updated_at = :now
     WHERE authorization_id = :authorization_id AND operation_id = :operation_id
       AND status = 'sending' RETURNING operation_id
"""
_LATE_CREATE = """
    UPDATE vic_authorizations
       SET state = 'revoking', authorization_ref = :alias, issued_minor = :amount, updated_at = :now
     WHERE authorization_id = :authorization_id AND state IN ('declined','revoked')
       AND authorization_ref IS NULL AND issued_minor = 0 AND reserved_minor = 0
     RETURNING authorization_id
"""
_SETTLE = """
    UPDATE vic_authorizations SET state = :state, issued_minor = issued_minor + :issued,
           reserved_minor = 0, authorization_ref = :alias, updated_at = :now
     WHERE authorization_id = :authorization_id AND reserved_minor = :amount
       AND state IN ('pending','active','revoking') RETURNING authorization_id
"""
_OBSERVE = """
    UPDATE vic_operations SET status = :status, credential_ref = :credential,
           challenge_ref = :challenge, updated_at = :now
     WHERE authorization_id = :authorization_id AND operation_id = :operation_id
       AND status IN ('sending','unknown','challenge') RETURNING operation_id
"""


async def _authorization(scope: Scope, *, lock: bool = False) -> dict:
    values = scope.params()
    if lock and IS_POSTGRES:
        row = await database.fetch_one(_LOCK, values)
    else:
        if lock:
            # Acquire the SQLite writer before reading a mutable balance.
            await database.execute("UPDATE vic_authorizations SET updated_at = updated_at WHERE 1 = 0")
        row = await database.fetch_one(_SCOPE, values)
    _require(row is not None)
    return dict(row)


async def balance(scope: Scope) -> dict:
    """Read-only, owner scoped. Capacity is not a promise of provider acceptance."""
    a = await _authorization(scope)
    state = a["state"]
    if state in ("active", "pending") and _now() >= a["expires_at"]:
        state = "expired"
    return dict(state=state, currency=a["currency"], limit_minor=a["limit_minor"],
                issued_minor=a["issued_minor"], reserved_minor=a["reserved_minor"], expires_at=a["expires_at"],
                remaining_minor=a["limit_minor"] - a["issued_minor"] - a["reserved_minor"])


def _request(a: dict, op: dict) -> Request:
    return Request(
        operation=op["kind"], operation_id=op["operation_id"], authorization_id=a["authorization_id"],
        agent_id=a["agent_id"], owner_hash=a["owner_hash"], merchant=a["merchant"], card_ref=a["card_ref"],
        limit_minor=a["limit_minor"], expires_at=a["expires_at"], currency=a["currency"],
        authorization_ref=None if op["kind"] == "create" else a["authorization_ref"],
        purchase_id=op.get("purchase_id"), amount_minor=op.get("amount_minor"), facts_digest=op.get("facts_digest"),
    )


async def _entry(a: dict, operation_id: str) -> Entry:
    _require(type(operation_id) is str and bool(re.fullmatch(r"vop_[0-9a-f]{32}", operation_id)))
    op = await database.fetch_one(_OPERATION, dict(authorization_id=a["authorization_id"], operation_id=operation_id))
    _require(op is not None)
    return Entry(_request(a, dict(op)), op["status"], op["review_expires_at"])


async def operation(scope: Scope, operation_id: str) -> Entry:
    return await _entry(await _authorization(scope), operation_id)


async def _start(req: Request, review: Review | None, now: int) -> None:
    result = await database.fetch_one(_START, dict(
        operation_id=req.operation_id, authorization_id=req.authorization_id, kind=req.operation,
        purchase=req.purchase_id, amount=req.amount_minor, digest=req.facts_digest, now=now,
        review=review.review_id if review else None, rail=review.rail_purchase_id if review else None,
        deadline=review.expires_at if review else None))
    # An order can never be reserved on a second authorization. Roll back
    # even a successful parent insert or limit reservation on this conflict.
    _require(result is not None)


async def start(scope: Scope, review: Review, *, purchase_id: str, facts_digest: str, merchant: str,
                card_ref: str, currency: str, amount_minor: int, consent_digest: str | None = None,
                limit_minor: int | None = None, expires_at: int | None = None) -> Request:
    """Create with an explicit grant, or draw only against a matching existing grant.

    The coordinator holds the authenticated purchase lock around this call.
    A successful return becomes one send only after the outer commit.
    """
    create = consent_digest is not None
    values = scope.params()
    _require(type(review) is Review and type(review.rail_purchase_id) is str and type(review.review_id) is str
             and bool(re.fullmatch(r"ap_[0-9a-f]{24}", review.rail_purchase_id))
             and bool(re.fullmatch(r"scr_[0-9a-f]{32}", review.review_id))
             and type(review.expires_at) is int and 0 < review.expires_at < 2**53)
    op_id = "vop_" + secrets.token_hex(16)
    async with database.transaction():
        if create:
            _require(type(consent_digest) is str and bool(re.fullmatch(r"[0-9a-f]{64}", consent_digest)))
            alias = None
        else:
            _require(limit_minor is None and expires_at is None)
            a = await _authorization(scope, lock=True)
            _require((a["merchant"], a["card_ref"], a["currency"]) == (merchant, card_ref, currency))
            alias, limit_minor, expires_at = a["authorization_ref"], a["limit_minor"], a["expires_at"]
        now = _now()
        _require(now < review.expires_at)
        req = Request(**values, operation="create" if create else "draw", operation_id=op_id, card_ref=card_ref,
                      merchant=merchant, currency=currency, amount_minor=amount_minor, purchase_id=purchase_id,
                      facts_digest=facts_digest, authorization_ref=alias, limit_minor=limit_minor, expires_at=expires_at)
        validate_request(req, now=now)
        if create:
            result = await database.fetch_one(_CREATE, {
                **values, "card": card_ref, "consent": consent_digest, "merchant": merchant,
                "currency": currency, "ceiling": limit_minor, "amount": amount_minor, "expiry": expires_at, "now": now,
            })
        else:
            result = await database.fetch_one(_RESERVE, dict(authorization_id=scope.authorization_id,
                                                             amount=amount_minor, now=now))
        _require(result is not None)
        await _start(req, review, now)
        return req


async def stop(scope: Scope) -> Request | None:
    """Freeze new draws and revoke a known root, even during a held draw.

    A pending create has no root yet. Repeat after its verified result.
    An expired grant may still need revocation. A previously sent revoke
    can only be read back, never duplicated.
    """
    async with database.transaction():
        a = await _authorization(scope, lock=True)
        if a["state"] in ("declined", "revoked"):
            return None
        now = _now()
        await database.execute(_STOP, dict(authorization_id=scope.authorization_id, now=now))
        if a["authorization_ref"] is None or await database.fetch_one(_REVOKE, dict(authorization_id=scope.authorization_id)):
            return None
        req = _request(a, dict(kind="revoke", operation_id="vop_" + secrets.token_hex(16)))
        validate_request(req, now=now)
        await _start(req, None, now)
        return req


async def claim_write(req: Request) -> bool:
    """Consume the one write opportunity before I/O. False means the winner must decline locally.

    Only a newly committed reservation has status sending. Unknown is the
    durable may-have-sent state, including a crash before the network call.
    Losing callers raise Conflict and must never release the winner's hold.
    """
    _require(not database.connection()._transaction_stack)
    validate_request(req, now=_now(), reconciliation=True)
    scope = Scope(req.agent_id, req.owner_hash, req.authorization_id)
    async with database.transaction():
        grant = await _authorization(scope, lock=True)
        entry = await _entry(grant, req.operation_id)
        now = _now()
        _require(entry.request == req and entry.status == "sending")
        if req.operation == "revoke":
            _require(grant["state"] == "revoking" and grant["authorization_ref"] == req.authorization_ref)
            eligible = True
        else:
            _require(grant["reserved_minor"] == req.amount_minor)
            expected = "pending" if req.operation == "create" else "active"
            _require(grant["state"] in (expected, "revoking"))
            eligible = grant["state"] == expected and now < min(entry.review_expires_at, req.expires_at)
        row = await database.fetch_one(_CLAIM, dict(authorization_id=req.authorization_id,
                                                    operation_id=req.operation_id, now=now))
        _require(row is not None)
        return eligible


async def record(req: Request, response: Response) -> str:
    """Record validated observations only. Malformed results leave the hold intact.

    A late issuance consumes budget even when the review has expired or a
    revocation was requested. The credential is never returned to a caller.
    """
    scope = Scope(req.agent_id, req.owner_hash, req.authorization_id)
    async with database.transaction():
        a = await _authorization(scope, lock=True)
        entry = await _entry(a, req.operation_id)
        now = _now()
        checked_response(req, response, now=now)
        _require(req == entry.request)
        if entry.status in ("issued", "declined", "revoked"):
            # Concurrent provider reads can finish out of order. A stale pending
            # answer is harmless. A different terminal outcome or credential
            # must stop future draws without rewriting historical spend.
            if response.status in ("issued", "declined", "revoked"):
                saved = await database.fetch_one(_OPERATION, dict(
                    authorization_id=req.authorization_id, operation_id=req.operation_id))
                if (entry.status != response.status or saved["credential_ref"] != response.credential_ref
                        or (response.authorization_ref is not None
                            and response.authorization_ref != a["authorization_ref"])):
                    logging.getLogger(__name__).error("vic_conflicting_terminal_outcomes")
                    if (req.operation == "create" and entry.status == "declined"
                            and response.status == "issued" and a["authorization_ref"] is None):
                        # A stop while creation was pending can also have closed
                        # this grant locally. Preserve the declined operation.
                        # Count the late exposure and retain only the alias needed
                        # for stop(). A provider-revoked grant keeps its alias.
                        try:
                            changed = await database.fetch_one(_LATE_CREATE, dict(
                                authorization_id=req.authorization_id, now=now,
                                amount=req.amount_minor, alias=response.authorization_ref))
                        except Exception:
                            # Unique constraint details can include the vault alias.
                            changed = None
                        _require(changed is not None)
                    else:
                        await database.execute(_STOP, dict(authorization_id=req.authorization_id, now=now))
                    return "conflict"
            return entry.status
        status = response.status
        if status == "pending" or (req.operation == "revoke" and status == "declined"):
            status = "unknown"
        if status == "unknown" and entry.status == "challenge":
            return "challenge"
        if status == "issued" and entry.status == "challenge":
            _require(response.passkey_verified)
        key = dict(authorization_id=req.authorization_id, now=now)
        if status == "revoked":
            # The operation records the remote result once. An unresolved
            # draw is a separate exposure, even after root revocation.
            _require(await database.fetch_one(_CLOSED, key) is not None)
        if status in ("issued", "declined"):
            state = "revoking" if a["state"] == "revoking" else "active"
            if state == "revoking" and req.operation == "draw":
                # Grant lock serializes both possible settlement orders.
                revoke = await database.fetch_one(_REVOKE, dict(authorization_id=req.authorization_id))
                if revoke and revoke["status"] == "revoked":
                    state = "revoked"
            if status == "declined" and req.operation == "create":
                state = "revoked" if state == "revoking" else "declined"
            settled = await database.fetch_one(_SETTLE, {
                **key, "state": state, "amount": req.amount_minor,
                "issued": req.amount_minor if status == "issued" else 0,
                "alias": a["authorization_ref"] or response.authorization_ref,
            })
            _require(settled is not None)
        changed = await database.fetch_one(_OBSERVE, {
            **key, "operation_id": req.operation_id, "status": status,
            "credential": response.credential_ref, "challenge": response.challenge_ref,
        })
        _require(changed is not None)
        return status


_BY_PURCHASE = """
    SELECT o.authorization_id, o.operation_id FROM vic_operations o
      JOIN vic_authorizations a ON a.authorization_id = o.authorization_id
     WHERE o.purchase_id = :purchase AND a.agent_id = :agent AND a.owner_hash = :owner
"""


async def find_purchase(*, agent_id: str, owner_hash: str, purchase_id: str) -> Entry | None:
    """Recover an order's single idempotency key even if the response was lost."""
    _require(type(purchase_id) is str and bool(re.fullmatch(r"pp_[0-9a-f]{24}", purchase_id)))
    row = await database.fetch_one(_BY_PURCHASE, dict(purchase=purchase_id, agent=agent_id, owner=owner_hash))
    if row is None:
        return None
    return await operation(Scope(agent_id, owner_hash, row["authorization_id"]), row["operation_id"])


async def find_revoke(scope: Scope) -> Entry | None:
    a = await _authorization(scope)
    op = await database.fetch_one(_REVOKE, dict(authorization_id=scope.authorization_id))
    return await _entry(a, op["operation_id"]) if op is not None else None


# --- Recovery without a buyer (jobs/vic_recovery) ----------------------------------------------------------------

_OPEN = """
    SELECT a.agent_id, a.owner_hash, o.authorization_id, o.operation_id FROM vic_operations o
      JOIN vic_authorizations a ON a.authorization_id = o.authorization_id
     WHERE o.status IN ('sending','unknown','challenge') AND o.updated_at <= :settled
       AND (o.status <> 'challenge' OR o.updated_at >= :challenge_floor)
       AND (o.status <> 'sending' OR a.state = 'revoking')
     ORDER BY o.updated_at, o.operation_id LIMIT :limit
"""
_ATTENTION = """
    SELECT COALESCE(SUM(CASE WHEN status IN ('sending','unknown') AND created_at <= :stale THEN 1 ELSE 0 END), 0)
               AS stale_unknown,
           COALESCE(SUM(CASE WHEN status = 'challenge' AND updated_at < :challenge_floor THEN 1 ELSE 0 END), 0)
               AS old_challenge
      FROM vic_operations WHERE status IN ('sending','unknown','challenge')
"""


async def open_operations(*, settled_before: int, challenge_since: int, limit: int) -> list[tuple[Scope, str]]:
    """Operations whose outcome a read could still settle, oldest change first: unknown ones; challenges still
    within `challenge_since` (an unchanged challenge read leaves updated_at alone, and the passkey link dies
    after 15 minutes, so an older one cannot move); `sending` only once its grant is frozen (`revoking`), the
    rule recover() keeps so a live claim's pre-send window is never read. Nothing changed after
    `settled_before` (a write may still be answering)."""
    _require(all(type(v) is int for v in (settled_before, challenge_since, limit)) and 0 < limit <= 500)
    rows = await database.fetch_all(_OPEN, dict(settled=settled_before, challenge_floor=challenge_since,
                                                limit=limit))
    return [(Scope(r["agent_id"], r["owner_hash"], r["authorization_id"]), r["operation_id"]) for r in rows]


async def attention(*, stale_before: int, challenge_since: int) -> dict:
    """Counts for an operator: holds still unknown since `stale_before`, challenges too old to move."""
    row = await database.fetch_one(_ATTENTION, dict(stale=stale_before, challenge_floor=challenge_since))
    return dict(stale_unknown=int(row["stale_unknown"]), old_challenge=int(row["old_challenge"]))

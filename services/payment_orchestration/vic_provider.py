"""Internal port for reusable Visa authorizations. No production transport.

A future approved adapter must verify the provider's response independently
and reconstruct its binding to the request. Echoing the outbound request
without that verification would provide no protection against a swapped
response. All provider secrets stay behind opaque vault aliases. An issued
credential is evidence of issuance only, never of payment or checkout success.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, Protocol


@dataclass(frozen=True, slots=True, repr=False)
class Request:
    """One immutable operation, including the first order on creation.

    The operation ID is the provider idempotency key. The card reference
    and owner are server-derived keyed hashes. Amounts are integer cents
    and the authorization deadline is Unix time in seconds.
    """

    operation: Literal["create", "draw", "revoke"]
    operation_id: str
    authorization_id: str
    agent_id: str
    owner_hash: str
    card_ref: str
    merchant: str
    limit_minor: int
    expires_at: int
    currency: str
    authorization_ref: str | None = None
    purchase_id: str | None = None
    amount_minor: int | None = None
    facts_digest: str | None = None


@dataclass(frozen=True, slots=True, repr=False)
class Response:
    """A normalized provider observation, never a raw payload.

    'declined' requires definitive evidence that no credential was issued.
    Uncertain outcomes must stay pending for read-only reconciliation.
    """

    request: Request
    status: Literal["issued", "challenge", "pending", "unknown", "declined", "revoked"]
    authorization_ref: str | None = None
    credential_ref: str | None = None
    challenge_ref: str | None = None
    passkey_verified: bool = False


class VICProvider(Protocol):
    """No charge method. Reconcile is strictly a read, including after a challenge."""

    async def create_reusable(self, request: Request) -> Response: ...
    async def draw(self, request: Request) -> Response: ...
    async def revoke(self, request: Request) -> Response: ...
    async def reconcile(self, request: Request) -> Response: ...


def _match(pattern: str, value: object) -> bool:
    return type(value) is str and re.fullmatch(pattern, value) is not None


def _alias(value: object) -> bool:
    return _match(r"vault_[a-f0-9]{32}", value)


def _positive(value: object) -> bool:
    return type(value) is int and 0 < value < 2**53


def _merchant(value: object) -> bool:
    if type(value) is not str or len(value) > 253:
        return False
    labels = value.split(".")
    return (len(labels) >= 2 and labels[-1].isalpha()
            and all(_match(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels))


def validate_request(request: Request, *, now: int, reconciliation: bool = False) -> None:
    """Refuse malformed requests before dispatch. Expiry never blocks a read or revocation."""
    if (type(request) is not Request or type(reconciliation) is not bool or not _positive(now)
            or type(request.operation) is not str or request.operation not in ("create", "draw", "revoke")
            or not _match(r"vop_[a-f0-9]{32}", request.operation_id)
            or not _match(r"vau_[a-f0-9]{32}", request.authorization_id)
            or not _match(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}", request.agent_id)
            or not _match(r"[a-f0-9]{64}", request.owner_hash)
            or not _match(r"[a-f0-9]{64}", request.card_ref)
            or not _merchant(request.merchant)
            or not _positive(request.limit_minor) or not _positive(request.expires_at)
            or type(request.currency) is not str or request.currency != "USD"):
        raise ValueError("invalid VIC request")
    if request.operation == "create":
        if request.authorization_ref is not None:
            raise ValueError("invalid VIC request")
    elif not _alias(request.authorization_ref):
        raise ValueError("invalid VIC request")
    if request.operation == "revoke":
        if any(v is not None for v in (request.purchase_id, request.amount_minor, request.facts_digest)):
            raise ValueError("invalid VIC request")
    elif (not _match(r"pp_[a-f0-9]{24}", request.purchase_id)
          or not _match(r"[a-f0-9]{64}", request.facts_digest)
          or not _positive(request.amount_minor) or request.amount_minor > request.limit_minor
          or (not reconciliation and now >= request.expires_at)):
        raise ValueError("invalid VIC request")


def checked_response(request: Request, response: Response, *, now: int) -> Response:
    """Validate a provider observation for accounting, including late reads.

    The coordinator must withhold expired or revoked credentials. On any
    validation error preserve the reservation and reconcile by operation ID.
    """
    validate_request(request, now=now, reconciliation=True)
    if type(response) is not Response:
        raise ValueError("invalid VIC response")
    # Validate before equality. Python considers True == 1 and 1.0 == 1.
    validate_request(response.request, now=now, reconciliation=True)
    if (response.request != request or type(response.status) is not str
            or type(response.passkey_verified) is not bool):
        raise ValueError("invalid VIC response")
    auth = response.authorization_ref
    credential = response.credential_ref
    challenge = response.challenge_ref
    if auth is not None and (not _alias(auth) or (request.operation != "create" and auth != request.authorization_ref)):
        raise ValueError("invalid VIC response")
    if response.status == "issued":
        if (request.operation == "revoke" or not _alias(credential)
                or credential in (auth, request.authorization_ref) or challenge is not None
                or (request.operation == "create" and (auth is None or not response.passkey_verified))):
            raise ValueError("invalid VIC response")
    else:
        if (credential is not None or response.passkey_verified
                or (request.operation == "create" and auth is not None)):
            raise ValueError("invalid VIC response")
        if response.status == "challenge":
            if (request.operation == "revoke" or not _alias(challenge)
                    or challenge == request.authorization_ref or now >= request.expires_at):
                raise ValueError("invalid VIC response")
        elif challenge is not None:
            raise ValueError("invalid VIC response")
        elif response.status == "revoked":
            if request.operation != "revoke" or auth is None:
                raise ValueError("invalid VIC response")
        elif response.status not in ("declined", "pending", "unknown"):
            raise ValueError("invalid VIC response")
    return response

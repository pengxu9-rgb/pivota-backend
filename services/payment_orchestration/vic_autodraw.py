"""The limit draw's interface: what the A2A worker calls for a purchase paid from a buyer's reusable Visa limit.

PR 4 defines it and calls it; PR 5c implements it (its own switch, AGENPAS_VIC_AUTODRAW_ENABLED, is read there, never
here). Until then every function answers "no": nothing is eligible, nothing is drawn, nothing is released.

THE CONTRACT 5c MUST KEEP (the worker relies on each line; services/payment_orchestration/a2a_rail_worker.py,
"THE LIMIT DRAW"):

  eligible(row)   -> bool. Read only. `row` is the worker's claimed a2a_rail_purchases row (full, PII included: never
                     log or return it). True only when a credential for THIS purchase can be drawn now: a standing grant
                     of the row's owner (agent_id + agent_user_ref_hash) for its merchant and card, active, unexpired,
                     with capacity for the row's `quoted_total_minor`, OR (the buyer's own "Set a limit") the create for
                     this purchase is issued. False once this purchase has a declined or revoked VIC operation: the
                     worker asks again on every card-choice poll. Never raises (an exception reads as False).
  draw(row)       -> DrawResult. Called with the worker's write-ahead `vic.limit#draw` on the row. IDEMPOTENT PER
                     PURCHASE: a second call for the same row (a crash, an unseen answer, the next tick) returns the
                     first operation's outcome by a READ (vic_lifecycle.recover / recover_unattended), never a second
                     draw. The draw is for exactly the row's `quoted_total_minor`, in its currency, at its merchant; the
                     quote attestation is signed by vic_quote_signer.sign, which re-reads this row.
                       issued       a credential exists for this purchase; `credential` reads it (below)
                       declined     definitely none (over the limit, expired, revoked, another store): the purchase
                                    falls back to "Pay for this item" (the card choice)
                       unknown      not known yet: the write-ahead stays, the worker asks again later
                       not_eligible nothing was started: the worker waits (the row keeps its limit mode)
  DrawResult.credential -> a coroutine function returning a DrawnCredential. The worker never calls it: it hands it
                     to the transport (a2a_rail.relay_credential_to_checkout), which calls it once, inside the one
                     request that carries the card, and drops it. It must READ the drawn token from the token API
                     (GET by the journaled id, inside the payment path), check it is ACTIVE and this purchase's, and
                     return the four fields. It must not cache, log or store them.
  release_capacity(row) / revoke_drawn(row) -> "released" / "revoked", or NOT_AVAILABLE. Called once by the worker
                     when a drawn checkout FAILED with nothing submitted (vic_checkout.capacity_decision). Idempotent.
                     release_capacity returns the purchase's issued amount to the grant in our ledger; revoke_drawn
                     revokes THIS purchase's drawn child token only (never the grant's root). Neither exists on this base
                     (db/vic_authorizations has no un-issue; the broker revokes only a grant's root), so both answer
                     NOT_AVAILABLE and the worker logs the purchase for an operator.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping, Optional

ISSUED = "issued"
DECLINED = "declined"
UNKNOWN = "unknown"
NOT_ELIGIBLE = "not_eligible"
STATUSES = frozenset({ISSUED, DECLINED, UNKNOWN, NOT_ELIGIBLE})
NOT_AVAILABLE = "not_available"


@dataclass(frozen=True, slots=True, repr=False)
class DrawnCredential:
    """The drawn token as the checkout card is filled from it. Lives only inside the transport's one call.

    number       the token's 13..19 digit number (the DPAN)
    expiry_mmyy  "MMYY"
    davv         the 3-digit dynamic code (minted with dynamic_data_type DAVV); never a cryptogram
    brand        "visa"
    """

    number: str
    expiry_mmyy: str
    davv: str
    brand: str

    def __repr__(self) -> str:
        return "DrawnCredential(<withheld>)"

    def __reduce__(self):  # never pickled into a cache or a queue
        raise TypeError("DrawnCredential is not serialisable")


@dataclass(frozen=True, slots=True, repr=False)
class DrawResult:
    status: str
    credential: Optional[Callable[[], Awaitable[DrawnCredential]]] = None

    def __post_init__(self) -> None:
        if self.status not in STATUSES or (self.status == ISSUED) != (self.credential is not None):
            raise ValueError("invalid draw result")

    def __repr__(self) -> str:
        return f"DrawResult({self.status})"


async def eligible(row: Mapping[str, Any]) -> bool:
    """5c's. Until then nothing is eligible."""
    del row
    return False


async def draw(row: Mapping[str, Any]) -> DrawResult:
    """5c's. Until then nothing is drawn."""
    del row
    return DrawResult(NOT_ELIGIBLE)


async def release_capacity(row: Mapping[str, Any]) -> str:
    """5c's (or a ledger PR's). No un-issue exists in db/vic_authorizations on this base."""
    del row
    return NOT_AVAILABLE


async def revoke_drawn(row: Mapping[str, Any]) -> str:
    """5c's. The broker's revoke path targets the grant's root only; revoking a drawn child is not available."""
    del row
    return NOT_AVAILABLE

"""The buyer ends an A2A purchase they have not paid for yet (AGENPAS_BUYER_CANCEL_ENABLED, default off, read per request).

ONLY for the gateway's internal router (routes/agent_internal_commerce_purchases.py): `can_cancel` on its read, and its
`POST .../cancel`. Never in the public route, an event or a webhook.

WHY IT IS SAFE. Nothing is charged or ordered without a write to the rail, and the worker records every write on the row
BEFORE sending it (db/a2a_rail_ledger `mark_pending_write`), which needs the worker's claim. The cancel is one statement
that ends the row only while no write is recorded, and drops the claim: whichever commits first wins.
  * The cancel first: the worker's next write-ahead finds no claim, so it sends nothing (its "lost" path).
  * The write-ahead first: the cancel finds the pending write and changes nothing.
A limit purchase whose checkout is going out is refused by the same statement.
A payment token left on the row was never used to pay: it stays recorded, like on every ended purchase, and lapses.

It ends `expired` with `last_error_code` = `buyer_cancelled`: `expired` is the one ending every state before `paying` allows.
"""

from __future__ import annotations

import os
from typing import Any, Mapping, Optional

import db.a2a_rail_ledger as ledger

ENABLED_ENV = "AGENPAS_BUYER_CANCEL_ENABLED"
_TRUTHY = frozenset({"1", "true", "on", "yes"})

#: A write is out and its answer decides, in a moment: the same request again is right.
BUSY = "purchase_busy"
#: Payment may have begun, a person has to look, or the purchase ended some other way: never cancelled here.
TOO_LATE = "cancel_too_late"
#: The switch is off, or the purchase is on another rail.
UNAVAILABLE = "cancel_unavailable"


def enabled() -> bool:
    return (os.getenv(ENABLED_ENV) or "").strip().lower() in _TRUTHY


def cancelled(row: Mapping[str, Any]) -> bool:
    """This buyer's cancel is what ended the purchase (a repeat gets the same answer)."""
    return row.get("state") == "expired" and row.get("last_error_code") == ledger.BUYER_CANCELLED


def refusal(row: Mapping[str, Any]) -> Optional[str]:
    """Why this row cannot be cancelled right now: BUSY, TOO_LATE or None. Pure."""
    from services.payment_orchestration import a2a_rail_worker as worker

    if row.get("state") not in ledger.CANCEL_SOURCE_STATES or worker.held_for_a_person(row):
        return TOO_LATE
    if worker._rail_order_id(row) is not None or row.get("pending_write") in worker._VIC_WRITES:
        return TOO_LATE  # the order is at the rail, which can complete it whatever is written here
    if row.get("state") == "awaiting_authorization" and ledger.limit_mode(row):
        # A limit purchase gets here only with its checkout going out: whether it did is the worker's to settle.
        return TOO_LATE
    return BUSY if row.get("pending_write") else None


def offered(row: Mapping[str, Any]) -> bool:
    """The page may show the cancel. A write out for a moment does not hide it: the press is then asked again."""
    return refusal(row) in (None, BUSY)

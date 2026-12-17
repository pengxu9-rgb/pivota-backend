"""Reusable Visa limits at checkout (PR 4): the fence's buyer-side calls, the order outcome, and the capacity rule.
Dark: AGENPAS_VIC_CHECKOUT_ENABLED (exactly "1"). Off, nothing here writes, and every other path is as it was.

THE FENCE. A purchase is paid EITHER by the rail's one-time token OR by a draw on the buyer's limit, never both
(db/a2a_rail_ledger, "THE LIMIT FENCE"; the worker's side: a2a_rail_worker, "THE LIMIT DRAW").
  choose_limit(purchase_id, agent_id, owner_hash, options_text)  the page's "Set a spending limit" (5a's prepare):
      under the purchase's action guard (the same row lock and reconciliation check as the card confirmation), one
      compare-and-swap with the confirmation's own preconditions. After it the confirmation and the new-card request
      refuse, and the worker never mints. A confirmed card refuses it.
  release_limit(purchase_id, agent_id, owner_hash)  the limit's create was declined or expired: back to "Pay for this
      item", only while nothing is pending or drawn. Call it only when the VIC ledger says the create is declined or
      its passkey link expired (a released row never relays the create's credential, so a late approval only holds
      capacity the buyer can revoke on "Your limits"; it can never pay twice).

THE ORDER OUTCOME. checkout_outcome(purchase_id) -> {"status": "completed", "merchant_order_id", "total_minor",
  "currency"} | {"status": "failed", "reason"} | {"status": "checking"} (held for a person) | {"status": "pending"},
  or None (not a limit purchase, not found, not this owner's). Read from the row the worker writes: completed with the
  merchant's order number (None when it was withheld as card-shaped), failed with its code. No PII, no ids of the rail.

THE CAPACITY RULE (settle, called by the worker after every step on a limit purchase):
  - a drawn purchase whose checkout FAILED (the worker's `failed` is always a definite "nothing was submitted": every
    answer that leaves a charge possible is HELD in `paying` instead) gives its capacity back: the issued amount is
    released in our ledger (vic_autodraw.release_capacity) and THIS purchase's drawn child token is revoked
    (vic_autodraw.revoke_drawn). Never the grant's root: the buyer's limit stays.
  - a purchase COMPLETED keeps it (spent); a purchase still open, or held for a person (the setup unresolved, a
    payment-reached code, a confirm unseen), keeps it: a charge may exist, and only a person's close decides.
  - a purchase that was never drawn has nothing to give back.
  On this base neither port exists (db/vic_authorizations has no un-issue; the broker revokes only a grant's root),
  so both answer `not_available` and the purchase is logged at ERROR (`vic_limit_capacity_unreleased`) for an
  operator: the grant's capacity stays reduced by the failed order until then. That is the safe side (it can only
  refuse a later draw, never allow an extra one).
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, Mapping, Optional

from db import a2a_rail_ledger as ledger
from db import purchase_action_guard as action_guard
from db.database import database
from services.payment_orchestration import vic_autodraw
from services.payment_orchestration.purchase_reconciliation import needs_reconciliation

logger = logging.getLogger(__name__)

#: How long the fence's write waits for the purchase's row lock, on Postgres (the card confirmation's own wait).
LOCK_WAIT_MS = 2000
_RAIL_ID_RE = re.compile(r"^ap_[0-9a-f]{24}\Z")

CHOSEN, RELEASED, CLOSED, UNAVAILABLE = "chosen", "released", "closed", "unavailable"
RELEASE, KEEP, NOTHING_DRAWN, NOT_LIMIT = "release", "keep", "nothing_drawn", "not_limit"


def enabled() -> bool:
    return ledger.vic_checkout_enabled()


async def _guarded(purchase_id: str, agent_id: str) -> bool:
    """The purchase's action guard, locked inside the caller's transaction: True when the row may take a buyer action."""
    await ledger.bound_lock_waits(LOCK_WAIT_MS)
    guard = await action_guard.action_guard("a2a", purchase_id, agent_id, lock=True)
    return bool(guard) and guard["state"] == "quoting" and not needs_reconciliation("a2a", guard)


async def choose_limit(purchase_id: str, agent_id: str, owner_hash: str, *, options_text: str) -> str:
    """CHOSEN (now, or by an identical earlier call), CLOSED (the row moved on, a card is confirmed, the cards changed),
    or UNAVAILABLE (off, or a fault: nothing was written, the same call again is safe)."""
    if not enabled() or not _RAIL_ID_RE.match(str(purchase_id or "")):
        return UNAVAILABLE
    try:
        async with database.transaction():
            if not await _guarded(purchase_id, agent_id):
                return CLOSED
            if await ledger.choose_limit(purchase_id, agent_id, owner_hash, options_text=options_text) is not None:
                return CHOSEN
        row = await ledger.get_purchase_for_owner(purchase_id, agent_id, owner_hash)
        repeat = row is not None and ledger.limit_mode(row) and row.get("state") == "quoting"
        return CHOSEN if repeat else CLOSED
    except Exception as exc:  # noqa: BLE001 - never a 500; the type only
        logger.warning("vic_checkout: limit choice failed error_type=%s", type(exc).__name__)
        return UNAVAILABLE


async def release_limit(purchase_id: str, agent_id: str, owner_hash: str) -> str:
    """RELEASED (now, or it was not a limit any more while still waiting), CLOSED (a draw is pending or done, or the row
    moved on), UNAVAILABLE (off, or a fault)."""
    if not enabled() or not _RAIL_ID_RE.match(str(purchase_id or "")):
        return UNAVAILABLE
    try:
        async with database.transaction():
            if not await _guarded(purchase_id, agent_id):
                return CLOSED
            if await ledger.release_limit(purchase_id, agent_id, owner_hash) is not None:
                return RELEASED
        row = await ledger.get_purchase_for_owner(purchase_id, agent_id, owner_hash)
        waiting = (row is not None and not ledger.limit_mode(row) and row.get("state") == "quoting"
                   and not row.get("pending_write") and not row.get("payment_token_id"))
        return RELEASED if waiting else CLOSED
    except Exception as exc:  # noqa: BLE001
        logger.warning("vic_checkout: limit release failed error_type=%s", type(exc).__name__)
        return UNAVAILABLE


async def checkout_outcome(
    purchase_id: str, *, agent_id: Optional[str] = None, owner_hash: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """The order outcome of a limit purchase (see the module docstring). Owner-scoped when both scope values are given."""
    from services.payment_orchestration import a2a_rail_worker as worker

    if not _RAIL_ID_RE.match(str(purchase_id or "")):
        return None
    if agent_id is not None or owner_hash is not None:
        row = await ledger.get_purchase_for_owner(purchase_id, str(agent_id or ""), str(owner_hash or ""))
    else:
        row = await ledger.get_purchase_internal(purchase_id)
    if row is None or not ledger.limit_mode(row):
        return None
    state = row.get("state")
    if state == "completed":
        return {"status": "completed", "merchant_order_id": row.get("merchant_order_id"),
                "total_minor": row.get("final_total_minor"), "currency": row.get("currency")}
    if state in ledger.TERMINAL_STATES:
        return {"status": "failed", "reason": row.get("last_error_code") or row.get("refusal_reason") or state}
    if worker.held_for_a_person(row):
        return {"status": "checking"}
    return {"status": "pending"}


def capacity_decision(row: Optional[Mapping[str, Any]], *, drawn: bool) -> str:
    """The capacity rule (module docstring): RELEASE, KEEP, NOTHING_DRAWN or NOT_LIMIT. Pure."""
    from services.payment_orchestration import a2a_rail_worker as worker

    if not row or not ledger.limit_mode(row):
        return NOT_LIMIT
    if not drawn:
        return NOTHING_DRAWN
    if row.get("state") != "failed":
        return KEEP
    code = str(row.get("last_error_code") or "")
    segments = set(code.split(":"))
    if segments & (set(worker.held_checkout_codes()) | {worker.MONEY_RESULT_SEEN}) or worker.held_for_a_person(row):
        return KEEP  # never written by the worker on a failure; a person's close owns such a row
    return RELEASE


async def settle(row: Optional[Mapping[str, Any]], *, drawn: bool) -> str:
    """Apply the capacity rule once (the worker calls it after the step that ended the purchase). Never raises."""
    decision = capacity_decision(row, drawn=drawn)
    if decision != RELEASE:
        return decision
    purchase_id = str((row or {}).get("id") or "")
    answers = []
    for port in (vic_autodraw.release_capacity, vic_autodraw.revoke_drawn):
        try:
            answers.append(str(await port(row)))
        except Exception as exc:  # noqa: BLE001
            logger.warning("vic_checkout: capacity port raised purchase=%s error_type=%s", purchase_id, type(exc).__name__)
            answers.append("error")
    if answers != ["released", "revoked"]:
        logger.error("vic_limit_capacity_unreleased purchase=%s release=%s revoke=%s", purchase_id, *answers)
        return "unreleased"
    logger.warning("vic_checkout: drawn checkout failed; capacity released and child revoked purchase=%s", purchase_id)
    return "released"

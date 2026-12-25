"""ANOTHER CARD PAGE BECAUSE THE BUYER ASKS FOR ONE (the AgenPaz page's "Add card again").

A card that could not be verified on the provider's page may stay PENDING there for good: a Visa's failed check is told to the
buyer, on that page, and never to us (staging, 2026-12-25: PENDING for 28 minutes). The worker opens another page by itself only
over the provider's own FAILED, so such a purchase would wait until its time is over. The buyer knows better: they say so here.

The press is a mark on the purchase (`asked<k>`, a2a_rail_worker `_try_mark`) and makes it due at once. The worker then does what it does over
a FAILED one: it reads the cards first (an ACTIVE one is used, no page is opened), counts the page with its write-ahead, and asks
for the same kind of page. The buyer's presses and the provider's FAILED share one count, CARD_PAGE_RETRIES. Nothing is approved,
minted or charged on this step.

THE SWITCH is the worker's own for these pages, A2A_RAIL_CARD_RETRY_ENABLED, read here by the process that serves the buyer page:
off, nothing is offered and no press is taken. A press that was taken is honoured by the worker whatever the switch says there.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional

import db.a2a_rail_ledger as ledger
from services.payment_orchestration import a2a_rail_worker as worker
from services.payment_orchestration.purchase_reconciliation import needs_reconciliation

logger = logging.getLogger(__name__)

#: Refusals of a press (the internal route's codes).
CLOSED, BUSY = "card_page_closed", "purchase_busy"

#: How many more pages a purchase opens at most, whoever asks for them; and the switch.
MOST = worker.CARD_PAGE_RETRIES
enabled = worker.card_retry_enabled

#: What the page is told (`again`): the buyer may ask for another page, one is on its way, or this was the last one.
YES, ASKED, NO = "yes", "asked", "no"


def offer(row: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """`{"number": <pages asked for over an earlier one>, "again": "yes" | "asked" | "no"}` while the purchase waits on a card
    page; None otherwise, and with the switch off. A worker on the row does not say no: it is over in a moment. Pure but for the
    clock and the switch."""
    expires_at = worker._aware(row.get("buyer_action_expires_at"))
    if (not enabled()
            or row.get("state") != "needs_payment_method" or row.get("buyer_action_kind") != "card_binding"
            or not row.get("buyer_action_url") or not row.get("payment_method_id")
            or row.get("payment_token_id") or row.get("card_confirmed_at") is not None
            or row.get("contact_purged_at") is not None or ledger.limit_mode(row) or needs_reconciliation("a2a", row)
            or expires_at is None or expires_at <= datetime.now(timezone.utc)):
        return None
    number = worker._card_retries(row)
    if worker.card_page_asked(row) or row.get("pending_write") == worker._action(worker.ADD_METHOD):
        return {"number": number, "again": ASKED}
    return {"number": number, "again": YES if number < MOST else NO}


async def ask(purchase_id: str, agent_id: str, owner: str, number: int) -> Optional[str]:
    """Record the press of a buyer whose page showed `number`. Call it under the purchase's row lock. None when it is recorded, or
    when it is done already (a second tab, a repeat: a later page is open or on its way); else the refusal."""
    row = await ledger.get_purchase_for_owner(purchase_id, agent_id, owner)
    now = offer(row) if row is not None else None
    if now is None or number > now["number"]:
        return CLOSED
    if number < now["number"] or now["again"] == ASKED:
        return None
    if now["again"] == NO:
        return CLOSED
    if row.get("claimed_by") or row.get("pending_write"):
        return BUSY
    if await ledger.ask_for_card_page(row, code=worker.card_page_asked_code(row)) is None:
        return BUSY
    # WARNING, not INFO: prod drops module-logger INFO, and this is the audit line.
    logger.warning("a2a_card_page_again: buyer asked for another card page purchase=%s number=%d", purchase_id, number + 1)
    return None

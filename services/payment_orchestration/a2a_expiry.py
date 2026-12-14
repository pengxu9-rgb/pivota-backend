"""The A2A expiry sweep as the worker's tick runs it: which of the ledger's two statements, and what a fault may cost.

With the AgenPas consent gate off: the plain statement, nothing else read. On: the one that also reads the consents, so a purchase
that lapsed waiting for the card step's terms says so (db/a2a_rail_ledger `_EXPIRE_WITH_CONSENT_SQL`). That read runs in a
savepoint, and any fault of it (the table missing, a timeout, a cancel) falls back to the plain statement: the rows still end,
with the plain reason, and a caller's transaction goes on. Here and not in the ledger, which opens no transaction.
"""

from __future__ import annotations

import logging

import db.a2a_rail_ledger as ledger
from db.database import database
from services.payment_orchestration import purchase_consent

logger = logging.getLogger(__name__)


async def expire_overdue_purchases() -> int:
    if purchase_consent.gate_on():
        try:
            async with database.transaction():
                return await ledger.expire_overdue_purchases(with_consents=True)
        except Exception as exc:  # noqa: BLE001 - the rows still end, with the plain reason
            logger.warning("a2a_expiry: expiry sweep without the consents error_type=%s", type(exc).__name__)
    return await ledger.expire_overdue_purchases()

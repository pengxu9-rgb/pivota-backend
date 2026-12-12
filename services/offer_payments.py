"""Bound payment observations. These writes cannot authorize, retry or settle a purchase.

Each current sender uses a one-shot journal keyed by the purchase. A second
financial submission must get its own key if a future rail supports retries.
No provider payloads, buyer fields, click IDs or raw order IDs are persisted.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from datetime import datetime, timezone
from typing import Optional

from db.database import database
from services.payment_orchestration.rails import RAIL_EXECUTOR

logger = logging.getLogger(__name__)
_PREFIX = {"a2a": "ap_", "shop_pay": "sp_"}
_WORKER_FACTS = {"dispatched", "held", "failed", "declined", "rail_completed", "conflict"}

_INSERT = """
INSERT INTO offer_payment_facts
  (rail,rail_purchase_id,submission_key,fact,provider,executor,amount_minor,currency,occurred_at,receipt_key)
SELECT b.rail,b.rail_purchase_id,:submission_key,:fact,:provider,:executor,:amount_minor,:currency,:occurred_at,:receipt_key
FROM offer_checkout_bindings b
WHERE b.rail=:rail AND b.rail_purchase_id=:purchase
ON CONFLICT DO NOTHING
"""


def submission_key(rail: str, purchase: str) -> str:
    """One opaque local observation key per financial action, independent of transport replay."""
    return hashlib.sha256(f"offer-payment-v1/{rail}/{purchase}".encode()).hexdigest()


async def _insert(db, rail, purchase, fact, occurred_at, amount_minor=None, currency=None, receipt_key=None):
    await db.execute(_INSERT, {
        "rail": rail, "purchase": purchase, "submission_key": submission_key(rail, purchase),
        "fact": fact, "provider": rail, "executor": RAIL_EXECUTOR[rail],
        "amount_minor": amount_minor, "currency": currency, "occurred_at": occurred_at,
        "receipt_key": receipt_key,
    })


async def observe(rail: str, purchase: str, fact: str, *, occurred_at: Optional[datetime] = None,
                  amount_minor: Optional[int] = None, currency: Optional[str] = None) -> None:
    """Worker-only, best effort after the authoritative action. Never assert final payment here."""
    try:
        from services.offer_trace import enabled

        if (not enabled() or rail not in _PREFIX or fact not in _WORKER_FACTS
                or not re.fullmatch(_PREFIX[rail] + r"[0-9a-f]{24}", purchase)):
            return
        if (fact != "rail_completed" or type(amount_minor) is not int or not 0 < amount_minor < 2**63
                or not isinstance(currency, str) or not re.fullmatch("[A-Z]{3}", currency)):
            amount_minor, currency = None, None
        async with asyncio.timeout(0.25):
            await _insert(database, rail, purchase, fact, occurred_at or datetime.now(timezone.utc),
                          amount_minor, currency)
    except Exception as exc:  # A telemetry outage cannot change a payment or swallow cancellation.
        logger.warning("offer payment observation unavailable error_type=%s", type(exc).__name__)


async def shop_dispatch(key: Optional[str], started: datetime) -> None:
    """Extract only the local purchase ID from the sender's deterministic completion key."""
    match = re.fullmatch(r"pvt-(sp_[0-9a-f]{24})-complete", key) if isinstance(key, str) else None
    if match:
        await observe("shop_pay", match[1], "dispatched", occurred_at=started)

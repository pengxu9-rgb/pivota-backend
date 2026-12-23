"""A completed order's agent read. Keep shipment data out of confirmation, list and purchase events."""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Mapping

from services.payment_orchestration.a2a_purchase_view import merchant_order_url_is_allowed
from services.payment_orchestration.purchase_consent import without_order_link
from services.payment_orchestration.shipment_evidence import Grant

logger = logging.getLogger(__name__)

# Only adapter identities whose authority over the guest checkout has been proven
# belong here. In particular, nothing received by the diagnostic UCP webhook does.
APPROVED_SOURCES: frozenset[Grant] = frozenset()


def is_placed(body: Mapping[str, Any]) -> bool:
    """The order went through: completed, not held for a person, and nothing left for the buyer to do."""
    detail = body.get("detail") or {}
    return (body.get("state") == "completed" and body.get("rail_state") == "completed"
            and detail.get("state") == "completed"
            and not any(p.get("reconciliation_required") or p.get("retry_allowed") is False
                        or any(p.get(k) is not None for k in ("next_action", "buyer_step", "buyer_action",
                                                               "action", "card_choice", "hosted_url"))
                        for p in (body, detail)))


async def with_tracking(body: dict[str, Any]) -> dict[str, Any]:
    if body.get("rail") != "a2a":
        return body
    detail = body.get("detail") or {}
    result = dict(without_order_link(body))
    url = detail.get("merchant_order_status_url")
    if os.getenv("AGENPAZ_ORDER_TRACKING_ENABLED") != "1" or not is_placed(body):
        return result
    linked = merchant_order_url_is_allowed(url, detail.get("merchant_domain"))
    result["tracking"] = {
        "coverage": "store_link" if linked else "receipt_only",
        "order_state": "placed", "delivery_summary": "unknown", "packages": [],
    }
    if APPROVED_SOURCES and os.getenv("AGENPAZ_SHIPMENT_READ_ENABLED") == "1":
        # Failure of this optional local read cannot invalidate a confirmed receipt.
        try:
            from db.agenpaz_shipments import read_summary
            summary = await asyncio.wait_for(read_summary(body, APPROVED_SOURCES), timeout=0.35)
            if summary:
                result["tracking"] = summary
        except Exception as exc:
            logger.warning("shipment summary unavailable error_type=%s", type(exc).__name__)
    return result

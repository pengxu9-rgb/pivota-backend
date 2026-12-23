"""How to reach the store that sold a completed order, on the agent's own read of that one purchase.

`GET /agent/v2/commerce/purchases/{id}` alone carries it, as `store_support`, on a purchase of any rail:

    {"email"?: str, "page_url"?: str, "source": "store_page", "checked_at": "2026-01-31T09:00:00Z"}

with at least one of `email` and `page_url`. They are the store's own published contact, saved by
jobs/store_support_contact_refresh.py; db/store_support_contacts.py says what may be in them and for how long.

ABSENT, NEVER EMPTY. No key means there is nothing to give: the store publishes no contact we may pass on, we last
saw it too long ago, a person withheld it, or it could not be read just now. The agent then sends the buyer to the
store's order page and its confirmation email, as it does today.

AN ORDER THAT IS NOT PLACED CARRIES NONE: not placed yet, failed, held for a person, or with a step left to the buyer
(`order_tracking.is_placed`). Nor do the purchase list, the recent orders, the purchase events or the AgenPaz
page's internal read: the buyer page shows no outside link.

OFF UNLESS STORE_SUPPORT_CONTACT_READ_ENABLED IS ON; off, nothing is read and the body is returned as it came. It may go on
only while the gateway in front knows this key: an older one passes it to agents unchecked
(docs/runbooks/store_support_contacts.md has the order, and the order back).
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from services.payment_orchestration.order_tracking import is_placed

logger = logging.getLogger(__name__)

FLAG = "STORE_SUPPORT_CONTACT_READ_ENABLED"
#: The contact is an extra: it never holds up the receipt it is added to.
READ_TIMEOUT_S = 0.35


def is_enabled() -> bool:
    return str(os.getenv(FLAG) or "").strip().lower() in ("1", "true", "on", "yes")


async def with_store_support(body: dict[str, Any]) -> dict[str, Any]:
    store = (body.get("detail") or {}).get("merchant_domain")
    if not is_enabled() or not store or not is_placed(body):
        return body
    try:
        from db import store_support_contacts as contacts  # noqa: PLC0415 - only a placed order reads it

        contact = await asyncio.wait_for(contacts.contact_for(store), timeout=READ_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - an unreadable contact never costs the buyer the receipt
        logger.warning("store_support: contact not read error_type=%s", type(exc).__name__)
        return body
    return {**body, "store_support": contact} if contact else body

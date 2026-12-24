"""What the store's own cart charges for the exact item of an agent's preview, before anyone is asked to approve it.

One anonymous cart, for a public Shopify store only: the item and its quantity, no buyer, no address, no code, no
checkout. The answer is advisory. It never changes the previewed price, the buyer's maximum or whether the preview
succeeds, and nothing is stored. A cart that cannot be read, is late, or does not add up is `not_checked`: unknown, never
"no discount". Shipping and tax are not known here and are not claimed.

THE DIAL: AGENPAZ_PROMOTION_CART_CHECK_ENABLED (default off) on web, with AGENPAZ_PROMOTION_PREVIEW_ENABLED. The gateway
must say it can read the answer (`HEADER`): one that does not know the field would refuse the whole preview.
"""
from __future__ import annotations

import asyncio
import contextvars
from datetime import datetime, timezone
import logging
import os
import time
from typing import Any, Mapping, Optional

from services import pinned_fetch
from services.payment_orchestration import guest_cart, promotion_preview, shopify_cart, store_fetch_budget
from services.payment_orchestration import shopify_link_evidence as live
from services.payment_orchestration.pinned_store_transport import _PinnedTransport

logger = logging.getLogger(__name__)

FLAG = "AGENPAZ_PROMOTION_CART_CHECK_ENABLED"
HEADER = "X-Pivota-Cart-Check"
VERSION = "v1"
NOT_CHECKED = {"cart_check": {"status": "not_checked"}}


def wanted(request: Any) -> bool:
    return (os.getenv(FLAG) == "1" and promotion_preview.active() and request is not None
            and request.headers.getlist(HEADER) == [VERSION])


async def _cart(selection: live.Selection, market: str, agent_id: str, seconds: float) -> shopify_cart.Cart:
    host = selection.store.merchant_domain

    async def create(answered):
        addresses = await pinned_fetch.resolve_public_addresses(host)
        refused = pinned_fetch.refused_lb_ip_digests()
        if refused:
            await asyncio.to_thread(pinned_fetch._check_digests, addresses, refused)
        async with _PinnedTransport({host: addresses}) as transport:
            _, raw = await guest_cart._Session(transport, host).read(
                f"/api/{live._VERSION}/graphql.json",
                graphql=shopify_cart.request(selection.variant_id, selection.quantity, market))
            answered()
            return raw

    # The comparison lane: never the store requests kept for purchases, and charged before the store is asked.
    with store_fetch_budget.cart_comparison(agent_id):
        raw = await store_fetch_budget.metered(host, create, seconds)
    return shopify_cart.read(raw, variant_id=selection.variant_id, quantity=selection.quantity,
                             unit_minor=selection.unit_minor, currency=selection.currency, country=market)


async def check(selection: Optional[live.Selection], market: str) -> Mapping[str, Any]:
    """Never raises but on cancellation. Call it only when `wanted`."""
    started = time.monotonic()
    outcome = "unsupported"
    answer: Mapping[str, Any] = NOT_CHECKED
    caller = store_fetch_budget.scope.get()
    try:
        if (selection is not None and selection.product_key.startswith(guest_cart.SHOP_PREFIX)
                and caller and caller.agent_id and not caller.worker and not caller.diagnostic):
            # The same wait as the page's own offers, read beside it: a preview is no slower for both than for one.
            seconds = max(0.0, promotion_preview.seconds_left())
            async with asyncio.timeout(seconds):
                # An EMPTY context: a child of this one would share its database connection with the page's read, and
                # two budget transactions on one connection end each other (db/database.py).
                cart = await asyncio.get_running_loop().create_task(
                    _cart(selection, market, caller.agent_id, seconds), context=contextvars.Context())
            outcome = "discount" if cart.discount_minor else "no_discount"
            answer = {"cart_check": {
                "status": "checked", "source": "shopify_cart", "variant_id": selection.variant_id,
                "quantity": selection.quantity, "currency": selection.currency, "items_minor": cart.items_minor,
                "discount_minor": cart.discount_minor, "subtotal_minor": cart.items_minor - cart.discount_minor,
                "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}}
    except Exception as exc:  # noqa: BLE001 - an optional check: unknown, never a failed preview
        outcome = ("budget" if isinstance(exc, store_fetch_budget.StoreCheckRateLimited)
                   else "timeout" if isinstance(exc, TimeoutError) else "unverified")
    # WARNING, not INFO: production drops a module logger's INFO. Never the store, the item or an amount.
    logger.warning("agent_purchases: cart_check outcome=%s elapsed_ms=%d", outcome, (time.monotonic() - started) * 1000)
    return answer

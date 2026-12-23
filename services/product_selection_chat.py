"""What the buyer settles in the chat, for an item page (a product selection) that is already open.

AGENT_SELECTION_CHAT_CHOICE_ENABLED, default off, read per call, and only while AGENT_PRODUCT_SELECTION_ENABLED is on (the
selection table is hand-applied). Off, both functions do nothing and read nothing. No migration.

THE OPTION   The agent calls the partner create again with the same client_reference and the variant the buyer named in the
             chat (`chosen_in_chat`, the gateway's word; a variant that only came with the shared link is not one): the open
             page then shows that one (`said`). Agents repeat a call to read its status, so the SAME variant again changes
             nothing: it never undoes what the buyer picked on the page meanwhile. The chat's last word is the row's
             `suggested_variant_id`, so only another variant than that is news. Nothing after the buyer's approval.
THE PURCHASE An agent that opens the purchase itself (start_purchase with the product's link) has settled the item in the
             chat, so that buyer's open pages for the same product are closed (`close_open_pages`): two different options of
             one product could be approved and paid otherwise. A page the buyer already approved is left alone: its purchase
             is real. Best effort, after the purchase exists: it never fails or delays one that is open.

Neither opens, approves or prices anything, and the page's own approve is a compare-and-set on the row's version, which both
raise: whichever comes first, the buyer never pays for an option their page did not show.
"""

from __future__ import annotations

import logging
import os
import re
import time
from typing import Any, Mapping, Optional

import db.agent_product_selections as selections

logger = logging.getLogger(__name__)

ENABLED_ENV = "AGENT_SELECTION_CHAT_CHOICE_ENABLED"
_SELECTIONS_ENV = "AGENT_PRODUCT_SELECTION_ENABLED"  # routes/agent_product_selections.ENABLED_ENV
_TRUTHY = frozenset({"1", "true", "on", "yes"})
#: The end of `merchant_item_resolver.normalize_product_url`'s form, `<bare host><path, lower case>`; a page may be linked
#: under a collection or a language, and the selection holds the plain one.
_PRODUCT = re.compile(r"((?:[a-z0-9-]+\.)+[a-z]{2,63})(?:/[^/]+)*/products/([a-z0-9_-]{1,255})")


def enabled() -> bool:
    return all((os.getenv(name) or "").strip().lower() in _TRUTHY for name in (ENABLED_ENV, _SELECTIONS_ENV))


def first_data(chosen_in_chat: bool, variant_id: Optional[str]) -> Optional[dict]:
    """What a NEW selection starts with: the chat's word, so its page opens on that option."""
    return dict(selections.CHOSEN_IN_CHAT) if chosen_in_chat and variant_id is not None and enabled() else None


async def said(row: Mapping[str, Any], variant_id: Optional[str], *, now: int) -> Mapping[str, Any]:
    """`row` with the option the chat named now, or as it is (off, none named, no news, expired, approved or closed)."""
    if variant_id is None or variant_id == row["suggested_variant_id"] or not enabled():
        return row
    moved = await selections.choose_in_chat(
        selection_id=row["selection_id"], agent_id=row["agent_id"], variant_id=variant_id, now=now)
    # None: the row has moved past the choice since it was read. Answer it as it is now.
    return moved or await selections.read(selection_id=row["selection_id"], agent_id=row["agent_id"]) or row


async def close_open_pages(*, agent_id: str, agent_user_ref_hash: str, product: Optional[str]) -> None:
    """Close this buyer's open pages for `product` (`normalize_product_url`'s form). Never raises."""
    if not enabled():
        return
    named = _PRODUCT.fullmatch(product or "")
    if named is None:
        return
    try:
        closed = await selections.close_for_product(
            agent_id=agent_id, agent_user_ref_hash=agent_user_ref_hash, host=named[1], handle=named[2], now=int(time.time()))
    except Exception as exc:  # Driver errors may carry bind values: never log the raw error.
        logger.warning("product_selections: close after a purchase failed error_type=%s", type(exc).__name__)
        return
    if closed:
        logger.info("product_selections: closed after a purchase from the chat count=%d", closed)

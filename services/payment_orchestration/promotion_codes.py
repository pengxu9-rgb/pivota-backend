"""Keep the code a store prints on the product page an agent is reading. Server side only.

The code goes to `observed_store_offers` as an unverified merchant_published row, through the crawl's own writer, so its
opt-outs, kinds and retention apply. No extra store request is made, nothing here is tried on a cart, and nothing reaches
the agent's answer, a price, a limit or a buyer page.

Off unless AGENPAZ_PROMOTION_CODE_KEEP_ENABLED=1 (and the preview itself is on). Rows expire only where retention runs,
at the end of the external-referral-refresh job: do not turn this on while that job is paused
(docs/runbooks/deal_code_capture_write.md).
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
import contextvars
from dataclasses import dataclass, field
import logging
import os
import time

from services.payment_orchestration import page_currency

logger = logging.getLogger(__name__)

FLAG = "AGENPAZ_PROMOTION_CODE_KEEP_ENABLED"

# Per web process. A code stored within the hour costs no database work. A sighting that is dropped (a full queue) or
# fails is forgotten, so the next read of the page tries again.
RESEEN_SECONDS = 3600
MAX_SEEN = 2048
MAX_PENDING = 2
WRITE_TIMEOUT_SECONDS = 5.0
MAX_NEW_ROWS_PER_HOUR = 100
MAX_NEW_ROWS_PER_HOST_PER_HOUR = 10

_seen: OrderedDict[tuple, float] = OrderedDict()
_new_rows: deque[tuple[float, str]] = deque()
_pending: set[asyncio.Task] = set()


@dataclass(frozen=True)
class PageCodes:
    codes: tuple = field(default=(), repr=False)
    currency: str | None = None  # stated by the page: None when it states none, "" when its statements disagree


def enabled() -> bool:
    return os.getenv(FLAG) == "1"


def read(raw: str | bytes) -> PageCodes:
    """The page's codes that state a discount and that the crawl writer would accept. CPU bound and capped: call it in a
    thread, under the caller's time limit."""
    from services import deal_code_capture, deal_code_capture_writer as writer

    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    if text.count("<") > 20000:  # the storefront reader's own limit
        return PageCodes()
    found, _ = deal_code_capture._page_codes(deal_code_capture._scan(text))
    codes = tuple(c for c in found if c.kind and writer.storable(c))
    return PageCodes(codes, _page_currency(text)) if codes else PageCodes()


def _page_currency(text: str) -> str | None:
    """The one currency the page states; None when it states none, "" when it is unreadable or they disagree. The
    currency the agent asked for is not evidence."""
    stated = page_currency.stated(text)
    return None if not stated else stated.pop() if len(stated) == 1 else ""


def _take_slot(seller: str) -> str | None:
    now = time.monotonic()
    while _new_rows and _new_rows[0][0] <= now - 3600:
        _new_rows.popleft()
    if len(_new_rows) >= MAX_NEW_ROWS_PER_HOUR:
        return "skipped_run_cap"
    if sum(1 for _, host in _new_rows if host == seller) >= MAX_NEW_ROWS_PER_HOST_PER_HOUR:
        return "skipped_host_cap"
    _new_rows.append((now, seller))
    return None


def _release_slot(seller: str) -> None:
    for i in range(len(_new_rows) - 1, -1, -1):
        if _new_rows[i][1] == seller:
            del _new_rows[i]
            return


async def _write(codes: list, keys: list, url: str, market: str, currency: str) -> None:
    """One code at a time, so a failure or a cap settles that code's slot and memory and no other's."""
    from services import deal_code_capture_writer as writer

    unsettled = list(keys)
    taken: list[str] = []
    refused: list[str] = []

    def take(seller: str) -> str | None:
        reason = _take_slot(seller)
        (refused if reason else taken).append(seller)
        return reason

    def release(seller: str) -> None:
        taken.remove(seller)
        _release_slot(seller)

    try:
        async with asyncio.timeout(WRITE_TIMEOUT_SECONDS):
            for captured, key in zip(codes, keys):
                taken.clear()
                refused.clear()
                written = await writer.record([captured], url=url, final_url=url, market=market,
                                              page_currency=currency, deal_id_prefix=writer.LIVE_READ_DEAL_ID_PREFIX,
                                              take_slot=take, release_slot=release)
                if written:
                    taken.clear()  # spent on a stored row
                    if not refused:
                        unsettled.remove(key)
                for seller in list(taken):
                    release(seller)
    except Exception as exc:  # noqa: BLE001 - advisory storage never reaches the request that saw the page
        logger.warning("agent_purchases: promotion code keep failed: %s", type(exc).__name__)
    finally:
        for seller in list(taken):  # interrupted inside an insert
            release(seller)
        for key in unsettled:
            _seen.pop(key, None)


def keep(page: PageCodes, *, url: str, market: str) -> None:
    """Queue the write in an EMPTY context: its own pooled connection, none of the request's agent or transaction, and
    no wait for the caller. `url` is the page as served (store reads never follow a redirect)."""
    from services import deal_code_capture_writer as writer

    # Without the page's own currency as evidence of the market, the row could never be tried on a cart: not kept.
    if not page.codes or not writer.market_evidence(market, page.currency) or len(_pending) >= MAX_PENDING:
        return
    now = time.monotonic()
    seller = writer.seller_id_for(url)
    fresh, keys = [], []
    for captured in page.codes:
        key = (seller, market, captured.code)
        at = _seen.get(key)
        if at is None or now - at >= RESEEN_SECONDS:
            _seen[key] = now
            _seen.move_to_end(key)
            fresh.append(captured)
            keys.append(key)
    while len(_seen) > MAX_SEEN:
        _seen.popitem(last=False)
    if not fresh:
        return
    task = asyncio.get_running_loop().create_task(_write(fresh, keys, url, market, page.currency),
                                                  context=contextvars.Context())
    _pending.add(task)
    task.add_done_callback(_pending.discard)

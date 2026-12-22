"""Keep the code a store prints on the product page an agent is reading. Server side only.

The agent learns at most that a code offer exists (`with_code_offer`); the code goes to `observed_store_offers` as an
unverified merchant_published row, through the crawl's own writer, so its opt-outs, kinds and retention apply. No
extra store request is made, nothing here is tried on a cart, and nothing reaches a price, a limit or a buyer page.

Off unless AGENPAZ_PROMOTION_CODE_KEEP_ENABLED=1 (and the preview itself is on). Rows expire only where retention runs,
at the end of the external-referral-refresh job: do not turn this on while that job is paused
(docs/runbooks/deal_code_capture_write.md).
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
import contextvars
import logging
import os
import re
import time

logger = logging.getLogger(__name__)

FLAG = "AGENPAZ_PROMOTION_CODE_KEEP_ENABLED"

# Per web process. A page read again within the hour costs no database work, and a full queue drops the sighting:
# the store prints it again on the next read.
RESEEN_SECONDS = 3600
MAX_SEEN = 2048
MAX_PENDING = 2
WRITE_TIMEOUT_SECONDS = 5.0
MAX_NEW_ROWS_PER_HOUR = 200
MAX_NEW_ROWS_PER_HOST_PER_HOUR = 20

_seen: OrderedDict[tuple, float] = OrderedDict()
_new_rows: deque[tuple[float, str]] = deque()
_pending: set[asyncio.Task] = set()

# The hint claims an offer is on show now, for an online order. A line (or the line beside it) that dates it, ends it or
# ties it to another channel supports no such claim. The code itself is still kept: a cart decides later.
_NOT_CLAIMABLE = re.compile(
    r"\b(?:expire[sd]?|ends?|ended|ending|until|through|thru|no longer|starts?|starting|begins?|coming soon|"
    r"in[- ]?stores?|in (?:our|the) app|app only|retail)\b", re.I)


def enabled() -> bool:
    return os.getenv(FLAG) == "1"


def read(raw: str | bytes) -> list:
    """The page's codes that the crawl writer would accept. CPU bound: call it in a thread."""
    from services import deal_code_capture, deal_code_capture_writer as writer

    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    return [c for c in deal_code_capture.capture_codes(text) if writer.storable(c)]


def _shown_line(code: str, lines: list[str], market: str) -> str | None:
    """The visible line, as the storefront reader saw it, that shows this code and that nothing around it takes back."""
    from services.payment_orchestration import promotion_hints as hints

    token = re.compile(r"(?<![\w-])" + re.escape(code) + r"(?![\w-])")
    for i, line in enumerate(lines):
        if not token.search(line):
            continue
        lowered = line.lower()
        if (hints._REJECT.search(lowered)
                or any(hints._COUNTRIES[m[1]] != market for m in hints._REGION.finditer(lowered))
                or any(_NOT_CLAIMABLE.search(near) for near in lines[max(0, i - 1):i + 2])):
            continue
        return lowered
    return None


def with_code_offer(offers: list[dict], codes: list, lines: list[str], *, currency: str, market: str) -> list[dict]:
    """Add one `coupon` offer when the page shows a code and no offer read from it says so. Never the code or its
    advertised value. It always carries `exclusions`: we know a code exists, not every term it has."""
    from services.payment_orchestration import promotion_hints as hints
    from utils.money import agreed_minor_exponent

    if len(offers) >= 8 or any(o["kind"] == "coupon" or "code" in o.get("restrictions", ()) for o in offers):
        return offers
    for captured in codes:
        line = _shown_line(captured.code, lines, market)
        if line is None:
            continue
        offer = {"kind": "coupon"}
        found = {name for name in ("first_order", "member", "payment", "subscription", "limited_time")
                 if re.search(r"\b(?:" + hints._RESTRICTIONS[name] + r")\b", line)}
        found |= {name for hint, name in (("new_customer_only", "first_order"), ("segment_limited", "member"))
                  if hint in captured.hints}
        if hints._REGION.search(line):
            found.add("region")
        if captured.min_subtotal is not None and hints._SYMBOLS.get(captured.min_subtotal_symbol) == currency:
            try:
                offer.update(threshold_minor=hints._minor(captured.min_subtotal, agreed_minor_exponent(currency)),
                             boundary="unknown")
            except (ValueError, TypeError):
                pass  # not stated: `exclusions` below says there are terms
        offer["restrictions"] = ["code", *sorted(found), "exclusions"]
        return offers + [offer]
    return offers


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


async def _write(codes: list, url: str, market: str, currency: str) -> None:
    from services import deal_code_capture_writer as writer

    try:
        async with asyncio.timeout(WRITE_TIMEOUT_SECONDS):
            await writer.record(codes, url=url, final_url=url, market=market, page_currency=currency,
                                deal_id_prefix=writer.LIVE_READ_DEAL_ID_PREFIX,
                                take_slot=_take_slot, release_slot=_release_slot)
    except Exception as exc:  # noqa: BLE001 - advisory storage never reaches the request that saw the page
        logger.warning("agent_purchases: promotion code keep failed: %s", type(exc).__name__)


def keep(codes: list, *, url: str, market: str, currency: str) -> None:
    """Queue the write in an EMPTY context: its own pooled connection, none of the request's agent or transaction, and
    no wait for the caller. `url` is the page as served (store reads never follow a redirect)."""
    from services import deal_code_capture_writer as writer

    # A row whose currency does not prove its market can never be tried on a cart, so a live read does not keep it.
    if not codes or not writer.market_evidence(market, currency) or len(_pending) >= MAX_PENDING:
        return
    now = time.monotonic()
    seller = writer.seller_id_for(url)
    fresh = []
    for captured in codes:
        key = (seller, market, captured.code)
        at = _seen.get(key)
        if at is None or now - at >= RESEEN_SECONDS:
            _seen[key] = now
            _seen.move_to_end(key)
            fresh.append(captured)
    while len(_seen) > MAX_SEEN:
        _seen.popitem(last=False)
    if not fresh:
        return
    task = asyncio.get_running_loop().create_task(_write(fresh, url, market, currency),
                                                  context=contextvars.Context())
    _pending.add(task)
    task.add_done_callback(_pending.discard)

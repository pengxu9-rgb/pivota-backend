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
from dataclasses import dataclass, field
import logging
import os
import re
import time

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

# The hint is one closed line shape, like the storefront reader's: a stated discount, its code, and only words that add
# no term we would have to pass on. Any other word, a number that is not the discount or an amount of money, a date, a
# market or an audience we do not know leaves the line unread. The rest of the promo region the code sits in must read
# as plainly, because a store often prints the condition beside it. The code itself is still kept: a cart decides later.
_PLAIN_WORDS = frozenset("""a all an and any apply applied at automatically checkout code coupon customer customers
discount enjoy enter entire everything extra family first for free from get in more new now of off on online or order orders
our over promo purchase purchases returns save shipping shop sitewide spend standard storewide take the to up use using
voucher welcome when with you your""".split())
_BENEFIT_OR_MONEY = re.compile(r"(?<![\w.,])(?:\d{1,3} ?%|[$\u00a3\u20ac] ?\d{1,3}(?:,\d{3})*(?:\.\d{2})?)(?:\+|(?![\w,%]|\.\d))"
                               r"|(?<![\w.,])[$\u00a3\u20ac] ?\d{4,6}(?:\.\d{2})?(?![\w,%]|\.\d)")
_BARE_OVER = re.compile(r"\bover\b(?! ?[$\u00a3\u20ac]\d)")
_PLAIN_TEXT = re.compile(r"[A-Za-z\s.,!:;&'\u2019\"\u201c\u201d()|\u2022\u2013\u2014/-]*")
_FIRST_ORDER = re.compile(r"\bfirst\b|\bnew customers?\b")
# A neighbouring line that ends, dates or limits the offer takes the claim back.
_TAKEN_BACK = re.compile(
    r"\b(?:expire[sd]?|end(?:s|ed|ing)?|until|through|thru|over(?! ?[$\u00a3\u20ac])|start(?:s|ing)?|begins?|coming soon|sold out|valid|only|"
    r"not|no|except|exclud\w*|in[- ]?stores?|app|jan\w*|feb\w*|mar(?:ch)?|apr\w*|may|june?|july?|aug\w*|sept?\w*|"
    r"vip|members?|students?|teachers?|military|wholesale|trade|subscri\w*|sign[- ]?up|refer\w*|boutique|register|"
    r"canad\w*|uk|british|britain|eu|europe\w*|german\w*|france|french|austral\w*|zealand|japan\w*|korea\w*|singapore\w*|"
    r"oct\w*|nov\w*|dec\w*|(?:mon|tues?|wednes|thurs?|fri|satur|sun)day)\b|\d{1,2}[/.]\d{1,2}", re.I)
MAX_HINT_LINES = 20
# What the page itself says its prices are in. The request's currency is what the agent asked for, not evidence.
_SCRIPT_CURRENCY = re.compile(
    r""""priceCurrency"\s{0,9}:\s{0,9}"([A-Za-z]{3})"|"""
    r"""\bShopify\.currency\s{0,9}=\s{0,9}\{\s{0,9}"active"\s{0,9}:\s{0,9}"([A-Za-z]{3})\"""")
# A tag that states it: <meta property="og:price:currency" content="USD">, or schema.org microdata on any element,
# <meta itemprop="priceCurrency" content="USD"> or <span itemprop="priceCurrency">USD</span>.
_CURRENCY_NAME = re.compile(r"""\b(?:og|product):price:currency\b|\bitemprop\s{0,9}=\s{0,9}["']?priceCurrency\b""", re.I)
_TAG_CONTENT = re.compile(r"""\scontent\s{0,9}=\s{0,9}(?:"([^"]{0,40})"|'([^']{0,40})'|([^\s"'>]{1,40}))""", re.I)
_TAG_SPAN = 300


@dataclass(frozen=True)
class PageCodes:
    codes: tuple = field(default=(), repr=False)
    currency: str | None = None  # stated by the page: None when it states none, "" when its statements disagree
    offer: dict | None = None  # what the agent may hear; never a code or a value


def enabled() -> bool:
    return os.getenv(FLAG) == "1"


def read(raw: str | bytes, lines: list[str], currency: str) -> PageCodes:
    """The page's codes that state a discount and that the crawl writer would accept. `lines` are the visible lines the
    storefront reader saw, `currency` what the agent asked for. CPU bound and capped: call it in a thread, under the caller's time limit."""
    from services import deal_code_capture, deal_code_capture_writer as writer

    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    if text.count("<") > 20000:  # the storefront reader's own limit
        return PageCodes()
    scan = deal_code_capture._scan(text)
    codes = tuple(c for c in deal_code_capture._page_codes(scan)[0] if c.kind and writer.storable(c))
    if not codes:
        return PageCodes()
    stated = _page_currency(text)
    offer = (_hint({c.code for c in codes}, lines, scan.regions + scan.fallback_regions, currency)
             if stated in (None, currency) else None)
    return PageCodes(codes, stated, offer)


def _tag_currency(text: str, at: int) -> str | None:
    """The currency stated by the tag around `at`: None when that is no such tag, "" when its value is unreadable."""
    start = text.rfind("<", max(0, at - _TAG_SPAN), at)
    end = text.find(">", at, at + _TAG_SPAN)
    if start < 0 or end < 0 or text.find(">", start, at) >= 0 or text.find("<", at, end) >= 0:
        return None
    tag = text[start:end]
    microdata = text[at] in "iI"
    if not microdata and tag[1:6].lower() not in ("meta ", "meta\n", "meta\t", "meta\r"):
        return None
    content = _TAG_CONTENT.search(tag)
    if content:
        value = next(group for group in content.groups() if group is not None)
    else:
        value = text[end + 1:end + 41].split("<")[0] if microdata else ""
    value = value.strip()
    return value.upper() if re.fullmatch(r"[A-Za-z]{3}", value) else ""


def _page_currency(text: str) -> str | None:
    stated = {(match[1] or match[2]).upper() for match in _SCRIPT_CURRENCY.finditer(text)}
    stated.update(value for match in _CURRENCY_NAME.finditer(text)
                  if (value := _tag_currency(text, match.start())) is not None)
    return None if not stated else stated.pop() if len(stated) == 1 else ""


def _plain(text: str, code: str, currency: str) -> bool:
    """Only the code, a discount or amounts in this currency, plain words and plain punctuation."""
    from services.payment_orchestration import promotion_hints as hints

    text = text.replace(code, " ")
    amounts = [m[0][0] for m in _BENEFIT_OR_MONEY.finditer(text) if not m[0][0].isdigit()]
    if any(hints._SYMBOLS.get(symbol) != currency for symbol in amounts) or _BARE_OVER.search(text.lower()):
        return False
    rest = _BENEFIT_OR_MONEY.sub(" ", text)
    return bool(_PLAIN_TEXT.fullmatch(rest)) and all(
        word in _PLAIN_WORDS for word in re.findall(r"[a-z]+", rest.lower()))


def _hint(found: set[str], lines: list[str], regions: list[str], currency: str) -> dict | None:
    """One `coupon` offer when a visible line, read alone, is a plain offer with one of the page's codes. It always
    carries `exclusions`: we know a code exists, not every term it has. No minimum spend: an amount beside a code can
    belong to another offer."""
    from services import deal_code_capture

    if not found:
        return None
    tried, region_plain = 0, {}
    for i, line in enumerate(lines):
        if "code" not in line.lower():
            continue
        tried += 1
        if tried > MAX_HINT_LINES:
            return None
        here = [c.code for c in deal_code_capture.codes_in_region(line) if c.kind]
        if len(here) != 1 or here[0] not in found:
            continue
        near = lines[max(0, i - 2):i] + lines[i + 1:i + 3]
        around = [text for text in regions if here[0] in text]
        if here[0] not in region_plain:  # once per code, not once per line
            region_plain[here[0]] = all(_plain(text, here[0], currency) for text in around)
        if (not region_plain[here[0]] or not _plain(line, here[0], currency)
                or any(_TAKEN_BACK.search(text) for text in near)):
            continue
        first = ["first_order"] if any(_FIRST_ORDER.search(text.lower()) for text in [line, *around]) else []
        return {"kind": "coupon", "restrictions": ["code", *first, "exclusions"]}
    return None


def with_code_offer(offers: list[dict], hint: dict | None) -> list[dict]:
    """Add the hint only when no offer already read from the page says a code is needed."""
    if (hint is None or len(offers) >= 8
            or any(o["kind"] == "coupon" or "code" in o.get("restrictions", ()) for o in offers)):
        return offers
    return offers + [hint]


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

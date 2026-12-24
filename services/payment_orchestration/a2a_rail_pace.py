"""How soon the A2A worker looks at a purchase again, and what slows it down (a2a_rail_worker, a2a_rail_loop).

THE SWITCH, A2A_RAIL_FAST_STEPS_ENABLED, default OFF. Off: every function here answers the worker's own number, given
as the last argument, so the worker makes the calls it always made, at the times it always made them. On:

  * the job looks for due purchases about once a second for its whole interval and steps several at once
    (a2a_rail_loop), instead of one pass per tick;
  * a purchase whose buyer is on a page now is read every 5 s (the provider's own guidance for its polls), then less
    often the longer the page is open;
  * a read that failed, or a check that could not be made, is tried again after 5 s, then 10, 20, 40 and 60.

WHAT SLOWS IT DOWN. The provider publishes no request limit, and a request it turns away can be the one that submits an
order: that purchase is then held for a person. So the quick pace gives way first, and only waiting purchases feel it:

  * `calls_per_minute` (A2A_RAIL_CALLS_PER_MINUTE, default 60): with that many requests sent in the last minute, a
    waiting purchase goes back to the worker's own numbers until there is room again;
  * one 429, on any request: every purchase goes back to them for `BRAKE_SECONDS`.

Both are this process's own count (there is one worker; two run together for the moments of a release).
"""
from __future__ import annotations

import logging
import os
import time
from collections import OrderedDict, deque
from typing import Any, Deque, Optional, Tuple

logger = logging.getLogger(__name__)

FAST_STEPS_ENV = "A2A_RAIL_FAST_STEPS_ENABLED"
STEPS_AT_ONCE_ENV = "A2A_RAIL_STEPS_AT_ONCE"
CALLS_PER_MINUTE_ENV = "A2A_RAIL_CALLS_PER_MINUTE"

#: (until this many seconds after the page went out, seconds between looks). Past the last: the worker's own number.
_PAGE_OPEN = ((180.0, 5), (600.0, 10))
#: The first look at a page that just went out: nobody has added a card or used a passkey sooner.
FIRST_LOOK = 10
#: The first time the rail is told the buyer may be done with the approval page. Just under FIRST_LOOK: the page's own
#: clock is the database's, the look's is this process's.
EARLY_PAID = 8
#: A submitted order (the provider's guidance).
PLACING = 5
#: A failed read's next try, by how many came right before it. Past the last: the worker's own number.
_RETRIES = (5, 10, 20, 40)
#: A failure this long after the one before it starts at the first of them again.
RETRY_MEMORY_SECONDS = 120.0
BRAKE_SECONDS = 300.0
#: A guest cart's store requests are reserved from the store's budget before every relay that might build the cart. A
#: poll that built none leaves them reserved for the next one, this long: inside the budget's own one-minute window.
#: Reserved anew for each quick poll they would be most of what a store is asked in a minute, for carts nobody built.
CART_RESERVED_SECONDS = 50.0
#: Between the two reads of the seller check right before a confirm (a2a_rail_worker._seller_cause_before_confirm).
CONFIRM_CHECK_AGAIN_SECONDS = 2.0

#: What is remembered of a purchase is this process's, for this many purchases.
_REMEMBERED = 500
_calls: Deque[float] = deque()
_brake_until = 0.0
_failures: "OrderedDict[str, Tuple[int, float]]" = OrderedDict()
_carts: "OrderedDict[str, float]" = OrderedDict()


def _number(name: str, default: int, low: int, high: int) -> int:
    raw = (os.getenv(name) or "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        logger.error("a2a_rail_pace: %s is not a whole number; using %s", name, default)
        value = default
    return max(low, min(high, value))


def enabled() -> bool:
    return (os.getenv(FAST_STEPS_ENV) or "").strip().lower() in ("1", "true", "yes", "on")


def steps_at_once() -> int:
    return _number(STEPS_AT_ONCE_ENV, 4, 1, 10)


def calls_per_minute() -> int:
    return _number(CALLS_PER_MINUTE_ENV, 60, 10, 600)


def noted(result: Any) -> Any:
    """Count one request to the provider by its answer, which is handed back."""
    global _brake_until
    if enabled():
        now = time.monotonic()
        _calls.append(now)
        _forget_old_calls(now)
        if getattr(result, "http_status", None) == 429:
            if now >= _brake_until:
                logger.warning("a2a_rail_pace: the provider answered 429; every purchase on the slow pace for %ss",
                               int(BRAKE_SECONDS))
            _brake_until = now + BRAKE_SECONDS
    return result


def _forget_old_calls(now: float) -> None:
    while _calls and now - _calls[0] >= 60.0:
        _calls.popleft()


def quick() -> bool:
    """The switch is on, the provider turned nothing away lately, and the last minute's requests leave room."""
    if not enabled():
        return False
    now = time.monotonic()
    _forget_old_calls(now)
    return now >= _brake_until and len(_calls) < calls_per_minute()


def page_open(elapsed: float, slow: int) -> int:
    """Seconds until the next look at a purchase whose buyer has had its page open for `elapsed` seconds."""
    if not quick():
        return slow
    return next((min(gap, slow) for until, gap in _PAGE_OPEN if elapsed < until), slow)


def first_look(state: Any, slow: int) -> int:
    """After a purchase entered `state`: a page the buyer has just been given."""
    if state in ("needs_payment_method", "awaiting_authorization") and quick():
        return min(FIRST_LOOK, slow)
    return slow


def placing(slow: int) -> int:
    return min(PLACING, slow) if quick() else slow


def paid_schedule(slow: Tuple[int, ...], variant: Optional[str]) -> Tuple[int, ...]:
    """When the rail is told the buyer may be done. One early time more, so that a passkey is seen in seconds; its answer
    before the buyer has finished is the page to poll. Not Mastercard: measured from 30 s on only."""
    return (EARLY_PAID, *slow) if enabled() and variant != "mastercard" else slow


def early_paid(count: int, variant: Optional[str]) -> bool:
    """The `count`-th `paid` is the early one: what it is answered decides nothing yet."""
    return enabled() and count == 1 and variant != "mastercard"


def retry(purchase_id: str, slow: int, result: Any = None) -> int:
    """Seconds until a purchase whose read or check just failed is tried again. A 429 keeps the worker's own number."""
    if not quick() or getattr(result, "http_status", None) == 429:
        return slow
    now = time.monotonic()
    count, last = _failures.pop(purchase_id, (0, now))
    if now - last > RETRY_MEMORY_SECONDS:
        count = 0
    _remember(_failures, purchase_id, (count + 1, now))
    return min(_RETRIES[count], slow) if count < len(_RETRIES) else slow


def store_wait(seconds: int, slow: int) -> int:
    """The store's budget is spent, and says when it has room again (store_fetch_budget.StoreCheckRateLimited)."""
    return max(2, min(int(seconds), slow)) if enabled() else slow


def cart_reserved(purchase_id: str) -> bool:
    reserved = _carts.get(purchase_id) if enabled() else None
    return reserved is not None and time.monotonic() - reserved < CART_RESERVED_SECONDS


def reserve_cart(purchase_id: str) -> None:
    if enabled():
        _carts.pop(purchase_id, None)
        _remember(_carts, purchase_id, time.monotonic())


def _remember(kept: "OrderedDict[str, Any]", purchase_id: str, value: Any) -> None:
    kept[purchase_id] = value
    while len(kept) > _REMEMBERED:
        kept.popitem(last=False)


def _reset_for_tests() -> None:
    global _brake_until
    _calls.clear()
    _failures.clear()
    _carts.clear()
    _brake_until = 0.0

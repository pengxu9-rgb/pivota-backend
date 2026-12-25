"""How soon the A2A worker looks at a purchase again, and what slows it down (a2a_rail_worker, a2a_rail_loop).

THE SWITCH, A2A_RAIL_FAST_STEPS_ENABLED, default OFF. Off: every function here answers the worker's own number, given
as the last argument, so the worker makes the calls it always made, at the times it always made them. On:

  * the job looks for due purchases about once a second for its whole interval and steps several at once
    (a2a_rail_loop), instead of one pass per tick;
  * a purchase whose buyer is on a page now is read every 5 s (the provider's own guidance for its polls), then less
    often the longer the page is open;
  * a read that failed, or a check that could not be made, is tried again after 5 s, then 10, 20, 40 and 60.

WHAT SLOWS IT DOWN. The provider publishes no request limit, and a request it turns away can be the one that submits an
order: that purchase is then held for a person. So the purchases that only WAIT (for their buyer, for the store, for a
read to work again) share one number of looks a minute, `looks_per_minute` (A2A_RAIL_LOOKS_PER_MINUTE, default 60: about
five buyers at the full pace). When they would ask for more, each waits longer, all by the same factor (`_plan`); so
however many wait, they ask about that often together, and none waits much longer than its share. A step that moves a
buyer on (some eight requests in a purchase's whole life) is never held back, and comes on top.

One 429, on any request: for `BRAKE_SECONDS` the worker's own numbers, a quarter of the looks, and one step at a time, as
a tick makes them. The looks planned before it go out one by one, that much further apart (`taken_up`).

This is one process's own count (there is one worker; two run together for the moments of a release).
"""
from __future__ import annotations

import logging
import os
import time
from collections import OrderedDict
from typing import Any, Iterable, NamedTuple, Optional, Tuple

logger = logging.getLogger(__name__)

FAST_STEPS_ENV = "A2A_RAIL_FAST_STEPS_ENABLED"
STEPS_AT_ONCE_ENV = "A2A_RAIL_STEPS_AT_ONCE"
LOOKS_PER_MINUTE_ENV = "A2A_RAIL_LOOKS_PER_MINUTE"
EARLY_PAID_ENV = "A2A_RAIL_EARLY_PAID_SECONDS"
MC_EARLY_PAID_ENV = "A2A_RAIL_MC_EARLY_PAID_SECONDS"

#: (until this many seconds after the page went out, seconds between looks). Past the last: the worker's own number.
_PAGE_OPEN = ((180.0, 5), (600.0, 10))
#: The first look at a page that just went out: nobody has added a card or used a passkey sooner.
FIRST_LOOK = 10
#: The first time the rail is told the buyer may be done with the approval page (EARLY_PAID_ENV; 0: not before the worker's
#: own first time). Just under FIRST_LOOK: the page's own clock is the database's, the look's is this process's.
EARLY_PAID = 8
#: The same for a Mastercard, with a setting of its own (MC_EARLY_PAID_ENV): never, until one was asked that soon on staging.
MC_EARLY_PAID = 0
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

#: A look is due by the database's clock, a moment off this process's: this much before its time it is still that look.
_NEARLY = 1.0


class _Look(NamedTuple):
    at: float  # when it comes up
    planned: float  # when that was decided
    wished: int  # the seconds asked for
    slow: int  # the worker's own number then


#: The purchases that wait for their next look, and what else is remembered of one: this process's own, for this many.
_REMEMBERED = 500
_looks: "OrderedDict[str, _Look]" = OrderedDict()
_failures: "OrderedDict[str, Tuple[int, float]]" = OrderedDict()
_carts: "OrderedDict[str, float]" = OrderedDict()
_braked_at = _brake_until = 0.0
#: When the last look went out under the brake.
_let_go = 0.0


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


def looks_per_minute() -> int:
    return _number(LOOKS_PER_MINUTE_ENV, 60, 10, 600)


def _turned_away(result: Any) -> bool:
    """The provider answered 429: to the request, or to the token exchange before it (a2a_rail.A2AResult.throttled)."""
    return getattr(result, "http_status", None) == 429 or getattr(result, "throttled", False) is True


def noted(result: Any) -> Any:
    """See one request's answer, which is handed back: a 429 is the brake."""
    global _braked_at, _brake_until
    if enabled() and _turned_away(result):
        now = time.monotonic()
        if now >= _brake_until:
            logger.warning("a2a_rail_pace: the provider answered 429; every purchase on the slow pace for %ss",
                           int(BRAKE_SECONDS))
            _braked_at = now
        _brake_until = now + BRAKE_SECONDS
    return result


def quick() -> bool:
    """The switch is on, and the provider turned nothing away lately."""
    return enabled() and time.monotonic() >= _brake_until


def places() -> int:
    """How many steps may run side by side now."""
    return steps_at_once() if quick() else 1


def _room() -> float:
    """The looks a minute has now."""
    return looks_per_minute() / (1 if quick() else 4)


def _in_turn(at: float, gap: float, planned: Iterable[float]) -> float:
    """The first moment from `at` on that is `gap` away from the looks already planned."""
    for other in sorted(planned):
        if other - at >= gap:
            break  # it fits in before this one
        at = max(at, other + gap)
    return at


def _plan(purchase_id: str, wished: int, slow: int) -> float:
    """Seconds until this waiting purchase is looked at: `wished`, or longer while they all together wish for more looks than
    a minute has. Then every wait is that much longer, and the looks are spread out: none closer to another than they fit,
    but that a quicker one (its order is going out, or its buyer has just been given the page) goes in between the slower
    ones, not behind them all. Not after a 429: then each waits for the ones before it."""
    now, braked = time.monotonic(), not quick()
    _looks.pop(purchase_id, None)
    if wished <= 0:
        return wished  # due at once: no wait to plan
    for gone in [key for key, look in _looks.items() if look.at < now - 60.0]:
        del _looks[gone]  # it ended, or went on, without another look
    room = _room()
    asked = sum(60.0 / (look.slow if braked else look.wished) for look in _looks.values()) + 60.0 / wished
    wait = float(wished)
    if asked > room:
        others = (look.at for look in _looks.values() if braked or look.wished <= wished)
        wait = _in_turn(now + wished * asked / room, 60.0 / room, others) - now
    _remember(_looks, purchase_id, _Look(now + wait, now, wished, slow))
    return wait


def taken_up(purchase_id: str) -> Optional[float]:
    """A claimed purchase is about to be stepped: it waits no longer. None; or the seconds it does wait after all: a look
    planned before the provider turned a request away goes out in its turn. Never one that comes up before its look: its
    buyer did something."""
    global _let_go
    look, now = _looks.pop(purchase_id, None), time.monotonic()
    if look is None or quick() or look.at > now + _NEARLY:
        return None
    if look.planned <= _braked_at:
        gap = 60.0 / _room()
        at = _in_turn(max(now, _let_go + gap), gap, (other.at for other in _looks.values() if other.planned > _braked_at))
        if at > now + _NEARLY:
            _remember(_looks, purchase_id, look._replace(at=at, planned=now))
            return at - now
    _let_go = now
    return None


def page_open(purchase_id: str, elapsed: float, slow: int) -> float:
    """Seconds until the next look at a purchase whose buyer has had its page open for `elapsed` seconds."""
    if not enabled():
        return slow
    pace = next((min(gap, slow) for until, gap in _PAGE_OPEN if elapsed < until), slow)
    return _plan(purchase_id, pace if quick() else slow, slow)


def first_look(purchase_id: str, state: Any, slow: int) -> float:
    """After a purchase entered `state`: a page the buyer has just been given."""
    if not enabled() or state not in ("needs_payment_method", "awaiting_authorization"):
        return slow
    return _plan(purchase_id, min(FIRST_LOOK, slow) if quick() else slow, slow)


def placing(purchase_id: str, slow: int) -> float:
    return _plan(purchase_id, min(PLACING, slow) if quick() else slow, slow) if enabled() else slow


def paid_schedule(slow: Tuple[int, ...], variant: Optional[str]) -> Tuple[int, ...]:
    """When the rail is told the buyer may be done. One early time more, so that a passkey is seen in seconds; its answer
    before the buyer has finished is the page to poll. A Mastercard's has its own setting, off unless set: measured from 30 s on
    only."""
    name, default = (MC_EARLY_PAID_ENV, MC_EARLY_PAID) if variant == "mastercard" else (EARLY_PAID_ENV, EARLY_PAID)
    early = _number(name, default, 0, 25) if enabled() else 0
    return (early, *slow) if early else slow


def early_paid(count: int, variant: Optional[str]) -> bool:
    """The `count`-th `paid` is the early one: what it is answered decides nothing yet."""
    return count == 1 and len(paid_schedule((), variant)) == 1


def retry(purchase_id: str, slow: int, result: Any = None) -> float:
    """Seconds until a purchase whose read or check just failed is tried again. A 429 keeps the worker's own number."""
    if not enabled():
        return slow
    if not quick() or _turned_away(result):
        return _plan(purchase_id, slow, slow)
    now = time.monotonic()
    count, last = _failures.pop(purchase_id, (0, now))
    if now - last > RETRY_MEMORY_SECONDS:
        count = 0
    _remember(_failures, purchase_id, (count + 1, now))
    return _plan(purchase_id, min(_RETRIES[count], slow) if count < len(_RETRIES) else slow, slow)


def store_wait(purchase_id: str, seconds: int, slow: int) -> float:
    """The store's budget is spent, and says when it has room again (store_fetch_budget.StoreCheckRateLimited)."""
    return _plan(purchase_id, max(2, min(int(seconds), slow)), slow) if enabled() else slow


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
    global _braked_at, _brake_until, _let_go
    for kept in (_looks, _failures, _carts):
        kept.clear()
    _braked_at = _brake_until = _let_go = 0.0

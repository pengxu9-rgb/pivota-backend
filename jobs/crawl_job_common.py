"""Shared plumbing for the crawl jobs: the request pacer and the CLI logging setup.

Moved here from jobs/tierb_cart_link_eligibility.py, which re-exports every name, so a crawl job
(jobs/merchant_purchasability_sweep.py, jobs/woo_checkout_link_proof.py) no longer imports the Tier B
job to pace its requests. The code is unchanged by the move.

  * ONE limiter across every caller that shares it: request STARTS are at least 1.5 s apart
    (`MIN_REQUEST_INTERVAL_S`, a floor the caller cannot lower). `PacedTransport` wraps the HTTP
    transport, so it sees every request (redirect hops included), and with `shopify_edge=True` it
    also takes a slot of the shared Shopify-edge budget (services/shopify_edge_pacer.py).
  * A pacer with a `deadline` raises `BudgetExhausted` instead of starting a request at or past it.
  * `_cli_logging()` / `_quiet_http_client_logs()`: INFO on the root with the HTTP clients held at
    WARNING, each returning a callable that puts every touched setting back.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, List, Optional

import httpx

from services import shopify_edge_pacer

__all__ = [
    "MIN_REQUEST_INTERVAL_S",
    "BudgetExhausted",
    "PacedTransport",
    "RequestPacer",
]

MIN_REQUEST_INTERVAL_S = 1.5

_HTTP_CLIENT_LOGGERS = ("httpx", "httpcore")

Clock = Callable[[], float]
Sleep = Callable[[float], Awaitable[Any]]


class BudgetExhausted(Exception):
    """The run's wall-clock budget is spent; no further request may start. Deliberately NOT an
    httpx.TransportError: the preflight would turn that into TRANSPORT_ERROR, and a merchant we
    stopped asking about is not a merchant whose store failed to answer."""


class RequestPacer:
    """Spaces request STARTS at least `min_interval_s` apart across every caller that shares it.

    Waiters queue on one lock and are released in arrival order. The clock and the sleep are
    injectable so the spacing can be proven with a fake clock. With a `deadline` (a value of
    `clock`), a request that could only start at or after it raises BudgetExhausted instead of
    waiting."""

    def __init__(
        self,
        min_interval_s: float = MIN_REQUEST_INTERVAL_S,
        *,
        clock: Clock = time.monotonic,
        sleep: Sleep = asyncio.sleep,
        deadline: Optional[float] = None,
    ) -> None:
        self.min_interval_s = max(float(min_interval_s), MIN_REQUEST_INTERVAL_S)
        self._clock = clock
        self._sleep = sleep
        self.deadline = deadline
        self._lock = asyncio.Lock()
        self._next_start: Optional[float] = None
        self.starts: List[float] = []

    def expired(self) -> bool:
        return self.deadline is not None and self._clock() >= self.deadline

    def remaining(self) -> Optional[float]:
        """Seconds left before the deadline (None without one)."""
        return None if self.deadline is None else self.deadline - self._clock()

    def cancel_start(self, start: float) -> None:
        """A granted start that never became a request (refused downstream): drop it from `starts`.
        The spacing it reserved stays reserved, which is only ever more conservative."""
        try:
            self.starts.remove(start)
        except ValueError:
            pass

    def moved_start(self, start: float, actual: float) -> None:
        """A granted start that went out LATER than granted (it waited on the shared Shopify-edge
        budget): record the real time, and space the next start from it."""
        try:
            self.starts[self.starts.index(start)] = actual
        except ValueError:
            self.starts.append(actual)
        self._next_start = max(self._next_start or actual, actual + self.min_interval_s)

    async def acquire(self) -> float:
        """Wait for this run's next start and return it."""
        async with self._lock:
            now = self._clock()
            if self._next_start is not None and now < self._next_start:
                if self.deadline is not None and self._next_start >= self.deadline:
                    raise BudgetExhausted("the next request slot is past the budget")
                await self._sleep(self._next_start - now)
                now = self._clock()
            if self.deadline is not None and now >= self.deadline:
                raise BudgetExhausted("the run's budget is spent")
            self.starts.append(now)
            self._next_start = now + self.min_interval_s
            return now


class PacedTransport(httpx.AsyncBaseTransport):
    """An httpx transport that waits for the pacer before handing each request to `inner`.

    `shopify_edge=True` says every request through this transport leaves from the crawl egress IP
    to a Shopify storefront, so it ALSO takes a slot of the aggregate budget every crawl process
    shares (services/shopify_edge_pacer.py) — after this run's own spacing, so a request starts at
    whichever is later. It is a no-op while `CRAWL_SHOPIFY_EDGE_PACER_ENABLED` is off. The shared
    wait is bounded by what is left of the run's budget: a shared slot past the deadline is
    BudgetExhausted, like any other late slot, and its start is not counted as a request.
    """

    def __init__(
        self, inner: httpx.AsyncBaseTransport, pacer: RequestPacer, *, shopify_edge: bool = False
    ) -> None:
        self._inner = inner
        self._pacer = pacer
        self._shopify_edge = shopify_edge

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        start = await self._pacer.acquire()
        if self._shopify_edge and shopify_edge_pacer.enabled():
            try:
                waited = await shopify_edge_pacer.acquire(max_wait=self._pacer.remaining())
            except shopify_edge_pacer.EdgePaced:
                self._pacer.cancel_start(start)
                raise BudgetExhausted("the shared Shopify-edge slot is past the run's budget") from None
            if waited > 0:
                self._pacer.moved_start(start, self._pacer._clock())
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def _quiet_http_client_logs() -> Callable[[], None]:
    """httpx logs every request URL at INFO. The preflight redacts those while it runs, but this
    job has no reason to emit them at all.

    SCOPED, and the returned callable undoes it. Logger levels are PROCESS-WIDE state: left
    raised, they silence every later caller's httpx/httpcore records — measured, running the job
    suite before #2209's preflight suite made its five "no PII in the logs" tests see ZERO log
    lines, which is exactly the state in which an absence assertion passes vacuously."""
    loggers = [logging.getLogger(name) for name in _HTTP_CLIENT_LOGGERS]
    saved = [(lg, lg.level) for lg in loggers]
    for lg in loggers:
        lg.setLevel(logging.WARNING)

    def restore() -> None:
        for lg, level in saved:
            lg.setLevel(level)

    return restore


def _cli_logging() -> Callable[[], None]:
    """The CLI's logging setup (INFO on the root, the HTTP clients held at WARNING), returning a
    callable that puts every touched setting back: the root's level and handlers too, since
    `basicConfig` adds a handler to a root that has none."""
    root = logging.getLogger()
    root_level, root_handlers = root.level, list(root.handlers)
    logging.basicConfig(level=logging.INFO)
    restore_http = _quiet_http_client_logs()

    def restore() -> None:
        restore_http()
        for handler in list(root.handlers):
            if handler not in root_handlers:
                root.removeHandler(handler)
        root.setLevel(root_level)

    return restore

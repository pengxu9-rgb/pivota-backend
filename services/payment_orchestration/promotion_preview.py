"""Conditional product-page offers. This module cannot create a cart, change a quote or supply a price."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import logging
import os
import time

from services.payment_orchestration import agenpaz_eligibility, promotion_codes, promotion_hints, store_fetch_budget

logger = logging.getLogger(__name__)

FLAG = "AGENPAZ_PROMOTION_PREVIEW_ENABLED"


@dataclass
class _Observation:
    deadline: float
    page_url: str
    body: bytes | None = field(default=None, repr=False)
    cached: bool = False
    rendered: list[dict] | None = None
    sku: str | None = None


_observation: ContextVar[_Observation | None] = ContextVar("promotion_preview", default=None)


def active() -> bool:
    return _observation.get() is not None and os.getenv(FLAG) == "1"


@contextmanager
def preview(url: str):
    """One preview invocation only. No process cache or carryover into start, approval or worker reads."""
    observation = _Observation(time.monotonic() + 7.0, url) if os.getenv(FLAG) == "1" else None
    token = _observation.set(observation)
    try:
        yield
    finally:
        _observation.reset(token)


def seconds_left() -> float:
    """What an optional read may still take: never more than one page probe, never past the preview's own limit."""
    observation = _observation.get()
    return min(1.2, observation.deadline - time.monotonic()) if observation else 0.0


def remember(url: str, body: bytes, *, cached: bool = False) -> None:
    """Borrow HTML already obtained by an admitted product lookup. Do not advertise from stale reads."""
    observation = _observation.get()
    if observation and observation.page_url == url:
        observation.body = body
        observation.cached = cached


def listed_as(sku: str) -> None:
    """The page describes the item under this SKU, not under the ID the answer names. Its offers name the SKU too."""
    observation = _observation.get()
    if observation:
        observation.sku = sku


def wants_rendered(url: str) -> bool:
    obs = _observation.get()
    return bool(obs and obs.page_url == url and not obs.cached and time.monotonic() < obs.deadline)


def remember_rendered(url: str, offers: list[dict]) -> None:
    """Only the validated, closed-format offers from our existing isolated browser inspection."""
    obs = _observation.get()
    if obs and wants_rendered(url):
        obs.rendered = offers


async def _keep_codes(raw, url, market, remaining) -> None:
    """Second reading of the same page, in what is left of the same time. It never touches the offers already read."""
    try:
        async with asyncio.timeout(max(0.0, remaining)):
            page = await asyncio.to_thread(promotion_codes.read, raw)
        promotion_codes.keep(page, url=url, market=market)
    except Exception as exc:  # noqa: BLE001 - the offers already read stand on their own
        logger.info("agent_purchases: promotion codes unavailable: %s", type(exc).__name__)


async def enrich(host: str, market: str, currency: str, variant_id: str) -> dict:
    """Called only on successful exact selections and seller-checked reads. Missing data is unknown."""
    from services.payment_orchestration import storefront_links as links

    obs = _observation.get()
    parent = store_fetch_budget.scope.get()
    if (not obs or obs.cached or os.getenv(FLAG) != "1" or not parent or parent.worker or not parent.agent_id
            or not agenpaz_eligibility.page_host_ok(host)):
        return {}
    origin = "https://" + host
    path = obs.page_url.removeprefix(origin)
    if not obs.page_url.startswith(origin + "/") or not links.product_page(path):
        return {}
    remaining = seconds_left()
    if remaining <= 0:
        return {}
    started = time.monotonic()
    source = "rendered" if obs.rendered is not None else ("probe" if obs.body is None else "page")
    try:
        async with asyncio.timeout(remaining):
            raw = obs.body
            if raw is None and obs.rendered is None:
                # Native product APIs need not return HTML. One optional probe of the exact admitted
                # page, with the same DNS pinning, byte limit, freshness and budget as catalog diagnostics.
                with store_fetch_budget.promotion_comparison():
                    raw, _ = await links._read(host, path, "text/html")
            if obs.rendered is not None:
                offers = promotion_hints.normalize_shipping(obs.rendered)
            else:
                offers = await asyncio.to_thread(promotion_hints.extract, raw, currency, market,
                                                 product_url=obs.page_url, variant_id=obs.sku or variant_id)
    except Exception as exc:  # noqa: BLE001 - a refused optional probe yields no offer, never an unbudgeted fallback
        # Only the advisory read and parser are inside this boundary. Required product,
        # seller, price and access gates run outside it. Task cancellation still propagates.
        reason = ("budget" if isinstance(exc, store_fetch_budget.StoreCheckRateLimited)
                  else "timeout" if isinstance(exc, TimeoutError) else "unavailable")
        # WARNING, not INFO: production drops a module logger's INFO. Never the store or the link.
        logger.warning("agent_purchases: promotion source=%s outcome=%s elapsed_ms=%d",
                       source, reason, (time.monotonic() - started) * 1000)
        return {}
    if obs.rendered is None and promotion_codes.enabled():
        await _keep_codes(raw, obs.page_url, market, remaining - (time.monotonic() - started))
    logger.info("agent_purchases: promotion source=%s outcome=%s elapsed_ms=%d",
                source, "conditional" if offers else "no_hint", (time.monotonic() - started) * 1000)
    if not offers:
        return {}
    return {"promotion": {"status": "conditional", "currency": currency, "offers": offers,
                          "checkout_verified": False}}

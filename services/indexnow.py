"""IndexNow submission — tell participating search engines (Bing, which powers
ChatGPT search; Yandex; and others) that a canonical PDP exists or changed, so it
gets crawled.

This is our live discovery trigger for the canonical PDP surface. Unlike the GSC
Indexing API (services.gsc_integration, gated off pending proof Google honors
product-URL submissions — ADR-006), IndexNow is honored for ordinary content
pages, so it actually gets our schema.org-marked PDPs crawled. Google does NOT
honor IndexNow — that path is a Search Console sitemap submission.

The key is a PUBLIC file hosted at https://{host}/{key}.txt (pivota-agent-ui
public/). IndexNow validates a submission by fetching keyLocation and checking its
body == key, so the key file must be deployed for submissions to be accepted.

Everything here is best-effort and fail-open: a submission failure (or the flag
being off) never affects the caller. Firing happens on a false->true serving-
eligibility transition (see index_pipeline_state_service.recompute_serving_
eligibility), so a page is submitted exactly when it becomes newly citable.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Sequence, Set

from config.settings import settings

logger = logging.getLogger(__name__)

# Live tasks scheduled via schedule_submit_url; held so they are not GC'd before
# they run (asyncio only keeps weak refs to tasks).
_pending_tasks: Set["asyncio.Task"] = set()


def _key_location() -> str:
    return f"https://{settings.indexnow_host}/{settings.indexnow_key}.txt"


def _clean_same_host(urls: Iterable[str]) -> List[str]:
    host_prefix = f"https://{settings.indexnow_host}/"
    seen: Set[str] = set()
    out: List[str] = []
    for u in urls:
        u = (u or "").strip()
        # IndexNow requires every URL to be on the submitting host.
        if u.startswith(host_prefix) and u not in seen:
            seen.add(u)
            out.append(u)
    return out


async def submit_urls(urls: Iterable[str]) -> bool:
    """Submit canonical URLs to IndexNow. Returns True iff accepted (HTTP 200/202).
    Never raises; no-ops when disabled or unconfigured."""
    if not settings.indexnow_enabled:
        return False
    if not settings.indexnow_key or not settings.indexnow_host:
        return False

    url_list = _clean_same_host(urls)[:10000]  # IndexNow per-request cap
    if not url_list:
        return False

    payload = {
        "host": settings.indexnow_host,
        "key": settings.indexnow_key,
        "keyLocation": _key_location(),
        "urlList": url_list,
    }
    try:
        import httpx

        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                settings.indexnow_endpoint,
                json=payload,
                headers={"User-Agent": "pivota-indexnow/1.0"},
            )
        ok = resp.status_code in (200, 202)
        (logger.info if ok else logger.warning)(
            {
                "event": "indexnow_submit",
                "count": len(url_list),
                "status": resp.status_code,
                "ok": ok,
            }
        )
        return ok
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            {
                "event": "indexnow_submit_failed",
                "error": str(exc)[:200],
                "count": len(url_list),
            }
        )
        return False


async def submit_url(url: str) -> bool:
    """Submit a single canonical URL to IndexNow. Never raises."""
    return await submit_urls([url])


def schedule_submit_url(url: str) -> None:
    """Fire a single-URL IndexNow submission WITHOUT blocking the caller — for use
    on hot paths (e.g. eligibility recompute). Best-effort: needs a running event
    loop; silently skips otherwise. The submission itself never raises."""
    if not settings.indexnow_enabled:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # no running loop (sync context) — skip; caller stays unaffected
    from services.seller_admission.exclusion_check import seller_exclusion_enabled

    if seller_exclusion_enabled():  # ADR-033 P4: rate-limited (see "Batched, capped submission" below)
        _enqueue(url, loop)
        return
    task = loop.create_task(submit_url(url))
    _pending_tasks.add(task)
    task.add_done_callback(_pending_tasks.discard)


# ---------------------------------------------------------------------------
# Batched, capped submission (ADR-033 P4: the SELLER_EXCLUSION flip)
# ---------------------------------------------------------------------------
# Turning SELLER_EXCLUSION on takes every canonical PDP of an excluded seller out of the feed, and each URL then
# answers 404. The client's only limit was the protocol's 10,000 URLs per request. Three senders can carry the
# removals, and with the switch on each is bounded:
#
#   the per-key recompute   schedule_submit_url: the URLs queue in process (PENDING_MAX at most, the rest dropped and
#                           counted) and ONE task drains them, PENDING_BATCH_URLS per request with
#                           PENDING_PAUSE_SECONDS between requests.
#   the nightly diff        submit_transitions: at most EXCLUSION_REMOVALS_PER_RUN URLs a run, removals first, in
#                           batches; what is left is counted in the job's summary. It is not sent again by itself
#                           (the sitemap still drops the URL).
#   the gated one-off       scripts/ops/seller_exclusion_public_surfaces.py, resumable: its queue is the list its dry
#                           run wrote, and it prints where the next run starts.
#
# And with the switch on the nightly diff does not send an ADD ping for a product an exclusion covers.

EXCLUSION_REMOVAL_BATCH_URLS = 500
EXCLUSION_REMOVALS_PER_RUN = 2_000
EXCLUSION_REMOVAL_PAUSE_SECONDS = 2.0
PENDING_MAX = 10_000
PENDING_BATCH_URLS = 100
PENDING_PAUSE_SECONDS = 10.0

_pending_urls: Dict[str, None] = {}  # an insertion-ordered set
_pending_dropped = 0
_drain_task: Optional["asyncio.Task"] = None


async def submit_urls_batched(
    urls: Sequence[str],
    *,
    max_urls: int = EXCLUSION_REMOVALS_PER_RUN,
    batch_size: int = EXCLUSION_REMOVAL_BATCH_URLS,
    pause_seconds: float = EXCLUSION_REMOVAL_PAUSE_SECONDS,
    submit: Optional[Callable[[List[str]], Awaitable[bool]]] = None,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> Dict[str, Any]:
    """Submit at most `max_urls` of `urls`, `batch_size` per request, pausing between requests. Stops at the first
    batch IndexNow does not accept. Returns what was sent, what is left (`deferred`) and the last URL sent."""
    send = submit or submit_urls
    batch_size = max(1, min(int(batch_size), 10_000))
    todo = list(urls)[: max(0, int(max_urls))]
    sent: List[str] = []
    batches = 0
    accepted = True
    for start in range(0, len(todo), batch_size):
        batch = todo[start:start + batch_size]
        if batches:
            await sleep(pause_seconds)
        batches += 1
        if not await send(batch):
            accepted = False
            break
        sent.extend(batch)
    return {
        "submitted": len(sent),
        "batches": batches,
        "accepted": accepted,
        "deferred": len(urls) - len(sent),
        "last_submitted": sent[-1] if sent else None,
    }


_EXCLUDED_SIGS_SQL = (
    "SELECT pivota_signature_id FROM catalog_products WHERE pivota_signature_id = ANY(CAST(:sigs AS TEXT[])) "
    "GROUP BY pivota_signature_id HAVING bool_and(excluded_by_admission_id IS NOT NULL)"
)


async def drop_excluded_adds(urls: Sequence[str], *, db: Any = None) -> List[str]:
    """`urls` (add pings) without the PDPs whose every catalog row an exclusion covers. An unreadable mark keeps them
    all: an extra crawl request is harmless."""
    by_sig = {u.rstrip("/").rsplit("/", 1)[-1]: u for u in urls}
    try:
        from db.database import database

        rows = await (db or database).fetch_all(_EXCLUDED_SIGS_SQL, {"sigs": sorted(by_sig)})
        excluded = {dict(r)["pivota_signature_id"] for r in rows}
    except Exception as exc:  # noqa: BLE001
        logger.warning({"event": "indexnow_exclusion_unreadable", "error": type(exc).__name__})
        return list(urls)
    return [u for u in urls if u.rstrip("/").rsplit("/", 1)[-1] not in excluded]


async def submit_transitions(removed: Sequence[str], added: Sequence[str]) -> Dict[str, Any]:
    """The nightly diff's pings. Off: one submission, removals first, capped at the protocol's 10,000, as before.
    On: batched and capped per run, the excluded adds left out."""
    from services.seller_admission.exclusion_check import seller_exclusion_enabled

    if not seller_exclusion_enabled():
        await submit_urls((list(removed) + list(added))[:10_000])
        return {}
    return await submit_urls_batched(list(removed) + await drop_excluded_adds(added))


async def _drain_pending() -> None:
    while _pending_urls:
        batch = list(_pending_urls)[:PENDING_BATCH_URLS]
        for url in batch:
            _pending_urls.pop(url, None)
        await submit_urls(batch)
        if _pending_urls:
            await asyncio.sleep(PENDING_PAUSE_SECONDS)


def _enqueue(url: str, loop: "asyncio.AbstractEventLoop") -> None:
    global _drain_task, _pending_dropped
    if url not in _pending_urls and len(_pending_urls) >= PENDING_MAX:
        _pending_dropped += 1
        if _pending_dropped == 1 or _pending_dropped % 1_000 == 0:
            logger.warning({"event": "indexnow_pending_full", "dropped": _pending_dropped})
        return
    _pending_urls[url] = None
    if _drain_task is None or _drain_task.done() or _drain_task.get_loop() is not loop:
        _drain_task = loop.create_task(_drain_pending())

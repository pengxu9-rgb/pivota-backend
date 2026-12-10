"""What turning SELLER_EXCLUSION on removes from the public surfaces, and the capped IndexNow removal pings for it
(ADR-033 S6 "Bulk and public surfaces"; phase 1 P4; the controller's 2026-11-29 rule on the IndexNow burst).

With the switch on, the canonical product route, the canonical list (the sitemap's source and the product feed's)
and the canonical election all leave out a catalog product row carrying the exclusion mark (migration 307). A
canonical URL (`/products/<sig>`) leaves the public surfaces when EVERY row that advertises it is marked: a sig with
one unmarked advertised row still serves.

  count_flip_removals()     READ-ONLY. The canonical URLs the flip would remove, counted from the feed's own
                            candidate set (services.canonical_sitemap_candidates, with the mark left out) and the
                            mark. Works with the switch off: that is when it is asked. Needs migration 307 applied.
  submit_flip_removals()    the removal pings, through services.indexnow.submit_urls_batched: at most
                            EXCLUSION_REMOVALS_PER_RUN per run, in batches, in signature order after `after_sig`.
                            The queue is the dry run's own list (`sigs`), taken BEFORE the flip: once serving
                            eligibility catches up, the feed's candidate set no longer holds these URLs. The result
                            names where the next run starts.

scripts/ops/seller_exclusion_public_surfaces.py is the command line for both (a dry run by default).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from db.database import database


def _rows_query(widen: bool):
    from sqlalchemy import select

    from db.catalog import catalog_products
    from services.canonical_sitemap_candidates import sitemap_candidate_filter, sitemap_candidate_join
    from services.seller_admission.exclusion_check import MARK_COLUMN
    from sqlalchemy import literal_column

    marked = literal_column(f"catalog_products.{MARK_COLUMN}").isnot(None).label("marked")
    return (
        select(catalog_products.c.pivota_signature_id, marked)
        .select_from(sitemap_candidate_join(widen=widen))
        .where(sitemap_candidate_filter(widen=widen, honour_exclusion=False))
        .where(catalog_products.c.pivota_signature_id.like("sig_%"))
    )


async def removed_signatures(*, db: Any = None, widen: Optional[bool] = None) -> List[str]:
    """The advertised sigs whose every advertised row is marked, sorted."""
    from services.canonical_sitemap_candidates import sitemap_widen_enabled

    widen = sitemap_widen_enabled() if widen is None else widen
    rows = await (db or database).fetch_all(_rows_query(widen))
    any_unmarked: Dict[str, bool] = {}
    for row in rows:
        r = dict(row)
        sig = str(r["pivota_signature_id"])
        any_unmarked[sig] = any_unmarked.get(sig, False) or not bool(r["marked"])
    return sorted(sig for sig, unmarked in any_unmarked.items() if not unmarked)


def flip_summary(sigs: List[str], *, sample: int = 20) -> Dict[str, Any]:
    from services.catalog_sync_service import pivota_canonical_pdp_url
    from services.indexnow import EXCLUSION_REMOVALS_PER_RUN

    return {
        "canonical_urls_removed": len(sigs),
        "runs_needed": -(-len(sigs) // EXCLUSION_REMOVALS_PER_RUN),
        "per_run_cap": EXCLUSION_REMOVALS_PER_RUN,
        "sample": [pivota_canonical_pdp_url(s) for s in sigs[:sample]],
    }


async def count_flip_removals(*, db: Any = None, widen: Optional[bool] = None) -> Dict[str, Any]:
    return flip_summary(await removed_signatures(db=db, widen=widen))


async def submit_flip_removals(*, sigs: Optional[List[str]] = None, after_sig: Optional[str] = None, db: Any = None, widen: Optional[bool] = None,
                               max_urls: Optional[int] = None, submit=None, sleep=None) -> Dict[str, Any]:
    from services.catalog_sync_service import pivota_canonical_pdp_url
    from services import indexnow

    queue = sorted(set(sigs)) if sigs is not None else await removed_signatures(db=db, widen=widen)
    sigs = [s for s in queue if after_sig is None or s > after_sig]
    kwargs: Dict[str, Any] = {}
    if max_urls is not None:
        kwargs["max_urls"] = max_urls
    if submit is not None:
        kwargs["submit"] = submit
    if sleep is not None:
        kwargs["sleep"] = sleep
    result = await indexnow.submit_urls_batched([pivota_canonical_pdp_url(s) for s in sigs], **kwargs)
    sent = result["submitted"]
    result["next_after"] = sigs[sent - 1] if sent else after_sig
    return result

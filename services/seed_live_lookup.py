"""What a live store read of one search listing needs: its options' variant numbers and its currency.

Search withholds the price and stock of a listing nobody has checked for 7 days, and sends it without options
(routes/agent_api `_build_external_seed_product`). The caller was meant to ask the store, and could not: no variant
number, no page. offers.resolve already sends one (`requires_live_verification.lookup_variant_id`); this is the same
for a search. Nothing here is a commerce fact: no price, no stock. The page is added by routes/agent_v2, where the
seller exclusion check is.
"""
from __future__ import annotations

import os
from typing import Any, Dict, Iterable, List, Optional

from services.external_referral_readiness import EXTERNAL_REFERRAL_AGE_ONLY_ANOMALIES
from services.handover_variant_identity import stored_entry_claimed_variant_ids, url_named_variant_id

LIVE_LOOKUP_FLAG = "SEARCH_LIVE_LOOKUP_ENABLED"  # default off: no block is built or sent
LIVE_LOOKUP_KEY = "live_lookup"
MAX_OPTIONS = 10  # what one merchant catalog lookup answers


def live_lookup_enabled() -> bool:
    return str(os.getenv(LIVE_LOOKUP_FLAG) or "").strip().lower() in {"1", "true", "yes", "on"}


def overdue_only(reasons: Iterable[Any]) -> bool:
    """Every reason says only that nobody looked recently. A wrong market, currency or option is not that."""
    return set(reasons or ()) <= EXTERNAL_REFERRAL_AGE_ONLY_ANOMALIES


def live_lookup_variant_id(entry: Any) -> Optional[str]:
    """The ONE merchant variant id a stored seed entry CLAIMS (variant_id, variantId, id,
    shopify_variant_id, source_variant_id -- a JSON-LD @id's `?variant=N` included -- plus its own
    `url`'s `variant=`), or None when it claims none or several. Never `sku`: on this corpus an
    8+-digit sku is routinely a barcode, which would either name a wrong id or make a real one
    ambiguous (review of #2629)."""
    if not isinstance(entry, dict):
        return None
    ids = set(stored_entry_claimed_variant_ids(entry))
    named = url_named_variant_id(entry.get("url"))
    if named:
        ids.add(named)
    ids = sorted(i for i in ids if i.isdigit())
    return ids[0] if len(ids) == 1 else None


def live_lookup_for_search(
    seed_variants: List[Dict[str, Any]], *, currency: Any, reasons: Iterable[Any]
) -> Optional[Dict[str, Any]]:
    """Every option or none: a read that leaves one out would let the stored list choose for the buyer."""
    if not overdue_only(reasons) or not 1 <= len(seed_variants) <= MAX_OPTIONS:
        return None
    options = [
        {"lookup_variant_id": live_lookup_variant_id(v), "title": str(v.get("title") or v.get("name") or "").strip()[:128]}
        for v in seed_variants
    ]
    ids = {o["lookup_variant_id"] for o in options}
    if None in ids or len(ids) != len(options):
        return None
    return {"currency": str(currency or "").strip().upper(), "options": options}

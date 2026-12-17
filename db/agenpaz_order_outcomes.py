"""db/agenpaz_order_outcomes.py -- what a finished AgenPaz order proved, written back after it ended (migration 332,
hand-applied).

Peng's rule (12-16): an order is placed without its offer in our commerce index; the product and the seller go into
the index AFTERWARDS, with conversion and other transaction data. This is that write-back.

ONE ROW PER PURCHASE (`purchase_id`): an A2A purchase of the live path -- a dynamic AgenPaz purchase
(`agenpaz_seller_id`, migration 330) with its live evidence (migration 318) -- once it reached a terminal state.
The store and seller it was bought from, the product and variant the live read bound, the price that read proved,
and how it ended (completed, failed, refused, expired), when, and which agent sent it.

POINTERS AND EVIDENCE, NEVER TRUTH. Nothing reads this table to price, admit or refuse a purchase: the live read
always decides (tests/test_agenpaz_order_outcomes.py fails on any reader). It is a table of its own, not rows in
`catalog_products` / `catalog_offers`: a catalog row would make the item "known" to `shopify_link_evidence._known`
and send the dial-off lane to the indexed resolver and its stored price.

NO BUYER DATA. `_DUE` names its columns one by one: never the buyer's email, address, reference, card, payment
token, order number, link or click.

WHEN. `sweep` runs at the end of every A2A rail worker tick (`a2a_rail_worker.run_tick`), after the steps, and only
while `AGENPAZ_ORDER_WRITEBACK_ENABLED=1` (default off: no query at all). A sweep, not a hook on each terminal write:
the worker, the expiry sweep, the operator closes and the contact purge all end purchases, and a lost write is
caught on the next tick. Terminal purchases of the last `LOOKBACK_DAYS`, at most `BATCH` a tick.

IDEMPOTENT. `purchase_id` is the key; `INSERT ... ON CONFLICT DO NOTHING`, and a written purchase is not selected
again. A terminal state never changes (a2a_rail_ledger.ALLOWED_TRANSITIONS), so the first write is final.

BEST-EFFORT. `sweep` never raises: a lost write is logged by its error type (no value) and tried again next tick.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any, Dict, Mapping, Optional

from db import agenpaz_store_verdicts as verdicts
from db.database import IS_POSTGRES, database

logger = logging.getLogger(__name__)

TABLE = "agenpaz_order_outcomes"
SWITCH = "AGENPAZ_ORDER_WRITEBACK_ENABLED"
BATCH = 25
LOOKBACK_DAYS = 30
OUTCOMES = ("completed", "failed", "refused", "expired")
#: The live evidence's product keys (services/payment_orchestration/shopify_link_evidence: PREFIX, OTHER_PREFIX).
PLATFORMS = (("shopify_live:v1:", "shopify"), ("storefront_live:v1:", "storefront"))
_CODE = re.compile(r"^[a-z0-9_:.-]{1,64}\Z")


def enabled() -> bool:
    return os.getenv(SWITCH) == "1"


_CUTOFF_PG = "clock_timestamp() - (CAST(:days AS INTEGER) * INTERVAL '1 day')"
_CUTOFF_SQLITE = "datetime('now', '-' || :days || ' days')"

#: Terminal live-path purchases not written yet, read from the (small) evidence table and joined on the purchase's
#: key. Only evidence that agrees with its purchase (key, seller, price, quantity): what the worker re-proved.
#: EVERY COLUMN BY NAME: no buyer column is ever read here.
_DUE = """
    SELECT p.id, p.agent_id, p.state, p.refusal_reason, p.last_error_code, p.merchant_domain, p.product_key,
           p.product_name, p.variant_title, p.quantity, p.currency, p.our_price_minor, p.final_total_minor,
           p.created_at, p.terminal_at, p.agenpaz_seller_id,
           e.shop_domain, e.product_id, e.handle, e.variant_id, e.vendor, e.observed_at
      FROM a2a_shopify_link_evidence e
      JOIN a2a_rail_purchases p ON p.id = e.purchase_id
     WHERE p.state IN ('completed', 'failed', 'refused', 'expired')
       AND p.agenpaz_seller_id IS NOT NULL AND p.terminal_at IS NOT NULL AND p.terminal_at > {cutoff}
       AND e.product_key = p.product_key AND e.merchant_id = p.agenpaz_seller_id
       AND e.unit_minor = p.our_price_minor AND e.quantity = p.quantity
       AND NOT EXISTS (SELECT 1 FROM agenpaz_order_outcomes o WHERE o.purchase_id = p.id)
     ORDER BY p.terminal_at, p.id
     LIMIT :limit"""

_INSERT = """
    INSERT INTO agenpaz_order_outcomes
          (purchase_id, agent_id, outcome, outcome_code, ordered_at, ended_at, store_host, shop_domain, seller_id,
           platform, product_key, product_id, product_path, variant_id, item_ref, product_title, variant_title,
           brand, market_country, currency, unit_minor, quantity, paid_total_minor, read_at)
    VALUES (:purchase_id, :agent_id, :outcome, :outcome_code, :ordered_at, :ended_at, :store_host, :shop_domain,
            :seller_id, :platform, :product_key, :product_id, :product_path, :variant_id, :item_ref, :product_title,
            :variant_title, :brand, :market_country, :currency, :unit_minor, :quantity, :paid_total_minor, :read_at)
    ON CONFLICT (purchase_id) DO NOTHING
    RETURNING purchase_id"""


def _platform(product_key: Any) -> Optional[str]:
    key = str(product_key or "")
    return next((name for prefix, name in PLATFORMS if key.startswith(prefix)), None)


def _code(row: Mapping[str, Any]) -> Optional[str]:
    """How it ended, as a code: the refusal's reason, else the last error code; anything not code-shaped is dropped."""
    for value in (row["refusal_reason"], row["last_error_code"]):
        text = str(value or "")
        if _CODE.match(text):
            return text
    return None


def outcome_row(row: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The row to write for one due purchase (`_DUE`'s columns), or None when a pointer cannot be named."""
    from services.payment_orchestration import a2a_markets

    platform = _platform(row["product_key"])
    host = verdicts.fold(row["merchant_domain"])
    item = verdicts.item_ref(host, row["handle"], row["variant_id"])
    if row["state"] not in OUTCOMES or platform is None or not host or item is None or not row["vendor"]:
        return None
    paid = row["final_total_minor"]
    return {
        "purchase_id": row["id"], "agent_id": row["agent_id"], "outcome": row["state"], "outcome_code": _code(row),
        "ordered_at": row["created_at"], "ended_at": row["terminal_at"], "store_host": host,
        "shop_domain": verdicts.fold(row["shop_domain"]), "seller_id": row["agenpaz_seller_id"],
        "platform": platform, "product_key": row["product_key"], "product_id": row["product_id"],
        "product_path": row["handle"], "variant_id": row["variant_id"], "item_ref": verdicts.product_ref(item),
        "product_title": row["product_name"], "variant_title": row["variant_title"], "brand": row["vendor"],
        "market_country": a2a_markets.market_for_currency(row["currency"]), "currency": row["currency"],
        "unit_minor": int(row["our_price_minor"]), "quantity": int(row["quantity"]),
        "paid_total_minor": int(paid) if row["state"] == "completed" and paid is not None and int(paid) > 0 else None,
        "read_at": int(row["observed_at"]),
    }


async def sweep(*, limit: int = BATCH) -> int:
    """Write back the terminal live-path purchases not written yet; how many were written. Off: no query, 0.
    Never raises."""
    if not enabled():
        return 0
    try:
        due = await database.fetch_all(
            _DUE.format(cutoff=_CUTOFF_PG if IS_POSTGRES else _CUTOFF_SQLITE),
            {"days": LOOKBACK_DAYS, "limit": max(1, min(int(limit), BATCH))})
    except Exception as exc:  # noqa: BLE001 - the write-back never touches a purchase (a missing table included)
        logger.warning("agenpaz_order_outcomes: due purchases not read error_type=%s", type(exc).__name__)
        return 0
    written = 0
    for row in due:
        values = outcome_row(row)
        if values is None:
            logger.warning("agenpaz_order_outcomes: purchase=%s names no pointer; not written", row["id"])
            continue
        try:
            if await database.fetch_one(_INSERT, values) is not None:
                written += 1
        except Exception as exc:  # noqa: BLE001 - one lost write never stops the rest; tried again next tick
            logger.warning("agenpaz_order_outcomes: purchase=%s not written error_type=%s", row["id"],
                           type(exc).__name__)
    return written

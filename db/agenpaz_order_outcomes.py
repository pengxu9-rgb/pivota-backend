"""db/agenpaz_order_outcomes.py -- what a paid AgenPaz order proved, written back after it completed (migration 332,
hand-applied).

Peng's rule (12-16): an order is placed without its offer in our commerce index; the product and the seller go into
the index AFTERWARDS, with conversion and other transaction data. This is that write-back.

ONE ROW PER PURCHASE (`purchase_id`): an A2A purchase of the live path -- a dynamic AgenPaz purchase
(`agenpaz_seller_id`, migration 330) with its live evidence (migration 318) -- once it COMPLETED. The store and seller
it was bought from, the product and variant the live read bound, the price that read proved, when, and which agent sent
it.

PAID ORDERS ONLY. A purchase that failed, was refused or expired leaves nothing here: its price was read at the store
and never paid, and a price is kept only when an order was paid at it. How such a purchase ended stays on the purchase
itself (`a2a_rail_purchases`). The table still accepts the other outcomes (332's CHECK), and rows written before this
rule can hold them: a reader must ask for `completed`.

POINTERS AND EVIDENCE, NEVER TRUTH. Nothing reads this table to price, admit or refuse a purchase: the live read
always decides (tests/test_agenpaz_order_outcomes.py fails on any reader). It is a table of its own, not rows in
`catalog_products` / `catalog_offers`: a catalog row would make the item "known" to `shopify_link_evidence._known`
and send the dial-off lane to the indexed resolver and its stored price.

NO BUYER DATA. `_DUE` names its columns one by one: never the buyer's email, address, reference, card, payment
token, order number, link or click.

WHEN. `sweep` runs at the end of every A2A rail worker tick (`a2a_rail_worker.run_tick`), after the steps, and only
while `AGENPAZ_ORDER_WRITEBACK_ENABLED=1` (default off: no query at all). A sweep, not a hook on each terminal write:
the worker and the operator closes both complete purchases, and a lost write is caught on the next tick. Purchases
completed in the last `LOOKBACK_DAYS`, at most `BATCH` a tick.

IDEMPOTENT. `purchase_id` is the key; `INSERT ... ON CONFLICT DO NOTHING`, and a written purchase is not selected
again. A terminal state never changes (a2a_rail_ledger.ALLOWED_TRANSITIONS), so the first write is final.

EVERY DUE PURCHASE IS WRITTEN ONCE, OR SKIPPED ONCE. The due read is oldest first, a batch at a time, so a purchase
that stayed due would hold up every purchase behind it. One whose pointers cannot be named (`outcome_row` is None),
or whose row the database refuses for its data (SQLSTATE class 22 or 23: a value too long, a CHECK), gets a SKIP row:
its purchase, agent, seller, outcome and times, `skip_reason` (`no_pointer` / `unwritable`) and no pointer or
evidence at all (migration 332's ck_agenpaz_order_outcomes_written). Each of those values comes from a purchases
column no wider than its own, so a skip row is never refused for its data. Any other failure (a timeout, a lost
connection, the table missing) is transient: the purchase stays due and is tried again next tick.

BOUNDED. The sweep runs inside the worker tick, after its steps: it must never delay the next tick's money steps.
On Postgres every statement carries its own `statement_timeout` (`READ_TIMEOUT_MS`, `WRITE_TIMEOUT_MS`), in a
transaction of its own, and no write starts once `BUDGET_SECONDS` have passed (the rest wait for the next tick).
Nothing is cancelled mid-statement. The due read is index-backed: migration 332's partial index on the purchases
(`ix_a2a_rail_purchases_agenpaz_ended`: dynamic purchases in a terminal state, by `terminal_at`), the evidence and
this table by their primary keys (tests/test_agenpaz_order_outcomes.py shows the plan on Postgres).

RETENTION. A row is kept `RETENTION_DAYS` (395: 13 months) after its purchase ended, then the same sweep deletes it,
at most `PURGE_BATCH` a tick (by `ix_agenpaz_order_outcomes_ended_at`). The lookback (30 days) is far inside it, so a
purged purchase is never written again.

BEST-EFFORT. `sweep` never raises: a lost write is logged by its error type (no value) and tried again next tick.
"""
from __future__ import annotations

import logging
import os
import re
import time
from typing import Any, Callable, Dict, Mapping, Optional

from db import agenpaz_store_verdicts as verdicts
from db.database import IS_POSTGRES, database

logger = logging.getLogger(__name__)

TABLE = "agenpaz_order_outcomes"
SWITCH = "AGENPAZ_ORDER_WRITEBACK_ENABLED"
BATCH = 25
LOOKBACK_DAYS = 30
RETENTION_DAYS = 395
PURGE_BATCH = 500
#: Postgres statement timeouts (ms) and the sweep's whole budget (s): a slow read never holds up the next tick.
READ_TIMEOUT_MS = 2000
WRITE_TIMEOUT_MS = 1000
BUDGET_SECONDS = 3.0
#: The one state that is written. Also in `_DUE`, as a literal: the planner proves 332's partial index from it.
WRITTEN_STATE = "completed"
#: The live evidence's product keys (services/payment_orchestration/shopify_link_evidence: PREFIX, OTHER_PREFIX).
PLATFORMS = (("shopify_live:v1:", "shopify"), ("storefront_live:v1:", "storefront"))
_CODE = re.compile(r"^[a-z0-9_:.-]{1,64}\Z")
#: Every pointer and evidence column: all set on a written row, all NULL on a skip (migration 332's CHECK).
POINTERS = ("store_host", "shop_domain", "platform", "product_key", "product_id", "product_path", "variant_id",
            "item_ref", "product_title", "variant_title", "brand", "market_country", "currency", "unit_minor",
            "quantity", "paid_total_minor", "read_at")
NO_POINTER = "no_pointer"
UNWRITABLE = "unwritable"


def enabled() -> bool:
    return os.getenv(SWITCH) == "1"


# now(), not clock_timestamp(): a stable cutoff is an index bound (a volatile one is a filter on every row).
_CUTOFF_PG = "now() - (CAST(:days AS INTEGER) * INTERVAL '1 day')"
_CUTOFF_SQLITE = "datetime('now', '-' || :days || ' days')"

#: Completed live-path purchases not written yet: the purchases by 332's partial index (`state = 'completed'` implies its
#: predicate, so the planner can use it), their evidence and this table by primary key. Only evidence that agrees
#: with its purchase (key, seller, price, quantity): what the worker re-proved.
#: EVERY COLUMN BY NAME: no buyer column is ever read here.
_DUE = """
    SELECT p.id, p.agent_id, p.state, p.refusal_reason, p.last_error_code, p.merchant_domain, p.product_key,
           p.product_name, p.variant_title, p.quantity, p.currency, p.our_price_minor, p.final_total_minor,
           p.created_at, p.terminal_at, p.agenpaz_seller_id,
           e.shop_domain, e.product_id, e.handle, e.variant_id, e.vendor, e.observed_at
      FROM a2a_rail_purchases p
      JOIN a2a_shopify_link_evidence e ON e.purchase_id = p.id
     WHERE p.agenpaz_seller_id IS NOT NULL AND p.state = 'completed'
       AND p.terminal_at > {cutoff}
       AND e.product_key = p.product_key AND e.merchant_id = p.agenpaz_seller_id
       AND e.unit_minor = p.our_price_minor AND e.quantity = p.quantity
       AND NOT EXISTS (SELECT 1 FROM agenpaz_order_outcomes o WHERE o.purchase_id = p.id)
     ORDER BY p.terminal_at, p.id
     LIMIT :limit"""

_INSERT = """
    INSERT INTO agenpaz_order_outcomes
          (purchase_id, agent_id, outcome, outcome_code, ordered_at, ended_at, store_host, shop_domain, seller_id,
           platform, product_key, product_id, product_path, variant_id, item_ref, product_title, variant_title,
           brand, market_country, currency, unit_minor, quantity, paid_total_minor, read_at, skip_reason)
    VALUES (:purchase_id, :agent_id, :outcome, :outcome_code, :ordered_at, :ended_at, :store_host, :shop_domain,
            :seller_id, :platform, :product_key, :product_id, :product_path, :variant_id, :item_ref, :product_title,
            :variant_title, :brand, :market_country, :currency, :unit_minor, :quantity, :paid_total_minor, :read_at,
            :skip_reason)
    ON CONFLICT (purchase_id) DO NOTHING
    RETURNING purchase_id"""


#: Rows past retention, oldest first, a batch at a time.
_PURGE = """
    DELETE FROM agenpaz_order_outcomes
     WHERE purchase_id IN (SELECT purchase_id FROM agenpaz_order_outcomes
                            WHERE ended_at < {cutoff} ORDER BY ended_at LIMIT :limit)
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
    if row["state"] != WRITTEN_STATE or platform is None or not host or item is None or not row["vendor"]:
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
        "paid_total_minor": int(paid) if paid is not None and int(paid) > 0 else None,
        "read_at": int(row["observed_at"]), "skip_reason": None,
    }


def skipped_row(row: Mapping[str, Any], reason: str) -> Dict[str, Any]:
    """The skip row for one due purchase: who, how and when it ended, `reason`, and no pointer or evidence."""
    return {
        "purchase_id": row["id"], "agent_id": row["agent_id"], "outcome": row["state"], "outcome_code": _code(row),
        "ordered_at": row["created_at"], "ended_at": row["terminal_at"], "seller_id": row["agenpaz_seller_id"],
        "skip_reason": reason, **{name: None for name in POINTERS},
    }


def _refused_for_its_data(exc: BaseException) -> bool:
    """The database refused the row for what it holds (SQLSTATE class 22 data exception or 23 integrity constraint):
    the same row would be refused on every tick. Anything else may pass next tick."""
    state = str(getattr(exc, "sqlstate", "") or "")
    if state:
        return state[:2] in ("22", "23")
    return type(exc).__name__ in ("IntegrityError", "DataError")  # sqlite3 and DB-API drivers name no SQLSTATE


async def _bounded(run: Callable[[], Any], timeout_ms: int) -> Any:
    """`run()` in a transaction of its own; on Postgres under its own statement_timeout (the server ends the statement,
    nothing is cancelled here). Raises what it raised."""
    async with database.transaction():
        if IS_POSTGRES:
            await database.execute(f"SET LOCAL statement_timeout = {int(timeout_ms)}")
        return await run()


async def _insert(values: Mapping[str, Any]) -> bool:
    return await _bounded(lambda: database.fetch_one(_INSERT, values), WRITE_TIMEOUT_MS) is not None


async def sweep(*, limit: int = BATCH, clock: Callable[[], float] = time.monotonic) -> Dict[str, int]:
    """Write back the completed live-path purchases not written yet (or skip each that cannot be written), then purge
    what is past retention. The counts (`written_back`, `outcomes_skipped`, `outcomes_purged`), only those not zero.
    Off: no query, {}. Never raises."""
    if not enabled():
        return {}
    counts: Dict[str, int] = {}
    deadline = clock() + BUDGET_SECONDS
    cutoff = _CUTOFF_PG if IS_POSTGRES else _CUTOFF_SQLITE
    try:
        due = await _bounded(lambda: database.fetch_all(
            _DUE.format(cutoff=cutoff), {"days": LOOKBACK_DAYS, "limit": max(1, min(int(limit), BATCH))}),
            READ_TIMEOUT_MS)
    except Exception as exc:  # noqa: BLE001 - the write-back never touches a purchase (a missing table included)
        logger.warning("agenpaz_order_outcomes: due purchases not read error_type=%s", type(exc).__name__)
        return counts
    for done, row in enumerate(due):
        if clock() >= deadline:
            logger.info("agenpaz_order_outcomes: budget spent; %d due purchase(s) wait for the next tick",
                        len(due) - done)
            return counts
        values, reason = outcome_row(row), NO_POINTER
        if values is not None:
            try:
                if await _insert(values):
                    counts["written_back"] = counts.get("written_back", 0) + 1
                continue
            except Exception as exc:  # noqa: BLE001 - one lost write never stops the rest
                if not _refused_for_its_data(exc):
                    logger.warning("agenpaz_order_outcomes: purchase=%s not written error_type=%s; tried again next"
                                   " tick", row["id"], type(exc).__name__)
                    continue
                reason = UNWRITABLE
                logger.warning("agenpaz_order_outcomes: purchase=%s refused for its data error_type=%s; skipped",
                               row["id"], type(exc).__name__)
        try:
            if await _insert(skipped_row(row, reason)):
                counts["outcomes_skipped"] = counts.get("outcomes_skipped", 0) + 1
                logger.info("agenpaz_order_outcomes: purchase=%s skipped reason=%s", row["id"], reason)
        except Exception as exc:  # noqa: BLE001 - tried again next tick
            logger.warning("agenpaz_order_outcomes: purchase=%s skip not written error_type=%s", row["id"],
                           type(exc).__name__)
    if clock() >= deadline:
        return counts
    try:
        purged = await _bounded(lambda: database.fetch_all(
            _PURGE.format(cutoff=cutoff), {"days": RETENTION_DAYS, "limit": PURGE_BATCH}), READ_TIMEOUT_MS)
        if purged:
            counts["outcomes_purged"] = len(purged)
    except Exception as exc:  # noqa: BLE001 - an unpurged row waits for the next tick
        logger.warning("agenpaz_order_outcomes: retention purge failed error_type=%s", type(exc).__name__)
    return counts

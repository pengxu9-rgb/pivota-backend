"""db/agenpaz_store_verdicts.py -- what live store reads showed about a store, for the AgenPaz product-link lanes
(migration 331, hand-applied).

ONE ROW PER STORE HOST (www folded) AND MARKET (product_ref ''): the latest verdict a LIVE read or a checkout gave.
  * `positive`: a first-sight check passed (source `first_sight`), or a checkout completed (`checkout`);
  * `negative`: a check or a checkout failed for a reason the STORE gave (`reason`: card_not_accepted,
    login_required, no_guest_checkout, guest_cart_unavailable, checkout_pay_disabled). Our own errors, timeouts
    and rate limits are never written here.

NEVER BUILT FROM THE INDEX. Nothing here reads catalog, Tier B or merchant_purchasability rows: only the
recorders below, called from the live paths, write it.

EXPIRY IS READ TIME. A row is never deleted to expire it: `standing` compares `checked_at` with the dials
(`AGENPAZ_STORE_NEGATIVE_DAYS`, default 7; `AGENPAZ_STORE_POSITIVE_HOURS`, default 24), so a dial change applies
at once. An expired row is as if absent.

A PRODUCT-LEVEL SIGNAL IS NOT A STORE'S VERDICT ON ITS OWN. `card_not_accepted` and `guest_cart_unavailable`
come from one item (its Offer, its cart). Each is first recorded for that item alone (product_ref: a digest of
`item_ref`, the same on the web and in the worker); it refuses nothing. Only when unexpired signals stand for at
least `STORE_WIDE_AFTER` (2) DISTINCT items of the store and market is the store's negative written, with the reason
most of those items gave (the latest on a tie). Without an item named, nothing is recorded. A completed checkout
clears the store's item signals in that market: only signals after it count.

WHO WINS. A negative and a checkout positive replace whatever is there, except that a FIRST-SIGHT negative never
replaces an unexpired CHECKOUT positive (a completed checkout outweighs a product read). A first-sight positive never
replaces an unexpired negative (a product read does not prove the checkout a negative was about).

UNREADABLE IS NOT CLEAR. `standing` raises on any database error (a missing table included); the caller refuses.
A recorder never raises: a lost record is logged.
"""
from __future__ import annotations

import hashlib
import logging
import math
import os
from dataclasses import dataclass
from typing import Optional

from db.database import IS_POSTGRES, database

logger = logging.getLogger(__name__)

TABLE = "agenpaz_store_verdicts"
NEGATIVE_DAYS = "AGENPAZ_STORE_NEGATIVE_DAYS"
POSITIVE_HOURS = "AGENPAZ_STORE_POSITIVE_HOURS"

STORE_REASONS = frozenset({
    "card_not_accepted", "login_required", "no_guest_checkout", "guest_cart_unavailable", "checkout_pay_disabled",
})
#: Reasons one item gives: store-wide only once `STORE_WIDE_AFTER` distinct items gave one.
PRODUCT_REASONS = frozenset({"card_not_accepted", "guest_cart_unavailable"})
STORE_WIDE_AFTER = 2
POSITIVE_REASONS = frozenset({"first_sight_passed", "checkout_completed"})
SOURCES = frozenset({"first_sight", "checkout"})


def _dial(name: str, default: float, low: float, high: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value <= 0:
        logger.error("agenpaz_store_verdicts: %s=%r is not usable; using %s", name, raw, default)
        return default
    return min(high, max(low, value))


def negative_seconds() -> float:
    return _dial(NEGATIVE_DAYS, 7, 1 / 24, 90) * 86400


def positive_seconds() -> float:
    return _dial(POSITIVE_HOURS, 24, 1 / 60, 24 * 30) * 3600


def fold(host: str) -> str:
    return str(host or "").strip().lower().rstrip(".").removeprefix("www.")


@dataclass(frozen=True)
class Standing:
    negative: Optional[str] = None  # the store's reason, while unexpired
    positive: bool = False  # a positive inside its TTL


_AGE_PG = "CAST(EXTRACT(EPOCH FROM (now() - checked_at)) AS DOUBLE PRECISION)"
_AGE_SQLITE = "((julianday('now') - julianday(checked_at)) * 86400.0)"

_READ = """SELECT verdict, reason, {age} AS age_seconds FROM agenpaz_store_verdicts
            WHERE store_host = :host AND market_country = :market AND product_ref = ''"""


async def standing(host: str, market: str) -> Standing:
    row = await database.fetch_one(_READ.format(age=_AGE_PG if IS_POSTGRES else _AGE_SQLITE),
                                   {"host": fold(host), "market": market})
    if row is None:
        return Standing()
    age = float(row["age_seconds"])
    if row["verdict"] == "negative":
        return Standing(negative=row["reason"]) if age <= negative_seconds() else Standing()
    return Standing(positive=age <= positive_seconds())


_UPSERT = """
    INSERT INTO agenpaz_store_verdicts AS v (store_host, market_country, product_ref, verdict, source, reason,
                                             checked_at)
    VALUES (:host, :market, :product_ref, :verdict, :source, :reason, CURRENT_TIMESTAMP)
    ON CONFLICT (store_host, market_country, product_ref) DO UPDATE
       SET verdict = EXCLUDED.verdict, source = EXCLUDED.source, reason = EXCLUDED.reason,
           checked_at = EXCLUDED.checked_at
     {where}
    """
# A first-sight positive leaves an unexpired negative standing.
_KEEP_NEGATIVE = "WHERE NOT (v.verdict = 'negative' AND {age} <= CAST(:keep_seconds AS DOUBLE PRECISION))"
# A first-sight negative leaves an unexpired checkout positive standing.
_KEEP_CHECKOUT = ("WHERE NOT (v.verdict = 'positive' AND v.source = 'checkout'"
                  " AND {age} <= CAST(:keep_seconds AS DOUBLE PRECISION))")
_ITEMS = """SELECT reason, COUNT(*) AS items FROM agenpaz_store_verdicts
             WHERE store_host = :host AND market_country = :market AND product_ref <> '' AND verdict = 'negative'
               AND {age} <= CAST(:negative_seconds AS DOUBLE PRECISION)
             GROUP BY reason ORDER BY COUNT(*) DESC, MAX(checked_at) DESC, reason"""
_CLEAR_ITEMS = """DELETE FROM agenpaz_store_verdicts
                   WHERE store_host = :host AND market_country = :market AND product_ref <> ''"""


def item_ref(host: str, path: str, variant: str) -> Optional[str]:
    """THE one name of an item, on the web and in the worker alike: the store host (www folded), the product page's
    path (a bare Shopify handle is its /products/ page; no trailing slash) and the variant ID. Never a product key
    (it changes with a store's rename). A page whose handle (path) changes is a new item: its signals start again.
    None when a part is missing."""
    host, path, variant = fold(host), str(path or "").strip(), str(variant or "").strip()
    if not host or not path or not variant:
        return None
    if not path.startswith("/"):
        path = "/products/" + path
    return f"{host}|{path.rstrip('/') or '/'}|{variant}"


def product_ref(item: str) -> str:
    return hashlib.sha256(str(item).encode("utf-8")).hexdigest()[:16]


async def _write(host: str, market: str, verdict: str, source: str, reason: str, *, ref: str = "") -> bool:
    age = (_AGE_PG if IS_POSTGRES else _AGE_SQLITE).replace("checked_at", "v.checked_at")
    params = {"host": fold(host), "market": market, "verdict": verdict, "source": source, "reason": reason,
              "product_ref": ref}
    where = ""
    if ref:
        pass  # an item's own row: the latest signal for that item
    elif verdict == "positive" and source == "first_sight":
        where = _KEEP_NEGATIVE.format(age=age)
        params["keep_seconds"] = negative_seconds()
    elif verdict == "negative" and source == "first_sight":
        where = _KEEP_CHECKOUT.format(age=age)
        params["keep_seconds"] = positive_seconds()
    try:
        await database.execute(_UPSERT.format(where=where), params)
        return True
    except Exception as exc:  # noqa: BLE001 - a lost record never fails the purchase it describes
        logger.warning("agenpaz_store_verdicts: %s not recorded host=%s error_type=%s",
                       verdict, fold(host), type(exc).__name__)
        return False


async def record_negative(host: str, market: str, reason: str, *, source: str, product: Optional[str] = None) -> bool:
    """The store's own refusal. A product-level reason (PRODUCT_REASONS) needs the item (`product`): it is the
    store's negative only once `STORE_WIDE_AFTER` distinct items stand; without an item, nothing is recorded."""
    if reason not in STORE_REASONS or source not in SOURCES:
        raise ValueError("not a store-side reason")
    if reason not in PRODUCT_REASONS:
        return await _write(host, market, "negative", source, reason)
    if not product:
        logger.info("agenpaz_store_verdicts: %s with no item named; not recorded host=%s", reason, fold(host))
        return False
    if not await _write(host, market, "negative", source, reason, ref=product_ref(product)):
        return False
    try:
        counted = await database.fetch_all(
            _ITEMS.format(age=_AGE_PG if IS_POSTGRES else _AGE_SQLITE),
            {"host": fold(host), "market": market, "negative_seconds": negative_seconds()})
    except Exception as exc:  # noqa: BLE001 - uncounted: the store-wide negative waits for the next signal
        logger.warning("agenpaz_store_verdicts: items not counted host=%s error_type=%s", fold(host),
                       type(exc).__name__)
        return False
    if sum(int(row["items"]) for row in counted) < STORE_WIDE_AFTER:
        return True
    # Mixed reasons: the one most items gave; on a tie the latest, this signal's own when it is among them.
    most = int(counted[0]["items"])
    tied = [row["reason"] for row in counted if int(row["items"]) == most]
    return await _write(host, market, "negative", source, reason if reason in tied else tied[0])


async def record_positive(host: str, market: str, *, source: str) -> bool:
    if source not in SOURCES:
        raise ValueError("source")
    reason = "first_sight_passed" if source == "first_sight" else "checkout_completed"
    written = await _write(host, market, "positive", source, reason)
    if source == "checkout" and written:
        # Only a positive that was written clears them (a lost positive leaves the signals standing).
        # A completed checkout outweighs the item signals before it: only later ones count toward a store negative.
        try:
            await database.execute(_CLEAR_ITEMS, {"host": fold(host), "market": market})
        except Exception as exc:  # noqa: BLE001 - a lost clear leaves old signals counting until they expire
            logger.warning("agenpaz_store_verdicts: item signals not cleared host=%s error_type=%s", fold(host),
                           type(exc).__name__)
    return written

"""db/seller_proof_check.py -- the seller proof state's check (ADR-029 Am3 items 5 and 6): may this live seller take
this order now? The rules are services/seller_proof_state.py (`purchase_allowed`); the rows are migration 336's,
written by db/seller_proof_writer.py.

Two calls, for the two places a purchase needs them:

- `verdict(host, market, total_minor=..., currency=...)`: whether the seller's proof state lets an order of this total
  go ahead. A `blocked` seller never does; a `trial` seller only with no other open trial order and a total at most
  the fixed trial cap for its currency; a `proven` seller always. A seller with no row yet
  is in `trial`. When it says no, the offer is shown as a link, not offered for purchase.
- `open_trial_order(purchase_id, host, market)`: marks this purchase as the seller's one open trial order. The unique
  partial index on `seller_proof_orders` (336) lets only one in at a time, so two purchases racing for the slot cannot
  both win. The writer releases the slot when the purchase ends. A proven seller needs no slot.

SELLER_PROOF_STATE decides what a caller gets:
- `off` (default): no query at all; every verdict allows, `open_trial_order` claims nothing and answers True.
- `report`: the real verdict is computed and logged, but the answer always allows, so nothing changes for a buyer. The
  slot is recorded, and a lost race is logged, not refused.
- `on`: the answer is the verdict. A proof state that cannot be read refuses (`proof_state_unavailable`), since a
  blocked seller must never be paid on a slow read.

The rail worker checks the all-in quote before taking the slot and checks again at checkout relay.
The gateway uses batch_verdicts for a single read across up to 50 offers when enabled.
"""
from __future__ import annotations

import asyncio
import logging
from collections import Counter
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from db import agenpaz_store_verdicts as verdicts
from db.database import IS_POSTGRES, database
from db.seller_proof_writer import _DOMAIN
from services import seller_proof_state as sps
from services.payment_orchestration import a2a_markets

logger = logging.getLogger(__name__)

READ_TIMEOUT_MS = 1000
BATCH_TIMEOUT_MS = 300
BATCH_LIMIT = 50
UNAVAILABLE = "proof_state_unavailable"
UNSEATED = "proof_seller_unseated"


@dataclass(frozen=True)
class Verdict:
    allowed: bool  # what the caller acts on
    reason: str  # sps.purchase_allowed's reason, or "off", UNAVAILABLE, UNSEATED
    would_refuse: bool = False  # report mode: the verdict said no, the answer still allows


def seller(host: Any, market: Any) -> Optional[tuple]:
    """(canonical domain, market) or None when either cannot be a proof state key (336's CHECKs)."""
    domain = verdicts.fold(host)
    code = str(market or "").strip().upper()
    if not (_DOMAIN.match(domain) and "." in domain) or len(code) != 2 or not code.isalpha():
        return None
    if any(not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
           for label in domain.split(".")):
        return None
    return domain, code


def _offer_key(host: Any, market: Any, currency: str) -> Optional[tuple]:
    """Only the market the rail writer would use can authorize this offer."""
    key = seller(host, market)
    return key if key and key[1] == a2a_markets.market_for_currency(currency) else None


_STATE = """SELECT state, good_orders, blocked_code FROM seller_proof_state
             WHERE canonical_domain = :d AND market = :m"""
_OPEN = """SELECT purchase_id FROM seller_proof_orders
            WHERE canonical_domain = :d AND market = :m AND trial_open AND purchase_id <> :p"""


async def _read(domain: str, market: str, purchase_id: str) -> tuple:
    async with database.transaction():
        if IS_POSTGRES:
            await database.execute(f"SET LOCAL statement_timeout = {int(READ_TIMEOUT_MS)}")
        state = await database.fetch_one(_STATE, {"d": domain, "m": market})
        other = await database.fetch_one(_OPEN, {"d": domain, "m": market, "p": purchase_id})
    return state, other is not None


def _answer(mode: str, ok: bool, reason: str, where: Optional[str]) -> Verdict:
    if ok:
        return Verdict(True, reason)
    if mode == "report":
        if where is not None:  # batch callers log a single summary
            logger.info("seller_proof_state: would refuse %s reason=%s (report mode, allowed)", where, reason)
        return Verdict(True, reason, would_refuse=True)
    return Verdict(False, reason)


async def verdict(host: Any, market: Any, *, total_minor: int, currency: str,
                  purchase_id: Optional[str] = None, env: Optional[Mapping[str, str]] = None,
                  _snapshot: Optional[Mapping[tuple, tuple]] = None) -> Verdict:
    """May this seller take an order of `total_minor` in `currency` now? `purchase_id`: the purchase asking, whose own
    open trial order is not "another" one. Never raises."""
    mode = sps.mode(env)
    if mode == "off":
        return Verdict(True, "off")
    key = _offer_key(host, market, currency)
    if key is None:
        return _answer(mode, False, UNSEATED, "invalid seller or market" if _snapshot is None else None)
    domain, code = key
    where = f"seller={domain} market={code}" if _snapshot is None else None
    try:
        if _snapshot is None:
            row, other_open = await _read(domain, code, str(purchase_id or ""))
        else:
            # Serving never owns a slot. A missing snapshot key is a failed read, never a second query.
            if key not in _snapshot:
                return _answer(mode, False, UNAVAILABLE, None)
            row, other_open = _snapshot[key]
    except Exception as exc:  # noqa: BLE001 - a read that fails refuses in `on`, allows in `report`
        logger.warning("seller_proof_state: %s not read error_type=%s", where, type(exc).__name__)
        return _answer(mode, False, UNAVAILABLE, where)
    state = None if row is None else sps.ProofState(domain, code, state=row["state"],
                                                     good_orders=int(row["good_orders"]),
                                                     blocked_code=row["blocked_code"])
    ok, reason = sps.purchase_allowed(state, total_minor=total_minor, currency=currency,
                                      has_open_trial_order=other_open, env=env)
    return _answer(mode, ok, reason, where)


async def _batch_read(keys: set[tuple]) -> dict[tuple, tuple]:
    """One statement, including open slots even when there is no state row. Bind every key."""
    params = {}
    pairs = []
    for i, (domain, market) in enumerate(sorted(keys)):
        params[f"d{i}"] = domain
        params[f"m{i}"] = market
        pairs.append(f"(:d{i}, :m{i})")
    match = "(canonical_domain, market) IN (" + ", ".join(pairs) + ")"
    sql = f"""
        SELECT canonical_domain, market, state, good_orders, blocked_code
          FROM seller_proof_state WHERE {match}
        UNION ALL
        SELECT canonical_domain, market, NULL, NULL, NULL
          FROM seller_proof_orders WHERE trial_open AND {match}"""
    async with database.transaction():
        if IS_POSTGRES:
            await database.execute(f"SET LOCAL statement_timeout = {BATCH_TIMEOUT_MS}")
        rows = await database.fetch_all(sql, params)
    states, opened = {}, set()
    for row in rows:
        key = row["canonical_domain"], row["market"]
        if row["state"] is None:
            opened.add(key)
        else:
            states[key] = row
    return {key: (states.get(key), key in opened) for key in keys}


async def batch_verdicts(items: list[Mapping[str, Any]]) -> list[Verdict]:
    """Read each seller once. Price, currency and output position still belong to each input."""
    if len(items) > BATCH_LIMIT:
        raise ValueError("too many verdicts")
    mode = sps.mode()
    if mode == "off":
        return [Verdict(True, "off") for _ in items]
    keys = {key for item in items if (key := _offer_key(item["host"], item["market"], item["currency"]))}
    snapshot = {}
    if keys:
        try:
            # Also bound connection acquisition and SQLite reads.
            snapshot = await asyncio.wait_for(_batch_read(keys), timeout=BATCH_TIMEOUT_MS / 1000)
        except Exception as exc:
            logger.warning("seller_proof_state: batch not read count=%d error_type=%s", len(keys), type(exc).__name__)
    answers = [await verdict(item["host"], item["market"], total_minor=item["total_minor"],
                             currency=item["currency"], _snapshot=snapshot) for item in items]
    if mode == "report":
        counts = Counter(answer.reason for answer in answers if answer.would_refuse)
        if counts:
            logger.info("seller_proof_state: batch would refuse counts=%s", dict(counts))
    return answers


_ENSURE = """INSERT INTO seller_proof_state (canonical_domain, market) VALUES (:d, :m)
             ON CONFLICT (canonical_domain, market) DO NOTHING"""
_LOCK = "SELECT state FROM seller_proof_state WHERE canonical_domain = :d AND market = :m" + (
    " FOR UPDATE" if IS_POSTGRES else "")
_CLAIM = """INSERT INTO seller_proof_orders (purchase_id, canonical_domain, market, trial_open)
            VALUES (:p, :d, :m, true)
            ON CONFLICT (purchase_id) DO UPDATE SET trial_open = true, updated_at = CURRENT_TIMESTAMP
             WHERE seller_proof_orders.settled_at IS NULL
            RETURNING purchase_id"""


async def before_vic_quote(host: Any, market: Any, purchase_id: str) -> Verdict:
    """Check admission before requesting a fresh quote. The price and slot decision follows that read."""
    mode = sps.mode()
    if mode == "off":
        return Verdict(True, "off")
    key = seller(host, market)
    if key is None:
        return _answer(mode, False, UNSEATED, "before VIC quote")
    try:
        row, busy = await _read(*key, purchase_id)
    except Exception:
        return _answer(mode, False, UNAVAILABLE, "before VIC quote")
    state = row["state"] if row else sps.TRIAL
    if state == sps.BLOCKED:
        return _answer(mode, False, "seller_blocked", "before VIC quote")
    if state == sps.TRIAL and busy:
        return _answer(mode, False, "trial_order_open", "before VIC quote")
    return Verdict(True, "awaiting_quote")


def _lost_race(exc: BaseException) -> bool:
    import sqlite3

    state = str(getattr(exc, "sqlstate", "") or "")
    if state:
        return state == "23505"
    return (isinstance(exc, sqlite3.IntegrityError)
            and getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_CONSTRAINT_UNIQUE)


async def open_trial_order(purchase_id: str, host: Any, market: Any,
                           env: Optional[Mapping[str, str]] = None) -> bool | str:
    """Mark `purchase_id` as the seller's one open trial order. True: it holds the slot, or none is needed (a proven
    seller, or `off`). False in `on` when another purchase holds it, the seller is blocked or the purchase ended.
    Return UNAVAILABLE for a storage error so the worker can hold and retry.
    In `report` every answer is True and a loss is only logged. Never raises."""
    mode = sps.mode(env)
    if mode == "off":
        return True
    key = seller(host, market)
    if key is None:
        return mode == "report"
    domain, code = key
    try:
        async with database.transaction():
            if IS_POSTGRES:
                await database.execute(f"SET LOCAL statement_timeout = {int(READ_TIMEOUT_MS)}")
            await database.execute(_ENSURE, {"d": domain, "m": code})
            row = await database.fetch_one(_LOCK, {"d": domain, "m": code})
            if row is not None and row["state"] == sps.PROVEN:
                return True
            if row is not None and row["state"] == sps.BLOCKED:
                won = False
            else:
                won = await database.fetch_one(_CLAIM, {"p": purchase_id, "d": domain, "m": code}) is not None
    except Exception as exc:  # noqa: BLE001 - a lost race (the unique index) or a failed write
        lost = _lost_race(exc)
        why = "another_open" if lost else type(exc).__name__
        logger.info("seller_proof_state: trial slot not taken purchase=%s seller=%s market=%s why=%s", purchase_id,
                    domain, code, why)
        if mode == "report":
            return True
        return False if lost else UNAVAILABLE
    if not won:
        logger.info("seller_proof_state: trial slot not taken purchase=%s seller=%s market=%s why=ended_or_blocked",
                    purchase_id, domain, code)
        return mode == "report"
    return True

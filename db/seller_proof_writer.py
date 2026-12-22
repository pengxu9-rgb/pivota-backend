"""db/seller_proof_writer.py -- writes the seller proof state (migration 336, hand-applied) from the A2A rail worker's
own purchases. The rules are services/seller_proof_state.py; this module only reads purchases and writes rows.

ADR-029 Amendment 3 item 6: "Only the rail worker's terminal states write it. An agent's input never does." So the
only input here is `a2a_rail_purchases`, as the worker left it:

- A TERMINAL purchase (completed, failed, refused, expired) is settled once: its refusal reason and last error code go
  through `on_worker_code` (a blocking code blocks), and a good order (`is_good_order`: completed, the merchant's order
  number reported, a positive charge within the checkout ceiling or equal to the exact quote) goes through
  `on_good_order`. The purchase's `seller_proof_orders` row is written with `trial_open` false and `settled_at` set, so
  the seller's one open trial order is released and the purchase is never settled again.
- A HELD purchase, not terminal yet, whose last error code is one of the BLOCK_ANY codes (the store's answer
  contradicts what the buyer approved; bare or under a schedule prefix) blocks its seller at once: "the proof state is
  written when the worker holds the purchase on one of these codes, not only at a terminal state". Its row keeps
  `hold_code`. The lease release records it with a pending prefix in the same transaction. The sweep consumes
  that prefix once, even if a later transition has already replaced the purchase's last error.

WHICH PURCHASES COUNT. Live sellers only (`agenpaz_seller_id`, migration 330), as item 9 says ("for a live seller only"),
in a currency that names exactly one rail market. The seller is (`agenpaz_store_verdicts.fold(merchant_domain)`, the
market of the currency). A purchase whose domain cannot be a canonical domain (migration 336's CHECK) is settled with
no state change, so it never holds up the purchases behind it.

NOT HERE. The signals from outside the worker (a dispute, a chargeback, an unrequested merchant cancel or refund, a
pull, a buyer's refund), the admin lift route, setting `trial_open` when a trial order starts, and the buyable check
in serving: each is a separate change. Nothing in this change reads the proof state to allow or refuse a purchase.

WHEN. At the end of every rail worker tick (`a2a_rail_worker.run_tick`), after the order write-back, while
`SELLER_PROOF_STATE` is `report` or `on` (default `off`: no query at all). A sweep, not a hook on each terminal write,
for the reason the order write-back gives (migration 332): many paths end a purchase, and a lost write is caught next tick.

ONE TRANSACTION PER PURCHASE. The seller's row is created if missing and locked (Postgres: FOR UPDATE), the purchase's
row is read, the rules decide, and both rows are written, or nothing is. Two ticks settling the same seller wait for
each other; a purchase already settled or held is left as it is (the due reads and the locked re-read both check).

TRIAL SLOTS. A separate pass also releases open slots whose purchases have ended, even when they fell outside
the settlement window or lost their seller or market. Releasing a slot alone leaves the purchase unsettled.

BOUNDED AND BEST-EFFORT, as the order write-back: each statement has its own Postgres statement_timeout, no purchase
starts once `BUDGET_SECONDS` have passed, at most `BATCH` of each kind a tick, and `sweep` never raises.

NO BUYER DATA. The due reads name their columns one by one: ids, the domain, the currency, the state, the codes, the
order number's presence and the two totals.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from db import agenpaz_store_verdicts as verdicts
from db.database import IS_POSTGRES, database
from services import seller_proof_state as sps

logger = logging.getLogger(__name__)

BATCH = 25
HOLD_BATCH = 25
LOOKBACK_DAYS = 30
READ_TIMEOUT_MS = 2000
WRITE_TIMEOUT_MS = 1000
BUDGET_SECONDS = 2.0
TERMINAL = ("completed", "failed", "refused", "expired")
OPEN = ("opened", "needs_payment_method", "quoting", "awaiting_authorization", "paying")
RELEASE_BATCH = 25
#: migration 336's ck_seller_proof_state_domain, in Python.
_DOMAIN = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?\Z")


def enabled() -> bool:
    return sps.mode() in ("report", "on")


def _currencies() -> Tuple[str, ...]:
    """The currencies that name exactly one rail market (a2a_markets.market_for_currency)."""
    from services.payment_orchestration import a2a_markets

    found = []
    for market in a2a_markets.MARKETS:
        currency = a2a_markets.currency_for(market)
        if currency and a2a_markets.market_for_currency(currency) == market and currency not in found:
            found.append(currency)
    return tuple(found)


def seller_of(row: Mapping[str, Any]) -> Tuple[str, Optional[str]]:
    """(canonical domain, market) of one purchase. The domain is '' when it cannot be a canonical domain."""
    from services.payment_orchestration import a2a_markets

    domain = verdicts.fold(row["merchant_domain"])
    if not (_DOMAIN.match(domain) and "." in domain):
        domain = ""
    return domain, a2a_markets.market_for_currency(row["currency"])


_CUTOFF_PG = "now() - (CAST(:days AS INTEGER) * INTERVAL '1 day')"
_CUTOFF_SQLITE = "datetime('now', '-' || :days || ' days')"


def _in(name: str, values: Tuple[str, ...], params: Dict[str, Any]) -> str:
    keys = []
    for i, value in enumerate(values):
        params[f"{name}{i}"] = value
        keys.append(f":{name}{i}")
    return "(" + ", ".join(keys) + ")"


def _due_terminal(params: Dict[str, Any]) -> str:
    return f"""
    SELECT p.id, p.state, p.merchant_domain, p.currency, p.refusal_reason, p.last_error_code, p.merchant_order_id,
           p.quoted_total_minor, p.final_total_minor, p.ceiling_source
      FROM a2a_rail_purchases p
     WHERE p.agenpaz_seller_id IS NOT NULL AND p.state IN {_in('t', TERMINAL, params)}
       AND p.currency IN {_in('c', _currencies(), params)}
       AND p.terminal_at > {_CUTOFF_PG if IS_POSTGRES else _CUTOFF_SQLITE}
       AND NOT EXISTS (SELECT 1 FROM seller_proof_orders o WHERE o.purchase_id = p.id AND o.settled_at IS NOT NULL)
     ORDER BY p.terminal_at, p.id
     LIMIT :limit"""


async def _release_ended_trials() -> int:
    """Start at the open slots. Only a terminal rail state can release one.

    A failed or delayed settlement must still apply its blocking codes and good-order count on retry.
    Leave settled_at, hold_code and counted_good to the settlement transaction. When a blocking
    hold is waiting for the writer, keep the slot until that seller has been updated.
    """
    params: Dict[str, Any] = {"limit": RELEASE_BATCH}
    terminal = _in("t", TERMINAL, params)
    lock = "FOR UPDATE OF o SKIP LOCKED" if IS_POSTGRES else ""
    candidates = f"""
        SELECT o.purchase_id FROM seller_proof_orders o
        JOIN a2a_rail_purchases p ON p.id = o.purchase_id
         WHERE o.trial_open AND p.state IN {terminal}
           AND (o.hold_code IS NULL OR o.hold_code NOT LIKE 'pending:%')
         ORDER BY o.created_at, o.purchase_id LIMIT :limit {lock}"""
    # Materialize the locked IDs once. A Postgres semi-join can rescan a limited SKIP LOCKED subquery.
    matches = f"= ANY(ARRAY({candidates}))" if IS_POSTGRES else f"IN ({candidates})"
    sql = f"""
        UPDATE seller_proof_orders SET trial_open = false, updated_at = CURRENT_TIMESTAMP
         WHERE trial_open AND purchase_id {matches}
         RETURNING purchase_id"""
    async with database.transaction():
        await _set_timeout(WRITE_TIMEOUT_MS)
        return len(await database.fetch_all(sql, params))


def _hold_codes() -> Tuple[str, ...]:
    return tuple(sorted(sps.BLOCK_ANY))


async def release_claim(purchase_id: str, worker_id: str, *, next_poll_at: Any = None,
                        last_error_code: Optional[str] = None,
                        held_status_url: Optional[str] = None,
                        held_order: Optional[Mapping[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Retain the first private URL, and a paid order's facts, in the fenced ledger write. Only a blocking code needs a proof transaction."""
    from db import a2a_rail_ledger as ledger

    if not last_error_code or not enabled() or sps.code_group(last_error_code) != "block_any":
        return await ledger.release_claim(purchase_id, worker_id, next_poll_at=next_poll_at,
                                          last_error_code=last_error_code, held_status_url=held_status_url,
                                          held_order=held_order)
    # No later holder can replace the code between releasing the lease and recording the hold.
    async with database.transaction():
        released = await ledger.release_claim(purchase_id, worker_id, next_poll_at=next_poll_at,
                                              last_error_code=last_error_code, held_status_url=held_status_url,
                                              held_order=held_order)
        if released is not None and released.get("agenpaz_seller_id") is not None:
            await _record_hold(released)
        return released


_RECORD_HOLD = """
    INSERT INTO seller_proof_orders (purchase_id, canonical_domain, market, hold_code)
    VALUES (:p, :d, :m, :hold)
    ON CONFLICT (purchase_id) DO UPDATE
       SET hold_code = excluded.hold_code, updated_at = CURRENT_TIMESTAMP
     WHERE seller_proof_orders.settled_at IS NULL
       AND (seller_proof_orders.hold_code IS NULL OR (
           seller_proof_orders.hold_code NOT LIKE 'pending:%'
           AND EXISTS (SELECT 1 FROM seller_proof_state s
                       WHERE s.canonical_domain = seller_proof_orders.canonical_domain
                         AND s.market = seller_proof_orders.market AND s.state <> 'blocked')))"""


async def _record_hold(row: Mapping[str, Any]) -> None:
    """Called inside a successful lease release. Preserve any existing trial slot and settlement."""
    code = row["last_error_code"]
    domain, market = seller_of(row)
    if not domain or not market:
        return
    try:
        # A savepoint keeps the payment hold intact if the proof tables are unavailable. The ordinary
        # held-purchase scan below remains a recovery path for this case and for pre-upgrade purchases.
        async with database.transaction():
            await _set_timeout(WRITE_TIMEOUT_MS)
            await database.execute(_RECORD_HOLD, {"p": row["id"], "d": domain, "m": market,
                                                  "hold": "pending:" + code.rsplit(":", 1)[-1]})
    except Exception as exc:
        logger.warning("seller proof hold capture unavailable purchase=%s error_type=%s", row["id"], type(exc).__name__)


def _due_held(params: Dict[str, Any]) -> str:
    codes = _hold_codes()
    exact = _in("h", codes, params)
    like = []
    for i, code in enumerate(codes):
        params[f"l{i}"] = f"%:{code}"
        like.append(f"p.last_error_code LIKE :l{i}")
    return f"""
    SELECT o.purchase_id AS id, o.canonical_domain AS merchant_domain, NULL AS currency,
           o.market AS saved_market, o.hold_code AS last_error_code, o.updated_at AS due_at
      FROM seller_proof_orders o
     WHERE o.hold_code LIKE 'pending:%' AND o.settled_at IS NULL
    UNION ALL
    SELECT p.id, p.merchant_domain, p.currency, NULL, p.last_error_code, p.state_entered_at
      FROM a2a_rail_purchases p
     WHERE p.agenpaz_seller_id IS NOT NULL AND p.state IN {_in('o', OPEN, params)}
       AND p.currency IN {_in('c', _currencies(), params)}
       AND (p.last_error_code IN {exact} OR {' OR '.join(like)})
       AND p.state_entered_at > {_CUTOFF_PG if IS_POSTGRES else _CUTOFF_SQLITE}
       AND NOT EXISTS (SELECT 1 FROM seller_proof_orders o WHERE o.purchase_id = p.id
                        AND (o.hold_code IS NOT NULL OR o.settled_at IS NOT NULL))
     ORDER BY due_at, id
     LIMIT :limit"""


_ENSURE_STATE = """
    INSERT INTO seller_proof_state (canonical_domain, market) VALUES (:d, :m)
    ON CONFLICT (canonical_domain, market) DO NOTHING"""

_READ_STATE = """
    SELECT state, good_orders, blocked_code FROM seller_proof_state
     WHERE canonical_domain = :d AND market = :m""" + (" FOR UPDATE" if IS_POSTGRES else "")

_READ_ORDER = """
    SELECT canonical_domain, market, counted_good, hold_code, settled_at
      FROM seller_proof_orders WHERE purchase_id = :p"""

_WRITE_STATE = """
    UPDATE seller_proof_state
       SET state = :state, good_orders = :good, blocked_code = :code,
           blocked_at = CASE WHEN :state = 'blocked' THEN COALESCE(blocked_at, CURRENT_TIMESTAMP) END,
           updated_at = CURRENT_TIMESTAMP
     WHERE canonical_domain = :d AND market = :m"""

_WRITE_ORDER = """
    INSERT INTO seller_proof_orders (purchase_id, canonical_domain, market, trial_open, counted_good, hold_code,
                                     settled_at)
    VALUES (:p, :d, :m, :open, :counted, :hold, CASE WHEN :settle THEN CURRENT_TIMESTAMP END)
    ON CONFLICT (purchase_id) DO UPDATE
       SET trial_open = CASE WHEN :settle THEN :open ELSE seller_proof_orders.trial_open END,
           counted_good = :counted,
           hold_code = CASE WHEN seller_proof_orders.hold_code LIKE 'pending:%' THEN :hold
                            ELSE COALESCE(seller_proof_orders.hold_code, :hold) END,
           settled_at = COALESCE(seller_proof_orders.settled_at, CASE WHEN :settle THEN CURRENT_TIMESTAMP END),
           updated_at = CURRENT_TIMESTAMP"""


async def _set_timeout(ms: int) -> None:
    if IS_POSTGRES:
        await database.execute(f"SET LOCAL statement_timeout = {int(ms)}")


def _as_state(domain: str, market: str, row: Optional[Mapping[str, Any]], counted: bool,
              purchase_id: str) -> sps.ProofState:
    if row is None:
        return sps.ProofState(domain, market, counted=frozenset({purchase_id}) if counted else frozenset())
    return sps.ProofState(domain, market, state=row["state"], good_orders=int(row["good_orders"]),
                          counted=frozenset({purchase_id}) if counted else frozenset(),
                          blocked_code=row["blocked_code"])


def decide_terminal(s: sps.ProofState, row: Mapping[str, Any], *, needed: int) -> Tuple[sps.ProofState, List[str]]:
    """The proof state after one terminal purchase (the rules only), and why, in order."""
    why: List[str] = []
    for code in (row["refusal_reason"], row["last_error_code"]):
        if code:
            t = sps.on_worker_code(s, code)
            if t.changed:
                why.append(t.why)
            s = t.after
    if sps.is_good_order(terminal_state=row["state"], merchant_order_id=row["merchant_order_id"],
                         charged_total_minor=_int(row["final_total_minor"]),
                         approved_total_minor=_int(row["quoted_total_minor"]),
                         ceiling_source=row["ceiling_source"]):
        t = sps.on_good_order(s, str(row["id"]), needed=needed)
        if t.changed:
            why.append(t.why)
        s = t.after
    return s, why


def _int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


async def _apply(row: Mapping[str, Any], *, held: bool, needed: int) -> Optional[str]:
    """Settle one terminal purchase, or take one hold into account, in one transaction. Returns the count's name, or
    None when the purchase was already done (another tick got there first)."""
    pid = str(row["id"])
    domain, market = ((row["merchant_domain"], row["saved_market"])
                      if held and row["saved_market"] else seller_of(row))
    async with database.transaction():
        await _set_timeout(WRITE_TIMEOUT_MS)
        if domain:
            await database.execute(_ENSURE_STATE, {"d": domain, "m": market})
            state_row = await database.fetch_one(_READ_STATE, {"d": domain, "m": market})
        else:
            state_row = None
        order = await database.fetch_one(_READ_ORDER, {"p": pid})
        pending = order is not None and str(order["hold_code"] or "").startswith("pending:")
        if order is not None:
            if order["settled_at"] is not None:
                return None
            # A changed key must wait for the pending pass to lock the original seller.
            if pending and (order["canonical_domain"], order["market"]) != (domain, market):
                return None
            if held and order["hold_code"] is not None and not pending:
                return None
        counted = bool(order["counted_good"]) if order is not None else False
        before = _as_state(domain, market, state_row, counted, pid)
        # If settlement beats the held pass, apply the saved block before releasing the trial slot.
        hold = None
        if held or pending:
            hold = str(order["hold_code"] if pending else row["last_error_code"]).removeprefix("pending:")[:64]
            t = sps.on_worker_code(before, hold)
            after, why = t.after, ([t.why] if t.changed else [])
        else:
            after, why = decide_terminal(before, row, needed=needed)
        if domain and after != before:
            await database.execute(_WRITE_STATE, {
                "d": domain, "m": market, "state": after.state, "good": after.good_orders,
                "code": after.blocked_code if after.state == sps.BLOCKED else None})
        await database.execute(_WRITE_ORDER, {
            "p": pid, "d": domain, "m": market, "open": False, "counted": pid in after.counted,
            "hold": hold, "settle": not held})
    logger.info("seller_proof_state: purchase=%s seller=%s market=%s %s %s->%s%s", pid, domain or "-", market,
                "hold" if held else "settled", before.state, after.state, (" " + ",".join(why)) if why else "")
    if not domain:
        return "proof_unseated"
    if after.state == sps.BLOCKED and before.state != sps.BLOCKED:
        return "proof_blocked"
    if after.state == sps.PROVEN and before.state != sps.PROVEN:
        return "proof_proven"
    return "proof_held" if held else "proof_settled"


async def _read(sql: str, params: Dict[str, Any]) -> List[Mapping[str, Any]]:
    async with database.transaction():
        await _set_timeout(READ_TIMEOUT_MS)
        return list(await database.fetch_all(sql, params))


async def sweep(*, clock: Callable[[], float] = time.monotonic) -> Dict[str, int]:
    """Take this tick's held purchases, then settle its terminal ones. The counts (`proof_held`, `proof_settled`,
    `proof_blocked`, `proof_proven`, `proof_unseated`), only those not zero. Off: no query, {}. Never raises."""
    if not enabled():
        return {}
    deadline = clock() + BUDGET_SECONDS
    counts = await _sweep_purchases(clock, deadline)
    if clock() < deadline:
        try:
            released = await _release_ended_trials()
            if released:
                counts["proof_released"] = released
        except Exception as exc:
            logger.warning("seller_proof_state: trial slots not released error_type=%s", type(exc).__name__)
    return counts


async def _sweep_purchases(clock: Callable[[], float], deadline: float) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    needed = sps.good_orders_to_proven()
    for held, build, limit in ((True, _due_held, HOLD_BATCH), (False, _due_terminal, BATCH)):
        params: Dict[str, Any] = {"days": LOOKBACK_DAYS, "limit": limit}
        try:
            due = await _read(build(params), params)
        except Exception as exc:  # noqa: BLE001 - the proof state never touches a purchase (a missing table included)
            logger.warning("seller_proof_state: due %s purchases not read error_type=%s",
                           "held" if held else "terminal", type(exc).__name__)
            continue
        for done, row in enumerate(due):
            if clock() >= deadline:
                logger.info("seller_proof_state: budget spent; %d due purchase(s) wait for the next tick",
                            len(due) - done)
                return counts
            try:
                name = await _apply(row, held=held, needed=needed)
            except Exception as exc:  # noqa: BLE001 - one lost write never stops the rest; tried again next tick
                logger.warning("seller_proof_state: purchase=%s not written error_type=%s", row["id"],
                               type(exc).__name__)
                continue
            if name:
                counts[name] = counts.get(name, 0) + 1
    return counts

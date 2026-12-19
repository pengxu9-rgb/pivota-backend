"""The Shop Pay rail's purchase worker: claim a due purchase, take ONE step, release (ADR-036, S1 PR 4).

Drives db/shop_pay_rail_ledger. Dark: jobs/shop_pay_rail_purchase_poll runs it only while SHOP_PAY_RAIL_WORKER_ENABLED
is on and the token key ring opens. The one `complete_checkout` is shop_pay_complete.complete_once, behind its own
flag (SHOP_PAY_COMPLETE_ENABLED, default off): with it off, a purchase stops at the Pay tap and expires with its token.

  opened              -> `awaiting_shop_login`, the buyer's step `wallet_sign_in` (our page, no URL), for
                         LOGIN_WINDOW_SECONDS.
  awaiting_shop_login -> the sign-in stored a token (shop_pay_login.finish): `building_checkout`. None within the
                         window: `expired` `wallet_sign_in_timeout`.
  building_checkout   -> ONE `create_checkout` with the buyer's token, marked BEFORE it is sent
                         (ledger.mark_create_sent_as_holder). A marker with no checkout recorded means a create may have
                         reached the store: `failed` `create_outcome_unknown`, never sent again (a checkout charges
                         nothing). The checkout is recorded once, then read: Shop Pay offered, one usable instrument,
                         a destination in the purchase's market, its currency, a total under the cap, ready to complete
                         -> `awaiting_pay` (the buyer's `pay_confirm` step, on our page). Otherwise `refused` with the
                         design's code (shop_pay_complete.payable_refusal).
  awaiting_pay        -> the token is ending: `expired` `wallet_session_expired`. No Pay tap yet: wait. A tap:
                         shop_pay_complete.complete_once (every check, the journal, the one send).
  completing          -> READ ONLY (shop_pay_complete.read_completing). Never sent again, never expired here.

Every pre-`completing` purchase also ends at PURCHASE_CEILING_SECONDS (`expired` `purchase_ceiling`). Nothing this
module writes carries the token, the address or the store's free text.
"""

from __future__ import annotations

import logging
import os
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

import db.shop_pay_rail_ledger as ledger
from services.payment_orchestration import shop_pay_complete as store
from services.payment_orchestration import promotion_ucp, shop_pay_login

logger = logging.getLogger(__name__)

LOGIN_WINDOW_SECONDS = 1800
PURCHASE_CEILING_SECONDS = 2 * 3600
#: Stop offering the Pay tap this long before the token ends: the sender needs a fresh read and one send.
PAY_MARGIN_SECONDS = 120
#: Longer than one step can take (two store calls at 12 s, the database writes): a lease this old is taken back.
STALE_LEASE_SECONDS = 600
#: A tick starts no new step after this (L4). One step makes at most two store calls, each ended within
#: shop_pay_complete.CALL_DEADLINE_SECONDS (25 s), plus its database writes: a step is under ~60 s, so a tick ends
#: under ~210 s, inside its 300 s run deadline (services/audit_scheduler). A step is never cut in the middle: a
#: deadline that cancelled one after the journal would leave a `completing` row nobody knows was sent.
TICK_STEP_BUDGET_SECONDS = 150.0


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: Any) -> Optional[datetime]:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _later(seconds: int) -> datetime:
    return _now() + timedelta(seconds=seconds)


async def _release(row: Dict[str, Any], worker_id: str, code: Optional[str], seconds: int) -> str:
    await ledger.release_claim(row["id"], worker_id, next_poll_at=_later(seconds), last_error_code=code)
    return code or "waiting"


async def _move_purchase(row: Dict[str, Any], worker_id: str, to_state: str, poll_in_seconds: int, **fields: Any) -> str:
    """A move that does not end the purchase, then the lease back with the next poll (a transition keeps the claim)."""
    written = await ledger.transition_as_holder(
        row["id"], worker_id, from_states=[row["state"]], to_state=to_state, **fields)
    if written is None:
        return "lost_race"
    await ledger.release_claim(row["id"], worker_id, next_poll_at=_later(poll_in_seconds))
    return to_state


async def _end_purchase(row: Dict[str, Any], worker_id: str, from_states: List[str], to_state: str, code: str) -> str:
    """End the purchase. `from_states` is written out at every call (tests/test_terminal_write_dispatch_invariant
    reads each refused / expired ending's source states off the call)."""
    written = await ledger.transition_as_holder(
        row["id"], worker_id, from_states=from_states, to_state=to_state,
        refusal_reason=code if to_state == "refused" else None, last_error_code=code)
    if written is None:
        return "lost_race"
    return f"{to_state}:{code}"


async def step(row: Dict[str, Any], worker_id: str) -> str:
    """One step for one claimed purchase. Returns the outcome's name (for the tick's counts)."""
    state = row["state"]
    if state == "completing":
        return (await store.read_completing(row, worker_id)).code
    created = _aware(row.get("created_at"))
    if created is not None and _now() - created > timedelta(seconds=PURCHASE_CEILING_SECONDS):
        return await _end_purchase(row, worker_id, ["opened", "awaiting_shop_login", "building_checkout", "awaiting_pay"], "expired", "purchase_ceiling")
    if state == "opened":
        return await _move_purchase(row, worker_id, "awaiting_shop_login", 30, buyer_action_kind="wallet_sign_in",
                           buyer_action_expires_at=_later(LOGIN_WINDOW_SECONDS))
    if state == "awaiting_shop_login":
        return await _step_login(row, worker_id)
    if state == "building_checkout":
        return await _step_build(row, worker_id)
    if state == "awaiting_pay":
        return await _step_pay(row, worker_id)
    return await _release(row, worker_id, None, 300)


async def _step_login(row: Dict[str, Any], worker_id: str) -> str:
    if row.get("buyer_token_ciphertext"):
        if shop_pay_login.open_buyer_token(row) is None:
            return await _end_purchase(row, worker_id, ["awaiting_shop_login"], "expired", "wallet_session_expired")
        return await _move_purchase(row, worker_id, "building_checkout", 0)
    entered = _aware(row.get("state_entered_at"))
    if entered is not None and _now() - entered > timedelta(seconds=LOGIN_WINDOW_SECONDS):
        return await _end_purchase(row, worker_id, ["awaiting_shop_login"], "expired", "wallet_sign_in_timeout")
    return await _release(row, worker_id, None, 30)


async def _step_build(row: Dict[str, Any], worker_id: str) -> str:
    if row.get("store_checkout_id") is None and row.get("last_error_code") == ledger.CREATE_SENT_MARKER:
        # First, whatever the token: a create may have reached the store, and it is never sent again.
        return await _end_purchase(row, worker_id, ["building_checkout"], "failed", "create_outcome_unknown")
    token = shop_pay_login.open_buyer_token(row)
    if token is None:
        return await _end_purchase(row, worker_id, ["building_checkout"], "expired", "wallet_session_expired")
    if row.get("store_checkout_id") is None:
        try:
            store._variant_line(row)
        except store.StoreCallError:
            return await _end_purchase(row, worker_id, ["building_checkout"], "failed", "cart_link_unreadable")
        if await ledger.mark_create_sent_as_holder(row["id"], worker_id) is None:
            return "lost_race"
        try:
            view = store.read_checkout(await store.create_checkout(row, bearer=token))
        except store.StoreCallError as err:
            if err.answered:
                return await _end_purchase(row, worker_id, ["building_checkout"], "refused", "store_refused_checkout")
            return await _end_purchase(row, worker_id, ["building_checkout"], "failed", "create_outcome_unknown")
        if view.checkout_id is None or view.total_minor is None:
            return await _end_purchase(row, worker_id, ["building_checkout"], "failed", "create_outcome_unknown")
        try:
            recorded = await ledger.record_checkout_once_as_holder(
                row["id"], worker_id, store_checkout_id=view.checkout_id, store_total_minor=view.total_minor,
                store_shipping_minor=view.shipping_minor, store_tax_minor=view.tax_minor)
        except Exception:  # noqa: BLE001 - an id the ledger refuses, or one another purchase already holds
            return await _end_purchase(row, worker_id, ["building_checkout"], "failed", "checkout_unstorable")
        if recorded is None:
            return "lost_race"
        row = recorded
    else:
        try:
            view = store.read_checkout(await store.get_checkout(row, bearer=token))
        except store.StoreCallError as err:
            return await _release(row, worker_id, f"checkout_read_{err.reason}"[:64], 30)
        if view.checkout_id != row["store_checkout_id"]:
            return await _end_purchase(row, worker_id, ["building_checkout"], "failed", "checkout_read_mismatch")
    refusal = store.payable_refusal(view, row)
    if refusal:
        return await _end_purchase(row, worker_id, ["building_checkout"], "refused", refusal)
    expires = _aware(row.get("buyer_token_expires_at"))
    return await _move_purchase(row, worker_id, "awaiting_pay", 60, buyer_action_kind="pay_confirm",
                       buyer_action_expires_at=(expires - timedelta(seconds=PAY_MARGIN_SECONDS)) if expires else None)


async def _step_pay(row: Dict[str, Any], worker_id: str) -> str:
    expires = _aware(row.get("buyer_token_expires_at"))
    if expires is None or expires - timedelta(seconds=PAY_MARGIN_SECONDS) <= _now():
        return await _end_purchase(row, worker_id, ["awaiting_pay"], "expired", "wallet_session_expired")
    if row.get("pay_confirmed_at") is None:
        return await _release(row, worker_id, None, 60)
    outcome = await store.complete_once(row, worker_id)
    if outcome.sent:
        return outcome.code  # the sender wrote the row (settled or held) and gave the lease back
    # Only pre-journal differences. A changed or expired tap must also be invalidated
    # during rollback. Incomplete status alone or an unavailable transport is not evidence
    # of a change. The next tick must get a new, complete, matching read before any send.
    reason = outcome.code.removeprefix("pre_complete_read_")
    transient = reason in ("unreachable", "http_408", "http_429") or reason.startswith("http_5")
    if (outcome.code in ("checkout_changed", "pay_tap_stale") or
            (reason != outcome.code and not transient and os.getenv(promotion_ucp.FLAG) == "1")):
        await ledger.discard_pay_confirm_as_holder(row, worker_id)
    return await _release(row, worker_id, outcome.code, outcome.retry_seconds)


async def run_tick(worker_id: str, *, limit: int = 10, budget_seconds: float = TICK_STEP_BUDGET_SECONDS,
                   clock: Callable[[], float] = time.monotonic) -> Dict[str, int]:
    """Claim up to `limit` due purchases and step each once, starting no step after `budget_seconds`: the claims
    not stepped are given back at once (`deferred`), never left to go stale. A step that raises is logged with the
    purchase id and its lease is given back (a `completing` row stays held: nothing is resent)."""
    counts: Counter = Counter()
    reclaimed = await ledger.release_stale_claims(max_age_seconds=STALE_LEASE_SECONDS)
    if reclaimed:
        counts["stale_leases_reclaimed"] += reclaimed
    deadline = clock() + max(0.0, budget_seconds)
    claimed = await ledger.claim_due_purchases(worker_id, limit=limit)
    for index, row in enumerate(claimed):
        if clock() >= deadline:
            for left in claimed[index:]:
                try:
                    # No code: the release keeps the row's own (the create's marker above all).
                    await ledger.release_claim(left["id"], worker_id, next_poll_at=_later(5))
                except Exception:  # noqa: BLE001 - the lease goes stale and is taken back
                    pass
            counts["deferred"] += len(claimed) - index
            break
        try:
            counts[(await step(row, worker_id)).split(":", 1)[0]] += 1
        except Exception as err:  # noqa: BLE001 - one purchase never stops the tick
            logger.warning("shop_pay_rail_worker: step failed purchase=%s state=%s error_type=%s",
                           row.get("id"), row.get("state"), type(err).__name__)
            counts["step_failed"] += 1
            try:
                # No code: the release keeps the row's own (the create's marker above all, which must survive).
                await ledger.release_claim(row["id"], worker_id, next_poll_at=_later(60))
            except Exception:  # noqa: BLE001 - the lease goes stale and is taken back
                pass
    return dict(counts)

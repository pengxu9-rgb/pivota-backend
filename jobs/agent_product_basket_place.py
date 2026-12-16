"""Scheduler job: move each approved basket's stores through their purchases (ADR-035 D7, phase B2).

Every minute, for every basket that is approved or placing (db/agent_product_baskets.due_for_placing):
  - a store still `approved` or `paused` once its own approval window (APPROVAL_SECONDS, 30 min, M5) has run out is
    skipped `approval_expired`: nothing is opened for it, ever;
  - with a placer (services/agent_basket_placing.placer()), an `approved` store is opened (placing, with its purchase
    id) or, when nothing was opened, skipped with the placer's reason; a `placing` store becomes placed, failed, or
    paused `over_limit` with what its checkout asked (M4: the buyer approves the new amount for that store alone);
  - the basket goes approved -> placing once any store moved, and -> finished once every store is placed, failed or
    skipped, AFTER the placer released the authorization (nothing more can be drawn).
Every write is the ledger's compare-and-set: two runs, or a run and the buyer's page, never both win.

Today the placer is always None, so the job opens and charges nothing: it only expires stores whose window ran out
and finishes those baskets. Inert until migration 327 is applied.

DARK WITH THE ROUTES. It runs only while AGENT_PRODUCT_BASKET_ENABLED is plainly on (services/agent_basket_dial, the
routes' own reader). Off, it reads and writes nothing, not even the install check, so applying 327 starts nothing.

AGENT_PRODUCT_BASKET_PLACE_DISABLED ("1", "true", "on", "yes", read per run) is its own off switch, read first.

    POST /admin/scheduler/jobs/agent_product_basket_place/run-now    # one forced run, same path
"""

from __future__ import annotations

import json
import os
import time
from collections import Counter
from typing import Any, Dict, Mapping, Optional

from db import agent_product_baskets as baskets
from jobs.agent_product_basket_purge import _installed
from services import agent_basket_dial as dial
from services import agent_basket_placing as placing
from utils.logger import logger as pivota_logger

SUMMARY_PREFIX = "agent_product_basket_place: "
DISABLED_ENV = "AGENT_PRODUCT_BASKET_PLACE_DISABLED"
BATCH = 50
_TRUTHY = frozenset({"1", "true", "on", "yes"})
_STARTED = frozenset({"placing", "placed", "failed", "paused"})


def is_enabled() -> bool:
    return (os.getenv(DISABLED_ENV) or "").strip().lower() not in _TRUTHY


async def _store_move(basket: Mapping[str, Any], store: Mapping[str, Any], to_state: str, now: int,
                      counts: Counter, **kw: Any) -> None:
    moved = await baskets.advance_store(
        basket_id=basket["basket_id"], agent_id=basket["agent_id"], store_no=store["store_no"],
        expected_version=store["version"], to_state=to_state, now=now, **kw)
    counts[f"store_{to_state}" if moved is not None else "store_lost"] += 1


async def _drive(due: Mapping[str, Any], placer: Optional[placing.StorePlacer], now: int, counts: Counter) -> None:
    basket = await baskets.read(basket_id=due["basket_id"], agent_id=due["agent_id"])
    if basket is None or basket["phase"] not in ("approved", "placing"):
        return
    for store in basket["stores"]:
        state = store["state"]
        if state in ("approved", "paused") and now >= store["limit_approved_at"] + baskets.APPROVAL_SECONDS:
            await _store_move(basket, store, "skipped", now, counts, reason="approval_expired")
            continue
        if placer is None:
            continue
        if state == "approved":
            # Only under the proof of the buyer's presence the store's limit names (ADR-035 D7.1); the database
            # already refuses a limit without one, this refuses a proof that cannot be read back.
            proof = await baskets.proof(basket_id=basket["basket_id"], presence_ref=store.get("limit_presence_ref"))
            if proof is None:
                await _store_move(basket, store, "skipped", now, counts, reason="presence_missing")
                continue
            opened = await placer.open(basket, store, proof)
            if isinstance(opened, placing.Opened):
                await _store_move(basket, store, "placing", now, counts, purchase_id=opened.purchase_id)
            elif isinstance(opened, placing.Refused):
                await _store_move(basket, store, "skipped", now, counts, reason=opened.reason)
            else:
                counts["store_open_unknown"] += 1
        elif state == "placing":
            outcome = await placer.outcome(basket, store)
            if isinstance(outcome, placing.Placed):
                await _store_move(basket, store, "placed", now, counts)
            elif isinstance(outcome, placing.Failed):
                await _store_move(basket, store, "failed", now, counts, reason=outcome.reason)
            elif isinstance(outcome, placing.OverLimit):
                await _store_move(basket, store, "paused", now, counts, reason="over_limit",
                                  asked_minor=outcome.asked_minor)
    basket = await baskets.read(basket_id=due["basket_id"], agent_id=due["agent_id"])
    if basket is None:
        return
    states = {s["state"] for s in basket["stores"]}
    if states <= baskets.FINAL_STATES:
        if placer is not None and not await placer.release(basket):
            counts["release_pending"] += 1
            return
        finished = await baskets.advance(basket_id=basket["basket_id"], agent_id=basket["agent_id"],
                                         expected_version=basket["version"], to_phase="finished", now=now,
                                         from_phases=("approved", "placing"))
        counts["basket_finished" if finished is not None else "basket_lost"] += 1
    elif basket["phase"] == "approved" and states & _STARTED:
        moved = await baskets.advance(basket_id=basket["basket_id"], agent_id=basket["agent_id"],
                                      expected_version=basket["version"], to_phase="placing", now=now,
                                      from_phases=("approved",))
        counts["basket_placing" if moved is not None else "basket_lost"] += 1


async def run_agent_product_basket_place(*, now: Optional[int] = None) -> Dict[str, Any]:
    if not is_enabled():
        return {"skipped": "disabled"}
    if not dial.is_enabled():
        return {"skipped": "dial_off"}
    if not await _installed():
        return {"skipped": "not_installed"}
    now = int(time.time()) if now is None else now
    placer = placing.placer()
    counts: Counter = Counter()
    for due in await baskets.due_for_placing(limit=BATCH):
        try:
            await _drive(due, placer, now, counts)
        except Exception as exc:  # one basket never stops the others
            counts["errors"] += 1
            pivota_logger.warning("%sbasket failed error_type=%s", SUMMARY_PREFIX, type(exc).__name__)
    result: Dict[str, Any] = {"placer": placer is not None, **dict(sorted(counts.items()))}
    pivota_logger.info("%s%s", SUMMARY_PREFIX, json.dumps(result, sort_keys=True, separators=(",", ":")))
    return result

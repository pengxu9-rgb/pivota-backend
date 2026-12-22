"""Detect rail-purchase events and hand them to the agent webhook sender (payment orchestration P1).

Two steps, run by jobs/agent_purchase_events.py on the worker:

  detect     For each rail purchase whose CURRENT state warrants an event and has none yet for that
             state (or for the card page the buyer is sent to again in it, `event_key`), build the unified purchase view (the same body GET /agent/v2/commerce/purchases/
             {id} returns) and WRITE the event (db/agent_purchase_events.py). Nothing is sent here.
  hand_over  Claim pending events with a lease and pass each to
             services.agent_webhook_service.emit_agent_webhook_event with its stored event_id, which
             signs, POSTs and schedules retries. Every delivery of one event carries the same id.

Every rail is detected: Reap and the A2A token rail, each by its own candidate read with the same
rules. Reads the rail ledgers; never writes them. The one write outside the event table is the parent
heal: an A2A purchase whose parent row the create route did not manage to write gets it here (the same
idempotent write the unified read uses), because detection reads parents. Dark unless
AGENT_PURCHASE_WEBHOOKS_ENABLED is on (and the ledger dial, AGENT_PURCHASE_LEDGER_ENABLED, since the
events hang off its rows).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import Counter
from typing import Any, Dict, List

import db.agent_purchase_events as events_db
import db.agent_purchase_ledger as purchases_db
from services import webhook_delivery_gate
from services.payment_orchestration import purchase_consent, purchase_view
from services.payment_orchestration.rails import unified_state

logger = logging.getLogger(__name__)

AGENT_PURCHASE_WEBHOOKS_ENABLED_ENV = "AGENT_PURCHASE_WEBHOOKS_ENABLED"
_TRUTHY = frozenset({"1", "true", "on", "yes"})

#: Unified state -> the event an agent is told. States not listed (routing, locking, placing) are
#: progress the agent learns by polling; they are not worth a push.
EVENT_FOR_STATE: Dict[str, str] = {
    "needs_payment_method": "purchase.action_required",
    "awaiting_buyer_authorization": "purchase.action_required",
    "completed": "purchase.completed",
    "failed": "purchase.failed",
    "refused": "purchase.failed",
    "expired": "purchase.failed",
}


def is_enabled() -> bool:
    return (os.getenv(AGENT_PURCHASE_WEBHOOKS_ENABLED_ENV) or "").strip().lower() in _TRUTHY


def _json_ready(body: Dict[str, Any]) -> Dict[str, Any]:
    """The body as the route would serialise it (datetimes to ISO strings, and so on)."""
    from fastapi.encoders import jsonable_encoder

    return jsonable_encoder(body)


#: Parentless A2A purchases healed per run before the candidate read (the create route writes the
#: parent best effort; a purchase without one would never be told about).
HEAL_A2A_PARENTS_PER_RUN = 50


async def detect(*, lookback_hours: int = 24, limit: int = 200) -> Dict[str, int]:
    """Write one event per (purchase, rail state) that warrants one, and one per card page opened again, for every rail. Returns counts by
    outcome. `limit` bounds EACH rail's candidate read (a run judges at most `limit` per rail)."""
    counts: Counter = Counter()
    heal: Counter = Counter()
    try:
        healed = await purchases_db.backfill_a2a_parents(
            limit=HEAL_A2A_PARENTS_PER_RUN, lookback_hours=lookback_hours, tally=heal)
        if healed:
            counts["a2a_parent_healed"] += healed
    except Exception as exc:  # noqa: BLE001 - a failed heal must not stop detection for the rest
        logger.warning("agent_purchase_events: a2a parent heal failed error_type=%s", type(exc).__name__)
    # Rows the heal could not give a parent (`failed`), is still waiting to retry (`deferred`), and
    # whether it gave up after failures in a row (`stopped`): see db/agent_purchase_ledger.py.
    for outcome, n in heal.items():
        if n:
            counts[f"a2a_parent_heal_{outcome}"] += n
    candidates = []
    # Each rail's read on its own: one rail's table being unreadable must not silence the other rail's
    # events (nor, in the job, the hand-over of events already recorded).
    for rail, read in (("reap", events_db.reap_candidates), ("a2a", _a2a_candidates)):
        try:
            candidates += await read(lookback_hours=lookback_hours, limit=limit)
        except Exception as exc:  # noqa: BLE001
            logger.warning("agent_purchase_events: %s candidate read failed error_type=%s", rail, type(exc).__name__)
            counts[f"{rail}_read_failed"] += 1
    for parent in candidates:
        try:
            outcome = await _detect_one(parent)
        except Exception as exc:  # noqa: BLE001 - one bad row must not stall every row after it
            logger.warning("agent_purchase_events: detect failed purchase=%s error_type=%s",
                           parent.get("id"), type(exc).__name__)
            outcome = "error"
        counts[outcome] += 1
    return dict(counts)


async def _a2a_candidates(*, lookback_hours: int, limit: int) -> List[Dict[str, Any]]:
    """The A2A rail's read. With the consent gate on, the purchases that wait for the card step's terms too; if THAT read fails,
    the plain one: the agent of every other purchase is still told. Off, the plain one, as it always was. Each read is
    a statement of its own (no transaction here, as everywhere in this module)."""
    if purchase_consent.gate_on():
        try:
            return await events_db.a2a_candidates(lookback_hours=lookback_hours, limit=limit, card_consent_wait=True)
        except Exception as exc:  # noqa: BLE001 - the other purchases' events go on
            logger.warning("agent_purchase_events: a2a candidate read without the consent waits error_type=%s",
                           type(exc).__name__)
    return await events_db.a2a_candidates(lookback_hours=lookback_hours, limit=limit)


async def _detect_one(parent: Dict[str, Any]) -> str:
    """Judge one candidate and write what it yields. Returns the outcome to count."""
    rail_state = parent["rail_state"]
    state = unified_state(parent["rail"], rail_state)
    event_type = EVENT_FOR_STATE.get(state or "")
    if event_type is None:
        return "no_event_for_state"
    body, problem = await purchase_view.unified_purchase(
        parent, agent_id=parent["agent_id"], agent_user_ref_hash=parent["agent_user_ref_hash"]
    )
    if problem:
        # Permanent for this (purchase, state): the owner does not match, or the state has no
        # mapping. A skipped row records that, and keeps the purchase out of the next tick's
        # candidates instead of re-reading it (and crowding newer ones out) every 30 s.
        await _record_skip(parent, rail_state, state, event_type, problem)
        return problem
    if body.get("rail_state") != rail_state:
        # The purchase moved between the candidate read and the view read. The next run sees
        # the new state; an event must describe the state it is keyed on.
        return "moved"
    if event_type == "purchase.action_required" and "next_action" not in body:
        # The candidate read only offers action states whose page is attached and live, so the
        # view refusing it here means the page failed re-vetting (an enrollment-side check)
        # or died in between. Telling the agent "act" with nowhere to send the buyer helps
        # nobody. Recorded as skipped `no_action`, which is re-checked every few minutes: the
        # rail can re-publish the page in this same state, and then the event goes out.
        # But a purchase with no page YET is read again at the next run (30 s), not minutes later: it waits for the card
        # step's terms, which were accepted before its event was written, and its page is on its way.
        if parent.get("no_page") and rail_state == "needs_payment_method" and parent["rail"] == "a2a":
            return "no_action"
        await _record_skip(parent, rail_state, state, event_type, "no_action")
        return "no_action"
    if (parent["rail"] == "a2a" and rail_state == "needs_payment_method"
            and await events_db.a2a_page_key(parent["rail_purchase_id"]) != parent.get("event_key")):
        # The card page changed between the two reads: this view may show another page than the one the event is keyed on,
        # and that page would be told again under its own key. The next run sees it.
        return "moved"
    await events_db.record_event(
        purchase_id=parent["id"], agent_id=parent["agent_id"], rail=parent["rail"],
        rail_state=parent.get("event_key") or rail_state, unified_state=state, event_type=event_type,
        # `buyer_step.available` is a live read's only (purchase_consent.without_live_fields).
        payload=_json_ready(purchase_consent.without_live_fields(body)),
    )
    return "recorded"


async def _record_skip(parent: Dict[str, Any], rail_state: str, state: Any, event_type: str, reason: str) -> None:
    await events_db.record_event(
        purchase_id=parent["id"], agent_id=parent["agent_id"], rail=parent["rail"],
        rail_state=parent.get("event_key") or rail_state, unified_state=str(state or "unmapped"), event_type=event_type,
        payload={}, skip_reason=reason,
    )


#: Claimed per round. Small, so a tick cut short strands few claims (and those are released).
HAND_OVER_BATCH = 10
#: No new event is started after this long; a tick then ends within this + one send + detect.
HAND_OVER_BUDGET_SECONDS = 150.0
#: One hand-over is cut after this long (the sender's httpx timeout is per phase, not per call).
#: A cut send counts as a failed attempt; if it had reached the receiver, the re-send carries the
#: same event id, which receivers de-duplicate on.
HAND_OVER_SEND_TIMEOUT_SECONDS = 45.0


async def hand_over(
    *,
    worker: str,
    limit: int = 50,
    lease_seconds: int = 300,
    max_attempts: int = 10,
    budget_seconds: float = HAND_OVER_BUDGET_SECONDS,
    clock=time.monotonic,
) -> Dict[str, int]:
    """Pass claimed pending events to the agent webhook sender. Returns counts by outcome.

    While webhook delivery is switched off in this process (services/webhook_delivery_gate),
    nothing is claimed: events stay pending, untouched, until delivery is on again.
    """
    if not webhook_delivery_gate.delivery_enabled():
        return {"delivery_disabled": 1}
    counts: Counter = Counter()
    deadline = clock() + max(0.0, float(budget_seconds))
    done = 0
    while done < limit and clock() < deadline:
        unfinished: list = []
        stop = False
        try:
            # Claimed rows land in `unfinished` one by one, so a cancel even mid-claim releases them.
            await events_db.claim_pending(
                worker=worker, limit=min(HAND_OVER_BATCH, limit - done), lease_seconds=lease_seconds,
                sink=unfinished,
            )
            if not unfinished:
                break
            while unfinished:
                if clock() >= deadline:
                    stop = True  # budget spent: the rest of this round goes back untried
                    break
                outcome = await _hand_one(unfinished[0], worker=worker, max_attempts=max_attempts)
                unfinished.pop(0)
                counts[outcome] += 1
                done += 1
                if outcome == "delivery_disabled":
                    stop = True  # delivery went off mid-tick: give the rest back and stop
                    break
        finally:
            if unfinished:
                # Cut short (the scheduler deadline cancels the tick): give back what was never
                # tried, without counting an attempt, rather than leaving it claimed for a lease.
                await asyncio.shield(_release_untried(unfinished, worker=worker, max_attempts=max_attempts))
        if stop:
            break
    return dict(counts)


async def _release_untried(events: Any, *, worker: str, max_attempts: int) -> None:
    for event in events:
        try:
            await events_db.release(event["event_id"], worker=worker, max_attempts=max_attempts, burn=False)
        except Exception as exc:  # noqa: BLE001 - the lease returns it anyway
            logger.warning("agent_purchase_events: release failed event=%s error_type=%s",
                           event["event_id"], type(exc).__name__)


async def _hand_one(event: Dict[str, Any], *, worker: str, max_attempts: int) -> str:
    from services import agent_webhook_service

    # Recheck the action against the purchase, then apply the current consent gate.
    # A queued approval can predate a hold even when the rail state has not changed.
    payload = await purchase_consent.gate_stored_payload(event["payload"], agent_id=event["agent_id"])
    try:
        result = await asyncio.wait_for(
            agent_webhook_service.emit_agent_webhook_event(
                event["agent_id"], event_type=event["event_type"], payload=payload,
                event_id=event["event_id"],
            ),
            HAND_OVER_SEND_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 - release and retry later, never drop (timeouts included)
        status = await events_db.release(event["event_id"], worker=worker, max_attempts=max_attempts)
        logger.warning(
            "agent_purchase_events: hand-over failed event=%s error_type=%s now=%s",
            event["event_id"], type(exc).__name__, status,
        )
        return "abandoned" if status == "abandoned" else "released"
    if not isinstance(result, dict):
        await events_db.release(event["event_id"], worker=worker, max_attempts=max_attempts)
        return "released"
    if webhook_delivery_gate.skipped_by_environment(result):
        # Delivery went off between the check above and this send: not an attempt, not an end.
        await events_db.release(event["event_id"], worker=worker, max_attempts=max_attempts, burn=False)
        return "delivery_disabled"
    if result.get("status") == "skipped":
        # The agent's own webhook config said no (not subscribed to purchase.*, or no destination).
        # Terminal by design: an event is about the moment it happened, and get_order answers for
        # any purchase the agent asks about later (documented in docs/agent_purchases_routes.md).
        await events_db.finish(event["event_id"], worker=worker, status="skipped",
                               skip_reason=str(result.get("reason") or "skipped")[:64])
        return "skipped"
    finished = await events_db.finish(event["event_id"], worker=worker, status="handed_over",
                                      delivery_id=result.get("delivery_id"),
                                      delivery_status=str(result.get("status") or "")[:32] or None)
    if not finished:
        # The lease ran out mid-send and another worker holds the event: it will send it again,
        # with the same event id (the receiver contract covers that). Worth seeing in the logs.
        logger.warning("agent_purchase_events: lease lost after send event=%s", event["event_id"])
    return "handed_over"

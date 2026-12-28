"""Read-only guards for a purchase whose outcome cannot safely be acted on.

The rail row stays authoritative. Read it before redacting it, return only flags and
keep the original purchase id and states. The poll interval is unchanged by default;
when HELD_PURCHASE_POLL_AFTER_SECONDS is set to an integer in [60, 3600], held
(`held=True`) views raise non-None numeric `poll_after_seconds` to at least that
value. No second attempt is implied by the absence of a flag.
"""

from __future__ import annotations

import logging
import math
import os
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, Mapping, Optional

logger = logging.getLogger(__name__)

#: Optional poll backoff (in seconds) applied only to held (`held=True`) views.
#: Default off (unset/empty/0/off/invalid/out-of-range leaves poll_after_seconds untouched).
HELD_PURCHASE_POLL_AFTER_SECONDS_ENV = "HELD_PURCHASE_POLL_AFTER_SECONDS"
HELD_PURCHASE_POLL_AFTER_MIN_SECONDS = 60
HELD_PURCHASE_POLL_AFTER_MAX_SECONDS = 3600
_HELD_PURCHASE_POLL_AFTER_MAX_RAW_LEN = 16


def held_poll_after_seconds() -> Optional[int]:
    """Return the configured held-purchase poll backoff in [60, 3600], or None if disabled."""
    raw = (os.getenv(HELD_PURCHASE_POLL_AFTER_SECONDS_ENV) or "").strip()
    if not raw or len(raw) > _HELD_PURCHASE_POLL_AFTER_MAX_RAW_LEN:
        return None
    if raw.lower() in {"0", "off", "false", "no"}:
        return None
    if not raw.isascii() or not raw.isdigit():
        return None
    trimmed = raw.lstrip("0")
    if not trimmed or len(trimmed) > 4:
        return None
    value = int(trimmed)
    if value < HELD_PURCHASE_POLL_AFTER_MIN_SECONDS or value > HELD_PURCHASE_POLL_AFTER_MAX_SECONDS:
        return None
    return value


def needs_reconciliation(rail: str, row: Mapping[str, Any]) -> bool:
    """Use the worker's full hold predicate, including a crash with a pending write.

    On Reap match the three cohorts in count_checkout_needs_human. A dispatch
    fence can also be visible briefly while a create is in flight. Every write
    takes that as a hold; what is SHOWN then: `create_in_flight`. A transient
    checkout read failure alone is not a hold.
    """
    state = row.get("state")
    if rail == "a2a":
        from db.a2a_rail_ledger import TERMINAL_STATES
        from services.payment_orchestration import a2a_rail_worker as worker

        if state in TERMINAL_STATES:
            return False
        # A VIC authorization marker persists while the buyer acts. The worker
        # can poll it after a crash, but only for an actual VIC order. Ignore
        # the marker alone, never a money result, a submit crash or a hold code.
        if row.get("pending_write") == worker.VIC_AUTHORIZATION:
            if not worker._is_vic_order(row):
                return True
            row = {**row, "pending_write": None}
        return worker.held_for_a_person(row)
    if rail != "reap":
        return False
    legacy = row.get("dispatch_tracking_version") != 1
    if state == "quoting":
        return legacy or row.get("checkout_dispatch_key") is not None
    if state in ("awaiting_approval", "processing"):
        if str(row.get("last_error_code") or "").startswith("checkout_unresolvable:"):
            return True
        return state == "awaiting_approval" and legacy and row.get("reap_checkout_id") is None
    return False


#: One hosted-page step that sends a checkout: its quote (35 s at most), its create (25 s) and the checks around them.
CREATE_STEP_SECONDS = 90


def create_in_flight(row: Mapping[str, Any], now: Optional[datetime] = None) -> bool:
    """The hosted-page rail's checkout is being created this moment: a worker holds the purchase and has written down that
    the create goes out. Every purchase passes through this for some seconds, and it is not a hold: nobody has to look into
    it. A create whose outcome is not known leaves its own code on the row, and keeps it when a later step looks again; one
    whose worker died is a hold once its step cannot be running any more. For what a buyer or an agent is SHOWN only."""
    from services.payment_orchestration.a2a_rail_worker import _aware
    from services.reap_agentic_purchase import CHECKOUT_CREATED_HOSTED_URL_REFUSED, CHECKOUT_DISPATCH_UNRESOLVED

    claimed = _aware(row.get("claimed_at"))
    return (row.get("state") == "quoting" and row.get("dispatch_tracking_version") == 1
            and row.get("checkout_dispatch_key") is not None and row.get("claimed_by") is not None and claimed is not None
            and row.get("last_error_code") not in (CHECKOUT_DISPATCH_UNRESOLVED, CHECKOUT_CREATED_HOSTED_URL_REFUSED)
            and ((now or datetime.now(timezone.utc)) - claimed).total_seconds() < CREATE_STEP_SECONDS)


_ACTION_FIELDS = frozenset({
    "next_action", "hosted_url", "hosted_url_expires_at", "approval_deadline",
    "buyer_step", "shipping_address_required", "card_choice_required", "card_consent_required", "approval_link_closed",
    "card_choice", "consent", "merchant_order_status_url",
})


def _poll_only(view: Mapping[str, Any], *, held: bool, backoff: Optional[int]) -> Dict[str, Any]:
    result = {k: v for k, v in view.items() if k not in _ACTION_FIELDS}
    if "contact_reentry_required" in result:
        result["contact_reentry_required"] = False
    result["retry_allowed"] = False
    if held:
        result["reconciliation_required"] = True
        existing = result.get("poll_after_seconds")
        if (
            backoff is not None
            and existing is not None
            and not isinstance(existing, bool)
            and isinstance(existing, (int, float, Decimal))
            and math.isfinite(existing)
            and existing < backoff
        ):
            result["poll_after_seconds"] = backoff
    if isinstance(view.get("detail"), Mapping):
        result["detail"] = _poll_only(view["detail"], held=held, backoff=backoff)
    return result


def poll_only(view: Mapping[str, Any], *, held: bool = True) -> Dict[str, Any]:
    """Remove actions on both the envelope and its already-redacted detail. Never mutate a stored event."""
    backoff = held_poll_after_seconds() if held else None
    return _poll_only(view, held=held, backoff=backoff)


async def recheck_stored_action(payload: Any, *, agent_id: Any) -> Any:
    """An action can predate a hold. Before delivery, retry or display, recheck its
    purchase under the same agent and buyer. Preserve the historical event and its id.
    If its owner, state or availability cannot be confirmed, withhold the action and
    let the recipient poll. Never turn an outage into a payment verdict.
    """
    if not isinstance(payload, dict) or not payload.get("purchase_id") or not payload.get("next_action"):
        return payload
    rail = payload.get("rail")
    if rail not in ("a2a", "reap"):
        return payload
    from db import agent_purchase_ledger as purchases

    try:
        parent = await purchases.get_for_agent(payload["purchase_id"], agent_id)
        if (not parent or not parent.get("agent_user_ref_hash") or parent["rail"] != rail
                or parent["rail_purchase_id"] != payload.get("rail_purchase_id")):
            return poll_only(payload, held=False)
        from fastapi.encoders import jsonable_encoder
        from services.payment_orchestration.purchase_view import unified_purchase

        # The owner read vets page, deadline, consent and current step. A rail can
        # revoke or replace a URL without changing state. Never send the old one.
        live, _ = await unified_purchase(
            parent, agent_id=agent_id, agent_user_ref_hash=parent["agent_user_ref_hash"])
        if live and live.get("reconciliation_required"):
            return poll_only(payload)
        if (live and live.get("rail_state") == payload.get("rail_state")
                and live.get("state") == payload.get("state")
                and jsonable_encoder(live.get("next_action")) == jsonable_encoder(payload["next_action"])
                and live["detail"].get("hosted_url") == payload["detail"].get("hosted_url")):
            return payload
    except Exception as exc:  # noqa: BLE001 - a delivery must never offer an old action on a failed owner read.
        # The exception type only: never the purchase, buyer, URL or token.
        logger.warning("purchase_reconciliation: stored action recheck failed, action withheld error_type=%s",
                       type(exc).__name__)
    return poll_only(payload, held=False)

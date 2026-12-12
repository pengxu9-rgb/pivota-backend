"""The shared purchase vocabulary, and each rail's map onto it.

A rail keeps its own state machine and its own words for it. Agents reading the unified purchase
see ONE vocabulary whatever the rail, so every rail state must map to exactly one unified state.
tests/test_agent_purchase_ledger.py holds the Reap map to the Reap ledger's full state set, so a
new Reap state that is not mapped here fails the build instead of reaching an agent as `None`.

Executor `rail_managed`: the rail itself places the merchant order (Reap's agent, and the A2A token
rail's checkout agent). Executor `ucp_complete` (the Shop Pay rail, ADR-036): Pivota completes the
store's own UCP checkout with the buyer's saved Shop Pay instrument, from one backend function. The
parent row records how its rail was chosen; the router that chooses between rails is separate work.
"""

from __future__ import annotations

from typing import Dict, FrozenSet, Optional

#: The unified states, in the order a purchase normally moves through them.
UNIFIED_STATES = (
    "routing",
    "needs_payment_method",
    "locking",
    "awaiting_buyer_authorization",
    "placing",
    "completed",
    "failed",
    "refused",
    "expired",
)

UNIFIED_TERMINAL_STATES: FrozenSet[str] = frozenset({"completed", "failed", "refused", "expired"})

#: Reap's ledger states (db/reap_agentic_ledger.PURCHASE_STATES) onto the unified ones.
#:   resolving         -> routing: matching our catalog row to the rail's product
#:   needs_enrollment  -> needs_payment_method: the buyer adds a card on the rail's page
#:   quoting           -> locking: the rail prices the exact cart; nothing is charged
#:   awaiting_approval -> awaiting_buyer_authorization: the buyer approves on the rail's page
#:   processing        -> placing: the rail places the order with the merchant
REAP_STATE_MAP: Dict[str, str] = {
    "resolving": "routing",
    "needs_enrollment": "needs_payment_method",
    "quoting": "locking",
    "awaiting_approval": "awaiting_buyer_authorization",
    "processing": "placing",
    "completed": "completed",
    "failed": "failed",
    "refused": "refused",
    "expired": "expired",
}

#: The A2A token rail's ledger states (db/a2a_rail_ledger.PURCHASE_STATES) onto the unified ones.
#:   opened                 -> routing: the row exists, nothing has been sent to the rail
#:   needs_payment_method   -> needs_payment_method: the buyer binds a card on the rail's page
#:   quoting                -> locking: the rail prices the exact cart; nothing is charged
#:   awaiting_authorization -> awaiting_buyer_authorization: the buyer approves on the rail's page
#:   paying                 -> placing: the rail's checkout agent places the order
A2A_STATE_MAP: Dict[str, str] = {
    "opened": "routing",
    "needs_payment_method": "needs_payment_method",
    "quoting": "locking",
    "awaiting_authorization": "awaiting_buyer_authorization",
    "paying": "placing",
    "completed": "completed",
    "failed": "failed",
    "refused": "refused",
    "expired": "expired",
}

#: The Shop Pay rail's ledger states (db/shop_pay_rail_ledger.PURCHASE_STATES) onto the unified ones (ADR-036).
#:   opened              -> routing: the row exists, nothing has been sent anywhere
#:   awaiting_shop_login -> needs_payment_method: the buyer signs in to Shop on OUR page
#:   building_checkout   -> locking: one create_checkout at the store with the buyer-linked token; nothing is charged
#:   awaiting_pay        -> awaiting_buyer_authorization: the buyer confirms the store's total on OUR page
#:   completing          -> placing: Pivota's one complete_checkout, then reads only
SHOP_PAY_STATE_MAP: Dict[str, str] = {
    "opened": "routing",
    "awaiting_shop_login": "needs_payment_method",
    "building_checkout": "locking",
    "awaiting_pay": "awaiting_buyer_authorization",
    "completing": "placing",
    "completed": "completed",
    "failed": "failed",
    "refused": "refused",
    "expired": "expired",
}

#: rail -> (executor, state map). A purchase's executor is fixed per rail until a rail offers more
#: than one way to place an order.
RAIL_EXECUTOR: Dict[str, str] = {"reap": "rail_managed", "a2a": "rail_managed", "shop_pay": "ucp_complete"}
_STATE_MAPS: Dict[str, Dict[str, str]] = {"reap": REAP_STATE_MAP, "a2a": A2A_STATE_MAP, "shop_pay": SHOP_PAY_STATE_MAP}

#: A rail's own purchase id prefix -> rail. The unified routes accept a rail id wherever a `pp_` id is
#: accepted; this is the one place that says which rail an id belongs to.
RAIL_ID_PREFIX: Dict[str, str] = {"rp_": "reap", "ap_": "a2a", "sp_": "shop_pay"}

#: The unified states in which the buyer must act on a rail-hosted page, and what that page is for.
BUYER_ACTION_KIND: Dict[str, str] = {
    "needs_payment_method": "card_binding",
    "awaiting_buyer_authorization": "approval",
    # The merchant's challenge (3DS) while the rail places the order. Only a rail that vets and
    # returns such a page in this state shows one (the A2A token rail); Reap's view never does.
    "placing": "authenticate",
}

#: A rail whose buyer acts on OUR page rather than a rail-hosted one says so per state. Only the states it
#: overrides; every other rail keeps BUYER_ACTION_KIND byte for byte. `wallet_sign_in` and `pay_confirm` are
#: steps on the AgenPaz page with no URL for an agent (as `card_choice` is).
RAIL_BUYER_ACTION_KIND: Dict[str, Dict[str, str]] = {
    "shop_pay": {
        "needs_payment_method": "wallet_sign_in",
        "awaiting_buyer_authorization": "pay_confirm",
        "placing": "authenticate",
    },
}


def buyer_action_kind(rail: str, unified: Optional[str]) -> Optional[str]:
    """What the buyer is asked to do in a unified state, on this rail: the rail's own word where it has one."""
    override = RAIL_BUYER_ACTION_KIND.get(rail)
    if override is not None:
        return override.get(str(unified or ""))
    return BUYER_ACTION_KIND.get(str(unified or ""))


def unified_state(rail: str, rail_state: Optional[str]) -> Optional[str]:
    """The unified state for a rail's state, or None for a state this module does not know.

    None, not a guess: a caller that gets None must not tell an agent anything about the
    purchase's progress. The test above makes None unreachable for every state Reap can store.
    """
    return _STATE_MAPS.get(rail, {}).get(str(rail_state or ""))

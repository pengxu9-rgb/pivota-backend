"""The seller proof state: trial, proven, blocked (ADR-029 Amendment 3 item 6). Pure rules, no I/O.

One proof state per (canonical domain, market):

- ``trial`` comes first. One open order at a time (a unique index in migration 336), each order at most the trial cap.
  A trial order over the cap is shown as a link, not offered for purchase.
- ``proven`` after 3 good orders. The trial limits then lift. A good order is the rail worker's terminal success with
  the merchant's order number reported and a positive charge within the checkout ceiling or equal to the exact quote. A purchase counts once.
- ``blocked`` in any state (``proven`` included) on the BLOCK_ANY codes and signals; in ``trial`` only on the
  BLOCK_IN_TRIAL codes. Only a person lifts ``blocked`` (an admin route with a typed reason and an audit row), so no
  event here moves a seller out of ``blocked``.
- Every other worker code never blocks and never counts against a store, and is not a good order either.

ADR-029 Am3 item 6 asks for a test that every worker code sits in exactly one group: tests/test_seller_proof_state.py
reads the rail worker's codes and checks them against BLOCK_ANY, BLOCK_IN_TRIAL and NEVER_BLOCKS, so a new code fails
that test until someone puts it in a group.

The rail worker's pre-send checks and settlement sweep use these rules behind
``SELLER_PROOF_STATE`` (off | report | on, default off).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from typing import FrozenSet, Mapping, Optional, Tuple

TRIAL = "trial"
PROVEN = "proven"
BLOCKED = "blocked"
STATES: FrozenSet[str] = frozenset({TRIAL, PROVEN, BLOCKED})

MODE_ENV = "SELLER_PROOF_STATE"
MODES: FrozenSet[str] = frozenset({"off", "report", "on"})

GOOD_ORDERS_TO_PROVEN_ENV = "SELLER_PROOF_GOOD_ORDERS"
DEFAULT_GOOD_ORDERS_TO_PROVEN = 3

#: Fixed all-in limits in minor units, approved 2026-12-19. Unlisted currencies have no trial.
TRIAL_CAP_MINOR = {"USD": 50_000, "CAD": 70_000, "AUD": 75_000, "SGD": 65_000}

# ── the code groups (ADR-029 Am3 item 6) ─────────────────────────────────────────────────────────────

#: The store's answer contradicts what the buyer approved. Blocks in any state, and is written when the worker holds
#: the purchase on one of these codes, not only at a terminal state.
BLOCK_ANY: FrozenSet[str] = frozenset({
    "checkout_total_over_approved",
    "vic_total_over_approved",
    "vic_currency_mismatch",
})

#: Signals from outside the worker that block in any state.
BLOCK_ANY_SIGNALS: FrozenSet[str] = frozenset({
    "dispute",
    "chargeback",
    "merchant_cancel_unrequested",
    "merchant_refund_unrequested",
    "pulled",
})

#: A failure of the store's own checkout after our credential went in. Blocks in `trial` only. The ADR notes it is
#: unchecked whether the provider's "failed" can also mean a fault of its own; until that is known, the code counts.
BLOCK_IN_TRIAL: FrozenSet[str] = frozenset({
    "vic_checkout_failed",
})

#: Never blocks, never counts against a store, and is not a good order. The ADR names some of these; the rest are the
#: rail worker's other codes, which are our own refusals, waits, holds or faults of the rail, its provider or our
#: worker. Listing them is what makes a new worker code fail the partition test until someone places it.
NEVER_BLOCKS: FrozenSet[str] = frozenset({
    # named in the ADR: a buyer's or an issuer's decline
    "card_declined", "payment_declined", "vic_authorization_declined", "checkout_payment_reached_declined",
    "checkout_payment_declined",
    # named in the ADR: our own refusals and allowances
    "checkout_confirm_total_refused", "shipping_market_mismatch", "merchant_check_unavailable",
    # A proof verdict or a retry is our decision and supplies no new evidence against the seller.
    "duplicate_purchase", "duplicate_purchase_wait",  # the buyer's other purchase of the item: ours, not the seller's
    "seller_blocked", "trial_order_open", "trial_over_cap", "trial_cap_currency", "trial_total_unknown",
    "proof_state_unavailable", "proof_seller_unseated",
    # named in the ADR: faults of the rail, its provider or our worker
    "http_error", "auth_failed", "protocol_error", "rail_read_failed", "worker_error",
    # an approval or consent that expired
    "expired", "approval_consent_missing", "buyer_approval_missing",
    # the rail worker's other codes (our own steps, waits, holds and faults)
    "binding_not_started", "card_choice_schema_incomplete", "pay_step_unavailable",
    "merchant_not_eligible", "seller_excluded", "seller_check_unavailable", "store_check_rate_limited",
    "outcome_unknown:worker_error", "money_result_seen",
    "vic_order_step_disabled", "vic_order_stale", "vic_currency_missing", "vic_total_missing",
    "vic_approved_amount_missing", "vic_submit_unresolved", "waiting_on_quote", "vic_order_reference_invalid",
    "checkout_placing", "checkout_step_disabled", "checkout_contact_incomplete", "checkout_token_unavailable",
    "checkout_setup_incomplete", "checkout_setup_unrecognised", "checkout_live_proof_refused",
    "checkout_relay_refused", "checkout_lock_invalid", "checkout_schema_incomplete",
    "checkout_order_reference_invalid", "checkout_order_reference_withheld", "checkout_confirm_unresolved",
    "checkout_confirm_unrecognised", "checkout_task_invalid", "checkout_task_mismatch",
    "checkout_result_unrecognised", "checkout_result_overdue", "checkout_unknown_timeout",
    "checkout_unknown_script_error", "checkout_confirm_error_card", "checkout_payment_no_order",
    "checkout_order_id_card_shaped", "checkout_cancel_unresolved", "checkout_confirm_conflict",
    "checkout_confirm_text_only", "checkout_total_unverified", "checkout_setup_submitted",
    "checkout_setup_unresolved", "checkout_confirm_pending_check", "checkout_confirm_not_sent",
    "checkout_paying_without_task", "checkout_payment_reached_unconfirmed", "checkout_answer_scrubbed",
    "checkout_confirm_ambiguous_4xx",
    # The item subtotal is not the approved item's price: a store's own automatic discount looks the same as another
    # item, so it is no evidence against the store by itself. A human decides. (Like every hold, it keeps a trial
    # seller's one open order until the purchase ends: db/seller_proof_writer.)
    "checkout_item_price_mismatch",
    "checkout_price_missing", "checkout_currency_unsupported", "checkout_ceiling_unconfigured",
    "checkout_ceiling_over_cap", "checkout_ceiling_over_rail_limit",
    "limit_draw_unspent", "vic_limit_fence_held", "vic_checkout_disabled", "vic_limit_draw_unknown",
    "waiting_on_limit", "vic_limit_refused_production",
    "operator_confirmed_not_charged",
    # A person's finish of an order held on its item price: paid after all (a good order, like any completed one), or
    # cancelled or refunded in full by the store. Which item was ordered is not the store's fault by itself.
    "operator_confirmed_paid", "operator_confirmed_refunded",
    "payment_reported_by_lookup", "token_step_refused_production",
    # What a person's command answers after its own question to the provider. Never written on a purchase.
    "lookup_answer_scrubbed", "checkout_still_running", "lookup_answer_unclear", "lookup_names_an_order", "lookup_not_answered",
    "attempts_exhausted", "reconcile_exhausted", "contact_purged", "guest_cart_unavailable",
    "buyer_email_required", "binding_answer_unrecognised", "binding_page_invalid", "binding_refused",
    "token_id_unstorable", "token_request_unresolved",
    # Positional outcomes at approval, retry, quote and payment method selection (including #3209).
    "approval_variant_unknown", "await_answer_unrecognised", "checkout_answer_unrecognised",
    "hosted_consent_unavailable", "no_step_for_state", "outcome_unknown:token_answer_mixed",
    "pending_write_unreconcilable", "reconciled", "transition_refused", "vic_authorization_overdue",
    "vic_order_mismatch", "vic_order_outcome_unknown", "vic_quote_mismatch", "vic_status_inconsistent",
    "approval_answer_unrecognised", "approval_page_invalid", "guest_cart_relay_required",
    "mc_approval_mismatch", "mc_card_not_agentpay", "mc_checkout_disabled", "mc_picker_mismatch",
    "mc_token_unreadable", "card_not_usable_here",
    "vic_amount_invalid", "vic_contact_missing", "vic_currency_unsupported", "vic_method_missing",
    "vic_order_unresolved", "vic_page_invalid", "vic_page_missing", "vic_quote_currency_mismatch",
    "vic_quote_invalid", "vic_quote_over_limit", "vic_quote_price_changed", "vic_quote_unrecognised",
    "vic_limit_declined", "vic_limit_not_eligible",
})

#: Prefix families the ADR names as a group ("the `token_*` codes").
NEVER_BLOCKS_PREFIXES: Tuple[str, ...] = ("token_",)

#: A refund from a return the buyer asked for is normal commerce: it never blocks, and inside the trial that order
#: stops counting as good.
BUYER_REFUND = "buyer_refund"


def code_group(code: Optional[str]) -> str:
    """'block_any', 'block_in_trial' or 'never'. An unknown code is 'never': it is our own code, not the store's."""
    c = _base_code(code)
    if c in BLOCK_ANY:
        return "block_any"
    if c in BLOCK_IN_TRIAL:
        return "block_in_trial"
    return "never"


def _base_code(code: Optional[str]) -> str:
    """The worker writes some codes with a prefix (`outcome_unknown:worker_error`, `vic:...`). The group is decided by
    the whole code if listed, else by its last part."""
    c = str(code or "").strip().lower()
    if c in BLOCK_ANY or c in BLOCK_IN_TRIAL or c in NEVER_BLOCKS:
        return c
    return c.rsplit(":", 1)[-1]


# ── the state and its transitions ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ProofState:
    canonical_domain: str
    market: str
    state: str = TRIAL
    good_orders: int = 0
    counted: FrozenSet[str] = field(default_factory=frozenset)
    blocked_code: Optional[str] = None


@dataclass(frozen=True)
class Transition:
    before: ProofState
    after: ProofState
    why: str  # a short code for the log and the report-mode line

    @property
    def changed(self) -> bool:
        return self.before != self.after


def good_orders_to_proven(env: Optional[Mapping[str, str]] = None) -> int:
    raw = (env if env is not None else os.environ).get(GOOD_ORDERS_TO_PROVEN_ENV, "")
    try:
        n = int(str(raw).strip())
    except ValueError:
        return DEFAULT_GOOD_ORDERS_TO_PROVEN
    return n if n >= 1 else DEFAULT_GOOD_ORDERS_TO_PROVEN


def is_good_order(*, terminal_state: str, merchant_order_id: Optional[str],
                  charged_total_minor: Optional[int], approved_total_minor: Optional[int],
                  ceiling_source: Optional[str] = None) -> bool:
    """Only a checkout allowance is a ceiling. Exact quotes (including VIC) still require equality."""
    return (
        terminal_state == "completed"
        and bool(str(merchant_order_id or "").strip())
        and isinstance(charged_total_minor, int) and not isinstance(charged_total_minor, bool)
        and isinstance(approved_total_minor, int) and not isinstance(approved_total_minor, bool)
        and charged_total_minor > 0
        and (charged_total_minor == approved_total_minor
             or (ceiling_source == "allowance_v1" and charged_total_minor < approved_total_minor))
    )


def on_worker_code(s: ProofState, code: Optional[str]) -> Transition:
    """A worker hold or terminal code for one of this seller's purchases."""
    if s.state == BLOCKED:
        return Transition(s, s, "already_blocked")
    group = code_group(code)
    if group == "block_any":
        return Transition(s, replace(s, state=BLOCKED, blocked_code=_base_code(code)), "blocked:" + _base_code(code))
    if group == "block_in_trial" and s.state == TRIAL:
        return Transition(s, replace(s, state=BLOCKED, blocked_code=_base_code(code)), "blocked:" + _base_code(code))
    return Transition(s, s, "no_change")


def on_signal(s: ProofState, signal: str) -> Transition:
    """A signal from outside the worker: a dispute, chargeback, unrequested merchant cancel or refund, or a pull."""
    if s.state == BLOCKED:
        return Transition(s, s, "already_blocked")
    if signal in BLOCK_ANY_SIGNALS:
        return Transition(s, replace(s, state=BLOCKED, blocked_code=signal), "blocked:" + signal)
    return Transition(s, s, "no_change")


def on_good_order(s: ProofState, purchase_id: str, *, needed: int = DEFAULT_GOOD_ORDERS_TO_PROVEN) -> Transition:
    """A good order (see `is_good_order`). Counted once per purchase id; the third moves `trial` to `proven`."""
    if s.state == BLOCKED:
        return Transition(s, s, "already_blocked")
    if not purchase_id or purchase_id in s.counted:
        return Transition(s, s, "already_counted")
    n = s.good_orders + 1
    after = replace(s, good_orders=n, counted=s.counted | {purchase_id})
    if s.state == TRIAL and n >= needed:
        return Transition(s, replace(after, state=PROVEN), "proven")
    return Transition(s, after, "counted")


def on_buyer_refund(s: ProofState, purchase_id: str) -> Transition:
    """A refund from a return the buyer asked for: never blocks; inside the trial that order stops counting as good."""
    if s.state != TRIAL or purchase_id not in s.counted:
        return Transition(s, s, "no_change")
    return Transition(s, replace(s, good_orders=s.good_orders - 1, counted=s.counted - {purchase_id}), "uncounted")


def lift(s: ProofState, *, reason: str, lifted_by: str) -> Transition:
    """A person lifts `blocked` (the admin route writes the audit row). Back to `trial`, with the count it had, so a
    seller that was proven goes through the trial again. Refuses without a typed reason or a person."""
    if s.state != BLOCKED:
        raise ValueError("not_blocked")
    if len(str(reason or "").strip()) < 10:
        raise ValueError("reason_required")
    if not str(lifted_by or "").strip():
        raise ValueError("lifted_by_required")
    return Transition(s, replace(s, state=TRIAL, blocked_code=None), "lifted")


# ── what the trial allows ────────────────────────────────────────────────────────────────────────────


def purchase_allowed(s: Optional[ProofState], *, total_minor: int, currency: str, has_open_trial_order: bool,
                     env: Optional[Mapping[str, str]] = None) -> Tuple[bool, str]:
    """Whether the proof state lets this order go ahead. (False, reason) means the offer is shown as a link.

    A seller with no row yet is in trial. Use the fixed cap for the currency of the all-in quote."""
    state = s.state if s is not None else TRIAL
    if state == BLOCKED:
        return False, "seller_blocked"
    if state == PROVEN:
        return True, "proven"
    if has_open_trial_order:
        return False, "trial_order_open"
    cap = TRIAL_CAP_MINOR.get(str(currency or "").upper())
    if cap is None:
        return False, "trial_cap_currency"
    if type(total_minor) is not int or total_minor <= 0:
        return False, "trial_total_unknown"
    if total_minor > cap:
        return False, "trial_over_cap"
    return True, "trial"


def mode(env: Optional[Mapping[str, str]] = None) -> str:
    raw = str((env if env is not None else os.environ).get(MODE_ENV, "off")).strip().lower()
    return raw if raw in MODES else "off"

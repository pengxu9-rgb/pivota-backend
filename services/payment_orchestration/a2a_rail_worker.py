"""The A2A token rail's purchase worker: claim a due purchase, take ONE step, release (orchestration P2b).

Drives db/a2a_rail_ledger through services/payment_orchestration/a2a_rail. One step per claim, then the
lease goes back with the next poll time, exactly like the Reap poller. Dark: jobs/a2a_rail_purchase_poll
runs it only while A2A_RAIL_WORKER_ENABLED is on and the client is configured.

── WHAT THIS PR DRIVES, AND WHERE IT STOPS ───────────────────────────────────────────────────

  opened                -> read the buyer's cards. An ACTIVE one: record it, go to `quoting`. None: ask
                           the rail for a card-binding page and go to `needs_payment_method` with it.
  needs_payment_method  -> read the cards. The one being bound (or any other) is ACTIVE: `quoting`. It
                           failed: `failed`. Still pending: tell the rail the buyer may be done
                           (`bound`) on a spaced schedule (BOUND_SCHEDULE), and read its answer.
  any state, after an answer that reported money moving (`money_result_seen`) -> PARKED FOR GOOD: no
                           read, no reconcile, no resend; only a human ends it.
  quoting, locked       -> THE TOKEN STEP, once the order is locked (`order_id` and `quoted_total_minor`
                           recorded, no token yet). Read the card; ask the rail for a token bound to the
                           order for the locked total (`payment.token-setup`; it mints, it never charges).
                           The rail answers with its card picker even when the card is named (measured),
                           so the card is selected again in the same conversation. The answer is the
                           scheme's approval page (`awaiting_authorization`, with the token id), or a
                           token already ACTIVE with no buyer step: REFUSED (`buyer_approval_missing`),
                           because every purchase needs the buyer's own approval.
  awaiting_authorization -> tell the rail the buyer may be done (`paid`) on a spaced schedule
                           (APPROVAL_SCHEDULE), then poll the await card if the rail answers with one.
                           ACTIVE for this token: the buyer approved. With the checkout step off (below)
                           there is no pay step, so the purchase cannot finish: FAILED now
                           (`pay_step_unavailable`), not left to lapse on the page deadline as if the buyer
                           had not approved. FAILED: `failed`.
  quoting, not locked; paying -> PARKED (`shop_protocol_pending`). The quote, the order lock and the pay
                           depend on the rail's order protocol, which is not settled; nothing here
                           guesses at a step that can move money. The lifetime ceiling in the ledger's
                           sweep ends a parked purchase.

── THE VIC ORDER STEP (its own dial, A2A_RAIL_VIC_ORDER_STEP_ENABLED, default OFF) ─────────────

  With the dial on and a VIC client given (services/payment_orchestration/vic_order), the rail's VIC
  order API replaces the token step and the park above. The rail fills the merchant checkout itself;
  Pivota sends the order and then only READS STATUS. No payment credential reaches this module.

  quoting               -> send the confirmed order (merchant, amount, USD, items, HITL), write-ahead
                           `vic.order#submit`. The answer's hosted page goes to the buyer through
                           `awaiting_authorization` (kind `approval`, so the purchase.action_required
                           event goes out), with `vic:<the rail's order id>` in `order_id` and NO token id.
                           An unseen answer is read back by our reference, never resent.
  awaiting_authorization (a VIC order) -> the order is out at the rail and only the rail's answer ends it,
                           so the row holds the marker write `vic.order#authorization` the whole time:
                           the expiry sweep never ends a row with a pending write, so a buyer who
                           approves at the page's last second cannot find the purchase expired here
                           while the rail pays. Poll: pending (wait), approved (-> paying), declined
                           (failed), expired (expired), abandoned (failed).
  paying (a VIC order)  -> poll the rail's checkout: in progress (wait), completed (-> completed with
                           the merchant's order number), failed (failed). `paying` ends on no clock.
  quoting (before the order) -> ask the rail for a QUOTE: the items at the buyer's confirmed price plus
                           the merchant's shipping and tax. Recorded on the row (`quote_id`,
                           `quoted_total_minor`, `shipping_minor`, `tax_minor`; the agent's view shows
                           them), then the order goes out with that total and `quote_id`. No quote yet:
                           wait. Items priced differently, or another currency: the purchase ends.
  The amount sent is the QUOTE (`quoted_total_minor`, all-in with shipping and tax) and nothing else. A checkout is completed only when its total is known, in the purchase's
  currency and at most that amount; otherwise the order is HELD for a human in `paying`.
  Dial off: nothing more is sent for a VIC order; it stays parked (the marker keeps the sweep off it)
  until the dial is on again or a human decides. A VIC order is RECORDED, not inferred: `_vic_adopt`
  writes `vic:<the rail's order id>` and nothing else writes that prefix. Held for a human, unread on
  every tick: a VIC order past `VIC_ORDER_CEILING_SECONDS` (the sweep never ends it), a submit left by
  a crashed step, a submit unreadable for the whole reconcile window, and the checkout holds above.
  A hold stops PIVOTA; it stops nothing at the rail (there is no cancel call): the rail can still
  complete a held order. A human resolves every hold with the rail (complete or fail it by hand,
  refund through the provider).

── THE CHECKOUT STEP (its own dial, A2A_RAIL_CHECKOUT_STEP_ENABLED, default OFF) ──────────────

  With the dial on (and the token dial: the step follows the token), an ACTIVE token is not the end: the
  transport relays it into the rail provider's checkout skill (a2a_rail.relay_token_to_checkout), which
  fills and submits the merchant's checkout itself (guest checkout). THE TOKEN NEVER REACHES THIS
  MODULE: it is used inside the transport call that received it, and both answers come back stripped.
  So the setup runs in the same call (the same tick) as the answer carrying the token: the value cannot
  be kept, and whether the await poll hands the token out a second time is not measured.

  quoting (not locked)  -> THE LOCK. The checkout skill gives no quote before ordering, so Pivota locks the
                           order itself (only with the token step on too): its own order reference
                           (`checkout_order_id`, deterministic from the purchase id) in `order_id`, and in
                           `quoted_total_minor` an approval CEILING from `checkout_ceiling` (our price x
                           quantity + a tax and a shipping allowance, capped), with how it was built in
                           `ceiling_source`. One write, never repeated (`lock_checkout_order_as_holder`),
                           and the token step below runs on it in the same step. `checkout_ceiling` is the
                           seam: a merchant's own all-in quote replaces that one function later. No
                           price: `failed` (`checkout_price_missing`); not USD, or above the cap: `refused`.
  quoting (locked)      -> before a token is minted, the buyer's contact must make a complete checkout
                           address (`checkout_contact_incomplete` otherwise, nothing sent): a token minted
                           for a checkout that cannot be filled would only be an orphan.
  awaiting_authorization -> `paid` (or the await poll) goes out THROUGH THE RELAY. This purchase's ACTIVE
                           token: the setup goes out with it. The relay's write-ahead has its own name
                           (`checkout.relay#paid`, or `checkout.setup#submit` for the await poll), so a step
                           CUT while the relay is out (the scheduler's deadline, an instance kill, a lost
                           lease) is HELD (`checkout_setup_unresolved`), never reconciled by resending `paid`
                           (that would carry the token into a second setup); `_reconcile_token` also holds a
                           plain `paid` on a checkout-path row. A relayed `paid` whose answer came back unread
                           (a timeout, a 5xx, a broken body) is different: the relay sends the setup only after
                           reading that answer, so nothing but `paid` went out. The slot is spent and the row
                           polls (`paid_sent:<n>:<await_unseen|mc_await>:paid_unseen`); `paid` is not resent.
                           Not Mastercard: an ACTIVE with no token is then HELD (`checkout_setup_unresolved`),
                           never failed. The setup's answer is the confirm card:
                           -> `paying` with the HOLD code `checkout_confirm_pending_check`, which only the
                           confirm's own answer, in the same step, replaces: interrupted anywhere from here,
                           the row stays held. A setup that asks for more fields or is definitely refused
                           (400/401/422/429, our token exchange): `failed`. A setup answered with a
                           submission (`checkout_setup_submitted`), never seen, a 403, an error card or
                           another ambiguous 4xx (`checkout_setup_unresolved`): HELD in `paying`.
  paying (a checkout)   -> THE CONFIRM, only in the setup's own step, after scanning THAT step's confirm card:
                           every value at any depth (`confirm_card_refused`, a strict allowlist). A card with
                           anything money-like that is not exactly one of the named receipt shapes within the
                           ceiling, or a card too large to scan: CANCELLED instead (write-ahead
                           `checkout.confirm#cancel`;
                           `checkout_confirm_total_refused` on a definite cancel, else HELD
                           `checkout_cancel_unresolved`). Otherwise the confirm, write-ahead
                           `checkout.confirm#confirm`, body `{}`. A MONEY WRITE: it submits the merchant's
                           checkout. Answered with the task: recorded in the statement that resolves the
                           write. ONLY a validation 4xx (400, 422) fails the purchase. Our own token exchange
                           failing (nothing sent) is retried once in the step, then HELD
                           (`checkout_confirm_not_sent`). Every other answer is HELD with the write kept:
                           text only (`checkout_confirm_text_only`), an error card
                           (`checkout_confirm_error_card`), 409 (`checkout_confirm_conflict`), any other 4xx,
                           401 / 403 / 429 included (`checkout_confirm_ambiguous_4xx`), anything unseen, 408
                           included (`checkout_confirm_unresolved`): never resent.
                        -> no task, no hold, no pending write (a later tick): not reached by the step itself
                           (the pending-check hold and the confirm's write-ahead each prevent it, and a crash
                           release keeps a hold the step wrote); seen only if something else cleared the
                           hold (a crash release that could not re-read the row, a hand edit). Whether the
                           confirm went out
                           cannot be proven, so HELD (`checkout_paying_without_task`), logged at ERROR, and
                           NOTHING is sent, not even a cancel. A staged checkout never confirmed lapses at
                           the provider (about 30 minutes). The cancel-instead-of-confirm exists only in the
                           step that read the bad confirm-card amount, where the confirm was never sent.
                        -> a task: poll it (`checkout.await#poll`, a read) for CHECKOUT_POLL_CAP_SECONDS,
                           then look it up (`checkout.lookup#submit`, a read in a conversation of its own),
                           held past CHECKOUT_CEILING_SECONDS. The result:
                             payment-reached + an order id -> completed ONLY on a verified total: it reads
                                       as a positive amount in the purchase's currency, at most the ceiling,
                                       and not on another item price: a readable item subtotal other than the
                                       unit price times the quantity is HELD (`checkout_item_price_mismatch`);
                                       a missing or unreadable one completes, with a warning.
                                       Unreadable / another currency / bare number / $0.00: HELD
                                       (`checkout_total_unverified`); above the ceiling: HELD
                                       (`checkout_total_over_approved`); an order id that holds a
                                       Luhn-valid 13..19 digit run or is exactly a TAVV cryptogram's
                                       shape (the card or the token echoed back): completed WITHOUT the
                                       reference (`checkout_order_reference_withheld`), never stored
                             payment-reached, success true, no order id -> HELD `checkout_payment_no_order` (a
                                       charge may exist: a failed purchase would invite the agent to buy again)
                             payment-reached, success EXACTLY false, no order id in the RAW answer (the key absent,
                                       None or exactly "") -> HELD `checkout_payment_reached_declined`, the
                                       measured decline; success missing, or any other order id value ->
                                       `checkout_payment_reached_unconfirmed`. Both are payment-reached codes;
                                       only the declined one can be closed, by a human with the provider's
                                       written confirmation (jobs/a2a_rail_operator.py `close-declined`)
                             captcha-failed / form-error / pay-disabled with success false -> failed, the
                                       status as the code (nothing was submitted); with success true or
                                       missing: a contradiction, HELD (`checkout_result_unrecognised`)
                             timeout / script-error        -> HELD (`checkout_unknown_*`): whether it was
                                       submitted is unknown; never retried
                             any other status that, read word by word, says payment happened (`paid`,
                                       `completed`, `captured`, `succeeded`, `charged`, `settled`,
                                       `payment reached`; also `paid_pending_shipment`,
                                       `completed_with_errors`) and is not negated right before
                                       (`not_paid`, `non_completed`) -> HELD
                                       `checkout_payment_reached_unconfirmed`, a payment-reached code
                                       (never resolved as not charged); otherwise (`unpaid`,
                                       `payment_failed`, `incomplete`, `payment-pending`): unrecognised
  Every HELD checkout stays held until a human, having checked the provider's side, ends it with
  jobs/a2a_rail_operator.py (`operator_fail_held_checkout`, `operator_confirmed_not_charged`); nothing in
  the worker resolves a hold. docs/agent_purchases_routes.md, "Held A2A checkouts", is the procedure.
  Dial off: nothing is sent or read for a checkout; it parks (`checkout_step_disabled`), and an approved
  token ends as before (`pay_step_unavailable`): the worker takes exactly the pre-checkout path.
  Dial on, a row read without the checkout columns (migrations 287/288 not healed): parked
  (`checkout_schema_incomplete`), nothing sent. With the dial on `paid` and the await poll go out only
  through the relay; a purchase whose setup cannot be built fails (`checkout_contact_incomplete`) unsent.

── TOKENS LEFT ON ENDED PURCHASES ────────────────────────────────────────────────────────────

  A purchase that ends (failed, refused, expired) holding a `payment_token_id` keeps the id: that token
  is live on the rail until it is voided or lapses. Every tick COUNTS them (`orphan_tokens`, logged at
  WARNING at most once an hour while any exist) and, when the job is given a `voider`, voids them and
  forgets the id (`forget_orphan_token`). The rail offers no per-token void today, so the job passes
  none: they are counted, never silently dropped. A completed purchase's token was used to pay: not an
  orphan.

── ADR-030 D11'S RUN CONDITION (dark: only while PARTNER_AGENT_RUN_CONDITION_RAILS names `a2a`) ─────

  The create door checks the condition once (services/payment_orchestration/agent_run_condition). A
  purchase then lives for minutes to hours, and a merchant can challenge the rail's agent on another
  purchase meanwhile, so the worker checks again, and records a challenge it meets itself:

  THE RE-CHECK runs right before each send that starts or continues the rail's work at the merchant, never
                           on a read, a reconcile or a hold:
                             the VIC quote (`_start_vic_order`; the rail prices the cart at the merchant),
                             the token request (`_start_token`; nothing is minted for a closed merchant),
                             the relay that carries the token into the merchant checkout (`_authorizing`,
                             both the `paid` relay and the await poll's).
                           Not met (no fresh protocol fact, an open challenge or block on this rail, or either
                           record unreadable): nothing is sent, and the code is `merchant_not_eligible`, the
                           create door's own answer for the same cause. Before the quote or the token (in
                           `quoting`: no order, no token) the purchase is REFUSED, an unreadable record
                           included. At the relay (a token minted, perhaps approved) a DEFINITE no FAILS it,
                           like the relay's other pre-send failures, and the token stays on the rail as an
                           orphan (counted below); an unreadable record (and no definite no) is a HOLD
                           instead: nothing sent, `merchant_check_unavailable` after the schedule's count,
                           asked again next tick, bounded by the approval page's deadline
                           (`_run_condition_at_relay`). A send already out (a VIC order at the rail, a
                           checkout set up and confirmed in the same step) is not reached: nothing here can
                           call it back.
  THE CHALLENGE RECORD    the checkout's definite `captcha-failed` (success exactly false: nothing was
                           submitted) records one event, kind `captcha`, source `worker`, for this purchase
                           and this rail's merchant (db/partner_agent_merchant_blocks.record_block), BEFORE
                           the purchase fails. A retry after a crash is the same event (one purchase, one
                           event). The record closes the merchant to this rail's agent until an operator
                           clears it on D11's evidence. A failed write is logged at ERROR (an operator
                           records it by hand) and the purchase fails all the same. `form-error` and
                           `pay-disabled` are not challenges; an ambiguous answer (a 403, a contradictory
                           captcha with success true) is held as before and records nothing.
  Off (the setting does not name `a2a`): nothing is read or written, and every step is exactly as before.
  The setting is read in the WORKER's own environment: it must be set on the worker service as well as web.

── THE WRITE DISCIPLINE (the rail cannot deduplicate: a new idempotency key per call) ──────────

  1. `mark_pending_write` BEFORE the call. None means do not send (lost the row, or a write is already
     pending).
  2. A definite answer moves the state in the same statement that resolves the write
     (`transition_as_holder(..., resolves_write=)`), or clears it (`clear_pending_write`).
  3. An unseen answer (`resend_safe` is False: timeout, 5xx, garbled) leaves the write pending and gives
     the lease back. The next holder sees `pending_write` and RECONCILES (reads the rail) before
     anything else may be sent: `_reconcile`.
  4. Card-binding and token writes move no money. A card-binding write's reconciliation may, after
     reading the card list, start a new binding. A token REQUEST is never retried (it may have minted a
     token we never saw, and the rail cannot void one): the purchase fails. `paid` is sent again on its
     schedule; that rests on one invariant (stated at `_reconcile_token`): the
     payment conversation (`<id>_p`) only ever hosts the token flow, because the client's allowlist has
     no action that starts a money flow; the money-result park is the backstop if that ever changes.
     A write left pending by a step that CRASHED (`worker_error`) is never cleared unread: its answer may
     have been a money result whose park never landed, so it waits for a human, with a code the buyer's
     page reads as "checking" and the line the hold alert counts. A token whose answer nobody saw is left
     unused on the rail: it is bound to this order and was never approved. Every other pending write
     is never resent by this module: it is reported (`pending_write_unreconcilable`) and stays pending
     for a human or a later reconciler.

Nothing here logs the buyer's email or address, the member id, or a rail URL.
"""

from __future__ import annotations

import asyncio
import contextvars
from dataclasses import replace
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Set, Tuple

import db.a2a_rail_ledger as ledger
import db.agenpaz_order_outcomes as order_outcomes
import db.seller_proof_check as proof_check
import db.seller_proof_writer as seller_proof
import db.partner_agent_merchant_blocks as agent_blocks
from services import offer_payments
from services.payment_orchestration import a2a_markets, guest_cart, purchase_item
from services.payment_orchestration.a2a_purchase_view import merchant_order_url_is_allowed
from services.payment_orchestration import a2a_expiry, a2a_rail, a2a_shipping_address, agent_run_condition, checkout_amounts, purchase_consent, vic_order
from services.payment_orchestration import a2a_rail_pace as pace
from services.payment_orchestration import payment_programs
from services.payment_orchestration.order_description import order_description
from services.payment_orchestration import vic_autodraw
from services.payment_orchestration import router as rail_router
from services.payment_orchestration import shopify_link_evidence as live_link
from utils.money import ZERO_DECIMAL_CURRENCIES

logger = logging.getLogger(__name__)

#: How long the buyer's card-binding page is offered before the sweep may expire the purchase.
HOSTED_PAGE_SECONDS = 1800
#: When (seconds after the page went out) the worker tells the rail the buyer may be done: a few times,
#: spaced, never on every poll. How many went out is kept in `last_error_code` as `bound_sent:<n>`.
BOUND_SCHEDULE = (60, 180, 420, 900)
#: An unseen card-binding write is reconciled for at most this long (from when it was recorded), or
#: until the attempts cap; then the purchase fails. Such a write moves no money, so failing is safe,
#: and without the bound a row whose reads keep failing would never end (the sweep skips it).
RECONCILE_LIMIT_SECONDS = 1800
#: A purchase whose card page never opened: the rail never answered the binding requests it was sent.
BINDING_NOT_STARTED = "binding_not_started"
#: The consent gate is on and a locked purchase has no approval consent: it ends before any token is asked for.
APPROVAL_CONSENT_MISSING = "approval_consent_missing"
#: Seconds until the next poll, by situation.
POLL_BINDING = 20
POLL_RETRY = 60
POLL_PARKED = 600
#: How long a checkout-path purchase waits for the buyer's shipping address / email (asked for by AgenPas when
#: the agent did not send it), from its creation; then it ends `expired` / `shipping_address_expired`.
SHIPPING_ADDRESS_SECONDS = 1800
#: How often a waiting purchase is looked at. The gateway's write makes it due at once, so this is a backstop.
POLL_SHIPPING_ADDRESS = 60
SHIPPING_ADDRESS_REQUIRED = a2a_shipping_address.SHIPPING_ADDRESS_REQUIRED
SHIPPING_ADDRESS_EXPIRED = a2a_shipping_address.SHIPPING_ADDRESS_EXPIRED
SHIPPING_ADDRESS_NOT_COLLECTED = a2a_shipping_address.SHIPPING_ADDRESS_NOT_COLLECTED
#: The buyer's card choice before the token (AGENPAS_CARD_PICKER_ENABLED, `_await_card_choice`): how long a locked
#: purchase waits for the buyer to confirm a card on the AgenPas page, from when it starts waiting; then the sweep ends
#: it `expired` / `buyer_action_expired`. Nothing was minted, so ending it is safe.
CARD_CHOICE_SECONDS = 1800
#: How often a waiting purchase re-reads the buyer's cards (a card added or removed meanwhile). The gateway's write
#: makes it due at once, so this is a backstop, not the buyer's latency.
POLL_CARD_CHOICE = 120
CARD_CHOICE_REQUIRED = ledger.CARD_CHOICE_REQUIRED
#: The park code while the card choice runs but the row was read without its columns (a deferred heal of migration
#: 300): nothing is minted (it would be minted without the buyer's confirmation); the next tick after the heal goes on.
CARD_CHOICE_SCHEMA_INCOMPLETE = "card_choice_schema_incomplete"

ADD_METHOD = ("payment.method-add", "submit")
BOUND = ("payment.method-add-required-card", "bound")
VIEW_METHODS = ("payment.method-view", "submit")
#: The card-binding writes: no money moves, so an unseen outcome may be resolved by reading and retrying.
_CARD_BINDING_WRITES = {f"{c}#{a}" for c, a in (ADD_METHOD, BOUND)}
_LIST_ALL = "ACTIVE,PENDING,DISABLED,FAILED,EXPIRED"
_DEAD_METHOD_STATUSES = {"FAILED", "DISABLED", "EXPIRED"}

TOKEN_SETUP = ("payment.token-setup", "submit")
#: Visa uses DAVV. The provider CONFIRMED Mastercard Agent Pay DTVC for third-party card forms on 2026-12-19.
DYNAMIC_DATA_TYPE = "DAVV"
SELECT_METHOD = ("payment.method-list", "select-method")
MC_PAID = a2a_rail.MC_PAID
MC_TOKEN_CURRENCIES = a2a_rail.MC_TOKEN_CURRENCIES
MC_FETCH = "checkout.relay#mc-fetch"
MC_AWAIT = "mc_await"
FORM_MARKERS = {"visa": "DAVV", "mastercard": "DTVC"}


def _mc_refusal(result: Any) -> Optional[str]:
    code = getattr(result, "error_code", None)
    if a2a_rail.mc_enabled() and result.kind == "error_card" and code in (
            "mc_invalid_payment_method", "mc_dtvc_charge_refused"):
        return code
    return None


def _refusal_beside_checkout(result: Any) -> bool:
    """A Mastercard refusal in the same answer as a checkout card: held, never failed (a2a_rail.parse_response)."""
    return getattr(result, "error_code", None) == a2a_rail.MC_REFUSAL_BESIDE_CHECKOUT


VISA_PAID = ("payment.visa-action-required", "paid")
SCHEME_PAID = ("payment.action-required", "paid")
AWAIT_POLL = ("payment.await", "poll")
#: Each approval component names the variant, URL field and action that signals completion.
#: The provider STATED on 2026-12-19 that the Mastercard link lasts 900 s. Within that window the buyer
#: must click Continue by ~570 s from token creation and then has 300 s for the Mastercard step.
_APPROVAL_PAGES: Dict[str, Tuple[str, str, Tuple[str, str]]] = {
    "payment.mc-action-required": ("mastercard", "authenticationUrl", MC_PAID),
    "payment.visa-action-required": ("visa", "paymentUrl", VISA_PAID),
    "payment.action-required": ("scheme", "checkoutUrl", SCHEME_PAID),
}


def _approval_pages():
    return {k: v for k, v in _APPROVAL_PAGES.items() if k != MC_PAID[0] or a2a_rail.mc_enabled()}


_PAID_BY_VARIANT = {variant: paid for variant, _, paid in _APPROVAL_PAGES.values()}
#: Brands (the rail's `payment_brand`) whose token is minted in the payer's own name and contact.
_PAYER_NAMED_BRANDS = frozenset({"unionpay"})
#: MC_AWAIT preserves the requested marker and permits a single post-ACTIVE fetch.
_AWAIT = "await"
#: Polling after a relayed `paid` whose answer was never read (not Mastercard). Kept until the token arrives:
#: a status-only ACTIVE then holds the purchase for a human instead of failing it.
AWAIT_UNSEEN = "await_unseen"
#: The token writes: they mint a token and move no money, so an unseen outcome may be resolved by
#: starting the token step over (`_reconcile`).
_TOKEN_WRITES = {f"{c}#{a}" for c, a in (TOKEN_SETUP, SELECT_METHOD, VISA_PAID, SCHEME_PAID, MC_PAID)}
#: The token writes that may MINT (an unseen one is not retried: there is no void).
_TOKEN_REQUEST_WRITES = {f"{c}#{a}" for c, a in (TOKEN_SETUP, SELECT_METHOD)}
#: Keep the 900 s default for Visa and Mastercard. Mastercard has no expiresIn field yet.
APPROVAL_PAGE_SECONDS = 900
#: Mastercard: the buyer must click Continue by ~570 s after the token is created, then has 300 s for the Mastercard
#: step (the provider, 2026-12-19). A link offered later than that only fails for the buyer. So the link is offered
#: until this many seconds after the page went out (`state_entered_at`, just after the token was created): 30 s short
#: of 570 for the request's own time and a click on a page already open. The purchase itself still waits the full
#: page lifetime, for a buyer who clicked in time.
MC_CONTINUE_SECONDS = 540
#: When (seconds after the page went out) the worker tells the rail the buyer may be done. Kept in
#: `last_error_code` as `paid_sent:<n>:<variant>`, with the variant the page was.
APPROVAL_SCHEDULE = (30, 90, 240, 600)
POLL_APPROVAL = 15
#: THE TOKEN STEP'S OWN DIAL, default OFF, separate from the worker's. The rail offers no action that
#: voids a token, so a token minted for a purchase that then ends (expired, failed, refused) stays live
#: on the rail until it lapses. Bound to its order and its amount it cannot be charged elsewhere, but it
#: is an orphan, and "no orphans" is a design invariant. Arm this only once a void step exists. With it
#: off, an armed worker binds cards and parks every locked purchase (`token_step_disabled`). IN PRODUCTION
#: THE DIAL ALONE IS NOT ENOUGH: the step is refused in code unless the checkout relay's dial
#: (A2A_RAIL_CHECKOUT_STEP_ENABLED) is on too (`token_step_enabled`, a2a_rail rule 6), and purchases park as
#: `token_step_refused_production`.
A2A_RAIL_TOKEN_STEP_ENABLED_ENV = "A2A_RAIL_TOKEN_STEP_ENABLED"
#: The rail's measured currency (a2a_rail.TOKEN_CURRENCIES). The token and ceiling steps take the currencies of
#: the markets switched on (a2a_markets.enabled_currencies, read per call: this set by default); the router
#: refuses the others at create, and these steps refuse them again.
TOKEN_CURRENCIES = a2a_rail.TOKEN_CURRENCIES

#: The code an approved purchase ends with while no pay step exists (the order protocol's).
PAY_STEP_UNAVAILABLE = "pay_step_unavailable"

PARKED_STATES = frozenset({"paying"})
#: Claims of an `opened` purchase before it fails. The ledger's claim (db/a2a_rail_ledger._CLAIM_SQL) does not
#: count a claim of a row waiting on the buyer: `needs_payment_method` / `awaiting_authorization`, the card
#: choice's park, and the shipping-address park while its deadline is set and still ahead (the deadline, not
#: this cap, ends that wait). `paying` is never capped (money may be moving; only the rail's answer ends it).
MAX_OPENED_ATTEMPTS = 20
#: What that many claims took at the least, a tick at a time. The fast steps make them sooner (a2a_rail_pace.retry): with those
#: on, a purchase ends for its claims only once it is this old too, so that a provider in trouble has the time it always had.
OPENED_ATTEMPTS_SECONDS = 800
#: Requeue a claim only after this long: longer than the job's 300 s run deadline.
STALE_LEASE_SECONDS = 600


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _later(seconds: float) -> datetime:
    return _now() + timedelta(seconds=seconds)


def _tried_out(row: Mapping[str, Any]) -> bool:
    """Claimed more often than MAX_OPENED_ATTEMPTS (and long enough ago: OPENED_ATTEMPTS_SECONDS)."""
    if int(row.get("attempts") or 0) <= MAX_OPENED_ATTEMPTS:
        return False
    created = _aware(row.get("created_at"))
    return not pace.enabled() or created is None or (_now() - created).total_seconds() >= OPENED_ATTEMPTS_SECONDS


def _action(pair: Tuple[str, str]) -> str:
    return f"{pair[0]}#{pair[1]}"


def _code(prefix: str, result: Any) -> str:
    """A ledger error code (`^[a-z0-9_:.-]{1,64}$`) naming the KIND of answer. Not the rail's own error
    vocabulary: `last_error_code` is shown to agents."""
    kind = getattr(result, "kind", "unknown")
    detail = getattr(result, "http_status", None) or ""
    return f"{prefix}:{kind}:{detail}".lower().replace(" ", "")[:64].rstrip(":")


#: Why the provider says FAILED, in its own word (its documentation, 2026-12-24): `upstream.code` of a card in the list,
#: `failureCode` on the token-result and await cards. For the log only, never stored: `last_error_code` is shown to agents (`_code`).
_FAILURE_WORD = re.compile(r"[A-Z_]{1,64}\Z")


def _failure_word(data: Any) -> str:
    """That word; `none` when it gave none; `other` for anything of another shape, which is never written out."""
    data = data if isinstance(data, Mapping) else {}
    word = data.get("failureCode")
    if word is None:
        word = data.get("upstream")
        if isinstance(word, Mapping):
            word = word.get("code")
    if word is None:
        return "none"
    return word if isinstance(word, str) and _FAILURE_WORD.match(word) else "other"


def _log_failed(s: "_Step", page: str, data: Any) -> None:
    """`page`: the hosted page this was about (`card`, `card_mastercard`, `approval`, `approval_mastercard`), or `none`."""
    logger.warning("a2a_rail_worker: the provider said FAILED purchase=%s page=%s code=%s", s.id, page, _failure_word(data))


def _log_card_state(row: Mapping[str, Any], source: str, status: Any) -> None:
    """While a card page is open: what one read says of this purchase's card, and the whole seconds since that page went out
    (a second page counts from its own start). It shows where a buyer is stuck, and how late a card comes in. `source`: the card
    `list`, or the answer to `bound`. Nothing of the card, not its id either; a word that is not a plain status is not shown."""
    if row.get("buyer_action_kind") != "card_binding" or not row.get("buyer_action_url"):
        return
    entered = _aware(row.get("state_entered_at"))
    word = "not_in_the_list" if status is None else status if re.fullmatch(r"[A-Z_]{1,32}", str(status)) else "other"
    logger.warning("a2a_rail_worker: card page open purchase=%s source=%s card=%s seconds=%s", row.get("id"), source, word,
                   int((_now() - entered).total_seconds()) if entered else "-")


def _aware(value: Any) -> Optional[datetime]:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def mc_link_cutoff(row: Mapping[str, Any]) -> Optional[datetime]:
    """When a Mastercard approval link stops being offered, if that is before the page's own deadline; else None.
    Pure: the purchase view applies it, and nothing else changes (the sweep still ends the row at the deadline)."""
    if str(row.get("state") or "") != "awaiting_authorization" or _paid_state(row)[1] not in ("mastercard", MC_AWAIT):
        return None
    entered = _aware(row.get("state_entered_at"))
    if entered is None:
        return None
    cutoff = entered + timedelta(seconds=MC_CONTINUE_SECONDS)
    expires = _aware(row.get("buyer_action_expires_at"))
    return cutoff if expires is None or cutoff < expires else None


def _bound_count(row: Mapping[str, Any]) -> int:
    """`bound_sent:<n>` or `bound_sent:<n>:<a later reason>` -> n."""
    code = str(row.get("last_error_code") or "")
    if code.startswith("bound_sent:"):
        try:
            return int(code.split(":")[1])
        except (ValueError, IndexError):
            return 0
    return 0


def _paid_state(row: Mapping[str, Any]) -> Tuple[int, Optional[str]]:
    """`paid_sent:<n>:<variant>` (or with a later reason after it) -> (n, variant). (0, None) when the
    code is not the approval schedule's, or names a variant this module does not know."""
    parts = str(row.get("last_error_code") or "").split(":")
    if len(parts) < 3 or parts[0] != "paid_sent":
        return 0, None
    try:
        sent = int(parts[1])
    except ValueError:
        return 0, None
    # A pause must not erase the recorded schedule on a release or crash. Gate sends in _authorizing.
    variant = parts[2] if parts[2] in _PAID_BY_VARIANT or parts[2] in (_AWAIT, MC_AWAIT, AWAIT_UNSEEN) else None
    return sent, variant


def _card_consent_code(sends: int) -> str:
    """The wait's park code with its count (ledger.card_consent_sends is its one parser)."""
    return f"{ledger.CARD_CONSENT_REQUIRED}:{sends}" if sends else ledger.CARD_CONSENT_REQUIRED


def _schedule_prefix(row: Mapping[str, Any]) -> str:
    """The schedule a code carries (`bound_sent:<n>` or `paid_sent:<n>:<variant>`), or ''."""
    if ledger.card_consent_waits(row):
        sends = ledger.card_consent_sends(row.get("last_error_code"))
        return "" if sends is None else _card_consent_code(sends)
    if _bound_count(row) or _agentpay_binding(row) or _try_mark(row):
        return _bound_code(row, _bound_count(row))
    sent, variant = _paid_state(row)
    return f"paid_sent:{sent}:{variant}" if variant else ""


def _token_active(row: Mapping[str, Any]) -> bool:
    return str(row.get("last_error_code") or "").split(":")[-1] == "token_active"


def _sticky(row: Mapping[str, Any]) -> bool:
    """A marker no later write may replace: money seen (parked for good), the token ACTIVE, or a VIC order,
    a checkout or a card request held for a human (`_vic_held`, `_checkout_held`, HELD_WAIT)."""
    return (
        "money_result_seen" in str(row.get("last_error_code") or "") or _token_active(row) or _vic_held(row)
        or _checkout_held(row) or str(row.get("last_error_code") or "").endswith(HELD_WAIT)
    )


class _Step:
    """One claimed purchase, its client and its conversations."""

    def __init__(self, client: Any, row: Mapping[str, Any], worker: str, vic: Optional[Any] = None):
        self.client, self.row, self.worker = client, row, worker
        #: The VIC order client (vic_order.VicOrderClient), or None: the VIC order step is off.
        self.vic = vic
        self.id = str(row["id"])
        self.context = client.context_for(str(row["member_id"]), self.id)
        # Card-list reads go in a conversation of their own, so a read never lands in the middle of
        # the binding conversation (add -> page -> bound) and changes what that conversation expects.
        self.read_context = client.context_for(str(row["member_id"]), f"{self.id}_r")
        # The token conversation (token-setup -> picker -> approval page -> paid -> result) is its own
        # too: the provider's payment session, separate from the binding and from any order session.
        self.pay_context = client.context_for(str(row["member_id"]), f"{self.id}_p")
        # The checkout conversation (setup -> confirm -> await) and the lookup's: their own as well. A
        # repeated confirm in one conversation answers with the same task (measured), and a lookup is
        # asked in another conversation (the provider's guidance).
        self.checkout_context = client.context_for(str(row["member_id"]), f"{self.id}_c")
        self.lookup_context = client.context_for(str(row["member_id"]), f"{self.id}_l")
        #: The step touched a limit purchase (claimed as one, or chosen as one in this step): `step` settles it after.
        self.limit = False
        #: A credential was drawn for it in this step.
        self.drawn = False
        self.claimed_state = str(row.get("state") or "")

    async def relay(self, pair: Tuple[str, str], setup: Any):
        """Send `pair` (`paid` or the await poll) through the transport's checkout relay: when the answer
        is this purchase's ACTIVE token, the transport sets the checkout up with it in the same call."""
        if guest_cart.required(self.row):
            setup = replace(setup, cart_request=guest_cart.CartRequest(
                self.id, self.worker, self.row["product_key"], self.row["merchant_domain"], setup.checkout_url))
        relay = await self.client.relay_token_to_checkout(
            member_id=str(self.row["member_id"]), context_id=self.pay_context, component=pair[0], action=pair[1],
            payload={}, expected_token_id=str(self.row.get("payment_token_id") or ""),
            checkout_context_id=self.checkout_context, setup=setup,
            **({"expected_marker": "DTVC"} if _paid_state(self.row)[1] in ("mastercard", MC_AWAIT) else {}),
        )
        for answer in (relay.token, relay.checkout):
            if answer is not None:
                pace.noted(answer)
        return relay

    async def send(
        self, pair: Tuple[str, str], payload: Optional[Mapping[str, Any]] = None, *, context: Optional[str] = None
    ):
        return pace.noted(await self.client.send_action(
            member_id=str(self.row["member_id"]), context_id=context or self.context,
            component=pair[0], action=pair[1], payload=dict(payload or {}),
            **({"mastercard": False} if a2a_rail.mc_enabled() and not self._may_pay_with_mastercard() else {}),
        ))

    def _may_pay_with_mastercard(self) -> bool:
        """Whether a Mastercard refusal may be read from an answer now (a2a_rail.parse_response). From the approval
        page on the row names the page's variant; once in `paying`, the card the token was minted on (unknown: may be
        one, so it reads as it always has). Before that nothing is charged, so nothing is a charge refusal."""
        variant = _paid_state(self.row)[1]
        if variant is not None:
            return variant in ("mastercard", MC_AWAIT)
        network = str(self.row.get("card_network") or "").strip().lower()
        return self.row.get("state") == "paying" and not self.limit and network != "visa"

    async def release(self, seconds: float, code: Optional[str] = None, *, held_status_url: Optional[str] = None) -> bool:
        # A schedule's count (`bound` or `paid`) rides in last_error_code; a later reason is appended to
        # it, never written over it, or one failed read would reset the schedule to its first slot.
        prefix = _schedule_prefix(self.row)
        if code is not None and prefix and not code.startswith(("bound_sent:", "paid_sent:")):
            code = f"{prefix}:{code}"[:64].rstrip(":")
        return await seller_proof.release_claim(
            self.id, self.worker, next_poll_at=_later(seconds), last_error_code=code,
            held_status_url=held_status_url) is not None

    async def methods(self) -> Tuple[Optional[List[Dict[str, Any]]], Any]:
        """The buyer's cards on the rail (a read), or (None, result) when the read failed."""
        result = pace.noted(await self.client.send_action(
            member_id=str(self.row["member_id"]), context_id=self.read_context,
            component=VIEW_METHODS[0], action=VIEW_METHODS[1], payload={"list_statuses": _LIST_ALL},
        ))
        card = result.card("payment.method-list") if result.ok else None
        methods = card.data.get("methods") if card is not None else None
        if not isinstance(methods, list):
            return None, result
        return [m for m in methods if isinstance(m, dict)], result


#: B7 (the provider's answer, 2026-12-22). The shared card page saves a Mastercard as a regular (gateway) card: its token needs no buyer
#: approval and carries no DTVC, so it can never pay here. Only a card added on the Agent Pay page can, and only that card's
#: row says `card_program` "agentpay" (a regular Mastercard's row has no such field). The Agent Pay binding request names
#: the brand and nothing else: no email (the sandbox rehearsal's, answered like the card page's). Adding the same card
#: there replaces its row, under a new id (the provider's answer; not yet tried). With the Mastercard flag off none of this applies.
AGENTPAY_BINDING: Dict[str, str] = {"brand": "mastercard_agentpay"}


def _regular_mastercard(method: Mapping[str, Any]) -> bool:
    """With the Mastercard flag on, a Mastercard not added on the Agent Pay page: never offered, chosen or minted on."""
    program = method.get("card_program")
    return (a2a_rail.mc_enabled() and _method_brand(method) == "mastercard"
            and not (isinstance(program, str) and program.strip().lower() == "agentpay"))


def _agentpay_binding(row: Mapping[str, Any]) -> bool:
    """The page the row waits on is the Agent Pay one: `bound_sent:<n>:agentpay[:<a later reason>]` (B7)."""
    return str(row.get("last_error_code") or "").split(":")[::2][:2] == ["bound_sent", "agentpay"]


def page_network(row: Mapping[str, Any]) -> Optional[str]:
    """The one kind of card the partner's page on the row takes, or None for its ordinary page: the buyer page says it."""
    return "mastercard" if _agentpay_binding(row) else None


#: How many more card pages a purchase opens after one ended FAILED (the card was not added: the buyer skipped the passkey,
#: say). The provider's guide asks for exactly that: add the card again. Counted on the row, all its pages together; past it
#: the purchase ends as it always did (`card_binding_failed`).
CARD_PAGE_RETRIES = 2
#: The switch, off by default. Off: no page is opened over a FAILED one, and a purchase already on its second or third page
#: goes on with that page (its count stays on the row).
CARD_RETRY_ENABLED_ENV = "A2A_RAIL_CARD_RETRY_ENABLED"


def card_retry_enabled() -> bool:
    return (os.getenv(CARD_RETRY_ENABLED_ENV) or "").strip().lower() in ("1", "true", "yes", "on")


def _try_mark(row: Mapping[str, Any]) -> str:
    """The tries' mark, in its own place: `bound_sent:<n>[:agentpay]:<mark>[:<a later reason>]`. `retry<k>`: the row's page is
    the k-th opened over a FAILED one. `ask<k>`: the k-th was asked for, and the row's page is still an earlier one.
    `asked<k>`: the buyer asks for another page than the row's, after k of those tries (a2a_card_page_again).
    `again<k>`: the page was opened over a card that WAS added and cannot pay (B7), after k of those tries (0: none)."""
    parts = str(row.get("last_error_code") or "").split(":")
    mark = parts[3:4] if _agentpay_binding(row) else parts[2:3]
    return mark[0] if parts[0] == "bound_sent" and mark and re.fullmatch(r"(?:retry|ask)[1-9]|(?:again|asked)[0-9]", mark[0]) else ""


def _card_retries(row: Mapping[str, Any]) -> int:
    """How many pages were asked for over a FAILED one, opened or not: what CARD_PAGE_RETRIES bounds."""
    return int((_try_mark(row) or "0")[-1])


def _card_page_is_retry(row: Mapping[str, Any]) -> bool:
    """The page on the row was opened over a FAILED one."""
    return _try_mark(row).startswith("retry")


def card_page_asked(row: Mapping[str, Any]) -> bool:
    """The buyer asks for another page than the one on the row: they say that their card was not added there."""
    return _try_mark(row).startswith("asked")


def card_page_asked_code(row: Mapping[str, Any]) -> str:
    """The row's code with that said (a2a_card_page_again writes it): the schedule's count and the page's kind stay. The mark
    begins like the worker's own `ask<k>`, so everything that leaves out a page that is over for the buyer (the purchase events)
    leaves this one out too."""
    return f"bound_sent:{_bound_count(row)}" + _page_marks(_agentpay_binding(row), f"asked{_card_retries(row)}")


def _page_marks(agentpay: bool, try_mark: str) -> str:
    """What the schedule's code says of the page the row waits on, kept for as long as it waits."""
    return (":agentpay" if agentpay else "") + (f":{try_mark}" if try_mark else "")


def _bound_code(row: Mapping[str, Any], count: int) -> str:
    """The `bound` schedule's code at `count`, with the marks of the page the row waits on."""
    return f"bound_sent:{count}" + _page_marks(_agentpay_binding(row), _try_mark(row))


def _agentpay_can_pay(row: Mapping[str, Any]) -> bool:
    """An Agent Pay card could pay this purchase (`_start_token`'s Mastercard rules). Else nobody is asked to add one."""
    return str(row.get("currency") or "").upper() in MC_TOKEN_CURRENCIES and a2a_rail.checkout_step_enabled()


def _needs_agentpay_card(row: Mapping[str, Any], methods: List[Dict[str, Any]]) -> bool:
    """The buyer has an ACTIVE regular Mastercard (asked only when no ACTIVE card can pay): they pay by Mastercard, so the
    card is added again on the Agent Pay page, not on the shared one, which would save it as a regular card again. The same
    for a buyer who SAID they pay by Mastercard, whatever they have saved: the shared page would have them add it twice.
    Not for a buyer who said they pay another way: they are asked for that card."""
    stated = row.get("stated_payment_method")
    if payment_programs.other_network(stated, "mastercard"):
        return False
    if stated == payment_programs.MASTERCARD and a2a_rail.mc_enabled():
        return _agentpay_can_pay(row)
    return _agentpay_can_pay(row) and any(m.get("status") == "ACTIVE" and _regular_mastercard(m) for m in methods)


#: What a purchase whose stated Mastercard has no card page here ends with: nothing asked for, minted or charged.
MC_PAGE_OFF = "mc_checkout_disabled"


def _no_page_for_the_stated_card(row: Mapping[str, Any]) -> bool:
    """The buyer said Mastercard, and its own card page cannot open here: this worker's Mastercard setting or checkout step is
    off, or not in the purchase's currency. The kind is offered by another process, from its own settings (the buyer page's
    read, the create door), so one of them can be off here alone. Never the ordinary page instead: it saves the card as one
    that cannot pay."""
    return (row.get("stated_payment_method") == payment_programs.MASTERCARD
            and not (a2a_rail.mc_enabled() and _agentpay_can_pay(row)))


def _active_method(methods: List[Dict[str, Any]], stated: Optional[str]) -> Optional[str]:
    """The most recently added ACTIVE card's id (the buyer's latest card) that can pay, or None. A buyer who `stated` how
    they pay gets no saved card of another kind picked for them: with none of the kind they named, they add it."""
    active = [m for m in methods if m.get("status") == "ACTIVE" and isinstance(m.get("id"), str) and m["id"]
              and not _regular_mastercard(m) and not payment_programs.other_network(stated, m.get("payment_brand"))]
    if not active:
        return None
    active.sort(key=lambda m: _created_at(m.get("created_at")), reverse=True)
    return active[0]["id"]


def _created_at(value: Any) -> datetime:
    """A card's creation time as an instant (offsets honoured); unreadable sorts oldest."""
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _method(methods: List[Dict[str, Any]], method_id: Optional[str]) -> Optional[Dict[str, Any]]:
    return next((m for m in methods if method_id and m.get("id") == method_id), None)


def _card_options(methods: List[Dict[str, Any]], stated: Optional[str] = None, currency: Optional[str] = None) -> List[Dict[str, Any]]:
    """The buyer's ACTIVE cards as the choice offers them, newest first (the order `_active_method` reads), at most
    ledger.CARD_OPTIONS_MAX: the rail id and the three display attributes. A card whose id the ledger would refuse
    (never a card number) is left out, never stored; so is one that would end the purchase for not being the kind of card
    `stated` (payment_programs.wrong_card)."""
    active = [m for m in methods if m.get("status") == "ACTIVE" and isinstance(m.get("id"), str) and m["id"]
              and not _regular_mastercard(m)
              and not payment_programs.wrong_card(RUN_CONDITION_RAIL, stated, m.get("payment_brand"), currency)]
    active.sort(key=lambda m: _created_at(m.get("created_at")), reverse=True)
    out: List[Dict[str, Any]] = []
    seen = set()
    for m in active:
        if m["id"] in seen:
            continue  # the rail listed one card twice: offered once (the newest entry), never a list the ledger refuses
        seen.add(m["id"])
        option = {"id": m["id"], "network": m.get("payment_brand"), "last4": m.get("last4"),
                  "added_at": m.get("created_at")}
        try:
            ledger.card_options_text([option])
        except ValueError:
            continue
        out.append(option)
        if len(out) == ledger.CARD_OPTIONS_MAX:
            break
    return out


def _card_choice_ready(row: Mapping[str, Any]) -> bool:
    """The row was read with the card-choice columns (migration 300)."""
    return "card_options" in row and "card_confirmed_at" in row


#: The switch, off by default, read by the worker alone: a buyer with no card approves the purchase while adding one. It decides
#: where a NEW purchase goes; one that is on its way goes on by what its row says.
FIRST_CARD_APPROVAL_ENABLED_ENV = "AGENPAS_APPROVE_WITH_FIRST_CARD_ENABLED"


def _approves_with_first_card(s: _Step) -> bool:
    """A buyer with no card that can pay goes to the card choice like one who has some: the price is locked FIRST, so the page
    shows the address and the most they pay, and "Agree and approve" there is an approval of both, with the card they add
    next. Every rule of the choice holds as it is (its terms, its deadline, the change of the address, the new card that is
    then the confirmed one). Only where that price is ours to lock (the checkout path) and the checkout could be sent.
    Not while the browser is remembered: that offer is on the card step, which this leaves out."""
    return ((os.getenv(FIRST_CARD_APPROVAL_ENABLED_ENV) or "").strip().lower() in ("1", "true", "yes", "on")
            and ledger.card_picker_active() and _card_choice_ready(s.row) and not ledger.browser_memory_enabled()
            and a2a_rail.checkout_step_enabled() and token_step_enabled() and not _vic_on(s)
            and checkout_ship_to(s.row) is not None)


def _new_card_mode(row: Mapping[str, Any]) -> bool:
    """The buyer asked for a new card from the card choice (migration 301) and none is confirmed yet: the binding waits
    for THAT card (never another ACTIVE one), and it becomes the confirmed card once bound."""
    return (
        ledger.card_picker_active() and row.get("card_new_requested_at") is not None
        and row.get("card_confirmed_at") is None
    )


async def _confirm_new_card(s: _Step) -> bool:
    """Before a binding moves back to `quoting`: in new-card mode, take the bound card as the buyer's confirmed card.
    False when that write lost its race (the step must not move the row)."""
    if not _new_card_mode(s.row):
        return True
    method_id = str(s.row.get("payment_method_id") or "")
    return bool(method_id) and await ledger.confirm_new_card_as_holder(s.id, s.worker, method_id=method_id) is not None


def _needs_card_choice(row: Mapping[str, Any]) -> bool:
    """The token may not be asked for yet: the card choice runs (its dial and the consent gate) and the buyer has not
    confirmed the card. A row read WITHOUT the columns counts as unconfirmed: fail closed (`_await_card_choice` parks)."""
    return ledger.card_picker_active() and (not _card_choice_ready(row) or row.get("card_confirmed_at") is None)


async def _await_card_choice(s: _Step) -> str:
    """The order is locked and nothing is minted: wait for the buyer to confirm a card on the AgenPas page. Reads the
    buyer's cards (a read), offers the ACTIVE ones and names the default (the card the row names if still ACTIVE, else
    the newest), then parks; the gateway's confirmation makes the row due at once. No card left: nothing can be minted.
    After the buyer went back from a new card (ledger, BACK TO THE SAVED CARDS) the default is one of the cards of before:
    one added since is offered, never named, so it pays only when the buyer picks it.
    A row read without the card-choice columns (a deferred heal) is parked unread: never minted unconfirmed."""
    if not _card_choice_ready(s.row):
        logger.error("a2a_rail_worker: card choice columns missing purchase=%s; parked", s.id)
        await s.release(POLL_PARKED, CARD_CHOICE_SCHEMA_INCOMPLETE)
        return "parked"
    if s.row.get("card_new_requested_at") is not None:
        # The buyer chose "Add a new card": leave the wait for the rail's card page (nothing is minted; the binding comes
        # back to `quoting`, which locks the order again and asks for the token on the new card).
        if not s.row.get("buyer_email"):
            return await _token_failed(s, "quoting", "buyer_email_required")
        # On the page a stated Mastercard can pay from (no saved card is asked: they chose a new one).
        return await _start_binding(s, from_state="quoting", agentpay=_needs_agentpay_card(s.row, []))
    methods, read = await s.methods()
    if methods is None:
        return await _read_failed(s, read, "cards_read")
    options = _card_options(methods, s.row.get("stated_payment_method"), s.row.get("currency"))
    count = ledger.went_back(s.row.get("card_options"))
    if not options and s.row.get("payment_method_id") is None:
        # No card yet (`_approves_with_first_card`; a purchase is here without one in no other way): the page offers to add one.
        parked = await ledger.park_for_card_choice_as_holder(
            s.id, s.worker, options=[], default_method_id=None, first_card=True,
            expires_at=_later(CARD_CHOICE_SECONDS), next_poll_at=_later(POLL_CARD_CHOICE))
        return CARD_CHOICE_REQUIRED if parked is not None else "lost"
    if not options and count and s.row.get("buyer_email"):
        # They went back, and every saved card is gone since: the page to add one again, as for a buyer who has none. The
        # purchase does not end for pressing that link; the page ends with the time the purchase had.
        return await _start_binding(s, from_state="quoting", agentpay=_needs_agentpay_card(s.row, methods))
    if not options and _card_options(methods):
        # The only card they have, added just now perhaps, is not the kind they said and nothing here takes it.
        return await _token_failed(s, "quoting", "card_not_usable_here")
    if not options:
        return await _token_failed(s, "quoting", "token_method_unavailable")
    ids = [o["id"] for o in options]
    current = s.row.get("payment_method_id")
    earlier = {o["id"] for o in ledger.cards_before(s.row.get("card_options"))} if count else set(ids)
    own = [i for i in ids if i in earlier]
    default = current if current in own else own[0] if own else None
    parked = await ledger.park_for_card_choice_as_holder(
        s.id, s.worker, options=options, default_method_id=default,
        expires_at=_later(CARD_CHOICE_SECONDS), next_poll_at=_later(POLL_CARD_CHOICE),
        went_back=count, late=[i for i in ids if i not in earlier])
    # A confirmation cannot land while this worker holds the row (the confirmation requires an unheld row); the park's
    # own CASE keeps one that somehow did.
    return CARD_CHOICE_REQUIRED if parked is not None else "lost"


# ── the steps ────────────────────────────────────────────────────────────────────────────────


async def _read_failed(s: _Step, read: Any, prefix: str) -> str:
    """A card read that did not give a card list. A money-result answer parks for good, like on any
    write: it means a money flow ran in a conversation this client touched. Anything else retries."""
    if getattr(read, "kind", None) == "money_result":
        logger.error("a2a_rail_worker: money-result card on a card read purchase=%s; parked for a human", s.id)
        return await _park_money_result(s)
    await s.release(pace.retry(s.id, POLL_RETRY, read), _code(prefix, read))
    return "rail_read_failed"


def _page_open_for(row: Mapping[str, Any]) -> float:
    """The seconds a buyer has had the page of the purchase's state."""
    entered = _aware(row.get("state_entered_at"))
    return (_now() - entered).total_seconds() if entered else float("inf")


def _open_page_wait(row: Mapping[str, Any], slow: int) -> float:
    """Seconds until the next look at a purchase whose buyer is on a page (a2a_rail_pace.page_open)."""
    return pace.page_open(str(row["id"]), _page_open_for(row), slow)


#: When a purchase that just ENTERED a live state is next due: at once for a step the worker takes
#: itself, the buyer state's own poll for a page the buyer is on.
_DUE_AFTER_ENTERING = {"needs_payment_method": POLL_BINDING, "quoting": 0, "awaiting_authorization": POLL_APPROVAL}


async def _verdict_item(s: _Step, host: str) -> Optional[str]:
    """The purchase's item as `verdicts.item_ref` names it, from its live evidence (page and variant). None when
    there is none: an item signal is then not recorded."""
    from db import agenpaz_store_verdicts as verdicts
    from db.database import database

    row = await database.fetch_one(
        "SELECT handle, variant_id FROM a2a_shopify_link_evidence WHERE purchase_id = :id", {"id": s.id})
    return verdicts.item_ref(host, row["handle"], row["variant_id"]) if row else None


async def _store_verdict(s: _Step, negative: Optional[str] = None) -> None:
    """A dynamic (AgenPaz) purchase's store verdict from its checkout: a positive when it completed, else the
    store's own reason (db/agenpaz_store_verdicts.STORE_REASONS). Never raises; legacy rows record nothing."""
    if s.row.get("agenpaz_seller_id") is None:
        return
    from db import agenpaz_store_verdicts as verdicts

    host = str(s.row.get("merchant_domain") or "")
    # The purchase's market: the US for USD (every purchase before live_link.ANY_ITEM), else the one its currency names.
    market = a2a_markets.market_for_currency(s.row.get("currency"))
    if market is None:
        # No market its currency names: nothing is recorded (never another market's verdict).
        logger.warning("a2a_rail_worker: store verdict not recorded purchase=%s: no market", s.id)
        return
    try:
        if negative is None:
            await verdicts.record_positive(host, market, source="checkout")
        else:
            # An item's own signal (verdicts.PRODUCT_REASONS) counts for this purchase's item only, named as the
            # web names it (verdicts.item_ref: the page and variant the purchase's live evidence bound).
            # A store-wide reason needs no item (nor its evidence read).
            item = await _verdict_item(s, host) if negative in verdicts.PRODUCT_REASONS else None
            await verdicts.record_negative(host, market, negative, source="checkout", product=item)
    except Exception as exc:  # noqa: BLE001 - a lost verdict never changes the purchase's own outcome
        logger.warning("a2a_rail_worker: store verdict not recorded purchase=%s error_type=%s", s.id, type(exc).__name__)


async def _settled(s: _Step, moved: Optional[Mapping[str, Any]], outcome: str) -> str:
    """`outcome` when the transition happened. A None transition is a lost race only if the row moved
    on; if this worker still holds it (the ledger refused the transition, e.g. its contact was
    purged), give the lease back with a reason instead of sitting on it until the requeue."""
    if moved is not None:
        state = moved.get("state")
        if state == "completed":
            await _store_verdict(s)
        if state not in ledger.TERMINAL_STATES and moved.get("claimed_by") == s.worker:
            # A move to a live state keeps the lease (only a terminal write clears it): give it back,
            # or the row waits out the stale-claim requeue (STALE_LEASE_SECONDS) before its next step.
            # The code the transition wrote stays (no code: COALESCE).
            try:
                await ledger.release_claim(
                    s.id, s.worker,
                    next_poll_at=_later(pace.first_look(s.id, state, _DUE_AFTER_ENTERING.get(state, POLL_RETRY))))
            except Exception as exc:  # noqa: BLE001 - the move committed; never let the crash path see it
                # Raising would reach run_tick's crash release, whose code comes from the row AS CLAIMED and
                # would overwrite the schedule the move just wrote (`bound_sent:4` for a page we must not
                # confirm, `paid_sent:0:<variant>`). Held instead: the stale-claim requeue frees it, code intact.
                logger.warning("a2a_rail_worker: release after a move failed purchase=%s state=%s error_type=%s",
                               s.id, state, type(exc).__name__)
        return outcome
    row = await ledger.get_purchase_internal(s.id)
    if row is not None and row.get("claimed_by") == s.worker and row.get("state") not in ledger.TERMINAL_STATES:
        await s.release(POLL_RETRY, "transition_refused")
        return "transition_refused"
    return "lost"


def _awaits_contact(row: Mapping[str, Any]) -> bool:
    """A purchase whose email or shipping address is incomplete while capture is on: nothing may be sent for it
    (the card binding needs the email, the checkout the address). Capture is THE predicate the door and the
    view read too (a2a_shipping_address.capture_enabled), so the worker waits exactly when the door let the
    purchase open without its contact. The deadline is `_await_contact`'s."""
    return a2a_shipping_address.contact_missing(row) and a2a_shipping_address.capture_enabled()


def _contact_never_coming(row: Mapping[str, Any]) -> bool:
    """A purchase with its email or its shipping address ABSENT while capture is OFF. Only the door with capture
    ON opens such a row (with capture off it requires both parts, routes/agent_commerce_purchases.py), so this
    is a purchase that opened to wait for its contact and a dial was turned off since (parked or not yet seen):
    the gateway's write, the only writer of a contact, now refuses (`shipping_address_not_collected`), so the
    contact can never arrive. ABSENT, not the per-field rule: a row the capture-off door took whole (an address
    without a region, say) goes on exactly as before. (A purged row lacks both parts too, and nothing can go
    on for it either: it ends here as well, with no rail call.)"""
    if a2a_shipping_address.capture_enabled():
        return False
    return not row.get("buyer_email") or row.get("shipping_address") in (None, "", {})


async def _await_contact(s: _Step) -> str:
    """Park the purchase, SENDING NOTHING, until the gateway's write fills its contact
    (db/a2a_rail_ledger.submit_shipping_address), or end it when the deadline has passed."""
    created = _aware(s.row.get("created_at")) or _now()
    deadline = _aware(s.row.get("buyer_action_expires_at")) or created + timedelta(seconds=SHIPPING_ADDRESS_SECONDS)
    if deadline <= _now():
        moved = await ledger.transition_as_holder(
            s.id, s.worker, from_states=["opened"], to_state="expired", last_error_code=SHIPPING_ADDRESS_EXPIRED)
        return await _settled(s, moved, "expired")
    parked = await ledger.park_for_shipping_address_as_holder(
        s.id, s.worker, expires_at=deadline, next_poll_at=_later(POLL_SHIPPING_ADDRESS),
        incomplete_address=a2a_shipping_address.incomplete_address(s.row.get("shipping_address")))
    return SHIPPING_ADDRESS_REQUIRED if parked is not None else "lost"


async def _opened(s: _Step) -> str:
    if _takes_no_purchase():
        # Before anything is asked of the buyer (their address, a card) or of the rail.
        return await _token_failed(s, "opened", APPROVAL_CONSENT_MISSING)
    if a2a_shipping_address.market_off(s.row):
        # Its market was switched off after it opened: no address can be taken for it, and nothing may be sent (no card
        # read, no binding). Ended here, before any new call. A row with a pending write never reaches this (`step`).
        moved = await ledger.transition_as_holder(
            s.id, s.worker, from_states=["opened"], to_state="refused",
            refusal_reason=a2a_shipping_address.SHIPPING_COUNTRY_UNSUPPORTED)
        return await _settled(s, moved, "refused")
    if _awaits_contact(s.row):
        return await _await_contact(s)
    if _contact_never_coming(s.row):
        # Ended here, before any rail call: never carried into a card read or a binding.
        moved = await ledger.transition_as_holder(
            s.id, s.worker, from_states=["opened"], to_state="expired", last_error_code=SHIPPING_ADDRESS_NOT_COLLECTED)
        return await _settled(s, moved, "expired")
    methods, read = await s.methods()
    if methods is None:
        return await _read_failed(s, read, "cards_read")
    method_id = _active_method(methods, s.row.get("stated_payment_method"))
    if method_id:
        moved = await ledger.transition_as_holder(
            s.id, s.worker, from_states=["opened"], to_state="quoting", payment_method_id=method_id)
        return await _settled(s, moved, "method_ready")
    if not s.row.get("buyer_email"):
        # The rail asks for the buyer's email to bind a card; without one there is nothing to send.
        moved = await ledger.transition_as_holder(
            s.id, s.worker, from_states=["opened"], to_state="refused", refusal_reason="buyer_email_required")
        return await _settled(s, moved, "refused")
    if _no_page_for_the_stated_card(s.row):
        # Before the buyer is asked for anything (`_send_binding` has the rule for every page, at any later step).
        return await _token_failed(s, "opened", MC_PAGE_OFF)
    if _approves_with_first_card(s):
        moved = await ledger.transition_as_holder(s.id, s.worker, from_states=["opened"], to_state="quoting")
        return await _settled(s, moved, "first_card")
    if purchase_consent.gate_on():
        # The binding request carries the buyer's email: not before the buyer accepted the card step's terms on the
        # AgenPas page. Only the card read above went out (the rail's own reference for the buyer, no contact).
        moved = await ledger.transition_as_holder(
            s.id, s.worker, from_states=["opened"], to_state="needs_payment_method",
            buyer_action_expires_at=_later(HOSTED_PAGE_SECONDS), last_error_code=ledger.CARD_CONSENT_REQUIRED)
        return await _settled(s, moved, ledger.CARD_CONSENT_REQUIRED)
    return await _start_binding(s, from_state="opened", agentpay=_needs_agentpay_card(s.row, methods))


async def _await_card_consent(s: _Step, methods: List[Dict[str, Any]]) -> str:
    """A purchase that waits for the card step's consent, with no ACTIVE card (read just now): ask the rail for the card
    page once the consent is on record, else wait. The write-ahead itself requires the consent
    (ledger.mark_binding_write_with_consent); nothing here decides it. The gate off: nothing is sent, and the deadline
    ends the purchase. Which page it is, is read from the row as the write-ahead returns it, never as it was claimed: the buyer
    says the kind of card with the consent, which may land in between. A code this module did not write (an older worker's, over the wait's) has lost the count: ONE
    more request, never a fresh three."""
    sends = ledger.card_consent_sends(s.row.get("last_error_code"))
    if sends is None:
        sends = ledger.CARD_CONSENT_MAX_SENDS - 1
    if not purchase_consent.gate_on():
        await s.release(POLL_BINDING)
        return ledger.CARD_CONSENT_REQUIRED
    if sends >= ledger.CARD_CONSENT_MAX_SENDS:
        return await _token_failed(s, "needs_payment_method", BINDING_NOT_STARTED)
    action = _action(ADD_METHOD)
    marked = await ledger.mark_binding_write_with_consent(
        s.id, s.worker, action, sends=sends + 1,
        epoch=purchase_consent.approval_epoch("a2a", "card_binding"))
    if marked is None:
        # No consent yet (or the row moved on: then the claim is gone and the release does nothing).
        await s.release(POLL_BINDING)
        return ledger.CARD_CONSENT_REQUIRED
    s.row = marked
    return await _send_binding(s, action, from_state=None, agentpay=_needs_agentpay_card(marked, methods))


async def _refused_before_approval(s: _Step, action: str) -> Optional[str]:
    """The write-ahead of a request a LOCKED purchase (`quoting`) sends. None when it is recorded and may go out. With the
    consent gate on it goes out only after the buyer accepted the approval's terms, in the same statement; without them the
    purchase ends, no token asked for, unless the acceptance landed meanwhile: then the next poll goes on. With the card
    picker on the consent is always there (the picker's own write requires it). With it off a purchase ends at `opened`
    already (`_takes_no_purchase`); one that was past it when the settings changed ends here: its card step, and what the
    buyer accepted for it, had gone out before."""
    if not purchase_consent.gate_on():
        return None if await ledger.mark_pending_write(s.id, s.worker, action) is not None else "lost"
    marked = await ledger.mark_pending_write_with_approval_consent(
        s.id, s.worker, action, epoch=purchase_consent.approval_epoch("a2a", "approval"))
    if marked is not None:
        return None
    ended = await ledger.end_without_approval_consent_as_holder(
        s.id, s.worker, code=APPROVAL_CONSENT_MISSING, epoch=purchase_consent.approval_epoch("a2a", "approval"))
    if ended is not None:
        return "failed"
    await s.release(0)  # accepted in between (or the claim is gone, and this does nothing)
    return "lost"


def _takes_no_purchase() -> bool:
    """The consent gate on and the card picker off: no purchase can get past the token, so none goes past the first step."""
    return purchase_consent.gate_on() and not ledger.card_picker_enabled()


async def _another_card_page(s: _Step) -> str:
    """The row's card page ended without a card, or its buyer says so: ask for the same kind of page again. Counted with the write-ahead, so the
    count stands whatever becomes of the answer; only a request the rail turned away unopened is taken back."""
    action, retries, before = _action(ADD_METHOD), _card_retries(s.row) + 1, _bound_code(s.row, _bound_count(s.row))
    code = f"bound_sent:{_bound_count(s.row)}{_page_marks(_agentpay_binding(s.row), f'ask{retries}')}"
    marked = await ledger.mark_card_page_try(
        s.id, s.worker, action, code=code, replaces=str(s.row["payment_method_id"]))
    if marked is None:
        return "lost"
    s.row = marked  # every code written from here on carries the new count
    return await _send_binding(
        s, action, from_state="needs_payment_method", agentpay=a2a_rail.mc_enabled() and _agentpay_binding(s.row),
        retries=retries, uncounted=before)


async def _start_binding(
    s: _Step, *, from_state: str, agentpay: bool = False, retries: int = 0, again: bool = False,
) -> str:
    action = _action(ADD_METHOD)
    if from_state == "quoting":
        refused = await _refused_before_approval(s, action)
        if refused is not None:
            return refused
    elif card_page_asked(s.row):
        # This page answers the buyer's press too. The press goes with the write-ahead: a row held on it (and its close,
        # a2a_rail_held_wait_close) never says `asked`. No try is counted: the card was added.
        code = f"bound_sent:{_bound_count(s.row)}{_page_marks(_agentpay_binding(s.row), f'ask{retries}' if retries else '')}"
        marked = await ledger.mark_card_page_try(
            s.id, s.worker, action, code=code, replaces=str(s.row["payment_method_id"]))
        if marked is None:
            return "lost"
        s.row = marked
    elif await ledger.mark_pending_write(s.id, s.worker, action) is None:
        return "lost"
    return await _send_binding(s, action, from_state=from_state, agentpay=agentpay, retries=retries, again=again)


def _card_page_until(row: Mapping[str, Any]) -> datetime:
    """When a card page opened now ends. For a purchase that went back to the saved cards, never later than it already waits
    until: going back and forth buys no time."""
    until, kept = _later(HOSTED_PAGE_SECONDS), _aware(row.get("buyer_action_expires_at"))
    return min(until, kept) if kept is not None and ledger.went_back(row.get("card_options")) else until


async def _send_binding(
    s: _Step, action: str, *, from_state: Optional[str], agentpay: bool = False, retries: int = 0,
    uncounted: Optional[str] = None, again: bool = False,
) -> str:
    """Send the binding request whose write-ahead is recorded. `from_state` None: from the consent wait, where the
    page is stored on the row in place (the state does not change); `needs_payment_method`: in place too, over the page
    of the card the row names (B7's second page, or another try after a card that was not added: `retries`, how many
    of those this page makes; `uncounted`, the code to go back to when the rail turned this request away unopened).
    `again`: over a card that was added and cannot pay, so `retries` counts the pages before this one.
    `agentpay`: the Agent Pay page (B7, AGENTPAY_BINDING),
    decided from a card read just now; an unseen request is never resent, only read (`_reconcile`), so a later send
    decides again."""
    waiting = from_state is None
    from_state = from_state or "needs_payment_method"
    in_place = from_state == "needs_payment_method"
    if _no_page_for_the_stated_card(s.row):
        # Every card page is asked for here, so this is where the wrong one cannot be. Nothing was sent: the recorded write is
        # resolved with the end.
        return await _token_failed(s, from_state, MC_PAGE_OFF, resolves=action)
    result = await s.send(ADD_METHOD, dict(AGENTPAY_BINDING) if agentpay else {"user_email": s.row["buyer_email"]})
    card = result.card("payment.method-add-required-card") if result.ok else None
    # For the non-card page, bound is unmeasured. Start with its schedule spent and read only.
    other_variant = card is None and result.ok and result.card("payment.method-add-required") is not None
    if other_variant:
        card = result.card("payment.method-add-required")
    schedule = f"bound_sent:{len(BOUND_SCHEDULE)}" if other_variant else None
    mark = f"again{retries}" if again else f"retry{retries}" if retries else ""
    marks = _page_marks(agentpay, mark)  # kept for the wait: what this page is, and how many more may follow
    if marks:
        schedule = (schedule or "bound_sent:0") + marks
    data = card.data if card is not None else {}
    url, method_id = data.get("linkUrl"), data.get("paymentMethodId")
    if card is not None and isinstance(url, str) and isinstance(method_id, str) and method_id:
        try:
            if in_place:
                moved = await ledger.store_binding_page_as_holder(
                    s.id, s.worker, action=action, payment_method_id=method_id, buyer_action_url=url,
                    buyer_action_expires_at=_card_page_until(s.row), last_error_code=schedule,
                    replaces=None if waiting else str(s.row["payment_method_id"]))
            else:
                moved = await ledger.transition_as_holder(
                    s.id, s.worker, from_states=[from_state], to_state="needs_payment_method",
                    resolves_write=action, payment_method_id=method_id, buyer_action_kind="card_binding",
                    buyer_action_url=url, buyer_action_expires_at=_card_page_until(s.row),
                    last_error_code=schedule)
        except ValueError:
            # The rail answered (so the write is resolved) with a page we will not store or show.
            await ledger.clear_pending_write(s.id, s.worker, action)
            moved = await ledger.transition_as_holder(
                s.id, s.worker, from_states=[from_state], to_state="failed", last_error_code="binding_page_invalid")
            return await _settled(s, moved, "failed")
        return await _settled(s, moved, "binding_page_issued")
    if result.ok:
        # A definite answer (the rail sent cards) that is not a binding page: nothing to wait for.
        await ledger.clear_pending_write(s.id, s.worker, action)
        moved = await ledger.transition_as_holder(
            s.id, s.worker, from_states=[from_state], to_state="failed", last_error_code="binding_answer_unrecognised")
        return await _settled(s, moved, "failed")
    if _definitely_refused(result):
        # The rail said no to this binding and will say no again: fail now, not every minute to the cap.
        await ledger.clear_pending_write(s.id, s.worker, action)
        moved = await ledger.transition_as_holder(
            s.id, s.worker, from_states=[from_state], to_state="failed", last_error_code=_code("binding_refused", result))
        return await _settled(s, moved, "failed")
    sends = ledger.card_consent_sends(s.row.get("last_error_code")) if waiting else None
    if sends and result.resend_safe:  # never a money result: that answer is not safe to send again
        # Refused for now (our credentials, a throttle, a recoverable error card): the rail opened nothing.
        await ledger.release_refused_binding_as_holder(
            s.id, s.worker, action=action, sends=sends, reason=_code("rail_refused", result),
            next_poll_at=_later(pace.retry(s.id, POLL_RETRY, result)))
        return "rail_refused"
    if uncounted and result.resend_safe:
        return await _unresolved_write(s, action, result, code=f"{uncounted}:{_code('rail_refused', result)}"[:64].rstrip(":"))
    return await _unresolved_write(s, action, result)


#: 4xx answers that say nothing about this buyer's binding: our own credentials (401, 403), throttling
#: (429), and 408. Those are not read as a refusal; any other 4xx is a refusal of the request itself.
#: 408 only ever reaches this as a READ's answer: on a write the transport classifies a 408 as
#: `outcome_unknown` (a2a_rail rule 4), so a write answered 408 is never treated as refused or resent here.
_RETRYABLE_4XX = frozenset({401, 403, 408, 429})


def _definitely_refused(result: Any) -> bool:
    if getattr(result, "kind", None) == "error_card":
        return getattr(result, "recoverable", None) is False
    status = getattr(result, "http_status", None)
    return (
        getattr(result, "kind", None) == "http_error" and isinstance(status, int)
        and 400 <= status < 500 and status not in _RETRYABLE_4XX
    )


async def _terms_not_accepted(s: _Step) -> bool:
    """The row waits for the card step's terms and no acceptance is on record: nothing is asked of the rail for it, not even
    its cards. A read that failed says no (the cards are read, and the write-ahead, the real fence, finds no consent)."""
    if not purchase_consent.gate_on() or not ledger.card_consent_waits(s.row):
        return False
    consents = await purchase_consent.snapshot(str(s.row.get("agent_id") or ""), [("a2a", s.id)])
    return consents is not purchase_consent.FAILED and not purchase_consent.satisfied(consents, "a2a", s.id, "card_binding")


async def _binding(s: _Step) -> str:
    if _takes_no_purchase() and ledger.card_consent_waits(s.row):
        # The picker was turned off while it waited: nobody should type a card into a purchase that cannot go on.
        return await _token_failed(s, "needs_payment_method", APPROVAL_CONSENT_MISSING)
    if a2a_shipping_address.market_off(s.row):
        # Its market was switched off while the buyer was adding a card: no token, so nothing was ordered or charged.
        # Ended before any new call (a card page already open may still save a card at the partner).
        return await _token_failed(s, "needs_payment_method", a2a_shipping_address.SHIPPING_COUNTRY_UNSUPPORTED)
    if await _terms_not_accepted(s):
        await s.release(POLL_BINDING)
        return ledger.CARD_CONSENT_REQUIRED
    methods, read = await s.methods()
    if methods is None:
        return await _read_failed(s, read, "cards_read")
    method = _method(methods, s.row.get("payment_method_id"))
    status = str((method or {}).get("status") or "")
    _log_card_state(s.row, "list", status if method is not None else None)
    if status == "ACTIVE" and _regular_mastercard(method):
        # B7: the shared page saved the buyer's card as a regular Mastercard, which cannot pay here. They add it again
        # on the Agent Pay page; that card is then the one waited for (a new card's mode stays on). Nothing was minted.
        # Once: a card from the Agent Pay page that still is not one ends the purchase, never a third page.
        if _agentpay_binding(s.row) or not _agentpay_can_pay(s.row):
            return await _token_failed(s, "needs_payment_method", "mc_card_not_agentpay")
        return await _start_binding(
            s, from_state="needs_payment_method", agentpay=True, retries=_card_retries(s.row), again=True)
    if status == "ACTIVE":
        if not await _confirm_new_card(s):
            return "lost"
        moved = await ledger.transition_as_holder(
            s.id, s.worker, from_states=["needs_payment_method"], to_state="quoting")
        return await _settled(s, moved, "method_ready")
    # The buyer asked for a NEW card: another ACTIVE one never stands in for it, whether or not the new card is confirmed
    # yet (a crash after the confirmation must not let a read that still lags fall back to an old card) and whatever the
    # dial says now. Only the row's own new card is bound, and only it is minted on.
    other = None if s.row.get("card_new_requested_at") is not None else _active_method(
        methods, s.row.get("stated_payment_method"))
    if other:
        # The buyer has an ACTIVE card after all (bound through another purchase's page, say): use it.
        moved = await ledger.transition_as_holder(
            s.id, s.worker, from_states=["needs_payment_method"], to_state="quoting", payment_method_id=other)
        return await _settled(s, moved, "method_ready")
    if ledger.card_consent_waits(s.row):
        # No page yet: the buyer has not accepted the card step's terms, or just did.
        return await _await_card_consent(s, methods)
    if status == "FAILED":
        _log_failed(s, "card_mastercard" if _agentpay_binding(s.row) else "card", method)
    if (card_page_asked(s.row) or (status == "FAILED" and card_retry_enabled())) and _card_retries(s.row) < CARD_PAGE_RETRIES:
        # The card was not added. The rail's own FAILED for this very card says so (an unlisted card or an unknown status
        # waits, above and below), or the buyer does (a2a_card_page_again; taken whatever the switch says here), whatever the
        # rail still says of it. Nothing was minted or approved yet, and no ACTIVE card can pay (read just now).
        return await _another_card_page(s)
    if status in _DEAD_METHOD_STATUSES:
        moved = await ledger.transition_as_holder(
            s.id, s.worker, from_states=["needs_payment_method"], to_state="failed",
            last_error_code=f"card_binding_{status.lower()}")
        return await _settled(s, moved, "failed")
    entered = _aware(s.row.get("state_entered_at"))
    sent = _bound_count(s.row)
    elapsed = (_now() - entered).total_seconds() if entered else 0.0
    if method is None or sent >= len(BOUND_SCHEDULE) or elapsed < BOUND_SCHEDULE[sent]:
        await s.release(_open_page_wait(s.row, POLL_BINDING), None if method is not None else "method_not_listed")
        return "waiting_on_buyer"
    return await _send_bound(s, sent + 1)


async def _send_bound(s: _Step, count: int) -> str:
    action = _action(BOUND)
    if await ledger.mark_pending_write(s.id, s.worker, action) is None:
        return "lost"
    result = await s.send(BOUND)
    card = result.card("payment.method-add-await-card") if result.ok else None
    if card is not None:
        _log_card_state(s.row, "bound", card.data.get("status"))
    if card is not None and card.data.get("status") == "ACTIVE" and (
            a2a_rail.mc_enabled() or _card_retries(s.row) or s.row.get("stated_payment_method")
            or ledger.went_back(s.row.get("card_options"))):
        # B7: whether the bound card can pay (a regular Mastercard cannot) shows only on the card list: `_binding` reads
        # it at once and decides. One poll later for every card while the flag is on. On another try's page too: `bound`
        # names no card, so the ACTIVE one may be an earlier page's, not the row's; so on a page opened after the buyer went
        # back from one before it. And for a buyer who said how they pay: this page can open beside an ACTIVE card of another
        # kind, which that answer may be about.
        await ledger.clear_pending_write(s.id, s.worker, action)
        await s.release(0, _bound_code(s.row, count))
        return "waiting_on_buyer"
    if card is not None and card.data.get("status") == "ACTIVE":
        if not await _confirm_new_card(s):
            return "lost"
        moved = await ledger.transition_as_holder(
            s.id, s.worker, from_states=["needs_payment_method"], to_state="quoting", resolves_write=action)
        return await _settled(s, moved, "method_ready")
    if result.ok:
        # A definite answer (not bound yet, or another card): the buyer is still on the page.
        await ledger.clear_pending_write(s.id, s.worker, action)
        await s.release(_open_page_wait(s.row, POLL_BINDING * 2), _bound_code(s.row, count))
        return "waiting_on_buyer"
    return await _unresolved_write(s, action, result, code=_bound_code(s.row, count))


def _payer_name(row: Mapping[str, Any]) -> Optional[str]:
    """The buyer's own name, from the address they gave (some schemes mint a token in the payer's name)."""
    address = row.get("shipping_address")
    if not isinstance(address, Mapping):
        return None
    name = " ".join(str(address.get(k) or "").strip() for k in ("firstName", "lastName")).strip()
    return name or None


def _page_seconds(value: Any) -> int:
    """The page's lifetime as the rail states it (`paymentUrlExpiresIn`), within sane bounds."""
    if isinstance(value, bool) or not isinstance(value, int) or not 60 <= value <= 3600:
        return APPROVAL_PAGE_SECONDS
    return value


async def _token_failed(s: _Step, from_state: str, code: str, *, resolves: Optional[str] = None) -> str:
    # Resolve the journal in the same guarded write. A crash before the terminal state
    # must leave the request pending so the next worker reconciles instead of minting again.
    moved = await ledger.transition_as_holder(
        s.id, s.worker, from_states=[from_state], to_state="failed", last_error_code=code, resolves_write=resolves)
    return await _settled(s, moved, "failed")


#: This worker's rail, as PARTNER_AGENT_RUN_CONDITION_RAILS and the challenge record name it.
RUN_CONDITION_RAIL = "a2a"
#: A purchase whose merchant no longer meets the run condition ends with the create door's own answer for that
#: cause: a code of its own would tell an agent which merchants are cleared (agent_run_condition's docstring).
RUN_CONDITION_REFUSAL = "merchant_not_eligible"
#: The relay's hold while a record cannot be read (agent_run_condition.RECORD_UNREADABLE). The agent sees a live
#: row's code, so it says only that the check was unavailable, nothing about the merchant.
RUN_CONDITION_UNREADABLE = "merchant_check_unavailable"
#: The checkout result status that is a merchant challenge, and the kind it is recorded as.
_CHALLENGE_KINDS = {"captcha-failed": "captcha"}


async def _run_condition_unmet(s: _Step) -> Optional[str]:
    """None when the step may send (the setting does not name this rail: nothing is read; or the condition is met),
    else the cause, which also goes to agent_run_condition's WARNING line. Called right before a send, never on a
    read or a reconcile (see the module docstring)."""
    if s.row.get("agenpaz_seller_id") is not None:
        # The approved guest-card path checks the rail block at dispatch even if
        # the legacy protocol gate is disabled. Publication cannot clear a block.
        from services.payment_orchestration import agenpaz_eligibility as policy

        # On the canonical host: a block recorded for either spelling binds a `www.` page host's purchase.
        host = s.row["merchant_domain"]
        return await agent_run_condition.block_cause(RUN_CONDITION_RAIL, policy.policy_host(host) or host)
    return await agent_run_condition.enforced_unmet_cause(
        RUN_CONDITION_RAIL, str(s.row.get("merchant_domain") or ""), agent_id=str(s.row.get("agent_id") or ""))


#: ADR-033 P4: a person excluded the seller after the purchase opened (the open path checks it, the steps here check it
#: again before each send that leads to money). The same codes as the checkout routes.
SELLER_EXCLUDED = "seller_excluded"
SELLER_CHECK_UNAVAILABLE = "seller_check_unavailable"


async def _seller_cause(s: _Step, *, kept: bool = False) -> Optional[str]:
    """None when the step may send: SELLER_EXCLUSION off on a legacy row, or no live exclusion covers this seller for
    the purchase's market and its product's brand. Else SELLER_EXCLUDED, or SELLER_CHECK_UNAVAILABLE when the live
    read fails (services/seller_admission/exclusion_check, `worker=True`: a 5 s live read and never the snapshot, so a
    slow read holds the purchase instead of ending it, and an exclusion made since the snapshot loaded is never paid).
    Called right before a send, beside the run condition, never on a read or a reconcile. `kept`: a live purchase's
    store read of moments ago may stand for this one (live_link.worker_seller_cause)."""
    from services.seller_admission import exclusion_check as sx

    if s.row.get("agenpaz_seller_id") is not None:
        # The purchase, never a current rollout flag, determines which checks are mandatory.
        from services.payment_orchestration import agenpaz_eligibility as policy
        from services.reap_agentic_purchase import PurchaseRefused

        try:
            host = s.row["merchant_domain"]
            # Under live_link.ANY_ITEM (read now, as at create), a live Shopify purchase in another served market,
            # in a currency the provider reads, is checked in that market; anything else outside USD is held.
            market = "US"  # market-default-ok: the dial-off lane (#3164) is US/USD by contract; ANY_ITEM passes the purchase's own
            if (s.row["currency"] != "USD" and live_link.any_item()
                    and str(s.row["product_key"]).startswith(live_link.PREFIX + live_link._PUBLIC_ID)):
                market = a2a_markets.market_for_currency(s.row["currency"]) or ""
                if live_link.market_currency(market) != s.row["currency"]:
                    return SELLER_CHECK_UNAVAILABLE
            elif s.row["currency"] != "USD":
                return SELLER_CHECK_UNAVAILABLE
            if not await policy.eligible(host, worker=True, **({} if market == "US" else {"market": market})):
                return SELLER_CHECK_UNAVAILABLE
            if not str(s.row["product_key"]).startswith(live_link.LIVE_PREFIXES):
                await policy.require_seller(host, s.row["agenpaz_seller_id"],
                                            product_key=s.row["product_key"], worker=True, market=market)
                return None
        except PurchaseRefused as exc:
            return SELLER_EXCLUDED if exc.reason == SELLER_EXCLUDED else SELLER_CHECK_UNAVAILABLE
        except Exception:
            return SELLER_CHECK_UNAVAILABLE
    if str(s.row.get("product_key") or "").startswith(live_link.LIVE_PREFIXES):
        return await live_link.worker_seller_cause(s.row, **({"kept": True} if kept else {}))
    if not sx.seller_exclusion_enabled():
        return None
    try:
        await sx.require_seller_not_excluded(
            domain=str(s.row.get("merchant_domain") or "") or None,
            market=a2a_markets.market_for_currency(s.row.get("currency")),
            brands=sx.catalog_product_brand(s.row.get("product_key")),
            surface="a2a_rail",
            worker=True,
        )
    except sx.SellerRefused as exc:
        return exc.code
    return None


async def _pre_send_seller_cause(s: _Step, *, at_relay: bool, before_vic_quote: bool = False) -> Optional[str]:
    """Check admission first. Only live purchases claim a trial slot, and only before the first send."""
    # At the relay a quick poll may stand on the store read of the poll before it, while that is still fresh; the
    # confirm, the one send that submits, always reads the store again (`_checkout_confirm`).
    cause = await (_seller_cause(s, kept=True) if at_relay and pace.enabled() else _seller_cause(s))
    row = s.row
    if cause is not None or row.get("agenpaz_seller_id") is None or not seller_proof.enabled():
        return cause

    host, currency = row.get("merchant_domain"), row.get("currency")
    market = a2a_markets.market_for_currency(currency)
    if before_vic_quote:
        prior = await proof_check.before_vic_quote(host, market, s.id)
        return None if prior.allowed else prior.reason
    total = row.get("quoted_total_minor")
    verdict = await proof_check.verdict(
        host, market, total_minor=total if type(total) is int else 0, currency=currency, purchase_id=s.id)
    if not verdict.allowed:
        return verdict.reason
    if not at_relay:
        slot = await proof_check.open_trial_order(s.id, host, market)
        if slot == proof_check.UNAVAILABLE:
            return slot
        if not slot:
            return "trial_order_open"
    return None


async def _seller_unreadable(s: _Step, where: str, code: str) -> str:
    """Fail closed without ending the purchase: nothing is sent, the lease goes back with the code, the next tick asks
    again (as the run condition's unreadable record). The approval page's deadline, or the expiry sweep, bounds it."""
    logger.warning("a2a_rail_worker: seller check unreadable %s purchase=%s; held, nothing sent", where, s.id)
    await s.release(pace.retry(s.id, POLL_RETRY), code)
    return code


async def _run_condition_refusal(s: _Step, *, before_vic_quote: bool = False) -> Optional[str]:
    """In `quoting`, before the VIC quote or the token request: None, or the purchase REFUSED with nothing sent (no
    order and no token exist yet: tests/test_terminal_write_dispatch_invariant.py's pre-dispatch state).

    ADR-033 P4 first: an excluded seller REFUSES it (`seller_excluded`); a check that cannot be read sends nothing and
    asks again next tick."""
    # A VIC retry may have a stale quote. Admission and run conditions precede the read.
    # Check the fresh total and take the slot only after the provider has answered.
    seller = await _pre_send_seller_cause(s, at_relay=False, before_vic_quote=before_vic_quote)
    refused = await _seller_refusal(s, seller)
    if refused is not None:
        return refused
    if await _run_condition_unmet(s) is None:
        return None
    moved = await ledger.transition_as_holder(
        s.id, s.worker, from_states=["quoting"], to_state="refused", refusal_reason=RUN_CONDITION_REFUSAL)
    return await _settled(s, moved, "refused")


async def _seller_refusal(s: _Step, seller: Optional[str]) -> Optional[str]:
    if seller in (SELLER_CHECK_UNAVAILABLE, proof_check.UNAVAILABLE):
        return await _seller_unreadable(s, "before the quote or token", seller)
    if seller is not None:
        moved = await ledger.transition_as_holder(
            s.id, s.worker, from_states=["quoting"], to_state="refused", refusal_reason=seller)
        return await _settled(s, moved, "refused")
    return None


async def _run_condition_at_relay(s: _Step) -> Optional[str]:
    """In `awaiting_authorization`, before a relay would carry the token into the checkout: None (send), a HOLD, or
    the purchase FAILED.

    A record that cannot be read (agent_run_condition.RECORD_UNREADABLE) is waited out: nothing is sent, the lease
    goes back with `merchant_check_unavailable` after the schedule's count (so no slot is spent), and the next tick
    asks again. The buyer may already have approved, and one slow read must not end that purchase. The approval
    page's deadline bounds the wait: the expiry sweep ends the row then (`buyer_action_expired`), as for a buyer
    who never approves, since no write is pending.

    A definite no (no fresh fact, an open challenge or block) FAILS the purchase with nothing sent, the code
    `merchant_not_eligible`, like the relay's other pre-send failures. A token was minted (and the buyer may have
    approved it), so the purchase did not merely never start: failed, not refused.

    ADR-033 P4 first, the same way: an excluded seller FAILS it (`seller_excluded`), nothing sent; a check that
    cannot be read is waited out like an unreadable record."""
    seller = await _pre_send_seller_cause(s, at_relay=True)
    if seller in (SELLER_CHECK_UNAVAILABLE, proof_check.UNAVAILABLE):
        return await _seller_unreadable(s, "at the relay", seller)
    if seller is not None:
        return await _token_failed(s, "awaiting_authorization", seller)
    cause = await _run_condition_unmet(s)
    if cause is None:
        return await _guest_cart_budget(s)
    if cause == agent_run_condition.RECORD_UNREADABLE:
        logger.warning("a2a_rail_worker: run condition unreadable at the relay purchase=%s; held, nothing sent", s.id)
        await s.release(pace.retry(s.id, POLL_RETRY), RUN_CONDITION_UNREADABLE)
        return RUN_CONDITION_UNREADABLE
    return await _token_failed(s, "awaiting_authorization", RUN_CONDITION_REFUSAL)


#: Store requests one guest cart may make (guest_cart.resolve: the form's page, its cart action, a cart page, a
#: checkout entry and the clean checkout read; the Shopify cart is one). Reserved whole, before anything is sent.
GUEST_CART_REQUESTS = 6
STORE_CHECK_RATE_LIMITED = "store_check_rate_limited"


async def _guest_cart_budget(s: _Step) -> Optional[str]:
    """Before a relay that will build a guest cart: reserve its store requests from the shared outbound budget. Over
    budget, nothing is sent and the lease goes back (the next tick asks again), as for an unreadable seller check:
    a refusal halfway through a cart could leave a merchant cart behind."""
    if not guest_cart.required(s.row):
        return None
    from services.payment_orchestration import store_fetch_budget

    if pace.cart_reserved(s.id):
        return None  # a poll moments ago reserved it and built no cart: a purchase that built one is never polled again
    try:
        await store_fetch_budget.spend(str(s.row.get("merchant_domain") or ""), GUEST_CART_REQUESTS)
    except store_fetch_budget.StoreCheckRateLimited as exc:
        logger.warning("a2a_rail_worker: store budget spent at the relay purchase=%s; held, nothing sent", s.id)
        await s.release(pace.store_wait(s.id, exc.retry_after, POLL_RETRY), STORE_CHECK_RATE_LIMITED)
        return STORE_CHECK_RATE_LIMITED
    pace.reserve_cart(s.id)
    return None


async def _record_challenge(s: _Step, status: str) -> None:
    """Record challenges for dynamic purchases even with the global run condition off."""
    if s.row.get("agenpaz_seller_id") is None and not rail_router.run_condition_enforced(RUN_CONDITION_RAIL):
        return
    try:
        recorded = await agent_blocks.record_block(
            RUN_CONDITION_RAIL, s.row.get("merchant_domain"), _CHALLENGE_KINDS[status],
            source=agent_blocks.SOURCE_WORKER, purchase_id=s.id)
    except Exception as exc:  # noqa: BLE001 - record_block never raises; this is the backstop
        logger.warning("a2a_rail_worker: challenge record raised purchase=%s error_type=%s", s.id, type(exc).__name__)
        recorded = None
    if recorded is None:
        logger.error(
            "a2a_rail_worker: merchant challenge NOT recorded purchase=%s merchant=%s kind=%s; record it by hand "
            "(scripts/partner_agent_merchant_blocks.py)", s.id, s.row.get("merchant_domain"), _CHALLENGE_KINDS[status])
        return
    logger.warning("a2a_rail_worker: merchant challenge %s purchase=%s merchant=%s kind=%s",
                   recorded, s.id, s.row.get("merchant_domain"), _CHALLENGE_KINDS[status])


# Populate only from a confirmed provider contract for a specific action:
# a refusal of THIS card with no token minted or order accepted. Never map
# generic token errors, HTTP status, free text or post-authorization failures.
# Before the first entry: a card refused this way is still ACTIVE at the provider, so a buyer who goes back from a new card
# (`_await_card_choice`) would be offered it again. It must then be kept out of that list; a DISABLED one already is.
_CARD_REFUSALS = frozenset()


def _provider_refused_card(action, answer):
    code = getattr(answer, "error_code", None)
    if not code or (action, code) not in _CARD_REFUSALS:
        return False
    if action == VIC_SUBMIT:
        return (answer.kind == "refused" and not answer.order_id and not answer.approval_status
                and not answer.credential_fields_stripped)
    if action not in _TOKEN_REQUEST_WRITES or answer.kind != "error_card":
        return False
    return (answer.recoverable is False and len(answer.cards) == 1
            and answer.cards[0].component == "error" and not answer.text_parts
            and not answer.credential_fields_stripped and not answer.card_codes_scrubbed
            and answer.cards[0].data.get("code") == code
            and answer.cards[0].data.get("recoverable") is False)


async def _choose_another_card(s: _Step, action: Optional[str]) -> str:
    row = s.row
    options = ledger.decode_card_options(row.get("card_options")) or []
    if (not ledger.card_picker_active() or row.get("card_confirmed_at") is None
            or not options or not row.get("payment_method_id")
            or (row.get("card_new_requested_at") is None and row["payment_method_id"] not in {o["id"] for o in options})
            or "card_new_requested_at" not in row or ledger.limit_mode(row)):
        return await _token_failed(s, "quoting", "token_method_unavailable", resolves=action)
    moved = await ledger.reselect_card_as_holder(
        row, s.worker, action=action, expires_at=_later(CARD_CHOICE_SECONDS),
        next_poll_at=_later(POLL_CARD_CHOICE))
    return CARD_CHOICE_REQUIRED if moved else "lost"


async def _start_token(s: _Step) -> str:
    """The order is locked: ask the rail for a token bound to it, for the locked total. Mints; never charges."""
    if ledger.limit_mode(s.row):
        # The fence: a purchase paid from a limit never gets a one-time token (only `_limit_quoting` steps it).
        logger.error("a2a_rail_worker: token step reached on a limit purchase purchase=%s; nothing minted", s.id)
        await _release_held(s, LIMIT_FENCE_HELD)
        return LIMIT_FENCE_HELD
    refused = await _run_condition_refusal(s)
    if refused is not None:
        return refused
    methods, read = await s.methods()
    if methods is None:
        return await _read_failed(s, read, "cards_read")
    if sum(m.get("id") == s.row.get("payment_method_id") for m in methods) > 1:
        # Never select or reopen the picker on a contradictory record of the saved card.
        return await _token_failed(s, "quoting", "token_method_unavailable")
    method = _method(methods, s.row.get("payment_method_id"))
    if method and method.get("status") == "DISABLED":
        return await _choose_another_card(s, None)
    if method is None or method.get("status") != "ACTIVE":
        return await _token_failed(s, "quoting", "token_method_unavailable")
    if _regular_mastercard(method):
        # B7's fence: a regular Mastercard is never chosen while the flag is on (one chosen before it was turned on): its
        # token would need no buyer approval and could not pay. Ended before anything is minted.
        return await _token_failed(s, "quoting", "mc_card_not_agentpay")
    if not purchase_consent.gate_on():
        await _record_payment_card(s, method)
    if payment_programs.wrong_card(
            RUN_CONDITION_RAIL, s.row.get("stated_payment_method"), method.get("payment_brand"), s.row.get("currency")):
        # The buyer said one way of paying and added a card this rail has nothing on for: ended before anything is
        # minted, with nothing charged, and never moved to another rail. Another card this rail takes goes on.
        return await _token_failed(s, "quoting", "card_not_usable_here")
    currency = str(s.row.get("currency") or "").upper()
    brand = _method_brand(method)
    marker = DYNAMIC_DATA_TYPE
    if a2a_rail.checkout_step_enabled() and a2a_rail.names_unusable_brand(brand):
        # The store's card form never takes this brand (UnionPay, say): the relay would refuse its token only after the
        # buyer approved. Ended before anything is minted, with the Mastercard flag on or off: no approval asked for a
        # purchase that cannot complete, and no orphan token. A row with NO brand, or a label we do not know, goes on: the
        # relay reads the brand from the approval's own answer, so such a Visa can still pay (with the Mastercard flag on it
        # is refused just below, as before: no marker is known for it).
        return await _token_failed(s, "quoting", "token_brand_unmeasured")
    if a2a_rail.mc_enabled():
        if brand == "mastercard" and currency not in MC_TOKEN_CURRENCIES:
            return await _token_failed(s, "quoting", "token_currency_unmeasured")
        if brand == "mastercard" and not a2a_rail.checkout_step_enabled():
            return await _token_failed(s, "quoting", "mc_checkout_disabled")
        if a2a_rail.checkout_step_enabled():
            marker = FORM_MARKERS.get(brand)
            if not marker:
                return await _token_failed(s, "quoting", "token_brand_unmeasured")
    if currency not in a2a_markets.enabled_currencies():
        # A total in a currency whose market is not switched on could be read in another currency's units. Refused.
        return await _token_failed(s, "quoting", "token_currency_unsupported")
    if currency != "USD" and currency not in a2a_rail.TOKEN_CURRENCY_FIELD:
        # Outside USD the amount means the purchase's currency only with a `currency` field the rail was measured
        # to honour for it (a2a_rail.TOKEN_CURRENCY_FIELD). Its market is on, but nothing is minted.
        return await _token_failed(s, "quoting", "token_currency_unmeasured")
    address = a2a_shipping_address._address(s.row.get("shipping_address"))
    if address and not a2a_markets.address_matches_currency(address, s.row.get("currency")):
        # The address is not in the market of the purchase's currency (a CAD purchase with a US address): the
        # store's checkout would be another market's. Nothing is minted.
        return await _token_failed(s, "quoting", SHIPPING_MARKET_MISMATCH)
    payload: Dict[str, Any] = {
        # In the provider's units: the total itself, or x 100 for the yen (a2a_rail.token_amount_cents, measured).
        "amount_cents": a2a_rail.token_amount_cents(int(s.row["quoted_total_minor"]), currency),
        "external_transaction_id": str(s.row["order_id"]),
        "payment_method_id": str(method["id"]),
    }
    if brand in _PAYER_NAMED_BRANDS:
        # The provider mints this scheme's token in the payer's own name and contact (its docs: required).
        name, account = _payer_name(s.row), s.row.get("buyer_email")
        if not name or not account:
            return await _token_failed(s, "quoting", "token_payer_missing")
        payload.update(recipient_name=name, recipient_account=str(account))
    if a2a_rail.checkout_step_enabled():
        # Request the form credential on both calls. Never request a gateway cryptogram.
        payload["dynamic_data_type"] = marker
    # The amount's currency, USD too, for every card: the rail reads `amount_cents` in it, and without it the answer is a text
    # that asks for it and no approval page (measured 2026-12-24 for a Visa and for a Mastercard, a2a_rail.TOKEN_CURRENCY_FIELD;
    # not in the provider's documentation).
    payload["currency"] = currency
    if brand != "mastercard" and not a2a_rail.names_unusable_brand(brand):
        # What the money is for: required for a Visa since 2026-12-22 (the provider's documentation v35, "other cards ignore
        # it"). A card with no brand, or a label we do not know, may be a Visa, so it is sent for those too. Only here: the
        # picker's select takes the card and its brand, nothing about the order.
        payload["order_description"] = order_description(s.row)
    action = _action(TOKEN_SETUP)
    refused = await _refused_before_approval(s, action)
    if refused is not None:
        return refused
    if purchase_consent.gate_on():
        await _record_payment_card(s, method)  # only once the approval's terms are known to be accepted
    result = await s.send(TOKEN_SETUP, payload, context=s.pay_context)
    if result.ok and result.card("payment.method-list") is not None and not _ambiguous_token_answer(result):
        rows = result.card("payment.method-list").data.get("methods")
        matches = [m for m in rows if isinstance(m, dict) and m.get("id") == method["id"]] if isinstance(rows, list) else []
        if (len(matches) != 1 or not brand or _method_brand(matches[0]) != brand
                or matches[0].get("status") != "ACTIVE"):
            if marker == "DTVC":
                return await _token_failed(s, "quoting", "mc_picker_mismatch", resolves=action)
            return await _token_failed(s, "quoting", "token_answer_unrecognised", resolves=action)
        # Measured: naming the card still answers with the picker. Select the same card in the same
        # conversation. The token-setup write is resolved (the rail answered it definitely).
        await ledger.clear_pending_write(s.id, s.worker, action)
        action = _action(SELECT_METHOD)
        refused = await _refused_before_approval(s, action)
        if refused is not None:
            return refused
        select: Dict[str, Any] = {"id": str(method["id"]), "payment_brand": brand}
        if a2a_rail.checkout_step_enabled():
            # The picker mints the credential too. Whether it reads `dynamic_data_type` is NOT measured; sent
            # the same way. If it is ignored and a TAVV comes back, the card is unmappable: nothing is sent.
            select["dynamic_data_type"] = marker
        # The select ignores currency (sandbox, measured 2026-12-15: 12.37 USD when only the select named CAD); the
        # token-setup's currency survives the picker (12.38 CAD). The token-setup's field is what counts. The select
        # still names it outside USD: harmless, and the shape the rail answered with when measured.
        if currency != "USD":
            select["currency"] = currency
        result = await s.send(SELECT_METHOD, select, context=s.pay_context)
    return await _token_answer(s, action, result, marker)


def _method_brand(method: Mapping[str, Any]) -> str:
    brand = method.get("payment_brand")
    return brand.strip().lower() if isinstance(brand, str) else ""


async def _record_payment_card(s: _Step, method: Mapping[str, Any]) -> None:
    """The card the token is about to be minted on: its network and last four, from the rail's own card list, for the
    buyer page (db/a2a_rail_ledger.get_payment_card_for_owner). Display only: a fault is logged, never the step's."""
    try:
        await ledger.record_payment_card_as_holder(
            s.id, s.worker, method_id=str(method["id"]), network=method.get("payment_brand"), last4=method.get("last4"))
    except Exception as exc:  # noqa: BLE001 - the card line is decoration; the token step goes on
        logger.warning("a2a_rail_worker: payment card record failed purchase=%s error_type=%s", s.id, type(exc).__name__)


def _ambiguous_token_answer(result: Any) -> bool:
    """Only one coherent reply can authorize a picker selection, approval page or definite refusal."""
    if result.kind == "http_error":
        # A conflict may refer to an earlier mint. Don't replay a submitted token
        # request on a retryable HTTP status either. Pre-send auth failure is distinct.
        return result.http_status == 409 or result.http_status in _RETRYABLE_4XX
    if result.kind not in ("cards", "error_card"):
        return False
    if len(result.cards) != 1:
        return True
    card = result.cards[0]
    if card.component == "payment.token-result":
        # A synchronous token carries scrubbed credentials. It still needs the missing-approval path.
        return result.kind != "cards"
    if result.credential_fields_stripped != result.picker_metadata_stripped:
        return True
    if result.kind == "cards" and result.task_state not in ("completed", "input-required", "auth-required"):
        return True
    if card.component == "payment.method-list" or result.kind == "error_card":
        if a2a_rail.token_evidence(card.data):
            return True
        # The provider puts one text beside its card list (measured on every saved list). It is accepted there only
        # when it names no token; a card code in it was counted as a stripped credential above.
        if result.text_parts and (result.kind == "error_card" or result.text_parts > 1 or result.text_token_evidence):
            return True
    if result.kind == "error_card":
        # The shared transport coerces recoverable to bool. A missing flag, a string,
        # or an invitation to retry does not establish that no token was minted.
        return (card.component != "error" or card.data.get("recoverable") is not False
                or result.error_code in (None, "UNKNOWN") or card.data.get("code") != result.error_code)
    return False


async def _token_answer(s: _Step, action: str, result: Any, marker: str = DYNAMIC_DATA_TYPE) -> str:
    """The rail's answer to the token request: an approval page, or something the step must refuse."""
    if action not in _TOKEN_REQUEST_WRITES:
        # Keep the journal intact on a programming error. A post-approval action
        # may already have dispatched an order and cannot use this refusal path.
        raise ValueError("expected a token request write")
    if _ambiguous_token_answer(result):
        logger.warning("a2a_rail_worker: token_request action=%s outcome=ambiguous next=provider_review_no_retry", action)
        await s.release(POLL_RETRY, "outcome_unknown:token_answer_mixed")
        return "outcome_unknown"
    if result.ok:
        for component, (variant, url_key, _) in _approval_pages().items():
            card = result.card(component)
            if card is None:
                continue
            if (variant == "mastercard") != (marker == "DTVC"):
                return await _token_failed(s, "quoting", "mc_approval_mismatch", resolves=action)
            expiry = card.data.get("paymentUrlExpiresIn")
            if variant == "mastercard":
                expiry = next((v for k, v in card.data.items() if k.endswith("ExpiresIn")), None)
            token_id, url = card.data.get("paymentTokenId"), card.data.get(url_key)
            if not (isinstance(token_id, str) and token_id and isinstance(url, str) and url):
                break
            try:
                moved = await ledger.transition_as_holder(
                    s.id, s.worker, from_states=["quoting"], to_state="awaiting_authorization",
                    resolves_write=action, payment_token_id=token_id, buyer_action_kind="approval",
                    buyer_action_url=url, buyer_action_expires_at=_later(_page_seconds(expiry)),
                    last_error_code=f"paid_sent:0:{variant}")
            except ValueError:
                # The rail answered (so the write is resolved) with a page or token id we will not store.
                return await _token_failed(s, "quoting", "approval_page_invalid", resolves=action)
            return await _settled(s, moved, "approval_page_issued")
        result_card = result.card("payment.token-result")
        if result_card is not None:
            # A token ACTIVE with no buyer step (one of the provider's paths mints synchronously). Every
            # purchase needs the buyer's own approval, so this one ends here. The token id is kept: it
            # was minted for this order and must be voided on the rail.
            if str(result_card.data.get("status") or "").upper() == "FAILED":
                _log_failed(s, "none", result_card.data)
                return await _token_failed(s, "quoting", "token_failed", resolves=action)
            token_id = result_card.data.get("paymentTokenId")
            try:
                moved = await ledger.transition_as_holder(
                    s.id, s.worker, from_states=["quoting"], to_state="refused",
                    resolves_write=action,
                    payment_token_id=token_id if isinstance(token_id, str) and token_id else None,
                    refusal_reason="buyer_approval_missing")
            except ValueError:
                # A token the rail minted whose id the ledger will not store: refused all the same, and
                # said so (ERROR, its own code), never dropped silently. It is an orphan on the rail.
                logger.error("a2a_rail_worker: token minted with an unstorable id purchase=%s; orphaned", s.id)
                moved = await ledger.transition_as_holder(
                    s.id, s.worker, from_states=["quoting"], to_state="refused", refusal_reason="buyer_approval_missing",
                    last_error_code="token_id_unstorable", resolves_write=action)
            logger.warning("a2a_rail_worker: token minted with no buyer approval purchase=%s; refused", s.id)
            return await _settled(s, moved, "refused")
        return await _token_failed(s, "quoting", "token_answer_unrecognised", resolves=action)
    if _definitely_refused(result):
        if _provider_refused_card(action, result):
            return await _choose_another_card(s, action)
        logger.warning("a2a_rail_worker: token_request action=%s outcome=refused next=stop", action)
        return await _token_failed(s, "quoting", _code("token_refused", result), resolves=action)
    if result.kind != "money_result" and not result.resend_safe:
        # Never interpret prose as a card decline or expose it to an operator or buyer.
        outcome = "unexpected_text" if result.kind == "unexpected_text" else "unknown"
        # What the text is about is logged as fixed words only (a2a_rail.text_names). It decides nothing here.
        logger.warning("a2a_rail_worker: token_request action=%s outcome=%s next=provider_review_no_retry text_names=%s",
                       action, outcome, ",".join(sorted(result.text_names)) or "none")
    return await _unresolved_write(s, action, result)


async def _authorizing(s: _Step) -> str:
    """The buyer is on the approval page. Tell the rail they may be done on a schedule, then read."""
    sent, variant = _paid_state(s.row)
    if variant in ("mastercard", MC_AWAIT) and not a2a_rail.mc_enabled():
        # Leave the schedule intact, including whether paid already led to polling.
        await s.release(POLL_PARKED)
        return "parked"
    setup = _checkout_inputs(s)
    if setup is None and a2a_rail.checkout_step_enabled():
        # With the checkout on, the token-receiving steps go only through the relay (in production the
        # transport refuses them otherwise, a2a_rail rule 6). No setup can be built, so none is sent:
        # the purchase cannot be paid for. Another market's address is named as such.
        code = SHIPPING_MARKET_MISMATCH if _market_mismatch(s.row) else CHECKOUT_CONTACT_INCOMPLETE
        return await _token_failed(s, "awaiting_authorization", code)
    if variant in ("mastercard", MC_AWAIT) and setup is None:
        return await _token_failed(s, "awaiting_authorization", "mc_checkout_disabled")
    if variant in (_AWAIT, MC_AWAIT, AWAIT_UNSEEN):
        # Poll while pending. Only Mastercard tries one more paid after a status-only ACTIVE.
        if setup is None:
            result = await s.send(AWAIT_POLL, context=s.pay_context)
            return await _approval_answer(s, None, result, sent, variant)
        if not _relay_sendable(s, setup):
            return await _token_failed(s, "awaiting_authorization", CHECKOUT_RELAY_REFUSED)
        stopped = await _run_condition_at_relay(s)
        if stopped is not None:
            return stopped
        # Through the relay the poll may be followed by the setup (a write): recorded first.
        marked, stopped = await _mark_payment_write(s, CHECKOUT_SETUP_ACTION)
        if marked is None:
            return stopped
        relay = await _relay_or_refused(s, AWAIT_POLL, setup, CHECKOUT_SETUP_ACTION, cut=(sent, variant))
        if relay is None:
            return await _token_failed(s, "awaiting_authorization", CHECKOUT_RELAY_REFUSED)
        return await _relayed(s, CHECKOUT_SETUP_ACTION, relay, sent, variant)
    if variant is None:
        # A page this module did not record: nothing is sent, the page's deadline ends the purchase.
        await s.release(POLL_PARKED, "approval_variant_unknown")
        return "parked"
    entered = _aware(s.row.get("state_entered_at"))
    elapsed = (_now() - entered).total_seconds() if entered else 0.0
    schedule = pace.paid_schedule(APPROVAL_SCHEDULE, variant)
    if sent >= len(schedule) or elapsed < schedule[sent]:
        await s.release(_open_page_wait(s.row, POLL_APPROVAL))
        return "waiting_on_buyer"
    pair = _PAID_BY_VARIANT[variant]
    action = _action(pair)
    if setup is not None and not _relay_sendable(s, setup):
        return await _token_failed(s, "awaiting_authorization", CHECKOUT_RELAY_REFUSED)
    if setup is not None:
        stopped = await _run_condition_at_relay(s)
        if stopped is not None:
            return stopped
        # Through the relay `paid` is recorded under its own name: a step cut while the relay is out is
        # then held (`_checkout_pending`), never reconciled by resending `paid` (a second setup). Not one cut
        # before a setup could have gone out (`_cut_before_setup`).
        action = CHECKOUT_RELAY_PAID_ACTION
        marked, stopped = await _mark_payment_write(s, action)
        if marked is None:
            return stopped
    elif await ledger.mark_pending_write(s.id, s.worker, action) is None:
        return "lost"
    if setup is not None:
        relay = await _relay_or_refused(s, pair, setup, action, cut=(sent + 1, variant))
        if relay is None:
            return await _token_failed(s, "awaiting_authorization", CHECKOUT_RELAY_REFUSED)
        return await _relayed(s, action, relay, sent + 1, variant)
    result = await s.send(pair, context=s.pay_context)
    return await _approval_answer(s, action, result, sent + 1, variant)


def _relay_sendable(s: _Step, setup: Any) -> bool:
    """What the relay would refuse before its first byte, checked BEFORE a write-ahead is recorded."""
    if not str(s.row.get("payment_token_id") or "").strip() or a2a_rail.checkout_setup_problem(setup) is not None:
        logger.warning("a2a_rail_worker: checkout relay not sendable purchase=%s; nothing sent", s.id)
        return False
    return True


async def _relay_or_refused(
    s: _Step, pair: Tuple[str, str], setup: Any, action: str, *, cut: Optional[Tuple[int, str]] = None,
) -> Optional[Any]:
    """The relay's outcome, or None when it refused before sending anything (its ValueError /
    ActionNotAllowed are raised only before the first byte): the write-ahead is then resolved, nothing
    having gone out, and the caller ends the purchase with a clean code. `cut`: the `paid` count and variant
    this step stands at, for one that is cut before a setup could have gone out (`_cut_before_setup`)."""
    try:
        return await s.relay(pair, setup)
    except (ValueError, a2a_rail.ActionNotAllowed) as exc:
        logger.warning("a2a_rail_worker: checkout relay refused before sending purchase=%s error_type=%s",
                       s.id, type(exc).__name__)
        await ledger.clear_pending_write(s.id, s.worker, action)
        return None
    except a2a_rail.CutBeforeSetup:
        if cut is not None and pace.enabled():
            try:
                await asyncio.wait_for(_cut_before_setup(s, action, *cut), HOLD_WRITE_SECONDS)
            except Exception as exc:  # noqa: BLE001 - the write-ahead stays: held, as every cut relay was
                logger.warning("a2a_rail_worker: cut relay not resolved purchase=%s error_type=%s", s.id, type(exc).__name__)
        raise


async def _cut_before_setup(s: _Step, action: str, count: int, variant: str) -> None:
    """This step is being cut (a release, a run's deadline) with only the relay's token step out. The write-ahead stands
    for a setup that may have gone out, and none did: resolved, so that the next worker goes on asking instead of a person
    being asked. Nobody saw the answer, `paid`'s or a poll's, and it may have been the one that carried the token: polled
    from here on as after an unread `paid`. An ACTIVE that says only its status is then held (`_approval_answer`); one whose
    token has no card any more ends the purchase, for nothing was charged (`_token_approved`)."""
    await ledger.clear_pending_write(s.id, s.worker, action)
    polls = MC_AWAIT if variant in ("mastercard", MC_AWAIT) else AWAIT_UNSEEN
    await s.release(0, f"paid_sent:{count}:{polls}:paid_unseen")


async def _relayed(s: _Step, action: str, relay: Any, count: int, variant: str) -> str:
    """The relay's outcome. `action` is the write held across it: `paid`'s, or the await poll's setup
    marker. No setup sent and nothing to refuse: the token answer is read exactly as without the relay
    (the marker is resolved first: only a read went out)."""
    if relay.checkout is None and relay.refused is None:
        if action == CHECKOUT_SETUP_ACTION:
            await ledger.clear_pending_write(s.id, s.worker, action)
            return await _approval_answer(s, None, relay.token, count, variant, relay=relay)
        return await _approval_answer(s, action, relay.token, count, variant, relay=relay)
    return await _token_approved(s, resolves=action, relay=relay)


async def _fetch_mc_token(s: _Step, previous: Optional[str]) -> str:
    """The provider documents that paid returns a final token directly. UNMEASURED after a status-only
    ACTIVE poll, so one attempt, never rescheduled."""
    if previous:
        await ledger.clear_pending_write(s.id, s.worker, previous)
    setup = _checkout_inputs(s)
    if not a2a_rail.mc_enabled() or setup is None or not _relay_sendable(s, setup):
        return await _token_failed(s, "awaiting_authorization", "mc_token_unreadable")
    marked, stopped = await _mark_payment_write(s, MC_FETCH)
    if marked is None:
        return stopped
    relay = await _relay_or_refused(s, MC_PAID, setup, MC_FETCH)
    if relay is not None:
        if relay.token.kind == "money_result":
            return await _unresolved_write(s, MC_FETCH, relay.token)
        if relay.checkout is not None or relay.refused in ("cart_unavailable", a2a_rail.STOPPED_BEFORE_CHECKOUT):
            return await _token_approved(s, resolves=MC_FETCH, relay=relay)
        if _refusal_beside_checkout(relay.token):
            return await _hold_before_paying(s, MC_FETCH, CHECKOUT_SETUP_UNRESOLVED)
    code = _mc_refusal(relay.token) if relay else None
    return await _token_failed(s, "awaiting_authorization", code or "mc_token_unreadable",
                               resolves=MC_FETCH if relay else None)


async def _early_no(s: _Step, action: Optional[str], result: Any, count: int, variant: str) -> Optional[str]:
    """The rail gave no usable yes before the time the worker always asked first: to the once more that `paid` is sent
    (a2a_rail_pace.EARLY_PAID; by its count, so also when it went out late), or to a poll that its answer led to. Not measured that soon after the page: read as "not
    yet", and what is asked from that time on decides. None: this was neither."""
    if not (pace.early_paid(count, variant) if action is not None
            else pace.enabled() and _page_open_for(s.row) < APPROVAL_SCHEDULE[0]):
        return None
    logger.warning("a2a_rail_worker: an early %s decided nothing purchase=%s kind=%s http_status=%s; asked again on the "
                   "schedule", "paid" if action is not None else "poll", s.id, getattr(result, "kind", None),
                   getattr(result, "http_status", None))
    if action is not None:
        await ledger.clear_pending_write(s.id, s.worker, action)
    await s.release(_open_page_wait(s.row, POLL_APPROVAL), f"paid_sent:{count}:{variant}:not_yet")
    return "waiting_on_buyer"


async def _approval_answer(
    s: _Step, action: Optional[str], result: Any, count: int, variant: str, *, relay: Any = None,
) -> str:
    """`paid`'s answer (`action` is its pending write) or the await poll's (`action` None, a read).
    `relay` is the checkout relay's outcome when the step went through it (None: it did not)."""
    token_id = s.row.get("payment_token_id")
    if refusal := _mc_refusal(result):
        return (await _early_no(s, action, result, count, variant)
                or await _token_failed(s, "awaiting_authorization", refusal, resolves=action))
    if _refusal_beside_checkout(result):
        return await _hold_before_paying(s, action, CHECKOUT_SETUP_UNRESOLVED)
    if result.ok:
        token_card = result.card("payment.token-result")
        card = token_card or result.card("payment.await")
        page = next((result.card(c) for c in _approval_pages() if result.card(c) is not None), None)
        answered = (card or page).data.get("paymentTokenId") if (card or page) is not None else None
        status = str(((card or page).data.get("status") if (card or page) is not None else "") or "").upper()
        # The result must identify this token. Status-only await belongs to this conversation's one approval.
        # Sandbox, 2026-12-21: after a delayed approval the poll itself answered with payment.token-result, which
        # the relay has already used by now. Status-only ACTIVE stays UNMEASURED and gets the single paid fetch.
        if (token_card is not None and answered != token_id) or (answered is not None and answered != token_id):
            # Another token in this conversation: never treat it as this purchase's. (A Mastercard's early no may name none.)
            early = None
            if variant in ("mastercard", MC_AWAIT) and not answered and status != "ACTIVE":
                early = await _early_no(s, action, result, count, variant)
            return early or await _token_failed(s, "awaiting_authorization", "token_mismatch", resolves=action)
        if card is not None and status == "ACTIVE":
            if variant in ("mastercard", MC_AWAIT) and token_card is None:
                # The one fetch is unmeasured, and its no ends the purchase: never sooner than it always went out.
                return await _early_no(s, action, result, count, variant) or await _fetch_mc_token(s, action)
            if variant == AWAIT_UNSEEN and token_card is None:
                # ACTIVE with no token, after a `paid` whose answer we never read: nothing was sent to the checkout,
                # but the token may yet be had. Held for a human, as before polling replaced the hold; never failed.
                logger.error("a2a_rail_worker: status-only ACTIVE after an unread paid purchase=%s; held", s.id)
                return await _hold_before_paying(s, action, CHECKOUT_SETUP_UNRESOLVED)
            return await _token_approved(s, resolves=action, relay=relay)
        if status == "FAILED":
            _log_failed(s, "approval_mastercard" if variant in ("mastercard", MC_AWAIT) else "approval", (card or page).data)
            return (await _early_no(s, action, result, count, variant)
                    or await _token_failed(s, "awaiting_authorization", "token_failed", resolves=action))
        if card is not None or page is not None:
            # A definite "not yet": the buyer is still on the page. An await card switches to polling.
            if action is not None:
                await ledger.clear_pending_write(s.id, s.worker, action)
            next_variant = _AWAIT if result.card("payment.await") is not None else variant
            if next_variant == _AWAIT and variant in ("mastercard", MC_AWAIT):
                next_variant = MC_AWAIT
            if variant == AWAIT_UNSEEN:
                next_variant = AWAIT_UNSEEN
            await s.release(_open_page_wait(s.row, POLL_APPROVAL), f"paid_sent:{count}:{next_variant}")
            return "waiting_on_buyer"
        if action is None:
            await s.release(pace.retry(s.id, POLL_RETRY), "await_answer_unrecognised")
            return "rail_read_failed"
        return (await _early_no(s, action, result, count, variant)
                or await _token_failed(s, "awaiting_authorization", "approval_answer_unrecognised", resolves=action))
    if action is None:
        if getattr(result, "kind", None) == "money_result":
            return await _unresolved_write(s, _action(AWAIT_POLL), result)
        await s.release(pace.retry(s.id, POLL_RETRY, result), _code("await_read", result))
        return "rail_read_failed"
    kind = getattr(result, "kind", None)
    if kind == "money_result":
        return await _unresolved_write(s, action, result)
    if kind == "error_card":
        # NOT MEASURED: what `paid` answers before the buyer has finished. An error card is read as
        # "not yet", never as a refusal: failing here would end every purchase whose buyer is still on
        # the page. The slot is used; the page's deadline ends a purchase that never turns ACTIVE.
        await ledger.clear_pending_write(s.id, s.worker, action)
        await s.release(_open_page_wait(s.row, POLL_APPROVAL), f"paid_sent:{count}:{variant}:error_card")
        return "waiting_on_buyer"
    if _definitely_refused(result):
        return (await _early_no(s, action, result, count, variant)
                or await _token_failed(s, "awaiting_authorization", _code("token_refused", result), resolves=action))
    if result.resend_safe:
        # Our own credentials, a throttle or a timeout the rail refused before acting: the buyer's slot
        # was not used, so it is not counted (four 429s must not spend the whole schedule).
        await ledger.clear_pending_write(s.id, s.worker, action)
        await s.release(pace.retry(s.id, POLL_RETRY, result),
                        f"paid_sent:{count - 1}:{variant}:{_code('rail_refused', result)}"[:64].rstrip(":"))
        return "rail_refused"
    if action == CHECKOUT_RELAY_PAID_ACTION:
        # Only the relay sends this write (`_authorizing`), and it sends the setup only after reading this answer.
        # The answer was never read, so nothing but `paid` went out. Polling is a read and returns the token once
        # it is final (the provider's toolkit); a second `paid` would be another unmeasured write. Not measured:
        # what the poll answers when this `paid` never arrived. The page's deadline ends a purchase that never
        # turns ACTIVE.
        await ledger.clear_pending_write(s.id, s.worker, action)
        polls = MC_AWAIT if variant in ("mastercard", MC_AWAIT) else AWAIT_UNSEEN
        await s.release(_open_page_wait(s.row, POLL_APPROVAL), f"paid_sent:{count}:{polls}:paid_unseen")
        return "waiting_on_buyer"
    return await _unresolved_write(s, action, result, code=f"paid_sent:{count}:{variant}")


async def _pay_step_unavailable(s: _Step, *, resolves: Optional[str] = None) -> str:
    """The buyer approved and the token is ACTIVE, but no pay step exists (the order protocol's), so
    this purchase cannot finish. It ends now, with a code that says so; the token id stays on the row
    as an orphan for the void (`void_orphan_tokens`)."""
    logger.warning("a2a_rail_worker: token approved with no pay step purchase=%s; failed", s.id)
    moved = await ledger.transition_as_holder(
        s.id, s.worker, from_states=["awaiting_authorization"], to_state="failed", resolves_write=resolves,
        last_error_code=PAY_STEP_UNAVAILABLE)
    return await _settled(s, moved, "failed")


async def _unresolved_write(s: _Step, action: str, result: Any, *, code: Optional[str] = None) -> str:
    """An answer that did not carry what the step needed. A definite refusal resolves the write; an
    unseen outcome keeps it pending for `_reconcile`. `code`, when given, replaces the recorded reason
    (the `bound` schedule keeps its count that way)."""
    if getattr(result, "kind", None) == "money_result":
        logger.error("a2a_rail_worker: money-result card on %s purchase=%s; parked for a human", action, s.id)
        return await _park_money_result(s)
    if result.resend_safe:
        await ledger.clear_pending_write(s.id, s.worker, action)
        await s.release(pace.retry(s.id, POLL_RETRY, result), code or _code("rail_refused", result))
        return "rail_refused"
    await s.release(pace.retry(s.id, POLL_RETRY, result), code or _code("outcome_unknown", result))
    return "outcome_unknown"


#: A write left pending by a step that crashed, held for a human (`<prefix>:<this>`), and the consent wait's unrecorded answer.
#: `worker_error` last: every worker, this one and older, leaves it. `outcome_unknown`: the buyer's page says "we're checking".
HELD_WAIT = "outcome_unknown:worker_error"


async def _park_money_result(s: _Step) -> str:
    """Parked for good, with the line the hold alert counts: once (a parked row is never stepped again)."""
    await _release_held(s, MONEY_RESULT_SEEN)
    return MONEY_RESULT_SEEN


MONEY_RESULT_SEEN = "money_result_seen"
#: How long a step that is CUT (its run's deadline, a shutdown) still waits for a hold it was writing. Inside the runner's grace
#: after a cancel (scheduler_job_runner.DEFAULT_CANCEL_GRACE_SECONDS, 5 s), and with the shutdown's own drain before it (3 s)
#: inside the platform's 10 s. The cancel goes on either way.
HOLD_WRITE_SECONDS = 3.0
#: The claims (purchase, worker) whose hold is still being written when their step gave up waiting: `_give_back` leaves them
#: alone, or they would be gone when the write gets there. The write ends it; a lease nobody gives back is requeued
#: (STALE_LEASE_SECONDS). A worker id is one tick's: a write that never ends touches no later tick's claim on the same purchase.
_HOLDS_ON_THE_WAY: Set[Tuple[str, str]] = set()


class HoldNotWritten(Exception):
    """The write that parks a purchase on a money answer raised: the tick's crash release writes that park, not `worker_error`."""


async def _release_held(s: _Step, code: str, *, said: bool = False) -> None:
    """Write the hold, THEN the line the alert counts (unless it was `said`): the line stands for a row that is held. A cut step
    waits for the write, a bounded while. When the write raised, did not land in time or found the claim gone, the line is
    written all the same and says `unconfirmed`: an answer nobody recorded may be lost, and the purchase may go on. A process
    killed before the line leaves none, whether the write landed (the list shows the row) or not.

    The write runs in a context, so on a connection, of its own (`databases` keeps one per context): one that waits for a lock
    must not make the tick's other claims wait behind it."""
    written = False
    write = asyncio.get_running_loop().create_task(s.release(POLL_PARKED, code), context=contextvars.Context())
    try:
        try:
            written = await asyncio.shield(write)
        except asyncio.CancelledError:
            _HOLDS_ON_THE_WAY.add((s.id, s.worker))
            write.add_done_callback(lambda done: _hold_write_ended((s.id, s.worker), done))
            await asyncio.wait({write}, timeout=HOLD_WRITE_SECONDS)
            written = write.done() and not write.cancelled() and write.exception() is None and write.result()
            raise
        except Exception as exc:
            if code == MONEY_RESULT_SEEN:
                raise HoldNotWritten(type(exc).__name__) from exc
            raise
    finally:
        if not said:
            logger.error("a2a_rail_worker: checkout held for a human purchase=%s code=%s%s", s.id, code,
                         "" if written else " unconfirmed")


def _hold_write_ended(claim: Tuple[str, str], write: "asyncio.Future[bool]") -> None:
    _HOLDS_ON_THE_WAY.discard(claim)
    if not write.cancelled():
        write.exception()  # read, so that a write nobody waits for any more is not reported as never looked at


async def _hold_crashed_write(s: _Step) -> str:
    """A write whose answer nobody recorded stays pending, unread, for a human. The code says so for the buyer's page, and the
    line the hold alert counts is written when the code does not say it yet: at least once."""
    await _release_held(s, HELD_WAIT, said=str(s.row.get("last_error_code") or "").endswith(HELD_WAIT))
    return "pending_write_unreconcilable"


def _wait_answer_unrecorded(row: Mapping[str, Any], action: str) -> bool:
    """The consent wait's request, with exactly what its write-ahead wrote (`card_consent_required:<n>`) and nothing after it: the
    worker that sent it never wrote an outcome, not even a crash's. It died, or every write it tried failed. What came back
    may have been a money result: held for a human, as a crash is."""
    code = str(row.get("last_error_code") or "")
    return (ledger.card_consent_waits(row) and action in _CARD_BINDING_WRITES and code.count(":") == 1
            and (ledger.card_consent_sends(code) or 0) >= 1)


async def _reconcile(s: _Step) -> str:
    """The row holds a write whose outcome nobody saw. Read before anything else is sent."""
    action = str(s.row["pending_write"])
    waits = ledger.card_consent_waits(s.row) and action in _CARD_BINDING_WRITES
    pending_since = _aware(s.row.get("pending_write_at"))
    if waits and pending_since is not None and (_now() - pending_since).total_seconds() > RECONCILE_LIMIT_SECONDS:
        # A wait's request is never given up for its age (held for a human, or read until the cards can be), and the sweep never
        # takes a pending write. Only the buyer's contact goes by then, so that it never waits for the purge: a read that
        # succeeds later ends the purchase as `contact_purged`.
        await ledger.clear_held_wait_contact_as_holder(s.id, s.worker, action)
    if str(s.row.get("last_error_code") or "").split(":")[-1] == "worker_error" or _wait_answer_unrecorded(s.row, action):
        if waits:
            return await _hold_crashed_write(s)
        # The step that recorded this write crashed after sending it: its answer may have been a
        # money result whose park never landed. Nobody may clear it unread: a human decides.
        logger.error("a2a_rail_worker: pending write %s left by a crashed step purchase=%s", action, s.id)
        return await _hold_crashed_write(s)
    if action in _TOKEN_WRITES and (action != _action(MC_PAID) or a2a_rail.mc_enabled()):
        return await _reconcile_token(s, action)
    if action not in _CARD_BINDING_WRITES:
        # A write this module does not own (a future money step): never resend, never guess.
        logger.error("a2a_rail_worker: unreconcilable pending write %s purchase=%s", action, s.id)
        await s.release(POLL_PARKED, "pending_write_unreconcilable")
        return "pending_write_unreconcilable"
    state = str(s.row["state"])
    recorded = _aware(s.row.get("pending_write_at"))
    # Never for the consent wait: its unseen request is closed only after the cards were READ (below), however long they
    # cannot be. Its deadline and the purge bound the rest: cleared by that read, the sweep ends it.
    if not ledger.card_consent_waits(s.row) and ((
        recorded is not None and (_now() - recorded).total_seconds() > RECONCILE_LIMIT_SECONDS) or _tried_out(s.row)):
        if state not in ("opened", "needs_payment_method", "quoting"):  # pragma: no cover - where binding writes come from
            await s.release(POLL_PARKED, "pending_write_unreconcilable")
            return "pending_write_unreconcilable"
        moved = await ledger.transition_as_holder(
            s.id, s.worker, from_states=[state], to_state="failed", resolves_write=action,
            last_error_code="reconcile_exhausted")
        return await _settled(s, moved, "failed")
    methods, read = await s.methods()
    if methods is None:
        return await _read_failed(s, read, "reconcile_read")
    if state == "opened":
        method_id = _active_method(methods, s.row.get("stated_payment_method"))
        if method_id:
            moved = await ledger.transition_as_holder(
                s.id, s.worker, from_states=["opened"], to_state="quoting", resolves_write=action,
                payment_method_id=method_id)
            return await _settled(s, moved, "method_ready")
    elif state == "needs_payment_method":
        method = _method(methods, s.row.get("payment_method_id"))
        if method is not None and method.get("status") == "ACTIVE" and not _regular_mastercard(method):
            if not await _confirm_new_card(s):
                return "lost"
            moved = await ledger.transition_as_holder(
                s.id, s.worker, from_states=["needs_payment_method"], to_state="quoting", resolves_write=action)
            return await _settled(s, moved, "method_ready")
    # No usable card: the unseen write bound nothing we can use. It moved no money, so it is resolved by
    # this read; the next poll starts over (a page the rail issued but we never saw simply lapses).
    await ledger.clear_pending_write(s.id, s.worker, action)
    await s.release(0, "reconciled")  # appended to a bound_sent count by `release`
    return "reconciled"


async def _reconcile_token(s: _Step, action: str) -> str:
    """A token write whose answer nobody saw. It charged nothing. A token REQUEST (token-setup, the
    picker's select) may have minted a token we never saw, and the rail has no void: the purchase FAILS
    rather than asking again, so at most one unseen token per purchase. An unseen `paid` is cleared and
    sent again on the schedule: it mints nothing new. Bounded like the card-binding reconcile."""
    state = str(s.row["state"])
    if state not in ("quoting", "awaiting_authorization"):  # pragma: no cover - token writes come only from these
        await s.release(POLL_PARKED, "pending_write_unreconcilable")
        return "pending_write_unreconcilable"
    recorded = _aware(s.row.get("pending_write_at"))
    if (recorded is not None and (_now() - recorded).total_seconds() > RECONCILE_LIMIT_SECONDS) or _tried_out(s.row):
        moved = await ledger.transition_as_holder(
            s.id, s.worker, from_states=[state], to_state="failed", resolves_write=action,
            last_error_code="reconcile_exhausted")
        return await _settled(s, moved, "failed")
    if action in _TOKEN_REQUEST_WRITES:
        # The request may have minted a token we never saw, and the rail cannot void one: asking again
        # would mint another. The purchase ends here, so at most one unseen token per purchase.
        moved = await ledger.transition_as_holder(
            s.id, s.worker, from_states=[state], to_state="failed", resolves_write=action,
            last_error_code="token_request_unresolved")
        return await _settled(s, moved, "failed")
    if not token_step_enabled():
        # The dial is off: nothing is resolved by resending, so the unseen `paid` stays pending (the sweep never
        # ends a row with a pending write) until the dial is on again or a human decides.
        await s.release(POLL_PARKED, _token_step_off_reason())
        return "parked"
    if state == "awaiting_authorization" and a2a_rail.checkout_step_enabled() and (
        s.row.get("ceiling_source") or _checkout_setup(s.row) is not None
    ):
        # A checkout-path purchase: a resent `paid` would go through the relay and carry the token into a
        # setup again, while the first one's outcome is unknown. Held, never resent.
        return await _hold_before_paying(s, action, CHECKOUT_SETUP_UNRESOLVED)
    # `paid` names no new token (the conversation's token is the one the row records): sent again on
    # the schedule. This rests on the payment-conversation invariant in the module docstring.
    await ledger.clear_pending_write(s.id, s.worker, action)
    await s.release(pace.retry(s.id, POLL_RETRY), "reconciled")  # appended to a paid_sent count by `release`
    return "reconciled"


async def _parked(s: _Step, reason: str = "shop_protocol_pending") -> str:
    await s.release(POLL_PARKED, reason)
    return "parked"


# ── the VIC order step ───────────────────────────────────────────────────────────────────────

#: The order submit: a maybe-write. Its unseen answer is read back by our reference, never resent.
VIC_SUBMIT = "vic.order#submit"
#: The marker an order out at the rail holds while the buyer decides: only the rail's answer resolves it.
VIC_AUTHORIZATION = "vic.order#authorization"
_VIC_WRITES = frozenset({VIC_SUBMIT, VIC_AUTHORIZATION})
VIC_DISABLED = "vic_order_step_disabled"
#: How long past the page's deadline the rail may still say `pending` before it is reported (the rail
#: must expire its own page: a `pending` past it is a contract break, logged, never acted on here).
VIC_OVERDUE_GRACE_SECONDS = 1800
#: Seconds between polls while the rail fills the merchant checkout.
POLL_PAYING = 30
#: Written on a VIC order's `order_id` (`vic:<the rail's order id>`) by `_vic_adopt`, and nowhere else: the
#: record that THIS purchase is a VIC order. Never inferred from the shape of a row (a token-path row whose
#: token was forgotten also has an order id and no token).
VIC_ORDER_PREFIX = "vic:"
#: A VIC order holds a pending write or sits in `paying`, so the ledger's expiry sweep never ends it. Past
#: this age (from creation) the step stops reading the rail and holds it for a human (`VIC_STALE`).
VIC_ORDER_CEILING_SECONDS = 7 * 86400
VIC_STALE = "vic_order_stale"
#: Codes that hold a VIC order for a human: nothing more is read or sent for it, on any tick, dial or not.
VIC_TOTAL_OVER_APPROVED = "vic_total_over_approved"
VIC_CURRENCY_MISMATCH = "vic_currency_mismatch"
VIC_CURRENCY_MISSING = "vic_currency_missing"
VIC_TOTAL_MISSING = "vic_total_missing"
VIC_APPROVED_AMOUNT_MISSING = "vic_approved_amount_missing"
VIC_SUBMIT_UNRESOLVED = "vic_submit_unresolved"
_VIC_HOLD_CODES = frozenset({
    VIC_STALE, VIC_TOTAL_OVER_APPROVED, VIC_CURRENCY_MISMATCH, VIC_CURRENCY_MISSING, VIC_TOTAL_MISSING,
    VIC_APPROVED_AMOUNT_MISSING, VIC_SUBMIT_UNRESOLVED,
})


def _last_code(row: Mapping[str, Any]) -> str:
    return str(row.get("last_error_code") or "").split(":")[-1]


def _vic_held(row: Mapping[str, Any]) -> bool:
    return _last_code(row) in _VIC_HOLD_CODES


def _vic_stale(row: Mapping[str, Any]) -> bool:
    created = _aware(row.get("created_at"))
    return created is not None and (_now() - created).total_seconds() > VIC_ORDER_CEILING_SECONDS


def _rail_order_id(row: Mapping[str, Any]) -> Optional[str]:
    """The rail's order id a VIC order recorded (without the marker), or None."""
    recorded = str(row.get("order_id") or "")
    return recorded[len(VIC_ORDER_PREFIX):] or None if recorded.startswith(VIC_ORDER_PREFIX) else None


def _vic_on(s: _Step) -> bool:
    return s.vic is not None and vic_order.is_enabled()


def _is_vic_order(row: Mapping[str, Any]) -> bool:
    """A purchase the VIC order step placed: its order id carries the marker only `_vic_adopt` writes
    (`VIC_ORDER_PREFIX`), and it has no token id. Recorded, not inferred: an order id with no token is
    not enough (the token path's forget-then-re-quote leaves exactly that between its two writes)."""
    return (
        row.get("state") in ("awaiting_authorization", "paying")
        and _rail_order_id(row) is not None and not row.get("payment_token_id")
    )


def _vic_mismatch(s: _Step, answer: Any) -> bool:
    """The answer is not about THIS purchase's order (another reference or another order id)."""
    if answer.client_reference not in (None, s.id):
        return True
    if s.row.get("state") == "quoting":
        return False
    return answer.order_id != _rail_order_id(s.row)


async def _vic_hold(s: _Step, code: str, *, status_url: Optional[str] = None) -> str:
    """Hold a VIC order for a human: logged once, and on every later tick parked unread (`_vic_gate`)."""
    logger.error("a2a_rail_worker: VIC order held for a human purchase=%s code=%s", s.id, code)
    await s.release(POLL_PARKED, code, held_status_url=status_url)
    return code


async def _vic_gate(s: _Step) -> Optional[str]:
    """What stops a VIC order before anything is read or sent, in this order; None lets the step go on.

    1. Held for a human (`_VIC_HOLD_CODES`): parked unread, its code kept.
    2. The submit's step crashed (`worker_error` with the submit pending): the house rule for any write a
       crashed step left (`_reconcile`): a human decides, nothing clears it. Its code is kept.
    3. Past the ceiling (`VIC_ORDER_CEILING_SECONDS`): held (`VIC_STALE`).
    4. The dial off (the kill switch): parked, nothing read or sent; a pending write keeps the sweep off."""
    row = s.row
    if _vic_held(row):
        await ledger.release_claim(s.id, s.worker, next_poll_at=_later(POLL_PARKED))
        return "vic_held"
    if row.get("pending_write") == VIC_SUBMIT and _last_code(row) == "worker_error":
        logger.error("a2a_rail_worker: pending write %s left by a crashed step purchase=%s", VIC_SUBMIT, s.id)
        await ledger.release_claim(s.id, s.worker, next_poll_at=_later(POLL_PARKED))
        return "pending_write_unreconcilable"
    if _vic_stale(row):
        return await _vic_hold(s, VIC_STALE)
    if not _vic_on(s):
        await s.release(POLL_PARKED, VIC_DISABLED)
        return "parked"
    return None


async def _vic_park_mismatch(s: _Step) -> str:
    # Never act on an answer about another order. The pending write (if any) stays, so no sweep ends it.
    logger.error("a2a_rail_worker: VIC answer names another order purchase=%s; parked for a human", s.id)
    await s.release(POLL_PARKED, "vic_order_mismatch")
    return "parked"


async def _start_vic_order(s: _Step) -> str:
    """Send the confirmed order. Mints nothing here and charges nothing: the buyer approves on the rail's page."""
    row = s.row
    if str(row.get("currency") or "").upper() not in vic_order.ORDER_CURRENCIES:
        return await _token_failed(s, "quoting", "vic_currency_unsupported")
    if not row.get("payment_method_id"):
        return await _token_failed(s, "quoting", "vic_method_missing")
    if not row.get("buyer_email") or not row.get("shipping_address"):
        # The rail fills the merchant checkout: it needs where to ship and whom to tell.
        return await _token_failed(s, "quoting", "vic_contact_missing")
    if vic_order.items_amount(row) is None:
        return await _token_failed(s, "quoting", "vic_amount_invalid")
    if _needs_card_choice(row) and row.get("card_options") and row.get("quoted_total_minor") is not None:
        # Already quoted and waiting on the buyer: no new quote on every look (a fresh one goes out once confirmed).
        return await _await_card_choice(s)
    if row.get("stated_payment_method") and not _needs_card_choice(row):
        # The wrong-card rule on this path too (`_start_token` has the other one), before the quote: the card is settled by
        # now (with the picker on, a first quote went out before the buyer chose). Only a purchase that stated a method
        # pays for the read.
        methods, read = await s.methods()
        if methods is None:
            return await _read_failed(s, read, "cards_read")
        method = _method(methods, row.get("payment_method_id")) or {}
        if payment_programs.wrong_card(
                RUN_CONDITION_RAIL, row.get("stated_payment_method"), method.get("payment_brand"), row.get("currency")):
            return await _token_failed(s, "quoting", "card_not_usable_here")
    refused = await _run_condition_refusal(s, before_vic_quote=True)
    if refused is not None:
        return refused
    quoted = await _vic_quote(s)
    if quoted is not None:
        return quoted
    if s.row.get("agenpaz_seller_id") is not None and seller_proof.enabled():
        refused = await _seller_refusal(s, await _pre_send_seller_cause(s, at_relay=False))
        if refused is not None:
            return refused
    if _needs_card_choice(s.row):
        # The total is quoted and nothing is sent: the buyer confirms the card first (a fresh quote goes out after).
        return await _await_card_choice(s)
    order = vic_order.build_order(s.row)
    if order is None:  # pragma: no cover - the quote was just recorded on the row
        return await _token_failed(s, "quoting", "vic_amount_invalid")
    if await ledger.mark_pending_write(s.id, s.worker, VIC_SUBMIT) is None:
        return "lost"
    answer = await s.vic.submit_order(order)
    if answer.ok:
        if _vic_mismatch(s, answer):
            return await _vic_park_mismatch(s)
        return await _vic_adopt(s, answer)
    if answer.kind == "refused":
        if _provider_refused_card(VIC_SUBMIT, answer):
            return await _choose_another_card(s, VIC_SUBMIT)
        detail = answer.error_code or answer.http_status or ""
        return await _token_failed(s, "quoting", f"vic_order_refused:{detail}"[:64].rstrip(":"), resolves=VIC_SUBMIT)
    # Unseen: the order may exist at the rail. The write stays pending; the next step reads it back.
    await s.release(POLL_RETRY, "vic_order_outcome_unknown")
    return "outcome_unknown"


VIC_QUOTE_WAIT = "waiting_on_quote"
#: A quote that did not come (`retry`) or could not be read (`unrecognised`) is asked again with a growing
#: gap (`POLL_RETRY` doubling, at most this), not every minute until the expiry sweep. The count of
#: consecutive misses rides in last_error_code as `vic_quote:<kind>:<n>`.
VIC_QUOTE_BACKOFF_MAX_SECONDS = 1800
#: An answer that keeps coming back unreadable is the provider's contract, not a blip: after this many in
#: a row the purchase fails (`vic_quote_unrecognised`). Nothing billable exists, so failing is safe.
VIC_QUOTE_UNRECOGNISED_LIMIT = 5
_VIC_QUOTE_MISS_RE = re.compile(r"(?:^|:)vic_quote:(retry|unrecognised):([0-9]{1,4})$")


def _vic_quote_misses(row: Mapping[str, Any], kind: str) -> int:
    """How many quotes in a row came back `kind` before this one (0 when the last code is another)."""
    match = _VIC_QUOTE_MISS_RE.search(str(row.get("last_error_code") or ""))
    return int(match[2]) if match and match[1] == kind else 0


async def _vic_quote_miss(s: _Step, kind: str) -> str:
    misses = _vic_quote_misses(s.row, kind) + 1
    if kind == "unrecognised" and misses >= VIC_QUOTE_UNRECOGNISED_LIMIT:
        return await _token_failed(s, "quoting", "vic_quote_unrecognised")
    await s.release(min(POLL_RETRY * 2 ** min(misses - 1, 10), VIC_QUOTE_BACKOFF_MAX_SECONDS),
                    f"vic_quote:{kind}:{misses}")
    return VIC_QUOTE_WAIT


async def _vic_quote(s: _Step) -> Optional[str]:
    """Ask the rail for the all-in total (items + the merchant's shipping and tax) and record it on the row,
    so the order goes out with the amount the merchant's checkout will come to. None when the quote is
    recorded (`s.row` then holds it); otherwise the outcome already settled.

    A fresh quote every time an order is about to go out: a quote is free and creates nothing billable, and
    a quote from an earlier step (one the order never went out with) may have lapsed. No quote yet is a
    WAIT, not a failure (the ledger's expiry sweep bounds it). A quote that prices the items at anything
    but the buyer's confirmed price, or in another currency, ends the purchase: the buyer confirmed a
    price, and shipping and tax are the only additions it may grow by (shown to them, all in, on the
    rail's page). So does an all-in total `rail_router.amount_ok` refuses (`vic_quote_over_limit`: not a price, or over the cap while one is set)."""
    row = s.row
    if _market_mismatch(row):
        # Another market's address for this currency: no quote is asked for, no order goes out.
        return await _token_failed(s, "quoting", SHIPPING_MARKET_MISMATCH)
    quote = await s.vic.quote_order(vic_order.build_quote_request(row))
    if quote.kind == "refused":
        detail = quote.error_code or quote.http_status or ""
        return await _token_failed(s, "quoting", f"vic_quote_refused:{detail}"[:64].rstrip(":"))
    if not quote.ok:
        return await _vic_quote_miss(s, "retry" if quote.kind == "retry" else "unrecognised")
    if quote.client_reference not in (None, s.id):
        logger.error("a2a_rail_worker: VIC quote names another purchase purchase=%s", s.id)
        await s.release(POLL_RETRY, "vic_quote_mismatch")
        return VIC_QUOTE_WAIT
    if quote.currency != str(row.get("currency") or "").upper():
        return await _token_failed(s, "quoting", "vic_quote_currency_mismatch")
    if quote.items_minor != vic_order.items_amount(row):
        return await _token_failed(s, "quoting", "vic_quote_price_changed")
    # The all-in total the buyer is asked to approve: a number that can be a price, and within the rail's cap for
    # the currency only while A2A_RAIL_MAX_TOTAL_MINOR is set (`amount_ok`; unset, the buyer approves it and the
    # card issuer authorises it). Shipping and tax are bounded by that cap too, while it is set.
    if not rail_router.amount_ok(quote.total_minor, row.get("currency")):
        return await _token_failed(s, "quoting", "vic_quote_over_limit")
    try:
        moved = await ledger.record_quote_as_holder(
            s.id, s.worker, quote_id=quote.quote_id, quoted_total_minor=quote.total_minor,
            shipping_minor=quote.shipping_minor, tax_minor=quote.tax_minor)
    except ValueError:
        # A quote id or amount we will not store (a card-number shaped id, a zero total).
        return await _token_failed(s, "quoting", "vic_quote_invalid")
    if moved is None:
        return "lost"
    s.row = moved
    return None


async def _vic_adopt(s: _Step, answer: Any) -> str:
    """The rail has the order: record its id, put the buyer on its page, and hold the marker."""
    page: Dict[str, Any] = {}
    if answer.approval_status == "pending":
        if not answer.hosted_url:
            # An order the buyer has nowhere to approve: it lapses at the rail unapproved.
            return await _token_failed(s, "quoting", "vic_page_missing", resolves=VIC_SUBMIT)
        page = dict(buyer_action_kind="approval", buyer_action_url=answer.hosted_url,
                    buyer_action_expires_at=_later(_page_seconds(answer.hosted_url_expires_in)))
    # Any other authorization (seen only when an unseen submit is read back): adopted with no page, and
    # the next poll applies it.
    try:
        moved = await ledger.transition_as_holder(
            s.id, s.worker, from_states=["quoting"], to_state="awaiting_authorization",
            resolves_write=VIC_SUBMIT, order_id=f"{VIC_ORDER_PREFIX}{answer.order_id}", **page)
    except ValueError:
        # The rail answered (so the submit is resolved) with an order id or page we will not store.
        return await _token_failed(s, "quoting", "vic_page_invalid", resolves=VIC_SUBMIT)
    if moved is not None and moved.get("claimed_by") == s.worker:
        # Still held (a live state keeps the lease): the marker goes on before the lease goes back. If this
        # is lost (a crash), the next step on the row puts it on before it polls (`_vic_watch`).
        await ledger.mark_pending_write(s.id, s.worker, VIC_AUTHORIZATION)
    return await _settled(s, moved, "approval_page_issued" if page else "vic_order_adopted")


async def _vic_pending(s: _Step) -> str:
    if s.row.get("pending_write") == VIC_AUTHORIZATION and not _is_vic_order(s.row):
        # The marker on a row `_vic_adopt` did not make: never read or act on it. A human decides.
        logger.error("a2a_rail_worker: VIC marker on a row that is not a VIC order purchase=%s", s.id)
        await s.release(POLL_PARKED, "pending_write_unreconcilable")
        return "pending_write_unreconcilable"
    stopped = await _vic_gate(s)
    if stopped is not None:
        return stopped
    if s.row.get("pending_write") == VIC_SUBMIT:
        return await _vic_reconcile_submit(s)
    return await _vic_poll_authorization(s)


async def _vic_reconcile_submit(s: _Step) -> str:
    """A submit whose answer nobody saw. READ the order back by our reference; never send it again."""
    if s.row.get("state") != "quoting":  # pragma: no cover - the submit is only ever sent from quoting
        await s.release(POLL_PARKED, "pending_write_unreconcilable")
        return "pending_write_unreconcilable"
    answer = await s.vic.order_status(s.id)
    if answer.ok:
        if _vic_mismatch(s, answer):
            return await _vic_park_mismatch(s)
        return await _vic_adopt(s, answer)
    recorded = _aware(s.row.get("pending_write_at"))
    if recorded is not None and (_now() - recorded).total_seconds() > RECONCILE_LIMIT_SECONDS:
        if answer.kind == "not_found":
            # The rail says, the whole window long, that it has no such order: the submit made nothing.
            # The purchase ends.
            return await _token_failed(s, "quoting", "vic_order_unresolved", resolves=VIC_SUBMIT)
        # No readable answer for the whole window: the order may exist. Never ended on a guess: held for a
        # human, the pending write kept (so no sweep ends it either).
        return await _vic_hold(s, VIC_SUBMIT_UNRESOLVED)
    await s.release(POLL_RETRY, f"vic_reconcile:{answer.kind}")
    return "outcome_unknown"


async def _vic_watch(s: _Step) -> str:
    """A VIC order waiting on the buyer with no marker (a crash between the move and the mark): mark FIRST
    (a local write, never a rail call), then gate, then poll. Marked before the gate so that a row the gate
    parks or holds (dial off, past the ceiling) still keeps the expiry sweep off it: the buyer may have
    approved on the rail's page meanwhile, and `expired` would hide that charge."""
    if await ledger.mark_pending_write(s.id, s.worker, VIC_AUTHORIZATION) is None:
        return "lost"
    s.row = {**s.row, "pending_write": VIC_AUTHORIZATION}
    stopped = await _vic_gate(s)
    if stopped is not None:
        return stopped
    return await _vic_poll_authorization(s)


async def _vic_status(s: _Step) -> Tuple[Optional[Any], Optional[str]]:
    """(answer, None) for a readable answer about this order, else (None, the outcome already settled)."""
    answer = await s.vic.order_status(s.id)
    if not answer.ok:
        if answer.kind == "not_found":
            # The rail gave us this order and now does not know it: a contract break, logged, retried.
            logger.warning("a2a_rail_worker: VIC order not found at the rail purchase=%s", s.id)
        await s.release(POLL_RETRY, f"vic_status:{answer.kind}")
        return None, "rail_read_failed"
    if _vic_mismatch(s, answer):
        return None, await _vic_park_mismatch(s)
    return answer, None


async def _vic_inconsistent(s: _Step, answer: Any) -> str:
    logger.error("a2a_rail_worker: VIC status inconsistent purchase=%s state=%s approval=%s checkout=%s",
                 s.id, s.row.get("state"), answer.approval_status, answer.checkout)
    await s.release(POLL_PARKED, "vic_status_inconsistent")
    return "parked"


async def _vic_poll_authorization(s: _Step) -> str:
    """The buyer is on the rail's page. Read the order (a read), and apply the rail's answer."""
    if s.row.get("state") != "awaiting_authorization":  # pragma: no cover - the marker is only set there
        await s.release(POLL_PARKED, "pending_write_unreconcilable")
        return "pending_write_unreconcilable"
    answer, settled = await _vic_status(s)
    if answer is None:
        return settled
    status = answer.approval_status
    if status != "approved" and answer.checkout not in (None, "not_started"):
        # The rail is checking out an order the buyer has not approved: never act on that.
        return await _vic_inconsistent(s, answer)
    if status == "pending":
        expires = _aware(s.row.get("buyer_action_expires_at"))
        if expires is not None and (_now() - expires).total_seconds() > VIC_OVERDUE_GRACE_SECONDS:
            logger.warning("a2a_rail_worker: VIC order still pending long past its page purchase=%s", s.id)
            await s.release(POLL_APPROVAL, "vic_authorization_overdue")
            return "waiting_on_buyer"
        await s.release(POLL_APPROVAL)
        return "waiting_on_buyer"
    if status == "approved":
        moved = await ledger.transition_as_holder(
            s.id, s.worker, from_states=["awaiting_authorization"], to_state="paying",
            resolves_write=VIC_AUTHORIZATION)
        if moved is not None and moved.get("claimed_by") == s.worker and answer.checkout in ("completed", "failed"):
            # The same answer already carries the checkout's end: apply it now.
            s.row = moved
            return await _vic_checkout(s, answer)
        return await _settled(s, moved, "buyer_approved")
    ended = {
        "declined": ("failed", "vic_authorization_declined"),
        "expired": ("expired", "vic_authorization_expired"),
        "abandoned": ("failed", "vic_buyer_abandoned"),
    }[status]
    moved = await ledger.transition_as_holder(
        s.id, s.worker, from_states=["awaiting_authorization"], to_state=ended[0],
        resolves_write=VIC_AUTHORIZATION, last_error_code=ended[1])
    return await _settled(s, moved, ended[0])


async def _vic_paying(s: _Step) -> str:
    """The buyer approved; the rail is filling the merchant checkout. Read its progress."""
    answer, settled = await _vic_status(s)
    if answer is None:
        return settled
    if answer.approval_status != "approved":
        return await _vic_inconsistent(s, answer)
    return await _vic_checkout(s, answer)


def _merchant_status_url(s: _Step, candidate: Any, *, withheld: str = "") -> Optional[str]:
    """Only the explicit status field on a bound result. Never infer it from a
    reference, checkout start URL or arbitrary final browser navigation."""
    if not merchant_order_url_is_allowed(candidate, s.row.get("merchant_domain"), purchase=s.row, withheld=withheld):
        return None
    try:
        return ledger._require_https_url(candidate, "merchant_order_status_url", required=False)
    except ValueError:
        return None


async def _vic_checkout(s: _Step, answer: Any) -> str:
    if answer.checkout == "completed":
        reference = answer.merchant_order_number
        withheld = reference if reference and _credential_rule(reference) else ""
        url = _merchant_status_url(s, answer.merchant_order_status_url, withheld=withheld)
        # Completed ONLY when the rail's charged total is known, in the purchase's currency, and at most the
        # amount the buyer approved (the locked quote the order was sent with). Anything else is held for a
        # human in `paying`: money moved, so the purchase is neither completed nor failed on a guess.
        currency = str(s.row.get("currency") or "").upper()
        approved = vic_order.order_amount(s.row)
        # An EXACT match only: no currency (or one the client could not read) is not "ours" by default.
        if answer.currency is None:
            return await _vic_hold(s, VIC_CURRENCY_MISSING, status_url=url)
        if answer.currency != currency:
            return await _vic_hold(s, VIC_CURRENCY_MISMATCH, status_url=url)
        final = answer.total_minor
        if final is None:
            return await _vic_hold(s, VIC_TOTAL_MISSING, status_url=url)
        if approved is None:
            return await _vic_hold(s, VIC_APPROVED_AMOUNT_MISSING, status_url=url)
        if final > approved:
            return await _vic_hold(s, VIC_TOTAL_OVER_APPROVED, status_url=url)
        code = None if reference else "vic_order_number_missing"
        if withheld:
            reference, code = None, "vic_order_reference_invalid"
        try:
            moved = await ledger.transition_as_holder(
                s.id, s.worker, from_states=["paying"], to_state="completed",
                merchant_order_id=reference, merchant_order_status_url=url,
                final_total_minor=final, last_error_code=code)
        except ValueError:
            # An order reference we will not store. Money moved: completed, without it, and said so.
            moved = await ledger.transition_as_holder(
                s.id, s.worker, from_states=["paying"], to_state="completed",
                merchant_order_status_url=url, final_total_minor=final, last_error_code="vic_order_reference_invalid")
        return await _settled(s, moved, "completed")
    if answer.checkout == "failed":
        moved = await ledger.transition_as_holder(
            s.id, s.worker, from_states=["paying"], to_state="failed", last_error_code="vic_checkout_failed")
        return await _settled(s, moved, "failed")
    await s.release(POLL_PAYING)
    return "placing"


# ── the checkout step ────────────────────────────────────────────────────────────────────────

CHECKOUT_SETUP = ("checkout.setup", "submit")
CHECKOUT_CONFIRM = ("checkout.confirm", "confirm")
CHECKOUT_CANCEL = ("checkout.confirm", "cancel")
CHECKOUT_POLL = ("checkout.await", "poll")
CHECKOUT_LOOKUP = ("checkout.lookup", "submit")
#: The await poll's write-ahead while it goes through the relay (the setup may follow it), and the
#: confirm's (a money write). `paid` keeps its own write-ahead across the relay.
CHECKOUT_SETUP_ACTION = _action(CHECKOUT_SETUP)
CHECKOUT_CONFIRM_ACTION = _action(CHECKOUT_CONFIRM)
#: `paid`'s write-ahead when it goes THROUGH THE RELAY: its own name, not the plain `paid` action, so a step
#: cut while the relay is out (the setup carrying the token may have gone) is recorded as exactly that, and
#: is held, never reconciled by resending `paid` (which would relay the token into a second setup).
CHECKOUT_RELAY_PAID_ACTION = "checkout.relay#paid"
#: The cancel's write-ahead: a cut or unseen cancel is held, never followed by a confirm.
CHECKOUT_CANCEL_ACTION = _action(CHECKOUT_CANCEL)
#: The limit draw's write-ahead (`quoting`, before vic_autodraw.draw), and its relay's (`awaiting_authorization`, while
#: the drawn credential goes into the setup). The relay's is a checkout write: cut or unseen, HELD like `paid`'s.
LIMIT_DRAW_ACTION = "vic.limit#draw"
LIMIT_RELAY_ACTION = "checkout.relay#limit"
_CHECKOUT_WRITES = frozenset({
    CHECKOUT_SETUP_ACTION, CHECKOUT_CONFIRM_ACTION, CHECKOUT_RELAY_PAID_ACTION, CHECKOUT_CANCEL_ACTION,
    LIMIT_RELAY_ACTION, MC_FETCH,
})
#: A pending one of these can put the buyer's money in motion (`_mark_payment_write`).
_PAYMENT_WRITES = _CHECKOUT_WRITES | {LIMIT_DRAW_ACTION}
#: Seconds between polls of a submitted checkout (the provider's guidance: every 5 s; a tick is coarser).
POLL_CHECKOUT = 10
#: The provider's cap on polling one task; after it the task is looked up instead, less often.
CHECKOUT_POLL_CAP_SECONDS = 300
POLL_LOOKUP = 60
#: A submitted checkout with no result this long after entering `paying` is held for a human (`paying` is
#: never swept: money may be moving).
CHECKOUT_CEILING_SECONDS = 86400

CHECKOUT_PLACING = "checkout_placing"
#: RESOLVING BY LOOKUP (the provider, 11-18: `checkout.lookup#submit` with `{task_id: <our idempotency key>}`
#: answers `checkout.await` while not done and `checkout.result` when done). A checkout held because an
#: answer was NOT SEEN is looked up, READ-ONLY, in its own conversation: a definite result is mapped by the
#: result rules (completed only on a verified total), an await records the task and the poll goes on,
#: anything else leaves it held. Never a confirm or a setup from this path.
_CHECKOUT_LOOKUP_CODES = frozenset({
    "checkout_confirm_unresolved", "checkout_setup_unresolved", "checkout_confirm_pending_check",
    "checkout_paying_without_task", "checkout_cancel_unresolved", "checkout_confirm_text_only",
    "checkout_confirm_unrecognised", "checkout_confirm_error_card",
})
#: The first lookup no sooner than this after the move to `paying`; each next one when the time in `paying`
#: has doubled (60 s, 2 min, 4 min, ... ); none after CHECKOUT_LOOKUP_WINDOW_SECONDS: at most
#: CHECKOUT_LOOKUP_MAX_TRIES per row, then it stays held for a human.
CHECKOUT_LOOKUP_FIRST_SECONDS = 60
CHECKOUT_LOOKUP_WINDOW_SECONDS = 4 * 3600
CHECKOUT_LOOKUP_MAX_TRIES = 9
CHECKOUT_DISABLED = "checkout_step_disabled"
CHECKOUT_CONTACT_INCOMPLETE = "checkout_contact_incomplete"
CHECKOUT_TOKEN_UNAVAILABLE = "checkout_token_unavailable"
CHECKOUT_SETUP_INCOMPLETE = "checkout_setup_incomplete"
CHECKOUT_SETUP_UNRECOGNISED = "checkout_setup_unrecognised"
#: The confirm card showed a total that is unreadable, in another currency or above the ceiling: the
#: flow was cancelled before the confirm, so nothing was submitted.
CHECKOUT_CONFIRM_TOTAL_REFUSED = "checkout_confirm_total_refused"
CHECKOUT_LIVE_PROOF_REFUSED = "checkout_live_proof_refused"
#: The relay refused before sending anything (no token id, a setup it will not send): nothing went out.
CHECKOUT_RELAY_REFUSED = "checkout_relay_refused"
#: A row on the checkout path whose lock is malformed (an order id without a positive ceiling, or the
#: reverse): no token is minted for it.
CHECKOUT_LOCK_INVALID = "checkout_lock_invalid"
#: A row read without the checkout columns (migrations 287/288 not healed yet): parked, nothing sent.
CHECKOUT_SCHEMA_INCOMPLETE = "checkout_schema_incomplete"
#: The columns the checkout path reads and writes. A claimed row without either one stops the path.
_CHECKOUT_COLUMNS = ("checkout_task_id", "ceiling_source")
CHECKOUT_ORDER_REFERENCE_INVALID = "checkout_order_reference_invalid"
#: Written on `completed` (never a hold: the merchant completed the order) when the merchant's order id
#: holds a Luhn-valid 13..19 digit run or is exactly a TAVV cryptogram's shape: it may be the card or the
#: token echoed back, so the reference is NOT stored (`merchant_order_id` stays NULL) and the operator sees
#: this code. The log line names only the rule and the length, never the value.
CHECKOUT_ORDER_REFERENCE_WITHHELD = "checkout_order_reference_withheld"
#: Codes that hold a checkout for a human: nothing more is read or sent for it, on any tick, dial or not.
CHECKOUT_CONFIRM_UNRESOLVED = "checkout_confirm_unresolved"
CHECKOUT_CONFIRM_UNRECOGNISED = "checkout_confirm_unrecognised"
CHECKOUT_TASK_INVALID = "checkout_task_invalid"
CHECKOUT_TASK_MISMATCH = "checkout_task_mismatch"
CHECKOUT_RESULT_UNRECOGNISED = "checkout_result_unrecognised"
CHECKOUT_RESULT_OVERDUE = "checkout_result_overdue"
CHECKOUT_TOTAL_OVER_APPROVED = "checkout_total_over_approved"
CHECKOUT_UNKNOWN_TIMEOUT = "checkout_unknown_timeout"
CHECKOUT_UNKNOWN_SCRIPT_ERROR = "checkout_unknown_script_error"
#: The confirm was answered with an error card. What an error card means for a confirm is not measured:
#: whatever its `recoverable` says, the order may be in, so it is held like an unseen answer.
CHECKOUT_CONFIRM_ERROR_CARD = "checkout_confirm_error_card"
#: The checkout reached the payment gateway and named no order: a charge may exist. Held, never `failed`
#: (a failed purchase invites the agent to buy again).
CHECKOUT_PAYMENT_NO_ORDER = "checkout_payment_no_order"
#: No longer written (v6: such an order completes without its reference, CHECKOUT_ORDER_REFERENCE_WITHHELD).
#: Kept for rows held under it before: a payment-reached code, never resolved as not charged.
CHECKOUT_ORDER_ID_CARD_SHAPED = "checkout_order_id_card_shaped"
#: The confirm window passed and the cancel's answer did not say the flow was cancelled: the order may
#: be in. Held.
CHECKOUT_CANCEL_UNRESOLVED = "checkout_cancel_unresolved"
#: A 409 on the confirm: it may mean the order is already in. Held, the write kept.
CHECKOUT_CONFIRM_CONFLICT = "checkout_confirm_conflict"
#: The confirm was answered in prose only. Prose is not a shape to trust (a2a_rail rule 3): "your order
#: has been placed" is prose too. Held, the write kept.
CHECKOUT_CONFIRM_TEXT_ONLY = "checkout_confirm_text_only"
#: The final total is not a readable amount in the purchase's currency (unparsed, another currency, a bare
#: number): the ceiling cannot be checked. Held, not completed.
CHECKOUT_TOTAL_UNVERIFIED = "checkout_total_unverified"
#: The store's item subtotal is not the item price the buyer approved (dearer or cheaper): the order may be for another item
#: or option. Held, not completed.
CHECKOUT_ITEM_PRICE_MISMATCH = "checkout_item_price_mismatch"
#: The setup that carried the token was answered with a submission (`checkout.await` / `checkout.result`):
#: the provider may have checked out on its own. Held.
CHECKOUT_SETUP_SUBMITTED = "checkout_setup_submitted"
#: The setup's answer was never seen (5xx, timeout, garbled), is an ambiguous 4xx, a 403 or an error card,
#: or the step was cut while the relay was out: held.
CHECKOUT_SETUP_UNRESOLVED = "checkout_setup_unresolved"
#: Written WITH the move to `paying`, before the confirm: the row is held unless the confirm's own answer
#: replaces it. A step cut (or a lease lost) between the move and the confirm's answer leaves it held,
#: never in a state a later tick could confirm.
CHECKOUT_CONFIRM_PENDING_CHECK = "checkout_confirm_pending_check"
#: The confirm could not be sent: our own token exchange failed twice in the step (nothing went out). Held.
CHECKOUT_CONFIRM_NOT_SENT = "checkout_confirm_not_sent"
#: A `paying` checkout found by a later tick with no task, no hold and no pending write. The step itself never
#: leaves one (the pending-check hold and the confirm's write-ahead each prevent it, and `run_tick`'s crash
#: release re-reads the row and keeps a hold the step wrote); it is seen only if something else cleared the
#: hold (a crash release that could not re-read the row, a hand edit). Whether a confirm went out cannot be
#: proven then. Held; NOTHING is sent (no confirm, no cancel).
CHECKOUT_PAYING_WITHOUT_TASK = "checkout_paying_without_task"
#: Any other confirm 4xx outside the resend and validation sets: held, the write kept.
CHECKOUT_CONFIRM_AMBIGUOUS_4XX = "checkout_confirm_ambiguous_4xx"
#: The provider said `payment-reached` but its `success` was not true, or it answered a status we do not
#: know that speaks of payment or completion (`paid`, `payment_reached`, `completed`): a charge may exist.
#: Held, as a payment-reached code.
CHECKOUT_PAYMENT_REACHED_UNCONFIRMED = "checkout_payment_reached_unconfirmed"
#: The measured decline: `payment-reached` with `success` EXACTLY false and no order id in the RAW answer
#: (`_raw_order_id_absent`). Held, as a payment-reached code (resolve-held refuses it; the worker never looks
#: it up). The ONLY code services/payment_orchestration/a2a_rail_decline_close.py may close, and only after the
#: provider confirms the decline in writing.
CHECKOUT_PAYMENT_REACHED_DECLINED = "checkout_payment_reached_declined"
#: The same decline, ended by the system itself (`_decline_unsure`): `failed`, no order, and the buyer can start again. A code
#: of its own: `operator_confirmed_declined` says that a person had it in writing for that purchase.
CHECKOUT_PAYMENT_DECLINED = "checkout_payment_declined"
#: Exactly "1": a decline ends the purchase. Anything else: it is held for a person, as before. Read live.
A2A_RAIL_DECLINED_ENDS_ENV = "A2A_RAIL_DECLINED_ENDS_ENABLED"
#: An answer that may come after the confirm echoed a card security code (a2a_rail.has_card_code: prose or a
#: card string, scrubbed in the transport): the confirm's own answer, a poll, a result, or a LOOKUP. A lookup
#: also runs on rows held as setup_unresolved / pending_check / paying_without_task, where the confirm may
#: never have gone out; holding (and refusing "not charged") is the safe side either way. Money may have
#: moved, so it is HELD, the write kept: never failed, and never "not charged" by an operator either (it is one
#: of `_CHECKOUT_PAYMENT_REACHED_CODES`: resolve-held refuses it as `payment_reached_recorded`). (Before the confirm, the setup's
#: answer with such an echo is simply not confirmed: cancelled, failed only on a definite cancel.)
CHECKOUT_ANSWER_SCRUBBED = "checkout_answer_scrubbed"
_CHECKOUT_HOLD_CODES = frozenset({
    CHECKOUT_CONFIRM_UNRESOLVED, CHECKOUT_CONFIRM_UNRECOGNISED, CHECKOUT_TASK_INVALID, CHECKOUT_TASK_MISMATCH,
    CHECKOUT_RESULT_UNRECOGNISED, CHECKOUT_RESULT_OVERDUE, CHECKOUT_TOTAL_OVER_APPROVED,
    CHECKOUT_UNKNOWN_TIMEOUT, CHECKOUT_UNKNOWN_SCRIPT_ERROR, CHECKOUT_CONFIRM_ERROR_CARD,
    CHECKOUT_PAYMENT_NO_ORDER, CHECKOUT_ORDER_ID_CARD_SHAPED, CHECKOUT_CANCEL_UNRESOLVED,
    CHECKOUT_CONFIRM_CONFLICT, CHECKOUT_CONFIRM_AMBIGUOUS_4XX, CHECKOUT_CONFIRM_TEXT_ONLY,
    CHECKOUT_TOTAL_UNVERIFIED, CHECKOUT_SETUP_SUBMITTED, CHECKOUT_SETUP_UNRESOLVED,
    CHECKOUT_CONFIRM_PENDING_CHECK, CHECKOUT_CONFIRM_NOT_SENT, CHECKOUT_PAYING_WITHOUT_TASK,
    CHECKOUT_PAYMENT_REACHED_UNCONFIRMED, CHECKOUT_PAYMENT_REACHED_DECLINED, CHECKOUT_ANSWER_SCRUBBED,
    CHECKOUT_ITEM_PRICE_MISMATCH,
})
#: THE HOLD CODES WRITTEN AFTER THE PROVIDER REPORTED `payment-reached` (in `_checkout_result`), and
#: `checkout_answer_scrubbed`, written on an answer that may come after the confirm (the confirm's answer, a
#: poll, a result, or a lookup, which may also run on a row whose confirm never went out; its result may have
#: said payment-reached before the echo was scrubbed): our own ledger then records that the order may have been placed and paid.
#: The operator path can NEVER mark these "not charged" (refused as `payment_reached_recorded`): they need a
#: human and the merchant (a refund), not a `failed`. Every hold code is either here or in
#: `_OPERATOR_RESOLVABLE_HOLD_CODES` (a test holds the partition, that every hold written in
#: `_checkout_result`'s payment-reached branch is here, and that `checkout_answer_scrubbed` is written only
#: by the readers of answers that may follow a confirm: the confirm's answer, the poll / task lookup, and
#: the held-checkout lookup).
_CHECKOUT_PAYMENT_REACHED_CODES = frozenset({
    CHECKOUT_TOTAL_OVER_APPROVED, CHECKOUT_TOTAL_UNVERIFIED, CHECKOUT_ORDER_ID_CARD_SHAPED,
    CHECKOUT_PAYMENT_NO_ORDER, CHECKOUT_PAYMENT_REACHED_UNCONFIRMED, CHECKOUT_PAYMENT_REACHED_DECLINED,
    CHECKOUT_ANSWER_SCRUBBED, CHECKOUT_ITEM_PRICE_MISMATCH,
})
#: The holds a human may end as `operator_confirmed_not_charged`, after checking the provider's side: the
#: outcome at the provider is unknown to us, and no payment was reported.
_OPERATOR_RESOLVABLE_HOLD_CODES = _CHECKOUT_HOLD_CODES - _CHECKOUT_PAYMENT_REACHED_CODES
#: The setup's answers that refused it before anything was set up: validation (400, 422), our credentials
#: (401), throttling (429). A 403 and an error card are HELD, as on the confirm: a provider-side refusal
#: after a check-out of its own would look the same.
_SETUP_REFUSED_4XX = frozenset({400, 401, 422, 429})
#: The confirm-card scan lives in services/payment_orchestration/checkout_amounts.py (shared with the
#: transport, which reads the setup answer's prose with the same rules). Its bounds, re-exported here.
_CARD_SCAN_MAX_DEPTH = checkout_amounts.CARD_SCAN_MAX_DEPTH
_CARD_SCAN_MAX_NODES = checkout_amounts.CARD_SCAN_MAX_NODES
#: The ONLY 4xx answers to a confirm that fail the purchase: validation refusals, which say the request
#: was never accepted. Every other 4xx (409 conflict, 404, 410, 423, 425, ...) may mean "already
#: confirmed or submitted": when we cannot tell whether an order exists, the rule is HOLD, because a
#: failed purchase invites a second real one.
_CONFIRM_NOT_ACCEPTED_4XX = frozenset({400, 422})

#: A cryptogram's shape inside an order id: a base64 run of 20+ characters that mixes upper case, lower case
#: and digits (padded or not; the token's own values are not known here, only the relay held them).
#: A contiguous run of 13..19 digits (a DPAN is one), checked with Luhn.
_DIGIT_RUN_RE = re.compile(r"(?<![0-9])[0-9]{13,19}(?![0-9])")
#: EXACTLY a TAVV cryptogram's shape: 20 bytes of base64 (27 characters, then "=" or nothing), mixing upper
#: case, lower case and digits. (The token's own values are never known here: only the relay held them.)
_CRYPTOGRAM_SHAPE_RE = re.compile(r"^[A-Za-z0-9+/]{27}=?\Z")
#: ... and it must look like base64 rather than an id: padded, or holding "+" or "/" (a KSUID-style 27-char
#: base62 id, or a base64url one, never does), with the last data character a multiple of 4 in the base64
#: alphabet (20 bytes leave its low two bits zero).
_BASE64_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
#: An unrecognised result status is read as WORDS (lower-cased, split on EVERY character that is not a letter or
#: a digit: "Paid.", "order.paid", "payment:captured", "status=paid", "paid,shipped"). It says payment happened
#: when a word is one of these, or it holds "payment reached" ...
_PAYMENT_DONE_WORDS = frozenset({"confirmed", "paid", "complete", "completed", "captured", "succeeded", "success", "successful",
                                 "charged", "settled", "chargeback", "chargedback"})
#: ... and that word is not negated right before it ("not_paid", "non_completed", "never_charged"). A negation
#: elsewhere ("paid_pending_shipment", "completed_with_errors", "paid_cancel_requested") never undoes it.
#: Words that are themselves the opposite (unpaid, incomplete, uncaptured) are not in the set above.
_PAYMENT_NEGATORS = frozenset({"not", "non", "no", "never"})
#: Result statuses that say the checkout was NOT submitted to the merchant: the purchase fails.
_CHECKOUT_NOT_SUBMITTED = frozenset({"captcha-failed", "form-error", "pay-disabled"})
#: Result statuses that leave the submission unknown: held for a human, never retried.
_CHECKOUT_UNKNOWN = {"timeout": CHECKOUT_UNKNOWN_TIMEOUT, "script-error": CHECKOUT_UNKNOWN_SCRIPT_ERROR}
_FIELD_NAME_RE = re.compile(r"^[a-z0-9_]{1,32}\Z")
#: A display total in US dollars: "$23.00", "US$1,234.50", "USD 23", "23.00 USD", and "USD $21.98" (MEASURED: the
#: provider's prod checkout.result, 2026-12-09, `total` "USD $21.98" beside `currency` "USD"). A currency mark is
#: required (a bare number says nothing about its currency; one beside its own `currency` is S1, read in
#: checkout_amounts.stated_usd_total_minor).
_USD_TOTAL_RE = re.compile(
    r"^(?P<pre>USD \$|US\$|\$|USD ?)?(?P<units>\d{1,3}(?:,\d{3})+|\d{1,9})(?:\.(?P<cents>\d{2}))?(?P<post> ?USD)?\Z")


#: The marks that name ONE currency, for the A2A markets other than the US (a2a_markets.MARKETS): its ISO code,
#: and the symbols no other currency uses. A bare "$" or "¥" is NOT here: "$25.00" in a CAD purchase could be
#: USD, and "¥" is also the yuan's. A spelling is added here only once a measured `checkout.result` shows it.
_TOTAL_MARKS: Dict[str, Tuple[Tuple[str, ...], Tuple[str, ...]]] = {
    "CAD": (("CA$", "C$", "CAD"), ("CAD",)),
    "AUD": (("AU$", "A$", "AUD"), ("AUD",)),
    "NZD": (("NZ$", "NZD"), ("NZD",)),
    "SGD": (("SG$", "S$", "SGD"), ("SGD",)),
    "JPY": (("JP¥", "JPY"), ("JPY", "円")),
    "KRW": (("₩", "KRW"), ("KRW", "원")),
    "TWD": (("NT$", "TWD"), ("TWD",)),
    "HKD": (("HK$", "HKD"), ("HKD",)),
}


def _total_re(currency: str) -> Optional["re.Pattern[str]"]:
    marks = _TOTAL_MARKS.get(currency)
    if marks is None:
        return None
    pre = "|".join(re.escape(m) for m in sorted(marks[0], key=len, reverse=True))
    post = "|".join(re.escape(m) for m in sorted(marks[1], key=len, reverse=True))
    fraction = "" if currency in ZERO_DECIMAL_CURRENCIES else r"(?:\.(?P<cents>\d{2}))?"
    units = r"(?P<units>\d{1,3}(?:,\d{3})+|\d{1,9})"
    return re.compile(rf"^(?:(?P<pre>{pre}) ?)?{units}{fraction}(?: ?(?P<post>{post}))?\Z")


_TOTAL_RES = {currency: _total_re(currency) for currency in _TOTAL_MARKS}


#: A logged shape is at most this long.
VALUE_SHAPE_MAX = 24


def value_shape(value: Any) -> str:
    """A value's SHAPE for a log line, never its amount: every digit is 9, an ASCII letter or one of "$.,- " is
    kept (currency codes and marks), anything else is "?", cut to VALUE_SHAPE_MAX.
    A number is shaped from its repr ("21.98" -> "99.99"); None is "-"."""
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "bool"
    text = repr(value) if isinstance(value, (int, float)) else str(value) if isinstance(value, str) else type(value).__name__
    out = []
    for ch in text[:VALUE_SHAPE_MAX]:
        if ch.isdigit():
            out.append("9")
        elif (ch.isascii() and ch.isalpha()) or ch in "$.,- ":
            out.append(ch)
        else:
            out.append("?")
    return "".join(out) + ("+" if len(text) > VALUE_SHAPE_MAX else "")


def checkout_total_minor(value: Any, currency: Any) -> Optional[int]:
    """The checkout's display total (`total`, a string) in minor units, or None when it does not read
    as an amount in `currency`. A currency mark is required (`_USD_TOTAL_RE` for USD, `_TOTAL_MARKS` for the
    others); a total in any other spelling or currency is None, never a guess. The yen and the won have
    no minor unit: "¥" is not read, "JPY 1,500" is 1500, and "JPY 1,500.00" is None."""
    code = str(currency or "").upper()
    if not isinstance(value, str) or len(value) > 128:
        return None
    pattern = _USD_TOTAL_RE if code == "USD" else _TOTAL_RES.get(code)
    if pattern is None:
        return None
    match = pattern.match(value.strip())
    if match is None or not (match.group("pre") or match.group("post")):
        return None
    units = int(match.group("units").replace(",", ""))
    if code in ZERO_DECIMAL_CURRENCIES:
        return units
    return units * 100 + int(match.group("cents") or 0)


#: The approval ceiling's allowances, by env (read live). The checkout path has no quote: the buyer
#: approves, and the token is minted for, an upper bound on what the merchant's checkout can come to.
#: PER CURRENCY (`_allowance`): each env takes `CUR:value` entries ("USD:1000,JPY:1500"); a bare value is USD's
#: (the single value these envs held before other currencies), and the defaults below are USD's only. A
#: currency other than USD needs its own entry in both allowances, or its purchases are refused
#: (`checkout_ceiling_unconfigured`): no minor unit means the same thing in two currencies. THE CAP IS OPTIONAL
#: (A2A_RAIL_CHECKOUT_CEILING_MAX_MINOR; the owner's decision: no spending cap of ours is the target). Unset or
#: blank: no cap. Set: read as before (USD's default when its value is unusable; any other currency needs its own
#: entry, else `checkout_ceiling_unconfigured`). Removing the value is the owner's flip.
A2A_RAIL_CHECKOUT_TAX_ALLOWANCE_BPS_ENV = "A2A_RAIL_CHECKOUT_TAX_ALLOWANCE_BPS"
A2A_RAIL_CHECKOUT_SHIPPING_ALLOWANCE_MINOR_ENV = "A2A_RAIL_CHECKOUT_SHIPPING_ALLOWANCE_MINOR"
A2A_RAIL_CHECKOUT_CEILING_MAX_MINOR_ENV = "A2A_RAIL_CHECKOUT_CEILING_MAX_MINOR"
CHECKOUT_TAX_ALLOWANCE_BPS_DEFAULT = 1500
CHECKOUT_SHIPPING_ALLOWANCE_MINOR_DEFAULT = 1000
#: USD's cap when A2A_RAIL_CHECKOUT_CEILING_MAX_MINOR is SET but its USD value is unusable (as before). Unset: no cap.
CHECKOUT_CEILING_MAX_MINOR_DEFAULT = 20000
#: How today's ceiling is built (stored in `ceiling_source`): items + the two allowances above.
CEILING_SOURCE_ALLOWANCE_V1 = "allowance_v1"
#: The rail's measured currency, kept for its readers. A ceiling is computed in the currencies of the markets
#: switched on (a2a_markets.enabled_currencies, read per call).
CHECKOUT_CEILING_CURRENCIES = TOKEN_CURRENCIES
CHECKOUT_PRICE_MISSING = "checkout_price_missing"
CHECKOUT_CURRENCY_UNSUPPORTED = "checkout_currency_unsupported"
CHECKOUT_CEILING_UNCONFIGURED = "checkout_ceiling_unconfigured"
#: The shipping address is not in the market of the purchase's currency (a2a_markets.address_matches_currency).
SHIPPING_MARKET_MISMATCH = "shipping_market_mismatch"


def _market_mismatch(row: Mapping[str, Any]) -> bool:
    """The row holds an address that is not in the market of its currency (a legacy row, or one written before
    the pairing was checked). No address yet is not a mismatch: the contact is simply incomplete."""
    address = a2a_shipping_address._address(row.get("shipping_address"))
    return bool(address) and not a2a_markets.address_matches_currency(address, row.get("currency"))
#: Over A2A_RAIL_CHECKOUT_CEILING_MAX_MINOR, only while it is set.
CHECKOUT_CEILING_OVER_CAP = "checkout_ceiling_over_cap"
#: The ceiling is not a number `rail_router.amount_ok` takes (over its sanity bound, or its market is off).
CHECKOUT_CEILING_OVER_RAIL_LIMIT = "checkout_ceiling_over_rail_limit"
CHECKOUT_ORDER_ID_PREFIX = "pvt-"


class CeilingRefused(ValueError):
    """No ceiling for this row: `code` says why (a ledger code), and whether the purchase is refused or
    failed (`refused`)."""

    def __init__(self, code: str, *, refused: bool):
        super().__init__(code)
        self.code, self.refused = code, refused


_ALLOWANCE_ENTRY_RE = re.compile(r"^([A-Z]{3}):([0-9]{1,12})\Z")


def _allowance(name: str, currency: str, usd_default: int, *, low: int, high: int) -> Optional[int]:
    """The env's value for `currency` (module note above the env names), or None when it has none.

    USD: its `USD:` entry, else a bare value, else `usd_default`; one that is not an integer in [low, high]
    falls back to `usd_default` (logged), as before. Any other currency: only its own `CUR:` entry, in
    [low, high]; missing or malformed is None, never a default. A bare value is read only as the first entry;
    a value with a thousands separator, or any entry that is neither, makes the whole env unusable (logged)."""
    explicit: Dict[str, str] = {}
    bare: Optional[str] = None
    malformed = False
    for index, part in enumerate((os.getenv(name) or "").split(",")):
        entry = part.strip().upper().replace(" ", "")
        if not entry:
            continue
        match = _ALLOWANCE_ENTRY_RE.match(entry)
        if match:
            if match.group(1) in explicit:
                # Two entries for one currency: the first is read, and the second is named so it is not missed.
                logger.warning("a2a_rail_worker: %s names %s twice; the first value is read", name, match.group(1))
            explicit.setdefault(match.group(1), match.group(2))
        elif index == 0 and ":" not in entry:
            bare = entry  # a bare value only ever comes first
        else:
            # A thousands separator ("2,000", "USD:1,000") or any other stray entry: the whole value is unusable,
            # as a non-integer was before (a bare "2" and "000" are never read as two values).
            malformed = True
    if malformed:
        if currency != "USD":
            logger.warning("a2a_rail_worker: %s is not CUR:value entries; no value for %s", name, currency)
            return None
        logger.warning("a2a_rail_worker: %s is not CUR:value entries; using %s", name, usd_default)
        return usd_default
    raw = explicit.get(currency, bare if currency == "USD" else None)
    if raw is None:
        return usd_default if currency == "USD" else None
    try:
        value: Optional[int] = int(raw)
    except ValueError:
        value = None
    if value is None or not low <= value <= high:
        if currency != "USD":
            logger.warning("a2a_rail_worker: %s has no usable value for %s", name, currency)
            return None
        logger.warning("a2a_rail_worker: %s is not an integer in [%s, %s]; using %s", name, low, high, usd_default)
        return usd_default
    return value


def checkout_ceiling(row: Mapping[str, Any]) -> Tuple[int, str]:
    """THE SEAM: the approval ceiling for a checkout-path purchase, in minor units, and how it was built.

    Today (`allowance_v1`): our price x quantity, plus a tax allowance (A2A_RAIL_CHECKOUT_TAX_ALLOWANCE_BPS,
    USD default 1500 = 15%, rounded UP to the minor unit), plus a shipping allowance
    (A2A_RAIL_CHECKOUT_SHIPPING_ALLOWANCE_MINOR, USD default 1000), per currency (`_allowance`); a currency other
    than USD with either unset is refused, `checkout_ceiling_unconfigured`. At most A2A_RAIL_CHECKOUT_CEILING_MAX_MINOR
    ONLY WHILE IT IS SET (the target is no spending cap of ours: the buyer approves this maximum and the card issuer
    authorises it), and always `rail_router.amount_ok`.
    Amounts are the currency's minor units (yen and won are whole units). A merchant's own all-in quote (its UCP
    checkout) replaces this function and nothing else. Raises `CeilingRefused`; never guesses a price."""
    currency = str(row.get("currency") or "").upper()
    if currency not in a2a_markets.enabled_currencies():
        raise CeilingRefused(CHECKOUT_CURRENCY_UNSUPPORTED, refused=True)
    price, quantity = row.get("our_price_minor"), row.get("quantity")
    if isinstance(price, bool) or not isinstance(price, int) or price <= 0:
        raise CeilingRefused(CHECKOUT_PRICE_MISSING, refused=False)
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
        raise CeilingRefused(CHECKOUT_PRICE_MISSING, refused=False)
    bps = _allowance(A2A_RAIL_CHECKOUT_TAX_ALLOWANCE_BPS_ENV, currency, CHECKOUT_TAX_ALLOWANCE_BPS_DEFAULT,
                     low=0, high=10000)
    shipping = _allowance(A2A_RAIL_CHECKOUT_SHIPPING_ALLOWANCE_MINOR_ENV, currency,
                          CHECKOUT_SHIPPING_ALLOWANCE_MINOR_DEFAULT, low=0, high=100_000)
    cap: Optional[int] = None
    if (os.getenv(A2A_RAIL_CHECKOUT_CEILING_MAX_MINOR_ENV) or "").strip():
        cap = _allowance(A2A_RAIL_CHECKOUT_CEILING_MAX_MINOR_ENV, currency, CHECKOUT_CEILING_MAX_MINOR_DEFAULT,
                         low=1, high=10_000_000)
        if cap is None:
            raise CeilingRefused(CHECKOUT_CEILING_UNCONFIGURED, refused=True)
    if bps is None or shipping is None:
        raise CeilingRefused(CHECKOUT_CEILING_UNCONFIGURED, refused=True)
    items = price * quantity
    tax = -(-items * bps // 10000)  # up to the minor unit
    ceiling = items + tax + shipping
    if cap is not None and ceiling > cap:
        raise CeilingRefused(CHECKOUT_CEILING_OVER_CAP, refused=True)
    if not rail_router.amount_ok(ceiling, currency):
        raise CeilingRefused(CHECKOUT_CEILING_OVER_RAIL_LIMIT, refused=True)
    return ceiling, CEILING_SOURCE_ALLOWANCE_V1


def allowance_parts(row: Mapping[str, Any]) -> Optional[Dict[str, int]]:
    """The parts of an `allowance_v1` ceiling, for the buyer page: items, the tax allowance and the shipping
    allowance, in minor units. Recomputed by `checkout_ceiling`'s own rule with today's allowance envs and given
    ONLY when the three add up to the stored `quoted_total_minor` exactly (an env changed since the ceiling was
    built, or any part unreadable: None, and the page shows the maximum alone). Never raises; reads no cap."""
    try:
        if row.get("ceiling_source") != CEILING_SOURCE_ALLOWANCE_V1:
            return None
        quoted, price, quantity = row.get("quoted_total_minor"), row.get("our_price_minor"), row.get("quantity")
        if any(isinstance(v, bool) or not isinstance(v, int) or v <= 0 for v in (quoted, price, quantity)):
            return None
        currency = str(row.get("currency") or "").upper()
        bps = _allowance(A2A_RAIL_CHECKOUT_TAX_ALLOWANCE_BPS_ENV, currency, CHECKOUT_TAX_ALLOWANCE_BPS_DEFAULT,
                         low=0, high=10000)
        shipping = _allowance(A2A_RAIL_CHECKOUT_SHIPPING_ALLOWANCE_MINOR_ENV, currency,
                              CHECKOUT_SHIPPING_ALLOWANCE_MINOR_DEFAULT, low=0, high=100_000)
        if bps is None or shipping is None:
            return None
        items = price * quantity
        tax = -(-items * bps // 10000)
        if items + tax + shipping != quoted:
            return None
        return {"items_minor": items, "tax_allowance_minor": tax, "shipping_allowance_minor": shipping}
    except Exception:  # a display aid: never a reason for the view to fail
        return None


def checkout_order_id(purchase_id: str) -> str:
    """Pivota's order reference for a checkout-path purchase (the token's `external_transaction_id`):
    deterministic from the purchase id. A dot every 8 characters of the id's hex, so no run of digits
    is long enough to read as a card number (the ledger refuses one in `order_id`)."""
    prefix, _, hexpart = str(purchase_id).partition("_")
    chunks = ".".join(hexpart[i:i + 8] for i in range(0, len(hexpart), 8))
    return f"{CHECKOUT_ORDER_ID_PREFIX}{prefix}_{chunks}"


async def _lock_checkout_order(s: _Step) -> str:
    """Lock the order for the checkout path (see the module docstring), then run the token step on it."""
    try:
        ceiling, source = checkout_ceiling(s.row)
    except CeilingRefused as refusal:
        if refusal.refused:
            moved = await ledger.transition_as_holder(
                s.id, s.worker, from_states=["quoting"], to_state="refused", refusal_reason=refusal.code)
            return await _settled(s, moved, "refused")
        return await _token_failed(s, "quoting", refusal.code)
    moved = await ledger.lock_checkout_order_as_holder(
        s.id, s.worker, order_id=checkout_order_id(s.id), quoted_total_minor=ceiling, ceiling_source=source)
    if moved is None:
        return await _settled(s, None, "lost")
    s.row = moved
    return await _quoting(s)


def _checkout_idempotency_key(purchase_id: str) -> str:
    """Deterministic per purchase: a repeated setup for one purchase is one checkout at the provider."""
    return f"pvt-{purchase_id}-checkout"


def _checkout_setup(row: Mapping[str, Any]) -> Optional[a2a_rail.CheckoutSetup]:
    """What the checkout needs from the row (the address in the door's vocabulary, mapped onto the
    checkout skill's), or None when it is incomplete. Never logged: it is the buyer's contact."""
    address = row.get("shipping_address")
    if not isinstance(address, Mapping) or not row.get("buyer_email") or not row.get("checkout_url"):
        return None
    if not a2a_markets.address_matches_currency(address, row.get("currency")):
        return None  # never relayed with another market's address (the token step refuses it first)
    candidate = {
        "email": row.get("buyer_email"),
        "first_name": address.get("firstName"),
        "last_name": address.get("lastName"),
        "phone": address.get("phone"),
        "country": str(address.get("country") or "").strip().upper() or None,
        "address1": address.get("addressLine1"),
        "address2": address.get("addressLine2"),
        "city": address.get("city"),
        "state": address.get("region"),
        "zip_code": address.get("postalCode"),
    }
    shipping = a2a_rail.checkout_shipping({k: v for k, v in candidate.items() if v not in (None, "")})
    if shipping is None:
        return None
    return a2a_rail.CheckoutSetup(
        checkout_url=str(row["checkout_url"]), shipping=shipping,
        cardholder_name=f"{shipping['first_name']} {shipping['last_name']}",
        idempotency_key=_checkout_idempotency_key(str(row["id"])),
        ceiling_minor=row.get("quoted_total_minor") if isinstance(row.get("quoted_total_minor"), int) else None,
        currency=str(row.get("currency") or "").strip().upper(),
    )


#: What of the checkout's `shipping` the buyer is shown before they approve: the name and the address. Never the email
#: or the phone.
SHIP_TO_FIELDS = ("first_name", "last_name", "address1", "address2", "city", "state", "zip_code", "country")


def checkout_ship_to(row: Mapping[str, Any]) -> Optional[Dict[str, str]]:
    """The name and address the checkout would be sent, or None when it could not be sent at all. Read FROM
    `_checkout_setup`'s own answer, so what the buyer is shown before they approve is what goes to the store."""
    setup = _checkout_setup(row)
    return None if setup is None else {k: setup.shipping[k] for k in SHIP_TO_FIELDS if k in setup.shipping}


#: A limit draw read back as issued whose purchase then failed the seller or run-condition check: never relayed, held
#: for a person (its capacity is given back and its child token revoked, vic_autodraw). PR 4's settled decision 2.
LIMIT_DRAW_UNSPENT = "limit_draw_unspent"
#: A limit purchase in a state the fence makes impossible (a confirmed card or a token with the limit, the token step
#: reached, a draw's write on a row that no longer waits, a relay with no write): held for a person, never re-parked
#: as a plain wait (a2a_rail_worker review, PR 4).
LIMIT_FENCE_HELD = "vic_limit_fence_held"
#: A code's segment that means a person decides (the checkout's and the VIC step's own sets come with it).
_HELD_SEGMENTS = frozenset({MONEY_RESULT_SEEN, "pending_write_unreconcilable", "vic_order_mismatch",
                            LIMIT_DRAW_UNSPENT, LIMIT_FENCE_HELD})


def held_for_a_person(row: Mapping[str, Any]) -> bool:
    """Nobody goes on with this row without a person: a money answer, a write a crashed step left (said in the code, or not yet),
    a checkout's or a VIC order's hold. By the code and the write alone, whatever the state. Pure."""
    code = str(row.get("last_error_code") or "")
    segments = set(code.split(":"))
    return (bool(segments & (_HELD_SEGMENTS | _VIC_HOLD_CODES | held_checkout_codes())) or code.endswith(HELD_WAIT)
            or (bool(row.get("pending_write")) and _last_code(row) == "worker_error"))


#: The order goes out in the step that moves the purchase to `paying`: a store read, then the confirm. That step is over long
#: before this; a row that still says so has lost its worker.
PLACING_STEP_SECONDS = 90


def placing_now(row: Mapping[str, Any], now: Optional[datetime] = None) -> bool:
    """The order is going out this moment: a worker holds the row and moved it to `paying` in this very claim. The hold code of
    that move (`_setup_answer`) speaks for a step that never comes back, not for one that is running. For what a buyer or an
    agent is SHOWN only: every write still takes the row as held. Pure."""
    entered, claimed = _aware(row.get("state_entered_at")), _aware(row.get("claimed_at"))
    return (row.get("state") == "paying" and row.get("last_error_code") == CHECKOUT_CONFIRM_PENDING_CHECK
            and row.get("claimed_by") is not None and entered is not None and claimed is not None and entered >= claimed
            and ((now or _now()) - entered).total_seconds() < PLACING_STEP_SECONDS)


#: Another purchase by the same buyer for the same store item was paid, or may have been: this one ends, nothing sent.
DUPLICATE_PURCHASE = "duplicate_purchase"
#: ... or its payment is going out right now: this one waits a tick and looks again.
DUPLICATE_PURCHASE_WAIT = "duplicate_purchase_wait"


def _sending_now(row: Mapping[str, Any]) -> bool:
    """A worker holds the row and wrote its payment write in this very claim: the answer is still to come. Not a write an
    earlier step left (older than the claim), and not by the code, which keeps the word of an earlier error. Pure."""
    written, claimed = _aware(row.get("pending_write_at")), _aware(row.get("claimed_at"))
    return (row.get("claimed_by") is not None and row.get("pending_write") in _PAYMENT_WRITES
            and written is not None and claimed is not None and written >= claimed)


def may_be_paid(row: Mapping[str, Any]) -> bool:
    """The buyer was charged for this purchase, or nobody can say that they were not. Pure.

    `paying` and `completed`; a money answer; and a row held for a person once something of its payment exists (a token, a
    VIC order, or a payment write nobody saw answered). A row held over a card page, or over a token request that left no
    token, has charged nobody: only a relayed token pays. (`order_id` alone says nothing: on this path it is our own.)"""
    if row.get("state") in ("paying", "completed"):
        return True
    if MONEY_RESULT_SEEN in str(row.get("last_error_code") or "").split(":"):
        return True
    if _sending_now(row):
        return False  # most often a poll of a purchase nobody approved yet; its answer decides, a moment later
    return held_for_a_person(row) and bool(
        row.get("payment_token_id") or _rail_order_id(row)
        or row.get("pending_write") in _PAYMENT_WRITES | {VIC_SUBMIT, VIC_AUTHORIZATION})


async def purchase_in_progress(
    *, agent_id: str, owner: str, merchant_domain: str, checkout_url: str, product_key: str,
    variant_title: Optional[str],
) -> Optional[str]:
    """For the create door, inside the transaction that writes the new purchase: the id of the buyer's purchase of this
    item that may be paid already, else None. One that only waits for its buyer does not count: it can be replaced."""
    item = purchase_item.item_of({"merchant_domain": merchant_domain, "checkout_url": checkout_url,
                                  "product_key": product_key, "variant_title": variant_title})
    await ledger.lock_buyer(agent_id, owner)
    for other in await ledger.buyer_purchases(agent_id, owner):
        if may_be_paid(other) and purchase_item.item_of(other) == item:
            return str(other["id"])
    return None


async def _mark_payment_write(s: _Step, action: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """The write-ahead of a send that can lead to a payment: `(the row, "")` to send, or `(None, the step's outcome)`.

    The buyer's other purchases of the same item are read under the same lock as the write, so two purchases opened
    before either was approved cannot both send: the create door never saw a payment for either."""
    row = s.row
    agent_id, owner = str(row["agent_id"]), str(row["agent_user_ref_hash"])
    item = purchase_item.item_of(row)
    marked = None
    async with ledger.database.transaction():
        await ledger.lock_buyer(agent_id, owner)
        others = [other for other in await ledger.buyer_purchases(agent_id, owner, purchase_id=s.id)
                  if purchase_item.item_of(other) == item]
        paid = next((str(other["id"]) for other in others if may_be_paid(other)), None)
        sending = next((str(other["id"]) for other in others if other.get("pending_write") in _PAYMENT_WRITES), None)
        if paid is None and sending is None:
            marked = await ledger.mark_pending_write(s.id, s.worker, action)
    if paid is not None:
        logger.warning("a2a_rail_worker: duplicate purchase=%s of=%s; ended, nothing sent", s.id, paid)
        if row["state"] == "awaiting_authorization":
            return None, await _token_failed(s, "awaiting_authorization", DUPLICATE_PURCHASE)
        # The limit's draw, in `quoting`: no order and no token exist yet, so `refused` is true.
        moved = await ledger.transition_as_holder(
            s.id, s.worker, from_states=["quoting"], to_state="refused", refusal_reason=DUPLICATE_PURCHASE)
        return None, await _settled(s, moved, "refused")
    if sending is not None:
        logger.warning("a2a_rail_worker: another purchase of the item is being sent purchase=%s other=%s; held", s.id, sending)
        await s.release(pace.retry(s.id, POLL_RETRY), DUPLICATE_PURCHASE_WAIT)
        return None, DUPLICATE_PURCHASE_WAIT
    return (marked, "") if marked is not None else (None, "lost")


#: Codes an ended purchase carries when a token may have been issued whose id we never kept (or could not keep).
_TOKEN_UNSEEN_CODES = frozenset({
    "token_request_unresolved", "reconcile_exhausted", "approval_page_invalid", "token_answer_unrecognised",
    "token_id_unstorable", "buyer_approval_missing",
})


def token_requested(row: Mapping[str, Any]) -> bool:
    """A payment token was, or may have been, issued for this purchase: its id is on the row, a token write is
    pending, or the purchase ended on a token answer we could not read or keep. It names nothing of the token. May say
    yes where none was issued (the words that go with it say "if"); never no where one is on the row."""
    # The current enablement of a write cannot rule out a token from an earlier attempt.
    if row.get("payment_token_id") or row.get("pending_write") in _TOKEN_WRITES:
        return True
    segments = [str(row.get(c) or "").split(":")[0] for c in ("last_error_code", "refusal_reason")]
    return any(code in _TOKEN_UNSEEN_CODES for code in segments)


def _checkout_inputs(s: _Step) -> Optional[a2a_rail.CheckoutSetup]:
    """The setup to relay the token with, or None: the checkout dial is off (the token step then runs
    exactly as it did before the checkout existed), or the contact is incomplete."""
    if not a2a_rail.checkout_step_enabled():
        return None
    return _checkout_setup(s.row)


def _checkout_held(row: Mapping[str, Any]) -> bool:
    return _last_code(row) in _CHECKOUT_HOLD_CODES


def _is_checkout_order(row: Mapping[str, Any]) -> bool:
    """A purchase the checkout step moved to `paying`: a token path row (it has a token id) that is not a
    VIC order. Only `_setup_answer` moves a token path row to `paying`."""
    return (row.get("state") == "paying" and (bool(row.get("payment_token_id")) or ledger.limit_mode(row))
            and _rail_order_id(row) is None)


def _checkout_schema_ready(row: Mapping[str, Any]) -> bool:
    """The claimed row carries every checkout column (a row is read with SELECT *): the schema is healed."""
    return all(column in row for column in _CHECKOUT_COLUMNS)


def _definitely_cancelled(result: Any) -> bool:
    """The cancel's answer says the flow ended with nothing submitted: a card answer with no sign of a
    submission (no `checkout.await` / `checkout.result` card) and no error card. Prose is NOT definite
    (a2a_rail rule 3): a text-only answer is held like any other."""
    if not getattr(result, "ok", False) or _card_code_echoed(result):
        return False  # an answer that echoed a card code is not a definite cancel: held
    return result.card("checkout.await") is None and result.card("checkout.result") is None


def _credential_rule(value: str) -> Optional[str]:
    """Which rule says the order id may be the card or the token echoed back (`luhn_run`, `cryptogram_shape`),
    or None. Narrow on purpose: a match costs only the stored reference, never the completion."""
    if any(a2a_rail._luhn(m.group(0)) for m in _DIGIT_RUN_RE.finditer(value)):
        return "luhn_run"
    data = value.rstrip("=")
    if (_CRYPTOGRAM_SHAPE_RE.match(value) and re.search(r"[A-Z]", value) and re.search(r"[a-z]", value)
            and re.search(r"[0-9]", value) and (value.endswith("=") or "+" in data or "/" in data)
            and _BASE64_ALPHABET.index(data[-1]) % 4 == 0):
        return "cryptogram_shape"
    return None


def _status_says_paid(status: str) -> bool:
    """Whether an unrecognised result status says payment happened (`_PAYMENT_DONE_WORDS`), read word by word."""
    words = [w for w in re.split(r"[^a-z0-9]+", str(status or "").lower()) if w]
    for i, word in enumerate(words):
        if i and words[i - 1] in _PAYMENT_NEGATORS:
            continue
        if word in _PAYMENT_DONE_WORDS or (word == "reached" and i and words[i - 1] == "payment"):
            return True
    return False


def _card_shaped(value: str) -> bool:
    return _credential_rule(value) is not None


#: Whether a card's amounts cannot be verified against a ceiling (services/payment_orchestration/checkout_amounts).
confirm_card_refused = checkout_amounts.confirm_card_refused


def _lock_valid(row: Mapping[str, Any]) -> bool:
    """The order lock the token is minted from: a non-empty order reference and a positive ceiling."""
    order_id, ceiling = row.get("order_id"), row.get("quoted_total_minor")
    return (
        isinstance(order_id, str) and bool(order_id.strip())
        and isinstance(ceiling, int) and not isinstance(ceiling, bool) and ceiling > 0
    )


async def _hold_before_paying(s: _Step, resolves: Optional[str], code: str) -> str:
    """Hold a purchase whose setup may have checked out: moved to `paying` (never swept; `_checkout_paying`
    parks a held row unread) with the hold code, resolving the write held across the relay."""
    logger.error("a2a_rail_worker: checkout held for a human purchase=%s code=%s", s.id, code)
    moved = await ledger.transition_as_holder(
        s.id, s.worker, from_states=["awaiting_authorization"], to_state="paying", resolves_write=resolves,
        last_error_code=code)
    await _settled(s, moved, code)
    return code


async def _checkout_hold(s: _Step, code: str, *, status_url: Optional[str] = None,
                         order: Optional[Mapping[str, Any]] = None) -> str:
    """Hold a checkout for a human: logged once, and on every later tick parked unread. Any pending write
    stays (a confirm whose answer nobody saw is never resent). `order`: a paid order's facts (`_held_order`), kept with
    the hold. The code is written BARE: an approval
    schedule's `paid_sent:` prefix belongs to `awaiting_authorization`, not to a held checkout."""
    logger.error("a2a_rail_worker: checkout held for a human purchase=%s code=%s", s.id, code)
    released = await seller_proof.release_claim(
        s.id, s.worker, next_poll_at=_later(POLL_PARKED), last_error_code=code, held_status_url=status_url,
        held_order=order)
    if released is not None:
        await offer_payments.observe("a2a", s.id, "held")
    return code


async def _checkout_failed(s: _Step, code: str, *, resolves: Optional[str] = None) -> str:
    if resolves is not None:
        await ledger.clear_pending_write(s.id, s.worker, resolves)
    moved = await ledger.transition_as_holder(
        s.id, s.worker, from_states=["paying"], to_state="failed", last_error_code=code)
    if moved is not None:
        await offer_payments.observe("a2a", s.id, "failed")
    return await _settled(s, moved, "failed")


async def _token_approved(s: _Step, *, resolves: Optional[str], relay: Any) -> str:
    """The buyer approved: the token is ACTIVE. Without the checkout step, nothing can pay. With it, the
    relay's setup answer decides. `resolves` is the write held across the relay."""
    if relay is None:
        if not a2a_rail.checkout_step_enabled():
            return await _pay_step_unavailable(s, resolves=resolves)
        # The dial is on but the setup could not be built (checked again here: the contact may have gone).
        code = SHIPPING_MARKET_MISMATCH if _market_mismatch(s.row) else CHECKOUT_CONTACT_INCOMPLETE
        return await _token_failed(s, "awaiting_authorization", code, resolves=resolves)
    if relay.refused == "cart_unavailable":
        # A timeout can leave a merchant cart behind. Never expose a retry window.
        if getattr(relay, "store_reason", None) is not None:
            await _store_verdict(s, relay.store_reason)
        moved = await ledger.transition_as_holder(
            s.id, s.worker, from_states=["awaiting_authorization"], to_state="failed",
            last_error_code="guest_cart_unavailable", resolves_write=resolves)
        return await _settled(s, moved, "failed")
    if relay.refused is not None:
        # This purchase's ACTIVE token, in a shape the checkout card cannot be made from: nothing was sent.
        logger.warning("a2a_rail_worker: approved token not relayable purchase=%s reason=%s", s.id, relay.refused)
        return await _token_failed(
            s, "awaiting_authorization", f"checkout_card_unavailable:{relay.refused}"[:64], resolves=resolves)
    if relay.checkout is None:
        # ACTIVE, but not as a token result naming this token (an await card says only its status): there
        # is no token to relay. The id stays on the row as an orphan for the void.
        return await _token_failed(s, "awaiting_authorization", CHECKOUT_TOKEN_UNAVAILABLE, resolves=resolves)
    return await _setup_answer(s, resolves, relay.checkout)


async def _setup_answer(s: _Step, resolves: Optional[str], setup: Any) -> str:
    """The checkout's answer to the setup that carried the token. Nothing has been submitted yet."""
    if getattr(setup, "kind", None) == "money_result":
        return await _unresolved_write(s, resolves or CHECKOUT_SETUP_ACTION, setup)
    if refusal := _mc_refusal(setup):
        return await _token_failed(s, "awaiting_authorization", refusal, resolves=resolves)
    # A refusal beside a checkout card is an error card here: no branch below acts on it, so it ends in the last hold.
    confirm = setup.card("checkout.confirm") if setup.ok else None
    if confirm is not None and "confirm" in confirm.action_ids():
        # The move to `paying` writes a HOLD code: only the confirm's own answer (in this step) replaces it.
        # A step cut, or a lease lost, from here on leaves the row held: no later tick may confirm it.
        moved = await ledger.transition_as_holder(
            s.id, s.worker, from_states=["awaiting_authorization"], to_state="paying", resolves_write=resolves,
            last_error_code=CHECKOUT_CONFIRM_PENDING_CHECK)
        if moved is not None and moved.get("claimed_by") == s.worker:
            # Still held (a live state keeps the lease): checked and confirmed now, with this step's card.
            s.row = moved
            return await _checkout_confirm(s, setup)
        return await _settled(s, moved, CHECKOUT_CONFIRM_PENDING_CHECK)
    if setup.ok and (setup.card("checkout.await") is not None or setup.card("checkout.result") is not None):
        # A submission answering the setup (an idempotency replay, or a provider that checks out on its own):
        # the order may be in. Held, never failed.
        return await _hold_before_paying(s, resolves, CHECKOUT_SETUP_SUBMITTED)
    form = setup.card("checkout.setup") if setup.ok else None
    if form is not None:
        # The checkout asks for fields we did not send. The token cannot be had again to send them with.
        missing = form.data.get("missing_required")
        names = sorted(str(n) for n in missing if _FIELD_NAME_RE.match(str(n)))[:10] if isinstance(missing, list) else []
        logger.warning("a2a_rail_worker: checkout setup incomplete purchase=%s missing=%s", s.id, ",".join(names))
        return await _token_failed(s, "awaiting_authorization", CHECKOUT_SETUP_INCOMPLETE, resolves=resolves)
    if setup.ok:
        # Cards, with no confirm card and no sign of a submission: nothing was set up to confirm.
        return await _token_failed(s, "awaiting_authorization", CHECKOUT_SETUP_UNRECOGNISED, resolves=resolves)
    kind, status = setup.kind, getattr(setup, "http_status", None)
    if kind == "auth_failed" or (kind == "http_error" and status in _SETUP_REFUSED_4XX):
        # A definite refusal before anything was set up (validation, credentials, throttle; or nothing sent).
        return await _token_failed(s, "awaiting_authorization", _code("checkout_setup_refused", setup), resolves=resolves)
    # Unseen (5xx, timeout, garbled, text only), an error card, a 403 or another ambiguous 4xx (409, ...):
    # whether the provider went on to check out is unknown. Held, never failed (a failed purchase invites a
    # second real one).
    return await _hold_before_paying(s, resolves, CHECKOUT_SETUP_UNRESOLVED)


async def _cancel_checkout(s: _Step, fail_code: str) -> str:
    """Cancel a checkout that must not be confirmed, ONLY in the step that refused the confirm card or live proof
    (the confirm was never sent). Recorded first (`checkout.confirm#cancel`): a cancel cut or unseen is held,
    never followed by a confirm. Failed with `fail_code` only on a definite cancel."""
    if await ledger.mark_pending_write(s.id, s.worker, CHECKOUT_CANCEL_ACTION) is None:
        return "lost"
    cancelled = await s.send(CHECKOUT_CANCEL, context=s.checkout_context)
    if getattr(cancelled, "kind", None) == "money_result":
        return await _unresolved_write(s, CHECKOUT_CANCEL_ACTION, cancelled)
    if _definitely_cancelled(cancelled):
        return await _checkout_failed(s, fail_code, resolves=CHECKOUT_CANCEL_ACTION)
    # Already submitted, unseen, an error, prose: the order may be in. Held, the write kept.
    return await _checkout_hold(s, CHECKOUT_CANCEL_UNRESOLVED)


def setup_answer_refused(setup: Any, ceiling: Any, currency: Any) -> bool:
    """True when the setup's answer must not be confirmed: ANY of its cards (the confirm card and every
    sibling, e.g. a summary card) shows an amount `confirm_card_refused` cannot verify against `ceiling`,
    or the relay stripped a credential from it (a value it scrubbed is unknown: the card echoed the token).
    A purchase in another currency than USD: any card that shows anything money-like is refused
    (checkout_amounts.cards_refused_outside_usd: no non-USD shape is measured; the cards together are size-capped)."""
    if int(getattr(setup, "credential_fields_stripped", 0) or 0) > 0:
        return True
    if getattr(setup, "text_amounts_refused", False):
        # The answer's prose shows an amount we cannot verify (read in the transport; the text never leaves it).
        return True
    cards = list(getattr(setup, "cards", None) or [])
    if str(currency or "").upper() != "USD":
        if isinstance(ceiling, bool) or not isinstance(ceiling, int) or ceiling <= 0:
            return True  # no positive ceiling refuses, as in USD
        return checkout_amounts.cards_refused_outside_usd([card.data for card in cards])
    return not cards or any(confirm_card_refused(card.data, ceiling) for card in cards)


def _guest_card_ready(setup: Any, host: str) -> bool:
    """The guest-only setup must return one actionable card for this merchant.

    This binds the measured setup response before confirm. It does not imply
    that the issuer or the merchant has accepted the payment.
    """
    cards = [c for c in setup.cards if getattr(c, "component", None) == "checkout.confirm"]
    if len(cards) != 1 or "confirm" not in cards[0].action_ids():
        return False
    data = cards[0].data
    if not isinstance(data, Mapping):
        return False
    merchant, brand, last = data.get("merchant"), data.get("cardBrand"), data.get("cardLast4")
    # The storefront proof retains the page's exact host. Compare the same
    # single www alias on both sides without accepting a different subdomain.
    return bool(isinstance(merchant, str) and isinstance(host, str)
                and host.lower().removeprefix("www.") and not host.lower().startswith("www.www.")
                and merchant.lower().removeprefix("www.") == host.lower().removeprefix("www.")
                and isinstance(brand, str) and brand.strip() and isinstance(last, str)
                and re.fullmatch(r"[0-9]{4}", last)
                and not data.get("missing_required") and not data.get("errors")
                and not data.get("login_required") and data.get("guest_checkout", True) is True
                and data.get("card_available", True) is True)


def _guest_card_store_reason(setup: Any, host: str) -> Optional[str]:
    """Why `_guest_card_ready` failed, when the checkout's own card says the STORE refused: a sign-in, no guest
    checkout, no card. Only a card naming THIS purchase's merchant (`host`) speaks for it: a card for another
    merchant says nothing about ours, whatever it holds. Anything else (a missing brand or last4, missing fields,
    errors) is not the store's verdict and returns None."""
    cards = [c for c in getattr(setup, "cards", None) or [] if getattr(c, "component", None) == "checkout.confirm"]
    data = cards[0].data if len(cards) == 1 else None
    if not isinstance(data, Mapping):
        return None
    merchant = data.get("merchant")
    if (not isinstance(merchant, str) or not isinstance(host, str)
            or merchant.strip().lower().removeprefix("www.") != host.strip().lower().removeprefix("www.")):
        return None
    if data.get("login_required"):
        return "login_required"
    if data.get("guest_checkout", True) is False:
        return "no_guest_checkout"
    if data.get("card_available", True) is False:
        return "card_not_accepted"
    return None


async def _seller_cause_before_confirm(s: _Step) -> Optional[str]:
    """`_seller_cause`, read afresh. With the fast steps on, a check that could not be MADE (a store that did not answer in
    time, a spent store budget) is made once more, a moment later: the buyer has approved, nothing was submitted, and this
    is the one check whose missing answer ends the purchase. Only a check that passes lets the confirm go out."""
    cause = await _seller_cause(s)
    if cause == SELLER_CHECK_UNAVAILABLE and pace.enabled():
        logger.warning("a2a_rail_worker: seller check unreadable before the confirm purchase=%s; read once more", s.id)
        await asyncio.sleep(pace.CONFIRM_CHECK_AGAIN_SECONDS)
        cause = await _seller_cause(s)
    return cause


async def _checkout_confirm(s: _Step, setup: Any) -> str:
    """Submit the merchant's checkout, IN THE SETUP'S OWN STEP, after checking THIS step's setup answer (every
    card in it). A MONEY WRITE: recorded first, never resent on an answer from the provider."""
    recheck = (s.row.get("agenpaz_seller_id") is not None
               or str(s.row.get("product_key") or "").startswith(live_link.LIVE_PREFIXES))
    if recheck and (s.row.get("state") != "paying" or s.row.get("pending_write") or s.row.get("checkout_task_id")
                 or s.row.get("last_error_code") != CHECKOUT_CONFIRM_PENDING_CHECK):
        # Never re-enter a submitted or unresolved checkout. Recovery owns those rows.
        return "lost"
    if setup_answer_refused(setup, s.row.get("quoted_total_minor"), s.row.get("currency")):
        # A card of the setup's answer we cannot verify against the ceiling (money-like and not exactly a named
        # shape within it: services/payment_orchestration/checkout_amounts; a card too large to read; a value
        # the relay scrubbed): never confirmed. Cancelled instead; nothing has been submitted yet.
        logger.error("a2a_rail_worker: confirm card amount not within the ceiling purchase=%s; cancelling", s.id)
        return await _cancel_checkout(s, CHECKOUT_CONFIRM_TOTAL_REFUSED)
    if (str(s.row.get("product_key") or "").startswith(guest_cart.SESSION_PREFIX)
            and (not s.row.get("agenpaz_seller_id") or getattr(setup, "guest_session_verified", False) is not True)):
        return await _cancel_checkout(s, CHECKOUT_LIVE_PROOF_REFUSED)
    if s.row.get("agenpaz_seller_id") is not None and not _guest_card_ready(setup, s.row["merchant_domain"]):
        reason = _guest_card_store_reason(setup, s.row["merchant_domain"])
        if reason is not None:
            await _store_verdict(s, reason)
        return await _cancel_checkout(s, CHECKOUT_LIVE_PROOF_REFUSED)
    if recheck and await _seller_cause_before_confirm(s) is not None:
        # A slow setup can outlive the pre-relay proof. At this point setup is resolved and
        # confirm has NOT been journaled or sent. Only a definite cancel may end the attempt.
        return await _cancel_checkout(s, CHECKOUT_LIVE_PROOF_REFUSED)
    # NOTHING MONEY-LIKE on the card (the provider's measured confirm card has none: merchant, shipping,
    # cardLast4, cardBrand), or exactly a named shape within the ceiling: confirm. This rests on the token having been
    # minted for EXACTLY the ceiling, in the provider's units (`amount_cents == a2a_rail.token_amount_cents(
    # quoted_total_minor, currency)`, `_start_token`: the total itself, or x 100 for the yen): the provider
    # fixes the token's amount at mint and the scheme enforces it, so a merchant total above it cannot be
    # charged to this token. Pinned by tests/test_a2a_rail_checkout.py::
    # test_the_mint_carries_exactly_the_locked_ceiling_and_the_order_reference.
    if await ledger.mark_pending_write(s.id, s.worker, CHECKOUT_CONFIRM_ACTION) is None:
        return "lost"
    # The documented body: {} (no field of ours rides on the money write).
    started = _now()
    result = await s.send(CHECKOUT_CONFIRM, context=s.checkout_context)
    if getattr(result, "kind", None) == "auth_failed":
        # Our own token exchange failed: NOTHING was sent (the transport returns before the request). Once
        # more, in this step, with the same card check; the write-ahead still stands.
        started = _now()
        result = await s.send(CHECKOUT_CONFIRM, context=s.checkout_context)
    if getattr(result, "kind", None) == "auth_failed":
        # Still nothing sent: the write is resolved (nothing went out), the purchase held for a human.
        await ledger.clear_pending_write(s.id, s.worker, CHECKOUT_CONFIRM_ACTION)
        return await _checkout_hold(s, CHECKOUT_CONFIRM_NOT_SENT)
    # Auth retries before dispatch, token setup and polls are not submissions. Persist the
    # rail answer first and measure from the start of the actual confirm call.
    try:
        return await _confirm_answer(s, result)
    finally:
        await offer_payments.observe("a2a", s.id, "dispatched", occurred_at=started)


def _card_code_echoed(result: Any) -> bool:
    return int(getattr(result, "card_codes_scrubbed", 0) or 0) > 0


async def _confirm_answer(s: _Step, result: Any) -> str:
    action = CHECKOUT_CONFIRM_ACTION
    if getattr(result, "kind", None) == "money_result":
        return await _unresolved_write(s, action, result)
    if _card_code_echoed(result):
        # After the confirm: held, the write kept (never resent, never failed). The task id the answer named,
        # if it survived the scrub, is noted (without resolving the write) so a human has a task to look up.
        named = next((c.data.get("task_id") for c in (result.card("checkout.await"), result.card("checkout.result"))
                      if c is not None), None) if getattr(result, "ok", False) else None
        if isinstance(named, str) and named:
            try:
                await ledger.note_checkout_task_as_holder(s.id, s.worker, checkout_task_id=named)
            except ValueError:
                logger.warning("a2a_rail_worker: unstorable task id on a scrubbed confirm answer purchase=%s", s.id)
        return await _checkout_hold(s, CHECKOUT_ANSWER_SCRUBBED)
    if result.ok:
        final, waiting = result.card("checkout.result"), result.card("checkout.await")
        card = final or waiting
        task_id = card.data.get("task_id") if card is not None else None
        if not (isinstance(task_id, str) and task_id):
            # An answer that names no task: the order may be in. Held, the write kept.
            return await _checkout_hold(s, CHECKOUT_CONFIRM_UNRECOGNISED)
        try:
            moved = await ledger.record_checkout_task_as_holder(
                s.id, s.worker, checkout_task_id=task_id, resolves_write=action)
        except ValueError:
            return await _checkout_hold(s, CHECKOUT_TASK_INVALID)
        if moved is None:
            # Not held any more, or the write is not ours: the confirm stays pending for a human.
            return await _settled(s, None, "placing")
        s.row = moved
        if final is not None:
            return await _checkout_result(s, final, stripped=result.credential_fields_stripped)
        await s.release(pace.placing(s.id, POLL_CHECKOUT), CHECKOUT_PLACING)
        return "placing"
    # ONLY ONE ANSWER SAYS "NOT SUBMITTED": a validation 4xx (400, 422). Everything else that is not a task
    # is held, a 401 and a 429 included (the provider makes its own idempotency key per call, and no dedupe
    # of a resent confirm is measured; only our own token exchange failing, nothing sent, is retried, in
    # `_checkout_confirm`). Text only is held: prose is
    # not a shape to trust (a2a_rail rule 3), and "your order has been placed" is prose too.
    kind, status = result.kind, getattr(result, "http_status", None)
    if kind == "unexpected_text":
        return await _checkout_hold(s, CHECKOUT_CONFIRM_TEXT_ONLY)
    if kind == "error_card":
        # Not measured for a confirm: `recoverable` either way, the order may be in. The write is kept.
        return await _checkout_hold(s, CHECKOUT_CONFIRM_ERROR_CARD)
    if kind == "http_error" and status in _CONFIRM_NOT_ACCEPTED_4XX:
        # A validation refusal: the request was never accepted, so nothing was submitted.
        return await _checkout_failed(s, _code("checkout_confirm_refused", result), resolves=action)
    if kind == "http_error" and isinstance(status, int) and 400 <= status < 500:
        # A conflict or any other 4xx: it may mean the order is already in. Held, the write kept. A 409 means
        # (the provider, 11-18) the same idempotency key with a DIFFERENT body: our own bug, since the confirm is
        # deterministic per purchase. Holding is right; it is never resent and never looked up away.
        logger.error("a2a_rail_worker: confirm answered http_status=%s purchase=%s; held", status, s.id)
        return await _checkout_hold(s, CHECKOUT_CONFIRM_CONFLICT if status == 409 else CHECKOUT_CONFIRM_AMBIGUOUS_4XX)
    # Unseen (a 408 included: the transport reads it as outcome_unknown on a write): the order may be in. Never resent, and the poll and the lookup both need the task id that
    # this answer would have carried: held for a human, the write kept.
    return await _checkout_hold(s, CHECKOUT_CONFIRM_UNRESOLVED)


async def _checkout_pending(s: _Step) -> str:
    """A checkout write nobody saw the answer to (the row holds it)."""
    row = s.row
    # Held rows stay unread, EXCEPT the placeholder hold of a move to `paying`: with a write outstanding it is
    # replaced below by the write's own hold code (still a hold, never a send).
    if _checkout_held(row) and _last_code(row) != CHECKOUT_CONFIRM_PENDING_CHECK:
        if _lookup_due(row):
            return await _checkout_lookup(s)
        await ledger.release_claim(s.id, s.worker, next_poll_at=_later(_lookup_wait(row)))
        return "checkout_held"
    action = str(row["pending_write"])
    if _last_code(row) == "worker_error":
        logger.error("a2a_rail_worker: pending write %s left by a crashed step purchase=%s", action, s.id)
        return await _hold_crashed_write(s)
    if (action in (CHECKOUT_SETUP_ACTION, CHECKOUT_RELAY_PAID_ACTION, LIMIT_RELAY_ACTION, MC_FETCH)
            and row.get("state") == "awaiting_authorization"):
        # A relay whose step ended unseen (cut by the scheduler's deadline, an instance kill, a lost lease):
        # the setup carrying the token may have gone out, and the provider may have checked out. Held,
        # never resent, never failed.
        return await _hold_before_paying(s, action, CHECKOUT_SETUP_UNRESOLVED)
    if action == CHECKOUT_CANCEL_ACTION:
        return await _checkout_hold(s, CHECKOUT_CANCEL_UNRESOLVED)
    return await _checkout_hold(s, CHECKOUT_CONFIRM_UNRESOLVED)


async def _checkout_paying(s: _Step) -> str:
    """A checkout in `paying` with no write pending: confirm it (not yet confirmed), or read its progress."""
    row = s.row
    if _checkout_held(row):
        if _lookup_due(row):
            return await _checkout_lookup(s)
        await ledger.release_claim(s.id, s.worker, next_poll_at=_later(_lookup_wait(row)))
        return "checkout_held"
    if not a2a_rail.checkout_step_enabled():
        # The kill switch: nothing sent or read. `paying` is never swept, so nothing ends it meanwhile.
        await s.release(POLL_PARKED, CHECKOUT_DISABLED)
        return "parked"
    if not _checkout_schema_ready(row):
        # Without the task column a recorded task would read as "not confirmed yet": nothing is sent.
        logger.error("a2a_rail_worker: checkout columns missing purchase=%s; parked", s.id)
        await s.release(POLL_PARKED, CHECKOUT_SCHEMA_INCOMPLETE)
        return "parked"
    entered = _aware(row.get("state_entered_at"))
    elapsed = (_now() - entered).total_seconds() if entered else 0.0
    task_id = row.get("checkout_task_id")
    if not task_id:
        # No task, no hold, no pending write: never left by the step itself (see CHECKOUT_PAYING_WITHOUT_TASK),
        # so something else cleared the hold. Whether a confirm went out cannot be proven here, and a cancel's
        # answer is too weak to end the purchase on: HELD, nothing sent.
        logger.error("a2a_rail_worker: checkout in paying with no task, hold or pending write purchase=%s", s.id)
        return await _checkout_hold(s, CHECKOUT_PAYING_WITHOUT_TASK)
    if elapsed > CHECKOUT_CEILING_SECONDS:
        return await _checkout_hold(s, CHECKOUT_RESULT_OVERDUE)
    if elapsed <= CHECKOUT_POLL_CAP_SECONDS:
        result = await s.send(CHECKOUT_POLL, {"task_id": task_id}, context=s.checkout_context)
        return await _checkout_progress(s, result, lambda: pace.placing(s.id, POLL_CHECKOUT))
    result = await s.send(CHECKOUT_LOOKUP, {"task_id": task_id}, context=s.lookup_context)
    return await _checkout_progress(s, result, lambda: POLL_LOOKUP)


def _paying_seconds(row: Mapping[str, Any]) -> float:
    entered = _aware(row.get("state_entered_at"))
    return (_now() - entered).total_seconds() if entered else 0.0


def _lookup_eligible(row: Mapping[str, Any]) -> bool:
    """A held checkout whose cause is an answer not seen (never one written after payment was reported:
    that outcome already says money moved), on the checkout path, in `paying`."""
    code = str(row.get("last_error_code") or "")
    return (
        row.get("state") == "paying" and code in _CHECKOUT_LOOKUP_CODES
        and code not in _CHECKOUT_PAYMENT_REACHED_CODES
        and a2a_rail.checkout_step_enabled() and _checkout_schema_ready(row)
        and _paying_seconds(row) <= CHECKOUT_LOOKUP_WINDOW_SECONDS
        # Counted write-ahead (migration 290); a row read without the column is never looked up.
        and "checkout_lookups" in row and int(row.get("checkout_lookups") or 0) < CHECKOUT_LOOKUP_MAX_TRIES
    )


def _lookup_due(row: Mapping[str, Any]) -> bool:
    """Eligible, and the backoff has run: the row is only claimed when `next_poll_at` (set by
    `_lookup_wait`) has passed, so a claim of an eligible row past the first delay is a due lookup."""
    return _lookup_eligible(row) and _paying_seconds(row) >= CHECKOUT_LOOKUP_FIRST_SECONDS


def _lookup_wait(row: Mapping[str, Any]) -> int:
    """Seconds until the next look at a held row: the backoff (the time in `paying` again, so lookups go at
    roughly 1, 2, 4, 8 ... minutes) while it is eligible, else the ordinary held park."""
    if not _lookup_eligible(row):
        return POLL_PARKED
    elapsed = _paying_seconds(row)
    if elapsed < CHECKOUT_LOOKUP_FIRST_SECONDS:
        return max(1, int(CHECKOUT_LOOKUP_FIRST_SECONDS - elapsed) + 1)
    return int(max(CHECKOUT_LOOKUP_FIRST_SECONDS, elapsed))


async def _checkout_lookup(s: _Step) -> str:
    """ONE read-only lookup of a held checkout by our idempotency key, in the lookup conversation. Never
    sends a write (`checkout.lookup#submit` is a read on the provider's side). Counted write-ahead first, so
    at most CHECKOUT_LOOKUP_MAX_TRIES ever go out per row, a crash mid-lookup included."""
    row = s.row
    code = str(row.get("last_error_code") or "")
    if await ledger.count_checkout_lookup_as_holder(s.id, s.worker, max_tries=CHECKOUT_LOOKUP_MAX_TRIES) is None:
        # The cap is reached (or the row is no longer ours): held for a human, nothing sent.
        await ledger.release_claim(s.id, s.worker, next_poll_at=_later(POLL_PARKED))
        return "checkout_held"
    result = await s.send(CHECKOUT_LOOKUP, {"task_id": _checkout_idempotency_key(s.id)}, context=s.lookup_context)
    if getattr(result, "kind", None) == "money_result":
        # The provider reported money moving in the lookup conversation: parked for good, like every other
        # read on this rail. The operator can never end it as not charged.
        logger.error("a2a_rail_worker: money-result card on a checkout lookup purchase=%s; parked for a human", s.id)
        return await _park_money_result(s)
    if _card_code_echoed(result):
        return await _checkout_hold(s, CHECKOUT_ANSWER_SCRUBBED)
    final = result.card("checkout.result") if getattr(result, "ok", False) else None
    waiting = result.card("checkout.await") if getattr(result, "ok", False) else None
    card = final or waiting
    task_id = card.data.get("task_id") if card is not None else None
    if card is None or not (isinstance(task_id, str) and task_id):
        # Not found, an error, prose, or an answer that names no task: still held, unchanged, and looked up
        # again on the backoff (or left for a human past the window or the cap).
        await ledger.release_claim(s.id, s.worker, next_poll_at=_later(_lookup_wait(row)))
        return "checkout_held"
    known = row.get("checkout_task_id")
    if known and known != task_id:
        return await _checkout_hold(s, CHECKOUT_TASK_MISMATCH)
    if not known:
        # N1 IS CLOSED BY "NO UNBOUND COMPLETION". The provider (11-19): a checkout task exists only after our
        # confirm, and a lookup answer echoes NOTHING we sent (no idempotency key, checkout URL or merchant;
        # its card_last4 names the card, not the purchase). So an answer for a task this row never recorded
        # from its own confirm answer cannot be verified as ours, whatever it says: it NEVER completes the
        # purchase, never records an order id or a total, never adopts or notes the task (a noted task would
        # make a later answer for it look like ours), never fails the purchase and never makes it "not
        # charged". The hold stays and the write is kept. An answer that says the checkout completed or
        # succeeded (`_answer_says_done`) moves the hold into the payment-reached set, which resolve-held
        # refuses: money may have moved for this purchase. Anything else stays held as it was and is looked
        # up again on the backoff, within the cap. Exact binding (an idempotency_key echo) comes back only in
        # its own review, once the provider confirms it.
        if _answer_says_done(card.data):
            logger.warning("a2a_rail_worker: held checkout lookup reported completion on an unbound task "
                           "purchase=%s code=%s; held as payment reached", s.id, code)
            return await _checkout_hold(s, CHECKOUT_PAYMENT_REACHED_UNCONFIRMED)
        logger.warning("a2a_rail_worker: held checkout lookup answered for an unbound task purchase=%s code=%s "
                       "found=%s; still held", s.id, code, "result" if final is not None else "await")
        await ledger.release_claim(s.id, s.worker, next_poll_at=_later(_lookup_wait(row)))
        return "checkout_held"
    if row.get("pending_write"):
        # The lookup answered for the write nobody saw: it is resolved (never resent).
        await ledger.clear_pending_write(s.id, s.worker, str(row["pending_write"]))
    logger.warning("a2a_rail_worker: held checkout looked up purchase=%s code=%s found=%s",
                   s.id, code, "result" if final is not None else "await")
    if final is not None:
        return await _checkout_result(s, final, stripped=result.credential_fields_stripped)
    # Not done yet: no longer held; the poll (by the recorded task id) goes on.
    await ledger.release_claim(
        s.id, s.worker, next_poll_at=_later(pace.placing(s.id, POLL_CHECKOUT)), last_error_code=CHECKOUT_PLACING)
    return "placing"


async def _checkout_progress(s: _Step, result: Any, wait: Callable[[], float]) -> str:
    """`wait`: the seconds until the next look, asked for only when there is one."""
    if getattr(result, "kind", None) == "money_result":
        return await _unresolved_write(s, _action(CHECKOUT_POLL), result)
    if _card_code_echoed(result):
        return await _checkout_hold(s, CHECKOUT_ANSWER_SCRUBBED)
    if not result.ok:
        await s.release(wait(), _code("checkout_read", result))
        return "rail_read_failed"
    final, waiting = result.card("checkout.result"), result.card("checkout.await")
    if final is not None:
        return await _checkout_result(s, final, stripped=result.credential_fields_stripped)
    if waiting is not None:
        if waiting.data.get("task_id") not in (None, s.row.get("checkout_task_id")):
            return await _checkout_hold(s, CHECKOUT_TASK_MISMATCH)
        await s.release(wait(), CHECKOUT_PLACING)
        return "placing"
    await s.release(pace.retry(s.id, POLL_RETRY), "checkout_answer_unrecognised")
    return "rail_read_failed"


def _result_status(data: Mapping[str, Any]) -> str:
    """A result's status, lower-cased: `status`, or `result_status` (the field the provider documents for a
    lookup's answer, 11-19). Both present and different: "" (unrecognised, so held)."""
    values = {str(data.get(key) or "").strip().lower() for key in ("status", "result_status") if data.get(key)}
    return values.pop() if len(values) == 1 else ""


#: The task LIFECYCLE states the provider documents (11-19: "on completed / failed" a lookup adds the result):
#: they say the task finished, never that it charged.
_CHECKOUT_LIFECYCLE_DONE_STATES = frozenset({"completed", "complete"})


def _answer_says_done(data: Mapping[str, Any]) -> bool:
    """Whether a checkout answer (bound or not) says the checkout succeeded or payment happened, read on the
    DOCUMENTED SIGNALS, the same way everywhere (the worker's unbound lookup, resolve-held's preview and its
    --apply): `success` true, or a `result_status` (or `status`) that says payment happened by the status
    rules (`_status_says_paid`: paid, completed, payment-reached, captured, chargeback, ...). `state` is the
    task's lifecycle, so "completed" alone is NOT done (a finished task that placed nothing is completed too);
    a state that itself names a payment (paid, captured, ...) still counts."""
    if data.get("success") is True:
        return True
    if any(_status_says_paid(str(data.get(key) or "")) for key in ("status", "result_status")):
        return True
    state = str(data.get("state") or "").strip().lower()
    return state not in _CHECKOUT_LIFECYCLE_DONE_STATES and _status_says_paid(state)


def _raw_order_id_absent(data: Mapping[str, Any]) -> bool:
    """True only when the RAW answer carries no order id: the `order_id` key is absent, or its value is None or
    exactly the empty string. NOT the normalised order id (`_checkout_result` turns a float, a dict or a list
    into ""): any other value, a whitespace string, "#", 0 or false included, may be an order and is not absent.
    Shared by the decline split and `answer_is_confirmed_decline`, so the two can never disagree."""
    if "order_id" not in data:
        return True
    value = data["order_id"]
    return value is None or (type(value) is str and value == "")


#: The other fields of a result that the provider fills only when an order went through (its documentation: the checkout
#: confirmation number, "available as soon as the order goes through", and the address of the store's order page).
_ORDER_SIGNS = ("confirmation_number", "order_status_url")


def _decline_unsure(data: Mapping[str, Any], *, stripped: int) -> str:
    """Why the system does not end the measured decline by itself; "" when it does. The switch is on (the owner's rule), and
    nothing else in the answer speaks of an order: the transport writes None over a value that looks like a card's, an order
    number that does included, so an answer it took anything from (`stripped`) decides nothing. The provider documents
    `payment-reached` with `success` false as: the order did not go through, usually because the payment was declined, and one
    may start over with another card. An outcome that it does not know has statuses of its own (`timeout`, `script-error`),
    which stay held. The caller has checked the task, the status, `success` and the order id. A name, never a value."""
    if os.getenv(A2A_RAIL_DECLINED_ENDS_ENV) != "1":
        return "switch_off"
    if stripped:
        return "value_removed"
    return next((name for name in _ORDER_SIGNS
                 if data.get(name) is not None and not (type(data[name]) is str and data[name] == "")), "")


#: Result statuses that state a decline in words. A `declined` status never reaches `_checkout_result`'s
#: payment-reached branch (it is unrecognised there); a bound lookup answer may carry one.
_CONFIRMED_DECLINE_STATUSES = frozenset({"payment-reached", "declined", "payment_declined", "card_declined"})


def answer_is_confirmed_decline(data: Mapping[str, Any], row: Optional[Mapping[str, Any]]) -> bool:
    """Whether a checkout answer CONFIRMS a decline for THIS row, for the decline close's lookup
    (a2a_rail_decline_close). Every condition must hold, else False:
      * BOUND: its task_id equals the task the row recorded from its own confirm answer;
      * `success` is exactly False;
      * its result status is payment-reached or a decline word (`_CONFIRMED_DECLINE_STATUSES`);
      * no order id in the raw answer (`_raw_order_id_absent`).
    NOT `_answer_says_done`: that reads payment-reached as paid, so the measured decline always reads done.
    A card-code echo is checked by the caller on the whole answer (a scrubbed answer is never a confirmation)."""
    if not isinstance(data, Mapping) or row is None:
        return False
    recorded = row.get("checkout_task_id")
    if not recorded or data.get("task_id") != recorded:
        return False
    if data.get("success") is not False:
        return False
    if _result_status(data) not in _CONFIRMED_DECLINE_STATUSES:
        return False
    return _raw_order_id_absent(data)


def _result_part(value: Any, data_currency: Any, row_currency: Any) -> Optional[int]:
    """Only a legacy marked spelling can stand on its own without the answer's currency."""
    if data_currency is None:
        return checkout_total_minor(value, row_currency)
    code = str(row_currency or "").upper()
    if code == "USD" and isinstance(value, float):
        return checkout_amounts.stated_usd_total_minor(value, data_currency)
    if not isinstance(value, str) or str(data_currency or "").upper() != code:
        return None
    if code != "USD" and code not in _TOTAL_RES:
        return None
    if re.fullmatch(r"[0-9]+(?:[.][0-9]{2})?", value):
        units, _, fraction = value.partition(".")
        if len(units) > 19:
            return None
        if code in ZERO_DECIMAL_CURRENCIES:
            return int(units) if fraction in ("", "00") else None
        return int(units) * 100 + int(fraction or 0)
    return checkout_total_minor(value, code)


def _stated_order_id(data: Mapping[str, Any]) -> str:
    """The store's order number a result states, "" when it states none this can read. A store's order NAME is often its
    number with a leading "#": the number is what is kept."""
    raw = data.get("order_id")
    order_id = str(raw).strip() if isinstance(raw, (str, int)) and not isinstance(raw, bool) else ""
    return order_id[1:].strip() if order_id.startswith("#") else order_id


def _stated_total(data: Mapping[str, Any], row_currency: Any) -> Optional[int]:
    """The total a result states, in minor units of the purchase's currency; None when it cannot be read, is in another
    currency, or a second field (`total_raw`) reads as another amount."""
    total = _result_part(data.get("total"), data.get("currency"), row_currency)
    raw = _result_part(data.get("total_raw"), data.get("currency"), row_currency)
    return None if raw is not None and raw != total else total


def checkout_result_parts(data: Mapping[str, Any], total: int, row_currency: Any) -> Optional[Tuple[int, int]]:
    """(shipping, tax) of a completed checkout's result, in minor units, kept ONLY when they reconcile:
    subtotal + shipping_fee + tax == the verified total exactly. A `tax` of null (MEASURED, 2026-12-09) or absent
    reads as no tax only inside that check. Anything unreadable, negative, or not adding up: None, and nothing is
    stored (the order still completes on its total; these are what the buyer page shows, never a check)."""
    subtotal = _result_part(data.get("subtotal"), data.get("currency"), row_currency)
    shipping = _result_part(data.get("shipping_fee"), data.get("currency"), row_currency)
    raw_tax = data.get("tax")
    tax = 0 if raw_tax is None else _result_part(raw_tax, data.get("currency"), row_currency)
    if subtotal is None or shipping is None or tax is None:
        return None
    if subtotal + shipping + tax != total:
        return None
    return shipping, tax


#: An amount: "11.99", "12", "11.5", "1,234.50", "20.0000". Zeros past the cents say nothing; any other digit there does.
_ITEM_AMOUNT = r"(?P<units>[0-9]{1,15}|[0-9]{1,3}(?:,[0-9]{3}){1,4})(?:[.](?P<fraction>[0-9]{1,2}0{0,4}))?"
#: The symbol several currencies share: it names one only beside the answer's own `currency`.
_SHARED_MARKS = {"JPY": ("¥", "￥")}


def _item_amount_re(currency: str, shared: bool) -> "re.Pattern[str]":
    """The purchase currency's own marks and code (with `shared`, its shared symbol too), before or after the amount, spaces
    anywhere between, and a footnote star. Any other mark or word beside the amount ("CA$" in a USD purchase) matches nothing."""
    own = {m for side in _TOTAL_MARKS.get(currency, (("US$", "USD"),)) for m in side}
    marks = "|".join(re.escape(m) for m in sorted(
        own | set(_SHARED_MARKS.get(currency, ("$",)) if shared else ()), key=len, reverse=True))
    return re.compile(rf"\s*(?:(?:{marks})\s*)*{_ITEM_AMOUNT}\s*(?:(?:{marks})\s*)*[*]?\s*", re.IGNORECASE)


_ITEM_AMOUNT_RES = {(currency, shared): _item_amount_re(currency, shared)
                    for currency in ("USD", *_TOTAL_MARKS) for shared in (False, True)}


def _item_subtotal(data: Mapping[str, Any], row_currency: Any) -> Optional[int]:
    """The result's item subtotal in minor units, or None. Called once the total was read in the purchase's currency.

    Read more freely than a total, because it is only ever compared for EQUALITY with a price we hold: a spelling read
    wrongly holds the purchase, it cannot pass it, while one left unread lets another item's price complete. A bare "$" or
    "¥" is read as the purchase's currency only when the answer's own `currency` says so (or it is a dollar purchase, whose
    total was read by the same mark). An amount that names another currency is never read."""
    value, code = data.get("subtotal"), str(row_currency or "").upper()
    read = _result_part(value, data.get("currency"), row_currency)
    if read is not None:
        return read
    pattern = _ITEM_AMOUNT_RES.get((code, code == "USD" or bool(data.get("currency"))))
    if pattern is None or str(data.get("currency") or code).upper() != code:
        return None
    if type(value) is int:
        value = str(value)
    elif type(value) is float:
        value = f"{value:.2f}"  # 20.000000000000004 is 20.00
    match = pattern.fullmatch(value) if type(value) is str and len(value) <= 128 else None
    if match is None:
        return None
    units, fraction = match.group("units").replace(",", ""), match.group("fraction") or ""
    if code in ZERO_DECIMAL_CURRENCIES:
        return None if fraction.strip("0") or len(fraction) > 2 else int(units)
    return int(units) * 100 + int(fraction[:2].ljust(2, "0"))


def checkout_item_price_matches(data: Mapping[str, Any], row: Mapping[str, Any]) -> Optional[bool]:
    """Whether the result's item subtotal is the item price the buyer approved; None when it cannot be read (missing,
    not a plain amount, or an amount that names another currency: nothing to compare, so no mismatch is claimed).

    The approved amount is a MAXIMUM (item, plus tax and shipping allowances), so "total within it" also passes a dearer
    or a cheaper item. The subtotal is the one field a result carries about the item itself (MEASURED 2026-12-09:
    subtotal "11.99" beside shipping_fee "9.99"), so it must equal the approved unit price times the quantity. A store's
    own automatic discount can also lower it, and nothing in a result tells the two apart: held for a human as well,
    unless the store's cart had already shown that very discount (`_less_its_store_discount`). A
    TOTAL below the right item price is no other item (an order discount, store credit): not this check's business.
    Same-priced options cannot be told apart here: that needs the store's own order record."""
    unit, quantity = row.get("our_price_minor"), row.get("quantity")
    subtotal = _item_subtotal(data, row.get("currency"))
    if (subtotal is None or type(unit) is not int or unit <= 0 or type(quantity) is not int or quantity <= 0):
        return None
    return subtotal == unit * quantity


async def _less_its_store_discount(s: _Step, data: Mapping[str, Any]) -> bool:
    """Whether a lower item subtotal is the approved price less EXACTLY what the store took off this item's own cart
    before the card was used (guest_cart, STORE_DISCOUNT). Any other lower price may still be another item's."""
    full = s.row["our_price_minor"] * s.row["quantity"]
    subtotal = _item_subtotal(data, s.row.get("currency"))
    if subtotal is None or subtotal >= full:
        return False
    discount = await guest_cart.store_discount(s.id, s.row["our_price_minor"], s.row["quantity"])
    return discount > 0 and subtotal == full - discount


def _store_type(row: Mapping[str, Any]) -> str:
    key = str(row.get("product_key") or "")
    return ("shopify" if key.startswith(live_link.PREFIX)
            else "storefront" if key.startswith(live_link.OTHER_PREFIX) else "other")


def _held_order(order_id: str, withheld: Optional[str], total: int, parts: Optional[Tuple[int, int]]) -> Dict[str, Any]:
    """What a paid order's hold keeps, for the person who settles it: the store's order number (never one that may be the
    card, and not one the ledger refuses), the verified total, and shipping and tax when they add up to it."""
    kept: Dict[str, Any] = {"final_total_minor": total}
    if parts is not None:
        kept.update(shipping_minor=parts[0], tax_minor=parts[1])
    try:
        kept["merchant_order_id"] = None if withheld is not None else ledger._rail_ref(order_id, "merchant_order_id")
    except ValueError:
        kept["merchant_order_id"] = None
    return kept


def _log_item_price_unread(s: _Step, data: Mapping[str, Any]) -> None:
    """One line per order completed with no readable item price, so they can be counted by card and by store type. The
    subtotal's type and shape (digits masked, never the amount), as for an unread total."""
    logger.warning("a2a_rail_worker: checkout completed without an item price purchase=%s subtotal_type=%s "
                   "subtotal_shape=%s card=%s store=%s", s.id, type(data.get("subtotal")).__name__,
                   value_shape(data.get("subtotal")), s.row.get("card_network") or "-", _store_type(s.row))


async def _checkout_result(s: _Step, card: Any, *, stripped: int) -> str:
    """The merchant's answer, as the provider reports it. Both confirmed and payment-reached need success and an order id.
    Completed only when the total is verified and the item subtotal is not another price than the approved item's
    (`checkout_item_price_matches`); one that cannot be read completes and is logged. `shipping_fee` and `tax` are read
    only to keep them for the buyer page, and only when they add up to the total with the subtotal
    (`checkout_result_parts`). Fields this does not read (errors, duration_ms, card_last4) are ignored and never stored.
    `stripped`: how many values the transport removed from the answer because they look like a card's."""
    data = card.data
    if not s.row.get("checkout_task_id") or data.get("task_id") != s.row.get("checkout_task_id"):
        return await _checkout_hold(s, CHECKOUT_TASK_MISMATCH)
    status = _result_status(data)
    order_id = _stated_order_id(data)
    if status in ("payment-reached", "confirmed"):
        if status == "payment-reached" and data.get("success") is False and _raw_order_id_absent(data):
            # The measured decline: payment reached, success EXACTLY false, no order id in the RAW answer.
            unsure = _decline_unsure(data, stripped=stripped)
            if not unsure:
                logger.warning("a2a_rail_worker: payment declined at the store, purchase ended purchase=%s card=%s store=%s", s.id,
                               s.row.get("card_network") or "-", _store_type(s.row))
                return await _checkout_failed(s, CHECKOUT_PAYMENT_DECLINED)
            # Off, or a sign of an order beside it: a payment-reached hold, until the provider confirms the decline in writing.
            logger.warning("a2a_rail_worker: decline not ended purchase=%s because=%s", s.id, unsure)
            return await _checkout_hold(s, CHECKOUT_PAYMENT_REACHED_DECLINED)
        if data.get("success") is not True:
            # Payment reached, but not reported a success (success missing, or an order id of any shape): a
            # charge may exist.
            return await _checkout_hold(s, CHECKOUT_PAYMENT_REACHED_UNCONFIRMED)
        withheld = _credential_rule(order_id)
        url = _merchant_status_url(s, data.get("order_status_url"), withheld=order_id if withheld else "")
        if not order_id:
            # The checkout reached the payment gateway but the merchant gave no order: a declined card
            # looks like this, and so might a charge whose order page failed. Not completed; a human checks.
            logger.error("a2a_rail_worker: checkout reached payment with no order id purchase=%s errors=%s",
                         s.id, len(data.get("errors") or []) if isinstance(data.get("errors"), list) else 0)
            return await _checkout_hold(s, CHECKOUT_PAYMENT_NO_ORDER, status_url=url)
        if withheld is not None:
            # The order id may be the card or the token echoed back: the order still completes (the merchant
            # placed it), but the reference is NEVER stored. The rule and the length only, never the value.
            logger.error("a2a_rail_worker: order reference withheld purchase=%s rule=%s length=%s",
                         s.id, withheld, len(order_id))
        total = _stated_total(data, s.row.get("currency"))
        approved = s.row.get("quoted_total_minor")
        if total is None or total <= 0 or not isinstance(approved, int) or isinstance(approved, bool):
            # COMPLETED ONLY ON A VERIFIED TOTAL. Unreadable, another currency ("€230.00", "CA$250.00",
            # "$250.00 CAD"), a bare amount without currency, or $0.00 (on a positive ceiling more likely a misread than a
            # free order): the ceiling cannot be checked. Held for a human. The SHAPE of what was sent is logged
            # (digits masked, never the amount), so the next unread spelling can be added from a measurement.
            logger.warning("a2a_rail_worker: checkout total unverified purchase=%s total_type=%s total_shape=%s "
                           "currency_type=%s currency_shape=%s", s.id, type(data.get("total")).__name__,
                           value_shape(data.get("total")), type(data.get("currency")).__name__,
                           value_shape(data.get("currency")))
            return await _checkout_hold(s, CHECKOUT_TOTAL_UNVERIFIED, status_url=url)
        if total > approved:
            # The scheme holds the token to its amount, but a merchant total above it must be noticed.
            return await _checkout_hold(s, CHECKOUT_TOTAL_OVER_APPROVED, status_url=url)
        item_price = checkout_item_price_matches(data, s.row)
        parts = checkout_result_parts(data, total, s.row.get("currency"))
        if item_price is False and await _less_its_store_discount(s, data):
            item_price = True
        if item_price is False:
            # Which way, never an amount: a lower subtotal is most often the store's own discount.
            higher = _item_subtotal(data, s.row.get("currency")) > s.row["our_price_minor"] * s.row["quantity"]
            logger.warning("a2a_rail_worker: checkout item price differs purchase=%s subtotal_is=%s", s.id,
                           "higher" if higher else "lower")
            kept = _held_order(order_id, withheld, total, parts)
            return await _checkout_hold(s, CHECKOUT_ITEM_PRICE_MISMATCH, status_url=url, order=kept)
        code = CHECKOUT_ORDER_REFERENCE_WITHHELD if withheld is not None else None
        kept = {"shipping_minor": parts[0], "tax_minor": parts[1]} if parts is not None else {}
        if url:
            kept["merchant_order_status_url"] = url
        try:
            moved = await ledger.transition_as_holder(
                s.id, s.worker, from_states=["paying"], to_state="completed",
                merchant_order_id=None if withheld is not None else order_id, final_total_minor=total,
                last_error_code=code, **kept)
        except ValueError:
            # An order reference we will not store. The order is in: completed, without it, and said so.
            moved = await ledger.transition_as_holder(
                s.id, s.worker, from_states=["paying"], to_state="completed",
                final_total_minor=total, last_error_code=CHECKOUT_ORDER_REFERENCE_INVALID, **kept)
        if moved is not None:
            if item_price is None:
                _log_item_price_unread(s, data)
            elif total < s.row["our_price_minor"] * s.row["quantity"]:
                logger.warning("a2a_rail_worker: checkout completed below its item price purchase=%s card=%s store=%s",
                               s.id, s.row.get("card_network") or "-", _store_type(s.row))
            await offer_payments.observe("a2a", s.id, "rail_completed",
                                         amount_minor=total, currency=s.row.get("currency"))
        return await _settled(s, moved, "completed")
    if status in _CHECKOUT_NOT_SUBMITTED:
        if data.get("success") is not False:
            # "Not submitted" with `success` true (or missing): a contradictory answer. Held.
            return await _checkout_hold(s, CHECKOUT_RESULT_UNRECOGNISED)
        if status in _CHALLENGE_KINDS:
            # ADR-030 D11: the merchant challenged the rail's agent. Recorded before the purchase ends.
            await _record_challenge(s, status)
        if status == "pay-disabled":
            # The store's checkout would not take payment: its verdict, not ours.
            await _store_verdict(s, "checkout_pay_disabled")
        return await _checkout_failed(s, f"checkout_{status.replace('-', '_')}")
    if status in _CHECKOUT_UNKNOWN:
        return await _checkout_hold(s, _CHECKOUT_UNKNOWN[status])
    if _status_says_paid(status):
        # A status we do not know that speaks of payment or completion ("paid", "payment_reached",
        # "completed"): a charge may exist. Held as payment-reached: an operator never ends it as not charged.
        return await _checkout_hold(s, CHECKOUT_PAYMENT_REACHED_UNCONFIRMED)
    return await _checkout_hold(s, CHECKOUT_RESULT_UNRECOGNISED)


# ── THE LIMIT DRAW (reusable Visa limits, PR 4; dark: AGENPAS_VIC_CHECKOUT_ENABLED) ───────────────────────
#
# A purchase paid from the buyer's reusable Visa limit (`payment_mode = 'limit'`, the fence: db/a2a_rail_ledger, "THE
# LIMIT FENCE") never gets the rail's one-time token: `_quoting` sends it here, `_start_token` refuses it. The draw is
# PR 5c's (services/payment_orchestration/vic_autodraw: `eligible`, `draw`); this module only calls through it.
#
#   THE RULE: every draw needs the buyer's own tap. The worker never chooses a limit for a purchase and never draws
#                           on its own: only the buyer's choice ("Set a spending limit", vic_checkout.choose_limit, on
#                           the purchase page) puts a row in limit mode, and `eligible(row)` is True only once the
#                           buyer's own proof for THIS draw is recorded (PR 5c's to implement; here always False).
#   quoting, no limit       -> parked for the buyer's card choice, as before. Nothing about a limit is asked.
#   quoting, limit          -> the buyer chose "Set a spending limit". Not `eligible` yet (the buyer's proof for this
#                           draw is not there): released untouched, asked again on the card-choice poll, so the row
#                           stays exactly as the saved-card review read it. Eligible: THE DRAW.
#   THE DRAW                write-ahead `vic.limit#draw`, then `draw(row)`:
#                             issued       -> ONE statement moves the row to `awaiting_authorization` and turns the
#                                             draw's write into the relay's (`checkout.relay#limit`); then the drawn
#                                             credential goes into the checkout through the transport
#                                             (a2a_rail.relay_credential_to_checkout: the reader is called there, the
#                                             credential never reaches this module), and the setup's answer is read
#                                             by the SAME code as the token's (`_token_approved`): confirm, cancel,
#                                             hold, fail, then the checkout's poll, lookup and result, unchanged.
#                             declined     -> the fence is lifted: back to "Pay for this item" (the card choice)
#                             unknown      -> the write stays; the next tick reads it again (`draw` is idempotent per
#                                             purchase: a READ by purchase, never a second draw). This is how a row
#                                             cut between "draw issued" and "relay started" is finished: by read.
#                             not_eligible -> the write is cleared, the row waits
#   a relay cut or unseen   -> `_checkout_pending`: HELD (`checkout_setup_unresolved`), never resent, like `paid`'s.
#   the switch off          -> a limit row is parked, nothing drawn and nothing minted (the fence holds off too).
#   checkout failed, nothing submitted (a `failed` limit row that was drawn) -> vic_checkout.settle: the capacity rule.
# Before the draw, the relay must be able to enforce the exact total (`_limit_relay_problem`: never in production
# (a2a_rail.limit_checkout_refused_in_production), the checkout dial, USD, the merchant's quote on the row, a complete
# setup), as vic_quote_signer checks; otherwise nothing is drawn.

LIMIT_DISABLED = "vic_checkout_disabled"
LIMIT_DRAW_UNKNOWN = "vic_limit_draw_unknown"
LIMIT_WAIT = "waiting_on_limit"
#: The limit checkout is refused in production, whatever any switch says (a2a_rail.limit_checkout_refused_in_production).
LIMIT_REFUSED_PRODUCTION = "vic_limit_refused_production"


def _limit_relay_problem(row: Mapping[str, Any]) -> Optional[str]:
    """Why a credential drawn for `row` could not go to the checkout with its exact total enforced, or None."""
    if a2a_rail.limit_checkout_refused_in_production():
        return LIMIT_REFUSED_PRODUCTION
    if not a2a_rail.checkout_step_enabled():
        return CHECKOUT_DISABLED
    if str(row.get("currency") or "").upper() != "USD":
        return "vic_limit_currency_unsupported"
    if guest_cart.required(row):
        # A guest cart is built only on the one-time token's relay (its evidence needs the token): never drawn for.
        return "vic_limit_guest_cart_unsupported"
    total = row.get("quoted_total_minor")
    if (isinstance(total, bool) or not isinstance(total, int) or total <= 0 or not row.get("quote_id")
            or row.get("order_id") or row.get("ceiling_source")):
        return "vic_limit_quote_missing"
    setup = _checkout_setup(row)
    if setup is None:
        return SHIPPING_MARKET_MISMATCH if _market_mismatch(row) else CHECKOUT_CONTACT_INCOMPLETE
    if a2a_rail.checkout_setup_problem(setup) is not None or setup.ceiling_minor != total:
        return CHECKOUT_RELAY_REFUSED
    return None


async def _limit_fall_back(s: _Step, reason: str) -> str:
    """Lift the fence (nothing pending, nothing drawn) and take the one-time token's path again, in this step."""
    moved = await ledger.release_limit_as_holder(s.id, s.worker)
    if moved is None:
        return await _settled(s, None, "lost")
    logger.warning("a2a_rail_worker: limit not used purchase=%s reason=%s; back to the card choice", s.id, reason)
    s.row = moved
    return await _quoting(s)


async def _limit_quoting(s: _Step) -> str:
    s.limit = True
    row = s.row
    if not ledger.vic_checkout_enabled():
        await s.release(POLL_PARKED, LIMIT_DISABLED)
        return "parked"
    if row.get("card_confirmed_at") is not None or row.get("payment_token_id") or row.get("card_new_requested_at"):
        # Both paths at once: the fence's statements make this impossible. Nothing is sent; a person decides.
        logger.error("a2a_rail_worker: limit purchase with a confirmed card or a token purchase=%s; held", s.id)
        await _release_held(s, LIMIT_FENCE_HELD)
        return LIMIT_FENCE_HELD
    problem = _limit_relay_problem(row)
    if problem is not None:
        return await _limit_fall_back(s, problem)
    try:
        ready = (await vic_autodraw.eligible(row)) is True
    except Exception as exc:  # noqa: BLE001 - "not yet"
        logger.warning("a2a_rail_worker: limit eligibility unreadable purchase=%s error_type=%s", s.id, type(exc).__name__)
        ready = False
    if not ready:
        if row.get("buyer_action_expires_at") is None:
            # Nobody waits on a buyer here (no card-choice wait is running): no wait.
            return await _limit_fall_back(s, "vic_limit_not_eligible")
        # The limit is not usable yet (its create is with the buyer): nothing of the row changes but its next poll.
        await ledger.release_claim(s.id, s.worker, next_poll_at=_later(POLL_CARD_CHOICE))
        return LIMIT_WAIT
    return await _limit_draw(s)


async def _limit_draw(s: _Step) -> str:
    refused = await _run_condition_refusal(s)
    if refused is not None:
        return refused
    marked, stopped = await _mark_payment_write(s, LIMIT_DRAW_ACTION)
    if marked is None:
        return stopped
    s.row = marked
    return await _limit_draw_answer(s, await _call_draw(s))


async def _call_draw(s: _Step) -> Any:
    try:
        result = await vic_autodraw.draw(s.row)
    except Exception as exc:  # noqa: BLE001 - unseen: read again next tick
        logger.warning("a2a_rail_worker: limit draw raised purchase=%s error_type=%s", s.id, type(exc).__name__)
        return vic_autodraw.DrawResult(vic_autodraw.UNKNOWN)
    if type(result) is not vic_autodraw.DrawResult:
        return vic_autodraw.DrawResult(vic_autodraw.UNKNOWN)
    return result


async def _limit_unspend(s: _Step) -> None:
    """A drawn credential that will never be relayed: its child revoked, its capacity given back (vic_autodraw; both
    idempotent). Never raises; what is not done is logged for an operator and tried again on the next tick."""
    answers = []
    for port in (vic_autodraw.revoke_drawn, vic_autodraw.release_capacity):
        try:
            answers.append(str(await port(s.row)))
        except Exception as exc:  # noqa: BLE001
            logger.warning("a2a_rail_worker: limit unspend raised purchase=%s error_type=%s", s.id, type(exc).__name__)
            answers.append("error")
    if answers != ["revoked", "released"]:
        logger.error("vic_limit_capacity_unreleased purchase=%s revoke=%s release=%s", s.id, *answers)


async def _limit_draw_pending(s: _Step) -> str:
    """The draw's write-ahead is on the row: its outcome was not recorded. Read it back (never a second draw)."""
    s.limit = True
    if LIMIT_DRAW_UNSPENT in str(s.row.get("last_error_code") or "").split(":"):
        # Held for a person (below): nothing is read, drawn or sent; the give-back is retried until it is done.
        await _limit_unspend(s)
        await s.release(POLL_PARKED, LIMIT_DRAW_UNSPENT)
        return LIMIT_DRAW_UNSPENT
    if not ledger.vic_checkout_enabled():
        # Kept: the pending write keeps the sweep off; nothing is drawn or read until the switch is on again.
        await s.release(POLL_PARKED, LIMIT_DISABLED)
        return "parked"
    if s.row.get("state") != "quoting" or not ledger.limit_mode(s.row):
        logger.error("a2a_rail_worker: limit draw write on a row that is not a waiting limit purchase=%s", s.id)
        await _release_held(s, LIMIT_FENCE_HELD)
        return LIMIT_FENCE_HELD
    if a2a_rail.limit_checkout_refused_in_production():
        # Defence in depth (rule 8): in production the limit checkout is refused, so nothing is drawn or read here
        # whatever any switch says. The draw's write stays (the sweep stays off the row); a person looks at it once.
        logger.error("a2a_rail_worker: limit draw write in production purchase=%s; nothing drawn, held", s.id)
        await _release_held(s, LIMIT_FENCE_HELD)
        return LIMIT_FENCE_HELD
    result = await _call_draw(s)
    if result.status == vic_autodraw.ISSUED:
        # Before relaying a credential read back later: the seller and run-condition checks again. With the draw's
        # write still pending nothing is sent: a check that cannot be read waits, a definite no holds the row for a
        # person (a credential exists; its capacity is the operator's to give back).
        cause = await _seller_cause(s)
        if cause is None:
            cause = await _run_condition_unmet(s)
        if cause in (SELLER_CHECK_UNAVAILABLE, agent_run_condition.RECORD_UNREADABLE):
            # The check could not be read: nothing is sent, asked again.
            logger.warning("a2a_rail_worker: drawn limit purchase not relayed purchase=%s cause=%s", s.id, cause)
            await s.release(POLL_RETRY, LIMIT_DRAW_UNKNOWN)
            return "parked"
        if cause is not None:
            # A definite no on a credential that exists (PR 4's settled decision 2): never relayed and never a silent
            # wait. Its child is revoked and its capacity given back; the row is held for a person, the draw's write
            # kept (the sweep stays off it, and nothing else may take the purchase).
            logger.error("a2a_rail_worker: drawn limit purchase failed its check purchase=%s cause=%s; held", s.id,
                         cause)
            await _limit_unspend(s)
            await _release_held(s, LIMIT_DRAW_UNSPENT)
            return LIMIT_DRAW_UNSPENT
    return await _limit_draw_answer(s, result)


async def _limit_draw_answer(s: _Step, result: Any) -> str:
    if result.status == vic_autodraw.ISSUED:
        moved = await ledger.start_limit_relay_as_holder(
            s.id, s.worker, draw_action=LIMIT_DRAW_ACTION, relay_action=LIMIT_RELAY_ACTION)
        if moved is None:
            return await _settled(s, None, "lost")
        s.row = moved
        s.drawn = True
        return await _limit_relay(s, result.credential)
    if result.status == vic_autodraw.DECLINED:
        await ledger.clear_pending_write(s.id, s.worker, LIMIT_DRAW_ACTION)
        return await _limit_fall_back(s, "vic_limit_declined")
    if result.status == vic_autodraw.NOT_ELIGIBLE:
        # Nothing was started. With no card-choice wait running it falls back at once; else it waits for the buyer.
        await ledger.clear_pending_write(s.id, s.worker, LIMIT_DRAW_ACTION)
        if s.row.get("buyer_action_expires_at") is None:
            return await _limit_fall_back(s, "vic_limit_not_eligible")
        await ledger.release_claim(s.id, s.worker, next_poll_at=_later(POLL_CARD_CHOICE))
        return LIMIT_WAIT
    await s.release(POLL_RETRY, LIMIT_DRAW_UNKNOWN)
    return "outcome_unknown"


async def _limit_relay(s: _Step, read_credential: Any) -> str:
    """The drawn credential into the checkout: the relay's write is on the row (`start_limit_relay_as_holder`)."""
    # The seller and run-condition checks ran in this same step, right before the draw (`_limit_draw`); a draw read
    # back on a later tick (`_limit_draw_pending`) runs them again before relaying.
    setup = _checkout_inputs(s)
    if setup is None:
        # Nothing sent (the contact went, or the dial went off, since the check before the draw).
        code = SHIPPING_MARKET_MISMATCH if _market_mismatch(s.row) else CHECKOUT_CONTACT_INCOMPLETE
        return await _token_failed(s, "awaiting_authorization", code, resolves=LIMIT_RELAY_ACTION)
    try:
        relay = await s.client.relay_credential_to_checkout(
            member_id=str(s.row["member_id"]), checkout_context_id=s.checkout_context, setup=setup,
            read_credential=read_credential)
    except (ValueError, a2a_rail.ActionNotAllowed) as exc:
        # Refused before the first byte (and before the credential was read).
        logger.warning("a2a_rail_worker: limit relay refused before sending purchase=%s error_type=%s",
                       s.id, type(exc).__name__)
        return await _token_failed(s, "awaiting_authorization", CHECKOUT_RELAY_REFUSED, resolves=LIMIT_RELAY_ACTION)
    return await _token_approved(s, resolves=LIMIT_RELAY_ACTION, relay=relay)


async def _limit_settle(s: _Step) -> None:
    """After a step on a limit purchase: the capacity rule (vic_checkout.settle). Never raises."""
    try:
        from services.payment_orchestration import vic_checkout

        row = await ledger.get_purchase_internal(s.id)
        drawn = s.drawn or s.claimed_state in ("awaiting_authorization", "paying")
        await vic_checkout.settle(row, drawn=drawn)
    except Exception as exc:  # noqa: BLE001 - the step's outcome stands; the purchase is logged for an operator
        logger.error("a2a_rail_worker: limit capacity not settled purchase=%s error_type=%s", s.id, type(exc).__name__)


# ── the operator's resolution of a held checkout (never automatic) ───────────────────────────

#: Written when a human, having checked the provider's side, confirms a HELD checkout placed no order and
#: charged nothing. Only `operator_fail_held_checkout` writes it; nothing in the worker calls that.
CHECKOUT_OPERATOR_CONFIRMED_NOT_CHARGED = "operator_confirmed_not_charged"
_OPERATOR_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,62}\Z")


#: A held checkout is resolvable only this long after it entered `paying`: the provider's staged checkout
#: lapses after about 30 minutes, and a check made sooner can miss an order that lands later. Enforced in
#: the SQL of the compare-and-swap.
OPERATOR_MIN_HOLD_AGE_SECONDS = 3600


def held_checkout_codes() -> frozenset:
    """The codes a checkout is held with (what `list-held` shows)."""
    return _CHECKOUT_HOLD_CODES


def operator_resolvable_codes() -> frozenset:
    """The hold codes a human may end as `operator_confirmed_not_charged` (never one that recorded payment)."""
    return _OPERATOR_RESOLVABLE_HOLD_CODES


#: What resolve-held's preview says of a lookup answer it cannot tie to the purchase (N1: an answer echoes
#: nothing we sent), and of one for the task the purchase recorded from its own confirm answer.
CHECKOUT_LOOKUP_UNBOUND_LABEL = "UNBOUND: this answer may belong to another purchase; not verified as ours"
CHECKOUT_LOOKUP_BOUND_LABEL = "BOUND: the task this purchase recorded from its own confirm answer"
#: The ONLY fields of a lookup answer the preview shows. Never card_last4 (the card, not the purchase), never
#: the order id, nothing else the answer carries.
_OPERATOR_LOOKUP_FIELDS = ("state", "result_status", "total", "subtotal", "currency", "task_id")
_OPERATOR_LOOKUP_MAX_CHARS = 64


async def operator_lookup_preview(client: Any, row: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """For resolve-held's dry run (`--lookup`): ONE read-only lookup of a held checkout by our idempotency
    key, in the lookup conversation, and the answer's safe fields (`_OPERATOR_LOOKUP_FIELDS`), labelled bound
    or UNBOUND. READ AT PREVIEW TIME AND NEVER PERSISTED: nothing is written, not even the lookup count (a
    human's single read; the worker's cap is for its own schedule). Never logs a value."""
    if row is None or row.get("state") != "paying" or str(row.get("last_error_code") or "") not in _CHECKOUT_HOLD_CODES:
        # Only a HELD checkout is looked up (never a purchase being placed, so a go is not spent on one).
        return {"ran": False, "reason": "no such held checkout"}
    if client is None:
        return {"ran": False, "reason": "the rail client is not configured here"}
    if not a2a_rail.checkout_step_enabled():
        return {"ran": False, "reason": "the checkout dial is off"}
    result = await client.send_action(
        member_id=str(row["member_id"]), context_id=client.context_for(str(row["member_id"]), f"{row['id']}_l"),
        component=CHECKOUT_LOOKUP[0], action=CHECKOUT_LOOKUP[1],
        payload={"task_id": _checkout_idempotency_key(str(row["id"]))})
    if getattr(result, "kind", None) == "money_result":
        return {"ran": True, "found": False, "money_result_seen": True}
    if _card_code_echoed(result):
        return {"ran": True, "found": False, "answer_scrubbed": True}
    ok = getattr(result, "ok", False)
    # Read whatever else stands in the answer: an error beside a paid result must not hide the payment.
    card = result.card("checkout.result") or result.card("checkout.await")
    if card is None:
        # Why there is nothing: the provider does not know the checkout, or it did not answer (a timeout, an HTTP error, prose).
        # Only our own words. Without them, a question that failed reads like "no such checkout".
        kind, error = str(getattr(result, "kind", None)), str(getattr(result, "error_code", None) or "").upper()
        return {"ran": True, "found": False, "answer": "not_found" if kind == "error_card" and error == "NOT_FOUND" else kind}
    fields: Dict[str, Any] = {}
    for key in _OPERATOR_LOOKUP_FIELDS:
        value = card.data.get(key)
        if key == "result_status" and value is None:
            value = card.data.get("status")
        if isinstance(value, bool) or value is None:
            continue
        if isinstance(value, (int, float)) or (
                isinstance(value, str) and len(value) <= _OPERATOR_LOOKUP_MAX_CHARS and not _card_shaped(value)):
            fields[key] = value
    recorded = row.get("checkout_task_id")
    bound = bool(recorded) and card.data.get("task_id") == recorded
    return {"ran": True, "found": True, "bound": bound,
            "label": CHECKOUT_LOOKUP_BOUND_LABEL if bound else CHECKOUT_LOOKUP_UNBOUND_LABEL, "fields": fields,
            # Bound or not: money may have moved for this purchase. resolve-held then never resolves it.
            "says_done": _answer_says_done(card.data),
            # ... nor when the answer names an order, whatever its status says (an order number, a confirmation number, the
            # store's order page), or lost a value that looked like a card's: that may have been the order number.
            "names_an_order": bool(getattr(result, "credential_fields_stripped", 0)) or not _raw_order_id_absent(card.data) or any(
                card.data.get(name) not in (None, "") for name in _ORDER_SIGNS),
            # ... nor while the provider still works on the checkout that our key names: it may still place the order.
            "still_running": card.component == "checkout.await",
            **({} if ok else {"beside_an_error": True}),
            # For close-declined only: the answer is BOUND and states the decline (answer_is_confirmed_decline).
            "confirmed_decline": bool(ok) and answer_is_confirmed_decline(card.data, row)}


#: What `operator_order_lookup` found. AGREED: the answer is for this purchase's OWN task, and says the same order, total and
#: currency, paid. DIFFERS: it is for that task and says anything else. FAILED: nothing was learned (not sent, timed out, an
#: error); ask again later. The rest answered without this purchase's task ("no provider answer"): the provider's NOT_FOUND
#: error card, prose with no card, or a card for another task. How a lost result is answered was never measured.
ORDER_LOOKUP_AGREED, ORDER_LOOKUP_DIFFERS, ORDER_LOOKUP_FAILED = "agreed", "differs", "failed"
ORDER_LOOKUP_NOT_FOUND, ORDER_LOOKUP_PROSE, ORDER_LOOKUP_NOT_THIS_TASK = "not_found", "prose", "not_this_task"
ORDER_LOOKUP_NO_ANSWER = frozenset({ORDER_LOOKUP_NOT_FOUND, ORDER_LOOKUP_PROSE, ORDER_LOOKUP_NOT_THIS_TASK})


async def operator_order_lookup(client: Any, row: Optional[Mapping[str, Any]], *, order_number: str,
                                total_minor: int) -> Dict[str, Any]:
    """For finish-paid and finish-refunded only: ONE read-only lookup of a held PAID order by our idempotency key, in the
    lookup conversation, compared with the order the store confirmed. Read by the SAME readers as the completion
    (`_result_status`, `_stated_order_id`, `_stated_total`). Returns {"outcome", ...}: the reason of a failure, or the NAMES of
    what differs. Never a value of the answer, nothing stored or logged. Never raises."""
    if row is None or row.get("state") != "paying" or row.get("last_error_code") != CHECKOUT_ITEM_PRICE_MISMATCH:
        return {"outcome": ORDER_LOOKUP_FAILED, "reason": "no_such_held_order"}
    if client is None:
        return {"outcome": ORDER_LOOKUP_FAILED, "reason": "rail_client_not_configured"}
    if not a2a_rail.checkout_step_enabled():
        return {"outcome": ORDER_LOOKUP_FAILED, "reason": "checkout_dial_off"}
    try:
        result = await client.send_action(
            member_id=str(row["member_id"]), context_id=client.context_for(str(row["member_id"]), f"{row['id']}_l"),
            component=CHECKOUT_LOOKUP[0], action=CHECKOUT_LOOKUP[1],
            payload={"task_id": _checkout_idempotency_key(str(row["id"]))})
    except Exception as exc:  # noqa: BLE001 - a lookup that raises is a failed one, by its type alone
        return {"outcome": ORDER_LOOKUP_FAILED, "reason": f"lookup_raised_{type(exc).__name__}"}
    if result.kind == "money_result":
        return {"outcome": ORDER_LOOKUP_DIFFERS, "differs_on": ["money_result"]}
    if _card_code_echoed(result):
        return {"outcome": ORDER_LOOKUP_FAILED, "reason": "answer_scrubbed"}
    final = result.card("checkout.result")
    card = final or result.card("checkout.await")
    data = card.data if card is not None else {}
    ours = bool(row.get("checkout_task_id")) and data.get("task_id") == row.get("checkout_task_id")
    # A result that names no task cannot agree, but the lookup was by OUR key: what it says otherwise is still told.
    if not ours and not (final is not None and data.get("task_id") in (None, "")):
        if result.ok:
            return {"outcome": ORDER_LOOKUP_NOT_THIS_TASK}
        if result.kind == "error_card" and str(result.error_code or "").upper() == "NOT_FOUND":
            return {"outcome": ORDER_LOOKUP_NOT_FOUND}
        if result.kind == "unexpected_text":
            return {"outcome": ORDER_LOOKUP_PROSE}
        # Any other error card, a timeout, a non-2xx (a 404 too: it may be the address that is wrong, not the task).
        return {"outcome": ORDER_LOOKUP_FAILED, "reason": f"lookup_{result.kind}"}
    currency = row.get("currency")
    differs = []
    if (not result.ok or final is None or _result_status(data) not in ("payment-reached", "confirmed")
            or data.get("success") is not True):
        differs.append("status")
    if _stated_order_id(data) != order_number:
        differs.append("order_number")
    if data.get("currency") is not None and str(data["currency"]).upper() != str(currency).upper():
        differs.append("currency")
    elif _stated_total(data, currency) != total_minor:
        differs.append("total")
    if differs:
        return {"outcome": ORDER_LOOKUP_DIFFERS, "differs_on": differs}
    return {"outcome": ORDER_LOOKUP_AGREED if ours else ORDER_LOOKUP_NOT_THIS_TASK}


#: resolve-held's refusals after its own lookup (preview or --apply): it reports a payment (a money-result card too), an answer that
#: may follow the confirm came back scrubbed, the provider says that the checkout still runs, or its answer says two things at once.
OPERATOR_PAYMENT_REPORTED_BY_LOOKUP = "payment_reported_by_lookup"
OPERATOR_LOOKUP_ANSWER_SCRUBBED = "lookup_answer_scrubbed"
OPERATOR_CHECKOUT_STILL_RUNNING = "checkout_still_running"
OPERATOR_LOOKUP_ANSWER_UNCLEAR = "lookup_answer_unclear"
#: ... it names an order beside a status that says nothing of one (`script-error`, `timeout`, `form-error`).
OPERATOR_LOOKUP_NAMES_AN_ORDER = "lookup_names_an_order"
#: ... or nobody answered: a timeout, an HTTP error, another error card. Ask again later.
OPERATOR_LOOKUP_NOT_ANSWERED = "lookup_not_answered"
#: The answers without a card that are one: the provider's NOT_FOUND, and its words (which this command never shows).
_LOOKUP_ANSWERS_WITHOUT_A_CARD = frozenset({"not_found", "unexpected_text"})


def operator_lookup_refusal(lookup: Mapping[str, Any]) -> Optional[str]:
    """Why resolve-held must not end the purchase after this lookup (`operator_lookup_preview`), or None. None is no proof of
    anything: a lookup that did not run (no rail client here) rests on the person's own check (--provider-checked)."""
    if lookup.get("says_done") or lookup.get("money_result_seen"):
        return OPERATOR_PAYMENT_REPORTED_BY_LOOKUP
    if lookup.get("answer_scrubbed"):
        return OPERATOR_LOOKUP_ANSWER_SCRUBBED
    if lookup.get("still_running"):
        return OPERATOR_CHECKOUT_STILL_RUNNING
    if lookup.get("names_an_order"):
        return OPERATOR_LOOKUP_NAMES_AN_ORDER
    if lookup.get("failed") or ("answer" in lookup and lookup["answer"] not in _LOOKUP_ANSWERS_WITHOUT_A_CARD):
        return OPERATOR_LOOKUP_NOT_ANSWERED
    return OPERATOR_LOOKUP_ANSWER_UNCLEAR if lookup.get("beside_an_error") else None


def operator_eligibility(row: Optional[Mapping[str, Any]], expected_code: str) -> Tuple[bool, str]:
    """(eligible, reason) for resolving `row` with `expected_code`. The same checks the write makes, so a
    preview says what the apply will do."""
    if row is None:
        return False, "not_a_held_checkout"
    code = str(row.get("last_error_code") or "")
    if code in _CHECKOUT_PAYMENT_REACHED_CODES or expected_code in _CHECKOUT_PAYMENT_REACHED_CODES:
        return False, "payment_reached_recorded"
    if code not in _OPERATOR_RESOLVABLE_HOLD_CODES:
        return False, "not_a_checkout_hold_code"
    if code != expected_code:
        return False, "code_changed"
    if row.get("merchant_order_id") or row.get("final_total_minor") is not None:
        # A paid order's hold wrote these, whatever a worker without that hold wrote over its code since.
        return False, "an_order_is_recorded"
    if row.get("claimed_by"):
        return False, "claimed_by_a_worker"
    entered = _aware(row.get("state_entered_at"))
    if entered is None or (_now() - entered).total_seconds() < OPERATOR_MIN_HOLD_AGE_SECONDS:
        return False, "held_too_recently"
    return True, "eligible"


async def operator_fail_held_checkout(purchase_id: str, *, expected_code: str, operator: str) -> Dict[str, Any]:
    """A HUMAN's decision, after checking the provider's side for this purchase (no order, no charge): end the
    held checkout as `failed` / `operator_confirmed_not_charged`. NEVER called by the worker or any job on a
    schedule: only jobs/a2a_rail_operator.py `resolve-held --apply`. Refused (nothing written) unless the row
    is an unclaimed `paying` checkout held with exactly `expected_code`, a checkout hold code. Returns
    {"outcome": "resolved" | "refused", "reason": ...}."""
    if expected_code in _CHECKOUT_PAYMENT_REACHED_CODES:
        # Our own ledger records that the provider reported payment reached: never "not charged".
        return {"outcome": "refused", "reason": "payment_reached_recorded",
                "message": "payment was reported for this purchase: escalate; the merchant refunds"}
    if expected_code not in _OPERATOR_RESOLVABLE_HOLD_CODES:
        return {"outcome": "refused", "reason": "not_a_checkout_hold_code"}
    if not _OPERATOR_RE.match(str(operator or "")):
        return {"outcome": "refused", "reason": "operator_handle_invalid"}
    try:
        moved = await ledger.operator_fail_held_checkout(
            purchase_id, expected_code=expected_code, code=CHECKOUT_OPERATOR_CONFIRMED_NOT_CHARGED,
            min_age_seconds=OPERATOR_MIN_HOLD_AGE_SECONDS)
    except ValueError:
        return {"outcome": "refused", "reason": "purchase_id_invalid"}
    if moved is None:
        return {"outcome": "refused", "reason": "row_not_held_with_that_code_claimed_or_held_too_recently"}
    logger.warning("a2a_rail_worker: operator resolved held checkout purchase=%s from=%s operator=%s",
                   purchase_id, expected_code, operator)
    if ledger.limit_mode(moved):
        # A held limit checkout is a drawn one (only the relay moves a limit row past `quoting`): the person confirmed
        # nothing was charged, so the capacity rule gives it back (vic_checkout.settle; never raises).
        from services.payment_orchestration import vic_checkout

        await vic_checkout.settle(moved, drawn=True)
    return {"outcome": "resolved", "reason": CHECKOUT_OPERATOR_CONFIRMED_NOT_CHARGED, "state": moved.get("state")}


def operator_limit_unspent_eligibility(row: Optional[Mapping[str, Any]], expected_code: str) -> Tuple[bool, str]:
    """(eligible, reason) for resolving a limit draw held as LIMIT_DRAW_UNSPENT (`row`: ledger.get_limit_unspent's).
    The same checks the write makes; the give-back's own answer is the apply's (it reads the provider)."""
    if expected_code != LIMIT_DRAW_UNSPENT:
        return False, "not_a_limit_unspent_code"
    if row is None:
        return False, "not_a_held_limit_draw"
    if str(row.get("last_error_code") or "") != expected_code:
        return False, "code_changed"
    if row.get("claimed_by"):
        return False, "claimed_by_a_worker"
    return True, "eligible"


async def operator_resolve_limit_unspent(purchase_id: str, *, expected_code: str, operator: str) -> Dict[str, Any]:
    """A HUMAN's decision on a limit draw held as LIMIT_DRAW_UNSPENT (PR 5c): its credential was never relayed. Runs the
    give-back again (vic_autodraw.revoke_drawn, then release_capacity: the capacity comes back only once the child token
    reads REVOKED), and only when both are done ends the purchase as `failed` / `operator_confirmed_not_charged`.
    Nothing is sent to the checkout, ever. Only jobs/a2a_rail_operator.py `resolve-held --apply` calls it."""
    if expected_code != LIMIT_DRAW_UNSPENT:
        return {"outcome": "refused", "reason": "not_a_limit_unspent_code"}
    if not _OPERATOR_RE.match(str(operator or "")):
        return {"outcome": "refused", "reason": "operator_handle_invalid"}
    try:
        listed = await ledger.get_limit_unspent(purchase_id, draw_action=LIMIT_DRAW_ACTION)
    except ValueError:
        return {"outcome": "refused", "reason": "purchase_id_invalid"}
    eligible, reason = operator_limit_unspent_eligibility(listed, expected_code)
    if not eligible:
        return {"outcome": "refused", "reason": reason}
    row = await ledger.get_purchase_internal(purchase_id)  # the give-back's own read; never printed
    answers = []
    for port in (vic_autodraw.revoke_drawn, vic_autodraw.release_capacity):
        try:
            answers.append(str(await port(row)))
        except Exception as exc:  # noqa: BLE001 - reported, never thrown
            answers.append("error:" + type(exc).__name__)
    if answers != ["revoked", "released"]:
        logger.error("vic_limit_capacity_unreleased purchase=%s revoke=%s release=%s (operator resolve)",
                     purchase_id, *answers)
        return {"outcome": "refused", "reason": "give_back_not_done", "revoke": answers[0], "release": answers[1]}
    moved = await ledger.operator_resolve_limit_unspent(
        purchase_id, expected_code=expected_code, code=CHECKOUT_OPERATOR_CONFIRMED_NOT_CHARGED,
        draw_action=LIMIT_DRAW_ACTION)
    if moved is None:
        return {"outcome": "refused", "reason": "row_moved_or_claimed"}
    logger.warning("a2a_rail_worker: operator resolved held limit draw purchase=%s from=%s operator=%s",
                   purchase_id, expected_code, operator)
    return {"outcome": "resolved", "reason": CHECKOUT_OPERATOR_CONFIRMED_NOT_CHARGED, "state": moved.get("state"),
            "revoke": "revoked", "release": "released"}


#: The park reason when the token step is refused because this is production (not just dialled off).
TOKEN_STEP_REFUSED_PRODUCTION = "token_step_refused_production"
#: The refusal is logged at ERROR at most this often (per process) while the dial is on in production.
TOKEN_STEP_REFUSAL_LOG_INTERVAL_SECONDS = 3600.0
_token_step_refusal_logged_at: Optional[float] = None


def _token_step_dial_on() -> bool:
    return (os.getenv(A2A_RAIL_TOKEN_STEP_ENABLED_ENV) or "").strip().lower() in {"1", "true", "on", "yes"}


def token_step_enabled() -> bool:
    """The token step may run: its dial is on AND it is not refused for production. In production the
    step is REFUSED in code (a2a_rail rule 6) unless the checkout relay's dial is on too, whatever
    A2A_RAIL_TOKEN_STEP_ENABLED says: it hands Pivota a network token and cryptogram, allowed only to be
    relayed into the provider's checkout. Every caller of this gate then behaves as with the dial off."""
    global _token_step_refusal_logged_at
    if a2a_rail.token_step_refused_in_production():
        if _token_step_dial_on():
            now = time.monotonic()
            if (
                _token_step_refusal_logged_at is None
                or now - _token_step_refusal_logged_at >= TOKEN_STEP_REFUSAL_LOG_INTERVAL_SECONDS
            ):
                _token_step_refusal_logged_at = now
                logger.error(
                    "a2a_rail_worker: %s is set but the A2A token step is REFUSED in production "
                    "(it hands Pivota a network token and cryptogram, allowed only for the checkout relay, "
                    "and %s is off); purchases park as %s",
                    A2A_RAIL_TOKEN_STEP_ENABLED_ENV, a2a_rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV,
                    TOKEN_STEP_REFUSED_PRODUCTION,
                )
        return False
    return _token_step_dial_on()


def _token_step_off_reason() -> str:
    return TOKEN_STEP_REFUSED_PRODUCTION if a2a_rail.token_step_refused_in_production() else "token_step_disabled"


async def _quoting(s: _Step) -> str:
    if (
        not ledger.card_picker_active() and s.row.get("card_options") and s.row.get("card_confirmed_at") is None
        and s.row.get("buyer_action_expires_at") is not None and s.row.get("buyer_action_kind") is None
    ):
        # It waited for the buyer's card, and the choice is off now: it no longer waits, so the wait's deadline goes.
        s.row = await ledger.end_card_choice_wait_as_holder(s.id, s.worker) or s.row
    row = s.row
    if ledger.limit_mode(row):
        # Paid from the buyer's limit (the fence, migration 328): never the one-time token, the VIC order or a lock.
        return await _limit_quoting(s)
    if guest_cart.required(row) and (_vic_on(s) or not a2a_rail.checkout_step_enabled() or not token_step_enabled()):
        return await _token_failed(s, "quoting", "guest_cart_relay_required")
    if _vic_on(s) and not row.get("payment_token_id"):
        return await _start_vic_order(s)
    checkout_path = a2a_rail.checkout_step_enabled() and token_step_enabled()
    if checkout_path and not _checkout_schema_ready(row):
        # The checkout path on a half-healed schema (migrations 287/288): it must never place an order.
        # Parked, nothing sent; the next tick after the heal goes on.
        logger.error("a2a_rail_worker: checkout columns missing purchase=%s; parked", s.id)
        await s.release(POLL_PARKED, CHECKOUT_SCHEMA_INCOMPLETE)
        return "parked"
    if (
        checkout_path and not row.get("payment_token_id")
        and (row.get("order_id") or row.get("quoted_total_minor") is not None) and not _lock_valid(row)
    ):
        # Half a lock, or a ceiling that is not a positive amount: the token would be minted for the wrong
        # amount or reference. Never minted.
        return await _token_failed(s, "quoting", CHECKOUT_LOCK_INVALID)
    if row.get("order_id") and row.get("quoted_total_minor") and not row.get("payment_token_id"):
        if not token_step_enabled():
            return await _parked(s, _token_step_off_reason())
        if str(row.get("currency") or "").upper() not in a2a_markets.enabled_currencies():
            return await _start_token(s)  # refused there by name (`token_currency_unsupported`), nothing minted
        address = a2a_shipping_address._address(row.get("shipping_address"))
        if address and not a2a_markets.address_matches_currency(address, row.get("currency")):
            # Another market's address for this currency: named as such, never minted (`_start_token` too).
            return await _token_failed(s, "quoting", SHIPPING_MARKET_MISMATCH)
        if a2a_rail.checkout_step_enabled() and _checkout_setup(row) is None:
            # The token would be relayed into a checkout that cannot be filled: no token is minted.
            return await _token_failed(s, "quoting", CHECKOUT_CONTACT_INCOMPLETE)
        if _needs_card_choice(row):
            # The order is locked and nothing is minted: the buyer confirms the card first (a token is bound to its card).
            return await _await_card_choice(s)
        return await _start_token(s)
    if checkout_path and not row.get("payment_method_id") and not row.get("payment_token_id") and not _needs_card_choice(row):
        # No card, and the choice that would add one is off now: nothing can pay it. Ended, as one whose cards are gone.
        return await _token_failed(s, "quoting", "token_method_unavailable")
    if (
        a2a_rail.checkout_step_enabled() and token_step_enabled()
        and not row.get("order_id") and row.get("quoted_total_minor") is None and not row.get("payment_token_id")
    ):
        # The checkout path: no quote exists before ordering, so Pivota locks the order itself.
        return await _lock_checkout_order(s)
    # Not locked yet (the quote and the lock are the order protocol's), or a token is already recorded
    # (a re-quote must void it first): nothing here may act.
    return await _parked(s)


async def _awaiting_authorization(s: _Step) -> str:
    if ledger.limit_mode(s.row):
        # Only `start_limit_relay_as_holder` moves a limit row here, with the relay's write pending (handled before this,
        # `_checkout_pending`). Without it, something else cleared that write: whether the setup went out is unknown,
        # so it is held as the relay's own unseen setup is: moved to `paying` (never swept), listed, a person decides.
        logger.error("a2a_rail_worker: limit purchase awaiting authorization with no relay write purchase=%s", s.id)
        return await _hold_before_paying(s, None, CHECKOUT_SETUP_UNRESOLVED)
    if _is_vic_order(s.row):
        return await _vic_watch(s)
    if _token_active(s.row):
        # Parked by an earlier build with the token ACTIVE (`...:token_active`): the buyer approved and
        # nothing can pay. Ended the way an ACTIVE answer is now; nothing is sent.
        return await _pay_step_unavailable(s)
    if not token_step_enabled():
        # The token dial is a KILL SWITCH: off means nothing more is sent for a token, including for purchases
        # already waiting on the buyer's approval (no `paid`, no await poll). The page's deadline ends them.
        await s.release(POLL_PARKED)
        return "parked"
    return await _authorizing(s)


_STEPS: Dict[str, Callable[[_Step], Any]] = {
    "opened": _opened,
    "needs_payment_method": _binding,
    "quoting": _quoting,
    "awaiting_authorization": _awaiting_authorization,
}


_HOSTED_PRE_APPROVAL_STATES = frozenset({"opened", "needs_payment_method", "quoting"})


async def step(client: Any, row: Mapping[str, Any], worker: str, *, vic: Optional[Any] = None) -> str:
    """Take one step on a purchase this worker has claimed. Returns the outcome name. `vic` is the VIC
    order client; the VIC order step runs only with it AND its dial on. Every store request the step makes is
    charged to the shared outbound budget as the worker's, for the purchase's agent (no I/O here)."""
    from services.payment_orchestration import store_fetch_budget

    scope = store_fetch_budget.enter(row.get("agent_id"), worker=True, one_at_a_time=pace.enabled())
    try:
        return await _take_step(client, row, worker, vic=vic)
    finally:
        store_fetch_budget.leave(scope)


async def _take_step(client: Any, row: Mapping[str, Any], worker: str, *, vic: Optional[Any] = None) -> str:
    s = _Step(client, row, worker, vic)
    outcome = await _step(s, row, worker)
    if s.limit:
        # A limit purchase's checkout that failed with nothing submitted gives its capacity back (vic_checkout), with
        # the switch off too: a draw made while it was on is still owed back.
        await _limit_settle(s)
    return outcome


async def _step(s: _Step, row: Mapping[str, Any], worker: str) -> str:
    # A hosted-consent purchase (native MCP over OAuth) has no upstream acceptance: its only acceptance is the AgenPas
    # page's, which the consent gate enforces. With the gate off, no PRE-approval step may start (no card bind, no
    # quote, no token). A pending write still reconciles, and a row past the buyer's approval (awaiting_authorization)
    # keeps its own watch and holds, so switching the gate off mid-flight never strands an approved token.
    if (row.get("state") == "quoting" and not row.get("pending_write")
            and row.get("last_error_code") == ledger.CARD_RESELECTION_REQUIRED):
        # Preserve the deadline and refusal even if the picker is disabled.
        # Only a different buyer choice or the expiry sweep may advance it.
        await s.release(POLL_CARD_CHOICE, ledger.CARD_RESELECTION_REQUIRED)
        return CARD_CHOICE_REQUIRED
    if (row.get("hosted_terms_version") and not row.get("pending_write")
            and row.get("state") in _HOSTED_PRE_APPROVAL_STATES and not purchase_consent.gate_on()):
        await s.release(POLL_PARKED, "hosted_consent_unavailable")
        return "hosted_consent_unavailable"
    if ledger.limit_mode(row):
        s.limit = True
    if "money_result_seen" in str(row.get("last_error_code") or ""):
        # An answer said money moved where none should have. Parked for a human, for good: nothing is
        # read, reconciled, resent or cleared here, whatever is pending.
        logger.error("a2a_rail_worker: purchase=%s still parked after a money-result answer", s.id)
        await ledger.release_claim(s.id, worker, next_poll_at=_later(POLL_PARKED))
        return "money_result_parked"
    if LIMIT_FENCE_HELD in str(row.get("last_error_code") or "").split(":"):
        # A limit purchase held for a person (LIMIT_FENCE_HELD): parked unread, nothing read, drawn, sent or cleared;
        # the hold was said once, when it was written. Listed by `list-held`; with no write pending the sweep ends it.
        await ledger.release_claim(s.id, worker, next_poll_at=_later(POLL_PARKED))
        return LIMIT_FENCE_HELD
    if row.get("pending_write") in _VIC_WRITES:
        # Before `_reconcile`: a VIC order's pending write is resolved by READING the rail's order (its
        # status), which is safe after any crash; nothing here resends a VIC write.
        return await _vic_pending(s)
    if row.get("pending_write") == LIMIT_DRAW_ACTION:
        # Before `_reconcile`: a limit draw is resolved by reading it back by purchase (vic_autodraw.draw is idempotent).
        return await _limit_draw_pending(s)
    if row.get("pending_write") in _CHECKOUT_WRITES and (
            row.get("pending_write") != MC_FETCH or a2a_rail.mc_enabled()):
        # Before `_reconcile`: a checkout write is never resent (the confirm submits the order).
        return await _checkout_pending(s)
    if row.get("pending_write"):
        return await _reconcile(s)
    state = str(row.get("state") or "")
    if state == "opened" and _tried_out(row):
        moved = await ledger.transition_as_holder(
            s.id, worker, from_states=["opened"], to_state="failed", last_error_code="attempts_exhausted")
        return await _settled(s, moved, "failed")
    if state in ("opened", "needs_payment_method") and row.get("contact_purged_at"):
        # The rail needs the buyer's email to bind a card and the quote needs the address: gone.
        moved = await ledger.transition_as_holder(
            s.id, worker, from_states=[state], to_state="failed", last_error_code="contact_purged")
        return await _settled(s, moved, "failed")
    if state in PARKED_STATES:
        if _is_vic_order(row):
            stopped = await _vic_gate(s)
            return stopped if stopped is not None else await _vic_paying(s)
        if _is_checkout_order(row):
            return await _checkout_paying(s)
        return await _parked(s)
    handler = _STEPS.get(state)
    if handler is None:  # pragma: no cover - claims only return non-terminal states
        await s.release(POLL_PARKED, "no_step_for_state")
        return "no_step"
    return await handler(s)


#: Voids one orphaned token on the rail. Given the ended row (it has `payment_token_id` and `member_id`);
#: True ONLY when the rail definitely reports THAT token void (or already void). False or a raise leaves
#: the row as it is, to be tried again next tick, so a voider must be safe to call twice (two ticks may
#: race for one orphan: there is no claim on an ended row). NEVER a card-wide revoke (the rail's
#: remove-method revokes every token on the buyer's card and disables the card): a voider names one token.
#: Calls are made only while the token step's dial (the kill switch) is on.
Voider = Callable[[Mapping[str, Any]], Awaitable[bool]]
#: Orphans voided per tick, at most.
VOID_BATCH = 10
#: The orphan count is logged at WARNING at most this often (per process) while any exist.
ORPHAN_LOG_INTERVAL_SECONDS = 3600.0
_orphans_logged_at: Optional[float] = None


async def void_orphan_tokens(
    voider: Optional[Voider], *, clock: Callable[[], float] = time.monotonic,
) -> Dict[str, int]:
    """Tokens left on ended purchases: void them when a voider is given, count them always."""
    global _orphans_logged_at
    counts: Dict[str, int] = {}
    if voider is not None and token_step_enabled():
        for row in await ledger.list_orphan_tokens(limit=VOID_BATCH):
            try:
                voided = await voider(row) is True
            except Exception as exc:  # noqa: BLE001 - one failed void must not stop the rest
                logger.warning("a2a_rail_worker: token void failed purchase=%s error_type=%s",
                               row.get("id"), type(exc).__name__)
                voided = False
            if voided and await ledger.forget_orphan_token(str(row["id"]), str(row["payment_token_id"])) is not None:
                counts["token_voided"] = counts.get("token_voided", 0) + 1
            else:
                counts["token_void_failed"] = counts.get("token_void_failed", 0) + 1
    left = await ledger.count_orphan_tokens()
    if left:
        counts["orphan_tokens"] = left
        now = clock()
        if _orphans_logged_at is None or now - _orphans_logged_at >= ORPHAN_LOG_INTERVAL_SECONDS:
            _orphans_logged_at = now
            logger.warning("a2a_rail_worker: %d ended purchase(s) hold a live token%s", left,
                           "" if voider is not None else " (no void step on the rail)")
    return counts


async def sweep_first(bump: Callable[..., None], voider: Optional[Voider] = None) -> None:
    """What a tick (or a run of a2a_rail_loop) does before it claims anything: the sweeps and the orphan-token pass."""
    for name, sweep in (
        # The lease outlives the run deadline (300 s): a claim is only requeued once the tick that
        # took it has certainly ended.
        ("requeued", lambda: ledger.requeue_stale_claims(lease_seconds=STALE_LEASE_SECONDS)),
        ("expired", a2a_expiry.expire_overdue_purchases),
        ("contact_purged", ledger.purge_stale_contact),
    ):
        try:
            moved = await sweep()
            if moved:
                bump(name, moved)
        except Exception as exc:  # noqa: BLE001 - a sweep failing must not stop the steps
            logger.warning("a2a_rail_worker: %s sweep failed error_type=%s", name, type(exc).__name__)
    try:
        for name, n in (await void_orphan_tokens(voider)).items():
            bump(name, n)
    except Exception as exc:  # noqa: BLE001 - the orphan pass failing must not stop the steps
        logger.warning("a2a_rail_worker: orphan token pass failed error_type=%s", type(exc).__name__)


async def sweep_last(bump: Callable[..., None]) -> None:
    """After the steps, so a purchase they ended is written back in this tick; a cut tick skips it (the next one
    catches up). Pointers and evidence only, never read by a purchase; off by default; bounded; never raises."""
    for name, n in (await order_outcomes.sweep()).items():
        bump(name, n)
    # The seller proof state (ADR-029 Am3 item 6, migration 336) from the purchases the steps left: off by default,
    # bounded, never raises. Settling terminal purchases releases their trial slots.
    for name, n in (await seller_proof.sweep()).items():
        bump(name, n)


async def step_claimed(client: Any, row: Mapping[str, Any], worker: str, *, vic: Optional[Any] = None) -> str:
    """One step of a purchase `worker` claimed: its outcome, or "error" for a step that raised, its claim then released
    with what it left. Raises only what cuts the caller too (CancelledError)."""
    try:
        # The call is the pre-VIC one unless a VIC client is given: with the step off, nothing changes.
        return await (step(client, row, worker, vic=vic) if vic is not None else step(client, row, worker))
    except Exception as exc:  # noqa: BLE001 - one purchase failing must not stop the rest
        logger.warning("a2a_rail_worker: step failed purchase=%s error_type=%s", row["id"], type(exc).__name__)
        try:
            # The schedule a code carries survives the crash (`<prefix>:worker_error`): a bare
            # code would reset `bound`/`paid` to an unknown variant and strand the purchase.
            # A STICKY marker (money seen, token ACTIVE) is never overwritten: losing it would
            # un-park a purchase that must stay parked. Kept as it is (no code: COALESCE).
            prefix = _schedule_prefix(row)
            # Re-read: a hold the step itself wrote before it crashed (the pending-check hold of a
            # move to `paying`) is sticky too, though the row as CLAIMED did not carry it yet.
            try:
                current = await ledger.get_purchase_internal(str(row["id"]))
            except Exception:  # noqa: BLE001 - fall back to the row as claimed
                current = None
            # The consent wait's count is the row's as it is NOW: the step may have counted a send after the claim.
            # It cannot be read: one more request, as for any lost count, never a fresh three.
            if ledger.card_consent_waits(row) or (current is not None and ledger.card_consent_waits(current)):
                prefix = (_schedule_prefix(current) if current is not None
                          else _card_consent_code(ledger.CARD_CONSENT_MAX_SENDS - 1))
            elif current is not None and current.get("state") == "needs_payment_method":
                # So is a card page's: the step may have stored another page, or counted one, before it crashed.
                prefix = _schedule_prefix(current)
            elif current is None and row.get("state") == "needs_payment_method" and (card_retry_enabled() or card_page_asked(row)):
                # It cannot be read: the step may have counted one more page. Never one too few.
                prefix = f"bound_sent:{_bound_count(row)}" + _page_marks(
                    _agentpay_binding(row), f"ask{min(_card_retries(row) + 1, CARD_PAGE_RETRIES)}")
            if isinstance(exc, HoldNotWritten):
                crash_code = f"{prefix}:{MONEY_RESULT_SEEN}"[:64] if prefix else MONEY_RESULT_SEEN
            elif _sticky(row) or (current is not None and _sticky(current)):
                crash_code = None
            else:
                crash_code = f"{prefix}:worker_error" if prefix else "worker_error"
            await ledger.release_claim(row["id"], worker, next_poll_at=_later(pace.retry(str(row["id"]), POLL_RETRY)),
                                       last_error_code=crash_code)
        except Exception:  # noqa: BLE001 - the stale-claim requeue frees it
            pass
        return "error"


async def run_tick(
    client: Any,
    worker: str,
    *,
    limit: int = 10,
    budget_seconds: float = 60.0,
    clock: Callable[[], float] = time.monotonic,
    voider: Optional[Voider] = None,
    vic: Optional[Any] = None,
) -> Dict[str, int]:
    """One scheduler tick: the sweeps (and the orphan-token pass), then up to `limit` claimed steps
    within the budget. `vic` is the VIC order client (None: the VIC order step is off)."""
    counts: Dict[str, int] = {}

    def bump(name: str, n: int = 1) -> None:
        counts[name] = counts.get(name, 0) + n

    await sweep_first(bump, voider)
    deadline = clock() + max(0.0, budget_seconds)
    pending: List[Mapping[str, Any]] = []
    stepped: Set[str] = set()
    ended = False
    try:
        # Inside the try: the claims are one statement each and their list comes back only at the end, so a tick cut among them
        # (or a claim that raises) holds rows nobody has the list of. They are found by this tick's own name (`_give_back`).
        pending = list(await ledger.claim_due_purchases(worker, limit=limit))
        while pending:
            row = pending[0]
            if clock() >= deadline:
                bump("deferred", len(pending))
                break
            bump(await step_claimed(client, row, worker, vic=vic))
            pending.pop(0)
            stepped.add(str(row["id"]))
        ended = True
    finally:
        # Deferred, or cut by the scheduler deadline (CancelledError): give back every claim not
        # stepped. A step cut mid-call keeps any pending write it recorded; release keeps that too.
        if pending or not ended:
            await asyncio.shield(_give_back([str(row["id"]) for row in pending], stepped, worker, every=not ended))
    await sweep_last(bump)
    return counts


async def _give_back(ids: List[str], stepped: Set[str], worker: str, *, every: bool) -> None:
    """The claims of this tick (`worker` is one tick's name) it did not step. `every`: it was cut, so also those it never had the
    list of; on the tick's own connection, where a claim's statement that was under way has ended. A row it stepped is its step's:
    what that left claimed is the requeue's. The read failing, the rows it knows of."""
    if every:
        try:
            ids = [*ids, *(i for i in await ledger.list_claims_of(worker) if i not in ids and i not in stepped)]
        except Exception as exc:  # noqa: BLE001 - the stale-claim requeue frees the others
            logger.warning("a2a_rail_worker: claims of a cut tick not read error_type=%s", type(exc).__name__)
    for purchase_id in ids:
        if (purchase_id, worker) in _HOLDS_ON_THE_WAY:
            continue
        try:
            await ledger.release_claim(purchase_id, worker)
        except Exception:  # noqa: BLE001 - the stale-claim requeue frees it
            pass

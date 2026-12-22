"""A HUMAN's finish of an order that was paid, then held because its item price was not the approved item's.

ONE caller: jobs/a2a_rail_operator.py `finish-paid` / `finish-refunded` (a production one-off, the owner's go per purchase).
Nothing else imports this module (tests/test_a2a_rail_held_order_finish.py pins it): no route, no schedule, no worker. Off
unless A2A_RAIL_OPERATOR_FINISH_HELD_ORDER_ENABLED is on in the one-off's own env.

WHAT IT MOVES. ONE `paying` row held as `checkout_item_price_mismatch`:
  * PAID      -> `completed` / `operator_confirmed_paid`, with the store's order number and total: a normal order from then on.
  * REFUNDED  -> `failed` / `operator_confirmed_refunded`: the order was cancelled or refunded in full. The buyer WAS charged,
                 so no reader may call it "not charged".
Nothing else: no other code or state, not a purchase paid from a buyer's limit (`payment_mode = 'limit'`: its capacity has a
settlement of its own), not a row whose hold kept another order number or another total than the operator's.

WHAT IT NEEDS. The STORE's written confirmation of THAT order, attested by the operator, with the order number and the total it
names: for PAID, that the item, its option and its quantity are the approved ones, and that the order is paid and neither
cancelled nor refunded; for REFUNDED, that it was cancelled or refunded in full. Dated at least an hour after the purchase
entered `paying`, at most 7 days ago. The total may not be above the approved maximum.

THE PROVIDER IS ALWAYS ASKED. The apply runs its OWN read-only lookup (a2a_rail_worker.operator_order_lookup), after every other
rule and before the write. The purchase's own task found and all of it the same: `agreed`. Found and anything different: refused.
Failed or timed out: refused, ask again later. Nothing found, or an answer that is not this purchase's task: refused unless the
operator says so with a flag of its own (`accept_no_provider_answer`), and the record says which it was.

WHAT IT RECORDS. A row in `a2a_rail_held_order_finish_audit` (migration 340, append-only), in ONE statement with the transition.
The confirmation's file hash, its reference and the store's order number are each UNIQUE there. Never the confirmation's text,
the buyer's contact or member id, a card or a token. Then one WARNING line, without the order number or an amount.
340 has no startup heal: until its gated one-off has run, both commands refuse (`held_order_finish_audit_not_ready`).

NEVER: a resend, a cancel, a refund (the store refunds), a batch, an ended row, a store verdict (the seller's proof reads the
ended row itself).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Mapping, Optional, Tuple

import db.a2a_rail_ledger as ledger
from services import offer_payments
from services.payment_orchestration import a2a_rail_worker as worker
from services.payment_orchestration.a2a_rail_decline_close import (
    _REFERENCE_RE, _SHA256_RE, EVIDENCE_CLOCK_SKEW_SECONDS, MAX_EVIDENCE_AGE_SECONDS, CloseRefused, Expected, _aware,
    expected_from, fence_view as _checkout_fence_view, parse_observed_at, provider_origin, token_digest16,
)

logger = logging.getLogger(__name__)

ENABLED_ENV = "A2A_RAIL_OPERATOR_FINISH_HELD_ORDER_ENABLED"
EVIDENCE_SOURCE = "store_written_confirmation"
FROM_CODE = worker.CHECKOUT_ITEM_PRICE_MISMATCH
#: What an evidence reference may never contain, in any case: a conversation id or a member id (340 has the same CHECK).
_NOT_A_REFERENCE = ("pvt-", "pvm_")
#: Two decimals always, so an amount typed in cents is refused rather than read a hundred times too large.
_TWO_DECIMALS_RE = re.compile(r"^[0-9]{1,9}\.[0-9]{2}\Z", re.ASCII)
_NO_DECIMALS_RE = re.compile(r"^[0-9]{1,12}\Z", re.ASCII)
_CURRENCY_RE = re.compile(r"^[A-Z]{3}\Z")


@dataclass(frozen=True)
class Ending:
    """One way a held order ends. `attests` are the record's columns the operator must attest, all of them."""
    state: str
    code: str
    attests: Tuple[str, ...]
    fact: str


PAID = Ending("completed", "operator_confirmed_paid", ("attests_right_item", "attests_paid"), "rail_completed")
REFUNDED = Ending("failed", "operator_confirmed_refunded", ("attests_refunded_in_full",), "failed")
_ATTESTATIONS = ("attests_right_item", "attests_paid", "attests_refunded_in_full")


def enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    value = (env if env is not None else os.environ).get(ENABLED_ENV, "")
    return str(value).strip().lower() in {"1", "true", "on", "yes"}


@dataclass(frozen=True)
class Evidence:
    reference: str
    file_sha256: str
    observed_at: datetime
    order_number: str
    total_minor: int
    currency: str


def order_total_minor(text: Any, currency: Any) -> int:
    """The total as the store states it ("21.98", "2198" for a currency without decimals), in minor units. The number of
    decimals is the worker's own rule for the currency."""
    if not isinstance(currency, str) or not _CURRENCY_RE.match(currency):
        raise CloseRefused("order_currency_invalid")
    whole = currency in worker.ZERO_DECIMAL_CURRENCIES
    if not isinstance(text, str) or not (_NO_DECIMALS_RE if whole else _TWO_DECIMALS_RE).match(text):
        raise CloseRefused("order_total_invalid")
    total = int(text.replace(".", ""))
    if total <= 0:
        raise CloseRefused("order_total_invalid")
    return total


def order_number_from(text: Any) -> str:
    """The store's order number, without a leading "#" (as the worker keeps it). Never one shaped like a card or a token."""
    number = str(text).strip() if isinstance(text, str) else ""
    number = number[1:].strip() if number.startswith("#") else number
    if not number:
        raise CloseRefused("order_number_invalid")
    if worker._credential_rule(number) is not None:
        raise CloseRefused("order_number_card_shaped")
    try:
        ledger._rail_ref(number, "merchant_order_id")
    except ValueError as exc:
        raise CloseRefused("order_number_card_shaped" if "card" in str(exc) else "order_number_invalid") from None
    return number


def evidence_from(ending: Ending, *, reference: Any, file_sha256: Any, observed_at: Any, order_number: Any, order_total: Any,
                  order_currency: Any, attests: Mapping[str, Any]) -> Evidence:
    """The operator's evidence, validated for shape. Every attestation of THIS ending must be exactly True, and none of the
    other's may be given."""
    if not isinstance(reference, str) or not _REFERENCE_RE.match(reference):
        raise CloseRefused("evidence_reference_invalid")
    if any(mark in reference.lower() for mark in _NOT_A_REFERENCE):
        raise CloseRefused("evidence_reference_names_the_conversation_or_the_buyer")
    if not isinstance(file_sha256, str) or not _SHA256_RE.match(file_sha256):
        raise CloseRefused("evidence_file_sha256_invalid")
    for name in _ATTESTATIONS:
        if name in ending.attests and attests.get(name) is not True:
            raise CloseRefused(f"{name}_required")
        if name not in ending.attests and attests.get(name):
            raise CloseRefused(f"{name}_is_the_other_ending")
    return Evidence(reference, file_sha256, parse_observed_at(observed_at), order_number_from(order_number),
                    order_total_minor(order_total, order_currency), order_currency)


def evidence_digest(ending: Ending, evidence: Evidence, origin: str) -> str:
    """Computed HERE, over the structured evidence (never a hash the caller supplies)."""
    canonical = {
        "source": EVIDENCE_SOURCE, "reference": evidence.reference, "file_sha256": evidence.file_sha256,
        "observed_at": evidence.observed_at.isoformat(), "order_number": evidence.order_number,
        "order_total_minor": evidence.total_minor, "currency": evidence.currency, "ending": ending.code, "origin": origin,
        **{name: name in ending.attests for name in _ATTESTATIONS},
    }
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def fence_view(row: Optional[Mapping[str, Any]], now: Optional[datetime] = None) -> Dict[str, Any]:
    """What the preview prints, and the apply must pass back: the decline close's own fence (digests, never an id)."""
    return _checkout_fence_view(row, now)


def approved_view(row: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """What the buyer approved, for the operator to hold against the store's confirmation. No buyer data, no rail id."""
    if row is None:
        return None
    return {key: row.get(key) for key in ("merchant_domain", "product_name", "variant_title", "quantity", "our_price_minor",
                                          "quoted_total_minor", "currency")}


def decide(row: Optional[Mapping[str, Any]], *, expected: Expected, evidence: Evidence, operator: str,
           now: Optional[datetime] = None) -> None:
    """Every rule but the provider's answer and the order number's other uses, in Python, or CloseRefused. The write repeats the
    row's in its SQL, on the stored values this read."""
    now = now or datetime.now(timezone.utc)
    if not worker._OPERATOR_RE.match(str(operator or "")):
        raise CloseRefused("operator_handle_invalid")
    if row is None:
        raise CloseRefused("purchase_missing")
    code = str(row.get("last_error_code") or "")
    if row.get("state") != "paying" or code != FROM_CODE:
        raise CloseRefused("not_an_order_held_on_its_item_price")
    if ledger.limit_mode(row) or row.get("payment_mode") is not None:
        raise CloseRefused("paid_from_a_limit")
    if code != expected.code:
        raise CloseRefused("code_changed")
    entered = _aware(row.get("state_entered_at"))
    if entered is None or entered != expected.state_entered_at:
        raise CloseRefused("state_entered_at_changed")
    if not row.get("payment_token_id"):
        raise CloseRefused("token_missing")
    if token_digest16(row.get("payment_token_id")) != expected.token_digest16:
        raise CloseRefused("token_changed")
    if not row.get("checkout_task_id"):
        raise CloseRefused("checkout_task_missing")
    if token_digest16(row.get("checkout_task_id")) != expected.task_digest16:
        raise CloseRefused("checkout_task_changed")
    if row.get("pending_write") != expected.pending_write:
        raise CloseRefused("pending_write_changed")
    if row.get("terminal_at") is not None:
        raise CloseRefused("already_ended")
    # What the hold kept from the store's own result (a2a_rail_worker._held_order; NULL on an older hold).
    if row.get("merchant_order_id") not in (None, evidence.order_number):
        raise CloseRefused("order_number_is_not_the_one_the_hold_kept")
    if row.get("final_total_minor") not in (None, evidence.total_minor):
        raise CloseRefused("order_total_is_not_the_one_the_hold_kept")
    if (now - entered).total_seconds() < worker.OPERATOR_MIN_HOLD_AGE_SECONDS:
        raise CloseRefused("held_too_recently")
    # The confirmation must postdate the lapse of the staged checkout, and be fresh enough to be about THIS state.
    if evidence.observed_at < entered + timedelta(seconds=worker.OPERATOR_MIN_HOLD_AGE_SECONDS):
        raise CloseRefused("evidence_predates_the_checkout_lapse")
    if evidence.observed_at > now + timedelta(seconds=EVIDENCE_CLOCK_SKEW_SECONDS):
        raise CloseRefused("evidence_in_the_future")
    if evidence.observed_at < now - timedelta(seconds=MAX_EVIDENCE_AGE_SECONDS):
        raise CloseRefused("evidence_too_old")
    if evidence.currency != row.get("currency"):
        raise CloseRefused("order_currency_is_not_the_purchase_s")
    approved = row.get("quoted_total_minor")
    if not isinstance(approved, int) or isinstance(approved, bool):
        raise CloseRefused("approved_total_missing")
    if evidence.total_minor > approved:
        raise CloseRefused("order_total_above_the_approved_maximum")
    ours = {str(row.get(c)).lower() for c in ("payment_token_id", "checkout_task_id", "order_id", "quote_id", "member_id", "id")
            if row.get(c)}
    if evidence.order_number.lower() in ours:
        raise CloseRefused("order_number_is_our_own_id")
    member = str(row.get("member_id") or "").lower()
    if member and member in evidence.reference.lower():
        raise CloseRefused("evidence_reference_names_the_conversation_or_the_buyer")


def lookup_refusal(lookup: Mapping[str, Any], *, accept_no_provider_answer: bool) -> Optional[str]:
    """Why this lookup's answer stops the finish, or None. Anything but the four outcomes a record can hold refuses."""
    outcome = lookup.get("outcome")
    if outcome == worker.ORDER_LOOKUP_AGREED:
        return None
    if outcome in worker.ORDER_LOOKUP_NO_ANSWER:
        return None if accept_no_provider_answer is True else "no_provider_answer"
    return "provider_answer_differs" if outcome == worker.ORDER_LOOKUP_DIFFERS else "provider_lookup_failed"


def audit_record(row: Mapping[str, Any], *, ending: Ending, evidence: Evidence, operator: str, origin: str, digest: str,
                 lookup_outcome: str) -> Dict[str, Any]:
    """The finish's record (migration 340's columns), from the row `decide` passed. No contact, no rail id."""
    return {
        "purchase_id": str(row["id"]), "from_state": row["state"], "from_code": row["last_error_code"],
        "from_state_entered_at": _aware(row["state_entered_at"]), "from_pending_write": row.get("pending_write"),
        "resolved_state": ending.state, "resolution_code": ending.code,
        **{name: name in ending.attests for name in _ATTESTATIONS},
        "operator_ref": operator, "evidence_source": EVIDENCE_SOURCE, "evidence_reference": evidence.reference,
        "evidence_file_sha256": evidence.file_sha256, "evidence_observed_at": evidence.observed_at,
        "store_domain": ledger.store_domain(row["merchant_domain"]), "store_order_number": evidence.order_number,
        "order_total_minor": evidence.total_minor, "approved_total_minor": row["quoted_total_minor"],
        "currency": evidence.currency, "lookup_outcome": lookup_outcome, "provider_origin": origin, "evidence_sha256": digest,
    }


async def _observe(purchase_id: str, ending: Ending, evidence: Evidence) -> None:
    """The offer's payment fact (best effort, never raises): what the worker writes for a completed, or a failed, checkout."""
    amount = {"amount_minor": evidence.total_minor, "currency": evidence.currency} if ending is PAID else {}
    await offer_payments.observe("a2a", purchase_id, ending.fact, **amount)


async def finish(purchase_id: str, *, ending: Ending, expected: Expected, evidence: Evidence, operator: str, client: Any,
                 accept_no_provider_answer: bool = False) -> Dict[str, Any]:
    """Apply. {"outcome": "resolved" | "already_resolved" | "refused", "reason": ...}. Refused writes nothing. The transition
    and its record are ONE statement on Postgres (db/a2a_rail_ledger.finish_held_order): both or neither."""
    if not enabled():
        return {"outcome": "refused", "reason": "finish_held_order_disabled"}
    if not await ledger.held_order_finish_audit_ready():
        return {"outcome": "refused", "reason": "held_order_finish_audit_not_ready"}
    lookup: Dict[str, Any] = {}
    try:
        origin = provider_origin()
        digest = evidence_digest(ending, evidence, origin)
        row = await ledger.get_held_order(purchase_id)
        done = await ledger.get_held_order_finish(purchase_id) if row is not None else None
        if row is not None and row.get("last_error_code") in (PAID.code, REFUNDED.code) and row.get("state") != "paying":
            # A re-run after a lost answer: the same evidence and operator read as done; anything else is refused.
            if done and done.get("evidence_sha256") == digest and done.get("operator_ref") == operator:
                await _observe(purchase_id, ending, evidence)
                return {"outcome": "already_resolved", "reason": ending.code, "evidence_sha256": digest}
            raise CloseRefused("already_finished_with_other_evidence" if done else "finished_without_a_record")
        if done is not None:
            # A record for a row that is still held: the two statements of SQLite's arm were cut between them (Postgres writes
            # both in one). Nothing more is written here: a person looks at the purchase and its record.
            raise CloseRefused("record_without_finish")
        decide(row, expected=expected, evidence=evidence, operator=operator)
        if await ledger.store_order_number_used(purchase_id, row["merchant_domain"], evidence.order_number):
            raise CloseRefused("order_number_already_used")
        lookup = await worker.operator_order_lookup(client, row, order_number=evidence.order_number,
                                                    total_minor=evidence.total_minor)
        refusal = lookup_refusal(lookup, accept_no_provider_answer=accept_no_provider_answer)
        if refusal is not None:
            raise CloseRefused(refusal)
        written = await ledger.finish_held_order(
            purchase_id, code=ending.code, order_number=evidence.order_number, order_total_minor=evidence.total_minor,
            fence=row["_raw_fence"], min_age_seconds=worker.OPERATOR_MIN_HOLD_AGE_SECONDS,
            audit=audit_record(row, ending=ending, evidence=evidence, operator=operator, origin=origin, digest=digest,
                               lookup_outcome=lookup["outcome"]))
        if not written:
            raise CloseRefused("fence_lost")
    except CloseRefused as refused:
        return {"outcome": "refused", "reason": refused.reason, **({"lookup": lookup} if lookup else {})}
    except ValueError as exc:
        # The ledger's own refusals (evidence_already_used, a malformed value): named, never a value.
        reason = str(exc) if re.match(r"^[a-z_]{3,64}\Z", str(exc)) else "write_refused"
        return {"outcome": "refused", "reason": reason}
    await _observe(purchase_id, ending, evidence)
    logger.warning("a2a_rail_held_order_finish: finished a held order purchase=%s as=%s operator=%s reference=%s lookup=%s "
                   "evidence=%s", purchase_id, ending.code, operator, evidence.reference, lookup["outcome"], digest)
    return {"outcome": "resolved", "reason": ending.code, "state": ending.state, "lookup": lookup, "evidence_sha256": digest}


__all__ = ["CloseRefused", "ENABLED_ENV", "Ending", "Evidence", "PAID", "REFUNDED", "approved_view", "decide", "enabled",
           "evidence_from", "expected_from", "fence_view", "finish", "lookup_refusal", "provider_origin"]

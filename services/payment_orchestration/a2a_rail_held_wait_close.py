"""A HUMAN's close of a purchase held because its card request's answer was never recorded: a consent wait's, or the request
for ANOTHER card page.

ONE caller: jobs/a2a_rail_operator.py `close-held-wait` (a production one-off, the owner's go per purchase). Nothing else
imports this module (tests/test_a2a_rail_held_wait_close.py pins it): no route, no schedule, no worker. Off unless
A2A_RAIL_OPERATOR_CLOSE_HELD_WAIT_ENABLED is on in the one-off's own env.

WHAT IT MOVES. ONE `needs_payment_method` row with no page, its card request (`payment.method-add#submit`) still pending and the worker's held code
(a2a_rail_worker.HELD_WAIT) -> `failed` / `operator_confirmed_not_charged`. Nothing else: not a row with a card, a token, a
quote, an order or a checkout task, not one that saw a money result, no other state or code.
Or ONE such row held while ANOTHER card page was asked for (`_CARD_PAGE_CODE_RE`: a step crashed after its card was not added,
or while the Agent Pay page was asked for). That row still has the page and the card before it, and, when the buyer chose "new
card", a price and the provider's order lock: allowed there, and only there. A token, a checkout task, a merchant order, a final
total or a confirmed card are not. The page goes with the close.

WHAT IT NEEDS. The provider's written statement for THIS card request, attested by the operator: nothing authorized, nothing
charged, no order. It must name the conversation the request went out in (`pvt-<purchase id>-...`, unique to the purchase),
and be dated at least an hour after the request and at most 7 days ago. The buyer is told "you
weren't charged" on the strength of it, so without it there is no close, however old the row.

WHAT IT RECORDS. A row in `a2a_rail_held_wait_close_audit` (migration 308, append-only), written in ONE statement with the
transition: the fence, the operator's handle, the opaque evidence reference, the file's sha256, the evidence digest, the
times and the attestations. The statement's file hash and reference are each UNIQUE there, so one statement closes one wait.
Never the statement's text, the buyer's contact, the member id or the provider reference (inside the digest). Then one
WARNING line. 308 has no startup heal: until its gated one-off has run, the apply refuses (`held_wait_close_audit_not_ready`). The record
takes a card page's codes only from migration 341 on: until ITS one-off has run, that row is refused (`held_page_close_audit_not_ready`).

THE FENCE. The row's code, state_entered_at, pending write and the time of it: the values the preview printed, repeated in the
write's SQL with every "nothing else is on the row" rule. Not `claimed_by`: the worker claims and releases a held row every
POLL_PARKED, and every write it makes is fenced on the claim the close clears.

NEVER: a provider call of any kind, a resend, a refund claim, a batch, an ended or a paying row.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Mapping, Optional

import db.a2a_rail_ledger as ledger
from services.payment_orchestration import a2a_rail_worker as worker
from services.payment_orchestration.a2a_rail_decline_close import (
    _REFERENCE_RE, _SHA256_RE, EVIDENCE_CLOCK_SKEW_SECONDS, EVIDENCE_SOURCE, MAX_EVIDENCE_AGE_SECONDS, CloseRefused, _aware,
    parse_observed_at, provider_origin,
)

logger = logging.getLogger(__name__)

ENABLED_ENV = "A2A_RAIL_OPERATOR_CLOSE_HELD_WAIT_ENABLED"
RESOLUTION_CODE = worker.CHECKOUT_OPERATOR_CONFIRMED_NOT_CHARGED
PROVIDER_STATUS = "NOTHING_FOUND"
#: Only the conversation: it names ONE purchase. Our reference for the buyer is the same for every purchase of one agent and
#: user, so a statement naming it could close each of that buyer's held waits.
REFERENCE_KINDS = frozenset({"conversation_id"})
#: What an evidence reference may never CONTAIN, in any case: a conversation id (pvt-) or a member id (pvm_). 308 has the same
#: CHECK; the provider reference and the row's member id are refused anywhere in it too.
_NOT_A_REFERENCE = frozenset({"pvt-", "pvm_"})
#: The ONE pending write this close is for: the card request. A bound card's write (worker.BOUND) means a card came back.
CARD_REQUEST_WRITE = "#".join(worker.ADD_METHOD)
#: An hour after the request: a page the provider opened for it has lapsed (30 minutes), and a statement made sooner can miss
#: what lands later.
MIN_AGE_SECONDS = 3600
_HELD_CODE_RE = re.compile(rf"^(?:{ledger.CARD_CONSENT_REQUIRED}:(?:[1-9]:)?)?{worker.HELD_WAIT}\Z")
#: A row held while another card page was asked for: the `bound` schedule's count and the page's marks (a2a_rail_worker
#: `_bound_code`), or the bare code when it had none. Migration 341's CHECK is the same rule.
_CARD_PAGE_CODE_RE = re.compile(rf"^(?:bound_sent:[0-9](?::agentpay)?(?::(?:ask|retry)[1-9])?:)?{worker.HELD_WAIT}\Z")
#: Anything set here means the row is not only a card request (read by the ledger's candidate, repeated in its write).
_MUST_BE_EMPTY = ledger.HELD_WAIT_MUST_BE_EMPTY


def enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    value = (env if env is not None else os.environ).get(ENABLED_ENV, "")
    return str(value).strip().lower() in {"1", "true", "on", "yes"}


@dataclass(frozen=True)
class Evidence:
    reference: str
    file_sha256: str
    observed_at: datetime
    provider_reference_kind: str
    provider_reference: str


def evidence_from(*, reference: Any, file_sha256: Any, observed_at: Any, provider_reference_kind: Any, provider_reference: Any,
                  attests_no_authorization: Any, attests_no_charge: Any, attests_no_merchant_order: Any) -> Evidence:
    """The operator's evidence, validated for shape. All three attestations must be exactly True."""
    if not isinstance(reference, str) or not _REFERENCE_RE.match(reference):
        raise CloseRefused("evidence_reference_invalid")
    if not isinstance(file_sha256, str) or not _SHA256_RE.match(file_sha256):
        raise CloseRefused("evidence_file_sha256_invalid")
    if provider_reference_kind not in REFERENCE_KINDS:
        raise CloseRefused("provider_reference_kind_invalid")
    if not isinstance(provider_reference, str) or not _REFERENCE_RE.match(provider_reference):
        raise CloseRefused("provider_reference_invalid")
    if provider_reference.lower() in reference.lower() or any(mark in reference.lower() for mark in _NOT_A_REFERENCE):
        # The reference goes into the lasting record and the log line: never the conversation or the buyer.
        raise CloseRefused("evidence_reference_names_the_conversation_or_the_buyer")
    if attests_no_authorization is not True:
        raise CloseRefused("attestation_no_authorization_required")
    if attests_no_charge is not True:
        raise CloseRefused("attestation_no_charge_required")
    if attests_no_merchant_order is not True:
        raise CloseRefused("attestation_no_merchant_order_required")
    return Evidence(reference, file_sha256, parse_observed_at(observed_at), provider_reference_kind, provider_reference)


def evidence_digest(evidence: Evidence, origin: str) -> str:
    """Computed HERE, over the structured evidence (never a hash the caller supplies)."""
    canonical = {
        "source": EVIDENCE_SOURCE, "reference": evidence.reference, "file_sha256": evidence.file_sha256,
        "observed_at": evidence.observed_at.isoformat(), "provider_reference_kind": evidence.provider_reference_kind,
        "provider_reference": evidence.provider_reference, "attests_no_authorization": True, "attests_no_charge": True,
        "attests_no_merchant_order": True, "origin": origin, "provider_status": PROVIDER_STATUS,
    }
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def conversation_prefix(purchase_id: str) -> str:
    """What every conversation id of this purchase's card request starts with (a2a_rail.context_for); the rest is its
    signature. The dash ends the id: the purchase's other conversations carry a suffix before it."""
    return f"pvt-{purchase_id}-"


def card_page_held(row: Mapping[str, Any]) -> bool:
    """The row is held for ANOTHER card page, not for a consent wait's first: its code says so, or, for the bare code, the page it
    still has. A consent wait's code never does, whatever else is on the row."""
    code = str(row.get("last_error_code") or "")
    if code == worker.HELD_WAIT:
        return all(row.get(c) is not None for c in ledger.HELD_PAGE_MUST_BE_SET)
    return bool(_CARD_PAGE_CODE_RE.match(code))


def _more_on_the_row(row: Mapping[str, Any]) -> list:
    """The names of the columns that must be empty for this row's kind of hold and are not."""
    if not card_page_held(row):
        return sorted(c for c in _MUST_BE_EMPTY if row.get(c) is not None)
    more = [c for c in ledger.HELD_PAGE_MUST_BE_EMPTY if row.get(c) is not None]
    return sorted(more + (["order_id"] if str(row.get("order_id") or "").startswith("vic:") else []))


def fence_view(row: Optional[Mapping[str, Any]], now: Optional[datetime] = None) -> Dict[str, Any]:
    """What the preview prints, and the apply must pass back. Never the buyer's reference, contact or any rail id: of the
    columns that must be empty only the NAMES of those that are not."""
    if row is None:
        return {"found": False}
    now = now or datetime.now(timezone.utc)
    entered, asked = _aware(row.get("state_entered_at")), _aware(row.get("pending_write_at"))
    return {
        "found": True, "state": row.get("state"), "code": row.get("last_error_code"),
        "state_entered_at": entered.isoformat() if entered else None,
        "pending_write": row.get("pending_write"), "pending_write_at": asked.isoformat() if asked else None,
        "asked_seconds_ago": int((now - asked).total_seconds()) if asked else None, "minimum_age_seconds": MIN_AGE_SECONDS,
        "held_for": "another_card_page" if card_page_held(row) else "card_request",
        "set_but_must_be_empty": _more_on_the_row(row),
        "conversation_prefix": conversation_prefix(str(row["id"])),
    }


@dataclass(frozen=True)
class Expected:
    """The fence values the operator read from the preview."""
    code: str
    state_entered_at: datetime
    pending_write: str
    pending_write_at: datetime


def _time(text: Any, reason: str) -> datetime:
    try:
        value = text if isinstance(text, datetime) else datetime.fromisoformat(str(text or "").strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise CloseRefused(reason) from exc
    return _aware(value)  # type: ignore[return-value]


def expected_from(*, code: Any, state_entered_at: Any, pending_write: Any, pending_write_at: Any) -> Expected:
    if not isinstance(code, str) or not code:
        raise CloseRefused("expected_code_required")
    if not isinstance(pending_write, str) or not pending_write:
        raise CloseRefused("expected_pending_write_required")
    return Expected(code, _time(state_entered_at, "expected_state_entered_at_invalid"), pending_write,
                    _time(pending_write_at, "expected_pending_write_at_invalid"))


def names_this_purchase(row: Mapping[str, Any], evidence: Evidence) -> bool:
    if evidence.provider_reference_kind != "conversation_id":
        return False
    prefix = conversation_prefix(str(row["id"]))
    return evidence.provider_reference.startswith(prefix) and len(evidence.provider_reference) > len(prefix)


def decide(row: Optional[Mapping[str, Any]], *, expected: Expected, evidence: Evidence, operator: str,
           now: Optional[datetime] = None) -> None:
    """Every rule, in Python, or CloseRefused. The write repeats the row's in its SQL, on the stored values this read."""
    now = now or datetime.now(timezone.utc)
    if not worker._OPERATOR_RE.match(str(operator or "")):
        raise CloseRefused("operator_handle_invalid")
    if row is None:
        raise CloseRefused("purchase_missing")
    code = str(row.get("last_error_code") or "")
    page = card_page_held(row)
    if row.get("state") != "needs_payment_method" or not (page or _HELD_CODE_RE.match(code)):
        raise CloseRefused("not_a_held_wait")
    entered, asked = _aware(row.get("state_entered_at")), _aware(row.get("pending_write_at"))
    if entered is None or asked is None:
        raise CloseRefused("times_missing")
    if code != expected.code:
        raise CloseRefused("code_changed")
    if row.get("pending_write") != CARD_REQUEST_WRITE:
        raise CloseRefused("not_a_card_request")
    if _more_on_the_row(row):
        raise CloseRefused("more_than_a_card_request_on_the_row")
    if page and (row.get("buyer_action_kind") != "card_binding" or any(row.get(c) is None for c in ledger.HELD_PAGE_MUST_BE_SET)):
        raise CloseRefused("no_card_page_on_the_row")
    if entered != expected.state_entered_at:
        raise CloseRefused("state_entered_at_changed")
    if row.get("pending_write") != expected.pending_write:
        raise CloseRefused("pending_write_changed")
    if asked != expected.pending_write_at:
        raise CloseRefused("pending_write_at_changed")
    if (now - asked).total_seconds() < MIN_AGE_SECONDS:
        raise CloseRefused("asked_too_recently")
    if evidence.observed_at < asked + timedelta(seconds=MIN_AGE_SECONDS):
        raise CloseRefused("evidence_predates_the_page_lapse")
    if evidence.observed_at > now + timedelta(seconds=EVIDENCE_CLOCK_SKEW_SECONDS):
        raise CloseRefused("evidence_in_the_future")
    if evidence.observed_at < now - timedelta(seconds=MAX_EVIDENCE_AGE_SECONDS):
        raise CloseRefused("evidence_too_old")
    if not names_this_purchase(row, evidence):
        raise CloseRefused("provider_reference_does_not_name_this_purchase")
    member = str(row.get("member_id") or "").lower()
    if (member and member in evidence.reference.lower()) or evidence.provider_reference.lower() in evidence.reference.lower():
        raise CloseRefused("evidence_reference_names_the_conversation_or_the_buyer")


def may_close(row: Mapping[str, Any]) -> bool:
    """A listed row (its state, code and pending write) this close is for. What else is on the row, only its preview reads."""
    return (row.get("state") == "needs_payment_method" and row.get("pending_write") == CARD_REQUEST_WRITE
            and any(r.match(str(row.get("last_error_code") or "")) for r in (_HELD_CODE_RE, _CARD_PAGE_CODE_RE)))


def audit_record(row: Mapping[str, Any], *, evidence: Evidence, operator: str, origin: str, digest: str) -> Dict[str, Any]:
    """The close's record (migration 308's columns), from the row `decide` passed. No provider reference, no contact."""
    return {
        "purchase_id": str(row["id"]), "from_state": row["state"], "from_code": row["last_error_code"],
        "from_state_entered_at": _aware(row["state_entered_at"]), "from_pending_write": row["pending_write"],
        "from_pending_write_at": _aware(row["pending_write_at"]), "resolved_state": "failed",
        "resolution_code": RESOLUTION_CODE, "provider_status": PROVIDER_STATUS, "operator_ref": operator,
        "evidence_source": EVIDENCE_SOURCE, "evidence_reference": evidence.reference,
        "evidence_file_sha256": evidence.file_sha256, "evidence_observed_at": evidence.observed_at,
        "provider_reference_kind": evidence.provider_reference_kind, "attests_no_authorization": True,
        "attests_no_charge": True, "attests_no_merchant_order": True, "provider_origin": origin, "evidence_sha256": digest,
    }


async def close(purchase_id: str, *, expected: Expected, evidence: Evidence, operator: str) -> Dict[str, Any]:
    """Apply. {"outcome": "resolved" | "already_resolved" | "refused", "reason": ...}. Refused writes nothing. The
    transition and its record are ONE statement on Postgres (db/a2a_rail_ledger.close_held_wait): both or neither."""
    if not enabled():
        return {"outcome": "refused", "reason": "close_held_wait_disabled"}
    if not await ledger.held_wait_close_audit_ready():
        return {"outcome": "refused", "reason": "held_wait_close_audit_not_ready"}
    try:
        origin = provider_origin()
        digest = evidence_digest(evidence, origin)
        row = await ledger.get_held_wait_candidate(purchase_id)
        if row is not None and row.get("state") == "failed" and row.get("last_error_code") == RESOLUTION_CODE:
            # A re-run after a lost answer: the same evidence and operator read as done; anything else is refused.
            done = await ledger.get_held_wait_close(purchase_id)
            if done and done.get("evidence_sha256") == digest and done.get("operator_ref") == operator:
                return {"outcome": "already_resolved", "reason": RESOLUTION_CODE, "evidence_sha256": digest}
            raise CloseRefused("already_closed_with_other_evidence" if done else "closed_without_a_record")
        if row is not None and await ledger.get_held_wait_close(purchase_id) is not None:
            # A record for a row that is still held: the close's two statements were cut between them (SQLite's arm only;
            # Postgres writes both in one). Nothing more is written here: a person looks at the purchase and its record.
            raise CloseRefused("record_without_close")
        decide(row, expected=expected, evidence=evidence, operator=operator)
        page = card_page_held(row)
        if page and not await ledger.held_page_close_audit_ready():
            raise CloseRefused("held_page_close_audit_not_ready")
        written = await ledger.close_held_wait(
            purchase_id, code=RESOLUTION_CODE, expected_code=expected.code, fence=row["_raw_fence"],
            min_age_seconds=MIN_AGE_SECONDS, page=page,
            audit=audit_record(row, evidence=evidence, operator=operator, origin=origin, digest=digest))
        if not written:
            raise CloseRefused("fence_lost")
    except CloseRefused as refusal:
        return {"outcome": "refused", "reason": refusal.reason}
    except ValueError as exc:
        # The ledger's own refusals (evidence_already_used, a malformed id): named, never a value.
        reason = str(exc) if re.match(r"^[a-z_]{3,64}\Z", str(exc)) else "write_refused"
        return {"outcome": "refused", "reason": reason}
    logger.warning("a2a_rail_held_wait_close: closed a held wait purchase=%s from=%s operator=%s reference=%s evidence=%s",
                   purchase_id, expected.code, operator, evidence.reference, digest)
    return {"outcome": "resolved", "reason": RESOLUTION_CODE, "state": "failed", "evidence_sha256": digest}
